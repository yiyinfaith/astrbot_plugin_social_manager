"""欢迎、退群图片和机器人头像：上传、读取和回收。

配置里存两种引用：`local:<文件名>` 指向插件数据目录，或 http(s) 链接。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

from astrbot.api.message_components import Image
from PIL import Image as PILImage

from ..platforms.base import OpError, is_http
from ..schema import section_images

if TYPE_CHECKING:
    from ..app import App

MAX_BYTES = 20 * 1024 * 1024
_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    # 手机拍的 JPG 常在末尾多带一张图，Pillow 把它们识别成 MPO
    "MPO": ("jpg", "image/jpeg"),
    "GIF": ("gif", "image/gif"),
    "WEBP": ("webp", "image/webp"),
    "BMP": ("bmp", "image/bmp"),
}
_MIME = {ext: mime for ext, mime in _FORMATS.values()}
# 刚上传还没保存的图片要留一段时间，不能立刻当成无用文件删掉
_GRACE = 86400


class ImageService:
    def __init__(self, app: App) -> None:
        self.app = app
        self.dir = app.data_dir / "images"

    def path(self, ref: str) -> Path | None:
        name = ref.removeprefix("local:")
        if not re.fullmatch(r"[\w-]+\.\w{2,5}", name):
            return None
        path = self.dir / name
        return path if path.is_file() else None

    @staticmethod
    def _detect(data: bytes) -> str:
        """按内容判断格式，不信任文件名和上传时声明的类型。"""
        try:
            with PILImage.open(io.BytesIO(data)) as image:
                image.verify()
                kind = str(image.format)
        except Exception:
            raise OpError("这不是有效的图片文件") from None
        if kind not in _FORMATS:
            raise OpError("只支持 PNG、JPG、GIF、WebP 和 BMP 图片")
        return _FORMATS[kind][0]

    async def save(self, data: bytes) -> str:
        if len(data) > MAX_BYTES:
            raise OpError("图片不能超过 20 MB")
        ext = await asyncio.to_thread(self._detect, data)
        name = f"{hashlib.sha256(data).hexdigest()[:24]}.{ext}"

        def write() -> None:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / name).write_bytes(data)

        await asyncio.to_thread(write)
        return f"local:{name}"

    async def preview(self, ref: str, size: int = 320) -> str:
        """生成预览用的 data URL；插件页面的图片请求带不上登录凭据，只能内嵌。"""
        path = self.path(ref)
        if path is None:
            raise OpError("图片文件不存在")

        def make() -> str:
            data = path.read_bytes()
            mime = _MIME.get(path.suffix[1:], "image/png")
            if len(data) > 300 * 1024:
                with PILImage.open(io.BytesIO(data)) as image:
                    image.seek(0)
                    thumb = image.convert("RGBA")
                    thumb.thumbnail((size, size))
                    buffer = io.BytesIO()
                    thumb.save(buffer, "PNG")
                    data, mime = buffer.getvalue(), "image/png"
            return f"data:{mime};base64,{base64.b64encode(data).decode()}"

        return await asyncio.to_thread(make)

    def component(self, ref: str) -> Image | None:
        if is_http(ref):
            return Image.fromURL(ref)
        path = self.path(ref)
        return Image.fromFileSystem(str(path)) if path else None

    def used(self) -> set[str]:
        return {
            ref.removeprefix("local:")
            for _, _, _, data in self.app.store.iter_sections()
            for ref in section_images(data)
            if ref.startswith("local:")
        }

    async def collect_garbage(self) -> int:
        """删除没有任何配置引用的图片。"""
        used = self.used()

        def clean() -> int:
            if not self.dir.is_dir():
                return 0
            limit, count = time.time() - _GRACE, 0
            for path in self.dir.iterdir():
                if path.name not in used and path.stat().st_mtime < limit:
                    path.unlink(missing_ok=True)
                    count += 1
            return count

        return await asyncio.to_thread(clean)
