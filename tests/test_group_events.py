"""欢迎、退群、被踢、进群审核、宵禁、投票、违禁词与刷屏。"""

from __future__ import annotations

import asyncio
import io

import pytest
from conftest import ADMIN, GROUP, MEMBER, OTHER, SUPER, at, reply
from PIL import Image

STORE = ("qq", GROUP)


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


async def test_welcome_commands(bot):
    assert "已开启" in await bot.say(ADMIN, "/进群欢迎 开")
    assert bot.app.store.section(*STORE, "welcome")["enabled"]
    assert "用法" in await bot.say(ADMIN, "/进群欢迎 你好呀")
    await bot.say(ADMIN, "/退群通知 开")
    assert bot.app.store.section(*STORE, "leave")["enabled"]
    assert bot.app.store.section(*STORE, "kick")["enabled"]
    text = await bot.say(ADMIN, "/退群通知")
    assert "主动退群：开" in text
    assert "被踢出群：开" in text
    await bot.say(ADMIN, "/进群禁言 1小时")
    assert bot.app.store.section(*STORE, "welcome")["mute_time"] == 3600


# ---------- 进群审核 ----------


async def test_request_words(bot):
    await configure(
        bot, "join", switch=True, accept_words=["芝麻开门"], reject_words=["广告"]
    )
    await bot.request("55", "答案：芝麻开门", "a")
    assert bot.qq.named("set_group_add_request")[0]["approve"] is True
    await bot.request("56", "广告位招租", "b")
    call = bot.qq.named("set_group_add_request")[0]
    assert (call["approve"], call["flag"]) == (False, "b")


async def test_request_waits_for_human(bot):
    await configure(bot, "join", switch=True)
    await bot.request("55", "你好", "a")
    await bot.request("56", "你好", "b")
    assert not bot.qq.named("set_group_add_request")
    notice = bot.group_texts()[0]
    assert "56" in notice
    mid = bot.remember("10000", notice.replace("56", "55").replace("网友55", "网友55"))
    result = await bot.say(ADMIN, reply(mid), "/批准")
    assert bot.qq.named("set_group_add_request")[0]["flag"] == "a"
    assert "已同意" in result
    await bot.say(ADMIN, "/驳回 不认识")
    call = bot.qq.named("set_group_add_request")[0]
    assert (call["flag"], call["approve"], call["reason"]) == ("b", False, "不认识")


async def test_request_level_attempts_and_blacklist(bot):
    await configure(bot, "join", switch=True, min_level=30, max_time=2)
    await bot.request("55", "", "a")
    assert "等级" in bot.qq.named("set_group_add_request")[0]["reason"]
    await configure(bot, "join", min_level=0)
    bot.app.join._seen.clear()
    await bot.request("55", "", "b")
    bot.app.join._seen.clear()
    await bot.request("55", "", "c")
    assert bot.app.store.is_blocked(*STORE, "55")

    # 审核关着，黑名单也要生效
    await configure(bot, "join", switch=False)
    bot.app.join._seen.clear()
    await bot.request("55", "", "d")
    assert bot.qq.named("set_group_add_request")[0]["approve"] is False


async def test_hidden_level_is_not_rejected(bot):
    bot.qq.qq_level = 0
    await configure(bot, "join", switch=True, min_level=16)
    await bot.request("55", "", "a")
    assert not bot.qq.named("set_group_add_request")


async def test_join_commands(bot):
    await bot.say(ADMIN, "/进群审核 开")
    await bot.say(ADMIN, "/进群白词 甲 乙")
    await bot.say(ADMIN, "/进群白词 +丙 -甲")
    await bot.say(ADMIN, "/进群黑词 丁")
    await bot.say(ADMIN, "/未命中驳回 开")
    await bot.say(ADMIN, "/进群等级 16")
    await bot.say(ADMIN, "/进群次数 5")
    data = bot.app.store.section(*STORE, "join")
    assert data["accept_words"] == ["乙", "丙"]
    assert (data["switch"], data["no_match_reject"]) == (True, True)
    assert (data["min_level"], data["max_time"]) == (16, 5)
    await bot.say(ADMIN, "/进群黑名单 +12345 +67890")
    await bot.say(ADMIN, "/进群黑名单 -12345")
    assert list(bot.app.store.blacklist(*STORE)) == ["67890"]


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


async def test_builtin_words_and_commands(bot):
    await bot.say(ADMIN, "/内置禁词 开")
    word = next(iter(bot.app.guard.builtin().pattern.split("|")))
    await bot.say(MEMBER, word.replace("\\", ""))
    assert bot.qq.named("delete_msg")
    await bot.say(ADMIN, "/设置禁词 甲 乙")
    await bot.say(ADMIN, "/禁词禁言 0")
    await bot.say(ADMIN, "/刷屏禁言 5分钟")
    data = bot.app.store.section(*STORE, "guard")
    assert data["custom_ban_words"] == ["甲", "乙"]
    assert (data["word_ban_time"], data["spamming_ban_time"]) == (0, 300)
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


# ---------- 投票 ----------


async def test_vote(bot):
    await configure(bot, "vote", threshold=2)
    await bot.say(MEMBER, "/投票禁言 60 ", at(OTHER))
    assert "已经有" in await bot.say(MEMBER, "/投票禁言 ", at(OTHER))
    assert "1/2" in await bot.say(MEMBER, "/赞同禁言")
    assert "1/2" in await bot.say(MEMBER, "/赞同禁言")
    assert "投票通过" in await bot.say(ADMIN, "/赞同禁言")
    assert bot.qq.named("set_group_ban")[0]["duration"] == 60
    assert "没有进行中" in await bot.say(MEMBER, "/反对禁言")


async def test_old_vote_timer_does_not_settle_new_vote(bot):
    await configure(bot, "vote", threshold=1)
    await bot.say(MEMBER, "/投票禁言 60 ", at(OTHER))
    old = bot.app.vote._polls[STORE]
    await bot.say(MEMBER, "/反对禁言")
    await bot.say(MEMBER, "/投票禁言 60 ", at(OTHER))
    await bot.app.vote._expire(STORE, old, 0)
    assert STORE in bot.app.vote._polls


# ---------- 宵禁 ----------


@pytest.mark.parametrize(
    ("now", "active"), [("23:30", True), ("05:59", True), ("06:00", False)]
)
async def test_curfew_crosses_midnight(bot, monkeypatch, now, active):
    monkeypatch.setattr(bot.app.curfew, "now", lambda: now)
    await bot.say(ADMIN, "/开启宵禁 23:00 06:00")
    calls = bot.qq.named("set_group_whole_ban")
    assert bool(calls) is active
    assert bot.app.store.curfew(*STORE)["active"] is active


async def test_curfew_retries_and_releases(bot, monkeypatch):
    clock = {"now": "22:00"}
    monkeypatch.setattr(bot.app.curfew, "now", lambda: clock["now"])
    await bot.say(ADMIN, "/开启宵禁 23:00 06:00")
    clock["now"] = "23:00"
    bot.qq.fail["set_group_whole_ban"] = "掉线"
    await bot.app.curfew.tick()
    assert not bot.app.store.curfew(*STORE)["active"]
    bot.qq.fail.clear()
    await bot.app.curfew.tick()
    assert bot.app.store.curfew(*STORE)["active"]
    bot.qq.calls.clear()
    await bot.app.curfew.tick()
    assert not bot.qq.named("set_group_whole_ban")
    assert "取消" in await bot.say(ADMIN, "/关闭宵禁")
    assert bot.qq.named("set_group_whole_ban")[0]["enable"] is False
    assert bot.app.store.curfew(*STORE) is None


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


async def test_config_roundtrip(bot):
    text = await bot.say(ADMIN, "/群管配置")
    assert "刷屏禁言时长: 0" in text
    edited = text.replace("刷屏禁言时长: 0", "刷屏禁言时长: 90").replace(
        "自定义违禁词: ", "自定义违禁词: 甲 乙"
    )
    result = await bot.say(ADMIN, "/群管配置 " + edited)
    data = bot.app.store.section(*STORE, "guard")
    assert "刷屏禁言时长" in result
    assert (data["spamming_ban_time"], data["custom_ban_words"]) == (90, ["甲", "乙"])
    assert bot.app.store.own_sections(*STORE) == {"guard"}
    assert "机器人管理员" in await bot.say(ADMIN, "/群管配置 987654")
    # 管理员不能给自己提权
    assert "不能修改" in await bot.say(ADMIN, "/群管配置 权限·上管 / 下管: 成员")
    await bot.say(ADMIN, "/群管重置")
    assert not bot.app.store.own_sections(*STORE)
    assert "机器人管理员" in await bot.say(ADMIN, "/群管重置 all")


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
