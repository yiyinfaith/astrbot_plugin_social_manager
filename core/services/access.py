"""使用名单：哪些人、哪些群能使用机器人。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import At, AtAll
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter

from ..store import USE_GROUP, USE_USER, WHITE_SCOPES
from .schedule import is_wakeup

if TYPE_CHECKING:
    from ..app import App

# 消息刚到时是不是在对机器人说话；后面别的插件可能会改宿主的标记
_DIRECT = "social_direct"


def is_direct(event: Any) -> bool:
    """群友是不是主动找机器人：@ 它、私聊它或发指令，而不是它自己想插话。"""
    if is_wakeup(event):
        # 定时任务等后台唤醒，没有人在说话
        return False
    known = event.get_extra(_DIRECT)
    if known is not None:
        return known
    parts = event.get_messages()
    me = str(event.get_self_id())
    command = any(
        isinstance(flt, CommandFilter | CommandGroupFilter)
        for handler in event.get_extra("activated_handlers") or []
        for flt in handler.event_filters
    )
    if not parts and not (event.message_str or "").strip() and not command:
        # 「对方正在输入」之类的通知没有内容，但私聊里什么都算叫醒
        return False
    if (
        any(isinstance(x, AtAll) for x in parts)
        and not any(isinstance(x, At) and str(x.qq) == me for x in parts)
        and not event.get_extra("_consumed_wake_prefix")
    ):
        # @全体 也会叫醒机器人，但不是在找它
        return False
    return bool(event.is_at_or_wake_command) or command


class AccessService:
    def __init__(self, app: App) -> None:
        self.app = app

    def mark(self, event: Any) -> None:
        event.set_extra(_DIRECT, is_direct(event))

    def group_denied(self, pid: str, gid: str) -> bool:
        store = self.app.store
        if store.peek(pid, "", "usable")["groups"]:
            return not store.listed(pid, WHITE_SCOPES[USE_GROUP], gid)
        return store.listed(pid, USE_GROUP, gid)

    def user_denied(self, pid: str, gid: str, uid: str) -> bool:
        """黑名单里的人在哪都不能用；白名单只管私聊，群里的人由群名单决定。"""
        store = self.app.store
        if store.peek(pid, "", "usable")["users"]:
            return not gid and not store.listed(pid, WHITE_SCOPES[USE_USER], uid)
        return store.listed(pid, USE_USER, uid)

    def denied(self, event: Any, pid: str, gid: str, chat: str = "") -> bool:
        """机器人管理员和审批员不受限制，否则可能把自己关在外面。

        chat 是私聊对方的账号；定时任务里没有人在发言，只能从会话得知。
        """
        uid = chat or str(event.get_sender_id() or "")
        if self.app.is_admin(event) or self.app.contact.is_auditor(pid, uid):
            return False
        if chat and chat in self.app.superusers(event.unified_msg_origin):
            return False
        return bool(gid and self.group_denied(pid, gid)) or self.user_denied(
            pid, gid, uid
        )

    async def refuse(self, event: Any, pid: str) -> None:
        """不再交给任何插件和大模型。"""
        event.stop_event()
        data = self.app.store.peek(pid, "", "refuse")
        if data["notice"] and is_direct(event):
            await self.say(event, data["text"])

    @staticmethod
    async def say(event: Any, text: str) -> None:
        if not text.strip():
            return
        try:
            await event.send(event.plain_result(text.strip()))
        except Exception as exc:
            logger.warning("[社交] 提示发送失败：%s", exc)
