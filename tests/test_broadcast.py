"""广播：转发引用的消息、跳过、追加、撤回和页面接口。"""

from __future__ import annotations

import asyncio

import pytest
from conftest import BOT, GROUP, MEMBER, OTHER, SUPER, reply
from test_web_and_tools import post

SCOPE = {"platform_id": "qq"}


class Chats:
    """协议端里各个会话的消息。"""

    def __init__(self, qq) -> None:
        self.qq, self.rooms, self.next = qq, {}, 5000
        self.returns_id = False
        qq.replies["get_group_list"] = [
            {"group_id": int(x), "group_name": f"群{x}"} for x in (GROUP, "200", "300")
        ]
        qq.replies["get_friend_list"] = [
            {"user_id": int(MEMBER), "nickname": "小明"},
            {"user_id": int(OTHER), "nickname": "小红"},
        ]
        for kind, key in (("group", "group_id"), ("friend", "user_id")):
            qq.replies[f"forward_{kind}_single_msg"] = lambda p, k=key: self.put(p[k])
            qq.replies[f"get_{kind}_msg_history"] = lambda p, k=key: {
                "messages": self.rooms.get(p[k], [])[-p["count"] :]
            }
        qq.replies["send_group_msg"] = lambda p: self.put(p["group_id"], True)
        qq.replies["send_private_msg"] = lambda p: self.put(p["user_id"], True)

    def put(self, room, known=False, uid=BOT):
        self.next += 1
        row = {"message_id": self.next, "user_id": int(uid), "time": self.next}
        self.rooms.setdefault(int(room), []).append(row)
        return {"message_id": self.next} if known or self.returns_id else None

    def talk(self, room, times):
        for _ in range(times):
            self.put(room, uid=MEMBER)


@pytest.fixture
async def chats(bot, monkeypatch):
    await bot.app.store.save_settings({"broadcast_delay": 0})
    return Chats(bot.qq)


async def wait(bot):
    for _ in range(200):
        if not bot.app.broadcast._jobs:
            break
        await asyncio.sleep(0.01)
    await bot.settle()


async def send(bot, command, *extra, uid=SUPER):
    text = await bot.say(uid, *extra, command)
    await wait(bot)
    return text, [
        "".join(getattr(x, "text", "") for x in item.chain) for item in bot.sent
    ]


async def records(bot):
    return (await post(bot, "broadcast", **SCOPE))["records"]


async def test_forward_skip_append_and_recall(bot, chats):
    source = bot.remember(OTHER, "通知")
    text, _ = await send(bot, "/广播", reply(source))
    assert "共 2 个会话" in text
    done = bot.qq.named("forward_group_single_msg")
    # 发起的群里已经有原消息了
    assert [(x["group_id"], x["message_id"]) for x in done] == [
        (200, source),
        (300, source),
    ]
    assert "成功 2 个" in bot.sent[-1].chain[0].text
    (record,) = await records(bot)
    assert record["recallable"] == 2 and record["text"] == "通知"

    # 300 群之后聊了很多，200 群还停在上一次广播
    chats.talk(300, 12)
    other = bot.remember(OTHER, "再次通知")
    await send(bot, "/群广播", reply(other))
    assert [x["id"] for x in (await records(bot))[0]["skipped"]] == ["200"]
    await send(bot, "/群广播 强制", reply(other))
    assert (await records(bot))[0]["sent"] == 2

    # 追加发给上一次的收件人，不看最近有没有发过
    await send(bot, "/追加广播", reply(bot.remember(OTHER, "补充")))
    newest = (await records(bot))[0]
    assert newest["append"] and newest["sent"] == 2

    bot.qq.calls.clear()
    text, _ = await send(bot, "/撤回广播", reply(source))
    assert text == "已撤回 2 条" and len(bot.qq.named("delete_msg")) == 2
    assert (await send(bot, "/撤回广播", reply(source)))[0].endswith("可以撤回的消息")
    assert "没有找到" in (await send(bot, "/撤回广播", reply(1)))[0]


async def test_friends_and_opt_out(bot, chats):
    store = bot.app.store
    await store.save_section("qq", "200", "broadcast", {"enabled": False})
    await store.save_section(
        "qq", f"*chat:{OTHER}", "chat_broadcast", {"enabled": False}
    )
    await send(bot, "/全局广播", reply(bot.remember(OTHER, "通知")))
    assert [x["group_id"] for x in bot.qq.named("forward_group_single_msg")] == [300]
    friends = bot.qq.named("forward_friend_single_msg")
    assert [x["user_id"] for x in friends] == [int(MEMBER)]


async def test_private_broadcast(bot, chats):
    await send(bot, "/私聊广播", reply(bot.remember(OTHER, "通知")))
    assert not bot.qq.named("forward_group_single_msg")
    friends = bot.qq.named("forward_friend_single_msg")
    assert [x["user_id"] for x in friends] == [int(MEMBER), int(OTHER)]
    assert (await records(bot))[0]["kinds"] == ["friend"]
    body = {**SCOPE, "bot_id": BOT, "text": "你好"}
    result = await post(
        bot, "broadcast/send", **body, to="picked_friends", ids=[OTHER, GROUP]
    )
    assert result["total"] == 1
    await wait(bot)
    assert [x["user_id"] for x in bot.qq.named("send_private_msg")] == [int(OTHER)]
    await post(bot, "broadcast/send", **body, to="all")
    await wait(bot)
    assert (await records(bot))[0]["kinds"] == ["friend", "group"]
    rows = (await post(bot, "chats", **SCOPE))["chats"]
    assert {x["id"]: x["bots"] for x in rows}[MEMBER] == [BOT]


async def test_only_admins(bot, chats):
    source = bot.remember(OTHER, "通知")
    assert "权限" in (await send(bot, "/广播", reply(source), uid=MEMBER))[0]
    assert "引用" in (await send(bot, "/广播"))[0]
    assert "强制" in (await send(bot, "/广播 所有人", reply(source)))[0]
    for name in ("私聊广播", "全局广播"):
        assert "权限" in (await send(bot, f"/{name}", reply(source), uid=MEMBER))[0]
    assert "没有正在进行" in (await send(bot, "/取消广播"))[0]
    assert "还没有可以追加" in (await send(bot, "/追加广播", reply(source)))[0]
    assert not bot.app.broadcast._jobs


async def test_failures_and_old_protocol(bot, chats):
    """不能转发的协议端改为重新发送；个别群失败不影响其他群。"""
    source = bot.remember(OTHER, "通知")
    bot.qq.fail["forward_group_single_msg"] = "不支持的api"

    def deliver(params):
        if params["group_id"] == 200:
            from aiocqhttp import ActionFailed

            raise ActionFailed({"status": "failed", "retcode": 1, "wording": "被禁言"})
        return chats.put(params["group_id"], True)

    bot.qq.replies["send_group_msg"] = deliver
    await send(bot, "/广播", reply(source))
    (record,) = await records(bot)
    assert record["sent"] == 1
    assert record["failed"][0]["reason"] == "被禁言"
    message = bot.qq.named("send_group_msg")[-1]["message"]
    assert message == [{"type": "text", "data": {"text": "通知"}}]


async def test_page(bot, chats):
    info = await post(bot, "broadcast", **SCOPE)
    assert info["bots"] == [BOT] and info["records"] == []
    base = {**SCOPE, "bot_id": BOT, "to": "picked_groups", "ids": ["200"]}
    for bad, message in (
        ({"text": ""}, "请填写内容"),
        ({"text": "你好", "ids": []}, "选择要发送的群"),
        ({"text": "你好", "to": "x"}, "发给谁"),
        ({"text": "你好", "to": "picked_friends", "ids": []}, "选择要发送的人"),
        ({"text": "你好", "bot_id": "x"}, "机器人账号"),
        ({"text": "你好", "ids": ["404"]}, "没有能接收"),
    ):
        result = await post(bot, "broadcast/send", **{**base, **bad})
        assert result["status"] == "error" and message in result["message"], bad
    # 指定了群就一定发
    for _ in range(2):
        result = await post(bot, "broadcast/send", **base, text="你好")
        assert result["total"] == 1
        await wait(bot)
    rows = await records(bot)
    assert [x["sent"] for x in rows] == [1, 1]
    result = await post(bot, "broadcast/recall", **SCOPE, id=rows[0]["id"])
    assert result["done"] == 1
    rows = await records(bot)
    assert rows[0]["recalled"] == 1 and rows[0]["recallable"] == 0


async def test_cancel(bot, chats):
    await bot.app.store.save_settings({"broadcast_delay": 60})
    body = {**SCOPE, "bot_id": BOT, "text": "你好", "to": "groups"}
    await post(bot, "broadcast/send", **body)
    await asyncio.sleep(0.05)
    assert "没有结束" in (await post(bot, "broadcast/send", **body))["message"]
    row = (await records(bot))[0]
    assert row["running"] and (row["done"], row["total"]) == (1, 3)
    assert "没有结束" not in str(await post(bot, "broadcast/cancel", **body))
    await wait(bot)
    row = (await records(bot))[0]
    assert row["cancelled"] and row["sent"] == 1 and not row["running"]
