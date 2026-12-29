"""内容寻址的块存储：相同内容只存一份，压缩后存放，可选加密，没有文件引用时回收。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import weakref
import zlib
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .database import Database
from .options import CuaError, size_text
from .storage.base import Backend, Missing, StorageError
from .storage.local import LocalBackend
from .storage.s3 import S3Backend, S3Settings
from .vault import Vault

try:
    import zstandard
except ImportError:  # 没装上时改用标准库，已存的 zstd 内容要装回来才能读
    zstandard = None

LOCAL = "local"
READY, DELETING = 0, 1
# 刚写入、还没有被清单引用的块要留一会儿，正在进行的保存马上会用到
GRACE = 3600
MAGIC = b"SMB1"
RAW, ZLIB, ZSTD, SEALED = 0, 1, 2, 0x80
ZSTD_LEVEL = 3
QUERY = 500


def pack(data: bytes) -> tuple[int, bytes]:
    """压缩；省不了多少时原样存，读的时候更快。"""
    if zstandard is not None:
        codec = ZSTD
        small = zstandard.ZstdCompressor(level=ZSTD_LEVEL).compress(data)
    else:
        codec, small = ZLIB, zlib.compress(data, 1)
    if len(small) > len(data) * 0.97:
        return RAW, data
    return codec, small


def unpack(codec: int, data: bytes, limit: int) -> bytes:
    if codec == RAW:
        return data
    if codec == ZLIB:
        return zlib.decompressobj().decompress(data, limit + 1)
    if codec == ZSTD:
        if zstandard is None:
            raise CuaError("缺少 zstandard 依赖，无法读取已保存的文件")
        return zstandard.ZstdDecompressor().decompress(data, max_output_size=limit + 1)
    raise CuaError("文件内容的格式无法识别")


class BlobStore:
    def __init__(self, db: Database, root: Path, vault: Vault) -> None:
        self.db = db
        self.vault = vault
        self.root = Path(root)
        self._backends: dict[str, Backend] = {}
        self._settings: dict[str, S3Settings] = {}
        self.current = LOCAL
        self.budget = 0
        self.physical = 0
        # 搬的时候发现已经丢失的块
        self._broken: set[bytes] = set()
        self._digests: weakref.WeakValueDictionary[bytes, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    async def open(self) -> None:
        self._backends[LOCAL] = LocalBackend(self.root / "blobs")
        for sid, config, current in await self.db.rows(
            "SELECT id, config, current FROM stores"
        ):
            if current:
                self.current = sid
            try:
                self._attach(self._decode(config))
            except (CuaError, ValueError) as exc:
                # 密钥文件丢了时，本地的内容仍然能用
                logger.error("[社交] 存储桶的设置无法读取：%s", exc)
        await self._count()

    async def close(self) -> None:
        for backend in self._backends.values():
            await backend.close()
        self._backends.clear()

    async def _count(self) -> None:
        rows = await self.db.rows("SELECT COALESCE(SUM(stored), 0) FROM blobs")
        self.physical = rows[0][0]

    # ---------- 存储位置 ----------

    def _attach(self, settings: S3Settings) -> None:
        self._settings[settings.id] = settings
        self._backends[settings.id] = S3Backend(settings)

    def _decode(self, config: str) -> S3Settings:
        data = json.loads(config)
        for key in ("access_key", "secret_key"):
            data[key] = self.vault.unseal_text(data[key])
        return S3Settings.read(data)

    def settings(self) -> S3Settings | None:
        """正在用的存储桶；用本地存储时为空。"""
        return self._settings.get(self.current)

    def label(self, sid: str) -> str:
        if sid == LOCAL:
            return "本地"
        found = self._settings.get(sid)
        return found.label if found else "无法读取的存储桶"

    async def use(self, settings: S3Settings | None) -> None:
        """换存储位置。已有的内容留在原处，之后由后台慢慢搬。"""
        sid = LOCAL
        if settings is not None:
            sid = settings.id
            data = {k: getattr(settings, k) for k in S3Settings.__dataclass_fields__}
            for key in ("access_key", "secret_key"):
                data[key] = self.vault.seal_text(data[key])

        async def task() -> None:
            await self.db.db.execute("UPDATE stores SET current=0")
            if settings is not None:
                await self.db.db.execute(
                    "INSERT OR REPLACE INTO stores VALUES (?,?,?,1)",
                    (sid, "s3", json.dumps(data, ensure_ascii=False)),
                )

        await self.db.change(task)
        if settings is not None:
            if old := self._backends.get(sid):
                await old.close()
            self._attach(settings)
        self.current = sid

    async def places(self) -> list[dict[str, Any]]:
        """各个存储位置的占用。"""
        rows = await self.db.rows(
            "SELECT store, COUNT(*), SUM(stored) FROM blobs GROUP BY store"
        )
        found = {sid: (count, size) for sid, count, size in rows}
        found.setdefault(self.current, (0, 0))
        return [
            {
                "id": sid,
                "label": self.label(sid),
                "current": sid == self.current,
                "count": count,
                "size": size,
            }
            for sid, (count, size) in found.items()
        ]

    def _backend(self, sid: str) -> Backend:
        found = self._backends.get(sid)
        if found is None:
            raise StorageError("文件所在的存储桶没有配置或无法读取")
        return found

    # ---------- 存取 ----------

    def _lock(self, digest: bytes) -> asyncio.Lock:
        lock = self._digests.get(digest)
        if lock is None:
            lock = self._digests[digest] = asyncio.Lock()
        return lock

    def _encode(self, digest: bytes, data: bytes, sealed: bool) -> bytes:
        codec, body = pack(data)
        if sealed:
            codec |= SEALED
            body = self.vault.seal(body, digest)
        return MAGIC + bytes([codec]) + body

    def _open(self, digest: bytes, size: int, raw: bytes) -> bytes:
        if raw[:4] != MAGIC or len(raw) < 5:
            raise Missing("已保存的文件内容损坏")
        codec, body = raw[4], raw[5:]
        if codec & SEALED:
            body = self.vault.unseal(body, digest)
        try:
            data = unpack(codec & 0x7F, body, size)
        except CuaError:
            raise
        except Exception:
            raise Missing("已保存的文件内容损坏") from None
        if hashlib.sha256(data).digest() != digest:
            raise Missing("已保存的文件内容损坏")
        return data

    def _place(self, digest: bytes) -> tuple[str, bool]:
        """(文件名, 要不要加密)。"""
        settings = self.settings()
        sealed = bool(settings and settings.encrypt)
        return self.vault.name(digest) if sealed else digest.hex(), sealed

    async def save(self, digest: bytes, data: bytes) -> None:
        """保存一块内容；digest 必须是 data 的 SHA-256。已经有的只更新时间。"""
        async with self._lock(digest):
            now = int(time.time())
            if await self.db.execute(
                "UPDATE blobs SET touched=? WHERE digest=? AND state=?",
                (now, digest, READY),
            ):
                return
            name, sealed = self._place(digest)
            raw = await asyncio.to_thread(self._encode, digest, data, sealed)
            if self.budget and self.physical + len(raw) > self.budget:
                raise StorageError(
                    f"全部会话的文件已占用 {size_text(self.physical)}，"
                    f"达到总容量 {size_text(self.budget)}"
                )
            # 先占住额度：同时保存的几块不能一起越过上限
            self.physical += len(raw)
            sid = self.current
            try:
                await self._backend(sid).put(name, raw)
                old = await self.db.rows(
                    "SELECT stored FROM blobs WHERE digest=?", (digest,)
                )
                await self.db.execute(
                    "INSERT OR REPLACE INTO blobs VALUES (?,?,?,?,0,?,?,?)",
                    (digest, name, len(data), len(raw), sid, READY, now),
                )
                self.physical -= old[0][0] if old else 0
            except BaseException:
                self.physical -= len(raw)
                raise

    async def load(self, digest: bytes) -> bytes:
        async with self._lock(digest):
            rows = await self.db.rows(
                "SELECT name, size, store FROM blobs WHERE digest=? AND state=?",
                (digest, READY),
            )
            if not rows:
                raise Missing("缺少已保存的文件内容")
            name, size, sid = rows[0]
            raw = await self._backend(sid).get(name)
        return await asyncio.to_thread(self._open, digest, size, raw)

    async def stored(self, digests: set[bytes]) -> dict[bytes, int]:
        """这些块各占多少空间；没有的不返回。"""
        return await self._look(digests, "stored")

    async def known(self, digests: set[bytes]) -> dict[bytes, int]:
        """这些块的原始大小；没有的不返回。"""
        return await self._look(digests, "size")

    async def sizes(self, digests: set[bytes]) -> dict[bytes, int]:
        """这些块的原始大小；缺一个都不行。"""
        found = await self.known(digests)
        if len(found) != len(digests):
            raise Missing("缺少已保存的文件内容")
        return found

    async def _look(self, digests: set[bytes], column: str) -> dict[bytes, int]:
        found: dict[bytes, int] = {}
        items = list(digests)
        for start in range(0, len(items), QUERY):
            part = items[start : start + QUERY]
            marks = ",".join("?" * len(part))
            found.update(
                await self.db.rows(
                    f"SELECT digest, {column} FROM blobs WHERE state={READY}"
                    f" AND digest IN ({marks})",
                    part,
                )
            )
        return found

    # ---------- 后台维护 ----------

    async def collect(self, limit: int = 500) -> int:
        """删除没有文件引用的块，返回删了几块。"""
        cutoff = int(time.time()) - GRACE
        rows = await self.db.rows(
            "SELECT digest, name, stored, store FROM blobs"
            " WHERE refs=0 AND (touched < ? OR state=?) LIMIT ?",
            (cutoff, DELETING, limit),
        )
        count = 0
        for digest, name, stored, sid in rows:
            async with self._lock(digest):
                # 标记后再删内容：中途退出时不会留下「有记录、没内容」的块
                if not await self.db.execute(
                    "UPDATE blobs SET state=? WHERE digest=? AND refs=0"
                    " AND (touched < ? OR state=?)",
                    (DELETING, digest, cutoff, DELETING),
                ):
                    continue
                await self._backend(sid).delete(name)
                await self.db.execute(
                    "DELETE FROM blobs WHERE digest=? AND state=?", (digest, DELETING)
                )
                self.physical -= stored
                count += 1
        return count

    async def migrate(self, limit: int = 50) -> int:
        """把留在旧位置的块搬到当前位置，返回搬了几块。

        已经丢失的块跳过，不能让它们挡住后面的；旧的位置读不了时，先搬其他位置的。
        """
        places = [x for x in self._backends if x != self.current]
        marks = ",".join("?" * len(places))
        found = await self.db.rows(
            "SELECT digest, stored, name, store FROM blobs"
            f" WHERE store IN ({marks}) AND state=? AND refs > 0 LIMIT ?",
            (*places, READY, limit + len(self._broken)),
        )
        rows = [x for x in found if x[0] not in self._broken][:limit]
        for digest, stored, name, sid in rows:
            try:
                data = await self.load(digest)
            except Missing:
                self._broken.add(digest)
                logger.warning("[社交] 有一块文件内容已经丢失，搬不到新的存储位置")
                continue
            async with self._lock(digest):
                target = self.current
                fresh, sealed = self._place(digest)
                raw = await asyncio.to_thread(self._encode, digest, data, sealed)
                await self._backend(target).put(fresh, raw)
                await self.db.execute(
                    "UPDATE blobs SET name=?, stored=?, store=? WHERE digest=?",
                    (fresh, len(raw), target, digest),
                )
                self.physical += len(raw) - stored
                await self._backend(sid).delete(name)
        if not rows:
            await self._drop_unused()
        return len(rows)

    async def _drop_unused(self) -> None:
        """旧存储桶里已经没有内容时，连同它的密钥一起删掉。"""
        await self.db.execute(
            "DELETE FROM stores WHERE current=0"
            " AND id NOT IN (SELECT DISTINCT store FROM blobs)"
        )
        kept = {row[0] for row in await self.db.rows("SELECT id FROM stores")}
        for sid in [x for x in self._settings if x not in kept]:
            del self._settings[sid]
            await self._backends.pop(sid).close()
