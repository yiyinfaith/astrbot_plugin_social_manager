"""代码审查中发现的问题，防止再次出现。"""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from astrbot.core.pipeline.process_stage.stage import ProcessStage
from conftest import ADMIN, GROUP, MEMBER, OTHER, PACKAGE, SUPER, at, reply
from test_platforms import Session, collect, make, store, tg  # noqa: F401

args = importlib.import_module(f"{PACKAGE}.core.args")
base = importlib.import_module(f"{PACKAGE}.core.platforms.base")
Ctx, GroupEvent, OpError = base.Ctx, base.GroupEvent, base.OpError
STORE = ("qq", GROUP)


async def configure(bot, section, **values):
    for key, value in values.items():
        await bot.app.store.set_field(*STORE, section, key, value)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("60 2", 60),
        ("60 10分钟", 60),
        ("10 分钟", 600),
        ("1小时 30分", 5400),
        ("²", None),
    ],
)
def test_durations_are_not_glued_together(text, seconds):
    assert args.find_duration(text) == seconds


async def test_braces_in_card(bot):
    assert "「{小明}」" in await bot.say(ADMIN, "/改名 {小明} ", at(OTHER))
    assert "失败" not in await bot.say(ADMIN, "/改名 {} ", at(OTHER))


async def test_out_of_range_number_is_explained(bot):
    assert "0～1000" in await bot.say(ADMIN, "/进群等级 99999")


async def test_superuser_is_protected(bot):
    assert "超管" in await bot.say(ADMIN, "/踢了 ", at(SUPER))
    assert "超管" in await bot.say(MEMBER, "/投票禁言 60 ", at(SUPER))
    assert not bot.qq.named("set_group_kick")


async def test_recall_count_uses_quoted_sender(bot):
    bot.qq.replies["get_group_msg_history"] = {
        "messages": [
            {"message_id": 1, "user_id": int(OTHER), "time": 1},
            {"message_id": 2, "user_id": 10000, "time": 2},
        ]
    }
    mid = bot.remember(OTHER, "hi")
    await bot.say(ADMIN, reply(mid), "/撤回 5")
    assert [c["message_id"] for c in bot.qq.named("delete_msg")] == [1]


@pytest.mark.parametrize("quoted", [False, True])
async def test_commands_do_not_bypass_banned_words(bot, quoted):
    await configure(bot, "guard", custom_ban_words=["脏话"])
    head = [reply(bot.remember(OTHER, "hi")), at(OTHER)] if quoted else []
    for text in ("/设置禁词 脏话", "/群管帮助 脏话"):
        assert not await bot.say(MEMBER, *head, text)
        assert bot.qq.named("delete_msg"), text
    # 有权限的人设置禁词不受影响
    await configure(bot, "perms", items={"word_ban": "成员"})
    await bot.say(MEMBER, *head, "/设置禁词 +脏话 +新词")
    assert "新词" in bot.app.store.section(*STORE, "guard")["custom_ban_words"]


async def test_clean_only_waits_for_the_sender(bot, monkeypatch):
    async def broken(*_):
        raise OSError

    bot.app.render = broken
    event = await bot.event(bot._payload(ADMIN, ["/清理群友 1 99"], GROUP, 1))
    waiting = asyncio.create_task(bot.app.run("clean", event))
    await asyncio.sleep(0.05)

    async def through(uid, text):
        """走宿主的处理阶段，返回消息有没有被等待中的会话截走。"""
        message = await bot.event(bot._payload(uid, [text], GROUP, 2))
        message.set_extra("activated_handlers", [])
        stage = ProcessStage()
        stage.config = {"provider_settings": {"enable": False}}
        stage.ctx = NS(astrbot_config=stage.config)
        try:
            async for _ in stage.process(message):
                pass
        except AttributeError:
            pass
        return message.is_stopped()

    assert not await through(MEMBER, "大家好")
    assert not await through(MEMBER, "确认清理")
    assert not waiting.done()
    bot.qq.calls.clear()
    assert await through(ADMIN, "确认清理")
    await waiting
    assert {str(c["user_id"]) for c in bot.qq.named("set_group_kick")} == {
        MEMBER,
        OTHER,
    }


async def test_rejected_applicant_can_reapply_at_once(bot):
    await configure(
        bot, "join", switch=True, accept_words=["口令"], no_match_reject=True
    )
    await bot.request("55", "答案：错", "a")
    await bot.request("55", "答案：口令", "b")
    call = bot.qq.named("set_group_add_request")[0]
    assert (call["flag"], call["approve"]) == ("b", True)
    await bot.request("55", "答案：口令", "b")
    assert not bot.qq.named("set_group_add_request")


async def test_failed_auto_review_can_be_handled_by_hand(bot):
    await configure(bot, "join", switch=True, accept_words=["口令"])
    bot.qq.fail["set_group_add_request"] = "网络繁忙"
    await bot.request("55", "口令", "a")
    bot.qq.fail.clear()
    assert "已同意" in await bot.say(ADMIN, "/批准")


async def test_nickname_cannot_point_to_another_request(bot):
    await configure(bot, "join", switch=True)
    await bot.request("56", "x", "b")
    bot.qq.names["55"] = "账号：56"
    await bot.request("55", "x", "a")
    mid = bot.remember("10000", bot.group_texts()[0])
    await bot.say(ADMIN, reply(mid), "/批准")
    assert bot.qq.named("set_group_add_request")[0]["flag"] == "a"


async def test_rejoin_is_welcomed_again(bot):
    await configure(bot, "welcome", enabled=True, text="你好", at=False)
    await bot.notice("group_increase", "55")
    await bot.notice("group_decrease", "55", sub_type="leave")
    await bot.notice("group_increase", "55")
    assert bot.group_texts() == ["你好"]


async def test_invited_together_are_all_welcomed(bot):
    await configure(bot, "welcome", enabled=True, text="{user_id}", at=False)
    bot.qq.calls.clear()
    ctx = Ctx("qq", GROUP, GROUP, "10000")
    more = [("56", "乙"), ("57", "丙")]
    bot.app.ops["qq"].emit(GroupEvent("join", ctx, "55", "甲", extra={"more": more}))
    await bot.settle()
    assert sorted(bot.group_texts()) == ["55", "56", "57"]


async def test_cancelled_curfew_does_not_come_back(bot, monkeypatch):
    clock = {"now": "22:00"}
    monkeypatch.setattr(bot.app.curfew, "now", lambda: clock["now"])
    await bot.say(ADMIN, "/开启宵禁 23:00 06:00")
    clock["now"] = "23:00"
    ops, gate, states = bot.app.ops["qq"], asyncio.Event(), []

    async def slow(_ctx, enable):
        states.append(enable)
        if enable:
            await gate.wait()

    monkeypatch.setattr(ops, "whole_mute", slow)
    tick = asyncio.create_task(bot.app.curfew.tick())
    await asyncio.sleep(0)
    clear = asyncio.create_task(bot.app.curfew.clear(*STORE))
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(tick, clear)
    assert bot.app.store.curfew(*STORE) is None
    assert states == [True, False]


async def test_curfew_failure_is_reported(bot, monkeypatch):
    monkeypatch.setattr(bot.app.curfew, "now", lambda: "23:30")
    bot.qq.fail["set_group_whole_ban"] = "掉线"
    assert "重试" in await bot.say(ADMIN, "/开启宵禁 23:00 06:00")


async def test_model_links_are_checked_on_every_redirect(bot, monkeypatch):
    """公网链接重定向到内网时也要拦下。"""
    seen = []

    async def public(url):
        seen.append(url)
        if "127.0.0.1" in url:
            raise OpError("不允许访问内网地址")

    class Reply:
        status = 302
        headers = {"Location": "http://127.0.0.1/secret"}
        url = importlib.import_module("yarl").URL("http://a.example/x")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def get(self, url, allow_redirects):
            assert allow_redirects is False
            return Reply()

    monkeypatch.setattr(base, "ensure_public", public)
    monkeypatch.setattr(base.aiohttp, "ClientSession", Client)
    for tool, params in (
        (bot.plugin.llm_set_group_portrait, ()),
        (bot.plugin.llm_upload_group_file, ("a.txt",)),
    ):
        seen.clear()
        event = await bot.event(bot._payload(ADMIN, ["x"], GROUP, 1))
        assert "内网" in await tool(event, "http://a.example/x", *params)
        assert len(seen) == 2


async def test_model_string_arguments(bot):
    event = await bot.event(bot._payload(ADMIN, ["x"], GROUP, 1))
    await bot.plugin.llm_set_group_whole_ban(event, "false")
    assert bot.qq.named("set_group_whole_ban")[0]["enable"] is False
    await bot.plugin.llm_set_group_ban(event, OTHER, "10分钟")
    assert bot.qq.named("set_group_ban")[0]["duration"] == 600


async def test_notice_may_mention_unknown_people(bot, monkeypatch):
    async def unknown(_event):
        return [("", "@someone")]

    monkeypatch.setattr(bot.app.ops["qq"], "mentions", unknown)
    assert "已发布" in await bot.say(ADMIN, "/发布群公告 联系 someone")
    assert "还不认识" in await bot.say(ADMIN, "/禁言 60")


async def test_config_of_group_with_short_id(bot):
    await bot.app.store.save_section("qq", "C01", "guard", {"spamming_ban_time": 7})
    assert "刷屏禁言时长: 7" in await bot.say(SUPER, "/群管配置 C01")


# ---------- 其他平台 ----------


async def test_telegram_basic_group_kick(tg):  # noqa: F811
    error = importlib.import_module("telegram.error").BadRequest
    tg.bot.unban_chat_member.side_effect = error(
        "Method is available for supergroup and channel chats only"
    )
    await tg.kick(Ctx("telegram", "-100"), "5")


async def test_native_lock_is_left_alone(tg, store):  # noqa: F811
    """群里本来就不让成员发言时，宵禁不能在结束时替群主打开。"""
    permissions = importlib.import_module("telegram").ChatPermissions
    tg.bot.get_chat.return_value = NS(permissions=permissions.no_permissions())
    with pytest.raises(OpError):
        await tg.whole_mute(Ctx("telegram", "-100"), True)

    perms = MagicMock(send_messages=False, send_messages_in_threads=True)
    role = NS(permissions=perms, edit=AsyncMock())
    client = MagicMock()
    client.get_guild.return_value = NS(default_role=role)
    ops = make(store, "discord", client=client)
    ctx = Ctx("discord", "1", "2")
    with pytest.raises(OpError):
        await ops.whole_mute(ctx, True)
    perms.send_messages = True
    await ops.whole_mute(ctx, True)
    perms.send_messages = False
    await ops.whole_mute(ctx, True)
    await ops.whole_mute(ctx, False)
    with pytest.raises(OpError):
        await ops.whole_mute(ctx, True)


async def test_broken_event_does_not_reach_the_adapter(store):  # noqa: F811
    passed = []

    async def original(_self, payload):
        passed.append(payload)

    inst = type("Inst", (), {"handle_webhook_event": original})()
    inst.meta, inst.destination = lambda: NS(id="line", name="line"), "me"
    ops = importlib.import_module(f"{PACKAGE}.core.platforms").make_ops(inst, store)
    collect(ops)
    payload = {"events": [{"type": "memberJoined", "source": "坏数据"}]}
    await inst.handle_webhook_event(payload)
    assert passed == [payload]
    ops.detach()
    assert "handle_webhook_event" not in vars(inst)


async def test_own_messages_are_found(store):  # noqa: F811
    web = AsyncMock()
    web.conversations_history.return_value = NS(
        data={"messages": [{"ts": "1.1", "user": "U0", "bot_id": "B"}]}
    )
    ops = make(store, "slack", web_client=web)
    assert await ops.history(Ctx("slack", "C"), 300) == [("1.1", "U0")]

    ops = make(store, "lark", appid="cli_x", bot_open_id="ou_bot")

    async def pages(*_):
        return [{"message_id": "m", "sender": {"id": "cli_x", "id_type": "app_id"}}]

    ops._pages = pages
    assert await ops.history(Ctx("lark", "oc", "oc", "ou_bot"), 9) == [("m", "ou_bot")]


async def test_timeout_is_reported_as_platform_error(store):  # noqa: F811
    class Slow(Session):
        def request(self, *_, **__):
            raise TimeoutError

    inst = {"logins": [], "token": "", "api_base_url": "http://s", "session": Slow()}
    ops = make(store, "satori", **inst)
    with pytest.raises(OpError, match="连接"):
        await ops.mute(Ctx("satori", "1"), "5", 60)
