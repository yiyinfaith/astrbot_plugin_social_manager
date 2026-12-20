"""第三轮审计发现的问题，防止再次出现。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest
from astrbot.api.message_components import Plain
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.message_session import MessageSession
from conftest import ADMIN, BOT, GROUP, MEMBER, OTHER, OWNER, SUPER
from test_billing import (
    CHAT_ACCOUNT,
    GROUP_ACCOUNT,
    billing,
    call,
    configure,
    event_of,
    ledger_module,
    lists,
    shop,  # noqa: F401
    talk,
)
from test_contact import qq, raw  # noqa: F401
from test_mention import ask, send
from test_web_and_tools import post

TYPING = {
    "post_type": "notice",
    "notice_type": "notify",
    "sub_type": "input_status",
    "status_text": "对方正在输入...",
    "time": 1700000000,
    "self_id": int(BOT),
    "user_id": int(MEMBER),
    "group_id": 0,
}
TIERED = "members > 5 ? fixed(0) : fixed(1)"


def wakeup(bot, umo, prompt="提醒大家开会", **extra):
    """定时任务叫醒机器人：发送者写的是会话编号，没有群号。"""
    return AgentWakeupEvent(
        context=NS(send_message=None),
        session=MessageSession.from_str(umo),
        platform_meta=bot.adapter.meta(),
        prompt=prompt,
        **{"source": "cron", **extra},
    )


async def allowed(bot, event):
    await bot.dispatch(event)
    if not event.is_stopped():
        await bot.plugin.check_chat_allowed(event)
    return not event.is_stopped()


# ---------- 定时任务 ----------


async def test_scheduled_tasks_are_not_members_speaking(shop):  # noqa: F811
    store = shop.app.store
    await store.save_settings({"spam_count": 2, "spam_interval": 60})
    await configure(shop, section="chat_guard", custom_ban_words=["开会"])
    await configure(shop, section="chat", enabled=False)
    for umo in (f"qq:GroupMessage:{GROUP}", f"qq:FriendMessage:{MEMBER}"):
        for _ in range(3):
            assert await allowed(shop, wakeup(shop, umo))
    chats = (await post(shop, "chats", platform_id="qq"))["chats"]
    assert GROUP not in [x["id"] for x in chats]


async def test_lists_apply_to_the_session_of_a_task(shop):  # noqa: F811
    group, chat = f"qq:GroupMessage:{GROUP}", f"qq:FriendMessage:{MEMBER}"
    # 用户白名单不管群里的任务
    await lists(shop, "use_users", white=True, white_list=["777"])
    assert await allowed(shop, wakeup(shop, group))
    assert not await allowed(shop, wakeup(shop, chat))
    assert await allowed(shop, wakeup(shop, f"qq:FriendMessage:{SUPER}"))
    await lists(shop, "use_groups", black_list=[GROUP])
    assert not await allowed(shop, wakeup(shop, group))


async def test_at_in_scheduled_tasks(shop):  # noqa: F811
    group = f"qq:GroupMessage:{GROUP}"
    event = wakeup(shop, group)
    note = (await ask(shop, event)).extra_user_content_parts[0].text
    assert "不具备@全体权限" in note
    assert "<3>" in await send(shop, event, Plain("开会了[at:3]"))
    assert "@全体成员" in await send(shop, event, Plain("[at:all]开会"))
    event = wakeup(shop, f"qq:FriendMessage:{MEMBER}")
    assert (await ask(shop, event)).system_prompt == "人设"


class Jobs:
    """AstrBot 的定时任务列表，编号 -> 创建者。"""

    def __init__(self, **creators):
        self.creators = creators

    async def list_jobs(self, _kind=None):
        return [
            NS(job_id=k, payload={"sender_id": v}) for k, v in self.creators.items()
        ]


async def whole_ban(bot, event, auth=True):
    bot.qq.calls.clear()
    text = await bot.plugin.manage_group_member(event, "ban_all", need_auth=auth)
    return text, bool(bot.qq.named("set_group_whole_ban"))


async def test_tools_in_scheduled_tasks_follow_the_creator(bot):
    await bot.say(MEMBER, "你好")
    bot.context.cron_manager = Jobs(a=ADMIN, m=MEMBER, gone="12345")
    group = f"qq:GroupMessage:{GROUP}"
    for job, done in (("a", True), ("m", False), ("gone", False), ("none", False)):
        event = wakeup(bot, group, source_id=job)
        assert (await whole_ban(bot, event))[1] is done, job
    # 一次性任务执行时已经删除，创建者早就记下了
    bot.context.cron_manager.creators.clear()
    assert (await whole_ban(bot, wakeup(bot, group, source_id="a")))[1]
    # 管理员创建的由宿主标明身份；机器人自己决定的和平时一样
    assert (await whole_ban(bot, wakeup(bot, group, role="admin")))[1]
    assert (await whole_ban(bot, wakeup(bot, group), auth=False))[1]
    # 踢人始终检查创建者的权限，也管不了比机器人大的人
    event = wakeup(bot, group, source_id="m")
    await bot.plugin.manage_group_member(event, "kick", OTHER)
    event = wakeup(bot, group, source_id="a")
    await bot.plugin.manage_group_member(event, "kick", OWNER)
    assert not bot.qq.named("set_group_kick")
    await bot.plugin.manage_group_member(event, "kick", OTHER)
    assert bot.qq.named("set_group_kick")[0]["group_id"] == int(GROUP)


async def test_background_tasks_keep_the_speaker(bot):
    source = await event_of(bot, ADMIN, "全体禁言")
    group = f"qq:GroupMessage:{GROUP}"
    event = wakeup(bot, group, source="background_task", source_event=source)
    assert (await whole_ban(bot, event))[1]
    source = await event_of(bot, MEMBER, "全体禁言")
    event = wakeup(bot, group, source="background_task", source_event=source)
    assert not (await whole_ban(bot, event))[1]


async def test_which_tools_a_task_can_see(bot):
    class Tools:
        def __init__(self):
            self.left = set(bot.plugin_tools)

        def remove_tool(self, name):
            self.left.discard(name)

    bot.plugin_tools = __import__(
        bot.plugin.__module__, fromlist=["x"]
    ).TOOL_COMMANDS.keys()

    async def visible(umo):
        tools = Tools()
        await bot.plugin.filter_unavailable_tools(wakeup(bot, umo), NS(func_tool=tools))
        return tools.left

    await bot.say(MEMBER, "你好")
    assert "manage_group" in await visible(f"qq:GroupMessage:{GROUP}")
    assert await visible(f"qq:FriendMessage:{MEMBER}") == {"get_qq_profile"}
    event = wakeup(bot, f"qq:GroupMessage:{GROUP}")
    assert "QQ 号" in await bot.plugin.get_qq_profile(event)


async def test_isolated_session_finds_the_group(bot):
    """开了会话隔离，编号是「发言人_群号」。"""
    bot.settings["platform_settings"]["unique_session"] = True
    await bot.say(MEMBER, "你好")
    bot.context.cron_manager = Jobs(a=ADMIN)
    event = wakeup(bot, f"qq:GroupMessage:{ADMIN}_{GROUP}", source_id="a")
    text, done = await whole_ban(bot, event)
    assert done and bot.qq.named("set_group_whole_ban")[0]["group_id"] == int(GROUP)
    bot.app.ops["qq"].has_channels = True
    ctx = bot.app.schedule.place(bot.app.ops["qq"], event)
    assert (ctx.group_id, ctx.channel_id, ctx.self_id) == (GROUP, GROUP, BOT)


async def test_creator_may_at_everyone(bot):
    await bot.say(MEMBER, "你好")
    bot.context.cron_manager = Jobs(a=ADMIN, m=MEMBER)
    group = f"qq:GroupMessage:{GROUP}"
    text = await send(bot, wakeup(bot, group, source_id="a"), Plain("[at:all]开会"))
    assert "<all>" in text
    text = await send(bot, wakeup(bot, group, source_id="m"), Plain("[at:all]开会"))
    assert "@全体成员" in text


async def test_new_tasks_are_recorded(bot):
    bot.context.cron_manager = Jobs(x=ADMIN)
    await bot.plugin.remember_task_creator(None, NS(name="other"), None, None)
    assert not bot.app.schedule._creators
    await bot.plugin.remember_task_creator(None, NS(name="future_task"), None, None)
    assert bot.app.schedule._creators["x"][1] == ADMIN


# ---------- 收费 ----------


async def test_typing_notice_gets_no_reply(shop):  # noqa: F811
    """对方正在输入时没有说话，不能回「余额不足」。"""
    await configure(shop, section="chat_billing", mode="按用量", stop_all=True)
    await configure(shop, section="refuse", notice=True, text="不能用")
    assert await shop.dispatch(await shop.event(dict(TYPING))) == []
    assert "余额不足" in await shop.say(MEMBER, "你好", group="")
    await lists(shop, "use_users", black_list=[MEMBER])
    assert await shop.dispatch(await shop.event(dict(TYPING))) == []
    assert await shop.say(MEMBER, "你好", group="") == "不能用"


@pytest.mark.parametrize("stop_all", [False, True])
async def test_member_count_is_known_before_judging(shop, stop_all):  # noqa: F811
    """按人数免费的群，第一次判断时就要知道人数。"""
    await shop.app.ledger.save_price("main", TIERED)
    await configure(shop, mode="按用量", stop_all=stop_all)
    assert not await shop.app.billing.group_stopped(*GROUP_ACCOUNT)
    assert await talk(shop) and await talk(shop)
    queries = shop.qq.named("get_group_info")
    assert len(queries) <= 1


async def test_member_count_survives_failures(shop):  # noqa: F811
    service = shop.app.billing
    await shop.app.ledger.save_price("main", TIERED)
    await configure(shop, mode="按用量")
    shop.qq.fail["get_group_info"] = "掉线"
    assert not await talk(shop)
    # 一分钟后会再查
    assert service._members[GROUP_ACCOUNT][0] - asyncio.get_running_loop().time() < 61
    service._members.clear()
    shop.qq.calls.clear()
    del shop.qq.fail["get_group_info"]
    assert all(await asyncio.gather(*(talk(shop) for _ in range(3))))
    assert len(shop.qq.named("get_group_info")) == 1
    # 查过的人数到期后查询失败，沿用上次的
    service._members[GROUP_ACCOUNT] = (0.0, service._members[GROUP_ACCOUNT][1])
    shop.qq.fail["get_group_info"] = "掉线"
    assert await talk(shop)


async def test_call_across_midnight_keeps_new_totals(shop):  # noqa: F811
    ledger = shop.app.ledger

    async def record(day):
        await ledger.charge(
            CHAT_ACCOUNT, "main", "", day, ledger_module.Usage(10, 0, 5), lambda _w: 0
        )

    for day in ("2026-12-31", "2027-01-01", "2026-12-31", "2027-01-01"):
        await record(day)
    today, month = ledger.totals(CHAT_ACCOUNT, "2027-01-01")
    assert today[0] == month[0] == 2
    await record("2027-01-02")
    assert ledger.totals(CHAT_ACCOUNT, "2027-01-01")[0] == [0, 0, 0]
    assert ledger.totals(CHAT_ACCOUNT, "2027-01-02")[1][0] == 3


async def test_streamed_speech_counts_either_way(shop):  # noqa: F811
    event, seen = await event_of(shop, MEMBER, "念一下"), []

    async def speak(text_queue, audio_queue):
        while await text_queue.get():
            pass

    async def charge(_account, _pid, _provider, _usage, facts, *_rest):
        seen.append(facts)

    service = shop.app.billing
    service.charge = charge
    await configure(shop, mode="按用量", rate=0)
    wrapped = service._single("tts", None, "get_audio_stream", speak)
    for style in ("args", "kwargs"):
        queue = asyncio.Queue()
        for item in ("你好", "世界啊", None):
            queue.put_nowait(item)
        if style == "args":
            await call(event, lambda q=queue: wrapped(q, None))
        else:
            await call(event, lambda q=queue: wrapped(text_queue=q, audio_queue=None))
    assert seen == [{"characters": 5, "items": 1}] * 2


def test_provider_names():
    web = __import__(
        f"{billing.__package__.rsplit('.', 1)[0]}.billing_web", fromlist=["x"]
    )
    assert web.BillingApi._provider("agent:dify") == "Dify"
    assert web.BillingApi._provider("dify") == "dify"


# ---------- QQ ----------


async def test_group_list_failure_is_not_empty(bot):
    await bot.say(MEMBER, "你好")
    bot.qq.fail["get_group_list"] = "超时"
    result = await post(bot, "groups", platform_id="qq")
    assert not result["listed"]
    assert all(x["joined"] for x in result["groups"])


async def test_delete_friend_while_offline(bot):
    bot.adapter.bot._wsr_api_clients = {}
    ops = bot.app.ops["qq"]
    ctx = ops.stored_context("")
    with pytest.raises(Exception, match="没有在线"):
        await ops.delete_friend(ctx, MEMBER)


async def test_doubtful_request_shows_the_whole_group_number(bot):
    ops = bot.app.ops["qq"]
    ctx = ops.stored_context(GROUP)
    row = {"user_id": 77, "group_code": "123000", "reqTime": 1}
    assert ops._doubt(ctx, row).extra["source"] == "123000"
    assert (
        ops._doubt(ctx, {**row, "source": "QQ群"}).extra["source"] == "QQ群（123000）"
    )
    assert ops._doubt(ctx, {**row, "group_code": "0"}).extra["source"] == ""


async def test_persona_lookup_failure_does_not_break_messages(bot):
    await bot.app.store.save_section("qq", "", "persona", {"sync": True, "looks": {}})
    await bot.app.store.save_section("qq", "", "guard", {"custom_ban_words": ["坏词"]})

    async def broken(_event):
        raise RuntimeError("数据库忙")

    bot.app.bot.current = broken
    await bot.say(MEMBER, {"type": "at", "data": {"qq": BOT}}, "坏词")
    assert bot.qq.named("delete_msg")


# ---------- 机器人管理员 ----------


async def test_own_admins_replace_the_host_ones(shop):  # noqa: F811
    app = shop.app
    assert app.superusers() == [SUPER]  # 没填时用 AstrBot 的
    await app.store.save_settings({"admins": [MEMBER]})
    assert app.superusers() == [MEMBER]
    assert app.contact.is_auditor("qq", MEMBER)
    assert not app.contact.is_auditor("qq", SUPER)
    full = {**app.store.settings(), "admins": [f" {MEMBER} ", MEMBER, ""]}
    assert (await post(shop, "settings", **full))["settings"]["admins"] == [MEMBER]
    # 页面没带这一项时不会清空
    body = {k: v for k, v in app.store.settings().items() if k != "admins"}
    assert (await post(shop, "settings", **body))["settings"]["admins"] == [MEMBER]

    await shop.say(MEMBER, "/全禁")
    assert shop.qq.named("set_group_whole_ban")
    assert "权限" in await shop.say(SUPER, "/全禁")
    assert not shop.qq.named("set_group_whole_ban")

    # 进群申请不用开关，私聊通知发给这里填的人
    await configure(shop, section="join", admin_audit=True)
    await shop.request("55", "你好", "a")
    assert [c["user_id"] for c in shop.qq.named("send_private_msg")] == [int(MEMBER)]

    # 名单只放行这里填的人；私聊里的定时任务看对方
    await lists(shop, "use_users", white=True, white_list=["777"])
    assert await allowed(shop, wakeup(shop, f"qq:FriendMessage:{MEMBER}"))
    assert not await allowed(shop, wakeup(shop, f"qq:FriendMessage:{SUPER}"))
