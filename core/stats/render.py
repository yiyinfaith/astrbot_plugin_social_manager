"""把统计卡片和分析报告画成图片：HTML 在本地拼好，交给 AstrBot 的文转图服务。"""

from __future__ import annotations

import asyncio
import base64
import html
import time
from collections.abc import Awaitable, Callable
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from astrbot.api import logger
from PIL import Image, ImageOps

from ..platforms.base import OpError

if TYPE_CHECKING:
    from ..platforms.base import BaseOps, Ctx

TIMEOUT = 150
# 每次重试之前等多久；None 表示不再重试
RETRY_SECONDS = (2, 6, None)
# 文转图服务支持的清晰度和对应的倍数，从高到低
LEVELS = (("ultra", 1.8), ("high", 1.3), ("normal", 1))
# 聊天软件显示不了太大的图，超过就降一档重画
MAX_SIDE = 16_000
MAX_BYTES = 10 * 1024 * 1024
# 模板里带上这个标识，宿主就不会再塞入用不到的代码高亮脚本
TEMPLATE = "<!-- astrbot-t2i-shiki-runtime -->{{ html | safe }}"

AVATAR_SECONDS = 6 * 3600
AVATAR_RETRY = 600
AVATAR_KEEP = 1000
AVATAR_TIMEOUT = 10
_COLORS = ("#5b8def", "#3aa99f", "#d9843b", "#a56bd6", "#d6607a", "#5a9e4b", "#4a8fb8")


class RenderError(OpError):
    """图片没能生成。"""


def _inspect(data: bytes) -> tuple[int, int]:
    try:
        with Image.open(BytesIO(data)) as image:
            return image.size
    except Exception as exc:
        raise RenderError("文转图服务返回的不是图片") from exc


def _trim(data: bytes, width: int) -> bytes:
    """旧版文转图服务的页面最窄 1280，两侧会多出空边；内容在正中，裁掉两侧。"""
    with Image.open(BytesIO(data)) as image:
        if image.width <= width + 2:
            return data
        left = (image.width - width) // 2
        output = BytesIO()
        cropped = image.crop((left, 0, left + width, image.height))
        cropped.save(output, image.format, quality=90)
    return output.getvalue()


class Renderer:
    def __init__(self, html_render: Callable[..., Awaitable[str]]) -> None:
        self._html_render = html_render

    async def image(self, page: str, width: int, best: str = "ultra") -> bytes:
        """画一张宽 width 的图；太大时自动降低清晰度。"""
        levels = LEVELS[[name for name, _ in LEVELS].index(best) :]
        for index, (level, scale) in enumerate(levels):
            data, size = await self._draw(page, width, level)
            small = max(size) <= MAX_SIDE and len(data) <= MAX_BYTES
            if small or index == len(levels) - 1:
                return await asyncio.to_thread(_trim, data, round(width * scale))
        raise RenderError("图片没能生成")

    async def _draw(
        self, page: str, width: int, level: str
    ) -> tuple[bytes, tuple[int, int]]:
        """公共的文转图服务忙不过来时会返回错误页，宿主不检查；隔一会儿再试。"""
        for delay in RETRY_SECONDS:
            data = await self._request(page, width, level)
            try:
                return data, await asyncio.to_thread(_inspect, data)
            except RenderError:
                logger.info("[社交] 文转图服务没有返回图片：%r", data[:200])
                if delay is None:
                    raise
                await asyncio.sleep(delay)
        raise RenderError("图片没能生成")

    async def _request(self, page: str, width: int, level: str) -> bytes:
        options = {
            "type": "jpeg",
            "quality": 90,
            "full_page": True,
            "viewport_width": width,
            "device_scale_factor_level": level,
        }
        try:
            async with asyncio.timeout(TIMEOUT):
                path = Path(
                    await self._html_render(
                        TEMPLATE, {"html": page}, return_url=False, options=options
                    )
                )
        except TimeoutError as exc:
            raise RenderError("文转图服务超时") from exc
        except Exception as exc:
            reason = str(exc).strip()[:200] or type(exc).__name__
            raise RenderError(f"文转图服务出错：{reason}") from exc
        try:
            return await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            raise RenderError("文转图服务没有返回图片") from exc
        finally:
            path.unlink(missing_ok=True)


# ---------- 头像 ----------


def data_url(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def shrink(data: bytes, size: int, crop: bool = True) -> str:
    """缩小后转成内嵌图片；crop 为真时裁成正方形，否则保持比例。"""
    with Image.open(BytesIO(data)) as image:
        image.seek(0)
        thumb = image.convert("RGBA")
        if crop:
            thumb = ImageOps.fit(thumb, (size, size))
        else:
            thumb.thumbnail((size, size))
        base = Image.new("RGB", thumb.size, "white")
        base.paste(thumb, mask=thumb.getchannel("A"))
        output = BytesIO()
        base.save(output, "JPEG", quality=88)
    return data_url(output.getvalue(), "image/jpeg")


def letter(name: str, uid: str = "") -> str:
    """没有头像时画名字的第一个字。"""
    text = html.escape((name.strip() or "?")[0])
    color = _COLORS[sum(map(ord, uid or name)) % len(_COLORS)]
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        f'<rect width="100" height="100" fill="{color}"/>'
        '<text x="50" y="50" dy=".35em" text-anchor="middle" font-size="46"'
        f' fill="#fff" font-family="sans-serif">{text}</text></svg>'
    )
    return data_url(svg.encode(), "image/svg+xml")


class Avatars:
    """头像转成内嵌图片：文转图服务读不到有些平台的头像，也不该拿到带凭据的链接。"""

    def __init__(self) -> None:
        # (平台, 用户, 边长) -> (过期时间, 图片)；没有头像时图片为空
        self._cache: dict[tuple[str, str, int], tuple[float, str]] = {}
        self._gate = asyncio.Semaphore(8)

    async def load(
        self, ops: BaseOps, ctx: Ctx, people: dict[str, str], size: int = 96
    ) -> dict[str, str]:
        """{用户: 昵称} -> {用户: 图片}，拿不到的用名字首字代替。"""
        found = await asyncio.gather(*(self._one(ops, ctx, x, size) for x in people))
        return {
            uid: image or letter(name, uid)
            for (uid, name), image in zip(people.items(), found, strict=True)
        }

    async def _one(self, ops: BaseOps, ctx: Ctx, uid: str, size: int) -> str:
        key = (ctx.platform_id, uid, size)
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        image, keep = "", AVATAR_RETRY
        async with self._gate:
            try:
                async with asyncio.timeout(AVATAR_TIMEOUT):
                    data = await ops.avatar_data(ctx, uid, size)
                if data:
                    image = await asyncio.to_thread(shrink, data, size)
                    keep = AVATAR_SECONDS
            except Exception as exc:
                logger.debug("[社交] 读取 %s 的头像失败：%r", uid, exc)
        if len(self._cache) >= AVATAR_KEEP:
            # 先放进来的先丢掉
            for old in list(self._cache)[: AVATAR_KEEP // 2]:
                self._cache.pop(old, None)
        self._cache[key] = (time.monotonic() + keep, image)
        return image
