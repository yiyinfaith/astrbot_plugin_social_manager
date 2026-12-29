"""私聊管理：回应规则、违禁与刷屏、指令权限和页面接口。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from astrbot.api.provider import ProviderRequest
from conftest import BOT, GROUP, MEMBER, OTHER, SUPER, main
from test_web_and_tools import post

from_chat = main.App.__init__.__globals__["ChatService"].__init__.__globals__
SCOPE = {"platform_id": "qq"}


@pytest.fixture
async def qq(bot):
    bot.qq.replies["get_friend_list"] = [
        {"user_id": int(MEMBER), "nickname": "小明"},
        {"user_id": 6, "nickname": "好友乙", "remark": "老乙"},
        {"user_id": int(BOT), "nickname": "机器人"},
        {"user_id": 2113929217, "nickname": "我的电脑"},
        {"user_id": 2113929218, "nickname": "我的手机"},
        {"user_id": 2113929219, "nickname": "我的Pad"},
    ]
    return bot.qq


async def save(bot, section, uid="", **config):
    result = await post(
        bot, "group/section", **SCOPE, chat_id=uid, section=section, config=config
    )
    assert result["own"], result


async def talk(bot, uid, text="你好"):
    """私聊一句，返回 (有没有被拦下, 机器人的回复)。"""
    reply = await bot.say(uid, text, group="")
    return bot.stopped, reply


async def test_private_chat_is_answered_by_default(bot, qq):
    assert await talk(bot, MEMBER) == (False, "")
    assert await talk(bot, OTHER) == (False, "")


async def test_default_and_single_settings(bot, qq):
    await save(bot, "chat", enabled=False, text="现在不方便")
    assert await talk(bot, MEMBER) == (True, "现在不方便")
    # 短时间内不重复提示
    assert await talk(bot, MEMBER) == (True, "")
    # 管理员不受限制
    assert (await talk(bot, SUPER))[0] is False
    await save(bot, "chat", MEMBER, enabled=True)
    assert (await talk(bot, MEMBER))[0] is False
    assert (await talk(bot, OTHER))[0] is True
    await post(bot, "group/reset", **SCOPE, chat_id=MEMBER)
    assert (await talk(bot, MEMBER))[0] is True


async def test_auditor_is_never_blocked(bot, qq):
    await save(bot, "chat", enabled=False)
    await bot.app.store.save_section("qq", "", "audit", {"users": [MEMBER]})
    assert (await talk(bot, MEMBER))[0] is False
    assert (await post(bot, "chat", **SCOPE, chat_id=MEMBER))["exempt"]
    assert not (await post(bot, "chat", **SCOPE, chat_id=OTHER))["exempt"]


async def test_friend_only(bot, qq):
    await save(bot, "chat", friend_only=True)
    assert (await talk(bot, MEMBER))[0] is False
    assert (await talk(bot, OTHER))[0] is True
    # 单独设置过的人不看是不是好友
    await save(bot, "chat", OTHER, enabled=True, friend_only=True)
    assert (await talk(bot, OTHER))[0] is False


async def test_friend_list_failure_keeps_answering(bot, qq):
    await save(bot, "chat", friend_only=True)
    qq.fail["get_friend_list"] = "坏了"
    assert (await talk(bot, OTHER))[0] is False


async def test_new_friend_is_recognized(bot, qq, monkeypatch):
    await save(bot, "chat", friend_only=True)
    assert (await talk(bot, OTHER))[0] is True
    qq.replies["get_friend_list"].append({"user_id": int(OTHER), "nickname": "小红"})
    # 刚查过时用缓存，过一会儿重新查
    assert (await talk(bot, OTHER))[0] is True
    monkeypatch.setitem(from_chat, "FRIENDS_RETRY", 0)
    assert (await talk(bot, OTHER))[0] is False


@pytest.mark.parametrize(
    ("now", "blocked"), [("23:30", True), ("06:59", True), ("07:00", False)]
)
async def test_quiet_hours(bot, qq, monkeypatch, now, blocked):
    clock = SimpleNamespace(now=lambda: SimpleNamespace(strftime=lambda _: now))
    monkeypatch.setitem(from_chat, "clock", clock)
    await save(bot, "chat", quiet=True, start="23:00", end="7:00")
    assert (await talk(bot, MEMBER))[0] is blocked


async def test_banned_word_pauses(bot, qq):
    await save(bot, "chat_guard", custom_ban_words=["坏话"], word_ban_time=600)
    stopped, text = await talk(bot, MEMBER, "这是坏话")
    assert stopped and "违禁词" in text and "10 分钟" in text
    # 暂停期间普通消息也不回应，重启后仍然有效
    assert await talk(bot, MEMBER) == (True, "")
    await bot.app.store.close()
    await bot.app.store.open()
    assert await talk(bot, MEMBER) == (True, "")
    row = (await post(bot, "chats", **SCOPE))["chats"][0]
    assert row["id"] == MEMBER and row["paused"]
    await post(bot, "chat/resume", **SCOPE, chat_id=MEMBER)
    assert (await talk(bot, MEMBER))[0] is False
    assert (await talk(bot, SUPER, "坏话"))[0] is False


async def test_word_without_pause_or_notice(bot, qq):
    await save(
        bot, "chat_guard", custom_ban_words=["坏话"], word_ban_time=0, notice=False
    )
    assert await talk(bot, MEMBER, "坏话") == (True, "")
    assert (await talk(bot, MEMBER))[0] is False


async def test_spam_pauses(bot, qq):
    await save(bot, "chat_guard", spamming_ban_time=60)
    assert [(await talk(bot, MEMBER))[0] for _ in range(3)] == [False, False, True]
    assert (await talk(bot, MEMBER))[0] is True
    # 各人分开计数，也不影响群聊
    assert (await talk(bot, OTHER))[0] is False


async def test_group_settings_do_not_leak_into_private(bot, qq):
    await bot.app.store.save_section("qq", "", "guard", {"custom_ban_words": ["坏话"]})
    assert (await talk(bot, MEMBER, "坏话"))[0] is False
    await save(bot, "chat", enabled=False)
    await bot.say(MEMBER, "你好")
    assert not bot.stopped


async def test_command_permission(bot, qq):
    # 没有权限时当作普通聊天
    assert await talk(bot, MEMBER, "/好友列表") == (False, "")
    await save(bot, "chat_perms", MEMBER, allow=["friend_list", "不存在", "approve"])
    stored = bot.app.store.section("qq", f"*chat:{MEMBER}", "chat_perms")
    assert stored["allow"] == ["friend_list"]
    stopped, text = await talk(bot, MEMBER, "/好友列表")
    assert stopped and "老乙" in text
    assert await talk(bot, MEMBER, "/群列表") == (False, "")
    assert await talk(bot, OTHER, "/好友列表") == (False, "")


async def test_tools_follow_command_permission(bot, qq):
    await save(bot, "chat_perms", MEMBER, allow=["friend_list"])
    removed = []
    tools = SimpleNamespace(remove_tool=removed.append)
    event = await bot.event(bot._payload(MEMBER, ["好友有谁"], "", 1))
    await bot.plugin.prepare_request(event, ProviderRequest(func_tool=tools))
    assert set(main.TOOL_COMMANDS) - set(removed) == {"manage_contact"}
    assert "老乙" in await bot.plugin.manage_contact(event, "list_friends")
    assert "权限" in await bot.plugin.manage_contact(event, "list_groups")
    assert "权限" in await bot.plugin.manage_contact(event, "delete_friend", "6")
    assert not qq.named("delete_friend")


async def test_chat_list_and_delete(bot, qq):
    await talk(bot, OTHER)
    await save(bot, "chat", "888", enabled=False)
    page = await post(bot, "chats", **SCOPE)
    rows = {r["id"]: r for r in page["chats"]}
    assert page["listed"] and set(rows) == {MEMBER, "6", OTHER, "888", *DEVICES}
    assert rows["6"]["friend"] and rows["6"]["name"] == "老乙"
    assert rows[OTHER]["friend"] is False and rows[OTHER]["name"] == "小红"
    assert rows["888"]["own"] == ["chat"]
    # 私聊的单独设置不能混进群列表
    assert "888" not in str(await post(bot, "groups", **SCOPE))
    await post(bot, "chat/delete", **SCOPE, chat_id="888")
    await post(bot, "chat/delete", **SCOPE, chat_id=OTHER)
    assert {r["id"] for r in (await post(bot, "chats", **SCOPE))["chats"]} == {
        MEMBER,
        "6",
        *DEVICES,
    }
    qq.fail["get_friend_list"] = "坏了"
    page = await post(bot, "chats", **SCOPE)
    assert not page["listed"] and page["chats"] == []


PHONE = "2113929218"
DEVICES = {"2113929217", PHONE, "2113929219"}


async def test_own_devices_are_only_shown(bot, qq):
    qq.names[PHONE] = "我的手机"
    await save(bot, "chat", friend_only=True)
    assert (await talk(bot, OTHER))[0] is True
    # 从自己的手机发来的消息照常回应，也能单独设置
    assert (await talk(bot, "2113929218"))[0] is False
    rows = {r["id"]: r for r in (await post(bot, "chats", **SCOPE))["chats"]}
    assert set(rows) == {MEMBER, "6", OTHER, *DEVICES}
    shown = [rows[uid] for uid in sorted(DEVICES)]
    assert [r["name"] for r in shown] == ["我的电脑", "我的手机", "我的Pad"]
    assert [r["device"] for r in shown] == ["desktop", "phone", "tablet"]
    # 头像按编号取会取到陌生人的
    assert all(r["avatar"] == "" and r["friend"] is None for r in shown)
    assert rows["6"]["device"] == "" and rows["6"]["avatar"]
    await save(bot, "chat", "2113929218", enabled=False)
    assert (await talk(bot, "2113929218"))[0] is True
    _, text = await talk(bot, SUPER, "/好友列表")
    assert "共 2 个好友" in text and "自己的设备：我的电脑、我的手机、我的Pad" in text
    assert "21139292" not in text


async def test_own_device_is_not_mistaken_for_the_stranger(bot, qq):
    """设备的编号和某个人的 QQ 号相同，没有明确指定那个人时不能动到 TA。"""
    ops = bot.app.ops["qq"]
    qq.names[PHONE] = "我的手机"
    await bot.app.store.save_section("qq", "", "chat_perms", {"allow": ["profile"]})
    assert "自己的设备" in await bot.say(PHONE, "/盒", group="")
    assert "不是好友" in await bot.say(SUPER, f"/删好友 {PHONE}", group="")
    assert not qq.named("delete_friend")
    page = {**SCOPE, "user_id": PHONE}
    assert "不是好友" in str(await post(bot, "account/friend/delete", **page))
    ctx = SimpleNamespace(platform_id="qq", group_id="", target="", self_id=BOT)
    pool = {await bot.app.relation.random_target(ops, ctx) for _ in range(200)}
    assert not {uid for _, uid in pool} & DEVICES
    # 从自己的手机对模型说「加我」
    event = await bot.event(bot._payload(PHONE, ["加我"], "", 1))
    call = SimpleNamespace(event=event, ops=ops, ctx=ctx, sender=PHONE)
    assert "自己的设备" in await bot.app.relation.tool_add(call, PHONE, "", "")
    assert not qq.named("send_packet")


async def test_the_stranger_can_be_used_normally(bot, qq):
    """明确指定那个 QQ 号时照常执行，加上以后就是普通好友。"""
    qq.replies["send_packet"] = ""
    assert "好友申请" in await bot.say(SUPER, f"/加好友 {PHONE} 你好", group="")
    assert qq.named("send_packet")
    qq.replies["get_friend_list"] = [
        {"user_id": int(MEMBER), "nickname": "小明"},
        {"user_id": int(PHONE), "nickname": "路人", "remark": "我的手机"},
    ]
    rows = {r["id"]: r for r in (await post(bot, "chats", **SCOPE))["chats"]}
    assert rows[PHONE]["friend"] and rows[PHONE]["avatar"]
    assert rows[PHONE]["device"] == "" and rows[PHONE]["name"] == "我的手机"
    assert PHONE in await bot.say(SUPER, "/好友列表", group="")
    await bot.say(SUPER, f"/推荐 {PHONE}", group="")
    sent = qq.named("send_private_msg")[0]["message"][0]["data"]
    assert sent == {"type": "qq", "id": PHONE}
    assert "已删除" in await bot.say(SUPER, f"/删好友 {PHONE}", group="")
    assert qq.named("delete_friend")


async def test_sections_stay_in_their_scope(bot, qq):
    store = bot.app.store
    for body in (
        {"chat_id": MEMBER, "section": "guard"},
        {"chat_id": MEMBER, "section": "audit"},
        {"group_id": GROUP, "section": "chat"},
        {"group_id": f"*chat:{MEMBER}", "section": "chat"},
    ):
        result = await post(bot, "group/section", **SCOPE, **body, config={})
        assert result["status"] == "error"
    # 没选群或私聊时不能把平台默认清掉
    assert (await post(bot, "group/reset", **SCOPE))["status"] == "error"
    bad = {"quiet": True, "start": "25:00"}
    result = await post(bot, "group/section", **SCOPE, section="chat", config=bad)
    assert result["status"] == "error"

    await save(bot, "chat", enabled=False)
    await save(bot, "chat", MEMBER, enabled=True)
    await store.save_section("qq", GROUP, "guard", {"word_ban_time": 5})
    await post(bot, "default/reset", **SCOPE, kind="group")
    assert not store.own_sections("qq", GROUP)
    assert store.own_sections("qq", f"*chat:{MEMBER}")
    await post(bot, "default/reset", **SCOPE, kind="chat")
    assert not store.own_sections("qq", f"*chat:{MEMBER}")
    assert store.section("qq", f"*chat:{MEMBER}", "chat")["enabled"] is False
    assert (await post(bot, "default/reset", **SCOPE))["status"] == "error"

    page = await post(bot, "chat", **SCOPE)
    assert set(page["sections"]) == {
        "chat",
        "chat_guard",
        "chat_stats",
        "chat_broadcast",
        "chat_perms",
        "chat_cua",
        "chat_billing",
    }
    assert page["sections"]["chat"]["own"] and page["chat_id"] == ""
    await store.copy_defaults("qq", "other")
    assert "chat" in store.own_sections("other", "")


async def test_private_stats(bot, qq):
    """私聊只统计条数，不会混进群列表。"""
    for text in ("你好", "在吗", "/社交帮助"):
        await talk(bot, MEMBER, text)
    rows = {x["id"]: x for x in (await post(bot, "chats", **SCOPE))["chats"]}
    assert rows[MEMBER]["today"] == rows[MEMBER]["total"] == 2
    assert rows["6"]["today"] == 0
    listed = (await post(bot, "groups", **SCOPE))["groups"]
    assert all(not x["id"].startswith("*") for x in listed)
    result = await post(bot, "stats/chat", **SCOPE, chat_id=MEMBER)
    assert (result["total"], result["active_days"]) == (2, 1)
    assert result["chart"][-1]["count"] == 2
    assert (await post(bot, "stats/chat/clear", **SCOPE, chat_id=MEMBER))["count"] == 2
    await save(bot, "chat_stats", MEMBER, enabled=False)
    await talk(bot, MEMBER)
    assert (await post(bot, "stats/chat", **SCOPE, chat_id=MEMBER))["total"] == 0
    await talk(bot, OTHER)
    await post(bot, "chat/delete", **SCOPE, chat_id=OTHER)
    assert (await post(bot, "stats/chat", **SCOPE, chat_id=OTHER))["total"] == 0
