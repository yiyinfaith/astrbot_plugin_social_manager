"""欢迎、退群、被踢、进群审核、宵禁、违禁词与刷屏。"""

from __future__ import annotations

import asyncio
import importlib
import io
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import ADMIN, GROUP, MEMBER, OTHER, PACKAGE, SUPER, at, main, reply
from PIL import Image
from test_web_and_tools import post

STORE = ("qq", GROUP)
curfew_module = importlib.import_module(f"{PACKAGE}.core.services.curfew")
store_module = importlib.import_module(f"{PACKAGE}.core.store")
Ctx = importlib.import_module(f"{PACKAGE}.core.platforms.base").Ctx


async def configure(bot, section, gid=GROUP, **values):
    data = bot.app.store.section("qq", gid, section)
    await bot.app.store.save_section("qq", gid, section, {**data, **values})


def picture(color="red") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, "PNG")
    return buffer.getvalue()


# ---------- 欢迎与退群 ----------


async def test_welcome_with_text_and_image(bot):
    ref = await bot.app.images.save(picture())
    await configure(
        bot, "welcome", enabled=True, text="欢迎{nickname}到{group_name}", images=[ref]
    )
    await bot.notice("group_increase", MEMBER, sub_type="approve", operator_id=2)
    assert bot.group_texts() == ["[@3] 欢迎小 明到测试群[图片]"]
    # 通知类事件不能拦下，其他插件也要用
    assert bot.qq.named("send_group_msg")[0]["self_id"] == 10000


async def test_welcome_is_deduplicated_and_off_by_default(bot):
    await bot.notice("group_increase", MEMBER)
    assert bot.group_texts() == []
    await configure(bot, "welcome", enabled=True, at=False, text="hi", images=[])
    await bot.notice("group_increase", OTHER)
    first = bot.group_texts()
    await bot.notice("group_increase", OTHER)
    assert first == ["hi"]
    assert bot.group_texts() == []


async def test_leave_and_kick_are_separate(bot):
    await configure(bot, "leave", enabled=True, text="{nickname}走了")
    await bot.notice("group_decrease", OTHER, sub_type="kick", operator_id=2)
    assert bot.group_texts() == []
    await bot.notice("group_decrease", MEMBER, sub_type="leave", operator_id=3)
    assert bot.group_texts() == ["小 明走了"]

    bot.app.greet._seen.clear()
    await configure(bot, "leave", enabled=False)
    await configure(bot, "kick", enabled=True, text="{username}被{operator_name}踢了")
    await bot.notice("group_decrease", MEMBER, sub_type="leave", operator_id=3)
    assert bot.group_texts() == []
    bot.app.greet._seen.clear()
    await bot.notice("group_decrease", MEMBER, sub_type="kick", operator_id=2)
    assert bot.group_texts() == ["小 明被管理踢了"]


async def test_leave_and_kick_show_name_when_member_info_is_blank(bot):
    """SnowLuma 查询已退群的人时返回一份空资料，不报错。"""
    gone = {MEMBER, OTHER}

    def info(params):
        uid = str(params["user_id"])
        if uid not in gone:
            return bot.qq.member(uid)
        blank = {"nickname": "", "card": "", "join_time": 0, "last_sent_time": 0}
        return {"user_id": int(uid), "level": "0", "role": "member", **blank}

    bot.qq.replies["get_group_member_info"] = info
    await configure(bot, "leave", enabled=True, text="{nickname}走了")
    await configure(bot, "kick", enabled=True, text="{nickname}被{operator_name}踢了")
    await bot.notice("group_decrease", MEMBER, sub_type="leave", operator_id=3)
    assert bot.group_texts() == ["小 明走了"]
    await bot.notice("group_decrease", OTHER, sub_type="kick", operator_id=2)
    assert bot.group_texts() == ["小红被管理踢了"]

    ops, ctx = bot.app.ops["qq"], Ctx("qq", GROUP, GROUP, "10000")
    assert (await ops.member(ctx, MEMBER)).role == ""
    assert (await ops.member(ctx, ADMIN)).role == "admin"
    assert (await ops.profile(ctx, MEMBER))[1] == {}


async def test_leave_block_and_join_mute(bot):
    await configure(bot, "leave", block=True)
    await configure(bot, "welcome", mute_time=600)
    await bot.notice("group_increase", MEMBER)
    assert bot.qq.named("set_group_ban")[0]["duration"] == 600
    await bot.notice("group_decrease", MEMBER, sub_type="leave", operator_id=3)
    assert bot.app.store.is_blocked(*STORE, MEMBER)


async def test_unknown_placeholder_and_braces_do_not_crash(bot):
    await configure(bot, "welcome", enabled=True, at=False, text="{oops} { {nickname}")
    await bot.notice("group_increase", MEMBER)
    assert bot.group_texts() == ["{oops} { 小 明"]


async def test_platform_default_applies_until_group_overrides(bot):
    await configure(bot, "welcome", gid="", enabled=True, at=False, text="默认")
    await bot.notice("group_increase", MEMBER)
    assert bot.group_texts() == ["默认"]
    await configure(bot, "welcome", enabled=True, at=False, text="本群")
    await bot.notice("group_increase", OTHER)
    assert bot.group_texts() == ["本群"]


REMOVED = (
    "/群管配置",
    "/群管重置",
    "/设置禁词 甲",
    "/内置禁词 开",
    "/禁词禁言 0",
    "/刷屏禁言 60",
    "/投票禁言 60",
    "/赞同禁言",
    "/反对禁言",
    "/进群审核 开",
    "/进群白词 甲",
    "/进群黑词 甲",
    "/未命中驳回 开",
    "/进群等级 10",
    "/进群次数 5",
    "/进群黑名单 +123",
    "/进群禁言 60",
    "/进群欢迎 开",
    "/退群通知 开",
    "/退群拉黑 开",
)


@pytest.mark.parametrize("text", REMOVED)
async def test_config_commands_are_removed(bot, text):
    """配置只在插件页面里改，这些指令不再响应。"""
    assert not await bot.say(ADMIN, text)
    assert not bot.app.store.own_sections(*STORE)
    assert not bot.app.store.blacklist(*STORE)
    assert not bot.qq.calls
    names = {c.name for c in main.COMMANDS.values()}
    assert text[1:].split()[0] not in names


# ---------- 进群审核 ----------


async def test_request_words(bot):
    await configure(bot, "join", accept_words=["芝麻开门"], reject_words=["广告"])
    await bot.request("55", "答案：芝麻开门", "a")
    assert bot.qq.named("set_group_add_request")[0]["approve"] is True
    await bot.request("56", "广告位招租", "b")
    call = bot.qq.named("set_group_add_request")[0]
    assert (call["approve"], call["flag"]) == (False, "b")


async def test_request_waits_for_human(bot):
    await bot.request("55", "你好", "a")
    await bot.request("56", "你好", "b")
    assert not bot.qq.named("set_group_add_request")
    notice = bot.group_texts()[0]
    assert "56" in notice
    second = bot.remember("10000", notice)
    mid = bot.remember("10000", notice.replace("56", "55"))
    result = await bot.say(ADMIN, reply(mid), "/同意")
    assert bot.qq.named("set_group_add_request")[0]["flag"] == "a"
    assert "已同意" in result
    await bot.say(ADMIN, reply(second), "/拒绝 不认识")
    call = bot.qq.named("set_group_add_request")[0]
    assert (call["flag"], call["approve"], call["reason"]) == ("b", False, "不认识")


async def test_request_level_attempts_and_blacklist(bot):
    await configure(bot, "join", min_level=30, max_time=2)
    await bot.request("55", "", "a")
    assert "等级" in bot.qq.named("set_group_add_request")[0]["reason"]
    await configure(bot, "join", min_level=0)
    bot.app.join._seen.clear()
    await bot.request("55", "", "b")
    bot.app.join._seen.clear()
    await bot.request("55", "", "c")
    assert bot.app.store.is_blocked(*STORE, "55")

    # 拉黑以后再申请
    bot.app.join._seen.clear()
    await bot.request("55", "", "d")
    assert bot.qq.named("set_group_add_request")[0]["approve"] is False


async def test_hidden_level_is_not_rejected(bot):
    bot.qq.qq_level = 0
    await configure(bot, "join", min_level=16)
    await bot.request("55", "", "a")
    assert not bot.qq.named("set_group_add_request")


# ---------- 违禁与刷屏 ----------


async def test_banned_word(bot):
    await configure(bot, "guard", custom_ban_words=["Spam"], word_ban_time=300)
    await bot.say(MEMBER, "买 sPAm 吗")
    assert bot.qq.named("delete_msg")[0]["message_id"] == bot._mid
    assert bot.qq.named("set_group_ban")[0]["duration"] == 300
    assert bot.stopped
    await bot.say(ADMIN, "spam")
    assert not bot.qq.named("delete_msg")
    await bot.say(MEMBER, "正常聊天")
    assert not bot.qq.named("delete_msg")


async def test_builtin_words_and_recall_only(bot):
    await configure(bot, "guard", builtin_ban=True)
    word = next(iter(bot.app.guard.builtin().pattern.split("|")))
    await bot.say(MEMBER, word.replace("\\", ""))
    assert bot.qq.named("delete_msg")
    await configure(bot, "guard", custom_ban_words=["甲", "乙"], word_ban_time=0)
    await bot.say(MEMBER, "甲")
    assert bot.qq.named("delete_msg")
    assert not bot.qq.named("set_group_ban")


async def test_spam(bot):
    await configure(bot, "guard", spamming_ban_time=60)
    for _ in range(2):
        await bot.say(MEMBER, "刷")
        assert not bot.qq.named("set_group_ban")
    assert "刷屏" in await bot.say(MEMBER, "刷")
    assert bot.qq.named("set_group_ban")[0]["duration"] == 60
    for _ in range(4):
        await bot.say(ADMIN, "刷")
    assert not bot.qq.named("set_group_ban")


# ---------- 宵禁 ----------


@pytest.fixture
def clock(bot, monkeypatch):
    """控制宵禁用到的时间，go("06:00") 前进到下一个 06:00。"""
    state = SimpleNamespace(at=datetime(2026, 1, 1, 20, 0))
    monkeypatch.setattr(bot.app.curfew, "_clock", lambda: state.at)
    monkeypatch.setattr(
        curfew_module, "time", SimpleNamespace(time=lambda: state.at.timestamp())
    )

    def go(text):
        hour, minute = map(int, text.split(":"))
        at = state.at.replace(hour=hour, minute=minute)
        if at < state.at:
            at += timedelta(days=1)
        state.at = at
        bot.qq.calls.clear()

    return go


def whole_bans(bot):
    return [c["enable"] for c in bot.qq.named("set_group_whole_ban")]


@pytest.mark.parametrize(
    ("now", "active"), [("23:30", True), ("05:59", True), ("06:00", False)]
)
async def test_curfew_crosses_midnight(bot, monkeypatch, now, active):
    monkeypatch.setattr(bot.app.curfew, "now", lambda: now)
    await bot.app.curfew.set(*STORE, "23:00", "06:00")
    assert bool(whole_bans(bot)) is active
    assert bot.app.store.curfew(*STORE)["active"] is active


async def test_curfew_retries_and_releases(bot, clock):
    await bot.app.curfew.set(*STORE, "23:00", "06:00")
    clock("23:00")
    bot.qq.fail["set_group_whole_ban"] = "掉线"
    await bot.app.curfew.tick()
    assert not bot.app.store.curfew(*STORE)["active"]
    bot.qq.fail.clear()
    await bot.app.curfew.tick()
    assert bot.app.store.curfew(*STORE)["active"]
    bot.qq.calls.clear()
    await bot.app.curfew.tick()
    assert not whole_bans(bot)
    clock("06:00")
    await bot.app.curfew.tick()
    assert whole_bans(bot) == [False]
    await bot.app.curfew.clear(*STORE)
    assert bot.app.store.curfew(*STORE) is None


async def test_curfew_on_without_schedule(bot, clock):
    assert "关闭宵禁" in await bot.say(ADMIN, "/开启宵禁")
    assert whole_bans(bot) == [True]
    clock("06:00")
    await bot.app.curfew.tick()
    assert not whole_bans(bot)
    # 没有每日时段，页面上不显示
    assert bot.app.store.schedule(*STORE) is None
    assert "已解除" in await bot.say(ADMIN, "/关闭宵禁")
    assert whole_bans(bot) == [False]
    assert bot.app.store.curfew(*STORE) is None
    assert "当前没有宵禁" in await bot.say(ADMIN, "/关闭宵禁")
    assert not whole_bans(bot)


async def test_curfew_on_lasts_until_schedule_end(bot, clock):
    await bot.app.curfew.set(*STORE, "23:00", "06:00")
    assert not whole_bans(bot)
    assert "至 06:00" in await bot.say(ADMIN, "/开启宵禁")
    assert whole_bans(bot) == [True]
    clock("23:30")
    await bot.app.curfew.tick()
    assert not whole_bans(bot)
    clock("06:00")
    await bot.app.curfew.tick()
    assert whole_bans(bot) == [False]
    data = bot.app.store.curfew(*STORE)
    assert (data["start"], data["active"], data["hold"]) == ("23:00", False, None)
    clock("23:00")
    await bot.app.curfew.tick()
    assert whole_bans(bot) == [True]


async def test_curfew_off_skips_this_time(bot, clock):
    await bot.app.curfew.set(*STORE, "23:00", "06:00")
    clock("23:00")
    await bot.app.curfew.tick()
    assert whole_bans(bot) == [True]
    assert "下次 23:00" in await bot.say(ADMIN, "/关闭宵禁")
    assert whole_bans(bot) == [False]
    clock("23:30")
    await bot.app.curfew.tick()
    assert not whole_bans(bot)
    clock("06:00")
    await bot.app.curfew.tick()
    assert not whole_bans(bot)
    assert bot.app.store.curfew(*STORE)["hold"] is None
    clock("23:00")
    await bot.app.curfew.tick()
    assert whole_bans(bot) == [True]


async def test_curfew_on_takes_no_times(bot):
    assert "插件页面" in await bot.say(ADMIN, "/开启宵禁 23:00 06:00")
    assert not whole_bans(bot)
    assert bot.app.store.curfew(*STORE) is None
    assert "权限" in await bot.say(MEMBER, "/开启宵禁")
    assert not whole_bans(bot)


async def test_old_curfew_table_is_upgraded(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE curfews (platform_id TEXT NOT NULL, group_id TEXT NOT NULL,"
            " start_time TEXT NOT NULL, end_time TEXT NOT NULL,"
            " active INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (platform_id, group_id))"
        )
        db.execute("INSERT INTO curfews VALUES ('qq', '1', '23:00', '06:00', 1)")
    store = store_module.Store(path)
    await store.open()
    try:
        assert store.curfew("qq", "1") == {
            "start": "23:00",
            "end": "06:00",
            "active": True,
            "hold": None,
            "until": 0,
        }
        await store.save_curfew("qq", "1", "23:00", "06:00", True, True, 5)
        assert store.curfew("qq", "1")["until"] == 5
    finally:
        await store.close()


# ---------- 群文件、成员、配置 ----------


async def test_files(bot, tmp_path):
    bot.qq.replies["get_group_root_files"] = {
        "folders": [{"folder_id": "/d", "folder_name": "资料"}],
        "files": [{"file_id": "/f", "file_name": "a.txt", "busid": 1, "file_size": 9}],
    }
    bot.qq.replies["get_group_files_by_folder"] = {
        "folders": [],
        "files": [{"file_id": "/x", "file_name": "b.txt", "busid": 2}],
    }
    assert "1. 📁 资料\n2. 📄 a.txt" in await bot.say(MEMBER, "/查看群文件")
    assert "b.txt" in await bot.say(MEMBER, "/查看群文件 资料")
    assert "大小" in await bot.say(MEMBER, "/查看群文件 2")
    await bot.say(ADMIN, "/删除群文件 资料/b.txt")
    assert bot.qq.named("delete_group_file")[0]["file_id"] == "/x"
    source = tmp_path / "pic.png"
    source.write_bytes(picture())
    mid = bot.remember(
        MEMBER, {"type": "image", "data": {"file": source.as_uri(), "url": ""}}
    )
    text = await bot.say(MEMBER, reply(mid), "/上传群文件 资料/图")
    call = bot.qq.named("upload_group_file")[0]
    assert "已上传「资料/图.jpg」" in text
    assert call["file"].startswith("base64://")
    assert call["folder_id"] == "/d"


async def test_members_and_clean(bot, monkeypatch):
    async def broken(*_):
        raise OSError("渲染服务不可用")

    bot.app.render = broken
    text = await bot.say(MEMBER, "/群友信息")
    assert "小红" in text
    await bot.say(SUPER, "/禁言 1 ", at(MEMBER))
    call = type("C", (), {})()
    event = await bot.event(bot._payload(ADMIN, ["x"], GROUP, 1))
    ops = bot.app.ops["qq"]
    call.ops, call.event, call.ctx = ops, event, ops.context(event)
    found = await bot.app.members.inactive(call, 30, 99)
    assert {m.user_id for m in found} == {MEMBER, OTHER}


async def test_config_survives_restart(bot, tmp_path):
    from conftest import Harness

    await configure(bot, "welcome", enabled=True, text="你好")
    await bot.app.store.block(*STORE, "55", "测试")
    await bot.plugin.terminate()
    again = Harness(tmp_path)
    await again.start()
    assert again.app.store.section(*STORE, "welcome")["text"] == "你好"
    assert again.app.store.is_blocked(*STORE, "55")
    await again.plugin.terminate()
    await bot.app.store.open()


async def test_concurrent_saves(bot):
    await asyncio.gather(
        *(
            bot.app.store.set_field("qq", str(g), "guard", "builtin_ban", True)
            for g in range(30)
        )
    )
    assert len(bot.app.store.stored_group_ids("qq")) >= 30


async def test_welcome_delay_per_group(bot, monkeypatch):
    waits = []

    async def sleep(seconds, *_):
        waits.append(seconds)

    module = type(bot.app.greet).__module__
    monkeypatch.setattr(f"{module}.asyncio", SimpleNamespace(sleep=sleep))
    scope = {"platform_id": "qq", "section": "welcome"}
    config = {"enabled": True, "text": "hi", "delay": 3}
    await post(bot, "group/section", **scope, group_id="", config=config)
    await bot.notice("group_increase", "901")
    config["delay"] = 0.5
    await post(bot, "group/section", **scope, group_id=GROUP, config=config)
    await bot.notice("group_increase", "902")
    assert waits == [3, 0.5]
    for bad in (-1, 61, "abc", True, "nan"):
        config["delay"] = bad
        result = await post(
            bot, "group/section", **scope, group_id=GROUP, config=config
        )
        assert result["status"] == "error"
