"""群相册：上传引用的图片，或把引用的文字画成聊天截图再上传。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import At, File, Plain

from ..args import number
from ..chat_image import Bubble, ChatImage
from ..platforms.base import OpError, read_image

if TYPE_CHECKING:
    from ..app import App, Call

MAX_MESSAGES = 20


class AlbumService:
    def __init__(self, app: App) -> None:
        self.app = app
        self.image = ChatImage(app.fonts)
        self._lock = asyncio.Lock()

    def handlers(self) -> dict[str, Any]:
        return {"album_upload": self.cmd_upload}

    @staticmethod
    def _choose(
        albums: list[dict[str, Any]], text: str, default: str
    ) -> tuple[dict[str, Any], int]:
        """从「[相册名] [条数]」里分出相册和条数，0 表示没写条数。

        相册名可能以数字结尾（「旅行 2024」），甚至就是数字，所以先按完整的名字找。
        """
        by_name = {" ".join(album["name"].split()): album for album in albums}
        text = " ".join(text.split())
        count = 0
        if text and text not in by_name:
            head, _, tail = text.rpartition(" ")
            if tail.isdecimal() and number(tail) > 0 and (not head or head in by_name):
                text, count = head, min(number(tail), MAX_MESSAGES)
        name = text or " ".join(default.split())
        if not name:
            return albums[0], count
        if name in by_name:
            return by_name[name], count
        names = "、".join(x for x in by_name if x)
        raise OpError(f"没有找到相册「{name}」。这个群有：{names or '未命名的相册'}")

    @staticmethod
    def _words(chain: list[Any]) -> str:
        parts = []
        for seg in chain:
            if isinstance(seg, Plain):
                parts.append(seg.text)
            elif isinstance(seg, At):
                parts.append(f"@{seg.name or seg.qq} ")
            elif isinstance(seg, File):
                parts.append(f"[文件: {seg.name}]")
        return "".join(parts).strip()

    async def _bubbles(self, call: Call, count: int) -> list[Bubble]:
        """引用的消息和它前面的，共 count 条文字消息。"""
        ops, ctx, quote = call.ops, call.ctx, call.quote
        if count == 1 and quote.user_id and (text := self._words(quote.chain)):
            rows = [(quote.user_id, text)]
        else:
            rows = await ops.messages_until(ctx, quote.message_id, count)
        members: dict[str, Any] = {}
        avatars: dict[str, bytes] = {}
        for uid, _ in rows:
            if uid in members:
                continue
            members[uid] = await ops.member(ctx, uid)
            try:
                avatars[uid] = await read_image(ops.avatar(uid, 640))
            except OpError as exc:
                logger.info("[社交] 下载 %s 的头像失败：%s", uid, exc)
                avatars[uid] = b""
        return [
            Bubble(
                who.name if who else uid,
                text,
                avatars[uid],
                (who.role if who else "") or "member",
                who.title if who else "",
                (who.level if who else 0) or 0,
            )
            for uid, text in rows
            for who in [members[uid]]
        ]

    async def cmd_upload(self, call: Call) -> str:
        source = self.app.moderation.find_image(call)
        if not source and call.quote is None:
            return "请引用一条图片或文字消息，或附上图片"
        data = self.app.store.peek(call.ctx.platform_id, call.ctx.group_id, "album")
        albums = await call.ops.albums(call.ctx)
        if not albums:
            return "这个群还没有相册，请先在 QQ 里建一个"
        album, count = self._choose(albums, call.args, data["name"])
        if count and call.quote is None:
            return "拼截图需要引用一条消息"
        if source and not count:
            content = await read_image(source)
        else:
            bubbles = await self._bubbles(call, count or 1)
            if not bubbles:
                return "引用的消息里没有图片或文字，或者消息太早、已经取不到了"
            async with self._lock:
                try:
                    content = await asyncio.to_thread(
                        self.image.render, bubbles, data["show_title"]
                    )
                except ValueError as exc:
                    return f"{exc}，请减少条数"
        await call.ops.upload_album(call.ctx, album, content)
        return f"已上传到群相册「{album['name'] or '未命名'}」"
