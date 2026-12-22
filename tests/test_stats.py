"""数据统计：发言榜、群分析、群漫画和它们的页面接口。"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot.api.message_components import Image as ImageSeg
from astrbot.api.message_components import Plain
from astrbot.core.provider.entities import ProviderMeta, ProviderType
from conftest import ADMIN, BOT, GROUP, MEMBER, OTHER, OWNER, PACKAGE, SUPER, at, main
from PIL import Image
from test_web_and_tools import post

periods = importlib.import_module(f"{PACKAGE}.core.stats.periods")
analysis = importlib.import_module(f"{PACKAGE}.core.stats.analysis")
page = importlib.import_module(f"{PACKAGE}.core.stats.report_page")
options = importlib.import_module(f"{PACKAGE}.core.stats.options")
stats_store = importlib.import_module(f"{PACKAGE}.core.stats.store")
services = importlib.import_module(f"{PACKAGE}.core.services.stats")
schema = importlib.import_module(f"{PACKAGE}.core.schema")
clock = importlib.import_module(f"{PACKAGE}.core.clock")
Message = stats_store.Message

SCOPE = {"platform_id": "qq", "group_id": GROUP}
TODAY = date(2026, 6, 17)  # 周三

REPLIES = {
    "topics": [
        {
            "topic": "周末爬山",
            "contributors": [MEMBER, "[4]", "不存在"],
            "detail": f"[{MEMBER}] 提议去爬山，[{OTHER}] 说好",
        }
    ],
    "titles": [
        {"user_id": MEMBER, "title": "龙王", "mbti": "enfp", "reason": "说得最多"},
        {"user_id": "999", "title": "没这个人", "mbti": "INTJ", "reason": ""},
    ],
    "quotes": [{"content": "山不来就我", "sender": OTHER, "reason": "有气势"}],
    "quality": {
        "title": "爬山日",
        "subtitle": "腿疼",
        "dimensions": [
            {"name": "出行", "percentage": 90, "comment": f"[{MEMBER}] 很积极"},
            {"name": "水群", "percentage": 30, "comment": "还行"},
        ],
        "summary": "都想去",
    },
    "comic": {"scene": "四格漫画：两个人爬山"},
    "rank_titles": {"titles": {MEMBER: {"title": "话痨王", "color": "#3B82F6"}}},
}
MARKS = {
    "主要话题": "topics",
    "MBTI 类型": "titles",
    "「金句」": "quotes",
    "聊天点评，请合并": "quality",
    "聊天质量锐评": "quality",
    "有趣的头衔": "rank_titles",
}


def jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), "blue").save(buffer, "JPEG")
    return buffer.getvalue()


class Fake:
    """假的文转图服务和大模型。"""

    def __init__(self, bot, folder: Path) -> None:
        self.bot, self.folder = bot, folder
        self.pages: list[str] = []
        self.prompts: list[tuple[str, str, str]] = []
        self.replies = dict(REPLIES)
        self.broken = False
        self.error: Exception | None = None
        self.size = (40, 30)
        bot.app.stats.renderer._html_render = self.render
        model = SimpleNamespace(
            meta=lambda: ProviderMeta("main", "m", "fake", ProviderType.CHAT_COMPLETION)
        )
        bot.context.provider_manager = SimpleNamespace(inst_map={"main": model})
        bot.context.get_using_provider = lambda umo=None: model
        bot.context.llm_generate = self.ask

    async def render(self, tmpl, data, return_url=True, options=None):
        if self.broken:
            raise RuntimeError("服务挂了")
        assert not return_url and options["type"] == "jpeg"
        self.pages.append(data["html"])
        file = self.folder / f"{len(self.pages)}.jpg"
        Image.new("RGB", self.size, "blue").save(file, "JPEG")
        return str(file)

    async def ask(self, *, chat_provider_id, prompt, system_prompt=None):
        kind = next((v for k, v in MARKS.items() if k in prompt), "comic")
        self.prompts.append((kind, prompt, system_prompt or ""))
        if self.error:
            raise self.error
        reply = self.replies[kind]
        if isinstance(reply, list) and reply and isinstance(reply[0], str):
            reply = reply.pop(0)
        text = reply if isinstance(reply, str) else json.dumps(reply)
        usage = SimpleNamespace(input=100, output=10)
        return SimpleNamespace(completion_text=text, usage=usage)

    def kinds(self) -> list[str]:
        return sorted(kind for kind, _, _ in self.prompts)


@pytest.fixture
def fake(bot, tmp_path):
    folder = tmp_path / "images"
    folder.mkdir()
    return Fake(bot, folder)


async def chat(bot, uid, *message, ago=0, **extra):
    """群里说一句话；ago 是多少秒之前。"""
    bot._mid += 1
    payload = bot._payload(uid, message, GROUP, bot._mid)
    payload["time"] = int(time.time()) - ago
    payload |= extra
    return await bot.dispatch(await bot.event(payload))


async def configure(bot, section, group=GROUP, **values):
    config = {**bot.app.store.section("qq", group, section), **values}
    await bot.app.store.save_section("qq", group, section, config)


async def fill(bot, days=0, **counts):
    """直接写入几天前的发言数，如 u3=5。"""
    day = (clock.now().date() - timedelta(days)).isoformat()
    for key, count in counts.items():
        uid = key[1:]
        for _ in range(count):
            message = Message(uid, bot.qq.names.get(uid, ""), int(time.time()))
            bot.app.stats.store.count("qq", GROUP, day, message, False)
    await bot.app.stats.store.flush()


async def ranking(bot, *period):
    rows = await bot.app.stats.store.ranking("qq", GROUP, *period)
    return {x.user_id: x.count for x in rows}


def images(bot):
    return [x for x in bot.components if isinstance(x, ImageSeg)]


# ---------- 时间段 ----------


@pytest.mark.parametrize(
    ("name", "text", "start", "end", "limit"),
    [
        ("发言榜", "", "", "", 0),
        ("今日发言榜", "", "2026-06-17", "2026-06-17", 0),
        ("发言榜", "本周", "2026-06-15", "2026-06-17", 0),
        ("上周发言榜", "30", "2026-06-08", "2026-06-14", 30),
        ("上月发言榜", "", "2026-05-01", "2026-05-31", 0),
        ("去年发言榜", "", "2025-01-01", "2025-12-31", 0),
        ("发言榜", "近7天 5", "2026-06-11", "2026-06-17", 5),
        ("发言榜", "2026年6月1日", "2026-06-01", "2026-06-01", 0),
        ("发言榜", "2026-05-30 至 2026-06-01 15", "2026-05-30", "2026-06-01", 15),
        ("发言榜", "2026/6/1-2030/1/1", "2026-06-01", "2026-06-17", 0),
    ],
)
def test_periods(name, text, start, end, limit):
    period, size = periods.parse(name, text, TODAY)
    assert (period.start, period.end, size) == (start, end, limit)


@pytest.mark.parametrize("text", ["2026年2月30日", "近0天", "随便写点", "2027-01-01"])
def test_bad_periods(text):
    with pytest.raises(periods.PeriodError):
        periods.parse("发言榜", text, TODAY)


def test_previous_period():
    def last(key):
        found = periods.previous(periods.make(key, TODAY), TODAY)
        return found and (found.start, found.end)

    assert last("total") is None
    assert last("day") == ("2026-06-16", "2026-06-16")
    assert last("week") == ("2026-06-08", "2026-06-10")
    assert last("month") == ("2026-05-01", "2026-05-17")
    assert last("last_month") == ("2026-04-01", "2026-04-30")
    # 3 月 31 日比的是 2 月的最后一天
    end = date(2026, 3, 31)
    found = periods.previous(periods.make("month", end), end)
    assert (found.start, found.end) == ("2026-02-01", "2026-02-28")


# ---------- 计数 ----------


async def test_counting(bot):
    await chat(bot, MEMBER, "你好")
    await chat(bot, MEMBER, {"type": "face", "data": {"id": "1"}})
    await chat(bot, OTHER, "嗨")
    # 指令、机器人自己和不统计的人不算
    await chat(bot, MEMBER, "/发言榜 乱写")
    await chat(bot, MEMBER, "/别的插件的指令")
    await chat(bot, BOT, "我是机器人")
    await configure(bot, "stats", ignore=[ADMIN])
    await chat(bot, ADMIN, "我不算")
    assert await ranking(bot) == {MEMBER: 2, OTHER: 1}
    people = await bot.app.stats.store.ranking("qq", GROUP)
    assert (people[0].name, people[0].stickers) == ("小 明", 1)
    # 默认不保存聊天文字
    assert not await bot.app.stats.store.messages("qq", GROUP, 0, 2**40)


async def test_counting_can_be_off(bot):
    await configure(bot, "stats", enabled=False)
    await chat(bot, MEMBER, "你好")
    assert await ranking(bot) == {}
    assert "没有开启" in await bot.say(MEMBER, "/发言榜")


async def test_word_prefix_is_chat(bot):
    """唤醒词是名字时，叫机器人聊天也算发言。"""
    bot.settings["wake_prefix"] = ["小助手", "/"]
    await chat(bot, MEMBER, "小助手今天天气怎么样")
    assert await ranking(bot) == {MEMBER: 1}


async def test_reactions(bot):
    notice = {
        "post_type": "notice",
        "notice_type": "group_msg_emoji_like",
        "message": None,
    }
    await chat(bot, MEMBER, "占位", **notice)
    assert await ranking(bot) == {}
    await configure(bot, "stats", reactions=True)
    await chat(bot, MEMBER, "占位", **notice)
    assert await ranking(bot) == {MEMBER: 1}


async def test_two_bots_count_once(bot):
    stats = bot.app.stats
    ctx = bot.app.ops["qq"].stored_context(GROUP)
    ctx.self_id = "1"
    assert stats._seated(ctx)
    ctx.self_id = "2"
    assert not stats._seated(ctx)
    # 前一个账号很久没有动静就换人
    stats._seats[("qq", GROUP)] = ("1", time.monotonic() - 601)
    assert stats._seated(ctx)


async def test_cancelled_write_is_whole(bot):
    """写入时任务被取消，数据要么写完要么还在，之后还能继续写。"""
    store = bot.app.stats.store
    for i in range(20):
        store.count("qq", GROUP, "2026-06-01", Message(str(i), "", 1), False)
        task = asyncio.create_task(store.flush())
        await asyncio.sleep(0.0005 * (i % 4))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert len(await ranking(bot)) == 20


# ---------- 发言榜 ----------


async def test_rank_command(bot, fake):
    await fill(bot, 0, u3=5, u4=3)
    await fill(bot, 1, u3=2, u4=4)
    assert await bot.say(OTHER, "/今日发言榜") == ""
    assert len(images(bot)) == 1
    html = fake.pages[-1]
    assert "今日发言榜" in html and "测试群" in html and "小 明" in html
    assert "相比昨天增长 150%，上升 1 名" in html
    assert "相比昨天减少 25%" in html
    # 头像内嵌，不把外部链接交给文转图服务
    assert "qlogo" not in html
    # 「日期 + 发言榜」不用空格
    day = clock.now().date() - timedelta(1)
    await bot.say(OTHER, f"/{day.year}年{day.month}月{day.day}日发言榜")
    assert f"{day.year}年{day.month}月{day.day}日发言榜" in fake.pages[-1]
    assert "没看懂时间" in await bot.say(OTHER, "/发言榜 随便")
    assert "还没有发言记录" in await bot.say(OTHER, "/发言榜 2020-01-01")


async def test_rank_falls_back_to_text(bot, fake):
    fake.broken = True
    await fill(bot, 0, u3=3, u4=1)
    text = await bot.say(MEMBER, "/发言榜")
    assert "1. 小 明：3 条（75.0%）" in text and "共 2 人" in text


async def test_own_row_is_added(bot, fake):
    await fill(bot, 0, u1=9, u2=8, u3=2)
    await bot.say(MEMBER, "/发言榜 2")
    assert "小 明" in fake.pages[-1]
    await bot.say(OWNER, "/发言榜 2")
    assert "小 明" not in fake.pages[-1]


@pytest.mark.parametrize("theme", schema.SECTIONS["stats"]["theme"].options)
async def test_card_themes(bot, fake, theme):
    await configure(bot, "stats", theme=theme)
    await fill(bot, 0, u3=2)
    await bot.say(MEMBER, "/发言榜")
    await bot.say(MEMBER, "/查看发言")
    assert len(fake.pages) == 2 and all("小 明" in x for x in fake.pages)
    assert not re.search(r"\{\{|\{%|undefined", "".join(fake.pages))


async def test_member_card(bot, fake):
    await fill(bot, 0, u3=2, u4=1)
    await fill(bot, 1, u3=1)
    await bot.say(OTHER, "/查看发言", at(MEMBER))
    assert "小 明" in fake.pages[-1]
    fake.broken = True
    text = await bot.say(MEMBER, "/查看发言")
    assert "总发言 3 条，第 1 名" in text and "今日 2｜昨日 1" in text
    assert "还没有" in await bot.say(SUPER, "/查看发言")


async def test_titles_once_a_day(bot, fake):
    await configure(bot, "stats", titles=True)
    await fill(bot, 0, u3=2)
    await bot.say(MEMBER, "/发言榜")
    await bot.say(MEMBER, "/发言榜")
    assert fake.kinds() == ["rank_titles"]
    assert "话痨王" in fake.pages[-1]


async def test_title_failure_keeps_ranking(bot, fake):
    await configure(bot, "stats", titles=True)
    await fill(bot, 0, u3=2)
    fake.replies["rank_titles"] = "说了半天没有 JSON"
    await bot.say(MEMBER, "/发言榜")
    assert len(images(bot)) == 1


async def test_milestone(bot, fake):
    await configure(bot, "stats", milestone=True, milestones=[3])
    await chat(bot, MEMBER, "一")
    await chat(bot, MEMBER, "二")
    assert not bot.qq.named("send_group_msg")
    await chat(bot, MEMBER, "三")
    assert bot.group_texts() == [f"[@{MEMBER}] 在本群的发言达到 3 条\n[图片]"]
    await chat(bot, MEMBER, "四")
    assert len(bot.qq.named("send_group_msg")) == 1


async def test_member_card_shows_milestones(bot, fake):
    await configure(bot, "stats", milestones=[3, 10])
    await fill(bot, 0, u3=4, u4=1)
    await bot.say(MEMBER, "/查看发言")
    rows = re.findall(
        r'detail-label">([^<]+)</span><span class="detail-val">([^<]+)', fake.pages[-1]
    )
    assert dict(rows[2:]) == {
        "超过的群友": "50.0%",
        "表情": "0 条（0.0%）",
        "已达到里程碑": "3 条",
        "下一个里程碑": "10 条，还差 6 条",
    }
    fake.broken = True
    text = await bot.say(MEMBER, "/查看发言 ", at(OTHER))
    assert "小红" in text and "还差 2 条" in text and "已达到" not in text


async def test_clear_counts(bot):
    await fill(bot, 0, u3=2)
    assert await ranking(bot) == {MEMBER: 2}
    assert await bot.app.stats.store.clear_counts("qq", GROUP) == 2
    assert await ranking(bot) == {}


# ---------- 定时 ----------


def test_due_and_days():
    now = datetime(2026, 6, 17, 0, 0, 10)
    before = now - timedelta(seconds=20)
    assert services.due(before, now, "00:00") == datetime(2026, 6, 17)
    assert services.due(before, now, "23:59") is None
    assert services.due(now, now + timedelta(seconds=20), "00:00") is None
    monthly = {"every": "每月", "day": 31}
    assert services.on_day(monthly, datetime(2026, 6, 30))
    assert not services.on_day(monthly, datetime(2026, 7, 30))
    assert services.on_day({"every": "每周", "day": 3}, now)


async def test_scheduled_ranking(bot, fake):
    await chat(bot, MEMBER, "你好")
    push = {"time": "08:00", "every": "每天", "day": 1, "range": "day"}
    await configure(bot, "stats", pushes=[push])
    stats, ops = bot.app.stats, bot.app.ops["qq"]
    bot.qq.calls.clear()
    now = clock.now().replace(hour=8, minute=0, second=5)
    stats._schedule(ops, GROUP, now - timedelta(seconds=20), now)
    await bot.settle()
    assert bot.group_texts() == ["[图片]"]
    stats._schedule(ops, GROUP, now, now + timedelta(seconds=20))
    await bot.settle()
    assert len(bot.group_texts()) == 1


# ---------- 解析模型的回复 ----------


@pytest.mark.parametrize(
    "text",
    [
        '[{"a": 1}]',
        '```json\n[{"a": 1}]\n```',
        '<think>[{"b": 2}]</think>好的，结果 [如下]：\n[{"a": 1}] 完毕',
        '[{"a": 1,}]',
        '[{"a"：1}，]',
        '[{"a": 1}, {"a": "说到一半',
    ],
)
def test_parse_json(text):
    assert analysis.parse_json(text)[0] == {"a": 1}


def test_parse_json_inner_quotes():
    found = analysis.parse_json('[{"a": "他说"你好"就走了", "b": "x"}]')
    assert found == [{"a": '他说"你好"就走了', "b": "x"}]
    with pytest.raises(ValueError):
        analysis.parse_json("没有内容")
    assert analysis.parse_json("[]") == []


# ---------- 群分析 ----------


async def talk(bot, *rows):
    """协议端里最近的历史消息。"""
    now = int(time.time())
    found = []
    for i, (uid, text) in enumerate(rows):
        bot._mid += 1
        row = bot._payload(uid, [text], GROUP, bot._mid)
        row["time"] = now - 600 + i
        found.append(row)
    bot.qq.replies["get_group_msg_history"] = lambda params: {
        "messages": [] if params.get("message_seq") else found
    }


CHAT = [
    (MEMBER, "周末去爬山吗"),
    (OTHER, "好啊好啊"),
    (OTHER, "山不来就我"),
    (MEMBER, "/发言榜"),
]


async def test_report_command(bot, fake):
    await configure(bot, "report", min_messages=2, caption="今天的报告")
    await talk(bot, *CHAT)
    texts = await bot.say(ADMIN, "/群分析")
    assert "正在分析最近 1 天" in texts and "今天的报告" in texts
    assert fake.kinds() == ["quality", "quotes", "titles", "topics"]
    html = fake.pages[-1]
    for word in ("周末爬山", "龙王", "ENFP", "山不来就我", "爬山日", "小 明"):
        assert word in html
    # 用户 ID 换成了昵称；不存在的人不显示
    assert f"[{MEMBER}]" not in html and "没这个人" not in html
    log = next(prompt for kind, prompt, _ in fake.prompts if kind == "topics")
    assert f"[{MEMBER}]: 周末去爬山吗" in log
    # 用会话的人格
    assert "猫娘" in fake.prompts[0][2]
    rows = await bot.app.stats.store.reports("qq", GROUP)
    assert rows[0]["stats"]["message_count"] == 4
    assert rows[0]["tokens"]["total"] == 440
    # 比例超过 100 时按比例缩小
    assert sum(x["percentage"] for x in rows[0]["quality"]["dimensions"]) == 100
    # 从平台读历史的，不在本机留聊天文字
    assert not await bot.app.stats.store.messages("qq", GROUP, 0, 2**40)


async def test_report_limits(bot, fake):
    await talk(bot, *CHAT)
    assert "不到 100 条" in await bot.say(ADMIN, "/群分析")
    assert "1～7" in await bot.say(ADMIN, "/群分析 30")
    assert "权限" in await bot.say(MEMBER, "/群分析")
    await configure(bot, "report", enabled=False)
    assert "没有开启" in await bot.say(ADMIN, "/群分析")
    assert not fake.prompts


async def test_report_retries_and_partial(bot, fake):
    await configure(bot, "report", min_messages=2)
    await talk(bot, *CHAT)
    good = json.dumps(REPLIES["topics"])
    fake.replies["topics"] = ["不是 JSON", good]
    fake.replies["quality"] = "一直不对"
    await bot.say(ADMIN, "/群分析")
    assert fake.kinds().count("topics") == 2 and fake.kinds().count("quality") == 2
    report = (await bot.app.stats.store.reports("qq", GROUP))[0]
    assert report["topics"] and report["quality"] is None
    assert list(report["errors"]) == ["聊天锐评"]


async def test_report_text_output(bot, fake):
    await configure(bot, "report", min_messages=2, output="文字", hide_names=True)
    await talk(bot, *CHAT)
    text = await bot.say(ADMIN, "/群分析")
    assert "【话题】" in text and "1. 周末爬山" in text
    assert "小 明" not in text and "匿名群友" in text
    assert not fake.pages


async def test_report_without_model(bot, fake):
    await configure(bot, "report", min_messages=2)
    await talk(bot, *CHAT)
    bot.context.provider_manager.inst_map = {}
    assert "没有可用的模型" in await bot.say(ADMIN, "/群分析")
    assert not await bot.app.stats.store.reports("qq", GROUP)


@pytest.mark.parametrize("theme", list(options.THEMES))
@pytest.mark.parametrize("label", options.LABELS)
def test_report_themes(theme, label):
    hours = [i % 7 for i in range(24)]
    report = {
        "topics": [
            {"topic": "<b>题</b>", "contributors": ["12345"], "detail": "[12345]<i>"}
        ],
        "titles": [
            {"user_id": "12345", "title": "龙王", "mbti": "INTJ", "reason": "因为"},
            {"user_id": "67890", "title": "潜水", "mbti": "", "reason": ""},
        ],
        "quotes": [{"content": "金", "sender": "67890", "reason": "好"}],
        "quality": analysis.clean_quality(REPLIES["quality"]),
        "names": {"12345": "张<三>", "67890": "李四"},
        "stats": {
            "message_count": 10,
            "participant_count": 2,
            "total_characters": 99,
            "emoji_count": 3,
            "most_active_period": "06:00-07:00",
            "hours": hours,
        },
        "end_at": 1_780_000_000,
        "days": 1,
        "tokens": {"input": 1, "output": 2, "total": 3},
    }
    avatars = {"12345": "data:image/png;base64,AA", "67890": ""}
    html, width = page.report_html(
        report, avatars, theme, group_name="群<名>", label=label
    )
    assert width == options.THEMES[theme][1]
    assert not re.search(r"\{\{|\{%", html)
    # 带标签的内容不能写进属性里
    assert not re.search(r'title="[^"]*<', html)
    assert "addEventListener" in html.split("<style")[0]
    for word in ("张&lt;三&gt;", "&lt;b&gt;题&lt;/b&gt;", "爬山日"):
        assert word in html
    assert "fonts.googleapis.com" not in html
    empty = {**report, "topics": [], "titles": [], "quotes": [], "quality": None}
    html, _ = page.report_html(empty, {}, theme, group_name="群", hide_names=True)
    assert "张" not in html


async def test_incremental(bot, fake):
    await configure(bot, "report", min_messages=2, incremental=True, batch=50)
    await bot.app.stats.store.add_history("qq", GROUP, int(time.time()) - 86500, [])
    for i in range(51):
        bot.app.stats.store.log(
            "qq",
            GROUP,
            Message(
                MEMBER if i else OTHER, "群友", int(time.time()) - 60, f"第 {i} 句"
            ),
        )
    ops, store = bot.app.ops["qq"], bot.app.stats.store
    await bot.app.stats._maintain(ops, GROUP)
    await bot.settle()
    assert fake.kinds() == ["quality", "quotes", "topics"]
    assert await store.waiting("qq", GROUP, await store.last_batch("qq", GROUP)) == 0
    fake.prompts.clear()
    # 剩下的太少，不再单独分析，只补称号
    report = await bot.app.stats.report.analyze(ops, ops.stored_context(GROUP))
    assert fake.kinds() == ["titles"]
    assert report["topics"][0]["topic"] == "周末爬山"
    assert report["stats"]["message_count"] == 51


async def test_log_is_kept_only_when_needed(bot, fake):
    await configure(bot, "report", auto=True)
    await chat(bot, MEMBER, "第一句")
    store = bot.app.stats.store
    found = await store.messages("qq", GROUP, 0, 2**40)
    assert [x.text for x in found] == ["第一句"]
    # 关掉之后马上删除
    await configure(bot, "report", auto=False)
    await bot.app.stats._maintain(bot.app.ops["qq"], GROUP)
    assert not await store.messages("qq", GROUP, 0, 2**40)
    assert not store.logged_since("qq", GROUP)


async def test_gap_is_read_from_platform(bot, fake):
    """停用期间没记下来的聊天，从平台补读，和本机的不重复。"""
    await configure(bot, "report", min_messages=2, auto=True)
    await talk(bot, *CHAT)
    rows = bot.qq.replies["get_group_msg_history"]({})["messages"]
    await bot.dispatch(await bot.event(rows[0]))
    ops = bot.app.ops["qq"]
    now = int(time.time())
    found = await bot.app.stats.report.collect(
        ops, ops.stored_context(GROUP), now - 86400, now
    )
    assert [x.text for x in found] == [x for _, x in CHAT]
    assert bot.app.stats.store.logged_since("qq", GROUP) == now - 86400


async def test_scheduled_report(bot, fake):
    await configure(bot, "report", min_messages=2, auto=True, times=["23:00"])
    await talk(bot, *CHAT)
    stats, ops = bot.app.stats, bot.app.ops["qq"]
    now = clock.now().replace(hour=23, minute=0, second=1)
    stats._schedule(ops, GROUP, now - timedelta(seconds=20), now)
    await bot.settle()
    assert bot.group_texts() == ["[图片]"]
    assert (await stats.store.reports("qq", GROUP))[0]["trigger"] == "auto"


async def test_only_one_at_a_time(bot, fake):
    await configure(bot, "report", min_messages=2)
    await talk(bot, *CHAT)
    report = bot.app.stats.report
    with report._begin(bot.app.ops["qq"].stored_context(GROUP), "正在分析"):
        assert "正在分析，请稍候" in await bot.say(ADMIN, "/群分析")
    assert not report.busy("qq", GROUP)


# ---------- 群漫画 ----------


class AIGen:
    def __init__(self) -> None:
        self.conf = {"model": "默认模型"}
        self.calls = []
        # AIGen 按事件的发送者扣费
        self.payers = []
        self.refuse = ""
        self.result = [ImageSeg.fromBytes(jpeg())]

    def _register_user(self, event):
        return self.refuse

    async def _generate(self, event, prompt, negative, model, images, **options):
        self.calls.append((prompt, model, images, options))
        self.payers.append(event.get_sender_id())
        return self.result


@pytest.fixture
def aigen(bot):
    plugin = AIGen()
    star = SimpleNamespace(star_cls=plugin, activated=True)
    bot.context.get_registered_star = lambda name: (
        star if name == "astrbot_plugin_aigen" else None
    )
    return plugin


async def test_comic_needs_aigen(bot, fake):
    await configure(bot, "report", min_messages=2)
    await talk(bot, *CHAT)
    text = await bot.say(ADMIN, "/群漫画")
    assert "请先安装并启用" in text and "astrbot_plugin_aigen" in text
    assert not fake.prompts
    assert (
        "请先安装" in (await post(bot, "stats/run", **SCOPE, kind="comic"))["message"]
    )


async def test_comic(bot, fake, aigen):
    await configure(bot, "report", min_messages=2)
    await talk(bot, *CHAT)
    text = await bot.say(ADMIN, "/群漫画 浮世绘")
    assert "正在画漫画" in text and len(images(bot)) == 1
    prompt, model, refs, opts = aigen.calls[0]
    assert "四格漫画" in prompt and model == "默认模型" and not refs
    assert opts["image_options"] == {}
    # 交给绘图模型的是昵称，不是用户 ID
    story = next(p for kind, p, _ in fake.prompts if kind == "comic")
    assert "小 明 提议去爬山" in story
    assert "没有画风" in await bot.say(ADMIN, "/群漫画 不存在的画风")
    aigen.result = [Plain("余额不足")]
    assert "余额不足" in await bot.say(ADMIN, "/群漫画")
    aigen.refuse = "请先注册"
    assert "请先注册" in await bot.say(ADMIN, "/群漫画")


async def test_comic_is_paid_by_the_caller(bot, fake, aigen):
    await configure(bot, "report", min_messages=2)
    await configure(bot, "perms", items={"group_comic": "成员"})
    await talk(bot, *CHAT)
    await bot.say(MEMBER, "/群漫画")
    await bot.say(OTHER, "/群漫画")
    assert aigen.payers == [MEMBER, OTHER]


async def test_comic_styles_in_order(bot, fake, aigen):
    await configure(bot, "comic", styles=["classic", "ukiyo_e"], order="依次")
    report = bot.app.stats.report
    ctx = bot.app.ops["qq"].stored_context(GROUP)
    data = bot.app.stats.config(ctx, "comic")
    found = [await report._style(ctx, data, "") for _ in range(3)]
    assert found[0] == found[2] != found[1]


# ---------- 大模型工具 ----------


async def test_tool(bot, fake):
    await fill(bot, 0, u3=3, u4=1)
    event = await bot.event(bot._payload(ADMIN, ["看看"], GROUP, 1))
    bot.sent.clear()
    data = json.loads(
        await bot.plugin.get_group_information(event, "ranking", period="今日")
    )
    assert data["ranking"][0] == {
        "rank": 1,
        "user_id": MEMBER,
        "name": "小 明",
        "count": 3,
    }
    assert not bot.sent
    await bot.plugin.get_group_information(event, "ranking", send_image="true")
    assert len(bot.sent) == 1
    data = json.loads(
        await bot.plugin.get_group_information(event, "speech", user_id="4")
    )
    assert (data["rank"], data["total"], data["daily"]) == (2, 1, 1)
    await configure(bot, "report", min_messages=2)
    await talk(bot, *CHAT)
    data = json.loads(await bot.plugin.get_group_information(event, "analyze", days=2))
    assert "周末爬山" in data["report"]
    fake.prompts.clear()
    await bot.plugin.get_group_information(event, "report")
    assert not fake.prompts
    assert "kind 只能是" in await bot.plugin.get_group_information(event, "x")
    assert "请先安装" in await bot.plugin.get_group_information(event, "comic")
    event = await bot.event(bot._payload(MEMBER, ["看看"], GROUP, 1))
    assert "权限" in await bot.plugin.get_group_information(event, "analyze")


# ---------- 页面接口 ----------


async def test_page_groups_and_speech(bot, fake):
    await fill(bot, 0, u3=3, u4=1)
    await fill(bot, 1, u4=2)
    groups = (await post(bot, "groups", platform_id="qq"))["groups"]
    assert groups[0]["id"] == GROUP
    assert (groups[0]["today"], groups[0]["yesterday"], groups[0]["total"]) == (4, 2, 6)
    data = await post(bot, "stats/speech", **SCOPE, period="day")
    assert len(data["chart"]) == 30 and data["chart"][-1]["count"] == 4
    assert data["total"] == 6 and data["people"] == 2
    rows = data["ranking"]["rows"]
    assert [(x["id"], x["count"], x["percent"]) for x in rows] == [
        (MEMBER, 3, 75.0),
        (OTHER, 1, 25.0),
    ]
    data = await post(bot, "stats/speech", **SCOPE, period="近 7 天")
    assert data["ranking"]["total"] == 6
    assert (await post(bot, "stats/speech", **SCOPE, period="乱写"))[
        "status"
    ] == "error"
    url = (await post(bot, "stats/speech/image", **SCOPE, period="day"))["url"]
    assert url.startswith("data:image/jpeg;base64,")
    bot.qq.calls.clear()
    assert (await post(bot, "stats/speech/send", **SCOPE, period="day"))["ok"]
    assert bot.group_texts() == ["[图片]"]
    assert (await post(bot, "stats/speech/clear", **SCOPE))["count"] == 6


async def test_page_reports(bot, fake):
    await configure(bot, "report", min_messages=2)
    await talk(bot, *CHAT)
    job = (await post(bot, "stats/run", **SCOPE, kind="report", days=2))["job"]
    assert job["state"] == "running"
    assert (await post(bot, "stats/run", **SCOPE, kind="report"))["status"] == "error"
    await bot.settle()
    done = (await post(bot, "stats/job", **SCOPE))["job"]
    assert (done["id"], done["state"]) == (job["id"], "done")
    assert (await post(bot, "stats/job", **SCOPE, seen=job["id"]))["job"] is None
    row = (await post(bot, "stats/reports", **SCOPE))["reports"][0]
    assert (row["days"], row["trigger"], row["topics"]) == (2, "页面", ["周末爬山"])
    one = {**SCOPE, "id": row["id"]}
    assert "周末爬山" in (await post(bot, "stats/report", **one))["text"]
    url = (await post(bot, "stats/report/image", **one, theme="hack"))["url"]
    assert url.startswith("data:image/")
    bot.qq.calls.clear()
    assert (await post(bot, "stats/report/send", **one))["ok"]
    assert bot.group_texts() == ["[图片]"]
    assert (await post(bot, "stats/report/delete", **one))["ok"]
    assert (await post(bot, "stats/report", **one))["status"] == "error"


async def test_page_job_failure_and_comic(bot, fake, aigen):
    await talk(bot, *CHAT)
    await post(bot, "stats/run", **SCOPE, kind="comic")
    await bot.settle()
    job = (await post(bot, "stats/job", **SCOPE))["job"]
    assert job["state"] == "failed" and "不到 100 条" in job["error"]
    await configure(bot, "report", min_messages=2)
    await post(bot, "stats/run", **SCOPE, kind="comic", style="classic")
    await bot.settle()
    job = (await post(bot, "stats/job", **SCOPE))["job"]
    assert job["state"] == "done" and job["url"].startswith("data:image/")
    bot.qq.calls.clear()
    assert (await post(bot, "stats/comic/send", **SCOPE, id=job["id"]))["ok"]
    assert bot.group_texts() == ["[图片]"]


async def test_page_settings(bot, fake):
    meta = (await post(bot, "bootstrap"))["stats"]
    assert meta["providers"] == [{"id": "main", "model": "m"}]
    assert meta["aigen"] is False
    prompts = {x["key"]: x["builtin"] for x in meta["prompts"]}
    now = bot.app.store.settings()
    assert now["stats_prompt_topics"] == prompts["topics"]
    body = {
        **now,
        "stats_provider": "main",
        "stats_keep_days": 5,
        "stats_prompt_topics": " ",
        "stats_prompt_quotes": "只要一句",
    }
    saved = (await post(bot, "settings", **body))["settings"]
    # 清空就是用回内置的
    assert saved["stats_prompt_topics"] == prompts["topics"]
    assert saved["stats_prompt_quotes"] == "只要一句"
    assert (saved["stats_provider"], saved["stats_keep_days"]) == ("main", 5)
    for bad in ({"stats_keep_days": 99}, {"stats_prompt_quotes": "长" * 20001}):
        assert (await post(bot, "settings", **{**body, **bad}))["status"] == "error"
    # 没有提交的不改
    old = {k: v for k, v in body.items() if not k.startswith("stats_")}
    assert (await post(bot, "settings", **old))["settings"] == saved
    # 自己写的提示词漏了聊天记录时会补在后面
    await configure(bot, "report", min_messages=2)
    await talk(bot, *CHAT)
    fake.replies["comic"] = REPLIES["quotes"]
    await bot.say(ADMIN, "/群分析")
    custom = next(p for _, p, _ in fake.prompts if p.startswith("只要一句"))
    assert "周末去爬山吗" in custom


async def test_stats_are_part_of_groups(bot):
    """统计、分析和漫画的设置在群聊管理里，一起恢复默认、一起删除。"""
    await configure(bot, "stats", limit=5)
    await configure(bot, "guard", word_ban_time=5)
    detail = await post(bot, "group", **SCOPE)
    assert {"stats", "report", "comic", "guard"} <= set(detail["sections"])
    assert detail["sections"]["stats"]["own"] and detail["reactions"]
    row = (await post(bot, "groups", platform_id="qq"))["groups"][0]
    assert row["own"] == ["guard", "stats"] and row["auto"] == []
    await post(bot, "group/reset", **SCOPE)
    assert not bot.app.store.own_sections("qq", GROUP)
    await configure(bot, "report", auto=True)
    row = (await post(bot, "groups", platform_id="qq"))["groups"][0]
    assert row["auto"] == ["群分析"]
    await post(bot, "default/reset", platform_id="qq", kind="group")
    assert not bot.app.store.own_sections("qq", GROUP)
    await fill(bot, 0, u3=1)
    await post(bot, "group/delete", **SCOPE)
    assert await ranking(bot) == {}


async def test_groups_with_only_counts_are_listed(bot):
    """只剩统计数据的群也要能找到，否则没法删除。"""
    row = ("qq", "999", "2020-01-01", "u", 3, 0)
    await bot.app.stats.store._write(
        ("INSERT INTO stat_days VALUES (?,?,?,?,?,?)", [row])
    )
    rows = {x["id"]: x for x in (await post(bot, "groups", platform_id="qq"))["groups"]}
    assert rows["999"]["total"] == 3 and rows["999"]["today"] == 0
    assert not rows["999"]["joined"]


@pytest.mark.parametrize(
    ("section", "values", "message"),
    [
        ("report", {"modules": []}, "至少选一项"),
        ("report", {"auto": True, "times": []}, "发送时间"),
        ("report", {"times": ["25:00"]}, "24 小时制"),
        ("report", {"min_messages": 900, "max_messages": 100}, "最少消息数"),
        ("comic", {"styles": []}, "至少选一种"),
        ("stats", {"pushes": [{"time": "8:00", "range": "x"}]}, "时间段无效"),
        ("stats", {"milestones": [0]}, "里程碑"),
    ],
)
async def test_bad_sections(bot, section, values, message):
    config = {**schema.default_section(section), **values}
    result = await post(bot, "group/section", **SCOPE, section=section, config=config)
    assert result["status"] == "error" and message in result["message"]


async def test_other_messages_do_not_break(bot):
    """统计出错不影响别的功能。"""
    assert main.TOOL_COMMANDS["get_group_information"]
    await chat(bot, MEMBER, "")
    assert await ranking(bot) == {}


def test_config_page_matches_settings():
    """插件配置页和页面改的是同一份设置，缺一项就会各改各的。"""
    store = importlib.import_module(f"{PACKAGE}.core.store")
    path = Path(__file__).parent.parent / "_conf_schema.json"
    groups = json.loads(path.read_text("utf-8"))
    listed = {(g, k): x for g, v in groups.items() for k, x in v["items"].items()}
    assert set(listed) == set(store.SETTING_PATHS.values())
    for key, where in store.SETTING_PATHS.items():
        assert listed[where]["default"] == store.SETTING_DEFAULTS[key], key


async def test_gap_and_checked_survive_reload(bot, fake):
    """停用后的缺口要写进数据库；重载后不重复推送。"""
    stats = bot.app.stats
    await stats.store.add_history("qq", GROUP, 1000, [])
    await stats.store.restart_log()
    assert stats.store.logged_since("qq", GROUP) > 1000
    rows = await stats.store._rows("SELECT log_since FROM stat_groups")
    assert rows[0][0] == stats.store.logged_since("qq", GROUP)
    stats._checked = clock.now()
    await stats.stop()
    await stats.store.open()
    saved = float(await stats.store.meta("checked"))
    assert saved == pytest.approx(stats._checked.timestamp())


async def test_history_never_shrinks(bot, fake, monkeypatch):
    """读到的历史太多、没读到头时，本机已经完整的部分不能算少。"""
    await configure(bot, "report", min_messages=2, auto=True)
    await talk(bot, *CHAT)
    ops, store = bot.app.ops["qq"], bot.app.stats.store
    now = int(time.time())
    await store.add_history("qq", GROUP, now - 7200, [])
    monkeypatch.setitem(
        type(bot.app.stats.report).collect.__globals__, "HISTORY_MAX", 1
    )
    await bot.app.stats.report.collect(ops, ops.stored_context(GROUP), now - 86400, now)
    assert store.logged_since("qq", GROUP) == now - 7200
