"""协议端自带的说说接口（SnowLuma 2.0 起），拿不到 QQ 空间登录凭据时使用。"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from typing import Any

from . import Comment, Post, Visitor, clean
from .web import ZoneError, _rows, _url, number

PAGES = 20


class ActionZone:
    """call(接口名, **参数) 返回接口的 data。"""

    def __init__(self, call: Callable[..., Awaitable[Any]]) -> None:
        self._call = call

    async def _data(self, action: str, **params: Any) -> dict[str, Any]:
        data = await self._call(action, **params)
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _post(raw: dict[str, Any], uin: str = "") -> Post:
        return Post(
            str(raw.get("uin") or uin),
            str(raw.get("tid") or ""),
            clean(raw.get("nickname")),
            clean(raw.get("content")),
            images=[_url(x) for x in raw.get("images") or []],
            at=number(raw.get("time")),
        )

    async def feeds(self, start: int, count: int) -> list[Post]:
        found: list[Post] = []
        params: dict[str, Any] = {"count": min(50, start + count)}
        for _ in range(PAGES):
            data = await self._data("get_qzone_feeds", **params)
            found += [self._post(x) for x in _rows(data.get("feeds"))]
            cursor = data.get("next_cursor")
            done = len(found) >= start + count or not data.get("has_more")
            if done or not cursor or cursor == params.get("cursor"):
                break
            params["cursor"] = cursor
        return [x for x in found if x.tid and x.user_id][start : start + count]

    async def posts(self, uin: str, start: int, count: int) -> list[Post]:
        data = await self._data(
            "get_qzone_msg_list", target_uin=int(uin), pos=start, num=count
        )
        found = [self._post(x, uin) for x in _rows(data.get("msglist"))]
        return [x for x in found if x.tid]

    async def detail(self, post: Post) -> Post:
        comments: list[Comment] = []
        seen: set[str] = set()
        text, start = post.text, 0
        for _ in range(PAGES):
            data = await self._data(
                "get_qzone_msg_detail",
                target_uin=int(post.user_id),
                tid=post.tid,
                pos=start,
                num=100,
            )
            text = clean(data.get("content")) or text
            rows = _rows(data.get("comments"))
            fresh = [x for x in rows if str(x.get("comment_id")) not in seen]
            for row in fresh:
                seen.add(str(row.get("comment_id")))
                comments.append(main := self._comment(row))
                comments += [self._comment(x, main) for x in _rows(row.get("replies"))]
            start += len(rows)
            if not fresh or start >= number(data.get("comment_num")):
                break
        return Post(
            post.user_id,
            post.tid,
            post.name,
            text,
            post.forward,
            post.images,
            post.videos,
            post.at,
            comments,
        )

    @staticmethod
    def _comment(raw: dict[str, Any], parent: Comment | None = None) -> Comment:
        return Comment(
            str(raw.get("comment_id") or ""),
            str(raw.get("uin") or ""),
            clean(raw.get("name")),
            clean(raw.get("content")),
            number(raw.get("time")),
            parent.id if parent else "",
            parent.user_id if parent else "",
        )

    async def visitors(self) -> tuple[list[Visitor], int, int]:
        raise ZoneError("协议端没有提供查看访客的接口")

    async def publish(self, text: str, images: list[bytes]) -> str:
        data = await self._data(
            "send_qzone_msg",
            # 只发图片时内容也不能为空
            content=text or " ",
            images=[f"base64://{base64.b64encode(x).decode()}" for x in images],
        )
        return str(data.get("tid") or "")

    async def like(self, post: Post) -> None:
        await self._call(
            "like_qzone", tid=post.tid, target_uin=int(post.user_id), abstime=post.at
        )

    async def comment(self, post: Post, text: str) -> str:
        data = await self._data(
            "comment_qzone", tid=post.tid, target_uin=int(post.user_id), content=text
        )
        return str(data.get("comment_id") or "")

    async def reply(self, post: Post, main: Comment, to: Comment, text: str) -> None:
        extra: dict[str, Any] = {}
        if to is not main:
            extra = {"reply_uin": int(to.user_id), "reply_name": to.name or to.user_id}
        await self._call(
            "comment_qzone",
            tid=post.tid,
            target_uin=int(post.user_id),
            content=text,
            comment_id=main.id,
            comment_uin=int(main.user_id),
            **extra,
        )

    async def delete(self, tid: str) -> None:
        await self._call("delete_qzone_msg", tid=tid)
