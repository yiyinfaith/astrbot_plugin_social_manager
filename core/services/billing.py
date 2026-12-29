"""收费：按用量或按天向会话收费，没余额或到期时不让调用模型。

AstrBot 没有「调用模型之前」的公共钩子，所以把每个提供商实例的调用方法包一层：调用前看
会话还能不能用，调用成功后按实际用量扣费。主程序和其他插件用的都是这些实例。
"""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain
from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.utils.plugin_scope import current_plugin_id

from .. import clock
from ..ledger import BALANCE, DAY, Account, Usage, Wallet
from ..price_text import outline
from ..pricing import Price, PriceError, compile_price, money, units
from ..schema import BY_DAY, BY_USAGE, FREE, ConfigError
from ..store import CHAT_PREFIX, chat_scope
from .access import is_direct

if TYPE_CHECKING:
    from ..app import App, Call

# 提供商类型 -> 要包的方法
METHODS = {
    "chat_completion": ("text_chat", "text_chat_stream"),
    "decision": ("ask",),
    "speech_to_text": ("get_text",),
    "text_to_speech": ("get_audio", "get_audio_stream"),
    "embedding": ("get_embedding", "get_embeddings"),
    "rerank": ("rerank",),
}
KINDS = {
    "chat_completion": "对话",
    "decision": "决策",
    "speech_to_text": "语音转文字",
    "text_to_speech": "文字转语音",
    "embedding": "向量",
    "rerank": "重排序",
    "agent": "Agent 执行器",
}
CHAT = "chat_completion"
# 这些执行器在对方平台上选模型，不经过 AstrBot 的提供商，也不给 token 用量，只能按次收费
AGENT = "agent"
AGENT_PREFIX = "agent:"
AGENTS = {
    "dify": "Dify",
    "coze": "Coze",
    "dashscope": "阿里云百炼",
    "deerflow": "DeerFlow",
}
# 会话停用时仍然能用的指令
OPEN_COMMANDS = ("recharge", "balance", "price", "bill")
# 后台任务会一直带着创建它时的那条消息；太旧的不能算到那个会话头上
EVENT_SECONDS = 3600
MEMBERS_SECONDS = 3600
MEMBERS_RETRY = 60
# 判断「现在用这个模型要不要钱」时假设的用量
SAMPLE = Usage(1000, 0, 1000)

_PAID = "social_paid"
_TOLD = "social_told"
# 主对话已经检查过；由哪个执行器回答；静默拦下的说明文字
_CHECKED = "social_checked"
_AGENT = "social_agent"
_SILENT = "social_silent"
# 告诉其他插件这条消息现在不能用模型，不用再去判断要不要接话
BLOCKED_EXTRA = "model_calls_blocked"
# 一次调用里面又调了同一个实例的其他方法，只算外面这一次
_inside: ContextVar[bool] = ContextVar("social_billing_inside", default=False)

LOG_TITLES = {
    "card": "充值",
    "day": "按天扣费",
    "admin": "管理员调整",
    "refund": "沙盒退款",
}
_REASONS = {"empty_text": "余额不足", "expired_text": "已到期"}


class ModelBlocked(Exception):
    """会话现在不能用模型。其他插件可以看这个标记，不要当成模型故障去重试或换模型。"""

    session_blocked = True


def is_blocked(error: BaseException | None) -> bool:
    """其他插件常把异常包一层再抛，要顺着原因往里找。"""
    for _ in range(10):
        if error is None:
            return False
        if getattr(error, "session_blocked", None) is True:
            return True
        error = error.__cause__ or error.__context__
    return False


def section_of(account: Account) -> str:
    return "chat_billing" if account[1].startswith(CHAT_PREFIX) else "billing"


def remain(seconds: float) -> str:
    """剩余时间，精确到两级。"""
    minutes = max(1, int(seconds // 60))
    days, hours, rest = minutes // 1440, minutes % 1440 // 60, minutes % 60
    if days:
        return f"{days} 天" + (f" {hours} 小时" if hours else "")
    if hours:
        return f"{hours} 小时" + (f" {rest} 分钟" if rest else "")
    return f"{rest} 分钟"


def day_count(seconds: int) -> str:
    return f"{seconds / DAY:.4f}".rstrip("0").rstrip(".") + " 天"


class _CountedQueue:
    """流式语音的文字是边生成边送进来的，经过这里时数一下字数。"""

    def __init__(self, queue: Any) -> None:
        self._queue = queue
        self.characters = 0

    async def get(self) -> Any:
        item = await self._queue.get()
        self.characters += len(item or "")
        return item

    def __getattr__(self, name: str) -> Any:
        return getattr(self._queue, name)


class BillingService:
    def __init__(self, app: App) -> None:
        self.app = app
        self._wrapped: list[tuple[Any, str, Any, Any]] = []
        self._active = False
        # 群 -> (什么时候重新查, 人数)
        self._members: dict[Account, tuple[float, int]] = {}
        self._counting: dict[Account, asyncio.Lock] = {}
        self._warned: set[str] = set()

    def handlers(self) -> dict[str, Any]:
        return {
            "recharge": self.cmd_recharge,
            "balance": self.cmd_balance,
            "price": self.cmd_price,
            "bill": self.cmd_bill,
        }

    # ---------- 包住提供商 ----------

    def start(self) -> None:
        self._active = True
        self.attach()

    def stop(self) -> None:
        """还原提供商；已经被别人又包了一层的还原不了，失效后直接放行。"""
        self._active = False
        for provider, name, original, wrapper in self._wrapped:
            if wrapper is None or provider.__dict__.get(name) is not wrapper:
                continue
            if getattr(original, "__self__", None) is provider:
                del provider.__dict__[name]
            else:
                provider.__dict__[name] = original
        self._wrapped.clear()

    def providers(self) -> dict[str, Any]:
        manager = getattr(self.context, "provider_manager", None)
        return dict(getattr(manager, "inst_map", None) or {})

    @property
    def context(self) -> Any:
        return self.app.context

    def agent_of(self, umo: str) -> str:
        """会话的主对话交给了哪个外部执行器；用 AstrBot 自己的模型时为空。"""
        try:
            agent = self.context.get_config(umo=umo).get("agent") or {}
            name = str(agent.get("runtime") or "")
        except Exception:
            return ""
        return AGENT_PREFIX + name if name in AGENTS else ""

    def agents(self) -> dict[str, str]:
        """各个配置文件里正在用的外部执行器，提供商 ID -> 名称。"""
        manager = getattr(self.context, "astrbot_config_mgr", None)
        confs = list((getattr(manager, "confs", None) or {}).values())
        names = {str((x.get("agent") or {}).get("runtime") or "") for x in confs}
        return {AGENT_PREFIX + k: v for k, v in AGENTS.items() if k in names}

    def kind_of(self, pid: str) -> str:
        if pid.startswith(AGENT_PREFIX):
            return AGENT
        return self.kind(self.providers().get(pid))

    @staticmethod
    def kind(provider: Any) -> str:
        try:
            kind = provider.meta().provider_type
        except Exception:
            return ""
        return getattr(kind, "value", str(kind))

    def attach(self) -> None:
        """包住新加载的提供商；在面板里改过配置的会换成新实例，所以要反复检查。"""
        if not self._active:
            return
        current = self.providers()
        known = {id(provider) for provider, *_ in self._wrapped}
        if len(known) != len(current) or any(
            id(x) not in known for x in current.values()
        ):
            alive = {id(x) for x in current.values()}
            self._wrapped = [x for x in self._wrapped if id(x[0]) in alive]
            for pid, provider in current.items():
                if id(provider) not in known:
                    self._wrap(pid, provider)

    def _wrap(self, pid: str, provider: Any) -> None:
        kind = self.kind(provider)
        for name in METHODS.get(kind, ()):
            original = getattr(provider, name, None)
            if original is None:
                continue
            make = self._stream if name == "text_chat_stream" else self._single
            wrapper = make(pid, provider, name, original)
            setattr(provider, name, wrapper)
            self._wrapped.append((provider, name, original, wrapper))
        if not METHODS.get(kind):
            # 不认识的类型也要记下，否则每次都会当成新的
            self._wrapped.append((provider, "", None, None))

    def _single(
        self, pid: str, provider: Any, name: str, original: Callable[..., Any]
    ) -> Callable[..., Any]:
        # 有的插件会看参数表决定传什么，包过之后要看起来和原来一样
        @functools.wraps(original)
        async def call(*args: Any, **kwargs: Any) -> Any:
            if not self._active or _inside.get():
                return await original(*args, **kwargs)
            event = self.current_event()
            account = await self.admit(event, pid)
            if account is None:
                return await original(*args, **kwargs)
            counted = None
            if name == "get_audio_stream":
                if "text_queue" in kwargs:
                    counted = _CountedQueue(kwargs["text_queue"])
                    kwargs = {**kwargs, "text_queue": counted}
                elif args:
                    counted = _CountedQueue(args[0])
                    args = (counted, *args[1:])
            token = _inside.set(True)
            try:
                result = await original(*args, **kwargs)
            finally:
                _inside.reset(token)
            facts = self._facts(name, args, kwargs)
            if counted:
                facts = {"characters": counted.characters, "items": 1}
            usage = getattr(result, "usage", None) if name == "text_chat" else None
            await self.charge(account, pid, provider, usage, facts, event, kwargs)
            return result

        return call

    def _stream(
        self, pid: str, provider: Any, _name: str, original: Callable[..., Any]
    ) -> Callable[..., Any]:
        @functools.wraps(original)
        async def stream(*args: Any, **kwargs: Any) -> Any:
            source = aiter(original(*args, **kwargs))
            usage = account = event = None
            finished = False
            try:
                if self._active and not _inside.get():
                    event = self.current_event()
                    account = await self.admit(event, pid)
                while True:
                    # 生成器和调用方共用上下文，每一步都要还原，不能一直占着标记
                    token = _inside.set(True)
                    try:
                        item = await anext(source)
                    except StopAsyncIteration:
                        finished = True
                        break
                    finally:
                        _inside.reset(token)
                    usage = getattr(item, "usage", None) or usage
                    # 完整的结果已经给出来了，调用方可能不再往下取
                    finished = not getattr(item, "is_chunk", False)
                    yield item
            finally:
                if hasattr(source, "aclose"):
                    await source.aclose()
                if account is not None and finished:
                    await self.charge(account, pid, provider, usage, {}, event, kwargs)

        return stream

    @staticmethod
    def _facts(
        name: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> dict[str, int]:
        """没有 token 数据的模型，按文字数和条数计价。"""

        def first(*keys: str) -> Any:
            return next(
                (kwargs[k] for k in keys if k in kwargs), args[0] if args else ""
            )

        if name == "ask":
            questions = first("questions") or {}
            state = kwargs.get("state", args[1] if len(args) > 1 else "")
            text = [str(state or "")]
            text += [str(getattr(q, "instructions", q)) for q in questions.values()]
            return {"characters": sum(map(len, text)), "items": len(questions)}
        if name == "rerank":
            documents = kwargs.get("documents", args[1] if len(args) > 1 else [])
            size = len(str(first("query"))) + sum(len(str(x)) for x in documents)
            return {"characters": size, "items": len(documents)}
        if name == "get_embeddings":
            texts = first("text", "texts") or []
            return {"characters": sum(len(str(x)) for x in texts), "items": len(texts)}
        if name in ("get_audio", "get_embedding"):
            return {"characters": len(str(first("text"))), "items": 1}
        return {"items": 1}

    # ---------- 会话 ----------

    @staticmethod
    def current_event() -> Any:
        event = current_message_event.get()
        if event is None:
            return None
        created = getattr(event, "created_at", None)
        if created is not None and time.time() - created > EVENT_SECONDS:
            return None
        return event

    async def remember(self, event: Any, pid: str, gid: str) -> None:
        uid = str(event.get_sender_id() or "")
        if gid or (uid and event.is_private_chat()):
            umo = event.unified_msg_origin
            await self.app.ledger.remember(umo, (pid, gid or chat_scope(uid)))

    def account_of(self, umo: str) -> Account | None:
        """会话属于哪个账户；不是聊天平台的会话（如 WebChat）返回 None，不收费。"""
        if known := self.app.ledger.session(umo):
            return known if known[0] in self.app.ops else None
        pid, _, rest = umo.partition(":")
        kind, _, sid = rest.partition(":")
        if pid not in self.app.ops or not sid:
            return None
        if kind == "FriendMessage":
            return pid, chat_scope(sid)
        if kind != "GroupMessage":
            return None
        known_groups = self.app.store.groups(pid)
        # 开了会话隔离时，群会话的编号里还带着发言人
        for gid in (sid, sid.rpartition("_")[2], sid.partition("_")[0]):
            if gid in known_groups:
                return pid, gid
        return pid, sid

    def config(self, account: Account) -> dict[str, Any]:
        return self.app.store.peek(*account, section_of(account))

    def in_use(self) -> bool:
        """有没有哪里开了收费；没有时帮助里不列收费的指令。"""
        names = ("billing", "chat_billing")
        return any(
            section in names and data["mode"] != FREE
            for _, _, section, data in self.app.store.iter_sections()
        )

    # ---------- 能不能用 ----------

    def price_of(self, provider: str) -> Price | None:
        source = self.app.ledger.price(provider)
        return compile_price(source) if source else None

    def facts(self, account: Account, provider: str, **extra: Any) -> dict[str, Any]:
        """表达式里能用的会话信息。"""
        pid, scope = account
        ops = self.app.ops.get(pid)
        today, month = self.app.ledger.totals(account, clock.now().strftime("%Y-%m-%d"))
        private = scope.startswith(CHAT_PREFIX)
        return {
            "provider": provider,
            "model": "",
            "plugin": "",
            "platform": ops.name if ops else "",
            "chat_type": "private" if private else "group",
            "session": scope.removeprefix(CHAT_PREFIX),
            "members": 1 if private else self._members.get(account, (0, 0))[1],
            "balance": self._amount(self.app.ledger.wallet(account).balance),
            "day_calls": today[0],
            "day_tokens": today[1],
            "day_cost": self._amount(today[2]),
            "month_calls": month[0],
            "month_tokens": month[1],
            "month_cost": self._amount(month[2]),
            **extra,
        }

    @staticmethod
    def _amount(value: int) -> float:
        return value / 1_000_000

    @staticmethod
    def tokens(usage: Usage) -> dict[str, int]:
        return {
            "input_tokens": usage.input,
            "cached_tokens": usage.cached,
            "output_tokens": usage.output,
            "total_tokens": usage.total,
        }

    def charged(self, account: Account, provider: str) -> bool:
        """这个会话现在用这个模型要不要钱；夜间免费、每天前几次免费等会得到不要。"""
        price = self.price_of(provider)
        if price is None:
            return False
        facts = self.facts(account, provider, characters=1000, items=1)
        facts["model"] = self.model_of(self.providers().get(provider))
        if self.kind_of(provider) == CHAT:
            facts |= self.tokens(SAMPLE)
        try:
            return price.cost(facts, clock.now(), self.config(account)["rate"]) > 0
        except PriceError:
            return True

    @staticmethod
    def model_of(provider: Any, override: Any = None) -> str:
        if override:
            return str(override)
        try:
            return str(provider.get_model() or "")
        except Exception:
            return ""

    def _main_provider(self, umo: str) -> str:
        if agent := self.agent_of(umo):
            return agent
        try:
            provider = self.context.get_using_provider(umo=umo)
            return str(provider.meta().id) if provider else ""
        except Exception:
            return ""

    def reason(self, account: Account, umo: str) -> str:
        """现在不能聊天的原因，对应提示文案的字段；能聊时为空。不会扣费。"""
        data = self.config(account)
        wallet = self.app.ledger.wallet(account)
        if data["mode"] == FREE or wallet.valid():
            return ""
        if data["mode"] == BY_DAY:
            price = units(data["day_price"])
            return "" if price and wallet.balance >= price else "expired_text"
        if wallet.balance > 0 or not self.charged(account, self._main_provider(umo)):
            return ""
        return "empty_text"

    async def _prepare(self, account: Account, *providers: str) -> None:
        """要按价格判断能不能用时，先查好价格里用到的群人数。"""
        wallet = self.app.ledger.wallet(account)
        if self.config(account)["mode"] != BY_USAGE:
            return
        if wallet.valid() or wallet.balance > 0:
            return
        for provider in providers:
            await self._load_members(account, self.price_of(provider))

    async def _renew(self, account: Account) -> None:
        """按天收费的会话到期后，有人用时才扣下一天的钱。"""
        data = self.config(account)
        if data["mode"] == BY_DAY and not self.app.ledger.wallet(account).valid():
            price = units(data["day_price"])
            if price:
                await self.app.ledger.buy_day(account, price)

    async def group_stopped(self, pid: str, gid: str) -> bool:
        """群因为没余额或到期停用了全部功能，欢迎、进群审核等也不再执行。"""
        account, umo = (pid, gid), f"{pid}:GroupMessage:{gid}"
        if not self.config(account)["stop_all"]:
            return False
        await self._prepare(account, self._main_provider(umo))
        return bool(self.reason(account, umo))

    async def screen(self, event: Any, command: str | None) -> bool:
        """消息刚到时检查一次，返回是否已经拦下。"""
        umo = event.unified_msg_origin
        account = self.account_of(umo)
        if account is None or self.config(account)["mode"] == FREE:
            return False
        direct = is_direct(event)
        if direct and self.app.is_admin(event):
            return False
        await self._prepare(account, self._main_provider(umo))
        reason = self.reason(account, umo)
        if not reason:
            return False
        if not direct:
            event.set_extra(BLOCKED_EXTRA, True)
        if not self.config(account)["stop_all"] or command in OPEN_COMMANDS:
            return False
        event.stop_event()
        await self.tell(event, account, reason)
        return True

    async def before_agent(self, event: Any) -> None:
        """外部执行器不经过等待阶段的钩子，在发出请求前补上检查。"""
        if event.get_extra(_CHECKED):
            return
        if agent := self.agent_of(event.unified_msg_origin):
            event.set_extra(_AGENT, agent)
            await self.before_chat(event)

    async def after_agent(self, event: Any, response: Any) -> None:
        """外部执行器回答完，按次记账；失败的不收费。"""
        agent = event.get_extra(_AGENT)
        if not agent or getattr(response, "role", "") != "assistant":
            return
        event.set_extra(_AGENT, None)
        account = self.account_of(event.unified_msg_origin)
        if account and self.config(account)["mode"] != FREE:
            await self.charge(account, agent, None, None, {"items": 1}, event, {})

    def _denied(self, event: Any, account: Account) -> bool:
        pid, scope = account
        if scope.startswith(CHAT_PREFIX):
            chat = scope.removeprefix(CHAT_PREFIX)
            return self.app.access.denied(event, pid, "", chat)
        return self.app.access.denied(event, pid, scope)

    async def before_chat(self, event: Any) -> None:
        """主对话开始前检查；放行后这一轮里的所有调用都不再拦，免得回复到一半断掉。"""
        event.set_extra(_CHECKED, True)
        umo = event.unified_msg_origin
        account = self.account_of(umo)
        if account is None:
            return
        pid, scope = account
        if self._denied(event, account):
            await self.app.access.refuse(event, pid)
            return
        if self.config(account)["mode"] == FREE:
            return
        await self._renew(account)
        await self._prepare(account, self._main_provider(umo))
        if not (is_direct(event) and self.app.is_admin(event)):
            if reason := self.reason(account, umo):
                event.stop_event()
                await self.tell(event, account, reason)
                return
        wallet = self.app.ledger.wallet(account)
        if wallet.valid() or wallet.balance > 0 or self.app.is_admin(event):
            event.set_extra(_PAID, True)

    async def admit(self, event: Any, provider: str) -> Account | None:
        """调用模型前的检查，返回要记账的账户；不能用时抛出 ModelBlocked。"""
        if event is None:
            return None
        umo = event.unified_msg_origin
        account = self.account_of(umo)
        if account is None:
            return None
        if self._denied(event, account):
            raise self._blocked(event, "当前会话不能使用机器人")
        data = self.config(account)
        if data["mode"] == FREE:
            return None
        if event.get_extra(_PAID):
            return account
        await self._renew(account)
        direct = is_direct(event)
        if direct and self.app.is_admin(event):
            return account
        await self._prepare(account, self._main_provider(umo), provider)
        reason = self.reason(account, umo)
        if not reason and data["mode"] == BY_USAGE:
            # 主对话的模型可能是免费的，这次用的是另一个
            wallet = self.app.ledger.wallet(account)
            if not wallet.valid() and wallet.balance <= 0:
                if self.charged(account, provider):
                    reason = "empty_text"
        elif reason == "empty_text" and direct:
            # 群友用指令叫别的插件干活，用到的模型不收费就不拦
            if not self.charged(account, provider):
                return account
        if reason:
            await self.tell(event, account, reason)
            raise self._blocked(event, f"当前会话{_REASONS[reason]}，暂时不能使用模型")
        return account

    @staticmethod
    def _blocked(event: Any, text: str) -> ModelBlocked:
        # 很多插件会把异常的内容直接发出来，所以要写成群友能看懂的话
        if not is_direct(event):
            event.set_extra(_SILENT, text)
        return ModelBlocked(text)

    @staticmethod
    def mute(event: Any) -> None:
        """没有人找机器人时被拦下的，不让插件把「调用失败：余额不足」发到群里。"""
        text, result = event.get_extra(_SILENT), event.get_result()
        if not text or result is None or not result.chain:
            return
        if text in "".join(x.text for x in result.chain if isinstance(x, Plain)):
            result.chain = []

    async def tell(self, event: Any, account: Account, reason: str) -> None:
        """只在群友主动找机器人时提示，一条消息最多提示一次。"""
        data = self.config(account)
        if not data["notice"] or not is_direct(event) or event.get_extra(_TOLD):
            return
        event.set_extra(_TOLD, True)
        recharge = self._typed(event, "recharge") or "bot充值"
        text = data[reason].replace("{command}", recharge)
        if reason == "empty_text" and (hint := self._price_hint(event)):
            text += f"\n{hint}"
        await self.app.access.say(event, text)

    def _typed(self, event: Any, key: str) -> str:
        """群友要发送的指令，带上唤醒前缀；指令被停用时为空。"""
        names = self.app.command_names().get(key)
        prefix = next((p for p in self.app.prefixes(event) if p), "")
        return f"{prefix}{names[0]}" if names else ""

    def _price_hint(self, event: Any) -> str:
        name = self._typed(event, "price")
        return f"发送 {name} 查看价格" if name else ""

    # ---------- 扣费 ----------

    async def charge(
        self,
        account: Account,
        provider_id: str,
        provider: Any,
        usage: Any,
        facts: dict[str, Any],
        event: Any,
        kwargs: dict[str, Any],
    ) -> None:
        """按这次的实际用量记账；出错只写日志，不能影响已经生成好的回复。"""
        try:
            await self._charge(
                account, provider_id, provider, usage, facts, event, kwargs
            )
        except Exception:
            logger.exception("[社交] 扣费失败，这次调用没有收费")

    async def _charge(
        self,
        account: Account,
        provider_id: str,
        provider: Any,
        raw: Any,
        facts: dict[str, Any],
        event: Any,
        kwargs: dict[str, Any],
    ) -> None:
        usage = Usage()
        if raw is not None:
            usage = Usage(int(raw.input), int(raw.input_cached), int(raw.output))
        elif self.kind(provider) == CHAT:
            # 上游没有给出用量，没法核对，不收费
            logger.warning("[社交] %s 没有返回 token 用量，这次不收费", provider_id)
            return
        price = self.price_of(provider_id)
        await self._load_members(account, price)
        # 形如「作者/插件名」；主程序自己调用时为空
        plugin = str(current_plugin_id.get() or "").rpartition("/")[2]
        if plugin == "astrbot" or provider_id.startswith(AGENT_PREFIX):
            plugin = ""
        now = clock.now()

        def cost(wallet: Wallet) -> int:
            paid = self.config(account)["mode"] == BY_USAGE and not wallet.valid()
            if price is None or not paid:
                return 0
            values = self.facts(
                account,
                provider_id,
                model=self.model_of(provider, kwargs.get("model")),
                plugin=plugin,
                **facts,
            )
            if raw is not None:
                values |= self.tokens(usage)
            try:
                return price.cost(values, now, self.config(account)["rate"])
            except PriceError as exc:
                if provider_id not in self._warned:
                    self._warned.add(provider_id)
                    logger.error(
                        "[社交] %s 的价格算不出来，没有收费：%s", provider_id, exc
                    )
                return 0

        await self.app.ledger.charge(
            account, provider_id, plugin, now.strftime("%Y-%m-%d"), usage, cost
        )

    async def _load_members(self, account: Account, price: Price | None) -> None:
        """群人数只在价格用到时才查，一小时一次；查不到时沿用上次的，一分钟后再查。"""
        pid, scope = account
        ops = self.app.ops.get(pid)
        if price is None or "members" not in price.names:
            return
        if scope.startswith(CHAT_PREFIX) or ops is None:
            return
        # 同时来的消息等同一次查询的结果，不能先按 0 人判断
        async with self._counting.setdefault(account, asyncio.Lock()):
            due, count = self._members.get(account, (0.0, 0))
            if time.monotonic() < due:
                return
            found = 0
            try:
                ctx = ops.stored_context(scope)
                info = await asyncio.wait_for(ops.group_info(ctx), 10)
                found = int(info.get("member_count") or 0)
            except Exception as exc:
                logger.info(
                    "[社交] 获取群 %s 的人数失败，按 %s 计算：%s", scope, count, exc
                )
            wait = MEMBERS_SECONDS if found else MEMBERS_RETRY
            self._members[account] = (time.monotonic() + wait, found or count)

    # ---------- 指令 ----------

    def _account(self, call: Call) -> Account:
        pid, gid = call.ctx.platform_id, call.ctx.group_id
        return pid, gid or chat_scope(str(call.event.get_sender_id()))

    def status(self, account: Account) -> list[str]:
        """余额和剩余时间，每项一行。"""
        data, wallet = self.config(account), self.app.ledger.wallet(account)
        now, mode = time.time(), data["mode"]
        lines = []
        if wallet.valid(now):
            lines.append(self._validity(wallet, now))
        elif mode == BY_DAY:
            lines.append("已到期" if wallet.expires_at else "还没有有效期")
        line = f"余额 {money(wallet.balance)}"
        price = units(data["day_price"])
        if mode == BY_DAY and price:
            days = max(0, wallet.balance // price)
            line += f"，每天 {money(price)}，够用 {days} 天"
        if wallet.balance or mode != BY_DAY or price:
            lines.append(line)
        return lines

    @staticmethod
    def _validity(wallet: Wallet, now: float) -> str:
        until = clock.local(wallet.expires_at).strftime("%Y-%m-%d %H:%M")
        return f"有效期到 {until}，还剩 {remain(wallet.expires_at - now)}"

    async def cmd_recharge(self, call: Call) -> str:
        words = call.args.split()
        names = self.app.command_names().get("recharge") or ["bot充值"]
        if not words or len(words) > 2:
            return f"用法：{names[0]} 卡密"
        account = self._account(call)
        where = "本群"
        if not call.ctx.group_id:
            where = ""
            if len(words) == 2:
                if words[1] not in self.app.store.stored_group_ids(account[0]):
                    return f"没有找到群 {words[1]}，机器人要在群里才能充值"
                account, where = (account[0], words[1]), f"群 {words[1]} "
        elif len(words) == 2 and words[1] != call.ctx.group_id:
            return "在群里只能给这个群充值；给别的群充值请私聊发送"
        kind, value, _ = await self.app.ledger.redeem(
            account, words[0], str(call.event.get_sender_id())
        )
        amount = money(value) if kind == BALANCE else day_count(value)
        lines = [f"{where}充值成功，到账 {amount}", *self.status(account)]
        if self.config(account)["mode"] == FREE:
            lines.append("这个会话当前不收费，充值会保留到开启收费后使用")
        return "\n".join(lines)

    async def cmd_balance(self, call: Call) -> str:
        account = self._account(call)
        mode, wallet = self.config(account)["mode"], self.app.ledger.wallet(account)
        if mode == FREE:
            lines = ["这个会话不收费"]
            if wallet.balance or wallet.valid():
                lines += self.status(account)
            return "\n".join(lines)
        today, month = self.app.ledger.totals(account, clock.now().strftime("%Y-%m-%d"))
        rate = self.config(account)["rate"]
        suffix = f"，{rate:g} 倍" if mode == BY_USAGE and rate != 1 else ""
        lines = [f"收费方式：{mode}{suffix}", *self.status(account)]
        lines.append(f"今天调用模型 {today[0]} 次，本月 {month[0]} 次")
        if mode == BY_USAGE:
            lines.append(f"今天消费 {money(today[2])}，本月 {money(month[2])}")
            if hint := self._price_hint(call.event):
                lines.append(hint)
        return "\n".join(lines)

    def _outline(self, account: Account, provider_id: str) -> tuple[str, list[str]]:
        """模型的名称，和这个会话用它的实际价格；不收费时价格为空。"""
        provider = self.providers().get(provider_id)
        pid, scope = account
        ops = self.app.ops.get(pid)
        model = self.model_of(provider)
        private = scope.startswith(CHAT_PREFIX)
        known = {
            "provider": provider_id,
            "model": model,
            "platform": ops.name if ops else "",
            "chat_type": "private" if private else "group",
            "session": scope.removeprefix(CHAT_PREFIX),
        }
        name = model or AGENTS.get(provider_id.removeprefix(AGENT_PREFIX), provider_id)
        source = self.app.ledger.price(provider_id)
        try:
            return name, outline(source, self.config(account)["rate"], known)
        except PriceError:
            return name, ["价格设置有误，请联系机器人管理员"]

    @staticmethod
    def _entry(name: str, lines: list[str]) -> list[str]:
        """只有一档的写在一行里。"""
        if len(lines) < 2:
            return [f"{name}：{lines[0] if lines else '免费'}"]
        return [f"{name}：", *(f"· {x}" for x in lines)]

    def _all_prices(self, account: Account) -> list[str]:
        """所有收费的模型；名称和价格都一样的只列一次。"""
        ids = [*self.providers(), *self.agents()]
        order = list(KINDS)
        rows = []
        for provider_id in ids:
            kind = self.kind_of(provider_id)
            if kind not in KINDS:
                continue
            name, lines = self._outline(account, provider_id)
            if lines:
                label = "" if kind in (CHAT, AGENT) else f"（{KINDS[kind]}）"
                rows.append((order.index(kind), f"{name}{label}", tuple(lines)))
        found = [self._entry(n, list(x)) for _, n, x in sorted(set(rows))]
        return [line for entry in found for line in entry]

    async def cmd_price(self, call: Call) -> str:
        """价格都是乘好倍率的，群友不用自己换算。"""
        word = call.args.strip()
        if word not in ("", "全部"):
            names = self.app.command_names().get("price") or ["bot价格"]
            return f"用法：{names[0]} [全部]"
        account, umo = self._account(call), call.event.unified_msg_origin
        data, wallet = self.config(account), self.app.ledger.wallet(account)
        where, now = "本群" if call.ctx.group_id else "当前私聊", time.time()
        if data["mode"] == FREE:
            return f"{where}不收费"
        balance_text = f"余额 {money(wallet.balance)} 元"
        if data["mode"] == BY_DAY:
            price = units(data["day_price"])
            cost = f"每天 {money(price)} 元" if price else "用天数卡充值"
            lines = [f"{where}按天收费，{cost}，有效期内不限用量"]
            if wallet.valid(now):
                lines.append(self._validity(wallet, now))
            else:
                lines.append("已到期" if wallet.expires_at else "还没有有效期")
            if price:
                days = max(0, wallet.balance // price)
                lines.append(f"{balance_text}，够用 {days} 天")
            return "\n".join(lines)
        lines = [f"{where}按用量收费，{balance_text}"]
        if wallet.valid(now):
            lines.append(f"{self._validity(wallet, now)}，期间不扣费")
        everything = self._all_prices(account)
        if word:
            lines += ["", *(everything or ["现在所有模型都免费"])]
            if everything:
                lines.append("没有列出的模型免费")
        elif main := self._main_provider(umo):
            name, prices = self._outline(account, main)
            lines += ["", *self._entry(f"当前模型 {name}", prices)]
        cua = self.app.cua
        if cua.active and (text := cua.billing.outline(umo, account, data["rate"])):
            lines += ["", f"沙盒：{text}"]
        name = self._typed(call.event, "price")
        if not word and everything and name:
            lines += ["", f"发送 {name} 全部 查看所有模型的价格"]
        return "\n".join(lines)

    async def cmd_bill(self, call: Call) -> str:
        account = self._account(call)
        days = await self.app.ledger.days(account, 7)
        log, _ = await self.app.ledger.log(account, "", 1, 8)
        if not days and not log:
            return "还没有消费和充值记录"
        lines = []
        if days:
            lines.append("最近的用量：")
            lines += [
                f"{x['day'][5:]}　{x['calls']} 次，{x['tokens']} token，"
                f"消费 {money(x['cost'])}"
                for x in days
            ]
        if log:
            lines += ["", "最近的充值和扣费："] if days else ["最近的充值和扣费："]
            lines += [self.log_line(x) for x in log]
        return "\n".join(lines)

    @staticmethod
    def log_line(row: dict[str, Any]) -> str:
        when = clock.local(row["created_at"]).strftime("%m-%d %H:%M")
        title = LOG_TITLES[row["kind"]]
        parts = []
        if row["amount"]:
            sign = "+" if row["amount"] > 0 else "-"
            parts.append(f"余额 {sign}{money(abs(row['amount']))}")
        if row["seconds"]:
            sign = "+" if row["seconds"] > 0 else "-"
            parts.append(f"有效期 {sign}{day_count(abs(row['seconds']))}")
        return f"{when}　{title}，{'，'.join(parts) or '没有变化'}"

    def check_price(self, expression: str, kind: str) -> Price:
        """保存前检查语法，以及用到的用量这种模型有没有。"""
        price = compile_price(expression)
        label = KINDS.get(kind, "这种模型")
        if price.needs_tokens and kind != CHAT:
            raise ConfigError(f"{label}没有 token 数据，请按次或按条数计价")
        if kind == CHAT and price.names & {"characters", "items"}:
            raise ConfigError("对话模型请用 p、c 等 token 变量计价")
        if kind in ("speech_to_text", AGENT) and "characters" in price.names:
            raise ConfigError(f"{label}没有字数，请按次计价")
        return price
