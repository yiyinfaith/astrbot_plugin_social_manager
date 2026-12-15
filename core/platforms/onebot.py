"""OneBot v11（aiocqhttp）。

同一个反向 WebSocket 可能连着多个 QQ 号，所有调用都必须带 self_id，
否则 aiocqhttp 不知道该用哪个号执行。
"""

from __future__ import annotations

import asyncio
import base64
import re
import time
from typing import Any

from aiocqhttp import ActionFailed
from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .. import clock
from . import qqpacket
from .base import (
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    Unreachable,
    brief,
    is_id,
    read_media,
    to_int,
)

# 一次最多读取的可疑好友申请
MAX_DOUBT = 50
REMARK_DELAY = 2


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

    def own_ids(self) -> list[str]:
        return self.connected_ids()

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
        if is_id(self_id):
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
            logger.debug("[社交] OneBot %s 调用失败", action, exc_info=True)
            raise Unreachable(f"协议端没有响应（{type(exc).__name__}）") from exc

    @staticmethod
    def _gid(ctx: Ctx) -> int:
        if not is_id(ctx.group_id):
            raise OpError("无效的群号")
        return int(ctx.group_id)

    @staticmethod
    def _uid(uid: str) -> int:
        if not is_id(uid):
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
        if raw["post_type"] == "request" and raw.get("request_type") == "friend":
            return self._contact_event("friend", raw, self_id, event) if uid else None
        if raw.get("notice_type") == "friend_add" and uid:
            return self._contact_event("friend_added", raw, self_id, event)
        if not gid or not uid:
            return None
        ctx = Ctx(self.platform_id, gid, gid, self_id, event)
        operator = str(raw.get("operator_id") or "")
        if operator == "0":
            operator = ""
        sub = raw.get("sub_type")
        if raw["post_type"] == "request":
            if raw.get("request_type") != "group":
                return None
            # 群友邀请别人时，有的协议端也报 invite，但会写明被邀请的是谁
            invited = str(raw.get("invited_id") or self_id)
            if sub == "invite" and invited == self_id:
                return self._contact_event("invite", raw, self_id, event)
            if sub != "add":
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
            kind = "bot_joined" if uid == self_id else "join"
            return GroupEvent(kind, ctx, uid, operator_id=operator)
        if raw.get("notice_type") == "group_decrease":
            if uid == self_id or sub in ("kick_me", "disband"):
                kicked = sub == "kick_me" or (
                    sub != "disband" and operator not in ("", self_id)
                )
                kind = "bot_kicked" if kicked else "bot_left"
                return GroupEvent(
                    kind,
                    ctx,
                    self_id,
                    operator_id=operator,
                    extra={"disband": sub == "disband"},
                )
            # 有的协议端踢人也报 leave，但会带上别人的 operator_id
            kicked = sub == "kick" or (operator and operator != uid)
            return GroupEvent(
                "kick" if kicked else "leave", ctx, uid, operator_id=operator
            )
        if uid == self_id and raw.get("notice_type") == "group_ban":
            return GroupEvent(
                "bot_mute",
                ctx,
                uid,
                operator_id=operator,
                extra={
                    "duration": 0 if sub == "lift_ban" else to_int(raw.get("duration"))
                },
            )
        if uid == self_id and raw.get("notice_type") == "group_admin":
            return GroupEvent("bot_admin", ctx, uid, extra={"enable": sub == "set"})
        return None

    def _contact_event(
        self, kind: str, raw: dict[str, Any], self_id: str, event: Any
    ) -> GroupEvent:
        gid = str(raw.get("group_id") or "") if kind == "invite" else ""
        return GroupEvent(
            kind,
            Ctx(self.platform_id, gid, gid, self_id, event),
            str(raw.get("user_id")),
            comment=str(raw.get("comment") or ""),
            flag=str(raw.get("flag") or ""),
        )

    # ---------- 查询 ----------

    async def groups(self) -> list[dict[str, Any]] | None:
        result: dict[str, dict[str, Any]] = {}
        online = self.connected_ids()
        for self_id in online:
            ctx = Ctx(self.platform_id, "", "", self_id)
            try:
                rows = _items(await self.call(ctx, "get_group_list"))
            except OpError as exc:
                logger.debug("[社交] 获取 %s 的群列表失败：%s", self_id, exc)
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
        # 机器人不在的群，有的协议端返回空名字和 0 人
        known = await super().group_info(ctx)
        info = info if isinstance(info, dict) else {}
        return {
            "name": str(info.get("group_name") or "") or known["name"],
            "member_count": info.get("member_count") or known["member_count"],
        }

    @staticmethod
    def _member(row: dict[str, Any]) -> Member:
        level = str(row.get("level") or "").strip()
        return Member(
            user_id=str(row.get("user_id") or ""),
            nickname=str(row.get("nickname") or row.get("nick") or ""),
            card=str(row.get("card") or ""),
            role=str(row.get("role") or "member"),
            level=int(level) if is_id(level) else None,
            join_time=to_int(row.get("join_time")),
            last_sent=to_int(row.get("last_sent_time")),
        )

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        if not is_id(uid):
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
        # 等级隐藏或协议端没取到时是 0，不能当成真的 0 级去拒绝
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

    async def muted(self, ctx: Ctx) -> list[tuple[str, str, int]]:
        rows = await self.call(ctx, "get_group_shut_list", group_id=self._gid(ctx))
        result = []
        for row in _items(rows):
            # 有的协议端直接返回 QQ 内部的字段名
            uid = str(row.get("user_id") or row.get("uin") or "")
            name = row.get("cardName") or row.get("nickname") or row.get("nick") or ""
            until = to_int(row.get("shut_up_time") or row.get("shutUpTime"))
            if uid and until > time.time():
                result.append((uid, str(name), until))
        return result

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
            day = clock.local(when).strftime("%Y-%m-%d") if when else ""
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
        # 协议端默认会附带「引导群成员修改群昵称」，这里关掉
        params: dict[str, Any] = {
            "group_id": self._gid(ctx),
            "content": text,
            "is_show_edit_card": 0,
        }
        if image:
            await self._with_media(ctx, image, "_send_group_notice", "image", **params)
        else:
            await self.call(ctx, "_send_group_notice", **params)

    async def notice_list(self, ctx: Ctx) -> list[str]:
        return [text for _, text in await self.notices(ctx)]

    async def notice_delete(self, ctx: Ctx, notice_id: str) -> None:
        await self.call(
            ctx, "_del_group_notice", group_id=self._gid(ctx), notice_id=notice_id
        )

    async def notices(self, ctx: Ctx) -> list[tuple[str, str]]:
        rows = _items(
            await self.call(ctx, "_get_group_notice", group_id=self._gid(ctx)),
            "notices",
        )
        result = []
        for row in rows:
            when = to_int(row.get("publish_time"))
            day = clock.local(when).strftime("%Y-%m-%d %H:%M") if when else ""
            message = row.get("message") or {}
            text = message.get("text") if isinstance(message, dict) else message
            text = str(text or "").replace("&#10;", "\n").replace("&nbsp;", " ")
            text = f"【{day} · {row.get('sender_id', '')}】\n{text.strip()}"
            result.append((str(row.get("notice_id") or ""), text))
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

    async def handled_requests(self) -> set[str]:
        result: set[str] = set()
        for self_id in self.connected_ids() or [""]:
            ctx = Ctx(self.platform_id, "", "", self_id)
            try:
                data = await self.call(ctx, "get_group_system_msg", count=100)
            except OpError:
                continue
            # 有的协议端直接返回列表，有的按进群申请和群邀请分成几组
            groups = data.values() if isinstance(data, dict) else [data]
            for row in (row for group in groups for row in _items(group)):
                if row.get("checked") is True:
                    result |= {str(row.get("flag")), str(row.get("request_id"))}
        return result - {"None", ""}

    async def filtered_requests(self) -> tuple[list[GroupEvent], set[str]]:
        events: list[GroupEvent] = []
        complete: set[str] = set()
        for self_id in self.connected_ids() or [""]:
            ctx = Ctx(self.platform_id, "", "", self_id)
            try:
                data = await self.call(
                    ctx, "get_doubt_friends_add_request", count=MAX_DOUBT
                )
            except OpError:
                pass
            else:
                rows = _items(data)
                if len(rows) < MAX_DOUBT:
                    complete.add(self_id)
                events += [e for row in rows if (e := self._doubt(ctx, row))]
            try:
                data = await self.call(ctx, "get_group_ignored_notifies")
            except OpError:
                continue
            groups = data if isinstance(data, dict) else {"": data}
            for name, group in groups.items():
                invited = "invite" in name.lower()
                events += [
                    e
                    for row in _items(group)
                    if (e := self._ignored(ctx, row, invited))
                ]
        return events, complete

    @staticmethod
    def _doubt(ctx: Ctx, row: dict[str, Any]) -> GroupEvent | None:
        """可疑好友申请。协议端有时解析不出 uid，标识只能用 QQ 号和申请时间拼。"""
        uid = str(row.get("user_id") or row.get("uin") or "")
        when = to_int(row.get("reqTime") or row.get("time"))
        if not is_id(uid):
            return None
        source = str(row.get("source") or "")
        if group := str(row.get("group_code") or "").strip("0"):
            source = f"{source}（{row['group_code']}）" if source else group
        return GroupEvent(
            "friend",
            ctx,
            uid,
            str(row.get("nick") or ""),
            comment=str(row.get("msg") or ""),
            flag=f"doubt:{ctx.self_id}:{uid}:{when}",
            extra={
                "doubt": str(row.get("flag") or row.get("uid") or uid),
                "source": source,
                "note": str(row.get("reason") or ""),
                "time": when,
            },
        )

    def _ignored(
        self, ctx: Ctx, row: dict[str, Any], invited: bool
    ) -> GroupEvent | None:
        """被过滤的进群申请或群邀请。"""
        gid = str(row.get("group_id") or "")
        flag = str(row.get("flag") or row.get("request_id") or "")
        target = str(row.get("requester_uin") or "")
        # 申请人就是机器人自己的，是别人邀请机器人进群
        invited = invited or bool(target and target == ctx.self_id)
        uid, name = str(row.get("invitor_uin") or ""), row.get("invitor_nick")
        if not invited and is_id(target) and target != "0":
            uid, name = target, row.get("requester_nick")
        if row.get("checked") or not is_id(gid) or not is_id(uid) or not flag:
            return None
        return GroupEvent(
            "invite" if invited else "request",
            Ctx(ctx.platform_id, gid, gid, ctx.self_id),
            uid,
            str(name or ""),
            comment=str(row.get("message") or ""),
            flag=flag,
            extra={"group_name": str(row.get("group_name") or "")},
        )

    # ---------- 好友与群 ----------

    async def leave(self, ctx: Ctx) -> None:
        await self.call(ctx, "set_group_leave", group_id=self._gid(ctx))

    def avatar(self, uid: str) -> str:
        return f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100" if is_id(uid) else ""

    async def friends(self, ctx: Ctx) -> list[dict[str, str]]:
        if ctx.self_id:
            return await self._friends(ctx)
        # 页面查询时没有指定是哪个号，把所有在线号的好友合在一起
        merged: dict[str, dict[str, str]] = {}
        error: OpError | None = Unreachable("没有在线的 QQ 号")
        for self_id in self.connected_ids():
            try:
                rows = await self._friends(Ctx(self.platform_id, "", "", self_id))
            except OpError as exc:
                error = exc
                break
            error = None
            for row in rows:
                merged.setdefault(row["id"], row)
        if error:
            # 只拿到一部分时也算失败，否则另一个号的好友会被当成非好友
            raise error
        return list(merged.values())

    async def _friends(self, ctx: Ctx) -> list[dict[str, str]]:
        return [
            {
                "id": str(row["user_id"]),
                "name": str(row.get("remark") or row.get("nickname") or ""),
                "avatar": self.avatar(str(row["user_id"])),
            }
            for row in _items(await self.call(ctx, "get_friend_list"), "friends")
            # 好友列表里有的协议端会带上机器人自己
            if row.get("user_id") and str(row["user_id"]) != ctx.self_id
        ]

    async def delete_friend(self, ctx: Ctx, uid: str) -> None:
        user_id = self._uid(uid)
        targets = [ctx]
        if not ctx.self_id:
            # 没有指定是哪个号时，从加了 TA 的号里删除
            targets = [
                each
                for self_id in self.connected_ids()
                for each in [Ctx(self.platform_id, "", "", self_id)]
                if any(row["id"] == uid for row in await self._friends(each))
            ]
            if not targets:
                raise OpError("TA 已经不是好友了")
        for each in targets:
            await self.call(each, "delete_friend", user_id=user_id)

    async def add_friend(self, ctx: Ctx, uid: str, text: str, remark: str) -> bool:
        if not is_id(ctx.self_id):
            raise OpError("不知道当前是哪个 QQ 号")
        packet = qqpacket.friend_request(
            int(ctx.self_id), self._uid(uid), text, remark
        ).hex()
        result = await self._send_packet(ctx, qqpacket.FRIEND_COMMAND, packet)
        if not result:
            return False
        try:
            code, message = qqpacket.friend_result(bytes.fromhex(result))
        except ValueError:
            return False
        if code:
            raise OpError(brief(message, 120) or f"QQ 拒绝了申请（{code}）")
        return True

    async def _send_packet(self, ctx: Ctx, command: str, data: str) -> str:
        """发送原始封包。只有明确是「没有这个接口」才换下一种写法，避免重复发送。"""
        for action, params in (
            ("send_packet", {"cmd": command, "data": data, "rsp": True}),
            ("send_pb", {"cmd": command, "hex": data}),
        ):
            try:
                result = await self.call(ctx, action, **params)
            except OpError as exc:
                failed = exc.__cause__
                info = getattr(failed, "result", None)
                code = info.get("retcode") if isinstance(info, dict) else None
                if to_int(code) == 1404 or re.search(
                    r"not support|unsupported|unknown action|不支持", str(exc), re.I
                ):
                    continue
                raise
            if isinstance(result, dict):
                result = result.get("hex") or result.get("data") or ""
            return result if isinstance(result, str) else ""
        raise OpError("协议端不支持发送原始封包，没法主动加好友")

    async def handle_contact(
        self, ctx: Ctx, request: dict[str, Any], approve: bool, text: str
    ) -> None:
        flag = str(request["flag"])
        if request["kind"] == "invite":
            await self.call(
                ctx,
                "set_group_add_request",
                flag=flag,
                sub_type="invite",
                approve=approve,
                reason="" if approve else text,
            )
            return
        if doubt := request.get("doubt"):
            await self.call(
                ctx, "set_doubt_friends_add_request", flag=doubt, approve=approve
            )
        else:
            await self.call(
                ctx,
                "set_friend_add_request",
                flag=flag,
                approve=approve,
                remark=text if approve else "",
            )
        if approve and text:
            if request.get("doubt"):
                # 上面的接口不带备注，而刚通过时好友关系还没同步，马上设会失败
                await asyncio.sleep(REMARK_DELAY)
            # 有的协议端会忽略上面的备注，再单独设一次
            try:
                await self.call(
                    ctx,
                    "set_friend_remark",
                    user_id=self._uid(str(request["user_id"])),
                    remark=text,
                )
            except OpError as exc:
                logger.info("[社交] 设置好友备注未成功：%s", exc)

    async def share(self, ctx: Ctx, to_user: str, kind: str, target: str) -> None:
        if not is_id(target):
            raise OpError(f"「{brief(target, 30)}」不是群号或 QQ 号")
        data = {"type": "qq" if kind == "user" else "group", "id": target}
        await self._send_to(
            ctx, to_user, "msg", message=[{"type": "contact", "data": data}]
        )

    async def _send_to(self, ctx: Ctx, to_user: str, what: str, **params: Any) -> None:
        if to_user:
            await self.call(
                ctx, f"send_private_{what}", user_id=self._uid(to_user), **params
            )
        else:
            await self.call(
                ctx, f"send_group_{what}", group_id=self._gid(ctx), **params
            )

    async def chat_log(
        self, ctx: Ctx, kind: str, target: str, count: int
    ) -> list[dict[str, Any]]:
        if kind == "user":
            data = await self.call(
                ctx, "get_friend_msg_history", user_id=self._uid(target), count=count
            )
        else:
            data = await self.call(
                ctx, "get_group_msg_history", group_id=self._uid(target), count=count
            )
        rows = _items(data, "messages")
        rows.sort(key=lambda row: to_int(row.get("time")))
        return rows[-count:]

    @classmethod
    def _node(cls, row: dict[str, Any], plain: bool = False) -> dict[str, Any]:
        """消息 -> 转发节点。收到的消息段有的不能原样发出去，换成文字说明。"""
        sender = row.get("sender") or {}
        uid = str(sender.get("user_id") or row.get("user_id") or "")
        name = str(sender.get("card") or sender.get("nickname") or uid or "未知")
        message = row.get("message")
        content: list[dict[str, Any]] = []
        if isinstance(message, str) or plain:
            content.append(cls._plain(message))
        else:
            for seg in message or []:
                if not isinstance(seg, dict):
                    continue
                kind, data = seg.get("type"), seg.get("data") or {}
                if kind in ("text", "face"):
                    content.append({"type": kind, "data": data})
                elif kind == "image" and (source := data.get("url")):
                    content.append({"type": "image", "data": {"file": source}})
                elif kind != "reply":
                    content.append(cls._plain([seg]))
        return {
            "type": "node",
            "data": {
                # 两套字段名分别对应 go-cqhttp 和 NapCat 系协议端
                "name": name,
                "uin": uid,
                "nickname": name,
                "user_id": uid,
                "content": content or [cls._plain("[消息]")],
            },
        }

    @classmethod
    def _plain(cls, message: Any) -> dict[str, Any]:
        labels = {
            "record": "[语音]",
            "video": "[视频]",
            "file": "[文件]",
            "forward": "[合并转发]",
            "json": "[卡片消息]",
            "xml": "[卡片消息]",
            "mface": "[表情]",
        }
        if isinstance(message, str):
            text = cls._text(message)
        else:
            parts = []
            for seg in message or []:
                kind = seg.get("type") if isinstance(seg, dict) else ""
                data = (seg.get("data") or {}) if isinstance(seg, dict) else {}
                if kind == "at":
                    parts.append(f"@{data.get('name') or data.get('qq') or ''} ")
                elif kind in labels:
                    parts.append(labels[kind])
                else:
                    parts.append(cls._text([seg]))
            text = "".join(parts)
        return {"type": "text", "data": {"text": text or "[消息]"}}

    async def forward(
        self, ctx: Ctx, to_user: str, rows: list[dict[str, Any]], batch: int
    ) -> None:
        for start in range(0, len(rows), max(1, batch)):
            part = rows[start : start + max(1, batch)]
            try:
                await self._send_to(
                    ctx,
                    to_user,
                    "forward_msg",
                    messages=[self._node(row) for row in part],
                )
            except OpError as exc:
                # 图片过期等原因会让整批发不出去，退回纯文字再发一次
                logger.info("[社交] 合并转发失败，改发纯文字：%s", exc)
                await self._send_to(
                    ctx,
                    to_user,
                    "forward_msg",
                    messages=[self._node(row, plain=True) for row in part],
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

    async def send_private(self, uid: str, text: str, self_id: str = "") -> None:
        # 优先用收到事件的号，不行再换其他在线的号
        online = sorted(self.connected_ids(), key=lambda x: x != self_id)
        for self_id in online or [""]:
            try:
                await self.call(
                    Ctx(self.platform_id, "", "", self_id),
                    "send_private_msg",
                    user_id=self._uid(uid),
                    # 通知里有申请人填写的内容，传字符串会把其中的 CQ 码当真
                    message=[{"type": "text", "data": {"text": text}}],
                )
                return
            except OpError as exc:
                error = exc
        raise error
