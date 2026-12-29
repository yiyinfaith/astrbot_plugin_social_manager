"""会话收费和使用名单。"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import re
import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from astrbot.api.provider import ProviderRequest
from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.provider.entities import (
    LLMResponse,
    ProviderMeta,
    ProviderType,
    TokenUsage,
)
from astrbot.core.utils.plugin_scope import plugin_scope
from conftest import GROUP, MEMBER, OTHER, PACKAGE, ROOT, SUPER, at, main
from test_web_and_tools import post

pricing = importlib.import_module(f"{PACKAGE}.core.pricing")
price_text = importlib.import_module(f"{PACKAGE}.core.price_text")
billing = importlib.import_module(f"{PACKAGE}.core.services.billing")
ledger_module = importlib.import_module(f"{PACKAGE}.core.ledger")

NOW = datetime(2026, 12, 20, 3, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
PRICE = 'tier("base", p * 2 + c * 8 + cr * 0.2)'
GROUP_ACCOUNT = ("qq", GROUP)
CHAT_ACCOUNT = ("qq", f"*chat:{MEMBER}")
UMO = f"qq:GroupMessage:{GROUP}"


class Model:
    """假的模型；一次对话用 80 万输入、20 万缓存、1000 输出，按 PRICE 收 1.648。"""

    def __init__(self, pid, kind=ProviderType.CHAT_COMPLETION):
        self.id, self.kind = pid, kind
        self.calls = 0
        self.usage = TokenUsage(input_other=800_000, input_cached=200_000, output=1000)
        self.error = None

    def meta(self):
        return ProviderMeta(self.id, self.get_model(), "fake", self.kind)

    def get_model(self):
        return f"{self.id}-model"

    async def text_chat(self, prompt="", **_kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return LLMResponse("assistant", usage=self.usage)

    async def text_chat_stream(self, prompt="", **_kwargs):
        self.calls += 1
        yield LLMResponse("assistant", is_chunk=True)
        if self.error:
            raise self.error
        yield LLMResponse("assistant", usage=self.usage)

    async def ask(self, questions, state=None, **_kwargs):
        self.calls += 1
        return dict.fromkeys(questions, True)


def facts(**extra):
    base = {
        "input_tokens": 1_000_000,
        "cached_tokens": 400_000,
        "output_tokens": 100_000,
        "total_tokens": 1_100_000,
        "day_calls": 3,
        "plugin": "",
        "model": "deepseek-flash",
        "chat_type": "group",
    }
    return {**base, **extra}


@pytest.fixture
async def shop(bot):
    """接好两个对话模型和一个决策模型的机器人。"""
    models = {
        "main": Model("main"),
        "other": Model("other"),
        "judge": Model("judge", ProviderType.DECISION),
    }
    bot.models = models
    bot.context.provider_manager = SimpleNamespace(inst_map=dict(models))
    bot.context.get_using_provider = lambda umo=None: models["main"]
    bot.app.billing.attach()
    await bot.app.ledger.save_price("main", PRICE)

    async def call_post(path, **body):
        return await post(bot, path, **body)

    bot.post = call_post
    return bot


async def configure(bot, scope="", section="billing", **config):
    await bot.app.store.save_section("qq", scope, section, config)


async def event_of(bot, uid, *message, group=GROUP):
    bot._mid += 1
    event = await bot.event(bot._payload(uid, message, group, bot._mid))
    await bot.dispatch(event)
    return event


async def call(event, func, plugin=""):
    token = current_message_event.set(event)
    try:
        with plugin_scope(f"作者/{plugin}" if plugin else None):
            return await func()
    finally:
        current_message_event.reset(token)


async def chat(bot, event):
    """主对话：先过等待阶段的钩子，放行后调用一次主模型，返回有没有放行。"""
    bot.sent = []
    await bot.plugin.check_chat_allowed(event)
    if event.is_stopped():
        return False
    await call(event, lambda: bot.models["main"].text_chat())
    return True


async def talk(bot, uid=MEMBER, group=GROUP):
    """群里 @ 机器人说话；私聊直接说。"""
    message = (at("10000"), "你好") if group else ("你好",)
    return await chat(bot, await event_of(bot, uid, *message, group=group))


def told(bot):
    return ["".join(getattr(x, "text", "") for x in item.chain) for item in bot.sent]


def balance(bot, account=GROUP_ACCOUNT):
    return pricing.money(bot.app.ledger.wallet(account).balance)


async def give(bot, account=GROUP_ACCOUNT, amount=None, days=None):
    await bot.app.ledger.set_wallet(
        account,
        None if amount is None else pricing.units(amount),
        None if days is None else int(time.time() + days * 86400),
        "测试",
    )


# ---------- 表达式 ----------


@pytest.mark.parametrize(
    ("source", "cost"),
    [
        ('tier("base", p * 2 + c * 8)', "2.8"),
        ('tier("base", p * 2 + c * 8 + cr * 0.2)', "2.08"),
        ('v1:tier("base", fixed(0.05))', "0.05"),
        ("fixed(0.05) + p * 1", "1.05"),
        ('len <= 32000 ? tier("s", p * 1) : tier("l", p * 3)', "3"),
        ('hour("Asia/Shanghai") < 8 ? fixed(0.01) : fixed(0.02)', "0.01"),
        ('hour("UTC") == 19 && weekday("UTC") == 6 ? 1 : 2', "1"),
        ("hour() == 3 && minute() == 30 && day() == 20 && month() == 12 ? 5 : 0", "5"),
        ("weekday() == 0 ? 1 : 2", "1"),
        ("day_calls < 5 ? 0 : fixed(1)", "0"),
        ('plugin == "" ? 1 : 2', "1"),
        ('has(model, "deepseek") ? 1 : 2', "1"),
        ("total_tokens / 1000 * 0.001", "1.1"),
        ("ceil(input_tokens / 300000) * 0.5", "2"),
        ("max(0.1, min(0.5, 0.3)) + floor(1.9) + abs(-1)", "2.3"),
        ("p * 1 + img * 5 + cc * 3", "1"),
        ("!(day_calls > 5) || 1 / 0 > 1 ? 1 : 2", "1"),
        ("0 - 1 + 3 % 2 * 4 - 2", "1"),
    ],
)
def test_price(source, cost):
    assert pricing.money(pricing.Price(source).cost(facts(), NOW)) == cost


@pytest.mark.parametrize(
    "source",
    [
        "",
        "p *",
        "p * 2)",
        "__import__('os')",
        "p.real",
        "foo * 2",
        "sum(1, 2)",
        "min(1)",
        'hour("Mars/Base")',
        "hour(model) > 1 ? 1 : 2",
        "p @ 2",
        "param('x') * 1",
        "(" * 80 + "1" + ")" * 80,
        "1 + " * 600 + "1",
        "nil",
    ],
)
def test_bad_price(source):
    with pytest.raises(pricing.PriceError):
        pricing.Price(source)


@pytest.mark.parametrize(
    "source",
    ["1 / 0", "day_calls - 10", "model * 2", "model > 1 ? 1 : 2", "999999999999 * 999"],
)
def test_price_that_cannot_be_computed(source):
    with pytest.raises(pricing.PriceError):
        pricing.Price(source).cost(facts(), NOW)


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "abc", None, "1e15", []])
def test_units_rejects(value):
    with pytest.raises(pricing.PriceError):
        pricing.units(value)


def test_money_and_remaining_time():
    assert pricing.money(pricing.units("12.50")) == "12.5"
    assert pricing.money(0) == "0"
    assert pricing.money(-1_500_000) == "-1.5"
    assert pricing.money(100_000_000) == "100"
    assert billing.remain(9 * 86400 + 3 * 3600) == "9 天 3 小时"
    assert billing.remain(2 * 3600 + 5 * 60) == "2 小时 5 分钟"
    assert billing.remain(30) == "1 分钟"


# ---------- 价格翻译成文字 ----------


@pytest.mark.parametrize(
    ("source", "summary", "rows"),
    [
        ("", "免费", []),
        ("fixed(0)", "免费", [["所有情况", "免费"]]),
        (
            'tier("base", p * 2 + c * 8)',
            "输入 2，输出 8（每百万 token）",
            [["所有情况", "2/百万 token", "8/百万 token"]],
        ),
        (
            'len <= 1000 ? p * 2 + cr * 0.2 : tier("b", p * 4)',
            "2 档：输入（没命中缓存）2～4，输入（命中缓存）0～0.2（每百万 token）",
            [
                ["输入 ≤ 1000 token", "2/百万 token", "0.2/百万 token"],
                ["输入 > 1000 token", "4/百万 token", "免费"],
            ],
        ),
        (
            "fixed(0.01) + input_tokens * 0.000002",
            "输入 2（每百万 token），每次 0.01",
            [["所有情况", "2/百万 token", "0.01/次"]],
        ),
        (
            "max(p * 2, fixed(0.001))",
            "输入 2（每百万 token），每次最低 0.001",
            [["所有情况", "2/百万 token", "0.001/次"]],
        ),
        (
            "ceil(characters / 1000) * 0.1",
            "向上取整（字数 ÷ 1000）× 0.1",
            [["所有情况", "向上取整（字数 ÷ 1000）× 0.1"]],
        ),
        ("members * 0.01", "群人数 × 0.01", [["所有情况", "群人数 × 0.01"]]),
        ("img * 5 + c * 8", "输出 8（每百万 token）", [["所有情况", "8/百万 token"]]),
        ("items * 0.1 + 0", "每条 0.1", [["所有情况", "0.1/条"]]),
    ],
)
def test_price_in_words(source, summary, rows):
    result = price_text.describe(source)
    assert (result["summary"], result["rows"]) == (summary, rows)
    assert bool(result["notes"]) is ("img" in source)


@pytest.mark.parametrize(
    ("condition", "yes", "no"),
    [
        ('hour("Asia/Shanghai") < 8', "0～8 点（北京时间）", "8～24 点（北京时间）"),
        (
            'hour("UTC") >= 22 || hour("UTC") < 6',
            "22 点～次日 6 点（UTC）",
            "6～22 点（UTC）",
        ),
        ("weekday() == 0 || weekday() == 6", "周六、周日", "周一～周五"),
        ("day() % 2 == 0", "几号 除以 2 的余数 等于 0", "几号 除以 2 的余数 不等于 0"),
        (
            'chat_type == "group" && members > 200',
            "群聊，群人数 > 200 人",
            "私聊 或 群人数 ≤ 200 人",
        ),
        ('!has(model, "flash")', "模型不含「flash」", "模型含「flash」"),
        ('plugin == ""', "主对话", "插件调用"),
        ("100 <= day_calls", "今天已用 ≥ 100 次", "今天已用 < 100 次"),
        ("day_calls > month_calls", "今天已用 > 本月已用", "今天已用 ≤ 本月已用"),
    ],
)
def test_conditions_in_words(condition, yes, no):
    rows = price_text.describe(f"{condition} ? 1 : 2")["rows"]
    assert rows == [[yes, "1/次"], [no, "2/次"]]


def test_tiers_are_merged_and_bounded():
    source = "len <= 10 ? p : len <= 20 ? p * 2 : len <= 15 ? p * 9 : p * 3"
    rows = price_text.describe(source)["rows"]
    # 走不到的档位不列
    assert [r[0] for r in rows] == [
        "输入 ≤ 10 token",
        "输入 > 10 且 ≤ 20 token",
        "输入 > 20 token",
    ]
    source = " + ".join(f"(day_calls < {i} ? 1 : 2)" for i in range(8))
    result = price_text.describe(source)
    assert not result["rows"] and "试算" in result["notes"][0]


def test_words_agree_with_the_bill():
    """翻译出来的单价要和真正扣的钱一致。"""
    source = "len <= 500000 ? p * 1.5 + cr * 0.3 + c * 7 : p * 3 + cr + c * 9"
    for row, total in zip(
        price_text.describe(source)["rows"], (400_000, 1_000_000), strict=True
    ):
        fresh, cached, output = (float(x.partition("/")[0]) for x in row[1:])
        used = facts(input_tokens=total, cached_tokens=100_000, output_tokens=200_000)
        expected = fresh * (total - 100_000) + cached * 100_000 + output * 200_000
        assert pricing.Price(source).cost(used, NOW) == round(expected)


def test_guide_examples_work():
    """语法说明里的例子都能用。"""
    text = (ROOT / "views/dashboard/price-guide.js").read_text(encoding="utf-8")
    found = re.findall(r'"((?:[^"\\]|\\.)*)"|\'([^\']*)\'|`([^`]*)`', text)
    words = [next(filter(None, x), "") for x in found]
    samples = [
        w.replace("${TZ}", 'hour("Asia/Shanghai")')
        for w in words
        if not re.search(r"[\u4e00-\u9fff　]", w.replace("备用", ""))
        and re.search(r"[*?]|^fixed\(", w)
    ]
    assert len(samples) > 60
    for source in samples:
        assert price_text.describe(source)["summary"]
        pricing.Price(source).cost(
            facts(
                characters=1,
                items=1,
                balance=1,
                members=1,
                session="1",
                platform="x",
                provider="x",
                day_tokens=1,
                day_cost=1,
                month_calls=1,
                month_tokens=1,
                month_cost=1,
            ),
            NOW,
        )


# ---------- 按用量 ----------


async def test_free_by_default(shop):
    assert await talk(shop)
    assert not told(shop)
    assert not shop.app.ledger.accounts()
    assert not await shop.app.ledger.days(GROUP_ACCOUNT, 7)


async def test_usage_is_charged_to_the_group(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=10)
    assert await talk(shop, MEMBER) and await talk(shop, OTHER)
    assert balance(shop) == "6.704"
    today = (await shop.app.ledger.days(GROUP_ACCOUNT, 7))[0]
    assert (today["calls"], pricing.money(today["cost"])) == (2, "3.296")


async def test_no_balance_blocks_and_tells_every_time(shop):
    await configure(shop, mode="按用量")
    for _ in range(2):
        assert not await talk(shop)
        assert len(told(shop)) == 1
        assert "余额不足" in told(shop)[0] and "/bot充值" in told(shop)[0]
    assert shop.models["main"].calls == 0
    await configure(shop, mode="按用量", notice=False)
    assert not await talk(shop) and not told(shop)


async def test_balance_may_go_negative_once(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=1)
    event = await event_of(shop, MEMBER, at("10000"), "你好")
    assert await chat(shop, event)
    assert balance(shop) == "-0.648"
    # 同一轮里的后续调用不会断在半路
    await call(event, lambda: shop.models["main"].text_chat())
    assert not await talk(shop)


async def test_rate_multiplies_the_model_price(shop):
    await configure(shop, mode="按用量", rate=2)
    await configure(shop, scope=GROUP, mode="按用量", rate=0.5)
    await configure(shop, section="chat_billing", mode="按用量", rate=1.5)
    await give(shop, amount=10)
    await give(shop, CHAT_ACCOUNT, amount=10)
    assert await talk(shop) and await talk(shop, group="")
    assert balance(shop) == "9.176" and balance(shop, CHAT_ACCOUNT) == "7.528"
    assert "按用量，0.5 倍" in await shop.say(MEMBER, "/bot余额")
    # 倍率为 0 就是免费，没有余额也能用
    await configure(shop, scope=GROUP, mode="按用量", rate=0)
    await give(shop, amount=0)
    assert await talk(shop) and balance(shop) == "0"
    # 先乘倍率再取整，很小的单价不会先被抹掉
    tiny = pricing.Price("fixed(0.0000004)")
    assert (tiny.cost(facts(), NOW), tiny.cost(facts(), NOW, 10)) == (0, 4)
    # 按天的价格不乘倍率
    await configure(shop, scope=GROUP, mode="按天", day_price=1, rate=3)
    await give(shop, amount=5)
    assert await talk(shop) and balance(shop) == "4"


async def test_failed_and_unknown_usage_are_free(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=10)
    model = shop.models["main"]
    model.usage = None
    assert await talk(shop)
    model.error = RuntimeError("上游错误")
    event = await event_of(shop, MEMBER, at("10000"), "你好")
    with pytest.raises(RuntimeError):
        await chat(shop, event)

    async def stream():
        async for _ in model.text_chat_stream():
            pass

    with pytest.raises(RuntimeError):
        await call(event, stream)
    assert balance(shop) == "10"


async def test_stream_is_charged_once(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=10)
    event = await event_of(shop, MEMBER, at("10000"), "你好")
    await shop.plugin.check_chat_allowed(event)

    async def all_of_it():
        return [x async for x in shop.models["main"].text_chat_stream()]

    assert len(await call(event, all_of_it)) == 2
    assert balance(shop) == "8.352"

    async def stop_after(count):
        stream = shop.models["main"].text_chat_stream()
        for _ in range(count):
            await anext(stream)
        await stream.aclose()

    # 中途断开没有完整用量，不收费；最后一条已经拿到就照常收
    await call(event, lambda: stop_after(1))
    assert balance(shop) == "8.352"
    await call(event, lambda: stop_after(2))
    assert balance(shop) == "6.704"


async def test_plugin_calls_are_charged_by_their_model(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=10)
    ledger, models = shop.app.ledger, shop.models
    await ledger.save_price("other", 'plugin == "plugin_x" ? fixed(1) : fixed(3)')
    await ledger.save_price("judge", "items * 0.1")
    event = await event_of(shop, MEMBER, "普通聊天")
    await call(event, lambda: models["other"].text_chat(), "plugin_x")
    assert balance(shop) == "9"
    await call(event, lambda: models["judge"].ask({"a": "问", "b": "题"}, "状态"))
    assert balance(shop) == "8.8"
    rows, _ = await ledger.usage(None, "", 1)
    assert {(r["provider"], r["plugin"]) for r in rows} == {
        ("other", "plugin_x"),
        ("judge", ""),
    }


async def test_unpriced_models_are_free(shop):
    await shop.app.ledger.save_price("main", "")
    await configure(shop, mode="按用量")
    assert await talk(shop)
    assert balance(shop) == "0"


async def test_free_quota_then_charge(shop):
    await configure(shop, mode="按用量")
    await shop.app.ledger.save_price("main", "day_calls < 2 ? 0 : fixed(1)")
    assert await talk(shop) and await talk(shop)
    assert not await talk(shop)
    await give(shop, amount=1)
    assert await talk(shop)
    assert balance(shop) == "0"


async def test_calls_outside_a_chat_are_ignored(shop):
    await configure(shop, mode="按用量")
    await shop.models["main"].text_chat()
    event = await event_of(shop, MEMBER, "普通聊天")
    # 后台任务带着很久以前的消息，不能算到那个群头上
    event.created_at = time.time() - 7200
    await call(event, lambda: shop.models["main"].text_chat())
    assert shop.models["main"].calls == 2 and not shop.app.ledger.accounts()


async def test_background_calls_are_blocked_silently(shop):
    """主动接话每条消息都要判断一次，没余额时拦下但不能刷屏。"""
    await configure(shop, mode="按用量")
    event = await event_of(shop, MEMBER, "普通聊天")
    assert event.get_extra("model_calls_blocked") is True
    shop.sent = []
    with pytest.raises(billing.ModelBlocked) as error:
        await call(event, lambda: shop.models["judge"].ask({"a": "接话吗"}))
    assert error.value.session_blocked and not told(shop)
    # 别的插件判断后要接话，同样静默
    event.is_at_or_wake_command = True
    assert not await chat(shop, event) and not told(shop)


async def test_commands_can_use_free_models(shop):
    await configure(shop, mode="按用量")
    event = await event_of(shop, MEMBER, "/总结一下")
    shop.sent = []
    await call(event, lambda: shop.models["other"].text_chat())
    assert not told(shop)
    for _ in range(2):
        with pytest.raises(billing.ModelBlocked):
            await call(event, lambda: shop.models["main"].text_chat())
    # 一条指令只提示一次
    assert len(told(shop)) == 1


async def test_admin_can_always_chat_but_is_charged(shop):
    await configure(shop, mode="按用量")
    assert await talk(shop, SUPER)
    assert balance(shop) == "-1.648"
    event = await event_of(shop, SUPER, "普通聊天")
    with pytest.raises(billing.ModelBlocked):
        await call(event, lambda: shop.models["judge"].ask({"a": "接话吗"}))


async def test_at_all_does_not_trigger_the_notice(shop):
    await configure(shop, mode="按用量")
    event = await event_of(shop, MEMBER, at("all"), "开会")
    assert not await chat(shop, event) and not told(shop)


async def test_private_chat_has_its_own_account(shop):
    await configure(shop, section="chat_billing", mode="按用量")
    assert not await talk(shop, group="") and told(shop)
    await give(shop, CHAT_ACCOUNT, amount=5)
    assert await talk(shop, group="")
    assert balance(shop, CHAT_ACCOUNT) == "3.352"
    # 群聊没有开收费
    assert await talk(shop)
    assert balance(shop) == "0"


async def test_each_group_can_differ(shop):
    await configure(shop, mode="按用量")
    await configure(shop, scope=GROUP, mode="免费")
    assert await talk(shop)


# ---------- 按天 ----------


async def test_daily_price_renews_from_balance(shop):
    await configure(shop, mode="按天", day_price=0.5)
    assert not await talk(shop)
    assert "已到期" in told(shop)[0] or "有效期" in told(shop)[0]
    await give(shop, amount=1.2)
    for _ in range(3):
        assert await talk(shop)
    # 24 小时内只扣一次，用量不另外收费
    assert balance(shop) == "0.7"
    left = shop.app.ledger.wallet(GROUP_ACCOUNT).expires_at - time.time()
    assert 86380 < left <= 86401
    await give(shop, days=-1)
    assert await talk(shop) and balance(shop) == "0.2"
    await give(shop, days=-1)
    assert not await talk(shop)


async def test_daily_without_price_needs_a_day_card(shop):
    await configure(shop, mode="按天")
    await give(shop, amount=100)
    assert not await talk(shop)
    await give(shop, days=3)
    assert await talk(shop) and balance(shop) == "100"


async def test_valid_period_waives_usage(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=1, days=1)
    assert await talk(shop) and balance(shop) == "1"


async def test_renewal_is_bought_once_when_concurrent(shop):
    await configure(shop, mode="按天", day_price=1)
    await give(shop, amount=3)
    event = await event_of(shop, MEMBER, "普通聊天")
    await asyncio.gather(
        *(call(event, lambda: shop.models["judge"].ask({"a": "?"})) for _ in range(8))
    )
    assert balance(shop) == "2"


# ---------- 停用全部功能 ----------


async def test_stop_all(shop):
    await configure(shop, mode="按用量", stop_all=True)
    await configure(shop, section="welcome", enabled=True, text="欢迎")
    assert "余额不足" in await shop.say(MEMBER, "/群友信息")
    assert shop.stopped
    assert await shop.say(MEMBER, "普通聊天") == "" and shop.stopped
    assert "余额 0" in await shop.say(MEMBER, "/bot余额")
    await shop.notice("group_increase", MEMBER, sub_type="approve")
    assert not shop.group_texts()
    # 管理员不受影响
    await shop.say(SUPER, "/群友信息")
    assert not shop.stopped or "余额不足" not in "".join(told(shop))
    await give(shop, amount=1)
    await shop.notice("group_increase", MEMBER, sub_type="approve")
    assert shop.group_texts()


async def test_other_features_work_by_default(shop):
    await configure(shop, mode="按用量")
    assert "余额不足" not in await shop.say(MEMBER, "/群友信息")


# ---------- 卡密和指令 ----------


async def test_recharge_balance_and_bill(shop):
    await configure(shop, mode="按用量")
    ledger = shop.app.ledger
    money_card = (await ledger.create_cards("balance", pricing.units(10), 1, "活动"))[0]
    day_card = (await ledger.create_cards("days", 30 * 86400, 1, ""))[0]
    assert "用法：bot充值 卡密" in await shop.say(MEMBER, "/bot充值")
    assert "卡密" in await shop.say(MEMBER, "/bot充值 BOT-123")
    assert balance(shop) == "0"
    text = await shop.say(MEMBER, f"/bot充值 {money_card.lower()}")
    assert "本群充值成功，到账 10" in text and "余额 10" in text
    await shop.say(OTHER, f"/bot充值 {money_card}")
    assert balance(shop) == "10"
    assert await talk(shop, OTHER)
    text = await shop.say(OTHER, "/bot余额")
    assert "余额 8.352" in text and "今天消费 1.648" in text
    text = await shop.say(OTHER, f"/bot充值 {day_card}")
    assert "到账 30 天" in text and "还剩 29 天 23 小时" in text
    text = await shop.say(OTHER, "/bot账单")
    assert "消费 1.648" in text and "余额 +10" in text and "有效期 +30 天" in text
    rows, total = await ledger.cards(True, "", 1)
    assert total == 2 and {r["user_id"] for r in rows} == {MEMBER, OTHER}


async def test_recharge_in_private(shop):
    codes = await shop.app.ledger.create_cards("balance", pricing.units(5), 3, "")
    await shop.say(MEMBER, "大家好")
    text = await shop.say(MEMBER, f"bot充值 {codes[0]}", group="")
    assert "到账 5" in text and "不收费" in text
    assert balance(shop, CHAT_ACCOUNT) == "5"
    assert "没有找到群" in await shop.say(MEMBER, f"bot充值 {codes[1]} 999", group="")
    text = await shop.say(MEMBER, f"bot充值 {codes[1]} {GROUP}", group="")
    assert f"群 {GROUP} 充值成功" in text and balance(shop) == "5"
    assert "请私聊" in await shop.say(MEMBER, f"/bot充值 {codes[2]} 999")
    assert "这个会话不收费" in await shop.say(MEMBER, "/bot余额")


async def test_daily_balance_text(shop):
    await configure(shop, mode="按天", day_price=2)
    await give(shop, amount=7)
    text = await shop.say(MEMBER, "/bot余额")
    assert "还没有有效期" in text and "余额 7，每天 2，够用 3 天" in text


async def test_card_is_used_once_when_concurrent(shop):
    ledger = shop.app.ledger
    code = (await ledger.create_cards("balance", 1_000_000, 1, ""))[0]
    results = await asyncio.gather(
        *(ledger.redeem(("qq", str(i)), code, "3") for i in range(6)),
        return_exceptions=True,
    )
    assert sum(not isinstance(x, Exception) for x in results) == 1
    assert sum(w.balance for w in ledger.accounts().values()) == 1_000_000


async def test_ledger_survives_restart(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=10, days=-1)
    assert await talk(shop)
    before = shop.app.ledger
    after = ledger_module.Ledger(before.path)
    await after.open()
    try:
        day = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
        assert after.accounts() == before.accounts()
        assert after.prices() == before.prices()
        assert after.session(UMO) == GROUP_ACCOUNT
        assert tuple(after.totals(GROUP_ACCOUNT, day)) == tuple(
            before.totals(GROUP_ACCOUNT, day)
        )
        assert after.totals(GROUP_ACCOUNT, day)[0][0] == 1
    finally:
        await after.close()


# ---------- 提供商 ----------


async def test_wrapping_follows_reload_and_unload(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=10)
    fresh = Model("main")
    shop.models["main"] = shop.context.provider_manager.inst_map["main"] = fresh
    shop.app.billing.attach()
    assert await talk(shop) and balance(shop) == "8.352"
    other = shop.models["other"]
    ours = other.text_chat

    async def theirs(*args, **kwargs):
        return await ours(*args, **kwargs)

    other.text_chat = theirs
    shop.app.billing.stop()
    assert "text_chat" not in vars(fresh) and "ask" not in vars(shop.models["judge"])
    # 别的插件又包了一层的还原不了，但不再计费和拦截
    await give(shop, amount=0)
    event = await event_of(shop, MEMBER, "普通聊天")
    await call(event, lambda: other.text_chat())
    assert other.text_chat is theirs and other.calls == 1


async def test_nested_calls_count_once(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=10)
    main_model = shop.models["main"]

    class Router(Model):
        async def text_chat(self, prompt="", **kwargs):
            return await main_model.text_chat(prompt, **kwargs)

    router = shop.context.provider_manager.inst_map["router"] = Router("router")
    shop.app.billing.attach()
    await shop.app.ledger.save_price("router", "fixed(2)")
    event = await event_of(shop, MEMBER, at("10000"), "你好")
    await call(event, lambda: router.text_chat())
    assert balance(shop) == "8"
    await call(event, lambda: main_model.text_chat())
    assert balance(shop) == "6.352"


def test_listener_runs_first():
    assert main.LISTENER_PRIORITY >= 2**63 - 1


# ---------- 其他插件和执行器 ----------


async def agent_turn(bot, event, role="assistant"):
    """主对话交给 Dify：没有等待阶段，直接到请求钩子，返回有没有放行。"""
    bot.sent = []
    await bot.plugin.prepare_request(event, ProviderRequest())
    if event.is_stopped():
        return False
    await bot.plugin.finish_agent(event, None, LLMResponse(role))
    return True


async def test_external_agents_are_blocked_and_charged(shop):
    shop.settings["agent"] = {"runtime": "dify", "config": {}}
    shop.context.astrbot_config_mgr = SimpleNamespace(confs={"default": shop.settings})
    await configure(shop, mode="按用量", rate=2)
    hello = (at("10000"), "你好")
    # 没定价就免费，哪怕 AstrBot 里选着的对话模型要钱
    assert await agent_turn(shop, await event_of(shop, MEMBER, *hello))
    await shop.post(
        "billing/price", id="agent:dify", expression="fixed(0.5)", save=True
    )
    event = await event_of(shop, MEMBER, *hello)
    assert not await agent_turn(shop, event) and "余额不足" in told(shop)[0]
    await give(shop, amount=3)
    event = await event_of(shop, MEMBER, *hello)
    assert await agent_turn(shop, event) and balance(shop) == "2"
    # 一轮只收一次，失败的不收
    await shop.plugin.finish_agent(event, None, LLMResponse("assistant"))
    event = await event_of(shop, MEMBER, *hello)
    assert await agent_turn(shop, event, "err") and balance(shop) == "2"
    rows = (await shop.post("billing/usage"))["rows"]
    assert [(r["provider"], r["plugin"], r["calls"]) for r in rows] == [("Dify", "", 2)]
    models = (await shop.post("billing/models"))["models"]
    assert (models[-1]["id"], models[-1]["kind"]) == ("agent:dify", "agent")
    for bad in ("p * 2", "characters * 1"):
        assert failed(await shop.post("billing/price", id="agent:dify", expression=bad))
    assert failed(await shop.post("billing/price", id="agent:coze", expression="1"))


async def test_external_agents_follow_days_and_lists(shop):
    shop.settings["agent"] = {"runtime": "coze"}
    await configure(shop, mode="按天")
    event = await event_of(shop, MEMBER, at("10000"), "你好")
    assert not await agent_turn(shop, event) and told(shop)
    await give(shop, days=1)
    event = await event_of(shop, MEMBER, at("10000"), "你好")
    assert await agent_turn(shop, event)
    event = await event_of(shop, MEMBER, at("10000"), "你好")
    await lists(shop, "use_groups", black_list=[GROUP])
    assert not await agent_turn(shop, event)


async def test_own_models_are_not_charged_twice(shop):
    """AstrBot 自己的执行器也会触发请求和完成的钩子。"""
    await configure(shop, mode="按用量")
    await give(shop, amount=10)
    event = await event_of(shop, MEMBER, at("10000"), "你好")
    assert await chat(shop, event) and await agent_turn(shop, event)
    assert balance(shop) == "8.352"


async def test_errors_of_other_plugins_do_not_spam(shop):
    await configure(shop, mode="按用量")

    async def blocked(event):
        with pytest.raises(billing.ModelBlocked) as caught:
            await call(event, lambda: shop.models["main"].text_chat())
        return caught.value

    async def shown(event, text):
        event.set_result(event.plain_result(text))
        await shop.plugin.finish_reply(event)
        return event.get_result().get_plain_text()

    # 群友发的指令：提示过一次，插件抛出来的报错不再发
    event = await event_of(shop, MEMBER, "/总结一下")
    shop.sent = []
    error = await blocked(event)
    assert len(told(shop)) == 1
    outer = RuntimeError("总结失败")
    outer.__cause__ = error
    await shop.plugin.hide_blocked_error(event, "x", "y", ValueError("别的错"), "")
    assert not event.is_stopped()
    assert "余额不足" in await shown(event, f"总结失败：{error}")
    await shop.plugin.hide_blocked_error(event, "x", "y", outer, "")
    assert event.is_stopped()
    # 插件自己想接话：连它回复的报错也不发，正常的回复不受影响
    event = await event_of(shop, MEMBER, "普通聊天")
    error = await blocked(event)
    assert await shown(event, f"总结失败：{error}") == ""
    assert await shown(event, "今日运势：吉") == "今日运势：吉"


async def test_wrapped_methods_look_the_same(shop):
    for name in ("text_chat", "text_chat_stream"):
        ours = getattr(shop.models["main"], name)
        assert inspect.signature(ours) == inspect.signature(getattr(Model("x"), name))


# ---------- 使用名单 ----------


async def lists(bot, kind, **body):
    body = {"white": False, **body}
    result = await bot.post("account/blacklist", platform_id="qq", kind=kind, **body)
    return result["blocked"][kind]


async def test_usage_lists_start_empty(shop):
    result = await shop.post("account", platform_id="qq")
    assert set(result["blocked"]) == {"users", "groups", "use_users", "use_groups"}
    for row in result["blocked"].values():
        assert not row["white"]
        assert not row["black_list"] and not row["white_list"]
    assert result["sections"]["refuse"]["config"]["notice"] is False
    await shop.say(MEMBER, "你好")
    assert not shop.stopped


async def test_blocked_group(shop):
    await configure(shop, section="welcome", enabled=True, text="欢迎")
    await lists(shop, "use_groups", black_list=[GROUP])
    assert await shop.say(MEMBER, "/群友信息") == "" and shop.stopped
    await shop.notice("group_increase", MEMBER, sub_type="approve")
    assert not shop.group_texts()
    await configure(shop, section="refuse", notice=True, text="不能用")
    assert await shop.say(MEMBER, "/群友信息") == "不能用"
    assert await shop.say(MEMBER, at("10000"), "你好") == "不能用"
    assert await shop.say(MEMBER, "普通聊天") == "" and shop.stopped
    assert "不能用" not in await shop.say(SUPER, "/bot余额")


async def test_blocked_person(shop):
    await lists(shop, "use_users", black_list=[MEMBER])
    assert await shop.say(MEMBER, "/群友信息") == "" and shop.stopped
    assert await shop.say(MEMBER, "你好", group="") == "" and shop.stopped
    await shop.say(OTHER, "你好")
    assert not shop.stopped
    # 违禁词照样管
    await configure(shop, section="guard", custom_ban_words=["坏词"])
    await shop.say(MEMBER, "坏词")
    assert shop.qq.named("delete_msg")


async def test_white_lists(shop):
    await lists(shop, "use_users", white=True, white_list=[OTHER])
    await shop.say(MEMBER, "你好", group="")
    assert shop.stopped
    await shop.say(OTHER, "你好", group="")
    assert not shop.stopped
    # 用户白名单不管群里的人
    await shop.say(MEMBER, "你好")
    assert not shop.stopped
    await lists(shop, "use_groups", white=True, white_list=["999"])
    await shop.say(MEMBER, "你好")
    assert shop.stopped
    await lists(shop, "use_groups", white=True, white_list=["999", GROUP])
    await shop.say(MEMBER, "你好")
    assert not shop.stopped


async def test_blocked_session_cannot_use_models(shop):
    event = await event_of(shop, MEMBER, "普通聊天")
    await lists(shop, "use_groups", black_list=[GROUP])
    with pytest.raises(billing.ModelBlocked):
        await call(event, lambda: shop.models["main"].text_chat())
    assert not await chat(shop, event)


# ---------- 页面接口 ----------


def failed(result):
    return result.get("status") == "error"


async def test_models_and_prices(shop):
    result = await shop.post("billing/models")
    assert [m["id"] for m in result["models"]] == ["main", "other", "judge"]
    assert result["models"][0]["expression"] == PRICE and not result["in_use"]
    sample = {"input": 1_000_000, "cached": 0, "output": 0}
    other = {"id": "other", "expression": "p * 3"}
    tried = await shop.post("billing/price", **other, sample=sample)
    assert tried["price"]["summary"] == "输入 3（每百万 token）"
    assert tried["cost"] == "3" and not shop.app.ledger.price("other")
    await shop.post("billing/price", **other, save=True)
    assert shop.app.ledger.price("other") == "p * 3"
    for bad in (
        {"id": "judge", "expression": "p * 3"},
        {"id": "other", "expression": "characters * 3"},
        {"id": "other", "expression": "p *"},
        {"id": "other", "expression": "1 / 0"},
        {"id": "nope", "expression": "1"},
        {"id": "other", "expression": "p", "sample": {"input": 1, "cached": 2}},
    ):
        assert failed(await shop.post("billing/price", save=True, **bad))
    assert shop.app.ledger.price("other") == "p * 3"
    await shop.post("billing/price", id="other", expression="", save=True)
    assert not shop.app.ledger.price("other")
    # 停用的模型还能看到并清掉价格
    del shop.context.provider_manager.inst_map["main"]
    gone = (await shop.post("billing/models"))["models"][-1]
    assert (gone["id"], gone["loaded"]) == ("main", False)
    await shop.post("billing/price", id="main", expression="", save=True)
    assert len((await shop.post("billing/models"))["models"]) == 2


async def test_card_api(shop):
    create = "billing/cards/create"
    made = await shop.post(create, kind="balance", value="12.5", count=3, note="活动")
    assert len(set(made["codes"])) == 3
    await shop.post(create, kind="days", value=30, count=1)
    for bad in (
        {"kind": "balance", "value": "0", "count": 1},
        {"kind": "balance", "value": "x", "count": 1},
        {"kind": "days", "value": 1.5, "count": 1},
        {"kind": "days", "value": 30, "count": 101},
        {"kind": "days", "value": 30, "count": True},
        {"kind": "other", "value": 30, "count": 1},
    ):
        assert failed(await shop.post(create, **bad))
    result = await shop.post("billing/cards", state="unused", query="活动")
    assert result["total"] == 3 and result["cards"][0]["value"] == "12.5"
    await shop.say(MEMBER, f"/bot充值 {made['codes'][0]}")
    used = (await shop.post("billing/cards", state="used"))["cards"][0]
    assert used["by"]["name"] == "测试群"
    assert (used["by"]["id"], used["by"]["chat"], used["user_id"]) == (
        GROUP,
        False,
        MEMBER,
    )
    # 用过的删不掉，记录要留着
    result = await shop.post("billing/cards/delete", codes=made["codes"])
    assert result["deleted"] == 2
    assert (await shop.post("billing/cards"))["total"] == 2


async def test_account_api(shop):
    await configure(shop, mode="按用量")
    await shop.say(MEMBER, "你好")
    rows = (await shop.post("billing/accounts", platform_id="qq"))["accounts"]
    assert [(r["id"], r["name"], r["stopped"], r["mode"]) for r in rows] == [
        (GROUP, "测试群", True, "按用量")
    ]
    until = int(time.time()) + 86400
    body = {"platform_id": "qq", "id": GROUP, "chat": False}
    result = await shop.post(
        "billing/account", **body, balance="20", expires_at=until, note="补偿"
    )
    assert result["wallet"] == {"balance": "20", "expires_at": until}
    result = await shop.post("billing/account", **body, balance="-1.5")
    assert result["wallet"] == {"balance": "-1.5", "expires_at": until}
    detail = await shop.post("group", platform_id="qq", group_id=GROUP)
    assert detail["wallet"] == result["wallet"]
    assert detail["sections"]["billing"]["config"]["mode"] == "按用量"
    log = await shop.post("billing/log")
    assert log["total"] == 2 and "补偿" in [x["note"] for x in log["rows"]]
    for rate in (-1, 1001, "x", None):
        config = {**detail["sections"]["billing"]["config"], "rate": rate}
        body_ = {"platform_id": "qq", "group_id": GROUP, "section": "billing"}
        assert failed(await shop.post("group/section", **body_, config=config))
    for bad in (
        {"balance": "abc"},
        {"expires_at": -1},
        {"id": "*x", "balance": "1"},
        {"platform_id": "nope", "balance": "1"},
    ):
        assert failed(await shop.post("billing/account", **{**body, **bad}))


async def test_usage_api(shop):
    await configure(shop, mode="按用量")
    await give(shop, amount=10)
    await talk(shop)
    row = (await shop.post("billing/usage"))["rows"][0]
    assert (row["calls"], row["input"], row["cached"], row["cost"]) == (
        1,
        1_000_000,
        200_000,
        "1.648",
    )


# ---------- 查看价格 ----------


def test_outline_is_final_price():
    known = {"chat_type": "group", "session": GROUP, "model": "m"}
    outline = price_text.outline
    assert outline("", 1, known) == outline(PRICE, 0, known) == []
    assert outline("fixed(0)", 1, known) == []
    assert outline(PRICE, 1.5, known) == [
        "每百万 token 输入 3 元，命中缓存 0.3 元，输出 12 元"
    ]
    assert outline("fixed(0.01)", 2, known) == ["每次 0.02 元"]
    assert outline("day_calls < 20 ? fixed(0) : fixed(1)", 1, known) == [
        "今天已用 < 20 次：免费",
        "今天已用 ≥ 20 次：每次 1 元",
    ]
    text = outline("ceil(p) * 2", 3, known)[0]
    assert "÷ 100 万 × 3 元" in text
    many = " + ".join(f"(day_calls < {i} ? 1 : 2)" for i in range(8))
    assert len(outline(many, 1, known)) == 1


def test_outline_hides_other_sessions():
    """给别的群单独定的价格、别的模型的档位不显示。"""
    known = {"chat_type": "group", "session": GROUP, "model": "a-flash"}
    source = (
        'session == "987654" ? fixed(9) : chat_type == "private" ? fixed(8) : '
        'has(model, "pro") || session == "555" ? fixed(7) : fixed(1)'
    )
    assert price_text.outline(source, 1, known) == ["每次 1 元"]
    assert price_text.outline(source, 1, known | {"session": "987654"}) == ["每次 9 元"]
    mixed = 'session == "987654" && day_calls < 5 ? fixed(9) : fixed(1)'
    assert price_text.outline(mixed, 1, known) == ["每次 1 元"]


async def test_price_command(shop):
    assert await shop.say(MEMBER, "/bot价格") == "本群不收费"
    await configure(shop, mode="按用量", rate=0.5)
    await give(shop, amount=3)
    text = await shop.say(MEMBER, "/bot价格")
    assert text.splitlines() == [
        "本群按用量收费，余额 3 元",
        "",
        "当前模型 main-model：每百万 token 输入 1 元，命中缓存 0.1 元，输出 4 元",
        "",
        "发送 /bot价格 全部 查看所有模型的价格",
    ]
    await shop.app.ledger.save_price("judge", "fixed(0.1)")
    text = await shop.say(MEMBER, "/bot价格 全部")
    assert "judge-model（决策）：每次 0.05 元" in text
    assert "main-model：" in text and "other-model" not in text
    assert "没有列出的模型免费" in text
    assert "用法：bot价格" in await shop.say(MEMBER, "/bot价格 别的")
    assert "/bot价格 查看价格" in await shop.say(MEMBER, "/bot余额")
    # 私聊里普通用户也能用
    await configure(shop, section="chat_billing", mode="按用量")
    assert "当前私聊按用量收费" in await shop.say(MEMBER, "bot价格", group="")


async def test_price_command_by_day_and_when_stopped(shop):
    await configure(shop, mode="按天", day_price=2, stop_all=True)
    text = await shop.say(MEMBER, "/bot价格")
    assert "每天 2 元" in text and "还没有有效期" in text and "token" not in text
    await configure(shop, mode="按天", stop_all=True)
    assert "用天数卡充值" in await shop.say(MEMBER, "/bot价格")
    await configure(shop, mode="按用量", stop_all=True)
    assert "当前模型" in await shop.say(MEMBER, "/bot价格")
    await configure(shop, mode="按用量")
    assert not await talk(shop)
    assert "/bot价格 查看价格" in told(shop)[0]
