"""飞书 / Lark。"""

from __future__ import annotations

import io
import json
from typing import Any

import lark_oapi as lark
from astrbot.api import logger
from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody
from lark_oapi.api.im.v1.processor import (
    P2ImChatMemberUserAddedV1Processor,
    P2ImChatMemberUserDeletedV1Processor,
    P2ImChatMemberUserWithdrawnV1Processor,
)
from lark_oapi.core.enum import AccessTokenType, HttpMethod

from .. import clock
from .base import (
    MAX_AVATAR,
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    Record,
    brief,
    download,
    read_media,
    to_int,
)

# 事件 -> (处理器类, 事件种类)；deleted 既可能是主动退群也可能是被移出，按操作者区分
_EVENTS = {
    "p2.im.chat.member.user.added_v1": (P2ImChatMemberUserAddedV1Processor, "join"),
    "p2.im.chat.member.user.deleted_v1": (
        P2ImChatMemberUserDeletedV1Processor,
        "leave",
    ),
    "p2.im.chat.member.user.withdrawn_v1": (
        P2ImChatMemberUserWithdrawnV1Processor,
        "kick",
    ),
}


class LarkOps(BaseOps):
    name = "lark"
    caps = PLATFORM_CAPS["lark"]

    def __init__(self, inst: Any, store: Any) -> None:
        super().__init__(inst, store)
        self._mine: dict[str, Any] = {}
        self._webhook_patched = False

    @staticmethod
    async def _call(coro: Any) -> Any:
        """SDK 不处理网络异常，换取令牌失败时也是直接抛出。"""
        try:
            return await coro
        except Exception as exc:
            logger.debug("[社交] 飞书接口调用失败", exc_info=True)
            raise OpError(f"连接飞书失败（{type(exc).__name__}）") from exc

    async def _api(
        self,
        method: str,
        path: str,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        service: str = "im/v1",
    ) -> dict[str, Any]:
        request = (
            lark.BaseRequest.builder()
            .http_method(HttpMethod[method])
            .uri(f"/open-apis/{service}/{path}")
            .token_types({AccessTokenType.TENANT})
            .queries([(k, str(v)) for k, v in (query or {}).items() if v])
            .body(body)
            .build()
        )
        resp = await self._call(self.inst.lark_api.arequest(request))
        if not resp.success():
            raise OpError(f"飞书返回错误 {resp.code}：{brief(resp.msg, 100)}")
        try:
            return json.loads(resp.raw.content).get("data") or {}
        except (ValueError, AttributeError):
            return {}

    async def _pages(
        self, path: str, query: dict[str, Any], limit: int = 10000
    ) -> list[dict]:
        rows: list[dict] = []
        token = ""
        while len(rows) < limit:
            data = await self._api("GET", path, {**query, "page_token": token})
            rows += data.get("items") or []
            token = data.get("page_token") or ""
            if not data.get("has_more") or not token:
                break
        return rows

    # ---------- 事件 ----------

    def _table(self) -> dict[str, Any] | None:
        handler = getattr(self.inst, "event_handler", None)
        return getattr(handler, "_processorMap", None)

    def attach(self, emit: Any) -> None:
        super().attach(emit)
        table = self._table()
        for key, (processor, kind) in _EVENTS.items():
            # 宿主或其他插件已经处理的事件不覆盖
            if table is not None and key not in table:
                table[key] = self._mine[key] = processor(self._callback(kind))
        self._attach_webhook()

    def _attach_webhook(self) -> None:
        """Webhook 模式下适配器自己分发事件，不走上面的处理器表。"""
        server = getattr(self.inst, "webhook_server", None)
        if server is None or self._webhook_patched:
            return

        def observe(data: dict[str, Any]) -> None:
            key = f"p2.{(data.get('header') or {}).get('event_type', '')}"
            if key in _EVENTS:
                processor, kind = _EVENTS[key]
                handler = processor(self._callback(kind))
                handler.do(handler.type()(data))

        server.set_callback(self.tap(observe, self.inst.handle_webhook_event))
        self._webhook_patched = True

    def detach(self) -> None:
        table = self._table()
        for key, processor in self._mine.items():
            if table is not None and table.get(key) is processor:
                del table[key]
        self._mine.clear()
        if self._webhook_patched:
            self.inst.webhook_server.set_callback(self.inst.handle_webhook_event)
            self._webhook_patched = False
        super().detach()

    def _callback(self, kind: str) -> Any:
        return lambda event: self._on_change(kind, event)

    def _on_change(self, kind: str, event: Any) -> None:
        data = event.event
        if data is None or not data.chat_id:
            return
        operator = getattr(data.operator_id, "open_id", None) or ""
        ctx = Ctx(
            self.platform_id,
            data.chat_id,
            data.chat_id,
            str(getattr(self.inst, "bot_open_id", "") or ""),
        )
        for user in data.users or []:
            uid = getattr(user.user_id, "open_id", None) or ""
            if not uid:
                continue
            by_other = bool(operator) and operator != uid
            self.emit(
                GroupEvent(
                    "kick" if kind == "leave" and by_other else kind,
                    ctx,
                    uid,
                    user.name or "",
                    operator if by_other else "",
                    extra={"group_name": data.name or ""},
                )
            )

    # ---------- 查询 ----------

    async def groups(self) -> list[dict[str, Any]] | None:
        try:
            rows = await self._pages("chats", {"page_size": 100})
        except OpError:
            return None
        return [
            {
                "id": str(c.get("chat_id")),
                "name": c.get("name") or "",
                "avatar": c.get("avatar") or "",
            }
            for c in rows
        ]

    async def _chat(self, gid: str) -> dict[str, Any]:
        return await self._api("GET", f"chats/{gid}", {"user_id_type": "open_id"})

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        try:
            data = await self._chat(ctx.group_id)
        except OpError:
            return await super().group_info(ctx)
        return {
            "name": data.get("name") or "",
            "member_count": to_int(data.get("user_count")) or None,
        }

    async def members(self, ctx: Ctx) -> list[Member]:
        chat = await self._chat(ctx.group_id)
        managers = set(chat.get("user_manager_id_list") or [])
        rows = await self._pages(
            f"chats/{ctx.group_id}/members",
            {"member_id_type": "open_id", "page_size": 100},
        )
        result = []
        for row in rows:
            uid = str(row.get("member_id") or "")
            if uid == chat.get("owner_id"):
                role = "owner"
            else:
                role = "admin" if uid in managers else "member"
            result.append(Member(uid, row.get("name") or "", role=role))
        return result

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        try:
            if uid == ctx.self_id:
                chat = await self._chat(ctx.group_id)
                bots = set(chat.get("bot_manager_id_list") or [])
                manager = bool(bots & {uid, str(getattr(self.inst, "appid", ""))})
                return Member(uid, "机器人", role="admin" if manager else "member")
            rows = await self.members(ctx)
        except OpError:
            return None
        return next((m for m in rows if m.user_id == uid), None)

    # ---------- 管理 ----------

    async def whole_mute(self, ctx: Ctx, enable: bool) -> None:
        await self._api(
            "PUT",
            f"chats/{ctx.group_id}/moderation",
            body={"moderation_setting": "only_owner" if enable else "all_members"},
        )

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        data = await self._api(
            "DELETE",
            f"chats/{ctx.group_id}/members",
            {"member_id_type": "open_id"},
            {"id_list": [uid]},
        )
        if uid in (data.get("invalid_id_list") or []):
            raise OpError("这个用户不在群里")

    async def leave(self, ctx: Ctx) -> None:
        await self._api(
            "DELETE",
            f"chats/{ctx.group_id}/members",
            {"member_id_type": "app_id"},
            {"id_list": [str(self.inst.appid)]},
        )

    async def admin(self, ctx: Ctx, uid: str, enable: bool) -> None:
        action = "add_managers" if enable else "delete_managers"
        await self._api(
            "POST",
            f"chats/{ctx.group_id}/managers/{action}",
            {"member_id_type": "open_id"},
            {"manager_ids": [uid]},
        )

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        await self._api("DELETE", f"messages/{message_id}")

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        try:
            rows = await self._pages(
                "messages",
                {
                    "container_id_type": "chat",
                    "container_id": ctx.group_id,
                    "sort_type": "ByCreateTimeDesc",
                    "page_size": 50,
                },
                limit,
            )
        except OpError:
            return None
        # 机器人自己的消息，发送者写的是应用 ID 而不是 open_id
        mine = str(getattr(self.inst, "appid", "") or "")
        result = []
        for row in rows:
            uid = str((row.get("sender") or {}).get("id") or "")
            if not row.get("deleted"):
                uid = self.bot_id(ctx) if uid and uid == mine else uid
                result.append((str(row["message_id"]), uid))
        return result[:limit]

    async def records(self, ctx: Ctx, since: int, limit: int) -> list[Record] | None:
        query = {
            "container_id_type": "chat",
            "container_id": ctx.group_id,
            "start_time": since,
            "sort_type": "ByCreateTimeDesc",
            "page_size": 50,
        }
        try:
            rows = await self._pages("messages", query, limit)
        except OpError:
            return None
        result = []
        for row in rows[:limit]:
            sender = row.get("sender") or {}
            if sender.get("sender_type") != "user" or row.get("deleted"):
                continue
            result.append(
                Record(
                    str(sender.get("id") or ""),
                    "",
                    to_int(row.get("create_time")) // 1000,
                    self._content(row),
                    int(row.get("msg_type") == "sticker"),
                    str(row["message_id"]),
                    str(row.get("parent_id") or ""),
                )
            )
        return result[::-1]

    @staticmethod
    def _content(row: dict[str, Any]) -> str:
        """消息正文；富文本把各段的文字接起来。"""
        try:
            content = json.loads((row.get("body") or {}).get("content") or "{}")
        except ValueError:
            return ""
        if not isinstance(content, dict):
            return ""
        text = str(content.get("text") or content.get("title") or "")
        for line in content.get("content") or []:
            parts = [x for x in line if isinstance(x, dict)]
            text += "\n" + "".join(
                f"@[{x['user_id']}]" if x.get("user_id") else str(x.get("text") or "")
                for x in parts
            )
        for user in row.get("mentions") or []:
            text = text.replace(str(user.get("key") or "@"), f"@[{user.get('id')}]")
        return text.strip()

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        """需要应用开通读取通讯录的权限。"""
        if not uid.startswith("ou_"):
            return b""
        data = await self._api(
            "GET", f"users/{uid}", {"user_id_type": "open_id"}, service="contact/v3"
        )
        avatar = (data.get("user") or {}).get("avatar") or {}
        url = avatar.get("avatar_240" if size <= 240 else "avatar_640") or ""
        return await download(url, MAX_AVATAR) if url else b""

    async def essence(self, ctx: Ctx, message_id: str, enable: bool) -> None:
        if enable:
            await self._api("POST", "pins", body={"message_id": message_id})
        else:
            await self._api("DELETE", f"pins/{message_id}")

    async def essence_list(self, ctx: Ctx) -> list[str]:
        data = await self._api(
            "GET", "pins", {"chat_id": ctx.group_id, "page_size": 20}
        )
        result = []
        for pin in data.get("items") or []:
            text = "[消息]"
            try:
                detail = await self._api("GET", f"messages/{pin['message_id']}")
                content = json.loads(detail["items"][0]["body"]["content"])
                text = content.get("text") or content.get("title") or text
            except (OpError, KeyError, IndexError, ValueError, AttributeError):
                pass
            when = to_int(pin.get("create_time")) // 1000
            day = clock.local(when).strftime("%Y-%m-%d") if when else ""
            result.append(f"{day} {brief(text, 80)}".strip())
        return result

    async def portrait(self, ctx: Ctx, image: str) -> None:
        request = (
            CreateImageRequest.builder()
            .request_body(
                CreateImageRequestBody.builder()
                .image_type("avatar")
                .image(io.BytesIO(await read_media(image)))
                .build()
            )
            .build()
        )
        resp = await self._call(self.inst.lark_api.im.v1.image.acreate(request))
        if not resp.success() or resp.data is None:
            raise OpError(f"上传头像失败：{brief(resp.msg, 100)}")
        body = {"avatar": resp.data.image_key}
        await self._api("PUT", f"chats/{ctx.group_id}", body=body)

    async def rename(self, ctx: Ctx, name: str) -> None:
        await self._api("PUT", f"chats/{ctx.group_id}", body={"name": name})

    async def notice(self, ctx: Ctx, text: str, image: str) -> None:
        if image:
            raise OpError("飞书的公告不支持图片")
        data = await self._api(
            "POST",
            "messages",
            {"receive_id_type": "chat_id"},
            {
                "receive_id": ctx.group_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        )
        await self._api("POST", "pins", body={"message_id": data["message_id"]})

    async def notice_list(self, ctx: Ctx) -> list[str]:
        return await self.essence_list(ctx)
