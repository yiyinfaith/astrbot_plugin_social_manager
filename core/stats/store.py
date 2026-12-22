"""统计数据的存储：每人每天的发言数、短期的聊天文字、分析报告。

单独用一个数据库文件：每条群消息都要记一笔，不能和配置、账本抢写锁。发言先攒在内存里，
由后台任务定时写入；查询之前也会先写入，不会漏掉刚发的消息。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

# 说不清是哪天的发言（例如从别的插件导入的总数），只计入总榜
UNDATED = ""
# 一条聊天文字最多留这么长
TEXT_MAX = 500
REPORTS_KEEP = 60

Group = tuple[str, str]

_TABLES = """
CREATE TABLE IF NOT EXISTS stat_days (
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    day TEXT NOT NULL,
    user_id TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    stickers INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform_id, group_id, day, user_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS stat_days_user
    ON stat_days (platform_id, group_id, user_id, day, count, stickers);
CREATE TABLE IF NOT EXISTS stat_users (
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    first_at INTEGER NOT NULL DEFAULT 0,
    last_at INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform_id, group_id, user_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS stat_groups (
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    log_since INTEGER NOT NULL DEFAULT 0,
    titled_on TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform_id, group_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS stat_log (
    id INTEGER PRIMARY KEY,
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    message_id TEXT,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    at INTEGER NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    emoji INTEGER NOT NULL DEFAULT 0,
    reply TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS stat_log_message
    ON stat_log (platform_id, group_id, message_id);
CREATE INDEX IF NOT EXISTS stat_log_time ON stat_log (platform_id, group_id, at);
CREATE TABLE IF NOT EXISTS stat_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS stat_batches (
    id INTEGER PRIMARY KEY,
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    start_at INTEGER NOT NULL,
    end_at INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stat_batches_time
    ON stat_batches (platform_id, group_id, end_at);
CREATE TABLE IF NOT EXISTS stat_reports (
    id INTEGER PRIMARY KEY,
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    start_at INTEGER NOT NULL,
    end_at INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stat_reports_time
    ON stat_reports (platform_id, group_id, created_at);
"""
_BY_GROUP = (
    "stat_days",
    "stat_users",
    "stat_groups",
    "stat_log",
    "stat_batches",
    "stat_reports",
)


@dataclass
class Message:
    """一条聊天记录。"""

    user_id: str
    name: str
    at: int
    text: str = ""
    # 表情和贴图的数量
    emoji: int = 0
    message_id: str = ""
    reply: str = ""


@dataclass
class Person:
    """某个时间段里一个人的发言。"""

    user_id: str
    count: int
    stickers: int = 0
    name: str = ""
    last_at: int = 0
    title: str = ""
    color: str = ""


@dataclass
class _Pending:
    # (平台, 群, 日期, 用户) -> [发言数, 表情数]
    days: dict[tuple[str, str, str, str], list[int]] = field(default_factory=dict)
    # (平台, 群, 用户) -> [昵称, 首次, 最近]
    users: dict[tuple[str, str, str], list[Any]] = field(default_factory=dict)
    logs: list[tuple[str, str, Message]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.days or self.logs)


class StatsStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._pending = _Pending()
        # (平台, 群, 用户) -> 总发言数；只有要判断里程碑时才读
        self._totals: dict[tuple[str, str, str], int] = {}
        self._since: dict[Group, int] = {}
        self._writing: set[asyncio.Task] = set()

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("统计数据库尚未打开")
        return self._db

    @property
    def is_open(self) -> bool:
        return self._db is not None

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path, isolation_level=None)
        await self.db.execute("PRAGMA journal_mode=WAL")
        await self.db.execute("PRAGMA synchronous=NORMAL")
        await self.db.execute("PRAGMA busy_timeout=15000")
        await self.db.executescript(_TABLES)
        for pid, gid, since in await self._rows(
            "SELECT platform_id, group_id, log_since FROM stat_groups"
        ):
            if since:
                self._since[(pid, gid)] = since

    async def close(self) -> None:
        if self._db is None:
            return
        await self.flush()
        async with self._lock:
            # 等正在写的写完
            await self._db.close()
            self._db = None

    async def _rows(self, sql: str, args: tuple = ()) -> list[tuple]:
        async with self.db.execute(sql, args) as cursor:
            return [tuple(row) for row in await cursor.fetchall()]

    async def _whole(self, coro: Coroutine[Any, Any, None]) -> None:
        """写到一半时任务被取消（插件重载），也要写完，不能留下开了头的事务。"""
        task = asyncio.create_task(coro)
        self._writing.add(task)
        task.add_done_callback(self._writing.discard)
        await asyncio.shield(task)

    async def _write(self, *steps: tuple[str, list[tuple]]) -> None:
        await self._whole(self._transact(*steps))

    async def _transact(self, *steps: tuple[str, list[tuple]]) -> None:
        """在一个事务里执行；出错全部撤回。"""
        async with self._lock:
            await self.db.execute("BEGIN IMMEDIATE")
            try:
                for sql, rows in steps:
                    if rows:
                        await self.db.executemany(sql, rows)
            except BaseException:
                await self.db.execute("ROLLBACK")
                raise
            await self.db.execute("COMMIT")

    async def meta(self, key: str) -> str:
        rows = await self._rows("SELECT value FROM stat_meta WHERE key=?", (key,))
        return rows[0][0] if rows else ""

    async def set_meta(self, key: str, value: str) -> None:
        await self._write(
            ("INSERT OR REPLACE INTO stat_meta VALUES (?,?)", [(key, value)])
        )

    # ---------- 记录 ----------

    def count(
        self, pid: str, gid: str, day: str, message: Message, sticker: bool
    ) -> None:
        """记一条发言。"""
        uid = message.user_id
        row = self._pending.days.setdefault((pid, gid, day, uid), [0, 0])
        row[0] += 1
        row[1] += sticker
        user = self._pending.users.setdefault(
            (pid, gid, uid), ["", message.at, message.at]
        )
        user[0] = message.name or user[0]
        user[2] = max(user[2], message.at)
        if (pid, gid, uid) in self._totals:
            self._totals[(pid, gid, uid)] += 1

    def log(self, pid: str, gid: str, message: Message) -> None:
        self._pending.logs.append((pid, gid, message))

    async def flush(self) -> None:
        """写完已经收到的发言再返回；后台正在写的也要等，查询才不会漏。"""
        if self._pending:
            await self._whole(self._flush())
        if self._writing:
            await asyncio.wait(set(self._writing))

    async def _flush(self) -> None:
        pending, self._pending = self._pending, _Pending()
        fresh = [
            (pid, gid, message.at)
            for pid, gid, message in pending.logs
            if not self._since.get((pid, gid))
        ]
        try:
            await self._transact(
                (
                    "INSERT INTO stat_days VALUES (?,?,?,?,?,?)"
                    " ON CONFLICT DO UPDATE SET count = count + excluded.count,"
                    " stickers = stickers + excluded.stickers",
                    [(*key, *row) for key, row in pending.days.items()],
                ),
                (
                    "INSERT INTO stat_users"
                    " (platform_id, group_id, user_id, name, first_at, last_at)"
                    " VALUES (?,?,?,?,?,?) ON CONFLICT DO UPDATE SET"
                    " name = CASE excluded.name WHEN '' THEN name ELSE excluded.name END,"
                    " last_at = MAX(last_at, excluded.last_at)",
                    [(*key, *row) for key, row in pending.users.items()],
                ),
                self._log_step(pending.logs),
                (
                    "INSERT INTO stat_groups (platform_id, group_id, log_since)"
                    " VALUES (?,?,?) ON CONFLICT DO UPDATE SET log_since ="
                    " CASE log_since WHEN 0 THEN excluded.log_since ELSE log_since END",
                    fresh,
                ),
            )
        except BaseException:
            # 没写成的留到下次
            self._merge_back(pending)
            raise
        for pid, gid, at in fresh:
            self._since.setdefault((pid, gid), 0)
            self._since[(pid, gid)] = self._since[(pid, gid)] or at

    def _merge_back(self, old: _Pending) -> None:
        for key, row in old.days.items():
            now = self._pending.days.setdefault(key, [0, 0])
            now[0] += row[0]
            now[1] += row[1]
        for key, row in old.users.items():
            now = self._pending.users.setdefault(key, row)
            now[0], now[1] = now[0] or row[0], min(now[1], row[1])
        self._pending.logs[:0] = old.logs

    @staticmethod
    def _log_step(logs: list[tuple[str, str, Message]]) -> tuple[str, list[tuple]]:
        return (
            "INSERT OR IGNORE INTO stat_log (platform_id, group_id, message_id,"
            " user_id, name, at, text, emoji, reply) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    pid,
                    gid,
                    # 没有编号的写成 NULL，不会互相当成重复
                    m.message_id or None,
                    m.user_id,
                    m.name,
                    m.at,
                    m.text[:TEXT_MAX],
                    m.emoji,
                    m.reply,
                )
                for pid, gid, m in logs
            ],
        )

    # ---------- 发言数 ----------

    async def ranking(
        self, pid: str, gid: str, start: str = "", end: str = ""
    ) -> list[Person]:
        """这段时间里每个人的发言，多的在前；不写日期则是全部时间。"""
        await self.flush()
        where, args = "", (pid, gid)
        if start or end:
            where, args = " AND day BETWEEN ? AND ?", (pid, gid, start, end)
        rows = await self._rows(
            "SELECT d.user_id, d.c, d.s, COALESCE(u.name, ''), COALESCE(u.last_at, 0),"
            " COALESCE(u.title, ''), COALESCE(u.color, '')"
            " FROM (SELECT user_id, SUM(count) c, SUM(stickers) s FROM stat_days"
            f" WHERE platform_id=? AND group_id=?{where} GROUP BY user_id) d"
            " LEFT JOIN stat_users u ON u.platform_id=? AND u.group_id=?"
            " AND u.user_id = d.user_id WHERE d.c > 0 ORDER BY d.c DESC, d.user_id",
            (*args, pid, gid),
        )
        return [Person(*row) for row in rows]

    async def total(self, pid: str, gid: str, uid: str) -> int:
        """这个人的总发言数。读一次之后跟着新发言累加，不用每条消息都查库。"""
        key = (pid, gid, uid)
        if key not in self._totals:
            await self.flush()
            rows = await self._rows(
                "SELECT COALESCE(SUM(count), 0) FROM stat_days"
                " WHERE platform_id=? AND group_id=? AND user_id=?",
                key,
            )
            if len(self._totals) > 20000:
                self._totals.clear()
            # 查询期间又发的还在待写入里
            waiting = sum(
                row[0]
                for (p, g, _, u), row in self._pending.days.items()
                if (p, g, u) == key
            )
            self._totals[key] = rows[0][0] + waiting
        return self._totals[key]

    async def days(
        self, pid: str, gid: str, start: str, end: str, uid: str = ""
    ) -> dict[str, tuple[int, int]]:
        """每天的 (发言数, 发言人数)。"""
        await self.flush()
        who, args = (" AND user_id=?", (uid,)) if uid else ("", ())
        return {
            day: (count, people)
            for day, count, people in await self._rows(
                "SELECT day, SUM(count), COUNT(*) FROM stat_days WHERE platform_id=?"
                f" AND group_id=? AND day BETWEEN ? AND ?{who} GROUP BY day",
                (pid, gid, start, end, *args),
            )
        }

    async def user_days(
        self, pid: str, gid: str, start: str, end: str
    ) -> dict[str, dict[str, int]]:
        """每个人每天的发言数。"""
        await self.flush()
        result: dict[str, dict[str, int]] = {}
        for uid, day, count in await self._rows(
            "SELECT user_id, day, count FROM stat_days WHERE platform_id=?"
            " AND group_id=? AND day BETWEEN ? AND ?",
            (pid, gid, start, end),
        ):
            result.setdefault(uid, {})[day] = count
        return result

    async def active_days(self, pid: str, gid: str) -> dict[str, int]:
        await self.flush()
        return dict(
            await self._rows(
                "SELECT user_id, COUNT(*) FROM stat_days WHERE platform_id=?"
                " AND group_id=? AND day != '' AND count > 0 GROUP BY user_id",
                (pid, gid),
            )
        )

    async def overview(self, pid: str, today: str, yesterday: str) -> dict[str, dict]:
        """这个平台每个群的发言数。"""
        await self.flush()
        rows = await self._rows(
            "SELECT group_id, SUM(count),"
            " SUM(CASE day WHEN ? THEN count ELSE 0 END),"
            " SUM(CASE day WHEN ? THEN count ELSE 0 END),"
            " COUNT(DISTINCT user_id) FROM stat_days WHERE platform_id=?"
            " GROUP BY group_id",
            (today, yesterday, pid),
        )
        return {
            gid: {"total": total, "today": now, "yesterday": last, "people": people}
            for gid, total, now, last, people in rows
        }

    async def clear_counts(self, pid: str, gid: str) -> int:
        """清空一个群的发言数，返回清掉了多少条。"""
        await self.flush()
        rows = await self._rows(
            "SELECT COALESCE(SUM(count), 0) FROM stat_days"
            " WHERE platform_id=? AND group_id=?",
            (pid, gid),
        )
        await self._write(
            *(
                (f"DELETE FROM {t} WHERE platform_id=? AND group_id=?", [(pid, gid)])
                for t in ("stat_days", "stat_users")
            ),
            (
                "UPDATE stat_groups SET titled_on='' WHERE platform_id=? AND group_id=?",
                [(pid, gid)],
            ),
        )
        self._totals = {k: v for k, v in self._totals.items() if k[:2] != (pid, gid)}
        return rows[0][0]

    async def forget_group(self, pid: str, gid: str) -> None:
        """删除一个群的全部统计数据。"""
        await self.flush()
        await self._write(
            *(
                (f"DELETE FROM {t} WHERE platform_id=? AND group_id=?", [(pid, gid)])
                for t in _BY_GROUP
            )
        )
        self._totals = {k: v for k, v in self._totals.items() if k[:2] != (pid, gid)}
        self._since.pop((pid, gid), None)

    async def known_groups(self, pid: str) -> set[str]:
        await self.flush()
        return {
            row[0]
            for row in await self._rows(
                "SELECT DISTINCT group_id FROM stat_users WHERE platform_id=?", (pid,)
            )
        }

    # ---------- 头衔 ----------

    async def titled_on(self, pid: str, gid: str) -> str:
        rows = await self._rows(
            "SELECT titled_on FROM stat_groups WHERE platform_id=? AND group_id=?",
            (pid, gid),
        )
        return rows[0][0] if rows else ""

    async def save_titles(
        self, pid: str, gid: str, day: str, titles: dict[str, tuple[str, str]]
    ) -> None:
        await self._write(
            (
                "UPDATE stat_users SET title=?, color=?"
                " WHERE platform_id=? AND group_id=? AND user_id=?",
                [(t, c, pid, gid, uid) for uid, (t, c) in titles.items()],
            ),
            (
                "INSERT INTO stat_groups (platform_id, group_id, titled_on)"
                " VALUES (?,?,?) ON CONFLICT DO UPDATE SET titled_on=excluded.titled_on",
                [(pid, gid, day)],
            ),
        )

    # ---------- 聊天文字 ----------

    def logged_since(self, pid: str, gid: str) -> int:
        """从什么时候开始有完整的聊天文字；0 表示还没有。"""
        return self._since.get((pid, gid), 0)

    async def restart_log(self) -> None:
        """停用过一阵子，这期间的聊天没有记下来，之前的都不能算完整。"""
        now = int(time.time())
        await self._write(
            ("UPDATE stat_groups SET log_since=? WHERE log_since > 0", [(now,)])
        )
        self._since = dict.fromkeys(self._since, now)

    async def messages(self, pid: str, gid: str, start: int, end: int) -> list[Message]:
        """这段时间的聊天记录，旧的在前。"""
        await self.flush()
        result: list[Message] = []
        seen: set[tuple[str, int, str]] = set()
        for uid, name, at, text, emoji, mid, reply in await self._rows(
            "SELECT user_id, name, at, text, emoji, message_id, reply FROM stat_log"
            " WHERE platform_id=? AND group_id=? AND at > ? AND at <= ?"
            " ORDER BY at, id",
            (pid, gid, start, end),
        ):
            # 补读的历史消息编号可能和实时收到的不同，同一秒说的同一句话算一条
            key = (uid, at, text)
            if text and key in seen:
                continue
            seen.add(key)
            result.append(Message(uid, name, at, text, emoji, mid or "", reply))
        return result

    async def add_history(
        self, pid: str, gid: str, since: int, messages: list[Message]
    ) -> None:
        """补上从平台读到的历史消息，并记下从什么时候开始是完整的。"""
        await self._write(
            self._log_step([(pid, gid, m) for m in messages]),
            (
                "INSERT INTO stat_groups (platform_id, group_id, log_since)"
                " VALUES (?,?,?) ON CONFLICT DO UPDATE SET log_since=excluded.log_since",
                [(pid, gid, since)],
            ),
        )
        self._since[(pid, gid)] = since

    async def prune(self, keep_days: int) -> None:
        """删掉过期的聊天文字和分批分析的结果。"""
        limit = int(time.time()) - keep_days * 86400
        await self._write(
            ("DELETE FROM stat_log WHERE at < ?", [(limit,)]),
            ("DELETE FROM stat_batches WHERE end_at < ?", [(limit,)]),
        )

    async def drop_log(self, pid: str, gid: str) -> None:
        """不再分析的群不留聊天文字。"""
        self._pending.logs = [
            x for x in self._pending.logs if (x[0], x[1]) != (pid, gid)
        ]
        await self._write(
            (
                "DELETE FROM stat_log WHERE platform_id=? AND group_id=?",
                [(pid, gid)],
            ),
            (
                "UPDATE stat_groups SET log_since=0 WHERE platform_id=? AND group_id=?",
                [(pid, gid)],
            ),
        )
        self._since.pop((pid, gid), None)

    # ---------- 分批分析 ----------

    async def add_batch(
        self, pid: str, gid: str, start: int, end: int, data: dict[str, Any]
    ) -> None:
        await self._write(
            (
                "INSERT INTO stat_batches (platform_id, group_id, start_at, end_at,"
                " data) VALUES (?,?,?,?,?)",
                [(pid, gid, start, end, json.dumps(data, ensure_ascii=False))],
            )
        )

    async def batches(
        self, pid: str, gid: str, start: int, end: int
    ) -> list[tuple[int, dict[str, Any]]]:
        """[(截止时间, 结果)]，旧的在前；跨过开头的，大半在这段时间里才算。"""
        return [
            (until, json.loads(raw))
            for until, raw in await self._rows(
                "SELECT end_at, data FROM stat_batches WHERE platform_id=?"
                " AND group_id=? AND (start_at + end_at) / 2 >= ? AND end_at <= ?"
                " ORDER BY end_at",
                (pid, gid, start, end),
            )
        ]

    async def last_batch(self, pid: str, gid: str) -> int:
        rows = await self._rows(
            "SELECT COALESCE(MAX(end_at), 0) FROM stat_batches"
            " WHERE platform_id=? AND group_id=?",
            (pid, gid),
        )
        return rows[0][0]

    async def waiting(self, pid: str, gid: str, since: int) -> int:
        """这个时间之后还有多少条聊天记录。"""
        await self.flush()
        rows = await self._rows(
            "SELECT COUNT(*) FROM stat_log WHERE platform_id=? AND group_id=?"
            " AND at > ?",
            (pid, gid, since),
        )
        return rows[0][0]

    # ---------- 报告 ----------

    async def add_report(
        self, pid: str, gid: str, start: int, end: int, data: dict[str, Any]
    ) -> int:
        """保存报告并返回编号，只保留最近的一些。"""
        async with self._lock:
            cursor = await self.db.execute(
                "INSERT INTO stat_reports (platform_id, group_id, created_at, start_at,"
                " end_at, data) VALUES (?,?,?,?,?,?)",
                (
                    pid,
                    gid,
                    int(time.time()),
                    start,
                    end,
                    json.dumps(data, ensure_ascii=False),
                ),
            )
            await self.db.execute(
                "DELETE FROM stat_reports WHERE platform_id=? AND group_id=? AND id"
                " NOT IN (SELECT id FROM stat_reports WHERE platform_id=? AND group_id=?"
                " ORDER BY created_at DESC, id DESC LIMIT ?)",
                (pid, gid, pid, gid, REPORTS_KEEP),
            )
        return int(cursor.lastrowid or 0)

    @staticmethod
    def _report(row: tuple) -> dict[str, Any]:
        rid, pid, gid, created, start, end, raw = row
        return {
            "id": rid,
            "platform_id": pid,
            "group_id": gid,
            "created_at": created,
            "start_at": start,
            "end_at": end,
            **json.loads(raw),
        }

    async def reports(self, pid: str, gid: str, limit: int = 60) -> list[dict]:
        """新的在前。"""
        return [
            self._report(row)
            for row in await self._rows(
                "SELECT * FROM stat_reports WHERE platform_id=? AND group_id=?"
                " ORDER BY created_at DESC, id DESC LIMIT ?",
                (pid, gid, limit),
            )
        ]

    async def report(self, pid: str, gid: str, report_id: int) -> dict | None:
        rows = await self._rows(
            "SELECT * FROM stat_reports WHERE platform_id=? AND group_id=? AND id=?",
            (pid, gid, report_id),
        )
        return self._report(rows[0]) if rows else None

    async def delete_report(self, pid: str, gid: str, report_id: int) -> None:
        await self._write(
            (
                "DELETE FROM stat_reports WHERE platform_id=? AND group_id=? AND id=?",
                [(pid, gid, report_id)],
            )
        )

    async def report_counts(self, pid: str) -> dict[str, tuple[int, int]]:
        """群 -> (报告数, 最近一份的时间)。"""
        return {
            gid: (count, last)
            for gid, count, last in await self._rows(
                "SELECT group_id, COUNT(*), MAX(created_at) FROM stat_reports"
                " WHERE platform_id=? GROUP BY group_id",
                (pid,),
            )
        }
