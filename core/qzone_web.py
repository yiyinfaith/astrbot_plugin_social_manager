"""「bot管理 → 说说」的页面接口。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from . import clock, cron
from .platforms.base import BaseOps, Ctx, OpError, is_id, read_image
from .qzone import Post
from .schema import ConfigError, clean_image
from .services.qzone import IMAGES_MAX

if TYPE_CHECKING:
    from .app import App

Handler = Callable[[dict[str, Any]], Awaitable[Any]]
TEXT_MAX = 5000
PAGE = 10
START_MAX = 1000


class QzoneApi:
    def __init__(
        self,
        app: App,
        bot: Callable[[dict[str, Any]], tuple[str, BaseOps, Ctx]],
    ) -> None:
        self.app = app
        self._bot = bot

    def routes(self) -> list[tuple[str, Handler, str, str]]:
        return [
            ("feed", self.feed, "POST", "说说列表"),
            ("feed/detail", self.detail, "POST", "一条说说和它的评论"),
            ("feed/visitors", self.visitors, "POST", "空间的访客"),
            ("feed/times", self.times, "POST", "Cron 表达式接下来的时间"),
            ("feed/write", self.write, "POST", "用大模型写说说、评论或回复"),
            ("feed/publish", self.publish, "POST", "发表说说"),
            ("feed/like", self.like, "POST", "点赞"),
            ("feed/comment", self.comment, "POST", "评论或回复评论"),
            ("feed/delete", self.delete, "POST", "删除说说"),
        ]

    def _live(self, body: dict[str, Any]) -> tuple[BaseOps, Ctx]:
        _, ops, ctx = self._bot(body)
        if "qzone" not in ops.caps:
            raise OpError("当前平台不支持 QQ 空间")
        if not ops.is_connected(ctx.self_id):
            raise OpError("这个机器人账号没有连接")
        return ops, ctx

    async def times(self, body: dict[str, Any]) -> dict[str, Any]:
        """填写时预览；写法不对时返回原因。"""
        lines = body.get("times")
        lines = [str(x) for x in lines[:50]] if isinstance(lines, list) else []
        try:
            found = cron.upcoming([x for x in lines if x.strip()], clock.now())
        except cron.CronError as exc:
            return {"error": str(exc), "next": []}
        week = "一二三四五六日"
        return {
            "error": "",
            "next": [f"{x:%m-%d} 周{week[x.weekday()]} {x:%H:%M}" for x in found],
        }

    @staticmethod
    def _post(post: Post, me: str, ops: BaseOps) -> dict[str, Any]:
        return {
            "user_id": post.user_id,
            "tid": post.tid,
            "name": post.name or post.user_id,
            "avatar": ops.avatar(post.user_id),
            "text": post.text,
            "forward": post.forward,
            "images": post.images,
            "videos": post.videos,
            "time": post.at,
            "own": post.user_id == me,
            "comments": [
                {
                    "id": x.id,
                    "user_id": x.user_id,
                    "name": x.name or x.user_id,
                    "text": x.text,
                    "time": x.at,
                    "sub": bool(x.parent),
                }
                for x in post.comments
            ],
        }

    async def feed(self, body: dict[str, Any]) -> dict[str, Any]:
        """who：friends 好友动态，self 机器人自己的，或者一个 QQ 号。"""
        ops, ctx = self._live(body)
        me, who = ops.bot_id(ctx), str(body.get("who") or "friends").strip()
        uin = {"friends": "", "self": me}.get(who, who)
        if uin and not is_id(uin):
            raise ConfigError("请填写正确的 QQ 号")
        try:
            start = min(max(int(body.get("start") or 0), 0), START_MAX)
        except (TypeError, ValueError):
            raise ConfigError("页码错误") from None
        posts = await self.app.qzone.read(ops, ctx, uin, start, PAGE)
        # 好友动态只有最近的一页
        return {
            "posts": [self._post(x, me, ops) for x in posts],
            "more": len(posts) == PAGE,
        }

    async def _find(self, body: dict[str, Any]) -> tuple[BaseOps, Ctx, Post]:
        ops, ctx = self._live(body)
        uin, tid = str(body.get("user_id") or ""), str(body.get("tid") or "")
        if not is_id(uin) or not tid or len(tid) > 200:
            raise ConfigError("请先选择一条说说")
        return ops, ctx, await self.app.qzone.detail(ops, ctx, uin, tid)

    async def detail(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx, post = await self._find(body)
        return {"post": self._post(post, ops.bot_id(ctx), ops)}

    async def visitors(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx = self._live(body)
        rows, today, total = await self.app.qzone.visitors(ops, ctx)
        return {
            "today": today,
            "total": total,
            "visitors": [
                {
                    "user_id": x.user_id,
                    "name": x.name,
                    "avatar": ops.avatar(x.user_id) if is_id(x.user_id) else "",
                    "time": x.at,
                    "source": x.source,
                    "note": x.note,
                }
                for x in rows
            ],
        }

    @staticmethod
    def _comment(body: dict[str, Any], post: Post) -> Any:
        """要回复的评论；没有指定时为空，表示评论说说本身。"""
        wanted = body.get("comment")
        if not wanted:
            return None
        key = [str(wanted.get(k) or "") for k in ("id", "user_id", "time")]
        for item in post.comments:
            if [item.id, item.user_id, str(item.at or "")] == key:
                return item
        raise OpError("这条评论已经不存在，请刷新")

    async def write(self, body: dict[str, Any]) -> dict[str, Any]:
        """只把写好的内容返回给页面，确认后再发。"""
        service = self.app.qzone
        if not body.get("tid"):
            ops, ctx = self._live(body)
            return {"text": await service.write_post(ops, ctx)}
        ops, _, post = await self._find(body)
        if comment := self._comment(body, post):
            return {"text": await service.write_reply(ops, post, comment)}
        return {"text": await service.write_comment(ops, post)}

    @staticmethod
    def _text(body: dict[str, Any]) -> str:
        text = str(body.get("text") or "").strip()
        if len(text) > TEXT_MAX:
            raise ConfigError(f"内容不能超过 {TEXT_MAX} 个字符")
        return text

    async def publish(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx = self._live(body)
        text, refs = self._text(body), body.get("images") or []
        if not isinstance(refs, list) or len(refs) > IMAGES_MAX:
            raise ConfigError(f"图片最多 {IMAGES_MAX} 张")
        if not text and not refs:
            raise ConfigError("请填写内容或添加图片")
        images = []
        for ref in map(clean_image, refs):
            path = self.app.images.path(ref)
            if path is not None:
                images.append(await asyncio.to_thread(path.read_bytes))
            elif ref.startswith("local:"):
                raise ConfigError("有图片文件已经不存在，请移除后重新上传")
            else:
                images.append(await read_image(ref))
        await self.app.qzone.publish(ops, ctx, text, images)
        return {"ok": True}

    async def like(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx, post = await self._find(body)
        await self.app.qzone.like(ops, ctx, post)
        return {"ok": True}

    async def comment(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx, post = await self._find(body)
        if not (text := self._text(body)):
            raise ConfigError("请填写内容")
        if comment := self._comment(body, post):
            await self.app.qzone.reply(ops, ctx, post, comment, text)
        else:
            await self.app.qzone.comment(ops, ctx, post, text)
        return {"ok": True}

    async def delete(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx, post = await self._find(body)
        await self.app.qzone.delete(ops, ctx, post)
        return {"ok": True}
