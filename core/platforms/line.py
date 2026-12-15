"""LINE。官方账号只能收到入群/退群事件和退出群聊，没有其他群管理接口。"""

from __future__ import annotations

from collections import deque
from typing import Any

from astrbot.api import logger

from .base import PLATFORM_CAPS, BaseOps, Ctx, GroupEvent, Member, OpError


class LineOps(BaseOps):
    name = "line"
    caps = PLATFORM_CAPS["line"]

    def __init__(self, inst: Any, store: Any) -> None:
        super().__init__(inst, store)
        self._patched = False
        self._seen: deque[str] = deque(maxlen=500)

    def attach(self, emit: Any) -> None:
        super().attach(emit)
        if self._patched:
            return
        self.inst.handle_webhook_event = self.tap(
            self._on_payload, self.inst.handle_webhook_event
        )
        self._patched = True

    def detach(self) -> None:
        if self._patched:
            self.inst.__dict__.pop("handle_webhook_event", None)
            self._patched = False
        super().detach()

    def _on_payload(self, payload: dict[str, Any]) -> None:
        for event in payload.get("events") or []:
            if not isinstance(event, dict):
                continue
            kind = {"memberJoined": "join", "memberLeft": "leave"}.get(
                str(event.get("type"))
            )
            source = event.get("source") or {}
            gid = str(source.get("groupId") or source.get("roomId") or "")
            event_id = str(event.get("webhookEventId") or "")
            if not kind or not gid or (event_id and event_id in self._seen):
                continue
            self._seen.append(event_id)
            rows = (event.get("joined") or event.get("left") or {}).get("members") or []
            ctx = Ctx(self.platform_id, gid, gid, str(self.inst.destination))
            for row in rows:
                if uid := str(row.get("userId") or ""):
                    self.emit(
                        GroupEvent(kind, ctx, uid, extra={"type": source.get("type")})
                    )

    async def leave(self, ctx: Ctx) -> None:
        kind = "room" if ctx.group_id.startswith("R") else "group"
        done = await self.inst.line_api._post_json(
            f"https://api.line.me/v2/bot/{kind}/{ctx.group_id}/leave",
            payload={},
            op_name="leave",
        )
        if not done:
            raise OpError("LINE 拒绝了这个操作")

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        kind = "room" if ctx.group_id.startswith("R") else "group"
        try:
            data = await self.inst.line_api.get_chat_member_profile(
                kind, ctx.group_id, uid
            )
        except Exception as exc:
            logger.debug("[社交] 查询 LINE 成员 %s 失败：%s", uid, exc)
            return None
        # LINE 不提供群主/管理员身份
        return (
            Member(uid, str(data.get("displayName") or ""), role="") if data else None
        )

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        info = await super().group_info(ctx)
        kind = "room" if ctx.group_id.startswith("R") else "group"
        try:
            if kind == "group":
                data = await self.inst.line_api.get_group_summary(ctx.group_id)
                info["name"] = (data or {}).get("groupName") or info["name"]
            info["member_count"] = (
                await self.inst.line_api.get_chat_member_count(kind, ctx.group_id)
                or info["member_count"]
            )
        except Exception as exc:
            logger.debug("[社交] 查询 LINE 群 %s 失败：%s", ctx.group_id, exc)
        return info
