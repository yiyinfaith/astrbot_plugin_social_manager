"""收费的账本：账户余额和有效期、卡密、用量、模型价格。

和配置用同一个数据库文件，但单独开一个连接：动钱的操作要在一个事务里做完，不能和别处的
写入混在一起提交。账户、价格和累计用量缓存在内存里，每条消息都可能要查。
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from . import clock
from .pricing import MONEY_MAX, compile_price
from .schema import ConfigError

DAY = 86400
BALANCE, DAYS = "balance", "days"
PAGE = 50
# 有效期最远到 2100 年左右，再远日期就显示不了
EXPIRES_MAX = 4102444800

# (平台, 群号或 *chat:账号)，和配置的范围一致
Account = tuple[str, str]

_TABLES = """
CREATE TABLE IF NOT EXISTS billing_accounts (
    platform_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    balance INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform_id, scope)
);
CREATE TABLE IF NOT EXISTS billing_cards (
    code TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    value INTEGER NOT NULL CHECK (value > 0),
    note TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    used_at INTEGER NOT NULL DEFAULT 0,
    platform_id TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS billing_log (
    id INTEGER PRIMARY KEY,
    platform_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL DEFAULT 0,
    seconds INTEGER NOT NULL DEFAULT 0,
    balance INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS billing_log_account
    ON billing_log (platform_id, scope, id);
CREATE TABLE IF NOT EXISTS billing_usage (
    platform_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    day TEXT NOT NULL,
    provider TEXT NOT NULL,
    plugin TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    input INTEGER NOT NULL DEFAULT 0,
    cached INTEGER NOT NULL DEFAULT 0,
    output INTEGER NOT NULL DEFAULT 0,
    cost INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform_id, scope, day, provider, plugin)
);
CREATE INDEX IF NOT EXISTS billing_usage_day ON billing_usage (day);
CREATE TABLE IF NOT EXISTS billing_prices (
    provider TEXT PRIMARY KEY,
    expression TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS billing_items (
    key TEXT PRIMARY KEY,
    platform_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    umo TEXT NOT NULL,
    kind TEXT NOT NULL,
    day TEXT NOT NULL,
    units INTEGER NOT NULL DEFAULT 0,
    amount INTEGER NOT NULL DEFAULT 0,
    refunded INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS billing_items_account
    ON billing_items (platform_id, scope, updated_at);
CREATE INDEX IF NOT EXISTS billing_items_umo ON billing_items (umo, day);
CREATE TABLE IF NOT EXISTS billing_sessions (
    umo TEXT PRIMARY KEY,
    platform_id TEXT NOT NULL,
    scope TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Wallet:
    balance: int = 0
    expires_at: int = 0

    def valid(self, now: float | None = None) -> bool:
        return self.expires_at > (time.time() if now is None else now)


@dataclass(frozen=True)
class Usage:
    input: int = 0
    cached: int = 0
    output: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output


EMPTY = Wallet()


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._wallets: dict[Account, Wallet] = {}
        self._prices: dict[str, str] = {}
        self._sessions: dict[str, Account] = {}
        # 账户 -> {日期或月份: [次数, token, 金额]}，只留今天和本月
        self._totals: dict[Account, dict[str, list[int]]] = {}
        # 事务里要改的缓存，提交成功后才生效
        self._staged: list[Callable[[], Any]] = []

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("账本尚未打开")
        return self._db

    async def open(self) -> None:
        self._db = await aiosqlite.connect(self.path, isolation_level=None)
        await self.db.execute("PRAGMA busy_timeout=15000")
        await self.db.executescript(_TABLES)
        for pid, scope, balance, expires in await self._rows(
            "SELECT platform_id, scope, balance, expires_at FROM billing_accounts"
        ):
            self._wallets[(pid, scope)] = Wallet(balance, expires)
        self._prices = dict(
            await self._rows("SELECT provider, expression FROM billing_prices")
        )
        for umo, pid, scope in await self._rows("SELECT * FROM billing_sessions"):
            self._sessions[umo] = (pid, scope)
        today = clock.now().strftime("%Y-%m-%d")
        for pid, scope, day, *numbers in await self._rows(
            "SELECT platform_id, scope, day, SUM(calls), SUM(input + output), SUM(cost)"
            " FROM billing_usage WHERE day >= ? GROUP BY platform_id, scope, day",
            (today[:7],),
        ):
            for key in {day[:7], *([day] if day == today else [])}:
                self._add((pid, scope), key, numbers)

    async def close(self) -> None:
        async with self._lock:
            if self._db is not None:
                await self._db.close()
                self._db = None

    async def _rows(self, sql: str, args: tuple = ()) -> list[tuple]:
        async with self.db.execute(sql, args) as cursor:
            return [tuple(row) for row in await cursor.fetchall()]

    async def _change(self, task: Callable[[], Awaitable[Any]]) -> Any:
        """在一个事务里执行；调用的任务被取消时也会做完，免得钱和记录对不上。"""

        async def run() -> Any:
            async with self._lock:
                self._staged = []
                await self.db.execute("BEGIN IMMEDIATE")
                try:
                    result = await task()
                    await self.db.execute("COMMIT")
                except BaseException:
                    await self.db.execute("ROLLBACK")
                    raise
                for apply in self._staged:
                    apply()
                return result

        return await asyncio.shield(asyncio.create_task(run()))

    # ---------- 会话和账户 ----------

    def session(self, umo: str) -> Account | None:
        return self._sessions.get(umo)

    def sessions_of(self, account: Account) -> list[str]:
        """一个群或私聊里说过话的会话；开了会话隔离的群每个成员一个。"""
        return [umo for umo, known in self._sessions.items() if known == account]

    async def remember(self, umo: str, account: Account) -> None:
        """记下会话属于哪个账户，后台唤醒等没有原始消息的事件要靠它。"""
        if self._sessions.get(umo) == account:
            return
        self._sessions[umo] = account

        async def task() -> None:
            await self.db.execute(
                "INSERT OR REPLACE INTO billing_sessions VALUES (?,?,?)",
                (umo, *account),
            )

        await self._change(task)

    def wallet(self, account: Account) -> Wallet:
        return self._wallets.get(account, EMPTY)

    def accounts(self) -> dict[Account, Wallet]:
        return dict(self._wallets)

    async def _store(self, account: Account, wallet: Wallet) -> None:
        if wallet.balance > MONEY_MAX:
            raise ConfigError("余额超出上限")
        if wallet.expires_at > EXPIRES_MAX:
            raise ConfigError("有效期过长")
        await self.db.execute(
            "INSERT OR REPLACE INTO billing_accounts VALUES (?,?,?,?)",
            (*account, wallet.balance, wallet.expires_at),
        )
        self._staged.append(lambda: self._wallets.__setitem__(account, wallet))

    async def _record(
        self,
        account: Account,
        kind: str,
        wallet: Wallet,
        amount: int = 0,
        seconds: int = 0,
        uid: str = "",
        note: str = "",
    ) -> None:
        await self.db.execute(
            "INSERT INTO billing_log (platform_id, scope, kind, amount, seconds,"
            " balance, expires_at, user_id, note, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                *account,
                kind,
                amount,
                seconds,
                wallet.balance,
                wallet.expires_at,
                uid,
                note,
                int(time.time()),
            ),
        )

    async def set_wallet(
        self, account: Account, balance: int | None, expires_at: int | None, note: str
    ) -> Wallet:
        """管理员直接改成指定的值；为 None 的保持不变。"""

        async def task() -> Wallet:
            old = self.wallet(account)
            new = Wallet(
                old.balance if balance is None else balance,
                old.expires_at if expires_at is None else expires_at,
            )
            if new == old:
                return old
            await self._store(account, new)
            now = int(time.time())
            await self._record(
                account,
                "admin",
                new,
                new.balance - old.balance,
                max(new.expires_at, now) - max(old.expires_at, now),
                note=note,
            )
            return new

        return await self._change(task)

    async def buy_day(self, account: Account, price: int) -> bool:
        """到期后从余额扣一天的钱；已经续上或余额不够时什么都不做，返回现在能不能用。"""

        async def task() -> Wallet:
            old = self.wallet(account)
            if old.valid() or old.balance < price:
                return old
            new = Wallet(old.balance - price, int(time.time()) + DAY)
            await self._store(account, new)
            await self._record(account, "day", new, -price, DAY)
            return new

        return (await self._change(task)).valid()

    # ---------- 卡密 ----------

    async def create_cards(
        self, kind: str, value: int, count: int, note: str
    ) -> list[str]:
        now = int(time.time())
        codes = [f"BOT-{secrets.token_hex(12).upper()}" for _ in range(count)]

        async def task() -> None:
            await self.db.executemany(
                "INSERT INTO billing_cards (code, kind, value, note, created_at)"
                " VALUES (?,?,?,?,?)",
                [(code, kind, value, note, now) for code in codes],
            )

        await self._change(task)
        return codes

    async def redeem(
        self, account: Account, code: str, uid: str
    ) -> tuple[str, int, Wallet]:
        """兑换一张卡，返回 (种类, 面额, 充值后的账户)。"""

        async def task() -> tuple[str, int, Wallet]:
            rows = await self._rows(
                "SELECT kind, value FROM billing_cards WHERE code=? AND used_at=0",
                (code.strip().upper(),),
            )
            if not rows:
                raise ConfigError("卡密无效或已被使用")
            kind, value = rows[0]
            old, now = self.wallet(account), int(time.time())
            if kind == BALANCE:
                new = Wallet(old.balance + value, old.expires_at)
            else:
                new = Wallet(old.balance, max(old.expires_at, now) + value)
            await self._store(account, new)
            await self.db.execute(
                "UPDATE billing_cards SET used_at=?, platform_id=?, scope=?, user_id=?"
                " WHERE code=?",
                (now, *account, uid, code.strip().upper()),
            )
            amount, seconds = (value, 0) if kind == BALANCE else (0, value)
            await self._record(account, "card", new, amount, seconds, uid)
            return kind, value, new

        return await self._change(task)

    async def delete_cards(self, codes: list[str]) -> int:
        """只删没用过的；用过的留着对账。"""

        async def task() -> int:
            count = 0
            for code in codes:
                cursor = await self.db.execute(
                    "DELETE FROM billing_cards WHERE code=? AND used_at=0", (code,)
                )
                count += cursor.rowcount
            return count

        return await self._change(task)

    async def cards(
        self, used: bool | None, query: str, page: int, limit: int = PAGE
    ) -> tuple[list[dict[str, Any]], int]:
        where, args = ["1=1"], []
        if used is not None:
            where.append("used_at > 0" if used else "used_at = 0")
        if query:
            where.append(
                "(instr(code, ?) OR instr(note, ?) OR instr(scope, ?) OR user_id = ?)"
            )
            args += [query.upper(), query, query, query]
        return await self._page(
            "billing_cards",
            (
                "code",
                "kind",
                "value",
                "note",
                "created_at",
                "used_at",
                "platform_id",
                "scope",
                "user_id",
            ),
            where,
            args,
            "created_at DESC, rowid DESC",
            page,
            limit,
        )

    async def _page(
        self,
        table: str,
        columns: tuple[str, ...],
        where: list[str],
        args: list[Any],
        order: str,
        page: int,
        limit: int = PAGE,
    ) -> tuple[list[dict[str, Any]], int]:
        condition = " AND ".join(where)
        total = await self._rows(
            f"SELECT COUNT(*) FROM {table} WHERE {condition}", tuple(args)
        )
        rows = await self._rows(
            f"SELECT {', '.join(columns)} FROM {table} WHERE {condition}"
            f" ORDER BY {order} LIMIT ? OFFSET ?",
            (*args, limit, (page - 1) * limit),
        )
        return [dict(zip(columns, row, strict=True)) for row in rows], total[0][0]

    # ---------- 价格 ----------

    def prices(self) -> dict[str, str]:
        return {k: v for k, v in self._prices.items() if v}

    def price(self, provider: str) -> str:
        return self._prices.get(provider, "")

    async def save_price(self, provider: str, expression: str) -> None:
        """空的表达式就是不收费。"""
        if expression:
            compile_price(expression)

        async def task() -> None:
            await self.db.execute(
                "DELETE FROM billing_prices WHERE provider=?", (provider,)
            )
            if expression:
                await self.db.execute(
                    "INSERT INTO billing_prices VALUES (?,?)", (provider, expression)
                )
            self._staged.append(lambda: self._prices.__setitem__(provider, expression))

        await self._change(task)

    # ---------- 用量 ----------

    def _add(self, account: Account, key: str, numbers: list[int]) -> None:
        total = self._totals.setdefault(account, {}).setdefault(key, [0, 0, 0])
        for index, number in enumerate(numbers):
            total[index] += number

    def _count(
        self, account: Account, day: str, tokens: int, cost: int, calls: int = 1
    ) -> None:
        known = self._totals.setdefault(account, {})
        # 跨过零点的调用可能比新一天的先开始、后记账，只能删更早的
        for key in [k for k in known if k < day[: len(k)]]:
            del known[key]
        for key in (day, day[:7]):
            self._add(account, key, [calls, tokens, cost])

    def totals(self, account: Account, day: str) -> tuple[list[int], list[int]]:
        """某一天和所在月份的 [次数, token, 金额]。"""
        known = self._totals.get(account, {})
        return known.get(day, [0, 0, 0]), known.get(day[:7], [0, 0, 0])

    async def charge(
        self,
        account: Account,
        provider: str,
        plugin: str,
        day: str,
        usage: Usage,
        price: Callable[[Wallet], int],
    ) -> int:
        """记一次调用并扣费，返回金额。

        price 在轮到这一次时才计算：同时进行的调用要按前一次扣完的余额和累计用量来算。
        """

        async def task() -> int:
            old = self.wallet(account)
            cost = price(old)
            await self.db.execute(
                "INSERT INTO billing_usage VALUES (?,?,?,?,?,1,?,?,?,?)"
                " ON CONFLICT DO UPDATE SET calls = calls + 1,"
                " input = input + excluded.input, cached = cached + excluded.cached,"
                " output = output + excluded.output, cost = cost + excluded.cost",
                (
                    *account,
                    day,
                    provider,
                    plugin,
                    usage.input,
                    usage.cached,
                    usage.output,
                    cost,
                ),
            )
            if cost:
                await self._store(account, Wallet(old.balance - cost, old.expires_at))
            self._staged.append(lambda: self._count(account, day, usage.total, cost))
            return cost

        return await self._change(task)

    # ---------- 按总量结算的项目（沙盒） ----------

    async def meter(
        self,
        account: Account,
        key: str,
        kind: str,
        umo: str,
        day: str,
        units: int,
        source: str,
        price: Callable[[Wallet, int], int],
    ) -> int:
        """把 key 这一项结算到 units，只收还没有收过的部分，返回这次的金额。

        units 是累计的总量：同样的总量结算几次都只收一次，中途退出后再结算也不会重复。
        """

        async def task() -> int:
            rows = await self._rows(
                "SELECT units FROM billing_items WHERE key=?", (key,)
            )
            known = rows[0][0] if rows else 0
            if units <= known:
                return 0
            old = self.wallet(account)
            cost = price(old, units - known)
            now = int(time.time())
            await self.db.execute(
                "INSERT INTO billing_items VALUES (?,?,?,?,?,?,?,?,0,?,?)"
                " ON CONFLICT (key) DO UPDATE SET units = excluded.units,"
                " amount = amount + excluded.amount, updated_at = excluded.updated_at",
                (key, *account, umo, kind, day, units, cost, now, now),
            )
            if cost:
                await self.db.execute(
                    "INSERT INTO billing_usage VALUES (?,?,?,?,'',0,0,0,0,?)"
                    " ON CONFLICT DO UPDATE SET cost = cost + excluded.cost",
                    (*account, day, source, cost),
                )
                await self._store(account, Wallet(old.balance - cost, old.expires_at))
                self._staged.append(lambda: self._count(account, day, 0, cost, 0))
            return cost

        return await self._change(task)

    async def refund(self, key: str, amount: int, note: str) -> Wallet:
        """把一项收费退回余额，不能超过实际收过的。"""

        async def task() -> Wallet:
            rows = await self._rows(
                "SELECT platform_id, scope, amount - refunded FROM billing_items"
                " WHERE key=?",
                (key,),
            )
            if not rows:
                raise ConfigError("收费记录不存在，请刷新")
            pid, scope, left = rows[0]
            if not 0 < amount <= left:
                raise ConfigError("退款金额要大于 0，并且不能超过这一项剩余的收费")
            old = self.wallet((pid, scope))
            new = Wallet(old.balance + amount, old.expires_at)
            await self._store((pid, scope), new)
            await self.db.execute(
                "UPDATE billing_items SET refunded = refunded + ?, updated_at=?"
                " WHERE key=?",
                (amount, int(time.time()), key),
            )
            await self._record((pid, scope), "refund", new, amount, note=note)
            return new

        return await self._change(task)

    async def items(
        self, account: Account | None, query: str, page: int, limit: int = PAGE
    ) -> tuple[list[dict[str, Any]], int]:
        where, args = self._filter(account, query)
        # 没有收过钱的只是用量，不用列出来
        where.append("amount > 0")
        return await self._page(
            "billing_items",
            (
                "key",
                "platform_id",
                "scope",
                "umo",
                "kind",
                "day",
                "units",
                "amount",
                "refunded",
                "updated_at",
            ),
            where,
            args,
            "updated_at DESC, key",
            page,
            limit,
        )

    async def spent(self, column: str, value: Any, day: str) -> dict[str, list[int]]:
        """某个会话（umo）或账户从 day 开始的收费：{种类: [用量, 金额]}。"""
        where, args = "umo=?", [value]
        if column == "account":
            where, args = "platform_id=? AND scope=?", list(value)
        rows = await self._rows(
            "SELECT kind, SUM(units), SUM(amount - refunded) FROM billing_items"
            f" WHERE {where} AND day >= ? GROUP BY kind",
            (*args, day),
        )
        return {kind: [count, cost] for kind, count, cost in rows}

    async def spent_since(self, day: str) -> int:
        """从 day 开始沙盒一共收了多少，扣掉退款。"""
        rows = await self._rows(
            "SELECT SUM(amount - refunded) FROM billing_items WHERE day >= ?", (day,)
        )
        return rows[0][0] or 0

    async def days(self, account: Account, limit: int) -> list[dict[str, Any]]:
        """最近有调用的几天，每天一条。"""
        columns = ("day", "calls", "tokens", "cost")
        rows = await self._rows(
            "SELECT day, SUM(calls), SUM(input + output), SUM(cost) FROM billing_usage"
            " WHERE platform_id=? AND scope=? GROUP BY day ORDER BY day DESC LIMIT ?",
            (*account, limit),
        )
        return [dict(zip(columns, row, strict=True)) for row in rows]

    @staticmethod
    def _filter(account: Account | None, query: str) -> tuple[list[str], list[Any]]:
        where, args = ["1=1"], []
        if account:
            where.append("platform_id=? AND scope=?")
            args += account
        if query:
            where.append("instr(scope, ?)")
            args.append(query)
        return where, args

    async def log(
        self, account: Account | None, query: str, page: int, limit: int = PAGE
    ) -> tuple[list[dict[str, Any]], int]:
        where, args = self._filter(account, query)
        return await self._page(
            "billing_log",
            (
                "id",
                "platform_id",
                "scope",
                "kind",
                "amount",
                "seconds",
                "balance",
                "expires_at",
                "user_id",
                "note",
                "created_at",
            ),
            where,
            args,
            "id DESC",
            page,
            limit,
        )

    async def usage(
        self, account: Account | None, query: str, page: int
    ) -> tuple[list[dict[str, Any]], int]:
        where, args = self._filter(account, query)
        return await self._page(
            "billing_usage",
            (
                "platform_id",
                "scope",
                "day",
                "provider",
                "plugin",
                "calls",
                "input",
                "cached",
                "output",
                "cost",
            ),
            where,
            args,
            "day DESC, cost DESC, calls DESC, rowid DESC",
            page,
        )
