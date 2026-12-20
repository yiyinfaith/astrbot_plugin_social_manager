"""OneBot 指令：从原始上报一路走到协议端调用。"""

from __future__ import annotations

import pytest
from conftest import ADMIN, BOT, GROUP, MEMBER, OTHER, OWNER, SUPER, at, main, reply

COMMANDS = main.COMMANDS


async def test_help_is_image_and_covers_every_command(bot):
    await bot.say(MEMBER, "/社交帮助")
    assert [type(x).__name__ for x in bot.components] == ["Image"]
    assert bot.stopped
    assert set(bot.app.command_names()) == set(COMMANDS)


async def test_help_falls_back_to_text(bot, monkeypatch):
    def broken(*_):
        raise OSError("字体丢失")

    monkeypatch.setitem(bot.app.setting.cmd_help.__globals__, "help_image", broken)
    text = await bot.say(MEMBER, "/社交帮助")
    # 没有会话收费时不列充值和余额
    assert all((c.name in text) != c.open for c in COMMANDS.values())
    await bot.app.store.save_section("qq", "", "billing", {"mode": "按天"})
    text = await bot.say(MEMBER, "/社交帮助")
    assert all(c.name in text for c in COMMANDS.values())


async def test_commands_need_wake_prefix(bot):
    await bot.say(ADMIN, "禁言 60 ", at(MEMBER))
    assert not bot.qq.named("set_group_ban")


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("60", 60), ("10分钟", 600), ("10 分钟", 600), ("1h30m", 5400), ("2天", 172800)],
)
async def test_ban_duration(bot, text, seconds):
    result = await bot.say(ADMIN, f"/禁言 {text} ", at(MEMBER))
    call = bot.qq.named("set_group_ban")[0]
    assert (call["user_id"], call["duration"]) == (3, seconds)
    assert call["self_id"] == int(BOT)
    assert "已将" in result


async def test_ban_accepts_mention_first_random_and_many(bot):
    await bot.say(ADMIN, "/禁言 ", at(MEMBER), " 60")
    assert bot.qq.named("set_group_ban")[0]["duration"] == 60
    await bot.say(ADMIN, "/禁言 ", at(MEMBER), at(OTHER))
    calls = bot.qq.named("set_group_ban")
    assert [c["user_id"] for c in calls] == [3, 4]
    assert all(30 <= c["duration"] <= 300 for c in calls)


async def test_ban_by_reply(bot):
    mid = bot.remember(MEMBER, "你好")
    # QQ 引用消息会自动带上 @被引用者，宿主因此不认这条指令
    await bot.say(ADMIN, reply(mid), at(MEMBER), " /禁言 60")
    assert bot.qq.named("set_group_ban")[0]["user_id"] == 3
    await bot.say(ADMIN, reply(mid), "/禁言 60")
    assert bot.qq.named("set_group_ban")[0]["user_id"] == 3


async def test_permission_and_role_checks(bot):
    assert "权限" in await bot.say(MEMBER, "/禁言 60 ", at(OTHER))
    assert "无法对其执行" in await bot.say(SUPER, "/禁言 60 ", at(OWNER))
    assert "无法对其执行" in await bot.say(SUPER, "/禁言 60 ", at(ADMIN))
    assert "用法" in await bot.say(ADMIN, "/禁言 60 ", at(BOT))
    bot.qq.roles[BOT] = "member"
    assert "我不是管理员" in await bot.say(ADMIN, "/禁言 60 ", at(MEMBER))
    assert not bot.qq.named("set_group_ban")


async def test_platform_error_is_reported(bot):
    bot.qq.fail["set_group_ban"] = "权限不足"
    assert "权限不足" in await bot.say(ADMIN, "/禁言 60 ", at(MEMBER))


async def test_unban_and_whole_ban(bot):
    await bot.say(ADMIN, "/解禁 ", at(MEMBER))
    assert bot.qq.named("set_group_ban")[0]["duration"] == 0
    await bot.say(ADMIN, "/全禁")
    assert bot.qq.named("set_group_whole_ban")[0]["enable"] is True
    await bot.say(ADMIN, "/全禁 关")
    assert bot.qq.named("set_group_whole_ban")[0]["enable"] is False
    assert "用法" in await bot.say(ADMIN, "/全禁 啊")


async def test_card_keeps_spaces_and_ignores_mention_name(bot):
    await bot.say(ADMIN, "/改名 大 聪明 ", at(MEMBER))
    call = bot.qq.named("set_group_card")[0]
    assert (call["user_id"], call["card"]) == (3, "大 聪明")
    await bot.say(ADMIN, "/改名 ", at(MEMBER))
    assert bot.qq.named("set_group_card")[0]["card"] == ""
    await bot.say(ADMIN, "/改名 自己")
    assert bot.qq.named("set_group_card")[0]["user_id"] == 2


async def test_title_needs_bot_owner(bot):
    assert "我不是群主" in await bot.say(MEMBER, "/申请头衔 大佬")
    bot.qq.roles[BOT] = "owner"
    await bot.say(MEMBER, "/我要头衔 大佬")
    call = bot.qq.named("set_group_special_title")[0]
    assert (call["user_id"], call["special_title"]) == (3, "大佬")


async def test_admin_switch(bot):
    bot.qq.roles[BOT], bot.qq.roles[OWNER] = "owner", "member"
    await bot.say(SUPER, "/上管 ", at(MEMBER))
    assert bot.qq.named("set_group_admin")[0]["enable"] is True
    await bot.say(SUPER, "/下管 ", at(ADMIN))
    assert bot.qq.named("set_group_admin")[0]["enable"] is False


async def test_kick_and_block(bot):
    await bot.say(ADMIN, "/踢了 ", at(MEMBER))
    assert bot.qq.named("set_group_kick")[0]["reject_add_request"] is False
    await bot.say(ADMIN, "/群拉黑 ", at(MEMBER))
    assert bot.qq.named("set_group_kick")[0]["reject_add_request"] is True
    assert bot.app.store.is_blocked("qq", GROUP, MEMBER)


async def test_recall(bot):
    mid = bot.remember(OTHER, "广告")
    await bot.say(ADMIN, reply(mid), at(OTHER), " /撤回")
    assert [c["message_id"] for c in bot.qq.named("delete_msg")] == [mid]

    history = [
        {"message_id": i, "user_id": 3 if i % 2 else 4, "time": i} for i in range(1, 9)
    ]
    bot.qq.replies["get_group_msg_history"] = {"messages": history}
    result = await bot.say(ADMIN, "/撤回 ", at(MEMBER), " 3")
    assert sorted(c["message_id"] for c in bot.qq.named("delete_msg")) == [3, 5, 7]
    assert "3 条" in result


async def test_recall_without_history_api(bot):
    bot.qq.fail["get_group_msg_history"] = "不支持"
    await bot.say(MEMBER, "第一条")
    first = bot._mid
    await bot.say(ADMIN, "/撤回 ", at(MEMBER))
    assert [c["message_id"] for c in bot.qq.named("delete_msg")] == [first]


async def test_essence(bot):
    mid = bot.remember(MEMBER, "名言")
    await bot.say(MEMBER, reply(mid), "/设精")
    assert bot.qq.named("set_essence_msg")[0]["message_id"] == mid
    await bot.say(MEMBER, reply(mid), "/取精")
    assert bot.qq.named("delete_essence_msg")[0]["message_id"] == mid
    assert "引用" in await bot.say(MEMBER, "/设精")
    bot.qq.replies["get_essence_msg_list"] = [
        {
            "sender_nick": "小明",
            "operator_time": 1700000000,
            "content": [{"type": "text", "data": {"text": "金句"}}],
        }
    ]
    text = await bot.say(MEMBER, "/群精华")
    assert "小明：金句" in text
    assert "{" not in text


async def test_notice_and_group_name(bot):
    await bot.say(ADMIN, "/发布群公告 第一行\n第二行")
    assert bot.qq.named("_send_group_notice")[0]["content"] == "第一行\n第二行"
    bot.qq.replies["_get_group_notice"] = [
        {
            "sender_id": 1,
            "publish_time": 1700000000,
            "message": {"text": "公告&#10;内容"},
        }
    ]
    assert "公告\n内容" in await bot.say(MEMBER, "/群公告")
    await bot.say(ADMIN, "/设置群名 新 名字")
    assert bot.qq.named("set_group_name")[0]["group_name"] == "新 名字"


async def test_every_command_survives_bare_call(bot):
    """任何指令不带参数时都不能抛异常。"""
    for command in COMMANDS.values():
        text = await bot.say(SUPER, f"/{command.name}")
        assert "执行失败" not in text, command.name
        assert bot.stopped, command.name


async def test_private_chat(bot):
    assert "群里" in await bot.say(MEMBER, "/禁言 60", group="")
    assert "请引用" in await bot.say(SUPER, "/同意", group="")
    await bot.say(MEMBER, "/社交帮助", group="")
    assert [type(x).__name__ for x in bot.components] == ["Image"]


async def test_webchat_gets_an_answer(bot, monkeypatch):
    """WebChat 不是群平台，没有对应的操作对象，也不能一声不吭。"""
    monkeypatch.setattr(bot.app, "ops_for", lambda event: None)
    await bot.say(MEMBER, "/社交帮助", group="")
    assert [type(x).__name__ for x in bot.components] == ["Image"]
    assert "群里" in await bot.say(SUPER, "/同意", group="")
