"""Satori 协议。具体能不能执行取决于协议端背后的平台。"""

from __future__ import annotations

import html
import json
import re
from typing import Any

import aiohttp

from .base import (
    MAX_AVATAR,
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    Record,
    Unreachable,
    brief,
    download,
    is_http,
    to_int,
)

_EVENTS = {
    "guild-member-added": "join",
    "guild-member-removed": "leave",
    "guild-member-request": "request",
    "guild-added": "bot_joined",
    "guild-removed": "bot_left",
    "friend-request": "friend",
    "guild-request": "invite",
}


class SatoriOps(BaseOps):
    name = "satori"
    caps = PLATFORM_CAPS["satori"]
    has_channels = True

    def __init__(self, inst: Any, store: Any) -> None:
        super().__init__(inst, store)
        self._patched = False

    async def _api(self, ctx: Ctx, path: str, body: dict[str, Any]) -> Any:
        # 适配器自带的请求函数把失败也返回成空字典，分不清成败，所以这里自己发
        logins = self.inst.logins or [{}]
        login = next(
            (
                x
                for x in logins
                if str((x.get("user") or {}).get("id") or "") == ctx.self_id
            ),
            logins[0],
        )
        headers = {
            "satori-platform": str(login.get("platform") or ""),
            "satori-user-id": str((login.get("user") or {}).get("id") or ""),
        }
        if self.inst.token:
            headers["Authorization"] = f"Bearer {self.inst.token}"
        session = self.inst.session
        if session is None:
            raise Unreachable("Satori 还没有连接成功")
        url = f"{self.inst.api_base_url.rstrip('/')}/{path}"
        try:
            async with session.post(url, json=body, headers=headers) as resp:
                text = await resp.text()
                if resp.status in (404, 405, 501):
                    raise OpError("Satori 协议端没有实现这个操作")
                if resp.status >= 400:
                    raise OpError(brief(text or f"HTTP {resp.status}", 120))
                return (json.loads(text) if text.strip() else None) or {}
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise Unreachable(f"连接 Satori 失败（{type(exc).__name__}）") from exc

    def context(self, event: Any) -> Ctx:
        raw = event.message_obj.raw_message
        raw = raw if isinstance(raw, dict) else {}
        channel = str((raw.get("channel") or {}).get("id") or event.session_id or "")
        gid = str((raw.get("guild") or {}).get("id") or event.get_group_id() or channel)
        return Ctx(
            self.platform_id, gid, channel, str(event.get_self_id() or ""), event
        )

    # ---------- 事件 ----------

    def attach(self, emit: Any) -> None:
        super().attach(emit)
        if self._patched:
            return
        self.inst.handle_event = self.tap(self._on_event, self.inst.handle_event)
        self._patched = True

    def detach(self) -> None:
        if self._patched:
            self.inst.__dict__.pop("handle_event", None)
            self._patched = False
        super().detach()

    def _on_event(self, data: dict[str, Any]) -> None:
        kind = _EVENTS.get(str(data.get("type")))
        if not kind:
            return
        guild = data.get("guild") or {}
        member = data.get("member") or {}
        user = data.get("user") or member.get("user") or {}
        me = str(((data.get("login") or {}).get("user") or {}).get("id") or "")
        uid, gid = str(user.get("id") or ""), str(guild.get("id") or "")
        if kind in ("bot_joined", "bot_left"):
            uid = me
        elif kind in ("friend", "invite"):
            if not uid or (kind == "invite" and not gid):
                return
        elif not uid or not gid or (uid == me and kind != "leave"):
            return
        if not (uid and gid) and kind != "friend":
            return
        operator = data.get("operator") or {}
        op_id = str(operator.get("id") or "")
        if kind == "bot_left" or (kind == "leave" and uid == me):
            kind = "bot_kicked" if op_id and op_id != me else "bot_left"
        elif kind == "leave" and op_id and op_id != uid:
            kind = "kick"
        message = data.get("message") or {}
        self.emit(
            GroupEvent(
                kind,
                Ctx(
                    self.platform_id,
                    gid,
                    str((data.get("channel") or {}).get("id") or ""),
                    me,
                ),
                uid,
                str(member.get("nick") or user.get("nick") or user.get("name") or ""),
                op_id if op_id != uid else "",
                str(operator.get("nick") or operator.get("name") or ""),
                comment=str(message.get("content") or ""),
                flag=str(message.get("id") or ""),
                extra={"group_name": guild.get("name") or ""},
            )
        )

    # ---------- 查询 ----------

    async def _pages(self, ctx: Ctx, path: str, body: dict[str, Any]) -> list[dict]:
        rows: list[dict] = []
        token = None
        for _ in range(50):
            data = await self._api(
                ctx, path, {**body, **({"next": token} if token else {})}
            )
            rows += data.get("data") or []
            token = data.get("next")
            if not token:
                break
        return rows

    async def groups(self) -> list[dict[str, Any]] | None:
        result: dict[str, dict[str, Any]] = {}
        for login in self.inst.logins or []:
            me = str((login.get("user") or {}).get("id") or "")
            ctx = Ctx(self.platform_id, "", "", me)
            try:
                rows = await self._pages(ctx, "guild.list", {})
            except OpError:
                continue
            for row in rows:
                gid = str(row["id"])
                entry = result.setdefault(
                    gid,
                    {
                        "id": gid,
                        "name": row.get("name") or "",
                        "avatar": row.get("avatar") or "",
                        "self_ids": [],
                    },
                )
                entry["self_ids"].append(me)
        return list(result.values()) or None

    async def channels(self, gid: str) -> list[dict[str, str]]:
        ctx = self.stored_context(gid)
        rows = await self._pages(ctx, "channel.list", {"guild_id": gid})
        return [
            {"id": str(c["id"]), "name": c.get("name") or str(c["id"])}
            for c in rows
            if c.get("type", 0) == 0
        ]

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        info = await super().group_info(ctx)
        try:
            data = await self._api(ctx, "guild.get", {"guild_id": ctx.group_id})
            info["name"] = data.get("name") or info["name"]
        except OpError:
            pass
        return info

    @staticmethod
    def _to_member(row: dict[str, Any]) -> Member:
        user = row.get("user") or {}
        names = " ".join(
            str(r.get("name") or r.get("id") or "") if isinstance(r, dict) else str(r)
            for r in row.get("roles") or []
        ).lower()
        role = (
            "owner" if "owner" in names else "admin" if "admin" in names else "member"
        )
        return Member(
            str(user.get("id") or ""),
            user.get("nick") or user.get("name") or "",
            row.get("nick") or "",
            role,
            join_time=to_int(row.get("joined_at")) // 1000,
        )

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        body = {"guild_id": ctx.group_id, "user_id": uid}
        try:
            row = await self._api(ctx, "guild.member.get", body)
        except OpError:
            return None
        user = row.get("user") or {}
        return self._to_member({**row, "user": {**user, "id": user.get("id") or uid}})

    async def members(self, ctx: Ctx) -> list[Member]:
        rows = await self._pages(ctx, "guild.member.list", {"guild_id": ctx.group_id})
        return [m for m in map(self._to_member, rows) if m.user_id]

    # ---------- 管理 ----------

    async def mute(self, ctx: Ctx, uid: str, seconds: int) -> None:
        await self._api(
            ctx,
            "guild.member.mute",
            {"guild_id": ctx.group_id, "user_id": uid, "duration": seconds * 1000},
        )

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        await self._api(
            ctx,
            "guild.member.kick",
            {"guild_id": ctx.group_id, "user_id": uid, "permanent": block},
        )

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        await self._api(
            ctx,
            "message.delete",
            {"channel_id": ctx.target, "message_id": message_id},
        )

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        try:
            data = await self._api(
                ctx,
                "message.list",
                {"channel_id": ctx.target, "limit": limit, "order": "desc"},
            )
        except OpError:
            return None
        return [
            (str(m["id"]), str((m.get("user") or {}).get("id") or ""))
            for m in data.get("data") or []
        ]

    async def records(self, ctx: Ctx, since: int, limit: int) -> list[Record] | None:
        result: list[Record] = []
        token = None
        try:
            while len(result) < limit:
                body = {"channel_id": ctx.target, "limit": 100, "order": "desc"}
                if token:
                    body["next"] = token
                data = await self._api(ctx, "message.list", body)
                rows = data.get("data") or []
                times = [to_int(m.get("created_at")) // 1000 for m in rows]
                for row, at in zip(rows, times, strict=True):
                    user = row.get("user") or {}
                    member = row.get("member") or {}
                    uid = str(user.get("id") or "")
                    if at <= since or not uid or uid == ctx.self_id:
                        continue
                    name = member.get("nick") or user.get("nick") or user.get("name")
                    text = str(row.get("content") or "")
                    text = re.sub(r'<at[^>]*\bid="([^"]+)"[^>]*>', r"@[\1] ", text)
                    text = html.unescape(re.sub(r"<[^>]*>", "", text)).strip()
                    mid = str(row.get("id") or "")
                    result.append(Record(uid, str(name or ""), at, text, 0, mid))
                token = data.get("next")
                if not token or not rows or min(times) <= since:
                    break
        except OpError:
            if not result:
                return None
        return sorted(result, key=lambda x: x.at)[-limit:]

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        user = await self._api(ctx, "user.get", {"user_id": uid})
        url = str(user.get("avatar") or "")
        return await download(url, MAX_AVATAR) if is_http(url) else b""

    async def handle_request(
        self, ctx: Ctx, request: dict[str, Any], approve: bool, reason: str
    ) -> None:
        await self._api(
            ctx,
            "guild.member.approve",
            {
                "message_id": str(request["flag"]),
                "approve": approve,
                "comment": reason,
            },
        )

    # ---------- 好友与群 ----------

    async def friends(self, ctx: Ctx) -> list[dict[str, str]]:
        rows = await self._pages(ctx, "friend.list", {})
        result = []
        for row in rows:
            user = row.get("user") or row
            if uid := str(user.get("id") or ""):
                name = row.get("nick") or user.get("nick") or user.get("name") or ""
                result.append({"id": uid, "name": str(name)})
        return result

    async def delete_friend(self, ctx: Ctx, uid: str) -> None:
        await self._api(ctx, "friend.delete", {"user_id": uid})

    async def handle_contact(
        self, ctx: Ctx, request: dict[str, Any], approve: bool, text: str
    ) -> None:
        path = "friend.approve" if request["kind"] == "friend" else "guild.approve"
        await self._api(
            ctx,
            path,
            {"message_id": str(request["flag"]), "approve": approve, "comment": text},
        )
