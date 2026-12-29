"""沙盒子系统自己的 SQLite：工作区、文件清单、内容块、沙盒记录、存储位置和日志。

钱在收费的账本里记，这里只记用量；两边都用递增的总量结算，中途退出后重新结算不会重复。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

EVENTS_MAX = 5000
PAGE = 50

_TABLES = """
CREATE TABLE IF NOT EXISTS workspaces (
    umo TEXT PRIMARY KEY,
    platform_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS overrides (
    umo TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sandboxes (
    name TEXT PRIMARY KEY,
    umo TEXT NOT NULL UNIQUE,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    umo TEXT NOT NULL,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    mode INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    ctime INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    target TEXT NOT NULL DEFAULT '',
    chunks BLOB NOT NULL DEFAULT x'',
    PRIMARY KEY (umo, path)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS blobs (
    digest BLOB PRIMARY KEY,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    stored INTEGER NOT NULL,
    refs INTEGER NOT NULL DEFAULT 0 CHECK (refs >= 0),
    store TEXT NOT NULL,
    state INTEGER NOT NULL DEFAULT 0,
    touched INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS blobs_free ON blobs (touched) WHERE refs = 0;
CREATE INDEX IF NOT EXISTS blobs_store ON blobs (store);
CREATE TABLE IF NOT EXISTS stores (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    config TEXT NOT NULL,
    current INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS counters (
    key TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    value REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    at INTEGER NOT NULL,
    platform_id TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    umo TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    level TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_scope ON events (platform_id, scope, id);
"""


@dataclass
class Workspace:
    """一个会话的持久化工作区。"""

    umo: str
    platform_id: str
    scope: str
    created_at: int = 0
    # 最后一次使用沙盒或在页面上传文件
    active_at: int = 0
    # 最后一次成功保存
    saved_at: int = 0
    files: int = 0
    # 文件大小的总和；实际占用（压缩、本会话内去重后）
    logical: int = 0
    physical: int = 0
    # 上次扫描时沙盒里的总大小，包含没有保存的
    seen: int = 0
    # 没有保存的文件：[[路径, 大小, 原因]]，只留前一部分
    skipped: list[list[Any]] = field(default_factory=list)
    skipped_count: int = 0
    # 其中有没有超出容量的
    over: bool = False
    # 最近一次保存或恢复失败的原因，成功后清空
    error: str = ""
    error_at: int = 0
    # 存储费算到什么时候
    metered_at: int = 0

    @property
    def account(self) -> tuple[str, str]:
        return self.platform_id, self.scope


@dataclass
class Sandbox:
    """插件创建或接管的沙盒。写在创建之前，进程中途退出也找得到。"""

    name: str
    umo: str
    state: str
    created_at: int = 0
    # 计费的运行秒数
    seconds: float = 0
    # 创建完成（恢复过文件）后才能反过来保存
    ready: bool = False
    # 最后一次操作
    active_at: int = 0
    # 从什么时候开始因为没保存完而保留
    held_at: int = 0
    # 哪种沙盒，和 AstrBot 配置里的名称相同
    kind: str = "cua"
    # 在它自己的服务里的编号和服务地址；CUA 的编号就是名称
    ref: str = ""
    place: str = ""
    # 创建时里面没有用户的内容，没创建完可以直接删
    fresh: bool = True


@dataclass(frozen=True)
class FileRow:
    path: str
    kind: str
    mode: int
    mtime: int
    ctime: int = 0
    size: int = 0
    target: str = ""
    chunks: bytes = b""

    def digests(self) -> list[bytes]:
        return [self.chunks[i : i + 32] for i in range(0, len(self.chunks), 32)]


_FILE_COLUMNS = "path, kind, mode, mtime, ctime, size, target, chunks"


def _load(cls: type, data: str, **extra: Any) -> Any:
    known = cls.__dataclass_fields__
    values = {k: v for k, v in json.loads(data).items() if k in known}
    return cls(**values, **extra)


def _dump(item: Any, *skip: str) -> str:
    values = {k: v for k, v in vars(item).items() if k not in skip}
    return json.dumps(values, ensure_ascii=False)


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self.workspaces: dict[str, Workspace] = {}
        self.overrides: dict[str, dict[str, Any]] = {}
        self.sandboxes: dict[str, Sandbox] = {}

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("沙盒数据库尚未打开")
        return self._db

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        self._db = await aiosqlite.connect(self.path, isolation_level=None)
        await self.db.execute("PRAGMA journal_mode=WAL")
        # 断电时最多丢最后几次提交，不会损坏；保存大量小文件时快很多
        await self.db.execute("PRAGMA synchronous=NORMAL")
        await self.db.execute("PRAGMA busy_timeout=15000")
        await self.db.executescript(_TABLES)
        for umo, pid, scope, data in await self.rows("SELECT * FROM workspaces"):
            self.workspaces[umo] = _load(
                Workspace, data, umo=umo, platform_id=pid, scope=scope
            )
        for umo, data in await self.rows("SELECT * FROM overrides"):
            self.overrides[umo] = json.loads(data)
        for name, umo, data in await self.rows("SELECT * FROM sandboxes"):
            self.sandboxes[umo] = _load(Sandbox, data, name=name, umo=umo)

    async def close(self) -> None:
        async with self._lock:
            if self._db is not None:
                await self._db.close()
                self._db = None

    async def rows(self, sql: str, args: Iterable[Any] = ()) -> list[tuple]:
        async with self.db.execute(sql, tuple(args)) as cursor:
            return [tuple(row) for row in await cursor.fetchall()]

    async def change(self, task: Callable[[], Awaitable[Any]]) -> Any:
        """在一个事务里执行；调用的任务被取消时也会做完。"""

        async def run() -> Any:
            async with self._lock:
                await self.db.execute("BEGIN IMMEDIATE")
                try:
                    result = await task()
                    await self.db.execute("COMMIT")
                except BaseException:
                    await self.db.execute("ROLLBACK")
                    raise
                return result

        return await asyncio.shield(asyncio.create_task(run()))

    async def execute(self, sql: str, args: Iterable[Any] = ()) -> int:
        async def task() -> int:
            return (await self.db.execute(sql, tuple(args))).rowcount

        return await self.change(task)

    # ---------- 工作区 ----------

    async def save_workspace(self, item: Workspace) -> None:
        self.workspaces[item.umo] = item
        await self.execute(
            "INSERT OR REPLACE INTO workspaces VALUES (?,?,?,?)",
            (
                item.umo,
                item.platform_id,
                item.scope,
                _dump(item, "umo", "platform_id", "scope"),
            ),
        )

    async def drop_workspace(self, umo: str) -> None:
        self.workspaces.pop(umo, None)
        self.overrides.pop(umo, None)

        async def task() -> None:
            await self.db.execute("DELETE FROM workspaces WHERE umo=?", (umo,))
            await self.db.execute("DELETE FROM overrides WHERE umo=?", (umo,))

        await self.change(task)

    async def save_override(self, umo: str, data: dict[str, Any] | None) -> None:
        if data:
            self.overrides[umo] = data
            await self.execute(
                "INSERT OR REPLACE INTO overrides VALUES (?,?)",
                (umo, json.dumps(data)),
            )
        else:
            self.overrides.pop(umo, None)
            await self.execute("DELETE FROM overrides WHERE umo=?", (umo,))

    # ---------- 沙盒 ----------

    async def save_sandbox(self, item: Sandbox) -> None:
        self.sandboxes[item.umo] = item
        await self.execute(
            "INSERT OR REPLACE INTO sandboxes VALUES (?,?,?)",
            (item.name, item.umo, _dump(item, "name", "umo")),
        )

    async def drop_sandbox(self, item: Sandbox) -> None:
        if self.sandboxes.get(item.umo) is item:
            del self.sandboxes[item.umo]
        await self.execute("DELETE FROM sandboxes WHERE name=?", (item.name,))

    # ---------- 文件清单 ----------

    async def files(self, umo: str) -> dict[str, FileRow]:
        rows = await self.rows(f"SELECT {_FILE_COLUMNS} FROM files WHERE umo=?", (umo,))
        return {row[0]: FileRow(*row) for row in rows}

    async def file(self, umo: str, path: str) -> FileRow | None:
        rows = await self.rows(
            f"SELECT {_FILE_COLUMNS} FROM files WHERE umo=? AND path=?", (umo, path)
        )
        return FileRow(*rows[0]) if rows else None

    # ---------- 用量 ----------

    async def add(self, key: str, day: str, value: float) -> float:
        """累加并返回总量。"""

        async def task() -> float:
            await self.db.execute(
                "INSERT INTO counters VALUES (?,?,?)"
                " ON CONFLICT DO UPDATE SET value = value + excluded.value",
                (key, day, value),
            )
            rows = await self.rows("SELECT value FROM counters WHERE key=?", (key,))
            return rows[0][0]

        return await self.change(task)

    async def counters(self) -> list[tuple[str, str, float]]:
        return await self.rows("SELECT key, day, value FROM counters")

    # ---------- 日志 ----------

    async def event(
        self,
        kind: str,
        text: str,
        umo: str = "",
        account: tuple[str, str] = ("", ""),
        level: str = "info",
    ) -> None:
        async def task() -> None:
            cursor = await self.db.execute(
                "INSERT INTO events (at, platform_id, scope, umo, kind, level, text)"
                " VALUES (?,?,?,?,?,?,?)",
                (int(time.time()), *account, umo, kind, level, text[:500]),
            )
            await self.db.execute(
                "DELETE FROM events WHERE id <= ?",
                (int(cursor.lastrowid or 0) - EVENTS_MAX,),
            )

        await self.change(task)

    async def events(
        self,
        account: tuple[str, str] | None,
        errors: bool,
        page: int,
        limit: int = PAGE,
    ) -> tuple[list[dict[str, Any]], int]:
        where, args = ["1=1"], []
        if account:
            where.append("platform_id=? AND scope=?")
            args += account
        if errors:
            where.append("level != 'info'")
        condition = " AND ".join(where)
        total = await self.rows(f"SELECT COUNT(*) FROM events WHERE {condition}", args)
        columns = ("id", "at", "platform_id", "scope", "umo", "kind", "level", "text")
        rows = await self.rows(
            f"SELECT {', '.join(columns)} FROM events WHERE {condition}"
            " ORDER BY id DESC LIMIT ? OFFSET ?",
            (*args, limit, (page - 1) * limit),
        )
        return [dict(zip(columns, row, strict=True)) for row in rows], total[0][0]
