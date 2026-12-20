"""定时任务等后台唤醒：在哪个群执行，算谁的。

AstrBot 唤醒机器人时只给会话编号，没有群号；发送者写的也是会话编号，不是创建任务的人。
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from ..platforms.base import BaseOps, Ctx
from ..store import CHAT_PREFIX

if TYPE_CHECKING:
    from ..app import App

# AstrBot 自带的定时任务工具
CRON_TOOL = "future_task"
# 一次性任务在执行的同时就被删除，查不到后再留一会儿
KEEP_SECONDS = 3600
# 后台唤醒的事件里，机器人账号填的是这个
NO_BOT = "astrbot"


def is_wakeup(event: Any) -> bool:
    return getattr(event, "event_kind", "message") != "message"


class ScheduleService:
    def __init__(self, app: App) -> None:
        self.app = app
        # 任务编号 -> (最近一次见到的时间, 创建者账号)
        self._creators: dict[str, tuple[float, str]] = {}

    async def sync(self) -> None:
        """记下每个定时任务是谁创建的。"""
        manager = getattr(self.app.context, "cron_manager", None)
        if manager is None:
            return
        try:
            jobs = await manager.list_jobs("active_agent")
        except Exception as exc:
            logger.debug("[社交] 读取定时任务失败：%s", exc)
            return
        now = time.monotonic()
        for job in jobs:
            payload = job.payload if isinstance(job.payload, dict) else {}
            if sender := str(payload.get("sender_id") or ""):
                self._creators[str(job.job_id)] = (now, sender)
        self._creators = {
            k: v for k, v in self._creators.items() if now - v[0] < KEEP_SECONDS
        }

    async def actor(self, event: Any) -> str:
        """这次操作算谁的；定时任务算创建它的人，查不到时为空。"""
        sender = str(event.get_sender_id() or "")
        if not is_wakeup(event):
            return sender
        if event.is_private_chat():
            return self.chat_user(event)
        if getattr(event, "source", "") == "cron":
            job = str(getattr(event, "source_id", None) or "")
            if job not in self._creators:
                await self.sync()
            return self._creators.get(job, (0.0, ""))[1]
        # 后台任务和子代理带着原来的发言人，其他情况填的是会话编号
        return "" if sender == event.unified_msg_origin.split(":", 2)[-1] else sender

    def chat_user(self, event: Any) -> str:
        """私聊对方的账号。"""
        if is_wakeup(event):
            account = self.app.billing.account_of(event.unified_msg_origin)
            if account and account[1].startswith(CHAT_PREFIX):
                return account[1].removeprefix(CHAT_PREFIX)
        return str(event.get_sender_id() or "")

    def is_private(self, event: Any) -> bool:
        if is_wakeup(event):
            return event.is_private_chat()
        return event.is_private_chat() or not event.get_group_id()

    def place(self, ops: BaseOps, event: Any) -> Ctx:
        """在哪里执行。"""
        if not is_wakeup(event):
            return ops.context(event)
        me = str(event.get_self_id() or "")
        if me == NO_BOT:
            ids = ops.own_ids()
            me = ids[0] if len(ids) == 1 else ""
        umo = event.unified_msg_origin
        account = self.app.billing.account_of(umo)
        if event.is_private_chat() or account is None:
            return Ctx(ops.platform_id, "", "", me, event)
        gid, sid = account[1], umo.split(":", 2)[-1]
        # 开了会话隔离时，编号前面还带着发言人
        conf = self.app.context.get_config(umo=umo).get("platform_settings") or {}
        if conf.get("unique_session") and gid != sid:
            sid = sid.rpartition("_")[2]
        # 有频道的平台，会话编号是频道；Telegram 的话题写成「群号#话题」
        channel = sid if ops.has_channels or sid.startswith(f"{gid}#") else ""
        ctx = ops.stored_context(gid, channel)
        return Ctx(ops.platform_id, gid, ctx.channel_id, me or ctx.self_id, event)
