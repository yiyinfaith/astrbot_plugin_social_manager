"""没有 python3 的沙盒（Android 和 Windows）：补上 AstrBot 的读文件工具。"""

from __future__ import annotations

import ast
import base64
import importlib
import json
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ..options import CuaError, size_text
from .base import need

# AstrBot 的读文件工具会把整个文件读进来
READ_MAX = 100 * 1024 * 1024
BUILDERS = (
    "_build_probe_script",
    "_build_image_read_script",
    "_build_text_read_script",
)


@asynccontextmanager
async def scratch() -> AsyncIterator[Path]:
    """临时目录，用完删掉。"""
    folder = Path(tempfile.mkdtemp(prefix="social-"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


class FilePython:
    """代替官方的 Python 组件。

    AstrBot 读文件用的是三段固定的 Python 脚本。这里认出它们，把文件取回来由插件读；
    其他代码仍然交给官方组件，它会说明沙盒里没有 python3。
    """

    def __init__(self, package: str, channel: Any, original: Any) -> None:
        self._scripts = importlib.import_module(f"{package}.file_read_utils")
        need(self._scripts, "AstrBot 的读文件工具", BUILDERS)
        self._channel = channel
        self._original = original

    async def exec(
        self,
        code: str,
        kernel_id: str | None = None,
        timeout: int = 30,
        silent: bool = False,
    ) -> dict[str, Any]:
        if (request := self._parse(code)) is None:
            return await self._original.exec(code, kernel_id, timeout, silent)
        try:
            text, error = json.dumps(await self._read(*request)), ""
        except (CuaError, OSError, UnicodeDecodeError) as exc:
            text, error = "", str(exc)
        return {
            "success": not error,
            "data": {"output": {"text": text, "images": []}, "error": error},
            "output": text,
            "error": error,
        }

    def _parse(self, code: str) -> tuple[Any, ...] | None:
        """(路径, 编码, 开始的行, 行数)；重新生成一遍完全相同，才算是 AstrBot 的脚本。"""
        found = re.search(r"^path = Path\((.+)\)$", code, re.M)
        if not found:
            return None
        try:
            path = ast.literal_eval(found[1])
            if code == self._scripts._build_probe_script(path):
                return path, None, 0, self._scripts._FILE_SNIFF_BYTES
            if code == self._scripts._build_image_read_script(path):
                return path, None, 0, None
            start = re.search(r"^start = (\d+)$", code, re.M)
            limit = re.search(r"^limit = (None|\d+)$", code, re.M)
            encoding = re.search(r'"r", encoding=(\'[\w-]+\')', code)
            if not (start and limit and encoding):
                return None
            asked = {
                "encoding": ast.literal_eval(encoding[1]),
                "offset": int(start[1]),
                "limit": ast.literal_eval(limit[1]),
            }
            if code != self._scripts._build_text_read_script(path, **asked):
                return None
        except (AttributeError, SyntaxError, TypeError, ValueError):
            return None
        return path, asked["encoding"], asked["offset"], asked["limit"]

    async def _read(
        self, path: str, encoding: str | None, start: int, limit: int | None
    ) -> dict[str, Any]:
        size = await self._channel.size(path)
        if size > READ_MAX:
            raise CuaError(f"文件太大（{size_text(size)}），请用命令分段读取")
        async with scratch() as folder:
            await self._channel.get(path, local := folder / "file")
            if encoding is None:
                data = local.read_bytes()
                shown = base64.b64encode(data[:limit]).decode()
                # 前一个是探测类型用的，后一个是读图片用的
                return {"size_bytes": len(data), "sample_b64": shown, "base64": shown}
            with local.open(encoding=encoding, newline="") as file:
                lines = file.readlines()
            end = None if limit is None else start + limit
            return {"content": "".join(lines[start:end])}
