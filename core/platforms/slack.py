"""Slack。管理单位是频道（channel）。"""

from __future__ import annotations

import re
from typing import Any

import aiohttp
from slack_sdk.errors import SlackApiError

from .. import clock
from .base import (
    MAX_AVATAR,
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    Quote,
    Record,
    brief,
    download,
    to_int,
)

_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")
_HINTS = {
    "not_in_channel": "机器人不在这个频道里",
    "missing_scope": "Slack 应用缺少对应的权限（scope）",
    "cant_kick_self": "不能移除机器人自己",
    "cant_delete_message": "Slack 只允许机器人撤回自己发的消息",
    "restricted_action": "工作区设置不允许机器人执行这个操作",
    "name_taken": "频道名已被占用",
    "already_pinned": "这条消息已经置顶了",
    "no_pin": "这条消息没有置顶",
}


class SlackOps(BaseOps):
    name = "slack"
    caps = PLATFORM_CAPS["slack"]
    inline_events = True

    async def _call(self, method: str, **params: Any) -> dict[str, Any]:
        try:
            resp = await getattr(self.inst.web_client, method)(**params)
        except SlackApiError as exc:
            code = str(exc.response.get("error") or "")
            raise OpError(_HINTS.get(code, f"Slack 返回错误：{code}")) from exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise OpError(f"连接 Slack 失败（{type(exc).__name__}）") from exc
        return resp.data if hasattr(resp, "data") else resp

    async def _pages(self, method: str, key: str, **params: Any) -> list[Any]:
        rows: list[Any] = []
        cursor = ""
        while True:
            data = await self._call(method, limit=200, cursor=cursor or None, **params)
            rows += data.get(key) or []
            cursor = (data.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                return rows

    def message_id(self, event: Any) -> str:
        return str((event.message_obj.raw_message or {}).get("ts") or "")

    def strip_mentions(self, text: str) -> str:
        return _MENTION.sub(" ", text)

    def quoted(self, event: Any) -> Quote | None:
        raw = event.message_obj.raw_message or {}
        thread = raw.get("thread_ts")
        if not thread or thread == raw.get("ts"):
            return None
        return Quote(str(thread), str(raw.get("parent_user_id") or ""))

    def inline_event(self, event: Any) -> GroupEvent | None:
        raw = event.message_obj.raw_message
        if not isinstance(raw, dict):
            return None
        kind = {
            "channel_join": "join",
            "group_join": "join",
            "channel_leave": "leave",
            "group_leave": "leave",
        }.get(str(raw.get("subtype")))
        uid = str(raw.get("user") or "")
        if not kind or not uid or uid == str(event.get_self_id()):
            return None
        return GroupEvent(
            kind,
            self.context(event),
            uid,
            event.get_sender_name() or "",
            str(raw.get("inviter") or ""),
        )

    # ---------- 查询 ----------

    async def groups(self) -> list[dict[str, Any]] | None:
        try:
            rows = await self._pages(
                "users_conversations",
                "channels",
                types="public_channel,private_channel",
                exclude_archived=True,
            )
        except OpError:
            return None
        return [
            {
                "id": str(c["id"]),
                "name": f"#{c.get('name', '')}",
                "member_count": c.get("num_members"),
            }
            for c in rows
        ]

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        try:
            data = await self._call(
                "conversations_info", channel=ctx.group_id, include_num_members=True
            )
        except OpError:
            return await super().group_info(ctx)
        channel = data["channel"]
        return {
            "name": channel.get("name") or "",
            "member_count": channel.get("num_members"),
        }

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        try:
            user = (await self._call("users_info", user=uid))["user"]
            channel = (await self._call("conversations_info", channel=ctx.group_id))[
                "channel"
            ]
        except OpError:
            return None
        if user.get("is_primary_owner") or channel.get("creator") == uid:
            role = "owner"
        elif user.get("is_owner") or user.get("is_admin") or uid == ctx.self_id:
            # 机器人能做什么由应用 scope 决定，没有成员角色，这里放行交给接口判断
            role = "admin"
        else:
            role = "member"
        name = user.get("real_name") or user.get("name") or ""
        card = (user.get("profile") or {}).get("display_name") or ""
        return Member(uid, name, card, role)

    async def members(self, ctx: Ctx) -> list[Member]:
        ids = await self._pages(
            "conversations_members", "members", channel=ctx.group_id
        )
        result = []
        # 每个成员要单独查资料，限制数量避免触发频率限制
        for uid in ids[:200]:
            user = (await self._call("users_info", user=uid))["user"]
            if not user.get("is_bot"):
                name = user.get("real_name") or user.get("name") or ""
                result.append(Member(str(uid), name))
        return result

    # ---------- 管理 ----------

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        await self._call("conversations_kick", channel=ctx.group_id, user=uid)

    async def leave(self, ctx: Ctx) -> None:
        await self._call("conversations_leave", channel=ctx.group_id)

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        await self._call("chat_delete", channel=ctx.group_id, ts=message_id)

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        # 适配器不上报机器人自己的消息，只能从接口查
        try:
            data = await self._call(
                "conversations_history", channel=ctx.group_id, limit=min(limit, 200)
            )
        except OpError:
            return None
        return [
            (str(m["ts"]), str(m.get("user") or ""))
            for m in data.get("messages") or []
            if m.get("ts")
        ]

    async def records(self, ctx: Ctx, since: int, limit: int) -> list[Record] | None:
        result: list[Record] = []
        cursor = None
        try:
            while len(result) < limit:
                data = await self._call(
                    "conversations_history",
                    channel=ctx.group_id,
                    oldest=str(since),
                    limit=200,
                    cursor=cursor,
                )
                result += [
                    Record(
                        str(m["user"]),
                        "",
                        to_int(str(m.get("ts") or "0").split(".")[0]),
                        _MENTION.sub(r"@[\1]", str(m.get("text") or "")),
                        0,
                        str(m.get("ts") or ""),
                    )
                    for m in data.get("messages") or []
                    if m.get("user") and not m.get("bot_id") and not m.get("subtype")
                ]
                cursor = (data.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
        except OpError:
            if not result:
                return None
        return result[:limit][::-1]

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        user = (await self._call("users_info", user=uid))["user"]
        profile = user.get("profile") or {}
        url = profile.get("image_192" if size <= 192 else "image_512") or ""
        return await download(url, MAX_AVATAR) if url else b""

    async def essence(self, ctx: Ctx, message_id: str, enable: bool) -> None:
        await self._call(
            "pins_add" if enable else "pins_remove",
            channel=ctx.group_id,
            timestamp=message_id,
        )

    async def essence_list(self, ctx: Ctx) -> list[str]:
        data = await self._call("pins_list", channel=ctx.group_id)
        result = []
        for item in data.get("items") or []:
            message = item.get("message") or {}
            when = to_int(str(message.get("ts") or "0").split(".")[0])
            day = clock.local(when).strftime("%Y-%m-%d") if when else ""
            text = brief(message.get("text") or "[消息]", 80)
            result.append(f"{day} {text}".strip())
        return result

    async def rename(self, ctx: Ctx, name: str) -> None:
        await self._call("conversations_rename", channel=ctx.group_id, name=name)

    async def notice(self, ctx: Ctx, text: str, image: str) -> None:
        if image:
            raise OpError("Slack 的公告不支持图片")
        data = await self._call("chat_postMessage", channel=ctx.group_id, text=text)
        await self._call("pins_add", channel=ctx.group_id, timestamp=data["ts"])

    async def notice_list(self, ctx: Ctx) -> list[str]:
        return await self.essence_list(ctx)
