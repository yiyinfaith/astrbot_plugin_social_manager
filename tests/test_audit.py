"""代码审计修过的问题，逐条防回归。"""

from __future__ import annotations

import importlib
from datetime import datetime
from types import SimpleNamespace

import aiohttp
import pytest
from conftest import ADMIN, BOT, GROUP, MEMBER, OTHER, PACKAGE, SUPER, reply

args = importlib.import_module(f"{PACKAGE}.core.args")
base = importlib.import_module(f"{PACKAGE}.core.platforms.base")
clock = importlib.import_module(f"{PACKAGE}.core.clock")
curfew_module = importlib.import_module(f"{PACKAGE}.core.services.curfew")
schema = importlib.import_module(f"{PACKAGE}.core.schema")

STORE = ("qq", GROUP)


async def configure(bot, section, gid=GROUP, **values):
    data = bot.app.store.section("qq", gid, section)
    await bot.app.store.save_section("qq", gid, section, {**data, **values})


def test_huge_numbers_are_capped():
    huge = "9" * 40
    assert args.number(huge) == args.NUMBER_CAP
    assert args.parse_duration(huge) == args.NUMBER_CAP
    assert args.parse_duration(f"{huge}天") == args.NUMBER_CAP
    assert args.parse_duration("007") == 7
    with pytest.raises(schema.ConfigError):
        schema.parse_range(f"{huge}-{huge}")


async def test_huge_arguments_get_a_reply(bot):
    reply_text = await bot.say(
        ADMIN, f"/禁言 {'9' * 40}", {"type": "at", "data": {"qq": OTHER}}
    )
    assert "30 天" in reply_text
    assert not bot.qq.named("set_group_ban")
    assert await bot.say(ADMIN, f"/撤回 {'9' * 40}")
    assert "3650" in await bot.say(ADMIN, f"/清理群友 {'9' * 40}")


async def test_autonomous_tool_cannot_touch_superuser(bot):
    event = await bot.event(bot._payload(MEMBER, ["x"], GROUP, 1))
    text = await bot.plugin.set_group_ban(event, SUPER, 60, need_auth=False)
    assert "已将" not in text
    assert not bot.qq.named("set_group_ban")
    # 超管自己让机器人动手，照常按超管权限
    event = await bot.event(bot._payload(SUPER, ["x"], GROUP, 2))
    event.role = "admin"
    assert "已将" in await bot.plugin.set_group_ban(event, OTHER, 60)


async def test_new_schedule_drops_old_skip(bot, monkeypatch):
    at = datetime(2026, 1, 1, 23, 30)
    monkeypatch.setattr(bot.app.curfew, "_clock", lambda: at)
    monkeypatch.setattr(
        curfew_module, "time", SimpleNamespace(time=lambda: at.timestamp())
    )
    await bot.app.curfew.set(*STORE, "23:00", "06:00")
    assert bot.app.store.curfew(*STORE)["active"]
    assert "下次" in await bot.say(ADMIN, "/关闭宵禁")
    assert bot.app.store.curfew(*STORE)["hold"] is False
    await bot.app.curfew.set(*STORE, "22:00", "07:00")
    data = bot.app.store.curfew(*STORE)
    assert data["hold"] is None and data["active"]


async def test_private_approval_picks_quoted_group(bot):
    await configure(bot, "join", switch=True, admin_audit=True)
    await configure(bot, "join", gid="200", switch=True, admin_audit=True)
    await bot.request("55", "", "a")
    notice = bot.qq.named("send_private_msg")[0]["message"]
    assert "（100）" in notice
    # 同一个人又申请了另一个群，排在前面
    await bot.app.store.save_request(
        "qq",
        "b",
        "200",
        {"flag": "b", "user_id": "55", "nickname": "网友55", "sub_type": "add"},
    )
    mid = bot.remember(BOT, notice)
    await bot.say(SUPER, reply(mid), "/批准", group="")
    calls = bot.qq.named("set_group_add_request")
    assert [c["flag"] for c in calls] == ["a"]


async def test_invited_blacklisted_user_is_kicked(bot):
    await bot.app.store.block(*STORE, MEMBER, "测试")
    await configure(bot, "welcome", enabled=True, text="hi", mute_time=60)
    await bot.notice("group_increase", MEMBER, sub_type="invite", operator_id=2)
    await bot.settle()
    assert bot.qq.named("set_group_kick")[0]["user_id"] == int(MEMBER)
    assert not bot.qq.named("set_group_ban")
    assert bot.group_texts() == []


async def test_failed_kick_of_blacklisted_user_is_quiet(bot):
    await bot.app.store.block(*STORE, OTHER, "测试")
    await configure(bot, "welcome", enabled=True, text="hi")
    bot.qq.fail["set_group_kick"] = "no permission"
    await bot.notice("group_increase", OTHER, sub_type="invite", operator_id=2)
    await bot.settle()
    assert bot.group_texts() == []


async def test_time_placeholder_uses_configured_zone(bot):
    bot.settings["timezone"] = "Pacific/Kiritimati"
    bot.app.sync_zone()
    try:
        await configure(bot, "welcome", enabled=True, at=False, text="{time}")
        await bot.notice("group_increase", MEMBER)
        await bot.settle()
        expected = datetime.now(clock.zone()).strftime("%Y-%m-%d %H:")
        assert bot.group_texts()[0].startswith(expected)
        assert clock.zone() is not None
    finally:
        bot.settings["timezone"] = "Asia/Shanghai"
        bot.app.sync_zone()


def test_bad_zone_falls_back_to_local():
    clock.configure("Not/AZone")
    try:
        assert clock.zone() is None
        assert clock.now().tzinfo is None
    finally:
        clock.configure("Asia/Shanghai")


def test_is_id_only_accepts_ascii_digits():
    assert base.is_id("123")
    assert not base.is_id("²")
    assert not base.is_id("１２")
    assert not base.is_id("")
    assert not base.is_id("-1")


@pytest.mark.parametrize(
    "error", [aiohttp.ClientConnectionError("x"), TimeoutError(), ValueError("x")]
)
async def test_download_errors_become_op_error(monkeypatch, error):
    async def broken(*_args):
        raise error

    monkeypatch.setattr(base, "_download", broken)
    with pytest.raises(base.OpError):
        await base.download("http://a.example/x")


def test_is_ref_blocks_path_tricks():
    for good in ("123", "ou_abc", "U0ABC", "-1001", "1700000000.123456", "a@b:c"):
        assert base.is_ref(good)
    for bad in ("a/b", "x/../users/1", "..", "a?b", "a#b", "a b", "", "x" * 200):
        assert not base.is_ref(bad)


async def test_tools_reject_path_like_ids(bot):
    event = await bot.event(bot._payload(ADMIN, ["x"], GROUP, 1))
    assert "格式" in await bot.plugin.kick_group_member(event, "4/../../users/1")
    assert not bot.qq.named("set_group_kick")
    text = await bot.plugin.manage_essence_message(event, "set", "1/../x")
    assert "格式" in text
    assert not bot.qq.named("set_essence_msg")


async def test_settings_live_in_plugin_config(bot):
    class Config(dict):
        saved = 0

        def save_config(self):
            Config.saved += 1

    config = Config(
        spam={"count": 999, "interval": "abc"}, llm_tools={"llm_auth": True}
    )
    bot.app.store.config = config
    try:
        settings = bot.app.store.settings()
        assert settings["spam_count"] == 50  # 配置页填超了，收回上限
        assert settings["spam_interval"] == 0.5
        assert settings["llm_auth"] is True
        assert settings["welcome_delay"] == 1.5
        # 面板保存写回插件配置
        await bot.app.store.save_settings({"welcome_delay": 3, "spam_count": 8})
        assert config["welcome"] == {"delay": 3}
        assert config["spam"]["count"] == 8
        assert Config.saved == 1
        assert bot.app.store.settings()["welcome_delay"] == 3
    finally:
        bot.app.store.config = None
