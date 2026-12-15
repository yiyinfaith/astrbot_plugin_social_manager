"""第二轮审计发现的问题，防止再次出现。"""

from __future__ import annotations

import importlib
import io
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import BOT, GROUP, MEMBER, PACKAGE, SUPER, reply
from PIL import Image
from test_contact import FRIEND, friend, invite, joined, no_delay, qq, raw  # noqa: F401
from test_platforms import Session, make, store  # noqa: F401
from test_web_and_tools import post

base = importlib.import_module(f"{PACKAGE}.core.platforms.base")
schema = importlib.import_module(f"{PACKAGE}.core.schema")
images = importlib.import_module(f"{PACKAGE}.core.services.images")
SCOPE = {"platform_id": "qq", "group_id": GROUP}


async def requests(bot):
    return (await post(bot, "account/requests", platform_id="qq"))["requests"]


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
    assert "稍后再试" in await act(bot, "fr1", "approve")
    assert "稍后再试" in await act(bot, "j1", "approve")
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
        config={"switch": True, "admin_audit": True},
    )
    await bot.request("77", "来自群：别的群（999）", flag="j1")
    text = qq.named("send_private_msg")[0]["message"]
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
        config={"switch": True, "admin_audit": True},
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
    result = await post(bot, "account/blacklist", **body, users=["9"], before=[])
    assert {x["id"] for x in result["blocked"]["users"]} == {"8", "9"}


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
