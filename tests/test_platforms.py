"""非 OneBot 平台：用假的 SDK 客户端核对事件识别和接口参数。没有真机验证。"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import PACKAGE

platforms = importlib.import_module(f"{PACKAGE}.core.platforms")
Store = importlib.import_module(f"{PACKAGE}.core.store").Store
Ctx, OpError = platforms.Ctx, platforms.OpError


@pytest.fixture
async def store(tmp_path):
    value = Store(tmp_path / "t.db")
    await value.open()
    yield value
    await value.close()


def make(store, name, **attrs):
    inst = NS(meta=lambda: NS(id=name, name=name), **attrs)
    return platforms.make_ops(inst, store)


def collect(ops):
    events = []

    async def emit(event):
        events.append(event)

    ops.attach(emit)
    return events


class Session:
    """记录请求的 aiohttp 会话，返回按路径匹配的结果。"""

    def __init__(self, replies=None, status=200):
        self.replies = replies or {}
        self.status = status
        self.calls = []

    def request(self, method, url, **kwargs):
        body = kwargs.get("json") if method != "GET" else kwargs.get("params")
        self.calls.append((method, url, body))
        reply = next((v for k, v in self.replies.items() if k in url), {})
        return Response(reply, self.status)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


class Response:
    def __init__(self, data, status):
        self.data, self.status = data, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def json(self, content_type=None):
        return self.data

    async def text(self):
        return json.dumps(self.data)


def test_every_registered_platform_loads():
    for name in platforms._REGISTRY:
        assert platforms.ops_class(name) is not platforms.BaseOps, name
    assert platforms.ops_class("dingtalk") is platforms.BaseOps


def test_declared_caps_are_implemented():
    """声明了能力就必须真的实现对应方法。"""
    methods = {
        "mute": "mute",
        "mute_list": "muted",
        "whole_mute": "whole_mute",
        "kick": "kick",
        "recall": "recall",
        "card": "card",
        "title": "title",
        "admin": "admin",
        "essence": "essence",
        "group_name": "rename",
        "portrait": "portrait",
        "notice": "notice",
        "notice_delete": "notice_delete",
        "members": "members",
        "join_request": "handle_request",
    }
    for name in platforms._REGISTRY:
        cls = platforms.ops_class(name)
        assert cls.caps == platforms.base.PLATFORM_CAPS[name]
        for cap, method in methods.items():
            implemented = getattr(cls, method) is not getattr(platforms.BaseOps, method)
            assert implemented is (cap in cls.caps), (name, cap)


# ---------- Telegram ----------


@pytest.fixture
def tg(store):
    client = AsyncMock(id=42, username="bot")
    return make(store, "telegram", client=client, application=MagicMock())


def tg_event(**message):
    raw = NS(**{"new_chat_members": (), "left_chat_member": None, **message})
    return NS(
        get_group_id=lambda: "-100#7",
        get_self_id=lambda: "bot",
        message_obj=NS(raw_message=NS(message=raw)),
        get_messages=lambda: [],
    )


async def test_telegram_events(tg):
    user, admin = NS(id=5, full_name="甲"), NS(id=6, full_name="乙")
    found = tg.inline_event(tg_event(new_chat_members=(user,), from_user=user))
    assert (found.kind, found.user_id, found.ctx.group_id) == ("join", "5", "-100")
    assert found.ctx.target == "-100#7"
    found = tg.inline_event(tg_event(left_chat_member=user, from_user=user))
    assert found.kind == "leave"
    found = tg.inline_event(tg_event(left_chat_member=user, from_user=admin))
    assert (found.kind, found.operator_name) == ("kick", "乙")


async def test_telegram_join_request(tg):
    collect(tg)
    events = collect(tg)
    assert tg.inst.application.add_handler.call_count == 1
    request = NS(
        chat=NS(id=-100, title="群"), from_user=NS(id=5, full_name="甲"), bio="你好"
    )
    await tg._on_join_request(NS(chat_join_request=request), None)
    await asyncio.sleep(0)
    assert [(e.kind, e.user_id) for e in events] == [("request", "5")]
    await tg.handle_request(Ctx("telegram", "-100"), {"user_id": "5"}, True, "")
    tg.bot.approve_chat_join_request.assert_awaited_once_with("-100", 5)
    tg.detach()
    tg.inst.application.remove_handler.assert_called_once()


async def test_telegram_mute_and_curfew_restore(tg):
    ctx = Ctx("telegram", "-100")
    await tg.mute(ctx, "5", 10)
    until = tg.bot.restrict_chat_member.await_args.kwargs["until_date"]
    assert (until - datetime.now(UTC)).total_seconds() > 29
    permissions = importlib.import_module("telegram").ChatPermissions
    custom = permissions(can_send_messages=True, can_send_polls=False)
    tg.bot.get_chat.return_value = NS(permissions=custom)
    await tg.whole_mute(ctx, True)
    assert not tg.bot.set_chat_permissions.await_args.args[1].can_send_messages
    await tg.whole_mute(ctx, False)
    restored = tg.bot.set_chat_permissions.await_args.args[1]
    assert restored.can_send_messages
    assert restored.can_send_polls is False


async def test_telegram_errors_are_readable(tg):
    error = importlib.import_module("telegram.error").BadRequest
    tg.bot.ban_chat_member.side_effect = error("Not enough rights to restrict")
    with pytest.raises(OpError, match="管理员权限"):
        await tg.kick(Ctx("telegram", "-100"), "5")


# ---------- Discord ----------


async def test_discord(store):
    guild = MagicMock(id=1, owner_id=9)
    guild.name = "服务器"
    member = MagicMock(id=5, display_name="甲", guild=guild)
    member.timeout_for = AsyncMock()
    member.kick = AsyncMock()
    member.ban = AsyncMock()
    guild.get_member.return_value = member
    client = MagicMock()
    client.user.id = 42
    client.get_guild.return_value = guild
    ops = make(store, "discord", client=client)
    collect(ops)
    collect(ops)
    assert client.add_listener.call_count == 4

    ctx = Ctx("discord", "1", "2")
    await ops.mute(ctx, "5", 60)
    assert member.timeout_for.await_args.args[0].total_seconds() == 60
    await ops.kick(ctx, "5")
    member.kick.assert_awaited_once()
    await ops.kick(ctx, "5", block=True)
    member.ban.assert_awaited_once()

    ops.detach()
    assert client.remove_listener.call_count == 4


async def test_discord_kick_detection(store):
    guild = MagicMock(id=1)
    client = MagicMock()
    client.user.id = 42
    ops = make(store, "discord", client=client)
    events = collect(ops)
    sys.modules[type(ops).__module__].AUDIT_DELAY = 0
    now = importlib.import_module("discord").utils.utcnow()

    def removed(entries):
        async def logs(**_):
            for entry in entries:
                yield entry

        guild.audit_logs = logs
        return MagicMock(id=5, display_name="甲", guild=guild)

    await ops._on_remove(removed([]))
    by = NS(id=7, display_name="管理")
    await ops._on_remove(removed([NS(created_at=now, target=NS(id=5), user=by)]))
    await asyncio.sleep(0)
    assert [(e.kind, e.operator_name) for e in events] == [
        ("leave", ""),
        ("kick", "管理"),
    ]


# ---------- Slack ----------


async def test_slack(store):
    client = AsyncMock()
    client.conversations_kick.return_value = {"ok": True}
    ops = make(store, "slack", web_client=client)
    await ops.kick(Ctx("slack", "C1"), "U1")
    client.conversations_kick.assert_awaited_once_with(channel="C1", user="U1")
    error = importlib.import_module("slack_sdk.errors").SlackApiError
    client.chat_delete.side_effect = error("x", {"error": "cant_delete_message"})
    with pytest.raises(OpError, match="自己发的"):
        await ops.recall(Ctx("slack", "C1"), "1.2")
    event = NS(
        message_obj=NS(
            raw_message={"subtype": "channel_join", "user": "U2", "inviter": "U1"}
        ),
        get_group_id=lambda: "C1",
        get_self_id=lambda: "B",
        get_sender_name=lambda: "甲",
    )
    found = ops.inline_event(event)
    assert (found.kind, found.user_id, found.nickname) == ("join", "U2", "甲")


# ---------- 飞书 ----------


def lark_reply(data, code=0):
    raw = NS(content=json.dumps({"data": data}).encode())
    return NS(success=lambda: code == 0, code=code, msg="无权限", raw=raw)


async def test_lark(store):
    api = NS(arequest=AsyncMock(return_value=lark_reply({})))
    table: dict = {}
    ops = make(
        store,
        "lark",
        lark_api=api,
        event_handler=NS(_processorMap=table),
        webhook_server=None,
        bot_open_id="bot",
    )
    events = collect(ops)
    assert len(table) == 3
    await ops.whole_mute(Ctx("lark", "oc_1"), True)
    request = api.arequest.await_args.args[0]
    assert request.uri.endswith("/chats/oc_1/moderation")
    assert request.body == {"moderation_setting": "only_owner"}
    processor = table["p2.im.chat.member.user.deleted_v1"]
    user = {"name": "甲", "user_id": {"open_id": "u1"}}
    for operator in ("u1", "u2"):
        payload = {
            "event": {
                "chat_id": "oc_1",
                "operator_id": {"open_id": operator},
                "users": [user],
            }
        }
        processor.do(
            importlib.import_module("lark_oapi").JSON.unmarshal(
                json.dumps(payload), processor.type()
            )
        )
    await asyncio.sleep(0)
    assert [(e.kind, e.user_id) for e in events] == [("leave", "u1"), ("kick", "u1")]
    api.arequest.return_value = lark_reply({}, 230)
    with pytest.raises(OpError, match="230"):
        await ops.recall(Ctx("lark", "oc_1"), "om_1")
    ops.detach()
    assert table == {}


# ---------- KOOK ----------


async def test_kook(store):
    seen = []

    async def original(event):
        seen.append(event)

    session = Session({"guild/kick": {"code": 0}, "message/delete": {"code": 403}})
    client = NS(http_client=session, event_callback=original, bot_id="42")
    ops = make(store, "kook", client=client)
    collect(ops)
    events = collect(ops)
    event = NS(target_id="1", extra=NS(type="joined_guild", body={"user_id": "5"}))
    await client.event_callback(event)
    await asyncio.sleep(0)
    assert len(seen) == 1
    assert [(e.kind, e.user_id) for e in events] == [("join", "5")]
    await ops.kick(Ctx("kook", "1", "2"), "5")
    assert session.calls[-1][2] == {"guild_id": "1", "target_id": "5"}
    with pytest.raises(OpError):
        await ops.recall(Ctx("kook", "1", "2"), "m")
    ops.detach()
    assert client.event_callback is original


# ---------- Mattermost ----------


class FakeMattermost:
    def __init__(self, session):
        self.bot_self_id = "me"
        self.bot_username = "bot"
        self.handled = []
        self.client = NS(
            base_url="http://mm",
            ensure_session=AsyncMock(return_value=session),
            _headers=dict,
        )

    def meta(self):
        return NS(id="mm", name="mattermost")

    async def _handle_ws_event(self, payload):
        self.handled.append(payload)


async def test_mattermost(store):
    session = Session({"users/username/ming": {"id": "u1", "username": "ming"}})
    inst = FakeMattermost(session)
    ops = platforms.make_ops(inst, store)
    events = collect(ops)
    for data in ({"user_id": "u1", "remover_id": "u2"}, {"user_id": "u1"}):
        await inst._handle_ws_event(
            {
                "event": "user_removed",
                "data": data,
                "broadcast": {"channel_id": "c1"},
            }
        )
    await asyncio.sleep(0)
    assert [e.kind for e in events] == ["kick", "leave"]
    assert len(inst.handled) == 2
    event = NS(
        message_obj=NS(raw_message={"message": "@bot 踢了 @ming"}), message_str=""
    )
    assert await ops.mentions(event) == [("u1", "ming")]
    ops.detach()
    assert "_handle_ws_event" not in inst.__dict__
    session.status = 403
    with pytest.raises(OpError):
        await ops.kick(Ctx("mm", "c1"), "u1")


# ---------- Satori ----------


class FakeSatori:
    token = "t"
    api_base_url = "http://s/v1"

    def __init__(self, session):
        self.session = session
        self.logins = [{"platform": "chronocat", "user": {"id": "me"}}]

    def meta(self):
        return NS(id="satori", name="satori")

    async def handle_event(self, data):
        pass


async def test_satori(store):
    session = Session()
    inst = FakeSatori(session)
    ops = platforms.make_ops(inst, store)
    events = collect(ops)
    base = {
        "guild": {"id": "1"},
        "user": {"id": "5", "name": "甲"},
        "login": {"user": {"id": "me"}},
    }
    await inst.handle_event({**base, "type": "guild-member-added"})
    await inst.handle_event(
        {**base, "type": "guild-member-removed", "operator": {"id": "6"}}
    )
    await inst.handle_event(
        {**base, "type": "guild-member-request", "message": {"id": "r1"}}
    )
    await asyncio.sleep(0)
    assert [e.kind for e in events] == ["join", "kick", "request"]
    assert events[2].flag == "r1"
    await ops.mute(Ctx("satori", "1", "2", "me"), "5", 60)
    assert session.calls[-1][2]["duration"] == 60000
    session.status = 404
    with pytest.raises(OpError, match="没有实现"):
        await ops.kick(Ctx("satori", "1", "2", "me"), "5")


# ---------- QQ 官方 ----------


async def test_qq_official(store):
    api = AsyncMock()
    ops = make(store, "qq_official", client=NS(api=api))
    guild, group = Ctx("q", "g1", "c1", "me"), Ctx("q", "openid", "openid", "me")
    assert ops.caps_for(group) == frozenset()
    assert "mute" in ops.caps_for(guild)
    await ops.mute(guild, "5", 60)
    api.mute_member.assert_awaited_once_with("g1", "5", mute_seconds="60")


# ---------- LINE ----------


async def test_line(store):
    class Line:
        destination = "me"

        def meta(self):
            return NS(id="line", name="line")

        async def handle_webhook_event(self, payload):
            pass

    inst = Line()
    ops = platforms.make_ops(inst, store)
    events = collect(ops)
    payload = {
        "events": [
            {
                "type": "memberJoined",
                "webhookEventId": "e1",
                "source": {"type": "group", "groupId": "C1"},
                "joined": {"members": [{"userId": "U1"}]},
            }
        ]
    }
    await inst.handle_webhook_event(payload)
    await inst.handle_webhook_event(payload)
    await asyncio.sleep(0)
    assert [(e.kind, e.user_id) for e in events] == [("join", "U1")]
