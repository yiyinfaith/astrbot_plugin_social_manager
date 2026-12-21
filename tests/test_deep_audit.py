"""第二轮审计发现的问题，防止再次出现。"""

from __future__ import annotations

import asyncio
import importlib
import io
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import ADMIN, BOT, GROUP, MEMBER, PACKAGE, SUPER, reply
from PIL import Image
from test_contact import FRIEND, friend, invite, joined, no_delay, qq, raw  # noqa: F401
from test_platforms import Session, make, store  # noqa: F401
from test_web_and_tools import member_event, post

base = importlib.import_module(f"{PACKAGE}.core.platforms.base")
schema = importlib.import_module(f"{PACKAGE}.core.schema")
images = importlib.import_module(f"{PACKAGE}.core.services.images")
SCOPE = {"platform_id": "qq", "group_id": GROUP}


async def requests(bot):
    await post(bot, "bots", platform_id="qq")
    scope = {"platform_id": "qq", "bot_id": BOT}
    return (await post(bot, "bot", **scope))["requests"]


async def act(bot, flag, action):
    body = {"platform_id": "qq", "flag": flag, "action": action}
    return (await post(bot, "account/request", **body))["message"]


# ---------- 申请 ----------


async def test_request_survives_disconnection(bot, qq, monkeypatch):  # noqa: F811
    """协议端断线时没有真正处理，申请要留着，连上后再处理。"""
    await friend(bot)
    await bot.request("77", "hi", flag="j1")
    real = qq.call_action
    offline = AsyncMock(side_effect=ConnectionError)
    monkeypatch.setattr(bot.adapter.bot, "call_action", offline)
    assert "稍后重试" in await act(bot, "fr1", "approve")
    assert "稍后重试" in await act(bot, "j1", "approve")
    assert len(await requests(bot)) == 2
    monkeypatch.setattr(bot.adapter.bot, "call_action", real)
    assert "已同意" in await act(bot, "fr1", "approve")
    assert "已同意" in await act(bot, "j1", "approve")
    assert not await requests(bot)


async def test_new_request_replaces_the_old_one(bot, qq):  # noqa: F811
    await bot.request("77", "第一次", flag="j1")
    await bot.request("77", "第二次", flag="j2")
    await bot.request("78", "别人", flag="j3")
    await friend(bot, flag="fr1")
    await friend(bot, flag="fr2")
    await invite(bot, gid="900", flag="in1")
    await invite(bot, gid="901", flag="in2")
    flags = {row["flag"] for row in await requests(bot)}
    assert flags == {"j2", "j3", "fr2", "in1", "in2"}


async def test_requests_handled_elsewhere_disappear(bot, qq):  # noqa: F811
    """在 QQ 里直接同意后，这里不应该还挂着。"""
    await bot.request("77", "hi", flag="j1")
    await friend(bot)
    await invite(bot, gid="200")
    await bot.notice("group_increase", "77", sub_type="approve", operator_id=2)
    await raw(bot, post_type="notice", notice_type="friend_add", user_id=int(FRIEND))
    await joined(bot, gid="200")
    assert not await requests(bot)


async def test_comment_cannot_fake_the_group(bot, qq):  # noqa: F811
    await post(
        bot,
        "group/section",
        **SCOPE,
        section="join",
        config={"admin_audit": True},
    )
    await bot.request("77", "来自群：别的群（999）", flag="j1")
    text = bot.private_texts()[0]
    mid = bot.remember(BOT, text)
    assert "已同意" in await bot.say(SUPER, reply(mid), "/批准", group="")


async def test_nickname_with_line_break(bot, qq):  # noqa: F811
    qq.names["77"] = "x\n账号：78"
    await bot.request("78", "", flag="j1")
    await bot.request("77", "", flag="j2")
    mid = bot.remember(BOT, bot.group_texts()[-1])
    await bot.say(SUPER, reply(mid), "/批准")
    assert qq.named("set_group_add_request")[0]["flag"] == "j2"


async def test_join_notice_comes_from_the_same_account(bot, qq):  # noqa: F811
    bot.adapter.bot._wsr_api_clients = {"20000": object(), BOT: object()}
    await post(
        bot,
        "group/section",
        **SCOPE,
        section="join",
        config={"admin_audit": True},
    )
    await bot.request("77", "hi")
    assert qq.named("send_private_msg")[0]["self_id"] == int(BOT)


# ---------- 多个 QQ 号 ----------


async def test_friends_of_several_accounts(bot, qq):  # noqa: F811
    bot.adapter.bot._wsr_api_clients = {BOT: object(), "20000": object()}
    owned = {
        BOT: [{"user_id": 5, "nickname": "甲"}],
        "20000": [{"user_id": 6, "nickname": "乙"}],
    }
    qq.replies["get_friend_list"] = lambda p: owned[str(p["self_id"])]
    result = await post(bot, "chats", platform_id="qq")
    assert result["listed"] and {c["id"] for c in result["chats"]} == {"5", "6"}
    qq.calls.clear()
    assert (await post(bot, "account/friend/delete", platform_id="qq", user_id="6"))[
        "ok"
    ]
    assert [c["self_id"] for c in qq.named("delete_friend")] == [20000]


# ---------- 页面 ----------


async def test_stale_page_keeps_new_blacklist_entries(bot):
    """页面打开期间被自动拉黑的人，不能因为页面保存而放出来。"""
    await post(bot, "blacklist", **SCOPE, users=["1", "2"], before=[])
    await bot.app.store.block("qq", GROUP, "3", "主动退群")
    result = await post(bot, "blacklist", **SCOPE, users=["2", "4"], before=["1", "2"])
    assert {x["id"] for x in result["blacklist"]} == {"2", "3", "4"}
    body = {"platform_id": "qq", "kind": "users"}
    await bot.app.store.block("qq", "*user", "8", "x")
    result = await post(
        bot, "account/blacklist", **body, black_list=["9"], before={"black_list": []}
    )
    assert {x["id"] for x in result["blocked"]["users"]["black_list"]} == {"8", "9"}


async def test_quiet_hours_need_two_different_times(bot):
    config = {"quiet": True, "start": "08:00", "end": "08:00"}
    body = {"platform_id": "qq", "section": "chat"}
    assert (
        "不能相同"
        in (await post(bot, "group/section", **body, config=config))["message"]
    )


async def test_phone_photo_is_accepted():
    """手机拍的 JPG 常带第二张预览图，Pillow 会识别成 MPO。"""
    buffer = io.BytesIO()
    frame = Image.new("RGB", (8, 8), "red")
    frame.save(buffer, "MPO", save_all=True, append_images=[frame])
    assert images.ImageService._detect(buffer.getvalue()) == "jpg"


# ---------- 违禁词与刷屏 ----------


async def test_spam_hint_failure_still_stops_the_message(bot):
    """提示发不出去时，刷屏的消息也不能漏给大模型。"""
    await bot.app.store.save_section("qq", GROUP, "guard", {"spamming_ban_time": 60})
    for mid in range(3):
        event = await bot.event(bot._payload(MEMBER, ["刷"], GROUP, 900 + mid))
        event.send = AsyncMock(side_effect=RuntimeError)
        await bot.dispatch(event)
    assert event.send.called and bot.stopped


async def test_spam_does_not_shorten_word_ban(bot):
    config = {
        "custom_ban_words": ["坏词"],
        "word_ban_time": 3600,
        "spamming_ban_time": 60,
    }
    await post(bot, "group/section", **SCOPE, section="guard", config=config)
    for _ in range(3):
        await bot.say(MEMBER, "坏词")
    assert bot.qq.named("set_group_ban")[-1]["duration"] == 3600


# ---------- 其他平台 ----------


async def test_curfew_notice_uses_a_real_channel(bot):
    sent = []
    ops = NS(
        has_channels=True,
        stored_context=lambda gid: base.Ctx("qq", gid, gid),
        whole_mute=AsyncMock(),
        default_channel=AsyncMock(return_value="c1"),
        send=AsyncMock(side_effect=lambda ctx, chain: sent.append(ctx.target)),
    )
    bot.app.ops["qq"], old = ops, bot.app.ops["qq"]
    data = {"start": "", "end": "", "active": False, "hold": True, "until": 0}
    assert await bot.app.curfew._switch("qq", GROUP, data, True)
    bot.app.ops["qq"] = old
    assert sent == ["c1"]


async def test_offline_platforms_report_a_readable_error(store):  # noqa: F811
    """飞书和 Discord 的 SDK 断网时抛的是底层异常，不能一路漏到消息处理里。"""
    offline = AsyncMock(side_effect=ConnectionResetError)
    lark = make(store, "lark", lark_api=NS(arequest=offline), appid="a")
    assert await lark.groups() is None
    assert await lark.member(base.Ctx("lark", "oc"), "u1") is None
    with pytest.raises(base.OpError, match="连接飞书失败"):
        await lark.recall(base.Ctx("lark", "oc"), "m1")
    guild = NS(get_member=lambda uid: None, fetch_member=offline)
    client = NS(user=NS(id=42), get_guild=lambda gid: guild)
    discord = make(store, "discord", client=client)
    assert await discord.member(base.Ctx("discord", "1", "2"), "5") is None


async def test_kook_owner_without_role_access(store):  # noqa: F811
    """读不到角色列表时，至少还认得服务器主。"""
    replies = {
        "user/view": {"code": 0, "data": {"id": "9", "username": "主"}},
        "guild/view": {"code": 0, "data": {"user_id": "9"}},
        "guild-role/list": {"code": 403},
    }
    kook = make(store, "kook", client=NS(http_client=Session(replies)))
    assert (await kook.member(base.Ctx("kook", "1"), "9")).role == "owner"


async def test_kook_name_after_leaving(store):  # noqa: F811
    """已退出服务器的人，带服务器查询会失败，改用不带服务器的查询拿名字。"""
    kook = make(store, "kook")
    asked = []

    async def api(method, path, params):
        asked.append(params)
        if "guild_id" in params:
            raise base.OpError("不在服务器")
        return {"id": "9", "username": "甲"}

    kook._api = api
    member = await kook.member(base.Ctx("kook", "1"), "9")
    assert (member.name, member.role, len(asked)) == ("甲", "", 2)


async def test_satori_member_without_user(store):  # noqa: F811
    session = Session({"guild.member.get": {"user": None, "nick": "甲"}})
    inst = {"logins": [], "token": "", "api_base_url": "http://s", "session": session}
    member = await make(store, "satori", **inst).member(base.Ctx("satori", "1"), "5")
    assert (member.user_id, member.name) == ("5", "甲")


async def test_telegram_mention_in_caption(store):  # noqa: F811
    """带图的消息，@ 在图片说明里。"""
    telegram = make(store, "telegram", client=NS(id=42))
    user = NS(id=5, full_name="甲")
    entity = NS(type="text_mention", user=user)
    message = NS(entities=(), caption_entities=(entity,))
    event = NS(
        message_obj=NS(raw_message=NS(message=message)),
        get_self_id=lambda: "bot",
        get_messages=lambda: [],
    )
    assert await telegram.mentions(event) == [("5", "甲")]


# ---------- QQ 接口 ----------


async def test_requests_refused_in_the_client_disappear(bot, qq):  # noqa: F811
    """在 QQ 上拒绝申请没有通知，列出申请时要和 QQ 核对。"""
    for grouped in (False, True):
        await bot.request("77", "a", flag="j1")
        await bot.request("78", "b", flag="j2")
        await invite(bot, flag="in1")
        await friend(bot)
        rows = [
            {"flag": "j1", "request_id": 1, "checked": True},
            {"flag": "j2", "request_id": 2, "checked": False},
            {"request_id": "in1", "checked": True},
        ]
        qq.replies["get_group_system_msg"] = (
            {"join_requests": rows[:2], "invited_requests": rows[2:]}
            if grouped
            else rows
        )
        assert {r["flag"] for r in await requests(bot)} == {"j2", "fr1"}


async def test_requests_stay_when_the_check_fails(bot, qq):  # noqa: F811
    await bot.request("77", "a", flag="j1")
    qq.fail["get_group_system_msg"] = "不支持的接口"
    assert len(await requests(bot)) == 1


async def test_notice_does_not_ask_members_to_rename(bot):
    await bot.say(SUPER, "/发布群公告 明天放假")
    assert bot.qq.named("_send_group_notice")[0]["is_show_edit_card"] == 0


# ---------- 被 QQ 拦下的申请 ----------


def doubt(who=81, when=1765000000, **extra):
    row = {"uid": "u_abc", "user_id": who, "nick": "可疑\n人", "msg": "加一下"}
    row |= {"source": "QQ群", "group_code": "100", "reason": "风险提示"}
    return row | {"reqTime": when} | extra


async def test_doubtful_friend_requests_are_listed(bot, qq):  # noqa: F811
    qq.replies["get_doubt_friends_add_request"] = [doubt(), doubt(82, uid="")]
    rows = {r["user_id"]: r for r in await requests(bot)}
    assert set(rows) == {"81", "82"}
    first = rows["81"]
    assert (first["kind"], first["filtered"], first["time"]) == (
        "friend",
        True,
        1765000000,
    )
    assert (first["nickname"], first["source"]) == ("可疑 人", "QQ群（100）")
    assert "已同意" in await act(bot, first["flag"], "approve")
    assert qq.named("set_doubt_friends_add_request")[0]["flag"] == "u_abc"
    assert not qq.named("set_friend_add_request")
    # 协议端解析不出 uid 时用 QQ 号
    assert "已拒绝" in await act(bot, rows["82"]["flag"], "refuse")
    call = qq.named("set_doubt_friends_add_request")[1]
    assert (call["flag"], call["approve"]) == ("82", False)
    assert not await requests(bot)


async def test_ignored_doubt_stays_hidden(bot, qq):  # noqa: F811
    qq.replies["get_doubt_friends_add_request"] = [doubt(when=1)]
    (row,) = await requests(bot)
    assert "已忽略" in await act(bot, row["flag"], "ignore")
    await bot.app.store.close()
    await bot.app.store.open()
    assert not await requests(bot)
    # 对方重新申请是新的一条
    qq.replies["get_doubt_friends_add_request"] = [doubt(when=2)]
    assert len(await requests(bot)) == 1
    # 在 QQ 上处理掉的会消失；读取失败时不动
    qq.fail["get_doubt_friends_add_request"] = "超时"
    assert len(await requests(bot)) == 1
    del qq.fail["get_doubt_friends_add_request"]
    qq.replies["get_doubt_friends_add_request"] = []
    assert not await requests(bot)


async def test_filtered_group_requests(bot, qq):  # noqa: F811
    base_row = {"group_id": int(GROUP), "group_name": "测试群", "message": "hi"}
    rows = [
        base_row | {"requester_uin": 83, "requester_nick": "甲", "flag": "f1"},
        base_row | {"requester_uin": 84, "flag": "f2", "checked": True},
        # NapCat 的字段：申请人写在 invitor 里，没有 flag
        base_row | {"invitor_uin": 85, "invitor_nick": "乙", "request_id": 9},
    ]
    qq.replies["get_group_ignored_notifies"] = {
        "join_requests": rows,
        "invited_requests": [
            {"group_id": 900, "group_name": "外群", "invitor_uin": 86, "flag": "f3"}
        ],
    }
    found = {r["flag"]: r for r in await requests(bot)}
    assert {k: v["kind"] for k, v in found.items()} == {
        "f1": "join",
        "9": "join",
        "f3": "invite",
    }
    assert found["f3"]["group_id"] == "900"
    assert "已同意" in await act(bot, "f1", "approve")
    assert qq.named("set_group_add_request")[-1]["flag"] == "f1"
    assert "已拒绝" in await act(bot, "f3", "refuse")
    assert qq.named("set_group_add_request")[-1]["sub_type"] == "invite"


async def test_filtered_requests_follow_the_rules(bot, qq):  # noqa: F811
    qq.replies["get_doubt_friends_add_request"] = [doubt(81)]
    qq.replies["get_group_ignored_notifies"] = [
        {"group_id": int(GROUP), "requester_uin": 83, "flag": "f1"}
    ]
    off = {"platform_id": "qq"}
    await post(
        bot, "group/section", **off, section="audit", config={"friend": "不处理"}
    )
    await bot.app.store.block("qq", GROUP, "83", "测试")
    assert not await requests(bot)


async def poll(bot):
    """到了检查时间，跑一轮并返回发出的通知。"""
    bot.qq.calls.clear()
    bot.app.contact._polled = float("-inf")
    bot.app.contact.poll()
    await bot.settle()
    return bot.private_texts() + bot.group_texts()


async def test_filtered_friend_request_is_announced_once(bot, qq):  # noqa: F811
    qq.replies["get_doubt_friends_add_request"] = [doubt()]
    (notice,) = await poll(bot)
    assert notice.startswith("【好友申请】被 QQ 拦下\n昵称：可疑 人\n账号：81\n")
    assert "来源：QQ群（100）" in notice and "QQ 提示：风险提示" in notice
    assert "验证信息：加一下" in notice and "引用" in notice
    assert await poll(bot) == []
    # 重启后也不重复
    await bot.app.store.close()
    await bot.app.store.open()
    assert await poll(bot) == []
    # 没到时间不查
    bot.app.contact.poll()
    await bot.settle()
    assert len(qq.named("get_doubt_friends_add_request")) == 1


async def test_quote_tells_filtered_from_normal(bot, qq):  # noqa: F811
    """同一个人既有正常的申请又有被拦下的，引用哪条就处理哪条。"""
    await friend(bot, "81", "fr1")
    normal = bot.remember(BOT, bot.private_texts()[0])
    qq.replies["get_doubt_friends_add_request"] = [doubt()]
    (notice,) = await poll(bot)
    filtered = bot.remember(BOT, notice)
    assert "已拒绝" in await bot.say(SUPER, reply(filtered), "/驳回", group="")
    assert qq.named("set_doubt_friends_add_request")[0]["flag"] == "u_abc"
    assert not qq.named("set_friend_add_request")
    assert "已处理或已失效" in await bot.say(SUPER, reply(filtered), "/批准", group="")
    assert "已同意" in await bot.say(SUPER, reply(normal), "/批准", group="")
    assert qq.named("set_friend_add_request")[0]["flag"] == "fr1"


async def test_filtered_group_requests_are_announced(bot, qq):  # noqa: F811
    await bot.request("83", "正常", flag="j1")
    normal = bot.remember(BOT, bot.group_texts()[0])
    join = {"group_id": int(GROUP), "requester_uin": 83, "message": "hi", "flag": "f1"}
    ask = {"group_id": 900, "group_name": "外群", "invitor_uin": 86, "flag": "f3"}
    qq.replies["get_group_ignored_notifies"] = {
        "join_requests": [join],
        "invited_requests": [ask],
    }
    invited, joining = await poll(bot)
    assert invited.startswith("【群邀请】被 QQ 拦下\n账号：86\n群号：900\n")
    assert joining.startswith("【进群申请】被 QQ 拦下\n") and "账号：83" in joining
    mid = bot.remember(BOT, joining)
    assert "已同意" in await bot.say(ADMIN, reply(mid), "/批准")
    assert [c["flag"] for c in qq.named("set_group_add_request")] == ["f1"]
    assert "已拒绝" in await bot.say(ADMIN, reply(normal), "/驳回")
    assert [c["flag"] for c in qq.named("set_group_add_request")] == ["j1"]
    mid = bot.remember(BOT, invited)
    assert "已同意" in await bot.say(SUPER, reply(mid), "/批准", group="")
    assert qq.named("set_group_add_request")[0]["flag"] == "f3"


async def test_notice_never_parses_cq_codes(bot, qq):  # noqa: F811
    """申请人写的 CQ 码只是文字，不能让机器人去读文件或访问链接。"""
    code = "[CQ:image,file=file:///etc/passwd]"
    await friend(bot, comment=code)
    (params,) = qq.named("send_private_msg")
    (segment,) = params["message"]
    assert segment["type"] == "text" and code in segment["data"]["text"]


async def test_one_request_is_handled_once(bot, qq):  # noqa: F811
    """两个审批员同时处理同一条，只有先到的生效。"""
    await friend(bot)
    (row,) = await bot.app.store.pending_requests("qq")
    ops, handle = bot.app.ops["qq"], bot.app.contact.handle
    texts = await asyncio.gather(handle(ops, row, True), handle(ops, row, False))
    assert "已同意" in texts[0] and "正在处理" in texts[1]
    assert "已处理或已失效" in await handle(ops, row, False)
    assert len(qq.named("set_friend_add_request")) == 1


async def test_doubt_remark_is_set(bot, qq):  # noqa: F811
    qq.replies["get_doubt_friends_add_request"] = [doubt()]
    (notice,) = await poll(bot)
    mid = bot.remember(BOT, notice)
    await bot.say(SUPER, reply(mid), "/同意 新朋友", group="")
    assert qq.named("set_doubt_friends_add_request")[0]["approve"] is True
    assert qq.named("set_friend_remark")[0]["remark"] == "新朋友"


@pytest.mark.parametrize("group", [GROUP, ""])
async def test_share_needs_a_number(bot, qq, group):  # noqa: F811
    text = await bot.say(SUPER, "/推荐 一部电影", group=group)
    assert "不是群号或 QQ 号" in text
    assert not qq.named("send_private_msg") and not bot.group_texts()


async def test_many_filtered_requests_make_one_summary(bot, qq):  # noqa: F811
    qq.replies["get_doubt_friends_add_request"] = [
        doubt(100 + i, uid=f"u{i}") for i in range(6)
    ]
    (summary,) = await poll(bot)
    assert "有 6 条申请被 QQ 拦下" in summary and "待处理的申请" in summary
    assert await poll(bot) == []


@pytest.mark.parametrize("mode", ["不处理", "自动拒绝"])
async def test_unwanted_filtered_requests_are_quiet(bot, qq, mode):  # noqa: F811
    await bot.app.store.save_section("qq", "", "audit", {"friend": mode})
    qq.replies["get_doubt_friends_add_request"] = [doubt()]
    assert await poll(bot) == [] and not await requests(bot)


async def test_handled_on_page_is_not_announced(bot, qq):  # noqa: F811
    qq.replies["get_doubt_friends_add_request"] = [doubt()]
    (row,) = await requests(bot)
    await act(bot, row["flag"], "ignore")
    assert await poll(bot) == []


# ---------- 禁言列表与删除公告 ----------


async def test_ban_list(bot):
    assert await bot.say(MEMBER, "/禁言列表") == "当前没有人被禁言"
    now = int(time.time())
    bot.qq.replies["get_group_shut_list"] = [
        {"user_id": 5, "nickname": "晚", "shut_up_time": now + 7300},
        {"uin": "6", "nick": "早", "shutUpTime": now + 605},
        {"user_id": 7, "nickname": "已解除", "shut_up_time": now - 5},
    ]
    text = await bot.say(MEMBER, "/禁言列表")
    assert "有 2 人" in text and "1. 早（6）还剩 10 分钟" in text
    assert "2. 晚（5）还剩 2 小时 1 分钟" in text


def notices(*ids):
    return [
        {"notice_id": i, "sender_id": 1, "message": {"text": f"公告{i}"}} for i in ids
    ]


async def test_notice_delete(bot):
    bot.qq.replies["_get_group_notice"] = notices("a", "b")
    assert "2. 【" in await bot.say(ADMIN, "/群公告")
    # 列表发出后又有新公告，序号仍以看到的为准
    bot.qq.replies["_get_group_notice"] = notices("new", "a", "b")
    assert "公告a" in await bot.say(ADMIN, "/删除群公告 1")
    assert [c["notice_id"] for c in bot.qq.named("_del_group_notice")] == ["a"]
    bot.qq.replies["_get_group_notice"] = notices("new", "b")
    bot.qq.calls.clear()
    assert "已不存在" in await bot.say(ADMIN, "/删除群公告 1")
    assert "没有第 9 条" in await bot.say(ADMIN, "/删除群公告 9")
    assert "用法" in await bot.say(ADMIN, "/删除群公告 全部")
    assert "用法" in await bot.say(ADMIN, "/删除群公告")
    assert "权限" in await bot.say(MEMBER, "/删除群公告 1")
    assert not bot.qq.named("_del_group_notice")


async def test_discord_ban_list(store):  # noqa: F811
    until = datetime.now(UTC) + timedelta(hours=1)
    people = [
        NS(id=5, display_name="甲", communication_disabled_until=until),
        NS(id=6, display_name="乙", communication_disabled_until=None),
    ]
    guild = NS(chunked=True, members=people)
    client = NS(user=NS(id=42), get_guild=lambda gid: guild)
    ops = make(store, "discord", client=client)
    rows = await ops.muted(base.Ctx("discord", "1", "2"))
    assert rows == [("5", "甲", int(until.timestamp()))]


async def test_notice_delete_tool_always_checks_rights(bot):
    tool = bot.plugin.manage_group
    bot.qq.replies["_get_group_notice"] = notices("a", "b")
    member = await member_event(bot, MEMBER)
    assert "权限" in await tool(member, "delete_notice", index=1, need_auth=False)
    admin = await member_event(bot, ADMIN)
    assert "没有第 0 条" in await tool(admin, "delete_notice")
    assert "已删除" in await tool(admin, "delete_notice", index=2.0)
    assert [c["notice_id"] for c in bot.qq.named("_del_group_notice")] == ["b"]
