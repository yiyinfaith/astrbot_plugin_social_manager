"""OneBot v11（aiocqhttp）。

同一个反向 WebSocket 可能连着多个 QQ 号，所有调用都必须带 self_id，
否则 aiocqhttp 不知道该用哪个号执行。
"""

from __future__ import annotations

import base64
import re
from datetime import datetime
from typing import Any

from aiocqhttp import ActionFailed
from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .base import (
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    brief,
    read_media,
    to_int,
)


def _items(data: Any, *keys: str) -> list[dict]:
    """不同协议端有的直接返回列表，有的包在对象里。"""
    if isinstance(data, dict):
        data = next((data[k] for k in keys if isinstance(data.get(k), list)), [])
    return [x for x in data or [] if isinstance(x, dict)]


class OneBotOps(BaseOps):
    name = "aiocqhttp"
    caps = PLATFORM_CAPS["aiocqhttp"]
    inline_events = True
    strict_bot_role = True

    # ---------- 调用 ----------

    def connected_ids(self) -> list[str]:
        clients = getattr(self.inst.bot, "_wsr_api_clients", None) or {}
        return [str(x) for x in clients if str(x) not in ("", "*")]

    def _self_id(self, ctx: Ctx) -> str:
        """优先用事件所属的号；那个号已离线时换成同样在群里的在线号。"""
        online = self.connected_ids()
        if not online or ctx.self_id in online:
            return ctx.self_id
        known = self.store.group(ctx.platform_id, ctx.group_id).get("self_ids", [])
        return next((x for x in known if x in online), "") or (
            online[0] if len(online) == 1 else ctx.self_id
        )

    async def call(self, ctx: Ctx, action: str, **params: Any) -> Any:
        self_id = self._self_id(ctx)
        if self_id.isdigit():
            params["self_id"] = int(self_id)
        try:
            return await self.inst.bot.call_action(action, **params)
        except ActionFailed as exc:
            result = (
                exc.result if isinstance(getattr(exc, "result", None), dict) else {}
            )
            reason = result.get("wording") or result.get("message") or result.get("msg")
            raise OpError(brief(reason or "QQ 拒绝了这个操作", 120)) from exc
        except OpError:
            raise
        except Exception as exc:
            logger.debug("[群管] OneBot %s 调用失败", action, exc_info=True)
            raise OpError(f"协议端没有响应（{type(exc).__name__}）") from exc

    @staticmethod
    def _gid(ctx: Ctx) -> int:
        if not ctx.group_id.isdigit():
            raise OpError("无效的群号")
        return int(ctx.group_id)

    @staticmethod
    def _uid(uid: str) -> int:
        if not str(uid).isdigit():
            raise OpError(f"无效的 QQ 号：{uid}")
        return int(uid)

    # ---------- 事件 ----------

    def inline_event(self, event: Any) -> GroupEvent | None:
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict) or raw.get("post_type") not in (
            "notice",
            "request",
        ):
            return None
        gid, uid = str(raw.get("group_id") or ""), str(raw.get("user_id") or "")
        self_id = str(raw.get("self_id") or event.get_self_id() or "")
        if not gid or not uid:
            return None
        ctx = Ctx(self.platform_id, gid, gid, self_id, event)
        operator = str(raw.get("operator_id") or "")
        if operator == "0":
            operator = ""
        sub = raw.get("sub_type")
        if raw["post_type"] == "request":
            if raw.get("request_type") != "group" or sub != "add":
                return None
            return GroupEvent(
                "request",
                ctx,
                uid,
                comment=str(raw.get("comment") or ""),
                flag=str(raw.get("flag") or ""),
                extra={"sub_type": "add"},
            )
        if raw.get("notice_type") == "group_increase":
            if uid == self_id:
                return None
            return GroupEvent("join", ctx, uid, operator_id=operator)
        if raw.get("notice_type") == "group_decrease":
            if uid == self_id or sub in ("kick_me", "disband"):
                return GroupEvent("bot_left", ctx, uid, operator_id=operator)
            # 有的协议端踢人也报 leave，但会带上别人的 operator_id
            kicked = sub == "kick" or (operator and operator != uid)
            return GroupEvent(
                "kick" if kicked else "leave", ctx, uid, operator_id=operator
            )
        return None

    # ---------- 查询 ----------

    async def groups(self) -> list[dict[str, Any]] | None:
        result: dict[str, dict[str, Any]] = {}
        online = self.connected_ids()
        for self_id in online:
            ctx = Ctx(self.platform_id, "", "", self_id)
            try:
                rows = _items(await self.call(ctx, "get_group_list"))
            except OpError as exc:
                logger.debug("[群管] 获取 %s 的群列表失败：%s", self_id, exc)
                continue
            for row in rows:
                gid = str(row.get("group_id") or "")
                if not gid:
                    continue
                entry = result.setdefault(
                    gid,
                    {
                        "id": gid,
                        "name": str(
                            row.get("group_name") or row.get("group_remark") or ""
                        ),
                        "member_count": row.get("member_count"),
                        "avatar": f"https://p.qlogo.cn/gh/{gid}/{gid}/100",
                        "self_ids": [],
                    },
                )
                entry["self_ids"].append(self_id)
        return list(result.values()) if online else None

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        try:
            info = await self.call(ctx, "get_group_info", group_id=self._gid(ctx))
        except OpError:
            return await super().group_info(ctx)
        return {
            "name": str(info.get("group_name") or ""),
            "member_count": info.get("member_count"),
        }

    @staticmethod
    def _member(row: dict[str, Any]) -> Member:
        level = str(row.get("level") or "").strip()
        return Member(
            user_id=str(row.get("user_id") or ""),
            nickname=str(row.get("nickname") or row.get("nick") or ""),
            card=str(row.get("card") or ""),
            role=str(row.get("role") or "member"),
            level=int(level) if level.isdigit() else None,
            join_time=to_int(row.get("join_time")),
            last_sent=to_int(row.get("last_sent_time")),
        )

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        if not str(uid).isdigit():
            return None
        try:
            row = await self.call(
                ctx,
                "get_group_member_info",
                group_id=self._gid(ctx),
                user_id=int(uid),
                no_cache=True,
            )
        except OpError:
            row = None
        if isinstance(row, dict) and row.get("user_id"):
            return self._member(row)
        nickname, _ = await self.user_level(ctx, uid)
        return Member(uid, nickname, role="") if nickname else None

    async def members(self, ctx: Ctx) -> list[Member]:
        rows = _items(
            await self.call(ctx, "get_group_member_list", group_id=self._gid(ctx)),
            "members",
        )
        return [self._member(x) for x in rows if x.get("user_id")]

    async def user_level(self, ctx: Ctx, uid: str) -> tuple[str, int | None]:
        try:
            info = await self.call(ctx, "get_stranger_info", user_id=self._uid(uid))
        except OpError:
            return "", None
        if not isinstance(info, dict):
            return "", None
        nickname = str(info.get("nickname") or info.get("nick") or "")
        # 等级隐藏或协议端没取到时是 0，不能当成真的 0 级去驳回
        level = (
            0
            if info.get("isHideQQLevel")
            else max(to_int(info.get(k)) for k in ("qqLevel", "qq_level", "level"))
        )
        return nickname, level or None

    # ---------- 管理 ----------

    async def mute(self, ctx: Ctx, uid: str, seconds: int) -> None:
        await self.call(
            ctx,
            "set_group_ban",
            group_id=self._gid(ctx),
            user_id=self._uid(uid),
            duration=seconds,
        )

    async def whole_mute(self, ctx: Ctx, enable: bool) -> None:
        await self.call(
            ctx, "set_group_whole_ban", group_id=self._gid(ctx), enable=enable
        )

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        await self.call(
            ctx,
            "set_group_kick",
            group_id=self._gid(ctx),
            user_id=self._uid(uid),
            reject_add_request=block,
        )

    async def card(self, ctx: Ctx, uid: str, card: str) -> None:
        await self.call(
            ctx,
            "set_group_card",
            group_id=self._gid(ctx),
            user_id=self._uid(uid),
            card=card,
        )

    async def title(self, ctx: Ctx, uid: str, title: str) -> None:
        await self.call(
            ctx,
            "set_group_special_title",
            group_id=self._gid(ctx),
            user_id=self._uid(uid),
            special_title=title,
            duration=-1,
        )

    async def admin(self, ctx: Ctx, uid: str, enable: bool) -> None:
        await self.call(
            ctx,
            "set_group_admin",
            group_id=self._gid(ctx),
            user_id=self._uid(uid),
            enable=enable,
        )

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        if not re.fullmatch(r"-?\d+", message_id):
            raise OpError("无效的消息 ID")
        await self.call(ctx, "delete_msg", message_id=int(message_id))

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        result: list[tuple[str, str]] = []
        seen: set[str] = set()
        cursor = 0
        while len(result) < limit:
            # 各协议端翻页参数名不同：NapCat 用 message_seq/reverseOrder，
            # SnowLuma 用 message_id/reverse_order，都传上各取所需
            params: dict[str, Any] = {"count": min(200, limit)}
            if cursor:
                params.update(
                    message_id=cursor,
                    message_seq=cursor,
                    reverseOrder=True,
                    reverse_order=True,
                )
            try:
                data = await self.call(
                    ctx, "get_group_msg_history", group_id=self._gid(ctx), **params
                )
            except OpError:
                if result:
                    break
                return None
            rows = _items(data, "messages")
            if rows and to_int(rows[0].get("time")) <= to_int(rows[-1].get("time")):
                rows.reverse()
            fresh = [r for r in rows if str(r.get("message_id")) not in seen]
            if not fresh:
                break
            for row in fresh:
                mid = str(row.get("message_id"))
                seen.add(mid)
                uid = row.get("user_id") or (row.get("sender") or {}).get("user_id")
                result.append((mid, str(uid or "")))
            cursor = to_int(fresh[-1].get("message_id"))
            if not cursor:
                break
        return result[:limit]

    async def essence(self, ctx: Ctx, message_id: str, enable: bool) -> None:
        if not re.fullmatch(r"-?\d+", message_id):
            raise OpError("无效的消息 ID")
        await self.call(
            ctx,
            "set_essence_msg" if enable else "delete_essence_msg",
            message_id=int(message_id),
        )

    async def essence_list(self, ctx: Ctx) -> list[str]:
        rows = _items(
            await self.call(ctx, "get_essence_msg_list", group_id=self._gid(ctx)),
            "msg_list",
            "messages",
        )
        result = []
        for row in rows:
            when = to_int(row.get("operator_time") or row.get("sender_time"))
            day = datetime.fromtimestamp(when).strftime("%Y-%m-%d") if when else ""
            name = row.get("sender_nick") or row.get("sender_id") or "未知"
            result.append(
                f"{day} {name}：{brief(self._text(row.get('content')), 80)}".strip()
            )
        return result

    @staticmethod
    def _text(content: Any) -> str:
        if isinstance(content, str):
            return re.sub(
                r"\[CQ:(\w+)[^\]]*\]",
                lambda m: {"image": "[图片]", "video": "[视频]"}.get(m[1], ""),
                content,
            )
        labels = {"image": "[图片]", "video": "[视频]", "record": "[语音]"}
        parts = []
        for seg in content or []:
            if not isinstance(seg, dict):
                continue
            data = seg.get("data") or {}
            if seg.get("type") == "text":
                parts.append(str(data.get("text") or ""))
            else:
                parts.append(labels.get(str(seg.get("type")), ""))
        return "".join(parts) or "[消息]"

    async def portrait(self, ctx: Ctx, image: str) -> None:
        await self._with_media(
            ctx, image, "set_group_portrait", "file", group_id=self._gid(ctx)
        )

    async def _with_media(
        self, ctx: Ctx, source: str, action: str, key: str, **params: Any
    ) -> Any:
        """协议端常在别的容器里，读不到本机路径，所以统一转成 base64 再发。"""
        data = base64.b64encode(await read_media(source)).decode()
        return await self.call(ctx, action, **params, **{key: f"base64://{data}"})

    async def rename(self, ctx: Ctx, name: str) -> None:
        await self.call(ctx, "set_group_name", group_id=self._gid(ctx), group_name=name)

    async def notice(self, ctx: Ctx, text: str, image: str) -> None:
        params: dict[str, Any] = {"group_id": self._gid(ctx), "content": text}
        if image:
            await self._with_media(ctx, image, "_send_group_notice", "image", **params)
        else:
            await self.call(ctx, "_send_group_notice", **params)

    async def notice_list(self, ctx: Ctx) -> list[str]:
        rows = _items(
            await self.call(ctx, "_get_group_notice", group_id=self._gid(ctx)),
            "notices",
        )
        result = []
        for row in rows:
            when = to_int(row.get("publish_time"))
            day = (
                datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M") if when else ""
            )
            message = row.get("message") or {}
            text = message.get("text") if isinstance(message, dict) else message
            text = str(text or "").replace("&#10;", "\n").replace("&nbsp;", " ")
            result.append(f"【{day} · {row.get('sender_id', '')}】\n{text.strip()}")
        return result

    async def handle_request(
        self, ctx: Ctx, request: dict[str, Any], approve: bool, reason: str
    ) -> None:
        await self.call(
            ctx,
            "set_group_add_request",
            flag=str(request["flag"]),
            sub_type=request.get("sub_type") or "add",
            approve=approve,
            reason="" if approve else reason,
        )

    # ---------- 群文件 ----------

    async def list_files(
        self, ctx: Ctx, folder_id: str = ""
    ) -> tuple[list[dict], list[dict]]:
        if folder_id:
            data = await self.call(
                ctx,
                "get_group_files_by_folder",
                group_id=self._gid(ctx),
                folder_id=folder_id,
            )
        else:
            data = await self.call(ctx, "get_group_root_files", group_id=self._gid(ctx))
        data = data if isinstance(data, dict) else {}
        return _items(data, "folders"), _items(data, "files")

    async def make_folder(self, ctx: Ctx, name: str) -> None:
        await self.call(
            ctx,
            "create_group_file_folder",
            group_id=self._gid(ctx),
            folder_name=name,
            name=name,
            parent_id="/",
        )

    async def upload_file(
        self, ctx: Ctx, source: str, name: str, folder_id: str
    ) -> None:
        params: dict[str, Any] = {"group_id": self._gid(ctx), "name": name}
        if folder_id:
            params["folder_id"] = params["folder"] = folder_id
        await self._with_media(ctx, source, "upload_group_file", "file", **params)

    async def delete_file(self, ctx: Ctx, row: dict[str, Any]) -> None:
        params: dict[str, Any] = {
            "group_id": self._gid(ctx),
            "file_id": row["file_id"],
        }
        if row.get("busid") is not None:
            params["busid"] = row["busid"]
        await self.call(ctx, "delete_group_file", **params)

    async def delete_folder(self, ctx: Ctx, folder_id: str) -> None:
        await self.call(
            ctx, "delete_group_folder", group_id=self._gid(ctx), folder_id=folder_id
        )

    # ---------- 发送 ----------

    async def send(self, ctx: Ctx, chain: list[Any]) -> None:
        message = await AiocqhttpMessageEvent._parse_onebot_json(MessageChain(chain))
        await self.call(ctx, "send_group_msg", group_id=self._gid(ctx), message=message)

    async def send_private(self, uid: str, text: str) -> None:
        online = self.connected_ids()
        for self_id in online or [""]:
            try:
                await self.call(
                    Ctx(self.platform_id, "", "", self_id),
                    "send_private_msg",
                    user_id=self._uid(uid),
                    message=text,
                )
                return
            except OpError as exc:
                error = exc
        raise error
