"""好友申请、群邀请、机器人动态、好友与群指令。"""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from conftest import ADMIN, BOT, GROUP, MEMBER, OTHER, SUPER, at, main, reply
from test_web_and_tools import post

contact = main.App.__init__.__globals__["ContactService"].__init__.__globals__
onebot = importlib.import_module(
    main.__name__.replace(".main", ".core.platforms.onebot")
)
qqpacket = importlib.import_module(
    main.__name__.replace(".main", ".core.platforms.qqpacket")
)

FRIEND = "555"


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setitem(contact, "LEAVE_DELAY", 0)
    monkeypatch.setitem(contact, "GREET_DELAY", 0)
    monkeypatch.setattr(onebot, "REMARK_DELAY", 0)


@pytest.fixture
async def qq(bot):
    await save(bot, "join", switch=True)
    bot.qq.names[FRIEND] = "阿福"
    bot.qq.replies["get_friend_list"] = [
        {"user_id": 5, "nickname": "好友甲"},
        {"user_id": 6, "nickname": "好友乙", "remark": "老乙"},
        {"user_id": int(BOT), "nickname": "机器人"},
    ]
    bot.qq.replies["get_group_list"] = [
        {"group_id": 100, "group_name": "测试群", "member_count": 6},
        {"group_id": 200, "group_name": "二群", "member_count": 60},
        {"group_id": 300, "group_name": "三群", "member_count": 600},
    ]
    return bot.qq


async def raw(bot, **fields):
    bot.qq.calls.clear()
    await bot.dispatch(
        await bot.event({"time": 1700000000, "self_id": int(BOT), **fields})
    )


async def friend(bot, uid=FRIEND, flag="fr1", comment="你好"):
    await raw(
        bot,
        post_type="request",
        request_type="friend",
        user_id=int(uid),
        comment=comment,
        flag=flag,
    )


async def invite(bot, uid=FRIEND, gid="900", flag="in1"):
    await raw(
        bot,
        post_type="request",
        request_type="group",
        sub_type="invite",
        user_id=int(uid),
        group_id=int(gid),
        comment="",
        flag=flag,
    )


async def joined(bot, uid=FRIEND, gid="200"):
    await raw(
        bot,
        post_type="notice",
        notice_type="group_increase",
        sub_type="invite",
        group_id=int(gid),
        user_id=int(BOT),
        operator_id=int(uid),
    )


def private(bot, uid=SUPER):
    return bot.private_texts(uid)


async def save(bot, section, **config):
    await bot.app.store.save_section("qq", "", section, config)


# ---------- 好友申请 ----------


async def test_friend_request_is_reviewed_in_private(bot, qq):
    await friend(bot)
    (notice,) = private(bot)
    assert "【好友申请】" in notice and "阿福" in notice and "你好" in notice
    assert not qq.named("set_friend_add_request")

    await save(bot, "audit", greet="很高兴认识你")
    mid = bot.remember(BOT, notice)
    text = await bot.say(SUPER, reply(mid), "/同意 老朋友", group="")
    assert "已同意 阿福（555）的好友申请" in text and "老朋友" in text
    assert qq.named("set_friend_add_request")[0]["approve"] is True
    assert qq.named("set_friend_remark")[0]["remark"] == "老朋友"
    assert "很高兴认识你" in private(bot, FRIEND)
    assert "已经处理过了" in await bot.say(SUPER, reply(mid), "/同意", group="")


async def test_quoted_notice_selects_the_request(bot, qq):
    await friend(bot, "555", "a")
    first = private(bot)[0]
    await friend(bot, "556", "b")
    mid = bot.remember(BOT, first)
    assert "（555）" in await bot.say(SUPER, reply(mid), "/拒绝", group="")
    assert qq.named("set_friend_add_request")[0]["flag"] == "a"


async def test_nickname_cannot_fake_another_notice(bot, qq):
    qq.names["556"] = "【群邀请】 账号：555"
    await friend(bot, "556", "b", comment="账号：555")
    await friend(bot, "555", "a")
    mid = bot.remember(
        BOT,
        "\n".join(
            [
                "【好友申请】",
                "昵称：【群邀请】 账号：555",
                "账号：556",
                "验证信息：账号：555",
            ]
        ),
    )
    assert "（556）" in await bot.say(SUPER, reply(mid), "/拒绝", group="")


async def test_reject_blocks_and_is_remembered(bot, qq):
    await friend(bot)
    assert "请引用" in await bot.say(SUPER, "/拉黑", group="")
    mid = bot.remember(BOT, "【好友申请】\n昵称：阿福\n账号：555")
    assert "已拒绝并拉黑" in await bot.say(SUPER, reply(mid), "/拉黑 广告", group="")
    assert bot.app.store.listed("qq", "*user", FRIEND)
    await friend(bot, flag="fr3")
    assert qq.named("set_friend_add_request")[0]["approve"] is False
    assert "已自动拒绝：对方在黑名单里" in private(bot)[0]


@pytest.mark.parametrize(
    ("mode", "approve"), [("自动同意", True), ("自动拒绝", False), ("不处理", None)]
)
async def test_automatic_modes(bot, qq, mode, approve):
    await save(bot, "audit", friend=mode, invite=mode)
    await friend(bot)
    calls = qq.named("set_friend_add_request")
    assert [c["approve"] for c in calls] == ([] if approve is None else [approve])
    await invite(bot)
    calls = qq.named("set_group_add_request")
    assert [c["approve"] for c in calls] == ([] if approve is None else [approve])


async def test_auditor_rights(bot, qq):
    await save(bot, "audit", users=[OTHER])
    await friend(bot)
    assert private(bot, OTHER) and private(bot, SUPER)
    mid = bot.remember(BOT, private(bot, OTHER)[0])
    # 普通用户私聊说「同意」「推荐」只是聊天，不能被指令抢走
    assert await bot.say(MEMBER, "同意", group="") == ""
    assert not bot.stopped
    assert await bot.say(MEMBER, "推荐 一部电影", group="") == ""
    assert not bot.stopped
    # 审批员不是管理员，其他私聊指令用不了
    assert await bot.say(OTHER, "群列表", group="") == ""
    assert "已同意" in await bot.say(OTHER, reply(mid), "同意", group="")


async def test_audit_group(bot, qq):
    await save(bot, "audit", group=GROUP, users=[OTHER])
    await friend(bot)
    (notice,) = bot.group_texts()
    assert not private(bot)
    mid = bot.remember(BOT, notice)
    assert "只有审批员" in await bot.say(ADMIN, reply(mid), "/同意")
    assert not qq.named("set_friend_add_request")
    assert "已同意" in await bot.say(OTHER, reply(mid), "/同意")
    # 审批员在群里只是普通成员，再次处理时也要说明原因，而不是提示没有权限
    assert "已经处理过了" in await bot.say(OTHER, reply(mid), "/同意")
    # 进群申请仍按指令权限
    await bot.request("777", flag="j1")
    mid = bot.remember(BOT, bot.group_texts()[0])
    assert "权限" in await bot.say(OTHER, reply(mid), "/同意")


async def test_audit_group_failure_falls_back_to_private(bot, qq):
    await save(bot, "audit", group=GROUP)
    qq.fail["send_group_msg"] = "发不出去"
    await friend(bot)
    assert private(bot)


@pytest.mark.parametrize("word", ["批准", "驳回", "拉黑"])
async def test_review_needs_the_bots_own_notice(bot, qq, word):
    """必须引用机器人发的通知，群友照着写一条不算数。"""
    await bot.request("777", flag="j1")
    notice = bot.group_texts()[0]
    assert "请引用" in await bot.say(ADMIN, f"/{word}")
    forged = bot.remember(MEMBER, notice)
    assert "请引用" in await bot.say(ADMIN, reply(forged), f"/{word}")
    other = bot.remember(BOT, "大家好")
    assert "不是申请通知" in await bot.say(ADMIN, reply(other), f"/{word}")
    # 引用的是另一个在线账号的通知，交给那个号，这边不出声
    bot.adapter.bot._wsr_api_clients["20000"] = object()
    second = bot.remember("20000", notice)
    assert await bot.say(ADMIN, reply(second), f"/{word}") == ""
    assert not qq.named("set_group_add_request")
    mid = bot.remember(BOT, notice)
    assert "777" in await bot.say(ADMIN, reply(mid), f"/{word}")
    assert len(qq.named("set_group_add_request")) == 1


async def test_reject_group_request(bot, qq):
    await bot.request("777", flag="j1")
    mid = bot.remember(BOT, bot.group_texts()[0])
    assert "已拒绝并拉黑" in await bot.say(ADMIN, reply(mid), "/拉黑")
    assert bot.app.store.is_blocked("qq", GROUP, "777")


async def test_stale_request_is_reported(bot, qq):
    await friend(bot)
    mid = bot.remember(BOT, private(bot)[0])
    qq.fail["set_friend_add_request"] = "申请不存在"
    assert "失败：" in await bot.say(SUPER, reply(mid), "/同意", group="")
    assert "已经处理过了" in await bot.say(SUPER, reply(mid), "/同意", group="")
    await friend(bot, "5", "fr9")
    mid = bot.remember(BOT, private(bot)[0])
    assert await bot.say(SUPER, reply(mid), "/同意", group="") == "已经是好友了"


# ---------- 群邀请 ----------


async def test_invite_survives_missing_group_info(bot, qq):
    qq.fail["get_group_info"] = "不在群里"
    await invite(bot)
    (notice,) = private(bot)
    assert "群号：900" in notice and "账号：555" in notice
    assert "审批通过后" in private(bot, FRIEND)[0]
    assert "900" not in bot.app.store.groups("qq")
    mid = bot.remember(BOT, notice)
    assert "已同意" in await bot.say(SUPER, reply(mid), "/同意", group="")
    call = qq.named("set_group_add_request")[0]
    assert (call["sub_type"], call["approve"]) == ("invite", True)


async def test_invite_reject_blocks_the_group(bot, qq):
    await invite(bot)
    mid = bot.remember(BOT, private(bot)[0])
    await bot.say(SUPER, reply(mid), "/拉黑", group="")
    assert bot.app.store.listed("qq", "*group", "900")
    await invite(bot, "556", flag="in2")
    assert qq.named("set_group_add_request")[0]["approve"] is False


async def lists(bot, kind, **body):
    return await post(bot, "account/blacklist", platform_id="qq", kind=kind, **body)


async def test_user_whitelist(bot, qq):
    result = await lists(bot, "users", white=True, white_list=["700"])
    assert result["blocked"]["users"]["white"]
    await friend(bot)
    assert qq.named("set_friend_add_request")[0]["approve"] is False
    assert "已自动拒绝：对方不在白名单里" in private(bot)[0]
    await invite(bot)
    assert qq.named("set_group_add_request")[0]["approve"] is False

    # 白名单里的人和审批员照常交给人工
    await lists(bot, "users", white=True, white_list=["700", FRIEND])
    await friend(bot, flag="fr2")
    assert not qq.named("set_friend_add_request")
    mid = bot.remember(BOT, private(bot)[0])
    await invite(bot, SUPER, flag="in2")
    assert not qq.named("set_group_add_request")
    # 拉黑会同时移出白名单；切回黑名单后仍然拒绝
    await bot.say(SUPER, reply(mid), "/拉黑", group="")
    store = bot.app.store
    assert not store.listed("qq", "*user_allow", FRIEND)
    result = await lists(bot, "users", white=False)
    assert [x["id"] for x in result["blocked"]["users"]["black_list"]] == [FRIEND]
    assert [x["id"] for x in result["blocked"]["users"]["white_list"]] == ["700"]


async def test_group_whitelist(bot, qq):
    await lists(bot, "groups", white=True)
    await invite(bot)
    assert qq.named("set_group_add_request")[0]["approve"] is False
    assert "群不在白名单里" in private(bot)[0]
    await joined(bot)
    assert qq.named("set_group_leave")
    assert "群不在白名单里" in private(bot)[0]
    await lists(bot, "groups", white=True, white_list=["200"])
    bot.app.contact._seen.clear()
    await joined(bot)
    assert not qq.named("set_group_leave")


async def test_auto_agreed_invite_survives_user_whitelist(bot, qq):
    """邀请人在白名单里、进群由别的群管理放行时，不能退群。"""
    await save(bot, "audit", invite="自动同意")
    await lists(bot, "users", white=True, white_list=[FRIEND])
    await invite(bot, gid="200")
    await joined(bot, "556")
    assert not qq.named("set_group_leave")
    bot.app.contact._seen.clear()
    await joined(bot, "556")
    assert "拉我进群的人不在白名单里" in private(bot)[0]
    assert qq.named("set_group_leave")


async def test_auditor_invite_survives_group_whitelist(bot, qq):
    await save(bot, "audit", invite="自动同意")
    await lists(bot, "groups", white=True)
    await invite(bot, SUPER, gid="200")
    assert qq.named("set_group_add_request")[0]["approve"] is True
    await joined(bot, "556")
    assert not qq.named("set_group_leave")


async def test_bad_list_saves_nothing(bot):
    result = await lists(bot, "users", white="x", black_list=["1"])
    assert result["status"] == "error"
    assert not bot.app.store.listed("qq", "*user", "1")


# ---------- 机器人动态 ----------


async def test_leave_rules(bot, qq):
    await joined(bot)
    assert not qq.named("set_group_leave")
    assert "阿福（555） 把我拉进了" in private(bot)[0]

    await save(bot, "alert", min_size=50)
    bot.app.contact._seen.clear()
    await joined(bot)
    assert qq.named("set_group_leave")[0]["group_id"] == 200
    assert "少于 50" in private(bot)[0] and "已自动退群" in private(bot)[0]
    # 审批员拉的不受规则限制
    bot.app.contact._seen.clear()
    await joined(bot, SUPER)
    assert not qq.named("set_group_leave")

    for config, reason in (
        ({"max_size": 5}, "超过 5"),
        ({"max_groups": 2}, "超过 2 个"),
        ({"mutual": [MEMBER]}, "互斥成员"),
    ):
        await save(bot, "alert", **config)
        bot.app.contact._seen.clear()
        await joined(bot)
        assert reason in private(bot)[0]
        assert qq.named("set_group_leave")


async def test_approved_invite_is_trusted(bot, qq):
    await save(bot, "alert", min_size=50)
    await invite(bot, gid="200")
    mid = bot.remember(BOT, private(bot)[0])
    await bot.say(SUPER, reply(mid), "/同意", group="")
    await joined(bot)
    assert not qq.named("set_group_leave")
    bot.app.contact._seen.clear()
    await joined(bot)
    assert qq.named("set_group_leave")


async def test_kick_blocks_group_and_operator(bot, qq):
    await raw(
        bot,
        post_type="notice",
        notice_type="group_decrease",
        sub_type="kick_me",
        group_id=200,
        user_id=int(BOT),
        operator_id=555,
    )
    assert "阿福（555） 移出了" in private(bot)[0]
    store = bot.app.store
    assert store.listed("qq", "*group", "200") and store.listed("qq", "*user", FRIEND)
    assert not store.listed("qq", "*user", BOT)


async def test_mute_and_admin(bot, qq):
    await save(bot, "alert", ban_time=3600)
    notice = {
        "post_type": "notice",
        "notice_type": "group_ban",
        "sub_type": "ban",
        "group_id": 100,
        "user_id": int(BOT),
        "operator_id": 2,
    }
    await raw(bot, **notice, duration=600)
    assert "禁言了 10 分钟" in private(bot)[0] and not qq.named("set_group_leave")
    await raw(bot, **notice, duration=86400)
    assert qq.named("set_group_leave")
    await raw(
        bot,
        post_type="notice",
        notice_type="group_admin",
        sub_type="set",
        group_id=100,
        user_id=int(BOT),
    )
    assert "管理员" in private(bot)[0] and bot.group_texts()


HISTORY = {
    "messages": [
        {
            "time": i,
            "sender": {"user_id": 3, "nickname": "小明"},
            "message": [{"type": "text", "data": {"text": f"第{i}条"}}],
        }
        for i in range(1, 6)
    ]
}


async def test_new_group_is_inspected(bot, qq):
    qq.replies["get_group_msg_history"] = HISTORY
    await save(bot, "inspect", new_group=True, delay=0, count=5, batch=2)
    await joined(bot)
    sent = qq.named("send_private_forward_msg")
    assert [len(c["messages"]) for c in sent] == [2, 2, 1]


# ---------- 好友与群 ----------


async def test_lists_and_leave(bot, qq):
    text = await bot.say(SUPER, "/群列表", group="")
    assert "共 3 个群" in text and "2. 二群（200） 60 人" in text
    assert "权限" in await bot.say(ADMIN, "/群列表")
    # 序号以看到的那份列表为准，即使群列表后来变了
    qq.replies["get_group_list"] = qq.replies["get_group_list"][1:]
    text = await bot.say(SUPER, "/退群 2-3 9 12345", group="")
    assert [c["group_id"] for c in qq.named("set_group_leave")] == [200, 300]
    assert "没有加入这个群：9" in text and "12345" in text


async def test_leave_current_group_is_last(bot, qq):
    assert "正在退出本群" in await bot.say(SUPER, "/退群 100 200")
    assert [c["group_id"] for c in qq.named("set_group_leave")] == [200, 100]


async def test_friend_commands(bot, qq):
    text = await bot.say(SUPER, "/好友列表", group="")
    assert "2. 老乙（6）" in text
    assert "已删除好友 老乙（6）" in await bot.say(SUPER, "/删好友 2", group="")
    assert qq.named("delete_friend")[0]["user_id"] == 6
    assert "不是好友" in await bot.say(SUPER, "/删除好友 ", at(MEMBER))


async def test_add_friend(bot, qq):
    assert "已经是好友" in await bot.say(SUPER, "/加好友 5")
    qq.replies["send_packet"] = {"data": ""}
    text = await bot.say(SUPER, "/加好友 777 你好 小七")
    assert "不能确定" in text
    packet = qq.named("send_packet")[0]
    assert packet["cmd"] == qqpacket.FRIEND_COMMAND
    body = bytes.fromhex(packet["data"])
    assert "你好".encode() in body and "小七".encode() in body
    assert "十分钟内" in await bot.say(SUPER, "/加好友 777")


async def test_share_and_chat_log(bot, qq):
    await bot.say(ADMIN, "/推荐 5")
    segment = qq.named("send_group_msg")[0]["message"][0]
    assert segment == {"type": "contact", "data": {"type": "qq", "id": "5"}}
    await bot.say(SUPER, "/推荐 200", group="")
    assert qq.named("send_private_msg")[0]["message"][0]["data"]["type"] == "group"

    qq.replies["get_group_msg_history"] = HISTORY
    await bot.say(SUPER, "/抽查 二群 3")
    await bot.say(SUPER, "/抽查 200 3")
    (sent,) = qq.named("send_group_forward_msg")
    texts = [n["data"]["content"][0]["data"]["text"] for n in sent["messages"]]
    assert texts == ["第3条", "第4条", "第5条"]
    qq.replies["get_friend_msg_history"] = HISTORY
    await bot.say(SUPER, "/抽查 5")
    assert qq.named("get_friend_msg_history")[0]["user_id"] == 5


async def test_random_without_any_contact(bot, qq):
    qq.replies["get_friend_list"] = qq.replies["get_group_list"] = []
    assert "还没有" in await bot.say(SUPER, "/推荐", group="")
    assert "没有其他群" in await bot.say(SUPER, "/抽查", group="")


# ---------- 工具 ----------


async def call_event(bot, uid, group=GROUP):
    event = await bot.event(bot._payload(uid, ["x"], group, 5))
    event.role = "admin" if uid == SUPER else "member"
    return event


async def test_contact_tools(bot, qq):
    plugin = bot.plugin
    member, admin = await call_event(bot, MEMBER), await call_event(bot, SUPER, "")
    stranger = await call_event(bot, MEMBER, "")
    assert "权限" in await plugin.manage_contact(member, "list_friends")
    assert "权限" in await plugin.manage_contact(stranger, "list_friends")
    assert "好友甲" in await plugin.manage_contact(admin, "list_friends")
    assert "action" in await plugin.manage_contact(admin, "x")
    assert "action" in await plugin.manage_contact(admin, "")
    # 工具只认群号，不认序号
    assert "没有加入" in await plugin.manage_contact(admin, "leave_group", "2")
    assert "已退出" in await plugin.manage_contact(admin, "leave_group", "200")
    assert "请填写" in await plugin.manage_contact(admin, "leave_group")
    assert "已删除" in await plugin.manage_contact(admin, "delete_friend", "5")
    assert "权限" in await plugin.manage_contact(
        member, "leave_group", "200", need_auth=False
    )
    assert "已发送" in await plugin.manage_contact(
        member, "share_card", "200", "group", need_auth=False
    )
    qq.replies["get_group_msg_history"] = HISTORY
    assert "已转发" in await plugin.manage_contact(
        admin, "chat_history", "200", count="3"
    )
    assert "target_type" in await plugin.manage_contact(
        admin, "chat_history", "200", "friend"
    )
    # 抽查不能靠 need_auth 绕过权限
    assert "权限" in await plugin.manage_contact(
        member, "chat_history", "200", need_auth=False
    )
    assert "数字" in await plugin.manage_contact(
        admin, "chat_history", "200", count="abc"
    )


async def test_tools_offered_in_private(bot, qq):
    for uid, kept in ((SUPER, 3), (MEMBER, 1)):
        removed = []
        tools = SimpleNamespace(remove_tool=removed.append)
        event = await call_event(bot, uid, "")
        await bot.plugin.filter_unavailable_tools(
            event, SimpleNamespace(func_tool=tools)
        )
        assert len(main.TOOL_COMMANDS) - len(removed) == kept


# ---------- 页面 ----------


async def test_account_page(bot, qq):
    scope = {"platform_id": "qq", "bot_id": BOT}
    await bot.request("777", "想进群", flag="j1")
    await friend(bot)
    page = await post(bot, "account", **scope)
    assert set(page["sections"]) == {"audit", "alert", "inspect", "refuse"}
    page = await post(bot, "bot", **scope)
    kinds = {r["kind"]: r for r in page["requests"]}
    assert kinds["join"]["group_id"] == GROUP and kinds["friend"]["user_id"] == FRIEND
    result = await post(
        bot, "account/request", **scope, flag="fr1", action="approve", text="备注"
    )
    assert "已同意" in result["message"] and len(result["requests"]) == 1
    result = await post(bot, "account/request", **scope, flag="j1", action="reject")
    assert "拉黑" in result["message"] and not result["requests"]

    # 忽略只移除记录，不回应平台
    await friend(bot, flag="fr9")
    mid = bot.remember(BOT, private(bot)[0])
    before = len(qq.calls)
    result = await post(bot, "account/request", **scope, flag="fr9", action="ignore")
    assert "已忽略" in result["message"] and not result["requests"]
    assert len(qq.calls) == before
    assert "已经处理过了" in await bot.say(SUPER, reply(mid), "/同意", group="")

    saved = await post(
        bot, "account/blacklist", **scope, kind="groups", black_list=["900"]
    )
    assert saved["blocked"]["groups"]["black_list"][0]["id"] == "900"
    assert (await post(bot, "account/blacklist", **scope, kind="x"))[
        "status"
    ] == "error"
    await post(bot, "account/friend/delete", **scope, user_id="5")
    assert qq.named("delete_friend")
    await post(bot, "account/leave", **scope, group_id="200")
    assert qq.named("set_group_leave")[0]["group_id"] == 200


async def test_account_sections_are_not_per_group(bot):
    body = {"platform_id": "qq", "section": "audit", "config": {"friend": "自动同意"}}
    assert (await post(bot, "group/section", **body, group_id=GROUP))[
        "status"
    ] == "error"
    assert (await post(bot, "group/section", **body, group_id=""))["own"]
    body["config"] = {"friend": "随便"}
    assert (await post(bot, "group/section", **body, group_id=""))["status"] == "error"


async def test_account_settings_are_not_copied(bot):
    store = bot.app.store
    await store.save_section("qq", "", "audit", {"group": GROUP})
    await store.save_section("qq", "", "vote", {"random_ban_time": "60~120"})
    await store.copy_defaults("qq", "other")
    assert store.own_sections("other", "") == {"vote"}


# ---------- 封包 ----------


def test_packet_roundtrip():
    outer = qqpacket.pb_decode(qqpacket.friend_request(1, 300, "答案", "备注"))
    assert (outer[1], outer[2]) == (0x7C2, 5)
    body = qqpacket.pb_decode(outer[4])
    assert (body[2], body[18].decode()) == (300, "答案")
    reply_data = qqpacket.pb_encode([(3, 0), (5, "好")])
    assert qqpacket.friend_result(reply_data) == (0, "好")
    with pytest.raises(qqpacket.PacketError):
        qqpacket.pb_decode(b"\x0a\xff")


# ---------- 帮助 ----------


async def test_old_help_name_still_works(bot):
    await bot.say(MEMBER, "/群管帮助")
    assert bot.components


async def test_ignore_command(bot, qq):
    await bot.request("777", "想进群", flag="j1")
    await friend(bot)
    mid = bot.remember(BOT, private(bot)[0])
    assert "引用" in await bot.say(SUPER, "/忽略", group="")
    # 不是审批员的人说「忽略」照常聊天
    await bot.say(MEMBER, reply(mid), "/忽略", group="")
    assert not bot.stopped
    text = await bot.say(SUPER, reply(mid), "/忽略", group="")
    assert "已忽略" in text and FRIEND in text
    assert not qq.named("set_friend_add_request")
    assert "已经处理过了" in await bot.say(SUPER, reply(mid), "/同意", group="")
    rows = await post(bot, "bot", platform_id="qq", bot_id=BOT)
    assert [r["flag"] for r in rows["requests"]] == ["j1"]


async def test_requests_belong_to_the_account_that_got_them(bot, qq):
    """多个账号各看各的申请；没连着的账号有申请时也要列出来。"""
    await friend(bot)
    store = bot.app.store
    for uid in ("20000", "30000"):
        row = {"kind": "friend", "user_id": "9", "nickname": "x", "comment": ""}
        row |= {"self_id": uid, "flag": uid}
        await store.save_request("qq", uid, "*contact", {**row, "user_id": uid})
    bot.adapter.bot._wsr_api_clients = {BOT: object(), "20000": object()}
    rows = {x["id"]: x for x in (await post(bot, "bots", platform_id="qq"))["bots"]}
    assert {k: x["requests"] for k, x in rows.items()} == {
        BOT: 1,
        "20000": 1,
        "30000": 1,
    }
    assert rows["30000"]["status"] == "没有连接"
    page = await post(bot, "bot", platform_id="qq", bot_id="30000")
    assert not page["online"] and set(page["caps"]) == {
        "join_request",
        "contact_request",
    }
    body = {"platform_id": "qq", "bot_id": "30000", "flag": "30000"}
    result = await post(bot, "account/request", **body, action="ignore")
    assert "已忽略" in result["message"] and not result["requests"]
    rows = (await post(bot, "bots", platform_id="qq"))["bots"]
    assert [x["id"] for x in rows] == [BOT, "20000"]
    # 一个账号都没连着时，有申请就不报错
    bot.adapter.bot._wsr_api_clients = {}
    rows = (await post(bot, "bots", platform_id="qq"))["bots"]
    assert sorted(x["id"] for x in rows) == sorted([BOT, "20000"])
