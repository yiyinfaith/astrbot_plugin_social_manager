"""Mattermost。管理单位是频道（channel）。"""

from __future__ import annotations

import re
from typing import Any

import aiohttp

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
    to_int,
)

_MENTION = re.compile(r"(?<![\w@])@([a-z0-9][a-z0-9._-]{0,63})", re.I)
_SPECIAL = {"all", "channel", "here"}


class MattermostOps(BaseOps):
    name = "mattermost"
    caps = PLATFORM_CAPS["mattermost"]

    def __init__(self, inst: Any, store: Any) -> None:
        super().__init__(inst, store)
        self._patched = False

    async def _api(self, method: str, path: str, body: Any = None) -> Any:
        client = self.inst.client
        session = await client.ensure_session()
        url = f"{client.base_url}/api/v4/{path}"
        try:
            async with session.request(
                method, url, headers=client._headers(), json=body
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise OpError(f"连接 Mattermost 失败（{type(exc).__name__}）") from exc
        if resp.status >= 400:
            message = data.get("message") if isinstance(data, dict) else ""
            raise OpError(brief(message or f"HTTP {resp.status}", 120))
        return data

    async def mentions(self, event: Any) -> list[tuple[str, str]]:
        # 适配器只解析 @机器人，其他人的 @ 只是普通文本，需要自己换成 ID
        raw = event.message_obj.raw_message
        text = raw.get("message") if isinstance(raw, dict) else event.message_str
        me = str(getattr(self.inst, "bot_username", "")).lower()
        result: list[tuple[str, str]] = []
        for match in dict.fromkeys(_MENTION.findall(text or "")):
            name = match.rstrip("._-")
            if name.lower() in _SPECIAL or name.lower() == me:
                continue
            try:
                user = await self._api("GET", f"users/username/{name}")
                result.append((str(user["id"]), user.get("username") or name))
            except OpError:
                result.append(("", f"@{name}"))
        return result

    def strip_mentions(self, text: str) -> str:
        return _MENTION.sub(" ", text)

    def quoted(self, event: Any) -> Quote | None:
        raw = event.message_obj.raw_message
        root = raw.get("root_id") if isinstance(raw, dict) else ""
        return Quote(str(root)) if root else None

    # ---------- 事件 ----------

    def attach(self, emit: Any) -> None:
        super().attach(emit)
        if self._patched:
            return
        self.inst._handle_ws_event = self.tap(
            self._on_event, self.inst._handle_ws_event
        )
        self._patched = True

    def detach(self) -> None:
        if self._patched:
            # 删掉实例属性就会露出类里原来的方法
            self.inst.__dict__.pop("_handle_ws_event", None)
            self._patched = False
        super().detach()

    def _on_event(self, payload: dict[str, Any]) -> None:
        kind = payload.get("event")
        if kind not in ("user_added", "user_removed"):
            return
        data = payload.get("data") or {}
        channel = str((payload.get("broadcast") or {}).get("channel_id") or "")
        uid = str(data.get("user_id") or "")
        me = str(self.inst.bot_self_id)
        if not channel or not uid or uid == me:
            return
        remover = str(data.get("remover_id") or "")
        if kind == "user_added":
            kind, remover = "join", ""
        elif remover and remover != uid:
            kind = "kick"
        else:
            kind, remover = "leave", ""
        ctx = Ctx(self.platform_id, channel, channel, me)
        self.emit(GroupEvent(kind, ctx, uid, operator_id=remover))

    # ---------- 查询 ----------

    async def groups(self) -> list[dict[str, Any]] | None:
        try:
            result = []
            for team in await self._api("GET", "users/me/teams"):
                rows = await self._api("GET", f"users/me/teams/{team['id']}/channels")
                result += [
                    {
                        "id": str(c["id"]),
                        "name": c.get("display_name") or c.get("name") or "",
                    }
                    for c in rows
                    if c.get("type") in ("O", "P")
                ]
            return result
        except OpError:
            return None

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        try:
            channel = await self._api("GET", f"channels/{ctx.group_id}")
            stats = await self._api("GET", f"channels/{ctx.group_id}/stats")
        except OpError:
            return await super().group_info(ctx)
        return {
            "name": channel.get("display_name") or channel.get("name") or "",
            "member_count": stats.get("member_count"),
        }

    @staticmethod
    def _to_member(user: dict[str, Any], row: dict[str, Any]) -> Member:
        if "system_admin" in str(user.get("roles") or ""):
            role = "owner"
        elif row.get("scheme_admin") or "channel_admin" in str(row.get("roles") or ""):
            role = "admin"
        else:
            role = "member"
        full = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
        username = str(user.get("username") or "")
        return Member(str(user["id"]), username, user.get("nickname") or full, role)

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        try:
            user = await self._api("GET", f"users/{uid}")
        except OpError:
            return None
        try:
            row = await self._api("GET", f"channels/{ctx.group_id}/members/{uid}")
        except OpError:
            return Member(uid, str(user.get("username") or ""), role="")
        return self._to_member(user, row)

    async def members(self, ctx: Ctx) -> list[Member]:
        result: list[Member] = []
        for page in range(20):
            rows = await self._api(
                "GET", f"channels/{ctx.group_id}/members?page={page}&per_page=100"
            )
            if not rows:
                break
            users = await self._api("POST", "users/ids", [r["user_id"] for r in rows])
            by_id = {u["id"]: u for u in users if not u.get("is_bot")}
            result += [
                self._to_member(by_id[r["user_id"]], r)
                for r in rows
                if r["user_id"] in by_id
            ]
        return result

    # ---------- 管理 ----------

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        await self._api("DELETE", f"channels/{ctx.group_id}/members/{uid}")

    async def leave(self, ctx: Ctx) -> None:
        await self._api("DELETE", f"channels/{ctx.group_id}/members/me")

    async def admin(self, ctx: Ctx, uid: str, enable: bool) -> None:
        await self._api(
            "PUT",
            f"channels/{ctx.group_id}/members/{uid}/schemeRoles",
            {"scheme_admin": enable, "scheme_user": True},
        )

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        await self._api("DELETE", f"posts/{message_id}")

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        try:
            data = await self._api(
                "GET", f"channels/{ctx.group_id}/posts?per_page={min(limit, 200)}"
            )
        except OpError:
            return None
        posts = data.get("posts") or {}
        return [
            (pid, str(posts[pid].get("user_id") or ""))
            for pid in data.get("order") or []
            if pid in posts and not posts[pid].get("type")
        ]

    async def records(self, ctx: Ctx, since: int, limit: int) -> list[Record] | None:
        try:
            data = await self._api(
                "GET", f"channels/{ctx.group_id}/posts?since={since * 1000}"
            )
        except OpError:
            return None
        rows = [
            Record(
                str(p["user_id"]),
                "",
                to_int(p.get("create_at")) // 1000,
                str(p.get("message") or ""),
                0,
                str(p["id"]),
                str(p.get("root_id") or ""),
            )
            for p in (data.get("posts") or {}).values()
            # 改过或删掉的旧消息也会返回；机器人发的带有标记
            if not p.get("type")
            and not p.get("delete_at")
            and not (p.get("props") or {}).get("from_bot")
            and p.get("user_id") != self.inst.bot_self_id
        ]
        rows = [x for x in rows if x.at > since]
        return sorted(rows, key=lambda x: x.at)[-limit:]

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        client = self.inst.client
        session = await client.ensure_session()
        url = f"{client.base_url}/api/v4/users/{uid}/image"
        async with session.get(url, headers=client._headers()) as resp:
            if resp.status != 200:
                return b""
            return await resp.content.read(MAX_AVATAR)

    async def essence(self, ctx: Ctx, message_id: str, enable: bool) -> None:
        await self._api("POST", f"posts/{message_id}/{'pin' if enable else 'unpin'}")

    async def essence_list(self, ctx: Ctx) -> list[str]:
        data = await self._api("GET", f"channels/{ctx.group_id}/pinned")
        result = []
        for pid in data.get("order") or []:
            post = data["posts"][pid]
            when = to_int(post.get("create_at")) // 1000
            day = clock.local(when).strftime("%Y-%m-%d") if when else ""
            text = brief(post.get("message") or "[消息]", 80)
            result.append(f"{day} {text}".strip())
        return result

    async def rename(self, ctx: Ctx, name: str) -> None:
        body = {"display_name": name[:64]}
        await self._api("PUT", f"channels/{ctx.group_id}/patch", body)

    async def notice(self, ctx: Ctx, text: str, image: str) -> None:
        if image:
            raise OpError("Mattermost 的公告不支持图片")
        body = {"channel_id": ctx.group_id, "message": text}
        post = await self._api("POST", "posts", body)
        await self._api("POST", f"posts/{post['id']}/pin")

    async def notice_list(self, ctx: Ctx) -> list[str]:
        return await self.essence_list(ctx)
