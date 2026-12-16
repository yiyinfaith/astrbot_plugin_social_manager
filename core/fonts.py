"""聊天截图和资料卡片用的字体。

插件自带的字体缺繁体和生僻字，思源黑体有十几 MB，不放进插件包，用到时在后台下载到
数据目录；还没下载好或下载失败时用自带的字体。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from pathlib import Path

from astrbot.api import logger
from PIL import ImageFont

from .platforms.base import download

ASSETS = Path(__file__).resolve().parent.parent / "assets"
CARD_FONT = ASSETS / "fonts" / "box.ttf"
BOLD_FONT = ASSETS / "fonts" / "DouyinSansBold.otf"
EMOJI_FONT = ASSETS / "fonts" / "NotoColorEmoji.ttf"
# 思源黑体官方仓库的固定版本，两个地址内容相同，依次尝试
SOURCES = (
    "https://cdn.jsdelivr.net/gh/notofonts/noto-cjk@Sans2.004/Sans/SubsetOTF/SC/",
    "https://raw.githubusercontent.com/notofonts/noto-cjk/Sans2.004/Sans/SubsetOTF/SC/",
)
SHA256 = {
    "Regular": "faa6c9df652116dde789d351359f3d7e5d2285a2b2a1f04a2d7244df706d5ea9",
    "Bold": "c6cb5a93abaa9edc8ee7463b7ebb7f42d618d40e6ed2f7a5371c97b0b64767c0",
}
RETRY_SECONDS = 3600
MAX_BYTES = 30 * 1024 * 1024


class Fonts:
    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self._task: asyncio.Task | None = None
        self._retry_at = 0.0

    def path(self, weight: str) -> Path | None:
        paths = (self.dir / f"NotoSansSC-{weight}{ext}" for ext in (".ttf", ".otf"))
        return next((path for path in paths if path.is_file()), None)

    def load(self, size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
        weights = ("Bold", "Regular") if bold else ("Regular", "Bold")
        found = next((p for p in map(self.path, weights) if p), BOLD_FONT)
        return ImageFont.truetype(str(found), size)

    def prepare(self) -> None:
        """缺少字体时在后台下载；可以反复调用，失败后过一小时再试。"""
        if (self._task and not self._task.done()) or time.monotonic() < self._retry_at:
            return
        if missing := [weight for weight in SHA256 if self.path(weight) is None]:
            self._task = asyncio.create_task(self._fetch(missing))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _fetch(self, weights: list[str]) -> None:
        for weight in weights:
            try:
                await self._download(weight)
            except Exception as exc:
                self._retry_at = time.monotonic() + RETRY_SECONDS
                logger.warning("[社交] 下载字体失败，先用插件自带的字体：%s", exc)
                return

    async def _download(self, weight: str) -> None:
        name = f"NotoSansSC-{weight}.otf"
        error: Exception = ValueError("没有可用的下载地址")
        for source in SOURCES:
            try:
                data = await download(source + name, MAX_BYTES)
            except Exception as exc:
                error = exc
                continue
            if hashlib.sha256(data).hexdigest() != SHA256[weight]:
                error = ValueError("文件校验失败")
                continue
            await asyncio.to_thread(self._write, name, data)
            logger.info("[社交] 字体下载完成：%s", name)
            return
        raise error

    def _write(self, name: str, data: bytes) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        temp = self.dir / f"{name}.download"
        temp.write_bytes(data)
        os.replace(temp, self.dir / name)
