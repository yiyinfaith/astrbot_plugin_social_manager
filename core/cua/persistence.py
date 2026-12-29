"""把沙盒主目录里的文件增量保存到存储池，以及在新沙盒里恢复。

沙盒里的内容由群友和大模型控制，返回的路径、大小和内容都不能直接相信。
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .blobs import READY, BlobStore
from .database import Database, FileRow, Workspace
from .guest import Channel, Guest
from .options import CHUNK, MIB, CuaError, size_text
from .storage.base import Missing

FILES_MAX = 200_000
PATH_MAX = 4096
# 一次从沙盒里取多少内容
BATCH_BYTES, BATCH_FILES = 64 * MIB, 4000
# 同时读写几块；每块最多 4 MiB
PARALLEL = 4
INDEX_MAX = 256 * MIB
SKIPPED_KEEP = 100
TOO_BIG, UNREADABLE, BAD_NAME = "超出容量", "无法读取", "文件名无法识别"


def clean_path(value: Any) -> str:
    """检查相对路径；不合法时返回空。"""
    if not isinstance(value, str) or not value or len(value) > PATH_MAX:
        return ""
    if "\0" in value or any(x in ("", ".", "..") for x in value.split("/")):
        return ""
    try:
        value.encode()
    except UnicodeEncodeError:
        return ""
    return value


def _whole(value: Any, high: int = 2**62) -> int:
    if type(value) is not int or not 0 <= value <= high:
        raise CuaError("沙盒返回的文件信息格式错误")
    return value


@dataclass
class Entry:
    """沙盒里现在有的一项。"""

    path: str
    kind: str
    mode: int
    mtime: int
    ctime: int
    size: int
    target: str


@dataclass
class Saved:
    """一次保存的结果。"""

    changed: int = 0
    received: int = 0
    skipped: list[list[Any]] = field(default_factory=list)
    over: bool = False


def _read_index(path: Path) -> str:
    """解压沙盒给的文件，限制大小，防止压缩炸弹。"""
    data = bytearray()
    with gzip.open(path, "rb") as file:
        # 一次读完会先申请上限那么大的内存
        while part := file.read(MIB):
            data += part
            if len(data) > INDEX_MAX:
                raise CuaError("沙盒里的文件太多")
    return data.decode("ascii")


def _parse_scan(path: Path) -> tuple[list[Entry], list[list[Any]]]:
    entries, bad = [], []
    for line in _read_index(path).splitlines():
        row = json.loads(line)
        if not isinstance(row, list) or len(row) != 7:
            raise CuaError("沙盒返回的文件信息格式错误")
        name, kind, mode, mtime, ctime, size, target = row
        size = _whole(size)
        found, link = clean_path(name), target if isinstance(target, str) else ""
        try:
            link.encode()
        except UnicodeEncodeError:
            found = ""
        if not found or kind not in ("f", "d", "l") or "\0" in link:
            shown = str(name).encode(errors="replace").decode()[:200]
            bad.append([shown, size, BAD_NAME])
            continue
        # 1970 年以前的时间按 0 算
        times = [_whole(max(x, 0) if type(x) is int else x) for x in (mtime, ctime)]
        entries.append(Entry(found, kind, _whole(mode, 0o7777), *times, size, link))
    return entries, bad


def _split(items: Iterable[tuple[str, int]]) -> Iterable[list[list[Any]]]:
    """按大小分批：[[路径, 从第几块开始, 几块]]。"""
    batch: list[list[Any]] = []
    room = BATCH_BYTES // CHUNK
    left = room * CHUNK
    for path, size in items:
        first, count = 0, max(1, -(-size // CHUNK))
        while count:
            take = min(count, max(1, left // CHUNK))
            batch.append([path, first, take])
            left -= min(take * CHUNK, max(size - first * CHUNK, 0))
            first, count = first + take, count - take
            if left < CHUNK or len(batch) >= BATCH_FILES:
                yield batch
                batch, left = [], room * CHUNK
    if batch:
        yield batch


async def _parallel(tasks: Sequence[Any]) -> None:
    """限制同时进行的个数；有一个失败时其余的取消并等它们收尾。"""
    gate = asyncio.Semaphore(PARALLEL)

    async def run(task: Any) -> None:
        async with gate:
            await task()

    async with asyncio.TaskGroup() as group:
        for task in tasks:
            group.create_task(run(task))


async def parallel(tasks: Sequence[Any]) -> None:
    try:
        await _parallel(tasks)
    except* CuaError as group:
        found: BaseException = group
        while isinstance(found, BaseExceptionGroup):
            found = found.exceptions[0]
        raise found from None


class Persistence:
    def __init__(self, db: Database, blobs: BlobStore, temp: Path) -> None:
        self.db = db
        self.blobs = blobs
        self.temp = Path(temp)
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, umo: str) -> asyncio.Lock:
        """同一个工作区同时只能有一个保存、恢复或修改。"""
        return self._locks.setdefault(umo, asyncio.Lock())

    # ---------- 保存 ----------

    async def save(
        self,
        workspace: Workspace,
        channel: Channel,
        exclude: list[str],
        quota: int,
        final: bool = False,
    ) -> Saved:
        """增量保存；全部内容都存好后才一次性换成新的清单，失败时旧的清单不变。"""
        async with self.lock(workspace.umo):
            async with channel.guest(self.temp) as guest:
                if final:
                    await channel.settle()
                    await guest.call("quiesce", wait=5)
                return await self._save(workspace, guest, exclude, quota)

    async def _save(
        self, workspace: Workspace, guest: Guest, exclude: list[str], quota: int
    ) -> Saved:
        channel, system = guest.channel, guest.channel.system
        info = await guest.call(
            "scan",
            root=channel.root,
            everything=channel.everything,
            age=None if channel.born is None else int(time.time() - channel.born) + 1,
            exclude=[*exclude, *system.excludes],
            only=system.only,
            limit=FILES_MAX,
            out=guest.path("scan"),
        )
        root = str(info.get("root") or "")
        entries, skipped = await asyncio.to_thread(
            _parse_scan, await guest.fetch("scan")
        )
        closed = []
        for row in info.get("errors") or []:
            name = str(row[0]).encode(errors="replace").decode()
            closed.append(f"{name}/" if name else "")
            skipped.append([name[:200], 0, UNREADABLE])
        old = await self.db.files(workspace.umo)
        result = Saved()
        chosen = self._choose(entries, old, quota, skipped)
        result.over = any(x[2] == TOO_BIG for x in skipped)

        rows: dict[str, FileRow] = {}
        fetch: list[Entry] = []
        for entry in chosen:
            row = FileRow(
                entry.path,
                entry.kind,
                entry.mode,
                entry.mtime,
                entry.ctime,
                0,
                entry.target,
            )
            known = old.get(entry.path)
            if known and known.kind == entry.kind and not system.modes:
                # 这里看不到真正的权限，换回别的系统时还要用
                row = replace(row, mode=known.mode)
                entry.mode = known.mode
            if entry.kind != "f":
                rows[entry.path] = row
            elif known and self._same(known, entry):
                rows[entry.path] = replace(row, size=known.size, chunks=known.chunks)
            else:
                fetch.append(entry)
        # 只告诉沙盒它自己存过的内容，不然可以借此试探或读到别的会话的文件
        mine = await self.blobs.known({x for r in old.values() for x in r.digests()})
        # 读到一半变了的文件再读一次；还在变的以第二次读到的为准
        for attempt in range(2):
            if not fetch:
                break
            got, failed = await self._fetch(
                guest, root, fetch, mine, attempt > 0, result
            )
            rows.update(got)
            fetch = [x for x in fetch if x.path not in got and x.path not in failed]
            for path, reason in failed.items():
                skipped.append([path, 0, reason])
                # 读不出来时保留上次存的
                if path in old:
                    rows[path] = old[path]
        # 读不了的目录里的，和这种系统放不进去的，上次存的都留着
        refused = system.refused(old.values())
        for path, row in old.items():
            if path not in rows and (path in refused or path.startswith(tuple(closed))):
                rows[path] = row
        if self._fit(rows, old, quota, skipped):
            result.over = True
        result.changed = sum(1 for x in rows.values() if x != old.get(x.path))
        result.changed += len(old.keys() - rows.keys())
        result.skipped = skipped
        await self._commit(workspace, old, rows)
        workspace.seen = sum(x.size for x in entries)
        workspace.skipped = skipped[:SKIPPED_KEEP]
        workspace.skipped_count = len(skipped)
        workspace.over = result.over
        workspace.saved_at = int(time.time())
        workspace.error, workspace.error_at = "", 0
        await self.db.save_workspace(workspace)
        return result

    @staticmethod
    def _same(row: FileRow, entry: Entry) -> bool:
        """ctime 为 0 表示还不知道它在这个沙盒里的状态时间，只能比较大小和修改时间。"""
        return (
            row.kind == "f"
            and row.size == entry.size
            and row.mtime == entry.mtime
            and row.ctime in (0, entry.ctime)
        )

    @staticmethod
    def _choose(
        entries: list[Entry],
        old: dict[str, FileRow],
        quota: int,
        skipped: list[list[Any]],
    ) -> list[Entry]:
        """放不下时先保住以前存过的，再从小到大；其余的记进 skipped。"""
        files = [x for x in entries if x.kind == "f"]
        if sum(x.size for x in files) <= quota:
            return entries
        left, dropped = quota, set()
        for entry in sorted(files, key=lambda x: (x.path not in old, x.size)):
            if entry.size <= left:
                left -= entry.size
            else:
                dropped.add(entry.path)
                skipped.append([entry.path, entry.size, TOO_BIG])
        return [x for x in entries if x.path not in dropped]

    @staticmethod
    def _fit(
        rows: dict[str, FileRow],
        old: dict[str, FileRow],
        quota: int,
        skipped: list[list[Any]],
    ) -> bool:
        """最后按实际取到的大小核对容量，返回有没有放不下的。

        扫描之后文件可能又变大了。放不下的如果以前存过，还放得下时留着以前的那份。
        """
        left = quota - sum(x.size for x in rows.values())
        over = left < 0
        if over:
            fresh = [x for x in rows.values() if x.size and x != old.get(x.path)]
            for row in sorted(fresh, key=lambda x: -x.size):
                if left >= 0:
                    break
                del rows[row.path]
                left += row.size
                skipped.append([row.path, row.size, TOO_BIG])
        for path in [x[0] for x in skipped if x[2] == TOO_BIG]:
            row = old.get(path)
            if row and row.kind == "f" and path not in rows and row.size <= left:
                rows[path] = row
                left -= row.size
        return over

    async def _fetch(
        self,
        guest: Guest,
        root: str,
        entries: list[Entry],
        mine: dict[bytes, int],
        accept: bool,
        result: Saved,
    ) -> tuple[dict[str, FileRow], dict[str, str]]:
        """取回这些文件的内容并存好，返回 (新的清单行, 读不出来的)。"""
        by_path = {x.path: x for x in entries}
        parts: dict[str, dict[int, tuple[bytes, int]]] = {x: {} for x in by_path}
        stats: dict[str, set[tuple[int, int, int]]] = {x: set() for x in by_path}
        failed: dict[str, str] = {}
        # 这次刚存的也不用再传
        known = dict(mine)
        for batch in _split((x.path, x.size) for x in entries):
            await guest.send("known", "\n".join(x.hex() for x in known))
            await guest.call(
                "pack",
                root=root,
                chunk=CHUNK,
                items=batch,
                known=guest.path("known"),
                out=guest.path("pack"),
                index=guest.path("index"),
            )
            index_path = await guest.fetch("index")
            index = json.loads(await asyncio.to_thread(_read_index, index_path))
            data = await guest.fetch("pack")
            try:
                fresh = await self._store_pack(data, index["blobs"])
            finally:
                data.unlink(missing_ok=True)
            result.received += sum(fresh.values())
            known |= fresh
            asked = {(path, first): count for path, first, count in batch}
            for row in index["files"]:
                path, first = row.get("path"), row.get("first")
                count = asked.pop((path, first), 0)
                if not count or len(row["chunks"]) > count:
                    raise CuaError("沙盒返回的文件信息格式错误")
                if "error" in row:
                    failed[path] = UNREADABLE
                    continue
                stats[path].add(tuple(_whole(x) for x in row["stat"]))
                for number, (digest, length) in enumerate(row["chunks"], first):
                    key = bytes.fromhex(digest)
                    # 说「已经存过」的，必须真的是这个会话存过的，大小也要一致
                    if key not in known or known[key] != length:
                        raise CuaError("沙盒返回的文件内容不完整")
                    parts[path][number] = (key, length)
        rows = {}
        for path, entry in by_path.items():
            if path in failed:
                continue
            chunks = [parts[path][i] for i in sorted(parts[path])]
            size = sum(length for _, length in chunks)
            steady = len(stats[path]) == 1 and next(iter(stats[path]))[0] == size
            if not steady and not accept:
                continue
            _, mtime, ctime = min(stats[path])
            rows[path] = FileRow(
                path,
                "f",
                entry.mode,
                mtime,
                ctime,
                size,
                "",
                b"".join(x for x, _ in chunks),
            )
        return rows, failed

    async def _store_pack(self, data: Path, blobs: Any) -> dict[bytes, int]:
        """核对并保存包里的每一块，返回 {摘要: 大小}。"""
        total = data.stat().st_size
        found: dict[bytes, int] = {}

        def read(offset: int, length: int) -> bytes:
            with data.open("rb") as file:
                file.seek(offset)
                return file.read(length)

        async def store(digest: bytes, offset: int, length: int) -> None:
            content = await asyncio.to_thread(read, offset, length)
            real = await asyncio.to_thread(lambda: hashlib.sha256(content).digest())
            if real != digest:
                raise CuaError("文件在传输时损坏，稍后会重试")
            await self.blobs.save(digest, content)
            found[digest] = length

        tasks = []
        for digest, offset, length in blobs:
            key = bytes.fromhex(digest)
            offset, length = _whole(offset), _whole(length, CHUNK)
            if len(key) != 32 or offset + length > total:
                raise CuaError("沙盒返回的文件内容不完整")
            tasks.append(lambda k=key, o=offset, n=length: store(k, o, n))
        await parallel(tasks)
        return found

    async def _commit(
        self, workspace: Workspace, old: dict[str, FileRow], new: dict[str, FileRow]
    ) -> None:
        """在一个事务里换清单、改引用数。"""
        umo = workspace.umo
        gone = [x for x in old if x not in new]
        fresh = [x for x in new.values() if x != old.get(x.path)]
        delta: Counter[bytes] = Counter()
        for path in [*gone, *(x.path for x in fresh if x.path in old)]:
            delta.subtract(old[path].digests())
        for row in fresh:
            delta.update(row.digests())

        async def task() -> None:
            await self.db.db.executemany(
                "DELETE FROM files WHERE umo=? AND path=?", [(umo, x) for x in gone]
            )
            await self.db.db.executemany(
                "INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?)",
                [(umo, *vars(x).values()) for x in fresh],
            )
            # 先加后减，免得中途出现负数
            for digest, change in sorted(delta.items(), key=lambda x: -x[1]):
                if not change:
                    continue
                cursor = await self.db.db.execute(
                    f"UPDATE blobs SET refs = refs + ? WHERE digest=? AND state={READY}",
                    (change, digest),
                )
                if cursor.rowcount != 1:
                    raise CuaError("有文件内容没有存好，稍后会重试")

        if gone or fresh:
            await self.db.change(task)
        used = {x for row in new.values() for x in row.digests()}
        stored = await self.blobs.stored(used)
        workspace.files = sum(1 for x in new.values() if x.kind == "f")
        workspace.logical = sum(x.size for x in new.values())
        workspace.physical = sum(stored.values())

    # ---------- 恢复 ----------

    async def restore(
        self,
        workspace: Workspace,
        channel: Channel,
        keep: bool = False,
        skip_broken: bool = False,
    ) -> list[str]:
        """把保存的文件写进沙盒，返回因为内容损坏而跳过的文件。

        keep 为真时不覆盖沙盒里已有的文件，用于接管正在使用的沙盒。
        """
        async with self.lock(workspace.umo):
            rows = await self.db.files(workspace.umo)
            if not rows:
                return []
            refused = channel.system.refused(rows.values())
            rows = {k: v for k, v in rows.items() if k not in refused}
            async with channel.guest(self.temp) as guest:
                if keep:
                    await guest.call(
                        "scan",
                        root=guest.channel.root,
                        everything=guest.channel.everything,
                        exclude=[],
                        limit=FILES_MAX,
                        out=guest.path("scan"),
                    )
                    entries, _ = await asyncio.to_thread(
                        _parse_scan, await guest.fetch("scan")
                    )
                    cased = channel.system.cased
                    kinds = {
                        x.path if cased else x.path.casefold(): x.kind for x in entries
                    }
                    for name in list(rows):
                        path = name if cased else name.casefold()
                        above = [
                            path[:i] for i, letter in enumerate(path) if letter == "/"
                        ]
                        # 上级现在是文件或链接的，写回去会把它换掉
                        if path in kinds or any(
                            kinds.get(x, "d") != "d" for x in above
                        ):
                            del rows[name]
                return await self._restore(workspace.umo, guest, rows, skip_broken)

    async def _restore(
        self, umo: str, guest: Guest, rows: dict[str, FileRow], skip_broken: bool
    ) -> list[str]:
        broken: list[str] = []
        if skip_broken:
            broken = await self._broken(rows)
            rows = {k: v for k, v in rows.items() if k not in broken}
        # 目录在前，文件在后
        order = sorted(rows.values(), key=lambda x: (x.kind != "d", x.path))
        sizes = await self.blobs.sizes({x for row in order for x in row.digests()})
        batch: list[list[Any]] = []
        wanted: list[tuple[bytes, int, int]] = []
        size = 0

        async def flush() -> None:
            nonlocal batch, wanted, size
            if batch:
                await self._send(guest, batch, wanted)
            batch, wanted, size = [], [], 0

        for row in order:
            digests, parts, first = row.digests(), [], 0
            head = [row.path, row.kind, row.mode, row.mtime, row.target, row.size]
            for digest in digests:
                length = sizes[digest]
                if size + length > BATCH_BYTES and (batch or parts):
                    if parts:
                        batch.append([*head, parts, False])
                        parts = []
                    await flush()
                parts.append([first, size, length])
                wanted.append((digest, size, length))
                size += length
                first += length
            batch.append([*head, parts, True])
            if len(batch) >= BATCH_FILES:
                await flush()
        await flush()
        dirs = [[x.path, x.mode, x.mtime] for x in order if x.kind == "d"]
        files = [x.path for x in order if x.kind == "f"]
        await guest.send("index", {"dirs": dirs, "paths": files})
        await guest.call(
            "seal",
            root=guest.channel.root,
            index=guest.path("index"),
            out=guest.path("states"),
        )
        text = await asyncio.to_thread(_read_index, await guest.fetch("states"))
        # 记下写回后的状态时间，之后才能认出「内容变了但时间没变」的文件
        states = [
            (_whole(ctime), umo, path)
            for path, ctime in json.loads(text)
            if path in rows
        ]

        async def task() -> None:
            await self.db.db.execute("UPDATE files SET ctime=0 WHERE umo=?", (umo,))
            await self.db.db.executemany(
                "UPDATE files SET ctime=? WHERE umo=? AND path=?", states
            )

        await self.db.change(task)
        return broken

    async def _broken(self, rows: dict[str, FileRow]) -> list[str]:
        """内容丢失或损坏的文件；连不上存储桶时直接报错，不能当成损坏。"""
        bad: set[bytes] = set()

        async def check(digest: bytes) -> None:
            try:
                await self.blobs.load(digest)
            except Missing:
                bad.add(digest)

        every = {x for row in rows.values() for x in row.digests()}
        await parallel([lambda d=digest: check(d) for digest in every])
        return [path for path, row in rows.items() if not bad.isdisjoint(row.digests())]

    async def _send(
        self,
        guest: Guest,
        batch: list[list[Any]],
        wanted: list[tuple[bytes, int, int]],
    ) -> None:
        remote = ""
        if wanted:
            local = guest.temp / "data"
            await asyncio.to_thread(local.write_bytes, b"")

            def write(offset: int, content: bytes) -> None:
                with local.open("r+b") as file:
                    file.seek(offset)
                    file.write(content)

            async def load(digest: bytes, offset: int, length: int) -> None:
                content = await self.blobs.load(digest)
                if len(content) != length:
                    raise Missing("已保存的文件内容损坏")
                await asyncio.to_thread(write, offset, content)

            await parallel([lambda d=d, o=o, n=n: load(d, o, n) for d, o, n in wanted])
            remote = await guest.push("data")
        await guest.send("index", batch)
        await guest.call(
            "unpack",
            root=guest.channel.root,
            index=guest.path("index"),
            data=remote,
        )
        if remote:
            await guest.discard("data")

    # ---------- 页面上的文件操作 ----------

    async def listing(self, umo: str, folder: str) -> list[dict[str, Any]]:
        """一个目录里已保存的内容，目录在前。"""
        prefix = f"{folder}/" if folder else ""
        found: dict[str, dict[str, Any]] = {}
        for row in (await self.db.files(umo)).values():
            if not row.path.startswith(prefix):
                continue
            name, _, rest = row.path[len(prefix) :].partition("/")
            item = found.setdefault(
                name, {"name": name, "kind": "d", "size": 0, "files": 0, "mtime": 0}
            )
            mtime = row.mtime // 10**9
            if rest:
                item["size"] += row.size
                item["files"] += row.kind == "f"
                item["mtime"] = max(item["mtime"], mtime)
            elif row.kind != "d":
                item.update(kind=row.kind, size=row.size, mtime=mtime)
                item["target"] = row.target
            else:
                item["mtime"] = max(item["mtime"], mtime)
        return sorted(found.values(), key=lambda x: (x["kind"] != "d", x["name"]))

    async def export(self, umo: str, path: str, target: Path) -> FileRow:
        """把一个已保存的文件写到 target。"""
        async with self.lock(umo):
            row = await self.db.file(umo, path)
            if row is None or row.kind != "f":
                raise CuaError("文件不存在，可能已经被删除，请刷新")
            with target.open("wb") as file:
                for digest in row.digests():
                    content = await self.blobs.load(digest)
                    await asyncio.to_thread(file.write, content)
        return row

    async def add(
        self, workspace: Workspace, path: str, source: Path, quota: int
    ) -> None:
        """往工作区里放一个文件；沙盒没有运行时用。"""
        umo, size = workspace.umo, source.stat().st_size
        async with self.lock(umo):
            old = await self.db.files(umo)
            folders = path.split("/")
            for index in range(1, len(folders)):
                found = old.get("/".join(folders[:index]))
                if found and found.kind != "d":
                    raise CuaError(f"「{found.path}」不是文件夹")
            now = old.get(path)
            if now and now.kind == "d":
                raise CuaError("已经有同名的文件夹")
            total = workspace.logical - (now.size if now else 0) + size
            if total > quota:
                raise CuaError(
                    f"放不下：需要 {size_text(total)}，容量是 {size_text(quota)}"
                )
            digests = []
            with source.open("rb") as file:
                while content := await asyncio.to_thread(file.read, CHUNK):
                    digest = hashlib.sha256(content).digest()
                    await self.blobs.save(digest, content)
                    digests.append(digest)
            row = FileRow(
                path, "f", 0o644, time.time_ns(), 0, size, "", b"".join(digests)
            )
            await self._commit(workspace, old, {**old, path: row})
            await self.db.save_workspace(workspace)

    async def clear(self, workspace: Workspace) -> None:
        """清空已保存的文件；内容块没有别的会话引用时由后台回收。"""
        async with self.lock(workspace.umo):
            await self._commit(workspace, await self.db.files(workspace.umo), {})
            workspace.seen = 0
            workspace.skipped, workspace.skipped_count = [], 0
            workspace.over, workspace.error, workspace.error_at = False, "", 0
            await self.db.save_workspace(workspace)
