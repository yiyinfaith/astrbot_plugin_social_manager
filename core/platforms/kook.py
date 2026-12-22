"""KOOK。管理单位是服务器（guild）。KOOK 只有语音禁麦，没有文字禁言接口。"""

from __future__ import annotations

from typing import Any

import aiohttp
from astrbot.api import logger

from .base import (
    MAX_AVATAR,
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    brief,
    download,
    is_http,
    to_int,
)

_API = "https://www.kookapp.cn/api/v3/"
_ROLE_ADMIN = 1  # 角色权限位 0：管理员


class KookOps(BaseOps):
    name = "kook"
    caps = PLATFORM_CAPS["kook"]
    has_channels = True

    def __init__(self, inst: Any, store: Any) -> None:
        super().__init__(inst, store)
        self._wrapped: Any = None
        self._original: Any = None

    async def _api(
        self, method: str, path: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        session = self.inst.client.http_client
        kwargs = {"params": params} if method == "GET" else {"json": params}
        try:
            async with session.request(method, _API + path, **kwargs) as resp:
                if resp.status != 200:
                    raise OpError(f"KOOK 返回 HTTP {resp.status}")
                payload = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError) as exc:
            raise OpError(f"连接 KOOK 失败（{type(exc).__name__}）") from exc
        if payload.get("code") != 0:
            raise OpError(brief(payload.get("message") or "KOOK 拒绝了这个操作", 120))
        data = payload.get("data")
        return data if isinstance(data, dict) else {"items": data or []}

    async def _pages(self, path: str, params: dict[str, Any]) -> list[dict]:
        rows: list[dict] = []
        page = 1
        while True:
            data = await self._api("GET", path, {**params, "page": page})
            rows += data.get("items") or []
            if page >= to_int((data.get("meta") or {}).get("page_total"), 1):
                return rows
            page += 1

    def context(self, event: Any) -> Ctx:
        channel = str(event.get_group_id() or "")
        raw = event.message_obj.raw_message
        extra = raw.get("extra") if isinstance(raw, dict) else None
        gid = str((extra or {}).get("guild_id") or channel)
        me = str(event.get_self_id() or "")
        return Ctx(self.platform_id, gid, channel, me, event)

    # ---------- 事件 ----------

    def attach(self, emit: Any) -> None:
        super().attach(emit)
        client = self.inst.client
        if self._wrapped is not None and client.event_callback is self._wrapped:
            return
        self._original = client.event_callback
        self._wrapped = self.tap(self._on_event, self._original)
        client.event_callback = self._wrapped

    def detach(self) -> None:
        client = self.inst.client
        if self._wrapped is not None and client.event_callback is self._wrapped:
            client.event_callback = self._original
        self._wrapped = self._original = None
        super().detach()

    def _on_event(self, event: Any) -> None:
        extra = getattr(event, "extra", None)
        kind = {"joined_guild": "join", "exited_guild": "leave"}.get(
            str(getattr(extra, "type", ""))
        )
        body = getattr(extra, "body", None)
        if not kind or not isinstance(body, dict):
            return
        uid = str(body.get("user_id") or "")
        me = str(self.inst.client.bot_id)
        if uid and uid != me:
            ctx = Ctx(self.platform_id, str(event.target_id), "", me)
            self.emit(GroupEvent(kind, ctx, uid))

    # ---------- 查询 ----------

    async def groups(self) -> list[dict[str, Any]] | None:
        try:
            rows = await self._pages("guild/list", {})
        except OpError:
            return None
        return [
            {
                "id": str(g["id"]),
                "name": g.get("name") or "",
                "avatar": g.get("icon") or "",
            }
            for g in rows
        ]

    async def channels(self, gid: str) -> list[dict[str, str]]:
        rows = await self._pages("channel/list", {"guild_id": gid, "type": 1})
        return [
            {"id": str(c["id"]), "name": c.get("name") or ""}
            for c in rows
            if not c.get("is_category")
        ]

    async def default_channel(self, gid: str) -> str:
        data = await self._api("GET", "guild/view", {"guild_id": gid})
        for key in ("welcome_channel_id", "default_channel_id"):
            if str(data.get(key) or "0") != "0":
                return str(data[key])
        stored = self.store.group(self.platform_id, gid).get("channel_id")
        if stored and stored != gid:
            return str(stored)
        rows = await self.channels(gid)
        if not rows:
            raise OpError("没有可以发言的频道")
        return rows[0]["id"]

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        info = await super().group_info(ctx)
        try:
            guild = await self._api("GET", "guild/view", {"guild_id": ctx.group_id})
            users = await self._api(
                "GET", "guild/user-list", {"guild_id": ctx.group_id, "page_size": 1}
            )
        except OpError:
            return info
        return {
            "name": guild.get("name") or info["name"],
            "member_count": users.get("user_count") or info["member_count"],
        }

    async def _admin_roles(self, gid: str) -> set[int]:
        """带管理员权限的角色；查不到时只认服务器主，不能连服务器主也认不出来。"""
        try:
            rows = await self._pages("guild-role/list", {"guild_id": gid})
        except OpError as exc:
            logger.debug("[社交] 获取 KOOK 服务器 %s 的角色失败：%s", gid, exc)
            return set()
        return {
            to_int(r.get("role_id"))
            for r in rows
            if to_int(r.get("permissions")) & _ROLE_ADMIN
        }

    @staticmethod
    def _to_member(row: dict[str, Any], owner: str, admins: set[int]) -> Member:
        uid = str(row.get("id") or "")
        if uid == owner or row.get("is_master"):
            role = "owner"
        elif admins & {to_int(x) for x in row.get("roles") or []}:
            role = "admin"
        else:
            role = "member"
        return Member(
            uid,
            row.get("username") or "",
            row.get("nickname") or "",
            role,
            join_time=to_int(row.get("joined_at")) // 1000,
        )

    async def _owner(self, gid: str) -> str:
        guild = await self._api("GET", "guild/view", {"guild_id": gid})
        return str(guild.get("user_id") or "")

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        query = {"user_id": uid, "guild_id": ctx.group_id}
        try:
            row = await self._api("GET", "user/view", query)
        except OpError:
            # 已经退出服务器的人，不带服务器查询还能拿到名字
            try:
                row = await self._api("GET", "user/view", {"user_id": uid})
            except OpError:
                return None
            return Member(uid, str(row.get("username") or ""), role="")
        try:
            owner = await self._owner(ctx.group_id)
            admins = await self._admin_roles(ctx.group_id)
        except OpError:
            return None
        return self._to_member(row, owner, admins)

    async def members(self, ctx: Ctx) -> list[Member]:
        owner = await self._owner(ctx.group_id)
        admins = await self._admin_roles(ctx.group_id)
        rows = await self._pages(
            "guild/user-list", {"guild_id": ctx.group_id, "page_size": 50}
        )
        return [self._to_member(r, owner, admins) for r in rows if not r.get("bot")]

    # ---------- 管理 ----------

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        params = {"guild_id": ctx.group_id, "target_id": uid}
        await self._api("POST", "blacklist/create" if block else "guild/kick", params)

    async def leave(self, ctx: Ctx) -> None:
        await self._api("POST", "guild/leave", {"guild_id": ctx.group_id})

    async def unblock(self, ctx: Ctx, uid: str) -> None:
        params = {"guild_id": ctx.group_id, "target_id": uid}
        await self._api("POST", "blacklist/delete", params)

    async def card(self, ctx: Ctx, uid: str, card: str) -> None:
        if card and not 2 <= len(card) <= 64:
            raise OpError("昵称应为 2～64 个字符")
        await self._api(
            "POST",
            "guild/nickname",
            {"guild_id": ctx.group_id, "nickname": card, "user_id": uid},
        )

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        await self._api("POST", "message/delete", {"msg_id": message_id})

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        row = await self._api("GET", "user/view", {"user_id": uid})
        url = str(row.get("avatar") or "")
        return await download(url, MAX_AVATAR) if is_http(url) else b""

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        try:
            data = await self._api(
                "GET",
                "message/list",
                {"target_id": ctx.target, "page_size": min(limit, 50)},
            )
        except OpError:
            return None
        rows = [
            (str(r["id"]), str((r.get("author") or {}).get("id") or ""))
            for r in data.get("items") or []
        ]
        return rows[::-1]
