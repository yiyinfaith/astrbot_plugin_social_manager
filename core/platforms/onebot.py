"""OneBot v11（aiocqhttp）。

同一个反向 WebSocket 可能连着多个 QQ 号，所有调用都必须带 self_id，
否则 aiocqhttp 不知道该用哪个号执行。
"""

from __future__ import annotations

import asyncio
import base64
import html
import re
import time
from collections.abc import AsyncGenerator, Iterator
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
    Quote,
    Record,
    Unreachable,
    Unsupported,
    brief,
    is_id,
    read_media,
    to_int,
)

# QQ 自带的设备入口，用来给自己的设备传文件。它们没有 QQ 号，协议端用这几个
# 内部编号代替，而同号的 QQ 属于别人，所以要连名称一起认，见 BaseOps.is_device
OWN_DEVICES = {
    "2113929217": ("desktop", "我的电脑"),
    "2113929218": ("phone", "我的手机"),
    "2113929219": ("tablet", "我的Pad"),
}
# 一次最多读取的可疑好友申请
MAX_DOUBT = 50
REMARK_DELAY = 2
# 往前找文字消息时最多翻几页
HISTORY_PAGES = 5

# 在线状态 -> (status, ext_status)
STATUSES: dict[str, tuple[int, int]] = {
    "在线": (10, 0),
    "Q我吧": (60, 0),
    "离开": (30, 0),
    "忙碌": (50, 0),
    "请勿打扰": (70, 0),
    "隐身": (40, 0),
    "听歌中": (10, 1028),
    "春日限定": (10, 2037),
    "一起元梦": (10, 2025),
    "求星搭子": (10, 2026),
    "被掏空": (10, 2014),
    "今日天气": (10, 1030),
    "我crush了": (10, 2019),
    "爱你": (10, 2006),
    "恋爱中": (10, 1051),
    "好运锦鲤": (10, 1071),
    "水逆退散": (10, 1201),
    "嗨到飞起": (10, 1056),
    "元气满满": (10, 1058),
    "宝宝认证": (10, 1070),
    "一言难尽": (10, 1063),
    "难得糊涂": (10, 2001),
    "emo中": (10, 1401),
    "我太难了": (10, 1062),
    "我想开了": (10, 2013),
    "我没事": (10, 1052),
    "想静静": (10, 1061),
    "悠哉哉": (10, 1059),
    "去旅行": (10, 2015),
    "信号弱": (10, 1011),
    "出去浪": (10, 2003),
    "肝作业": (10, 2012),
    "学习中": (10, 1018),
    "搬砖中": (10, 2023),
    "摸鱼中": (10, 1300),
    "无聊中": (10, 1060),
    "timi中": (10, 1027),
    "睡觉中": (10, 1016),
    "熬夜中": (10, 1032),
    "追剧中": (10, 1021),
    "有亿点冷": (10, 2050),
    "一月你好": (10, 2053),
    "我的电量": (10, 1000),
}
# 带文字的自定义状态
CUSTOM_STATUS = 2000
BATTERY_STATUS = 1000


def _segments(message: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """消息段 (类型, 内容)；也认老协议端用的 CQ 码字符串。"""
    if not isinstance(message, str):
        for seg in message or []:
            if isinstance(seg, dict):
                data = seg.get("data")
                yield str(seg.get("type")), data if isinstance(data, dict) else {}
        return
    for part in re.split(r"(\[CQ:[^\]]*\])", message):
        if not part.startswith("[CQ:"):
            if part:
                yield "text", {"text": html.unescape(part)}
            continue
        kind, *params = part[4:-1].split(",")
        pairs = (x.partition("=") for x in params)
        yield kind, {key: html.unescape(value) for key, _, value in pairs}


def _items(data: Any, *keys: str) -> list[dict]:
    """不同协议端有的直接返回列表，有的包在对象里。"""
    if isinstance(data, dict):
        data = next((data[k] for k in keys if isinstance(data.get(k), list)), [])
    return [x for x in data or [] if isinstance(x, dict)]


class OneBotOps(BaseOps):
    name = "aiocqhttp"
    caps = PLATFORM_CAPS["aiocqhttp"]
    multi_account = True
    inline_events = True
    strict_bot_role = True
    statuses = tuple(STATUSES)
    own_devices = OWN_DEVICES

    # ---------- 调用 ----------

    def connected_ids(self) -> list[str]:
        clients = getattr(self.inst.bot, "_wsr_api_clients", None) or {}
        return [str(x) for x in clients if str(x) not in ("", "*")]

    def own_ids(self) -> list[str]:
        return self.connected_ids()

    def is_connected(self, self_id: str) -> bool:
        return self_id in self.connected_ids()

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

    async def _first(
        self, ctx: Ctx, *options: tuple[str, dict[str, Any]]
    ) -> tuple[str, Any]:
        """依次尝试各协议端的写法，返回 (用上的接口, 结果)。

        只有明确是「没有这个接口」才换下一种，避免重复执行。
        """
        for index, (action, params) in enumerate(options, 1):
            try:
                return action, await self.call(ctx, action, **params)
            except OpError as exc:
                info = getattr(exc.__cause__, "result", None)
                code = info.get("retcode") if isinstance(info, dict) else None
                missing = to_int(code) == 1404 or re.search(
                    r"unknown action|不支持的?\s*(api|接口|动作)|^(action )?(not supported|unsupported action)",
                    str(exc),
                    re.I,
                )
                if not missing:
                    raise
                if index == len(options):
                    raise Unsupported("协议端没有提供这个操作的接口") from exc
        raise Unsupported()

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
        found = False
        for self_id in self.connected_ids():
            ctx = Ctx(self.platform_id, "", "", self_id)
            try:
                rows = _items(await self.call(ctx, "get_group_list"))
            except OpError as exc:
                logger.debug("[社交] 获取 %s 的群列表失败：%s", self_id, exc)
                continue
            found = True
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
        # 一个号都没查到时不能当成没有群，否则所有群都会显示成已退出
        return list(result.values()) if found else None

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

    async def group_detail(self, ctx: Ctx) -> dict[str, Any]:
        info = await self.call(
            ctx, "get_group_info", group_id=self._gid(ctx), no_cache=True
        )
        info = info if isinstance(info, dict) else {}
        created = to_int(info.get("group_create_time"))
        return {
            **await super().group_info(ctx),
            "name": str(info.get("group_name") or ""),
            "member_count": info.get("member_count"),
            "max_member_count": info.get("max_member_count"),
            "create_time": f"{clock.local(created):%Y-%m-%d}" if created else "",
            "description": brief(
                info.get("group_description") or info.get("group_memo"), 300
            ),
            "whole_ban": bool(info.get("group_all_shut")),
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
            title=str(row.get("title") or ""),
        )

    @staticmethod
    def _in_group(row: Any) -> bool:
        """查询已退群的人时，有的协议端不报错，而是返回一份名字和时间全空的资料。"""
        keys = ("nickname", "nick", "card", "join_time", "last_sent_time")
        return (
            isinstance(row, dict)
            and bool(row.get("user_id"))
            and any(row.get(key) not in (None, "", 0, "0") for key in keys)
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
        if self._in_group(row):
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

    async def _history(self, ctx: Ctx, limit: int) -> AsyncGenerator[list[dict], None]:
        """一页一页往前读群消息，每页新的在前；第一页就读不到时抛 OpError。"""
        seen: set[str] = set()
        cursor = 0
        while len(seen) < limit:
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
                if seen:
                    break
                raise
            rows = _items(data, "messages")
            if rows and to_int(rows[0].get("time")) <= to_int(rows[-1].get("time")):
                rows.reverse()
            fresh = [r for r in rows if str(r.get("message_id")) not in seen]
            if not fresh:
                break
            seen.update(str(row.get("message_id")) for row in fresh)
            yield fresh
            cursor = to_int(fresh[-1].get("message_id"))
            if not cursor:
                break

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        result: list[tuple[str, str]] = []
        try:
            async for rows in self._history(ctx, limit):
                for row in rows:
                    uid = row.get("user_id") or (row.get("sender") or {}).get("user_id")
                    result.append((str(row.get("message_id")), str(uid or "")))
        except OpError:
            return None
        return result[:limit]

    async def records(self, ctx: Ctx, since: int, limit: int) -> list[Record] | None:
        result: list[Record] = []
        mine = set(self.own_ids())
        try:
            async for rows in self._history(ctx, limit):
                found = [x for row in rows if (x := self._record(row))]
                result += [x for x in found if x.at > since and x.user_id not in mine]
                if found and found[-1].at <= since:
                    break
        except OpError:
            return None
        return result[:limit][::-1]

    # ---------- 聊天内容 ----------

    def record(self, event: Any) -> Record | None:
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict):
            return super().record(event)
        if raw.get("post_type") not in (None, "message"):
            return None
        return self._record(raw)

    @staticmethod
    def _record(row: dict[str, Any]) -> Record | None:
        """收到的和从历史里读到的消息，整理出来的结果相同。"""
        sender = row.get("sender") or {}
        uid = str(row.get("user_id") or sender.get("user_id") or "")
        message = row.get("message")
        if not is_id(uid) or uid == "0" or not message:
            return None
        text: list[str] = []
        emoji, reply = 0, ""
        for kind, data in _segments(message):
            if kind == "text":
                text.append(str(data.get("text") or ""))
            elif kind == "at":
                qq = str(data.get("qq") or "")
                text.append("@全体成员 " if qq == "all" else f"@[{qq}] ")
            elif kind == "file":
                text.append(f"[文件: {data.get('name') or data.get('file') or ''}]")
            elif kind == "reply":
                reply = str(data.get("id") or "")
            elif kind in ("face", "mface", "dice", "rps"):
                emoji += 1
            elif kind == "image":
                sub = str(data.get("sub_type") or data.get("subType") or "0")
                emoji += sub not in ("0", "") or "表情" in str(data.get("summary"))
        return Record(
            uid,
            str(sender.get("card") or sender.get("nickname") or ""),
            to_int(row.get("time")) or int(time.time()),
            "".join(text).strip(),
            emoji,
            str(row.get("message_id") or ""),
            reply,
        )

    def reaction(self, event: Any) -> bool:
        raw = getattr(event.message_obj, "raw_message", None)
        return (
            isinstance(raw, dict)
            and raw.get("notice_type") == "group_msg_emoji_like"
            and raw.get("is_add", True) is not False
        )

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
            text = html.unescape(str(text or "")).replace("\xa0", " ")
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
        group = str(row.get("group_code") or "")
        if group.strip("0"):
            source = f"{source}（{group}）" if source else group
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

    def avatar(self, uid: str, size: int = 100) -> str:
        return f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s={size}" if is_id(uid) else ""

    async def friends(self, ctx: Ctx) -> list[dict[str, str]]:
        return [row for row in await self.contacts(ctx) if not row["device"]]

    async def contacts(self, ctx: Ctx) -> list[dict[str, Any]]:
        if ctx.self_id:
            return await self._contacts(ctx)
        # 页面查询时没有指定是哪个号，把所有在线号的好友合在一起
        merged: dict[str, dict[str, Any]] = {}
        owners: dict[str, list[str]] = {}
        error: OpError | None = Unreachable("没有在线的 QQ 号")
        for self_id in self.connected_ids():
            try:
                rows = await self._contacts(Ctx(self.platform_id, "", "", self_id))
            except OpError as exc:
                error = exc
                break
            error = None
            for row in rows:
                if not row["device"]:
                    owners.setdefault(row["id"], []).append(self_id)
                # 同一个编号，在这个号里是设备，在另一个号里可能真是好友
                if merged.get(row["id"], {"device": True})["device"]:
                    merged[row["id"]] = row
        if error:
            # 只拿到一部分时也算失败，否则另一个号的好友会被当成非好友
            raise error
        return [{**x, "self_ids": owners.get(x["id"], [])} for x in merged.values()]

    async def _contacts(self, ctx: Ctx) -> list[dict[str, Any]]:
        return [
            {
                "id": str(row["user_id"]),
                "name": str(row.get("remark") or row.get("nickname") or ""),
                "avatar": self.avatar(str(row["user_id"])),
                "device": self.is_device(
                    str(row["user_id"]), str(row.get("nickname") or "")
                ),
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
            online = self.connected_ids()
            if not online:
                raise Unreachable("没有在线的 QQ 号")
            targets = [
                each
                for self_id in online
                for each in [Ctx(self.platform_id, "", "", self_id)]
                if any(row["id"] == uid for row in await self.friends(each))
            ]
            if not targets:
                raise OpError("对方已不是好友")
        for each in targets:
            await self.call(each, "delete_friend", user_id=user_id)

    async def add_friend(self, ctx: Ctx, uid: str, text: str, remark: str) -> bool:
        if not is_id(ctx.self_id):
            raise OpError("无法确定当前使用的 QQ 号")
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
        """发送原始封包。"""
        try:
            _, result = await self._first(
                ctx,
                ("send_packet", {"cmd": command, "data": data, "rsp": True}),
                ("send_pb", {"cmd": command, "hex": data}),
            )
        except Unsupported:
            raise OpError("协议端不支持发送原始封包，无法主动加好友") from None
        if isinstance(result, dict):
            result = result.get("hex") or result.get("data") or ""
        return result if isinstance(result, str) else ""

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

    async def _send_to(self, ctx: Ctx, to_user: str, what: str, **params: Any) -> Any:
        if to_user:
            return await self.call(
                ctx, f"send_private_{what}", user_id=self._uid(to_user), **params
            )
        return await self.call(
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

    # ---------- 群相册 ----------

    async def albums(self, ctx: Ctx) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"group_id": self._gid(ctx)}
        _, data = await self._first(
            ctx, ("get_group_album_list", params), ("get_qun_album_list", params)
        )
        rows = _items(data, "album_list", "list", "data")
        # 有的协议端一次只给一页
        for _ in range(20):
            if not isinstance(data, dict) or not data.get("has_more"):
                break
            data = await self.call(
                ctx,
                "get_qun_album_list",
                **params,
                attach_info=data.get("attach_info") or "",
            )
            rows += _items(data, "album_list", "list", "data")
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            album_id = str(row.get("album_id") or row.get("id") or "")
            if album_id:
                result[album_id] = {
                    "id": album_id,
                    "name": str(row.get("name") or row.get("album_name") or ""),
                    "count": row.get("picNum") or row.get("upload_number"),
                }
        return list(result.values())

    async def upload_album(self, ctx: Ctx, album: dict[str, Any], data: bytes) -> None:
        image = f"base64://{base64.b64encode(data).decode()}"
        target = {"group_id": self._gid(ctx), "album_id": album["id"]}
        await self._first(
            ctx,
            (
                "upload_image_to_qun_album",
                {**target, "album_name": album["name"] or album["id"], "file": image},
            ),
            ("upload_group_album", {**target, "files": [image]}),
        )

    async def messages_until(
        self, ctx: Ctx, message_id: str, count: int
    ) -> list[tuple[str, str]]:
        rows: dict[str, dict[str, Any]] = {}
        names: dict[str, str] = {}
        found: list[tuple[str, str]] = []

        async def read(**params: Any) -> list[dict[str, Any]]:
            """读一页并入已有的消息，返回新的那些，旧的在前。"""
            nonlocal found
            data = await self.call(
                ctx, "get_group_msg_history", group_id=self._gid(ctx), **params
            )
            page = _items(data, "messages")
            if page and to_int(page[0].get("time")) > to_int(page[-1].get("time")):
                page.reverse()
            fresh = [x for x in page if str(x.get("message_id")) not in rows]
            merged = {str(x.get("message_id")): x for x in [*fresh, *rows.values()]}
            rows.clear()
            rows.update(sorted(merged.items(), key=lambda x: to_int(x[1].get("time"))))
            found = await self._texts(
                ctx, list(rows.values()), message_id, count, names
            )
            return fresh

        cursor = to_int(message_id)
        # 协议端逐条解析消息，一次要得多会很慢；多要一些用来跳过图片
        size = count + 10
        for _ in range(HISTORY_PAGES):
            # 翻页参数名各协议端不同，见 history
            try:
                fresh = await read(
                    count=size,
                    message_id=cursor,
                    message_seq=cursor,
                    reverseOrder=True,
                    reverse_order=True,
                )
            except Unreachable:
                raise
            except OpError:
                break
            if len(found) >= count:
                return found
            # 每页都含开头那条，比要的还少说明没有更早的了
            if len(fresh) < size - 1 or message_id not in rows:
                break
            cursor = to_int(fresh[0].get("message_id"))
        if message_id in rows and next(reversed(rows)) == message_id:
            return found
        # 不支持从指定消息往前翻的，从最新的消息里找
        for size in (100, 1000, 5000):
            if len(found) >= count:
                break
            await read(count=size)
            if len(rows) < size:
                # 已经没有更早的了
                break
        return found

    async def _texts(
        self,
        ctx: Ctx,
        rows: list[dict[str, Any]],
        message_id: str,
        count: int,
        names: dict[str, str],
    ) -> list[tuple[str, str]]:
        ids = [str(row.get("message_id")) for row in rows]
        if message_id not in ids:
            return []
        result: list[tuple[str, str]] = []
        for row in reversed(rows[: ids.index(message_id) + 1]):
            message = row.get("message")
            for seg in message if isinstance(message, list) else []:
                if not isinstance(seg, dict) or seg.get("type") != "at":
                    continue
                data = seg.get("data") or {}
                qq = str(data.get("qq") or "")
                if is_id(qq) and not data.get("name") and qq not in names:
                    who = await self.member(ctx, qq)
                    names[qq] = who.name if who else qq
            if text := self._words(message, names):
                uid = row.get("user_id") or (row.get("sender") or {}).get("user_id")
                result.append((str(uid or ""), text))
            if len(result) >= count:
                break
        return result[::-1]

    @staticmethod
    def _words(message: Any, names: dict[str, str]) -> str:
        """消息里的文字，图片等不算。"""
        if isinstance(message, str):
            return re.sub(r"\[CQ:[^\]]*\]", "", message).strip()
        parts = []
        for seg in message or []:
            kind = seg.get("type") if isinstance(seg, dict) else ""
            data = (seg.get("data") or {}) if kind else {}
            if kind == "text":
                parts.append(str(data.get("text") or ""))
            elif kind == "at":
                qq = str(data.get("qq") or "")
                name = "全体成员" if qq == "all" else names.get(qq, qq)
                parts.append(f"@{data.get('name') or name} ")
            elif kind == "file":
                parts.append(f"[文件: {data.get('name') or data.get('file') or ''}]")
        return "".join(parts).strip()

    # ---------- 资料 ----------

    async def profile(self, ctx: Ctx, uid: str) -> tuple[dict, dict]:
        user_id = self._uid(uid)
        stranger = await self.call(
            ctx, "get_stranger_info", user_id=user_id, no_cache=True
        )
        member = None
        if ctx.group_id:
            try:
                member = await self.call(
                    ctx,
                    "get_group_member_info",
                    group_id=self._gid(ctx),
                    user_id=user_id,
                    no_cache=True,
                )
            except OpError:
                # 已经不在群里
                pass
        return (
            stranger if isinstance(stranger, dict) else {},
            member if self._in_group(member) else {},
        )

    async def send_image(self, ctx: Ctx, to_user: str, data: bytes) -> str:
        image = f"base64://{base64.b64encode(data).decode()}"
        result = await self._send_to(
            ctx, to_user, "msg", message=[{"type": "image", "data": {"file": image}}]
        )
        return self._sent_id(result)

    async def bots(self) -> list[dict[str, str]]:
        return list(
            await asyncio.gather(
                *(
                    self.bot_info(Ctx(self.platform_id, "", "", self_id))
                    for self_id in self.connected_ids()
                )
            )
        )

    async def bot_info(self, ctx: Ctx) -> dict[str, str]:
        uid = self._self_id(ctx)
        try:
            info = await self.call(
                ctx, "get_stranger_info", user_id=self._uid(uid), no_cache=True
            )
        except OpError:
            info = None
        info = info if isinstance(info, dict) else {}
        status = info.get("status")
        ext = info.get("ext_status", info.get("extStatus"))
        if not isinstance(status, int) or ext is None:
            try:
                data = await self.call(ctx, "nc_get_user_status", user_id=int(uid))
            except (OpError, ValueError):
                data = None
            data = data if isinstance(data, dict) else {}
            status, ext = data.get("status"), data.get("ext_status")
        return {
            "id": uid,
            "name": str(info.get("nickname") or info.get("nick") or ""),
            # 头像地址不变，加上时间才不会一直看到换之前的
            "avatar": f"{self.avatar(uid, 640)}&t={int(time.time())}",
            "signature": str(info.get("long_nick") or info.get("longNick") or ""),
            "status": self._status_name(
                to_int(status), to_int(ext), str(info.get("customStatusDescInfo") or "")
            ),
        }

    @staticmethod
    def _status_name(status: int, ext: int, custom: str) -> str:
        if ext == CUSTOM_STATUS:
            return f"自定义：{custom}" if custom else "自定义"
        return next((k for k, v in STATUSES.items() if v == (status, ext)), "")

    async def set_bot_name(self, ctx: Ctx, name: str) -> None:
        await self.call(ctx, "set_qq_profile", nickname=name)

    async def set_bot_avatar(self, ctx: Ctx, data: bytes) -> None:
        image = f"base64://{base64.b64encode(data).decode()}"
        await self.call(ctx, "set_qq_avatar", file=image)

    async def set_bot_signature(self, ctx: Ctx, text: str) -> None:
        await self.call(ctx, "set_self_longnick", longNick=text)

    async def set_bot_status(self, ctx: Ctx, status: str) -> None:
        code, ext = STATUSES[status]
        await self.call(
            ctx,
            "set_online_status",
            status=code,
            ext_status=ext,
            battery_status=100 if ext == BATTERY_STATUS else 0,
        )

    # ---------- QQ 空间 ----------

    async def zone_cookies(self, ctx: Ctx) -> str:
        _, data = await self._first(
            ctx, ("get_cookies", {"domain": "user.qzone.qq.com"})
        )
        return str(data.get("cookies") or "") if isinstance(data, dict) else ""

    async def zone_call(self, ctx: Ctx, action: str, **params: Any) -> Any:
        _, data = await self._first(ctx, (action, params))
        return data

    # ---------- 发送 ----------

    async def send(self, ctx: Ctx, chain: list[Any]) -> None:
        message = await AiocqhttpMessageEvent._parse_onebot_json(MessageChain(chain))
        await self.call(ctx, "send_group_msg", group_id=self._gid(ctx), message=message)

    async def deliver(self, ctx: Ctx, to_user: str, chain: list[Any]) -> str:
        message = await AiocqhttpMessageEvent._parse_onebot_json(MessageChain(chain))
        return self._sent_id(await self._send_to(ctx, to_user, "msg", message=message))

    @staticmethod
    def _sent_id(result: Any) -> str:
        return str((result if isinstance(result, dict) else {}).get("message_id") or "")

    async def relay(self, ctx: Ctx, to_user: str, quote: Quote) -> str:
        mid = to_int(quote.message_id)
        if to_user:
            kind, where = "friend", {"user_id": self._uid(to_user)}
        else:
            kind, where = "group", {"group_id": self._gid(ctx)}
        try:
            _, result = await self._first(
                ctx, (f"forward_{kind}_single_msg", {**where, "message_id": mid})
            )
        except Unsupported:
            # 协议端不能转发单条消息，把内容取出来重新发
            data = await self.call(ctx, "get_msg", message_id=mid)
            message = data.get("message") if isinstance(data, dict) else None
            if not message:
                raise OpError("读不到引用的消息") from None
            if isinstance(message, list):
                message = [x for x in message if x.get("type") != "reply"]
            result = await self._send_to(ctx, to_user, "msg", message=message)
        return self._sent_id(result)

    async def latest(
        self, ctx: Ctx, to_user: str, count: int
    ) -> list[dict[str, str]] | None:
        kind, target = ("user", to_user) if to_user else ("group", ctx.group_id)
        try:
            rows = await self.chat_log(ctx, kind, target, count)
        except OpError as exc:
            logger.debug("[社交] 读取 %s 的聊天记录失败：%s", target, exc)
            return None
        return [
            {
                "message_id": str(x.get("message_id")),
                "user_id": str(
                    x.get("user_id") or (x.get("sender") or {}).get("user_id") or ""
                ),
            }
            for x in rows
        ]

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
