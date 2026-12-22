"""QQ 空间说说：网页接口、协议端接口、指令、自动评论和页面接口。"""

from __future__ import annotations

import asyncio
import importlib
import json
import random
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import BOT, GROUP, MEMBER, OTHER, PACKAGE, SUPER, at
from PIL import Image
from test_contact import call_event
from test_web_and_tools import post

base = importlib.import_module(f"{PACKAGE}.core.platforms.base")
models = importlib.import_module(f"{PACKAGE}.core.qzone")
web = importlib.import_module(f"{PACKAGE}.core.qzone.web")
qzone = importlib.import_module(f"{PACKAGE}.core.services.qzone")
cron = importlib.import_module(f"{PACKAGE}.core.cron")
schema = importlib.import_module(f"{PACKAGE}.core.schema")
Ctx, OpError, Post, clean = base.Ctx, base.OpError, models.Post, models.clean

COOKIES = "uin=o010001; skey=@abc; p_skey=xyz*-_"


def raw(uin, tid, text, comments=(), **extra):
    return {
        "uin": int(uin),
        "tid": tid,
        "name": f"昵称{uin}",
        "content": text,
        "created_time": 1700000000,
        "commentlist": list(comments),
        **extra,
    }


def note(uin, tid, text, replies=()):
    return {
        "uin": int(uin),
        "tid": tid,
        "name": f"昵称{uin}",
        "content": text,
        "create_time": 1700000100,
        "list_3": list(replies),
    }


def feed_html(uin, tid, text):
    return {
        "uin": str(uin),
        "key": tid,
        "appid": "311",
        "nickname": f"昵称{uin}",
        "abstime": "1700000000",
        "html": f'<div class="f-info">{text}</div>'
        '<div class="img-box"><img src="http://a.qpic.cn/x"/>'
        '<img src="http://qzonestyle.gtimg.cn/icon.png"/></div>'
        f'<li class="comments-item bor3" data-tid="1" data-uin="{OTHER}"'
        ' data-nick="小红"><div class="comments-content">小红 : 沙发'
        '<div class="comments-op">回复</div></div></li>',
    }


class Space:
    """假的 QQ 空间。"""

    def __init__(self) -> None:
        self.calls = []
        self.posts = {
            "m1": raw(
                MEMBER,
                "m1",
                "今天[em]e100[/em]真冷",
                [note(OTHER, "1", "多穿点", [note(MEMBER, "2", "好")])],
            ),
            "o1": raw(OTHER, "o1", "吃火锅"),
            "b1": raw(BOT, "b1", "我的说说", [note(MEMBER, "5", "哈喽")]),
        }
        self.expired = 0
        self.fail = {}

    def named(self, url):
        return [form for u, _, form in self.calls if u == url]

    async def __call__(self, zone, url, params=None, data=None, timeout=0, build=None):
        login = await zone.login()
        form = {**(data or {}), **(build(login) if build else {})}
        self.calls.append((url, params or {}, form))
        if url in self.fail:
            return self.fail[url]
        rows = list(self.posts.values())
        if url == web.FEEDS:
            rows = [
                feed_html(x["uin"], x["tid"], x["content"])
                for x in rows
                if str(x["uin"]) != BOT
            ]
            ad = {"appid": "4", "uin": "1", "key": "x", "html": "<p>广告</p>"}
            return {"code": 0, "data": {"data": [ad, *rows, None]}}
        if url == web.LIST:
            mine = [x for x in rows if str(x["uin"]) == params["uin"]]
            return {
                "code": 0,
                "msglist": mine[params["pos"] : params["pos"] + params["num"]],
            }
        if url == web.DETAIL:
            return {"code": 0, **self.posts[params["tid"]]}
        if url == web.UPLOAD:
            url = "http://x?a=1&bo=abc"
            keys = {"albumid": "A", "lloc": "L", "sloc": "S", "type": 1}
            return {"code": 0, "data": {"url": url, "height": 2, "width": 3, **keys}}
        if url == web.VISITORS:
            row = {"uin": 1, "name": "访客", "time": 1700000000, "src": 13}
            return {
                "code": 0,
                "data": {"items": [row], "todaycount": 1, "totalcount": 9},
            }
        return {"code": 0, "tid": "new"}


@pytest.fixture
async def space(bot, monkeypatch):
    fake = Space()
    monkeypatch.setattr(
        web.WebZone, "_request", lambda zone, *a, **k: fake(zone, *a, **k)
    )
    bot.qq.replies["get_cookies"] = {"cookies": COOKIES.replace("010001", BOT)}
    model = SimpleNamespace(meta=lambda: SimpleNamespace(id="main"))
    bot.context.get_using_provider = lambda umo=None: model
    bot.context.provider_manager = SimpleNamespace(inst_map={"main": model})
    fake.asked = []

    async def ask(**kwargs):
        fake.asked.append(kwargs)
        if fake.blind and kwargs.get("image_urls"):
            raise RuntimeError("看不了图")
        return SimpleNamespace(completion_text="“写得真好。”")

    fake.blind = False
    bot.context.llm_generate = ask

    async def broken(*args, **kwargs):
        raise RuntimeError("没有文转图")

    bot.app.stats.renderer._html_render = broken

    async def nap(_):
        return None

    monkeypatch.setattr(qzone, "asyncio", SimpleNamespace(**vars(qzone.asyncio)))
    qzone.asyncio.sleep = nap
    monkeypatch.setattr("aiohttp.ClientSession", None)
    return fake


async def configure(bot, **values):
    await bot.app.store.save_section("qq", "", "qzone", values)


# ---------- 解析 ----------


def test_parse_responses():
    assert web.parse('_Callback({"code":0,"a":undefined,b:1,})') == {
        "code": 0,
        "a": None,
        "b": 1,
    }
    script = r"""_Callback({code:0,data:[{html:'\x3Cb class=\"a\"\x3E它\'s\/b: undefined',
        'k':"a,}",n:-1.5e3,ok:true,u:undefined,},],});"""
    assert web.parse(script)["data"] == [
        {"html": '<b class="a">它\'s/b: undefined', "k": "a,}", "n": -1500, "ok": True}
        | {"u": None}
    ]
    page = '<script>frameElement.callback({"code":-3,"message":"慢点"});</script>'
    assert web.parse(page)["message"] == "慢点"
    assert web.parse('{"code":0,"content":"undefined 的意思"}')["content"][0] == "u"
    assert web.parse("")["code"] == web.UNKNOWN
    assert web.parse("<html>{坏的</html>}")["code"] == web.UNKNOWN
    assert clean("@{uin:1,nick:小明,auto:1} 你好[em]e1[/em]") == "@小明  你好"
    login = web.Login(COOKIES)
    assert login.uin == "10001" and login.token.isdecimal()
    with pytest.raises(web.ZoneError):
        web.Login("")


async def test_expired_login_is_renewed_once(bot):
    zone = web.WebZone(lambda: cookies())
    count = 0

    async def cookies():
        nonlocal count
        count += 1
        return COOKIES

    first = await zone.login()
    assert await zone.login() is first
    # 两个请求一起发现失效，只重新取一次
    assert await zone.login(first) is await zone.login(first)
    assert count == 2


# ---------- 指令 ----------


async def test_view_like_comment_and_reply(bot, space):
    text = await bot.say(MEMBER, "/看说说")
    assert "1. 昵称" in text and "今天真冷" in text
    assert "[1] 昵称" in text and "↳ [2]" in text
    assert "2. 昵称" in text and "吃火锅" in text

    assert "点赞" in await bot.say(MEMBER, "/赞说说 2")
    (form,) = space.named(web.LIKE)
    assert form["unikey"] == f"http://user.qzone.qq.com/{OTHER}/mood/o1"

    space.blind = True
    text = await bot.say(MEMBER, "/评说说 1")
    # 去掉引号和句号；看不了图时只用文字再试
    assert text.endswith("：写得真好")
    assert (
        "image_urls" not in space.asked[-1] and "今天真冷" in space.asked[-1]["prompt"]
    )
    assert "猫娘" in space.asked[-1]["system_prompt"]
    form = space.named(web.COMMENT)[-1]
    assert form["topicId"] == f"{MEMBER}_m1__1" and form["content"] == "写得真好"
    assert len(space.named(web.LIKE)) == 2

    # 回复楼中楼时挂在主评论下面，@ 的是说话的人
    await bot.say(MEMBER, "/回评 1 2")
    form = space.named(web.COMMENT)[-1]
    assert (form["commentId"], form["commentUin"]) == ("1", OTHER)
    assert form["replyUin"] == MEMBER and form["content"].startswith("@{uin:")
    assert "只有 2 条评论" in await bot.say(MEMBER, "/回评 1 9")
    assert "只列出了 2 条" in await bot.say(MEMBER, "/赞说说 3")
    # 别人没有看过，不能用别人的序号
    assert "请先用「看说说」" in await bot.say(OTHER, "/回评 1 1")


async def test_pick_by_user_and_range(bot, space):
    text = await bot.say(MEMBER, "/看说说", at(OTHER))
    assert "吃火锅" in text and "真冷" not in text
    assert "没有看到说说" in await bot.say(MEMBER, "/看说说", at(OTHER), " 5")
    text = await bot.say(MEMBER, "/看说说 2~3")
    assert "吃火锅" in text and "真冷" not in text
    assert "写法" in await bot.say(MEMBER, "/看说说 abc")
    assert "最多" in await bot.say(MEMBER, "/看说说 1~99")


async def test_publish_and_delete_need_admin(bot, space):
    for name in ("发说说 你好", "删说说", "查看访客"):
        assert "权限" in await bot.say(MEMBER, f"/{name}")
    assert await bot.say(SUPER, "/发说说 大家 好") == "已发表说说：\n大家 好"
    assert space.named(web.PUBLISH)[0]["con"] == "大家 好"
    assert "我的说说" in await bot.say(SUPER, "/删说说")
    assert space.named(web.DELETE)[0]["feedsKey"] == "b1"
    assert "今日访客 1 人" in await bot.say(SUPER, "/查看访客")

    # 列出的是别人的说说时，序号不能指到别人的
    await bot.say(SUPER, "/看说说")
    await bot.say(SUPER, "/删说说 1")
    assert {x["feedsKey"] for x in space.named(web.DELETE)} == {"b1"}


async def test_write_post_from_group_chat(bot, space):
    assert "没有人聊天" in await bot.say(SUPER, "/发说说")
    now = int(qzone.clock.now().timestamp())
    rows = [
        {
            "message_id": i,
            "user_id": int(uid),
            "time": now,
            "sender": {"nickname": "某人"},
            "message": [{"type": "text", "data": {"text": text}}],
        }
        for i, (uid, text) in enumerate(((MEMBER, "想吃螃蟹"), (BOT, "我是机器人")), 1)
    ]
    bot.qq.replies["get_group_msg_history"] = lambda p: {"messages": rows}
    assert "写得真好" in await bot.say(SUPER, "/发说说")
    prompt = space.asked[-1]["prompt"]
    assert "想吃螃蟹" in prompt and "我是机器人" not in prompt
    await configure(bot, ignore_groups=[GROUP])
    assert "没有人聊天" in await bot.say(SUPER, "/发说说")


async def test_falls_back_to_protocol_actions(bot, space):
    bot.qq.fail["get_cookies"] = "不支持的api"
    bot.qq.replies["get_qzone_feeds"] = {
        "feeds": [
            {"uin": int(MEMBER), "tid": "a", "content": "说说", "nickname": "小明"}
        ]
    }
    bot.qq.replies["get_qzone_msg_detail"] = {
        "content": "说说",
        "comments": [
            {"comment_id": 3, "uin": int(OTHER), "name": "红", "content": "嗨"}
        ],
        "comment_num": 1,
    }
    assert "[1] 红：嗨" in await bot.say(MEMBER, "/看说说")
    await bot.say(MEMBER, "/回评")
    (call,) = bot.qq.named("comment_qzone")
    assert call["comment_id"] == "3" and call["comment_uin"] == int(OTHER)
    assert "没有提供" in await bot.say(SUPER, "/查看访客")


async def test_unknown_reply_result_is_not_sent_twice(bot, space):
    await bot.say(MEMBER, "/看说说")
    space.fail[web.COMMENT] = {"code": web.UNKNOWN, "message": "没有返回"}
    assert "失败" in await bot.say(MEMBER, "/回评 1 1")
    assert not space.named(web.REPLY)
    space.fail[web.COMMENT] = {"code": -10000, "message": "参数错误"}
    assert "已回复" in await bot.say(MEMBER, "/回评 1 1")
    assert len(space.named(web.REPLY)) == 1


# ---------- 自动 ----------


async def test_auto_comment_never_repeats(bot, space):
    ops, ctx = bot.app.ops["qq"], Ctx("qq", "", "", BOT)
    await configure(bot, ignore_users=[OTHER])
    await bot.app.qzone.auto_comment(ops, ctx)
    await bot.app.qzone.auto_comment(ops, ctx)
    assert [x["topicId"] for x in space.named(web.COMMENT)] == [f"{MEMBER}_m1__1"]
    assert sum("自动评论" in x for x in bot.private_texts()) == 1


async def test_auto_comment_sees_own_comment(bot, space):
    space.posts = {"m1": raw(MEMBER, "m1", "早", [note(BOT, "7", "来过")])}
    ops, ctx = bot.app.ops["qq"], Ctx("qq", "", "", BOT)
    await bot.app.qzone.auto_comment(ops, ctx)
    assert not space.named(web.COMMENT)


async def test_random_comment(bot, space, monkeypatch):
    await bot.say(MEMBER, "你好")
    await bot.settle()
    assert not space.calls
    await configure(bot, chance=50)
    monkeypatch.setattr(random, "random", lambda: 0.4)
    bot.sent.clear()
    await bot.say(MEMBER, "你好")
    await bot.settle()
    assert [x["topicId"] for x in space.named(web.COMMENT)] == [f"{MEMBER}_m1__1"]
    assert any("评论了昵称" in x for x in bot.group_texts())
    # 发指令不算
    space.calls.clear()
    await bot.say(OTHER, "/群友信息")
    await bot.settle()
    assert not space.calls


async def test_schedule(bot, space, monkeypatch):
    done = []

    async def publish(ops, ctx):
        done.append(ctx.self_id)

    service = bot.app.qzone
    service.auto_publish = publish
    await configure(bot, post_auto=True, post_times=["0 12 * * *"])
    now = qzone.clock.now()
    for hour in (11, 12, 12, 13):
        at = now.replace(hour=hour, minute=0, second=hour, microsecond=0)
        monkeypatch.setattr(qzone.clock, "now", lambda at=at: at)
        service.tick()
    await bot.settle()
    assert done == [BOT]


async def test_schedule_waits_for_the_last_round(bot, space, monkeypatch):
    gate, runs = asyncio.Event(), []

    async def comment(ops, ctx):
        runs.append(1)
        await gate.wait()

    service = bot.app.qzone
    service.auto_comment = comment
    await configure(bot, comment_auto=True, comment_times=["* * * * *"])
    now = qzone.clock.now().replace(hour=9, second=0, microsecond=0)
    for minute in (1, 2, 3, 4):
        at = now.replace(minute=minute)
        monkeypatch.setattr(qzone.clock, "now", lambda at=at: at)
        if minute == 4:
            gate.set()
            await bot.settle()
        service.tick()
        await asyncio.sleep(0)
    await bot.settle()
    assert len(runs) == 2


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("30 23 * * *", ["01-01 23:30", "01-02 23:30"]),
        ("*/20 8-9 * * *", ["01-01 08:00", "01-01 08:20"]),
        # 2024-01-01 是周一；0 和 7 都是周日
        ("0 9 * * 0", ["01-07 09:00", "01-14 09:00"]),
        ("0 9 * * 7", ["01-07 09:00", "01-14 09:00"]),
        ("0 9 * * sat-7", ["01-06 09:00", "01-07 09:00"]),
        ("0 9 * * 6-7", ["01-06 09:00", "01-07 09:00"]),
        ("5 0 1,15 feb *", ["02-01 00:05", "02-15 00:05"]),
        # 日期和星期都写了，符合一个就算
        ("0 0 3 * fri", ["01-03 00:00", "01-05 00:00"]),
        ("10/25 7 * * *", ["01-01 07:10", "01-01 07:35"]),
        ("0 0 29 2 *", ["02-29 00:00", "02-29 00:00"]),
        # 以前保存的时间
        ("8:05", ["01-01 08:05", "01-02 08:05"]),
        ("0 0 31 2 *", None),
        ("60 0 * * *", None),
        ("0 0 * *", None),
        ("0 5-2 * * *", None),
        ("*/0 * * * *", None),
        ("a b c d e", None),
        ("1,, * * * *", None),
    ],
)
def test_cron(text, expected):
    if expected is None:
        with pytest.raises(cron.CronError):
            cron.parse(text)
        return
    found = cron.upcoming([text], datetime(2024, 1, 1), 2)
    assert [f"{x:%m-%d %H:%M}" for x in found] == expected


def test_cron_due():
    at = datetime(2024, 1, 1, 12)
    rule = ["0 12 * * *"]
    assert cron.due(rule, at - timedelta(seconds=5), at)
    assert not cron.due(rule, at, at + timedelta(seconds=20))
    assert cron.due(rule, at - timedelta(hours=3), at + timedelta(hours=3))
    assert not cron.due([], at - timedelta(hours=3), at)


async def test_old_times_become_cron(bot):
    old = {"post_times": ["23:30", "08:00"]}
    config = schema.clean_section("qzone", old, strict=False)
    assert config["post_times"] == ["30 23 * * *", "0 8 * * *"]
    seen = await post(bot, "feed/times", times=["0 9 * * 1", ""])
    assert (
        not seen["error"] and len(seen["next"]) == 3 and "周一 09:00" in seen["next"][0]
    )
    assert "五段" in (await post(bot, "feed/times", times=["9"]))["error"]
    body = {"platform_id": "qq", "group_id": "", "section": "qzone"}
    result = await post(bot, "group/section", **body, config={"post_times": ["x"]})
    assert "五段" in result["message"]


# ---------- 页面和工具 ----------


async def test_page(bot, space, tmp_path):
    scope = {"platform_id": "qq", "bot_id": BOT}
    result = await post(bot, "feed", **scope)
    assert [x["tid"] for x in result["posts"]] == ["m1", "o1"] and not result["more"]
    # 表情图标不算图片，链接换成 https
    assert result["posts"][0]["images"] == ["https://a.qpic.cn/x"]
    mine = (await post(bot, "feed", who="self", **scope))["posts"][0]
    assert mine["own"]
    one = {**scope, "user_id": MEMBER, "tid": "m1"}
    comments = (await post(bot, "feed/detail", **one))["post"]["comments"]
    assert [x["sub"] for x in comments] == [False, True]
    target = {k: comments[1][k] for k in ("id", "user_id", "time")}
    assert (await post(bot, "feed/write", **one, comment=target))["text"] == "写得真好"
    assert not space.named(web.COMMENT)
    await post(bot, "feed/comment", **one, comment=target, text="哈")
    assert space.named(web.COMMENT)[-1]["commentId"] == "1"
    await post(bot, "feed/comment", **one, text="哈哈")
    assert space.named(web.COMMENT)[-1]["content"] == "哈哈"
    await post(bot, "feed/like", **one)

    file = tmp_path / "a.png"
    Image.new("RGB", (3, 2)).save(file)
    ref = await bot.app.images.save(file.read_bytes())
    await post(bot, "feed/publish", **scope, text="", images=[ref])
    form = space.named(web.PUBLISH)[-1]
    assert form["pic_bo"] == "abc" and form["richval"] == ",A,L,S,1,2,3,,2,3"
    assert (await post(bot, "feed/visitors", **scope))["total"] == 9
    await post(bot, "feed/delete", **{**one, "user_id": BOT, "tid": "b1"})
    assert "qzone" in (await post(bot, "bot", **scope))["sections"]
    assert "qzone" not in (await post(bot, "account", platform_id="qq"))["sections"]


async def test_only_own_posts_can_be_deleted(bot, space):
    ops, ctx = bot.app.ops["qq"], Ctx("qq", "", "", BOT)
    with pytest.raises(OpError):
        await bot.app.qzone.delete(ops, ctx, Post(MEMBER, "m1"))


async def test_tool(bot, space):
    event = await call_event(bot, SUPER)
    tool = bot.plugin.manage_bot
    seen = json.loads(await tool(event, "view_feed"))
    assert seen["posts"][0]["comments"][1].startswith("1.2 ")
    done = json.loads(await tool(event, "reply_feed", index="1.2", text="来了"))
    assert done["text"] == "来了"
    assert "view_feed" in await tool(event, "reply_feed", index="9.1")
    assert "写成" in await tool(event, "reply_feed", index="1")
    assert (
        json.loads(await tool(event, "comment_feed", index="2"))["text"] == "写得真好"
    )
    assert json.loads(await tool(event, "publish_feed", text="早"))["published"] == "早"
    assert "已删除" in await tool(event, "delete_feed")
    assert "QQ 号" in await tool(event, "view_feed", user_id="abc")
    assert "权限" in await tool(
        await call_event(bot, MEMBER), "publish_feed", text="早"
    )


async def test_login_follows_platform_restart(bot, space):
    """平台重启后换了实例，说说要用新实例重新登录。"""
    service = bot.app.qzone
    old = bot.app.ops["qq"]
    ctx = Ctx("qq", GROUP, GROUP, BOT)
    first = await service._zone(old, ctx)
    assert await service._zone(old, ctx) is first
    new = type(old)(old.inst, old.store)
    second = await service._zone(new, ctx)
    assert second is not first
    assert await service._zone(new, ctx) is second
