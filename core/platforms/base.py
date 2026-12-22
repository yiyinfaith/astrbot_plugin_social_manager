"""平台操作的统一接口。

每个平台实现一个 `BaseOps` 子类，用 `caps` 声明自己真正能做的事；上层只看能力，
不关心平台名。没有声明的能力一律不会被调用，指令会直接告诉用户当前平台不支持。
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import ipaddress
import re
import socket
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, Face, File, Image, Plain, Reply
from astrbot.core.platform.astr_message_event import MessageSesion
from astrbot.core.platform.message_type import MessageType
from yarl import URL

from ..stats.store import Message as Record

# 能力键 -> 名称（能力表页面按这个顺序展示）
CAPS: dict[str, str] = {
    "events": "入群 / 退群事件",
    "kick_event": "区分被踢与主动退群",
    "join_request": "进群申请审核",
    "mute": "成员禁言",
    "mute_list": "禁言列表",
    "whole_mute": "全体禁言 / 宵禁",
    "kick": "踢人 / 拉黑",
    "recall": "撤回消息",
    "card": "修改群昵称",
    "title": "头衔",
    "admin": "设置管理员",
    "essence": "精华 / 置顶消息",
    "group_name": "修改群名",
    "portrait": "修改群头像",
    "notice": "群公告",
    "notice_delete": "删除群公告",
    "members": "成员列表",
    "clean": "清理不活跃成员",
    "files": "群文件",
    "album": "群相册",
    "leave": "退出群聊",
    "bot_events": "机器人进群、被踢等动态",
    "friends": "好友列表 / 删除好友",
    "contact_request": "好友申请 / 群邀请审核",
    "add_friend": "主动加好友",
    "share": "推荐好友和群",
    "chat_log": "抽查聊天记录",
    "profile": "查看 QQ 资料",
    "bot_name": "修改机器人昵称",
    "bot_avatar": "修改机器人头像",
    "bot_signature": "修改机器人签名",
    "bot_status": "修改机器人在线状态",
    "qzone": "QQ 空间说说",
}

# 各平台接口真正开放的能力。集中写在这里，展示能力表时就不用加载所有平台的 SDK
PLATFORM_CAPS: dict[str, frozenset[str]] = {
    "aiocqhttp": frozenset(CAPS),
    "telegram": frozenset(
        {
            "leave",
            "bot_events",
            "events",
            "kick_event",
            "join_request",
            "mute",
            "whole_mute",
            "kick",
            "recall",
            "title",
            "admin",
            "essence",
            "group_name",
            "portrait",
            "notice",
            "bot_name",
            "bot_signature",
        }
    ),
    "discord": frozenset(
        {
            "bot_name",
            "bot_avatar",
            "leave",
            "bot_events",
            "events",
            "kick_event",
            "mute",
            "mute_list",
            "whole_mute",
            "kick",
            "recall",
            "card",
            "essence",
            "group_name",
            "portrait",
            "notice",
            "members",
        }
    ),
    "slack": frozenset(
        {
            "leave",
            "events",
            "kick",
            "recall",
            "essence",
            "group_name",
            "notice",
            "members",
        }
    ),
    "lark": frozenset(
        {
            "leave",
            "events",
            "kick_event",
            "whole_mute",
            "kick",
            "recall",
            "admin",
            "essence",
            "group_name",
            "portrait",
            "notice",
            "members",
        }
    ),
    "kook": frozenset({"leave", "events", "kick", "recall", "card", "members"}),
    "mattermost": frozenset(
        {
            "leave",
            "events",
            "kick_event",
            "kick",
            "recall",
            "admin",
            "essence",
            "group_name",
            "notice",
            "members",
        }
    ),
    "satori": frozenset(
        {
            "bot_events",
            "friends",
            "contact_request",
            "events",
            "kick_event",
            "join_request",
            "mute",
            "kick",
            "recall",
            "members",
        }
    ),
    "qq_official": frozenset({"mute", "whole_mute", "kick", "recall", "essence"}),
    "line": frozenset({"leave", "events"}),
}
PLATFORM_CAPS["qq_official_webhook"] = PLATFORM_CAPS["qq_official"]

MAX_DOWNLOAD = 100 * 1024 * 1024
MAX_AVATAR = 10 * 1024 * 1024
_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")


class OpError(Exception):
    """可以直接展示给用户的操作失败原因。"""


class Unreachable(OpError):
    """没有连上平台，操作多半没有执行，可以稍后再试。"""


class Unsupported(OpError):
    def __init__(self, what: str = "这个操作") -> None:
        super().__init__(f"当前平台不支持{what}")


@dataclass
class Ctx:
    """一次群操作的目标。group_id 是配置单位，channel_id 是实际发消息的位置。"""

    platform_id: str
    group_id: str
    channel_id: str = ""
    self_id: str = ""
    event: Any = None

    @property
    def target(self) -> str:
        return self.channel_id or self.group_id


@dataclass
class Member:
    user_id: str
    nickname: str = ""
    card: str = ""
    role: str = "member"  # owner / admin / member / ""（未知）
    level: int | None = None
    join_time: int = 0
    last_sent: int | None = None
    title: str = ""

    @property
    def name(self) -> str:
        return self.card or self.nickname or self.user_id


@dataclass
class Quote:
    """被引用的消息。"""

    message_id: str
    user_id: str = ""
    name: str = ""
    text: str = ""
    chain: list[Any] = field(default_factory=list)


@dataclass
class GroupEvent:
    """平台无关的事件。

    成员：join / leave / kick / request（进群申请）
    机器人自己：bot_joined / bot_kicked / bot_left / bot_mute / bot_admin
    联系人：friend（好友申请）/ invite（群邀请）/ friend_added（已成为好友），
    此时 ctx.group_id 可能为空
    """

    kind: str
    ctx: Ctx
    user_id: str
    nickname: str = ""
    operator_id: str = ""
    operator_name: str = ""
    comment: str = ""
    flag: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


Emit = Callable[[GroupEvent], Awaitable[None]]


class BaseOps:
    """默认实现：没有任何管理接口的平台。"""

    name = ""
    caps: frozenset[str] = frozenset()
    # 配置单位是「服务器」、需要另选发送频道的平台
    has_channels = False
    # 一个平台实例能不能同时连着多个机器人账号
    multi_account = False
    # 成员接口能准确反映机器人身份时为 True，会在执行前先检查机器人是不是管理员；
    # 其他平台的权限由角色或应用授权决定，直接以接口返回为准
    strict_bot_role = False
    # 个别指令对机器人身份的要求与默认不同
    bot_levels: dict[str, str] = {}
    # 事件通过普通消息事件流下发，不需要额外挂接
    inline_events = False
    # 能设置的在线状态
    statuses: tuple[str, ...] = ()
    # 机器人账号自己的设备在私聊里用的编号 -> (图标, 名称)
    own_devices: dict[str, tuple[str, str]] = {}

    def __init__(self, inst: Any, store: Any) -> None:
        self.inst = inst
        self.store = store
        self._emit: Emit | None = None
        self._tasks: set[asyncio.Task] = set()

    # ---------- 基本信息 ----------

    @property
    def platform_id(self) -> str:
        return str(self.inst.meta().id)

    def caps_for(self, ctx: Ctx | None) -> frozenset[str]:
        """某个群实际可用的能力，默认与平台一致。"""
        return self.caps

    def context(self, event: Any) -> Ctx:
        gid = str(event.get_group_id() or "")
        return Ctx(self.platform_id, gid, gid, str(event.get_self_id() or ""), event)

    def stored_context(self, gid: str, channel: str = "") -> Ctx:
        """没有事件时（宵禁、WebUI 测试），用记录过的信息拼出上下文。"""
        info = self.store.group(self.platform_id, gid)
        return Ctx(
            self.platform_id,
            gid,
            channel or str(info.get("channel_id") or gid),
            str(info.get("self_id") or ""),
        )

    def bot_id(self, ctx: Ctx) -> str:
        """机器人自己在成员接口里的 ID。"""
        return ctx.self_id

    def own_ids(self) -> list[str]:
        """同一个平台实例连着的所有机器人账号。"""
        return []

    def is_connected(self, self_id: str) -> bool:
        """平台在运行时，这个账号是不是也连着；只有能连多个账号的平台才会不同。"""
        return True

    def message_id(self, event: Any) -> str:
        return str(event.message_obj.message_id or "")

    def record(self, event: Any) -> Record | None:
        """把群消息整理成统计用的记录；@ 写成 @[用户ID]。不是聊天消息时返回 None。"""
        text, emoji, reply = [], 0, ""
        chain = event.get_messages()
        for seg in chain:
            if isinstance(seg, Plain):
                text.append(self.strip_mentions(seg.text))
            elif isinstance(seg, At):
                text.append(f"@[{seg.qq}] " if str(seg.qq) != "all" else "@全体成员 ")
            elif isinstance(seg, Face):
                emoji += 1
            elif isinstance(seg, File):
                text.append(f"[文件: {seg.name or ''}]")
            elif isinstance(seg, Reply):
                reply = str(seg.id or "")
        uid = str(event.get_sender_id() or "")
        if not chain or not uid:
            return None
        name = str(event.get_sender_name() or "")
        body = "".join(text).strip()
        mid = self.message_id(event)
        return Record(uid, name, int(time.time()), body, emoji, mid, reply)

    def reaction(self, event: Any) -> bool:
        """是不是有人给消息加了表情回应。"""
        return False

    async def observe(self, event: Any) -> None:
        """每条群消息都会调用，用来积累平台接口查不到的信息。"""

    def quoted(self, event: Any) -> Quote | None:
        """当前消息引用的消息。"""
        for seg in event.get_messages():
            if isinstance(seg, Reply) and seg.id:
                return Quote(
                    str(seg.id),
                    str(seg.sender_id or ""),
                    str(seg.sender_nickname or ""),
                    str(seg.message_str or seg.text or ""),
                    list(seg.chain or []),
                )
        return None

    def strip_mentions(self, text: str) -> str:
        """去掉文本里平台自带的 @ 标记。"""
        return text

    async def mentions(self, event: Any) -> list[tuple[str, str]]:
        """返回消息里 @ 的用户 [(user_id, 名称)]，不含机器人和 @全体。

        认不出对应用户时 user_id 为空、名称为原文，由上层提示用户。
        """
        self_id = str(event.get_self_id())
        return [
            (str(seg.qq), str(seg.name or ""))
            for seg in event.get_messages()
            if isinstance(seg, At) and str(seg.qq) not in (self_id, "all", "")
        ]

    # ---------- 事件挂接 ----------

    def attach(self, emit: Emit) -> None:
        """挂接成员事件；可能被周期性重复调用，必须幂等。"""
        self._emit = emit

    def detach(self) -> None:
        self._emit = None
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()

    def emit(self, event: GroupEvent) -> None:
        """在后台派发事件，避免阻塞或打断平台自身的消息处理。"""
        if self._emit is not None:
            self.spawn(self._emit(event))

    def spawn(self, coro: Coroutine[Any, Any, None], fresh: bool = False) -> None:
        """跟随平台实例的后台任务，平台停用时一起取消。

        fresh 为真时不继承当前消息的上下文：宿主在里面缓存了会话配置。
        """
        context = contextvars.Context() if fresh else None
        task = asyncio.get_running_loop().create_task(coro, context=context)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def tap(self, observer: Callable[[Any], None], original: Any) -> Any:
        """在适配器的事件函数前插入观察者，观察者出错不影响适配器。"""

        async def wrapped(data: Any) -> Any:
            try:
                observer(data)
            except Exception:
                logger.exception("[社交] 解析 %s 的成员事件出错", self.name)
            return await original(data)

        return wrapped

    def inline_event(self, event: Any) -> GroupEvent | None:
        """从普通事件流里解析群事件，没有则返回 None。"""
        return None

    # ---------- 查询 ----------

    async def groups(self) -> list[dict[str, Any]] | None:
        """机器人所在的群；平台不支持列出时返回 None。"""
        return None

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        """{"name", "member_count"}，查不到时返回已记录的信息。"""
        info = self.store.group(ctx.platform_id, ctx.group_id)
        return {
            "name": info.get("name") or "",
            "member_count": info.get("member_count"),
        }

    async def group_detail(self, ctx: Ctx) -> dict[str, Any]:
        """给大模型看的群资料，平台有多少给多少。"""
        return await self.group_info(ctx)

    async def channels(self, gid: str) -> list[dict[str, str]]:
        """可选的发送频道 [{"id", "name"}]，仅 has_channels 的平台需要。"""
        return []

    async def default_channel(self, gid: str) -> str:
        """没有指定频道时，通知发到哪里。"""
        return str(self.store.group(self.platform_id, gid).get("channel_id") or gid)

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        """查询成员；不在群里或查不到时返回 None。默认走宿主的群信息接口。"""
        event = ctx.event
        if event is None:
            return None
        try:
            group = await event.get_group()
        except Exception:
            return None
        if group is None:
            return None
        nickname = next(
            (m.nickname or "" for m in group.members or [] if str(m.user_id) == uid), ""
        )
        if not nickname and uid == str(event.get_sender_id()):
            nickname = event.get_sender_name() or ""
        if group.group_owner and str(group.group_owner) == uid:
            role = "owner"
        elif uid in {str(x) for x in group.group_admins or []}:
            role = "admin"
        elif group.group_owner or group.group_admins:
            role = "member"
        else:
            role = ""
        return Member(uid, nickname, role=role)

    async def members(self, ctx: Ctx) -> list[Member]:
        raise Unsupported("查看成员列表")

    async def user_level(self, ctx: Ctx, uid: str) -> tuple[str, int | None]:
        """进群申请人的 (昵称, 等级)，等级隐藏或没有时为 None。"""
        return "", None

    # ---------- 管理操作 ----------

    async def mute(self, ctx: Ctx, uid: str, seconds: int) -> None:
        raise Unsupported("禁言")

    async def muted(self, ctx: Ctx) -> list[tuple[str, str, int]]:
        """正在禁言的成员 [(user_id, 名称, 解除时间戳)]。"""
        raise Unsupported("查看禁言列表")

    async def whole_mute(self, ctx: Ctx, enable: bool) -> None:
        raise Unsupported("全体禁言")

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        raise Unsupported("踢人")

    async def unblock(self, ctx: Ctx, uid: str) -> None:
        """从本插件黑名单移除时，同步解除平台侧封禁（如果有）。"""

    async def card(self, ctx: Ctx, uid: str, card: str) -> None:
        raise Unsupported("修改群昵称")

    async def title(self, ctx: Ctx, uid: str, title: str) -> None:
        raise Unsupported("设置头衔")

    async def admin(self, ctx: Ctx, uid: str, enable: bool) -> None:
        raise Unsupported("设置管理员")

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        raise Unsupported("撤回消息")

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        """最近消息 [(message_id, user_id)]，新的在前；None 表示平台没有接口。"""
        return None

    async def records(self, ctx: Ctx, since: int, limit: int) -> list[Record] | None:
        """这个时间之后的聊天记录，旧的在前，超过 limit 只取最近的。

        没有昵称的留空。None 表示平台没有接口。
        """
        return None

    async def essence(self, ctx: Ctx, message_id: str, enable: bool) -> None:
        raise Unsupported("精华消息")

    async def essence_list(self, ctx: Ctx) -> list[str]:
        raise Unsupported("查看精华消息")

    async def portrait(self, ctx: Ctx, image: str) -> None:
        raise Unsupported("修改群头像")

    async def rename(self, ctx: Ctx, name: str) -> None:
        raise Unsupported("修改群名")

    async def notice(self, ctx: Ctx, text: str, image: str) -> None:
        raise Unsupported("群公告")

    async def notice_list(self, ctx: Ctx) -> list[str]:
        raise Unsupported("查看群公告")

    async def notices(self, ctx: Ctx) -> list[tuple[str, str]]:
        """能单独删除的公告 [(公告 ID, 内容)]，新的在前。"""
        raise Unsupported("删除群公告")

    async def notice_delete(self, ctx: Ctx, notice_id: str) -> None:
        raise Unsupported("删除群公告")

    async def handle_request(
        self, ctx: Ctx, request: dict[str, Any], approve: bool, reason: str
    ) -> None:
        raise Unsupported("进群审核")

    async def handled_requests(self) -> set[str]:
        """已经在别处处理过的进群申请和群邀请的标识；平台不提供时为空。"""
        return set()

    async def filtered_requests(self) -> tuple[list[GroupEvent], set[str]]:
        """被平台拦下、不会推送事件的申请，以及好友申请已经完整读到的机器人账号。"""
        return [], set()

    # ---------- 群相册 ----------

    async def albums(self, ctx: Ctx) -> list[dict[str, Any]]:
        """[{"id", "name", "count"}]"""
        raise Unsupported("群相册")

    async def upload_album(self, ctx: Ctx, album: dict[str, Any], data: bytes) -> None:
        raise Unsupported("群相册")

    async def messages_until(
        self, ctx: Ctx, message_id: str, count: int
    ) -> list[tuple[str, str]]:
        """到这条消息为止最近的几条文字消息 [(user_id, 文字)]，旧的在前。"""
        raise Unsupported("读取历史消息")

    # ---------- 资料 ----------

    async def profile(self, ctx: Ctx, uid: str) -> tuple[dict, dict]:
        """(公开资料, 群成员资料)，字段名与 OneBot 一致。"""
        raise Unsupported("查看资料")

    async def send_image(self, ctx: Ctx, to_user: str, data: bytes) -> str:
        """发一张图片并返回消息 ID；to_user 为空时发到 ctx 的群。"""
        raise Unsupported("发送资料卡片")

    async def bots(self) -> list[dict[str, str]]:
        """这个平台实例上的机器人账号，元素同 bot_info。"""
        return []

    async def bot_info(self, ctx: Ctx) -> dict[str, str]:
        """{"id", "name", "avatar", "signature", "status"}；自定义状态不在 statuses 里。"""
        raise Unsupported("查看机器人资料")

    async def set_bot_name(self, ctx: Ctx, name: str) -> None:
        raise Unsupported("修改机器人昵称")

    async def set_bot_avatar(self, ctx: Ctx, data: bytes) -> None:
        raise Unsupported("修改机器人头像")

    async def set_bot_signature(self, ctx: Ctx, text: str) -> None:
        raise Unsupported("修改机器人签名")

    async def set_bot_status(self, ctx: Ctx, status: str) -> None:
        raise Unsupported("修改机器人在线状态")

    # ---------- 好友与群 ----------

    async def own_groups(self, ctx: Ctx) -> list[dict[str, Any]] | None:
        """当前这个机器人账号所在的群；同一个平台实例可能连着多个账号。"""
        rows = await self.groups()
        if rows is None:
            return None
        return [
            row
            for row in rows
            if not row.get("self_ids") or ctx.self_id in row["self_ids"]
        ]

    async def leave(self, ctx: Ctx) -> None:
        raise Unsupported("退出群聊")

    async def friends(self, ctx: Ctx) -> list[dict[str, str]]:
        """[{"id", "name"}]"""
        raise Unsupported("查看好友列表")

    async def contacts(self, ctx: Ctx) -> list[dict[str, Any]]:
        """好友，加上机器人账号自己的设备（device 为 True）。"""
        return await self.friends(ctx)

    def is_device(self, uid: str, name: str) -> bool:
        """是不是自己的设备；编号可能和别人的账号相同，名称也对得上才算。"""
        return uid in self.own_devices and self.own_devices[uid][1] == name

    def from_device(self, event: Any) -> bool:
        """这条消息是不是从机器人账号自己的设备发来的。"""
        return self.is_device(
            str(event.get_sender_id()), str(event.get_sender_name() or "")
        )

    def avatar(self, uid: str, size: int = 100) -> str:
        """能直接由账号得出的头像链接。"""
        return ""

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        """头像图片，边长不小于 size；没有时为空。"""
        url = self.avatar(uid, 100 if size <= 100 else 640)
        return await download(url, MAX_AVATAR) if url else b""

    async def delete_friend(self, ctx: Ctx, uid: str) -> None:
        raise Unsupported("删除好友")

    async def add_friend(self, ctx: Ctx, uid: str, text: str, remark: str) -> bool:
        """发起好友申请；返回 QQ 是否明确表示已接受。"""
        raise Unsupported("主动加好友")

    async def handle_contact(
        self, ctx: Ctx, request: dict[str, Any], approve: bool, text: str
    ) -> None:
        """处理好友申请（text 为备注或理由）或群邀请。"""
        raise Unsupported("审核好友申请和群邀请")

    async def share(self, ctx: Ctx, to_user: str, kind: str, target: str) -> None:
        """发送名片；kind 为 user 或 group，to_user 为空时发到 ctx 的群。"""
        raise Unsupported("推荐名片")

    async def chat_log(
        self, ctx: Ctx, kind: str, target: str, count: int
    ) -> list[dict[str, Any]]:
        """最近的聊天记录，旧的在前，元素可以直接交给 forward。"""
        raise Unsupported("抽查聊天记录")

    async def forward(
        self, ctx: Ctx, to_user: str, rows: list[dict[str, Any]], batch: int
    ) -> None:
        """合并转发到 ctx 的群，to_user 不为空时发给这个人。"""
        raise Unsupported("转发聊天记录")

    # ---------- QQ 空间 ----------

    async def zone_cookies(self, ctx: Ctx) -> str:
        """QQ 空间网页的登录凭据。"""
        raise Unsupported("QQ 空间")

    async def zone_call(self, ctx: Ctx, action: str, **params: Any) -> Any:
        """协议端自带的说说接口。"""
        raise Unsupported("QQ 空间")

    # ---------- 群发 ----------

    async def deliver(self, ctx: Ctx, to_user: str, chain: list[Any]) -> str:
        """发一条消息并返回编号，平台不给编号时为空；to_user 为空时发到 ctx 的群。"""
        if not to_user:
            await self.send(ctx, chain)
            return ""
        await self.inst.send_by_session(
            MessageSesion(self.platform_id, MessageType.FRIEND_MESSAGE, to_user),
            MessageChain(chain=chain),
        )
        return ""

    async def relay(self, ctx: Ctx, to_user: str, quote: Quote) -> str:
        """把引用的消息原样发到别处，返回值同 deliver。"""
        chain = [x for x in quote.chain if not isinstance(x, Reply)]
        if not chain and quote.text:
            chain = [Plain(quote.text)]
        if not chain:
            raise OpError("读不到引用的消息")
        return await self.deliver(ctx, to_user, chain)

    async def latest(
        self, ctx: Ctx, to_user: str, count: int
    ) -> list[dict[str, str]] | None:
        """会话里最近的消息 [{"message_id", "user_id"}]；None 表示平台没有接口。"""
        return None

    # ---------- 发送 ----------

    async def send(self, ctx: Ctx, chain: list[Any]) -> None:
        await self.inst.send_by_session(
            MessageSesion(ctx.platform_id, MessageType.GROUP_MESSAGE, ctx.target),
            MessageChain(chain=chain),
        )

    def at(self, uid: str, name: str) -> Any:
        return At(qq=uid, name=name)

    async def send_private(self, uid: str, text: str, self_id: str = "") -> None:
        await self.inst.send_by_session(
            MessageSesion(self.platform_id, MessageType.FRIEND_MESSAGE, uid),
            MessageChain(chain=[Plain(text)]),
        )


# ---------- 公共工具 ----------


def is_id(value: Any) -> bool:
    """纯 ASCII 数字的 ID；str.isdigit() 会放过「²」这类 int() 解析不了的字符。"""
    text = str(value)
    return text.isascii() and text.isdigit()


_REF = re.compile(r"[\w.:@-]{1,128}")


def is_ref(value: Any) -> bool:
    """模型给的用户或消息 ID：各平台的 ID 只含字母数字和 ._:@-，
    带 / ? # 的会被拼进接口路径，访问到别的接口。"""
    text = str(value)
    return bool(_REF.fullmatch(text)) and ".." not in text


def is_http(value: str) -> bool:
    return bool(re.match(r"https?://", value or "", re.I))


async def ensure_public(url: str) -> None:
    """拒绝指向内网的地址，避免被诱导访问服务器内部服务。"""
    host = urlsplit(url).hostname
    if not host:
        raise OpError("图片或文件链接无效")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, None, type=socket.SOCK_STREAM
        )
    except OSError:
        raise OpError("链接的域名无法解析") from None
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%")[0])
        # 198.18.0.0/15 是代理软件 fake-ip 模式返回的占位地址，不是真实内网
        if not address.is_global and address not in _FAKE_IP:
            raise OpError("不允许访问内网地址")


async def download(url: str, limit: int = MAX_DOWNLOAD, public: bool = False) -> bytes:
    """下载文件；public=True 时（来自用户或模型的链接）逐跳校验目标不在内网。"""
    try:
        return await _download(url, limit, public)
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        raise OpError(f"下载失败（{type(exc).__name__}）") from exc


async def _download(url: str, limit: int, public: bool) -> bytes:
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        for _ in range(5):
            if not is_http(url):
                raise OpError("只支持 http(s) 链接")
            if public:
                await ensure_public(url)
            async with session.get(url, allow_redirects=not public) as resp:
                if public and resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        raise OpError(f"下载失败：HTTP {resp.status}")
                    url = str(resp.url.join(URL(location)))
                    continue
                if resp.status != 200:
                    raise OpError(f"下载失败：HTTP {resp.status}")
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    data += chunk
                    if len(data) > limit:
                        raise OpError("文件过大")
                return bytes(data)
    raise OpError("下载失败：重定向次数过多")


async def fetch_public(url: str) -> str:
    """下载模型给出的链接并转成 base64；必须在这里下完，之后再按链接读取会绕过校验。"""
    data = await download(url, public=True)
    return f"base64://{base64.b64encode(data).decode()}"


async def read_media(source: str, public: bool = False) -> bytes:
    """读取图片/文件内容：http(s) 链接、base64:// 或本机路径。"""
    if is_http(source):
        return await download(source, public=public)
    if source.startswith("base64://"):
        return base64.b64decode(source[9:])
    if source.startswith("file://"):
        source = await Image(file=source).convert_to_file_path()
    path = Path(source)
    if not await asyncio.to_thread(path.is_file):
        raise OpError("文件不存在")
    return await asyncio.to_thread(path.read_bytes)


async def read_image(source: str) -> bytes:
    """读取消息里的图片。QQ 的图片服务器有时握不上 HTTPS，这时改用 HTTP 再试。"""
    try:
        return await read_media(source)
    except OpError:
        if not source.lower().startswith("https://"):
            raise
        return await read_media("http://" + source[len("https://") :])


def brief(text: Any, limit: int = 60) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
