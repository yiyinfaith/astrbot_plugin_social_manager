"""本地存储池：所有会话共用一个目录，相同的内容只存一份。"""

from __future__ import annotations

import asyncio
import os
import shutil
import uuid
from pathlib import Path

from ..options import MIB, size_text
from .base import Missing, StorageError

# 给系统和 AstrBot 留的空间，低于它时不再写入
RESERVE = 512 * MIB


class LocalBackend:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, name: str) -> Path:
        return self.root / name[:2] / name

    async def put(self, name: str, data: bytes) -> None:
        await asyncio.to_thread(self._put, name, data)

    def _put(self, name: str, data: bytes) -> None:
        path = self._path(name)
        temp = path.with_name(f".{uuid.uuid4().hex}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            free = shutil.disk_usage(path.parent).free
            if free < RESERVE + len(data):
                raise StorageError(f"服务器磁盘只剩 {size_text(free)}，已停止写入")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(temp, flags, 0o600), "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, path)
        except OSError as exc:
            raise StorageError(f"写入本地存储失败：{exc.strerror or exc}") from exc
        finally:
            temp.unlink(missing_ok=True)

    async def get(self, name: str) -> bytes:
        try:
            return await asyncio.to_thread(self._path(name).read_bytes)
        except FileNotFoundError:
            raise Missing("本地存储里缺少文件内容") from None
        except OSError as exc:
            raise StorageError(f"读取本地存储失败：{exc.strerror or exc}") from exc

    async def delete(self, name: str) -> None:
        try:
            await asyncio.to_thread(self._path(name).unlink, missing_ok=True)
        except OSError as exc:
            raise StorageError(f"删除本地文件失败：{exc.strerror or exc}") from exc

    async def close(self) -> None:
        return None
