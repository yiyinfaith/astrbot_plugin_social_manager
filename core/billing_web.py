"""「价格管理」页面的接口：模型价格、卡密、账户和记录。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from . import clock
from .cua.options import KINDS as CUA_KINDS
from .cua.options import USAGE_PREFIX
from .ledger import BALANCE, DAY, DAYS, EXPIRES_MAX, PAGE, Account, Usage
from .price_text import describe
from .pricing import PriceError, money, units
from .schema import FREE, ConfigError
from .services.billing import AGENT, AGENT_PREFIX, AGENTS, CHAT, KINDS
from .store import CHAT_PREFIX, chat_scope

if TYPE_CHECKING:
    from .app import App

Handler = Callable[[dict[str, Any]], Awaitable[Any]]
CARDS_MAX = 100
DAYS_MAX = 3650
# 群名从平台读取，隔多久再读一次；读不到时只显示群号
NAMES_SECONDS = 300
NAMES_TIMEOUT = 5


def whole(value: Any, low: int, high: int, label: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"{label}应为 {low}～{high} 的整数")
    return value


class BillingApi:
    def __init__(self, app: App) -> None:
        self.app = app
        self._names: dict[str, tuple[float, dict[str, str]]] = {}

    def routes(self) -> list[tuple[str, Handler, str, str]]:
        return [
            ("billing/models", self.models, "POST", "模型和价格"),
            ("billing/price", self.price, "POST", "试算或保存模型价格"),
            ("billing/cards", self.cards, "POST", "卡密列表"),
            ("billing/cards/create", self.create_cards, "POST", "生成卡密"),
            ("billing/cards/delete", self.delete_cards, "POST", "删除卡密"),
            ("billing/accounts", self.accounts, "POST", "账户列表"),
            ("billing/account", self.account, "POST", "修改余额和有效期"),
            ("billing/log", self.log, "POST", "充值和扣费记录"),
            ("billing/usage", self.usage, "POST", "模型用量"),
        ]

    # ---------- 公共 ----------

    def wallet(self, account: Account) -> dict[str, Any]:
        data = self.app.ledger.wallet(account)
        return {"balance": money(data.balance), "expires_at": data.expires_at}

    def _name(self, account: Account) -> str:
        pid, scope = account
        store = self.app.store
        if scope.startswith(CHAT_PREFIX):
            uid = scope.removeprefix(CHAT_PREFIX)
            return store.chats(pid).get(uid, {}).get("name") or ""
        _, names = self._names.get(pid, (0, {}))
        return names.get(scope) or store.group(pid, scope).get("name") or ""

    async def load_names(self, pids: set[str]) -> None:
        async def load(pid: str) -> None:
            ops, old = self.app.ops.get(pid), self._names.get(pid)
            if ops is None or (old and time.monotonic() - old[0] < NAMES_SECONDS):
                return
            names = old[1] if old else {}
            try:
                rows = await asyncio.wait_for(ops.groups(), NAMES_TIMEOUT)
                names = {str(x["id"]): str(x.get("name") or "") for x in rows or []}
            except Exception as exc:
                logger.info("[社交] 价格页读取 %s 的群名失败：%s", pid, exc)
            self._names[pid] = (time.monotonic(), names)

        await asyncio.gather(*(load(pid) for pid in pids))

    def who(self, pid: str, scope: str) -> dict[str, Any]:
        """把账户写成页面好认的样子。"""
        return {
            "platform_id": pid,
            "id": scope.removeprefix(CHAT_PREFIX),
            "chat": scope.startswith(CHAT_PREFIX),
            "name": self._name((pid, scope)),
        }

    @staticmethod
    def _page(body: dict[str, Any]) -> tuple[str, int]:
        page = body.get("page") or 1
        return str(body.get("query") or "").strip()[:100], whole(page, 1, 10**6, "页码")

    def _account(self, body: dict[str, Any]) -> Account:
        pid, uid = str(body.get("platform_id") or ""), str(body.get("id") or "").strip()
        if pid not in self.app.ops and pid not in self.app.store.known_platforms():
            raise ConfigError("平台不存在")
        if not uid or len(uid) > 128 or uid.startswith("*"):
            raise ConfigError("群号或账号无效")
        return pid, chat_scope(uid) if body.get("chat") else uid

    # ---------- 模型价格 ----------

    async def models(self, _body: dict[str, Any]) -> dict[str, Any]:
        billing, prices = self.app.billing, self.app.ledger.prices()
        rows = []
        for pid, provider in billing.providers().items():
            kind = billing.kind(provider)
            if kind not in KINDS:
                continue
            rows.append(
                {
                    "id": pid,
                    "model": billing.model_of(provider),
                    "kind": kind,
                    "label": KINDS[kind],
                    "expression": prices.pop(pid, ""),
                    "loaded": True,
                }
            )
        rows += [
            {
                "id": pid,
                "model": name,
                "kind": AGENT,
                "label": KINDS[AGENT],
                "expression": prices.pop(pid, ""),
                "loaded": True,
            }
            for pid, name in billing.agents().items()
        ]
        rows += [
            {
                "id": pid,
                "model": AGENTS.get(pid.removeprefix(AGENT_PREFIX), ""),
                "kind": AGENT if pid.startswith(AGENT_PREFIX) else CHAT,
                "label": "已停用",
                "expression": expression,
                "loaded": False,
            }
            for pid, expression in prices.items()
        ]
        for row in rows:
            row["price"] = self._describe(row["expression"])
        order = list(KINDS)
        rows.sort(key=lambda r: (not r["loaded"], order.index(r["kind"]), r["id"]))
        return {"models": rows, "in_use": billing.in_use()}

    @staticmethod
    def _describe(expression: str) -> dict[str, Any]:
        try:
            return describe(expression)
        except PriceError as exc:
            return {
                "summary": f"格式错误：{exc}",
                "columns": [],
                "rows": [],
                "notes": [],
            }

    async def price(self, body: dict[str, Any]) -> dict[str, Any]:
        """save 为真时保存，否则只试算；sample 是假设的用量。"""
        billing = self.app.billing
        pid = str(body.get("id") or "")
        provider = billing.providers().get(pid)
        known = provider is not None or pid in billing.agents()
        if not known and pid not in self.app.ledger.prices():
            raise ConfigError("模型不存在，请刷新页面")
        source = str(body.get("expression") or "").strip()
        result: dict[str, Any] = {"cost": money(0), "expression": source}
        if source:
            kind = billing.kind_of(pid) or CHAT
            price = billing.check_price(source, kind)
            sample = body.get("sample")
            sample = sample if isinstance(sample, dict) else {}

            def amount(key: str, default: int) -> int:
                return whole(sample.get(key, default), 0, 10**9, "试算的用量")

            facts = billing.facts(
                ("", "10000"),
                pid,
                model=billing.model_of(provider),
                platform="aiocqhttp",
                members=100,
                characters=amount("characters", 1000),
                items=amount("items", 1),
            )
            if kind == CHAT:
                total, cached = amount("input", 10000), amount("cached", 0)
                if cached > total:
                    raise ConfigError("命中缓存的 token 不能多于输入")
                facts |= billing.tokens(Usage(total, cached, amount("output", 1000)))
            result["cost"] = money(price.cost(facts, clock.now()))
        result["price"] = self._describe(source)
        if body.get("save"):
            await self.app.ledger.save_price(pid, source)
        return result

    # ---------- 卡密 ----------

    async def cards(self, body: dict[str, Any]) -> dict[str, Any]:
        query, page = self._page(body)
        state = body.get("state")
        used = {"used": True, "unused": False}.get(str(state))
        rows, total = await self.app.ledger.cards(used, query, page)
        await self.load_names({x["platform_id"] for x in rows})
        return {
            "cards": [
                {
                    "code": x["code"],
                    "kind": x["kind"],
                    "value": self._value(x["kind"], x["value"]),
                    "note": x["note"],
                    "created_at": x["created_at"],
                    "used_at": x["used_at"],
                    "user_id": x["user_id"],
                    "by": self.who(x["platform_id"], x["scope"])
                    if x["used_at"]
                    else None,
                }
                for x in rows
            ],
            "total": total,
            "page_size": PAGE,
        }

    @staticmethod
    def _value(kind: str, value: int) -> str:
        return money(value) if kind == BALANCE else f"{value / DAY:g}"

    async def create_cards(self, body: dict[str, Any]) -> dict[str, Any]:
        kind = body.get("kind")
        count = whole(body.get("count"), 1, CARDS_MAX, "张数")
        if kind == BALANCE:
            value = units(body.get("value"))
            if not value:
                raise ConfigError("面额要大于 0")
        elif kind == DAYS:
            value = whole(body.get("value"), 1, DAYS_MAX, "天数") * DAY
        else:
            raise ConfigError("未知的卡密种类")
        note = " ".join(str(body.get("note") or "").split())
        if len(note) > 50:
            raise ConfigError("备注不能超过 50 个字")
        return {"codes": await self.app.ledger.create_cards(kind, value, count, note)}

    async def delete_cards(self, body: dict[str, Any]) -> dict[str, Any]:
        codes = body.get("codes")
        if not isinstance(codes, list) or not 1 <= len(codes) <= 1000:
            raise ConfigError("请选择要删除的卡密")
        return {"deleted": await self.app.ledger.delete_cards([str(x) for x in codes])}

    # ---------- 账户 ----------

    async def accounts(self, body: dict[str, Any]) -> dict[str, Any]:
        """有钱、有过有效期，或者正在收费的会话。"""
        pid = str(body.get("platform_id") or "")
        store, billing = self.app.store, self.app.billing
        await self.load_names({pid})
        found = {a for a in self.app.ledger.accounts() if a[0] == pid}
        found |= {(pid, gid) for gid in store.stored_group_ids(pid)}
        found |= {(pid, chat_scope(uid)) for uid in store.chats(pid)}
        rows = []
        for account in found:
            data, wallet = billing.config(account), self.app.ledger.wallet(account)
            mode = data["mode"]
            if mode == FREE and not (wallet.balance or wallet.expires_at):
                continue
            umo_kind = "FriendMessage" if account[1].startswith("*") else "GroupMessage"
            umo = f"{pid}:{umo_kind}:{account[1].removeprefix(CHAT_PREFIX)}"
            rows.append(
                {
                    **self.who(*account),
                    **self.wallet(account),
                    "mode": mode,
                    "rate": data["rate"],
                    "stopped": bool(billing.reason(account, umo)),
                }
            )
        rows.sort(key=lambda r: (not r["stopped"], r["chat"], r["name"] or r["id"]))
        return {"accounts": rows}

    async def account(self, body: dict[str, Any]) -> dict[str, Any]:
        account = self._account(body)
        balance = expires = None
        if body.get("balance") is not None:
            raw = str(body["balance"]).strip()
            # 按用量收费时最后一次可能扣成负数，允许原样保存
            balance = -units(raw[1:]) if raw.startswith("-") else units(raw)
        if body.get("expires_at") is not None:
            expires = whole(body["expires_at"], 0, EXPIRES_MAX, "有效期")
        note = " ".join(str(body.get("note") or "").split())[:50]
        await self.app.ledger.set_wallet(account, balance, expires, note)
        return {"wallet": self.wallet(account)}

    # ---------- 记录 ----------

    async def log(self, body: dict[str, Any]) -> dict[str, Any]:
        query, page = self._page(body)
        rows, total = await self.app.ledger.log(None, query, page)
        await self.load_names({x["platform_id"] for x in rows})
        return {
            "rows": [
                {
                    **self.who(x["platform_id"], x["scope"]),
                    "key": x["id"],
                    "kind": x["kind"],
                    "amount": money(x["amount"]),
                    "days": round(x["seconds"] / DAY, 2),
                    "balance": money(x["balance"]),
                    "expires_at": x["expires_at"],
                    "user_id": x["user_id"],
                    "note": x["note"],
                    "time": x["created_at"],
                }
                for x in rows
            ],
            "total": total,
            "page_size": PAGE,
        }

    @staticmethod
    def _provider(pid: str) -> str:
        if pid.startswith(USAGE_PREFIX):
            return f"沙盒 · {CUA_KINDS[pid.removeprefix(USAGE_PREFIX)]}"
        if not pid.startswith(AGENT_PREFIX):
            return pid
        return AGENTS.get(pid.removeprefix(AGENT_PREFIX), pid)

    async def usage(self, body: dict[str, Any]) -> dict[str, Any]:
        query, page = self._page(body)
        rows, total = await self.app.ledger.usage(None, query, page)
        await self.load_names({x["platform_id"] for x in rows})
        return {
            "rows": [
                {
                    **self.who(x["platform_id"], x["scope"]),
                    **{
                        k: x[k]
                        for k in (
                            "day",
                            "plugin",
                            "calls",
                            "input",
                            "cached",
                            "output",
                        )
                    },
                    "provider": self._provider(x["provider"]),
                    "cost": money(x["cost"]),
                }
                for x in rows
            ],
            "total": total,
            "page_size": PAGE,
        }
