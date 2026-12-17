"""私聊：要不要回应、违禁词与刷屏。

私聊里撤不回别人的消息，也没有禁言，能做的是不回应：拦下消息，不交给其他插件和大模型。
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from .. import args, clock
from ..platforms.base import BaseOps, Ctx
from ..store import chat_scope
from .curfew import in_window

if TYPE_CHECKING:
    from ..app import App

# 对同一个人，这么久之内只提示一次
HINT_SECONDS = 600
# 好友列表的缓存；列表里找不到人时隔一会儿就重新查，免得刚加上的好友被当成陌生人
FRIENDS_SECONDS = 600
FRIENDS_RETRY = 30
FRIENDS_TIMEOUT = 5


class ChatService:
    def __init__(self, app: App) -> None:
        self.app = app
        self._hinted: dict[tuple[str, str], float] = {}
        self._friends: dict[tuple[str, str], tuple[float, set[str]]] = {}

    def exempt(self, pid: str, uid: str) -> bool:
        """审批员和机器人管理员不受限制，否则可能把自己关在外面。"""
        return self.app.contact.is_auditor(pid, uid)

    async def inspect(self, ops: BaseOps, ctx: Ctx, event: Any) -> None:
        pid, uid = ctx.platform_id, str(event.get_sender_id() or "")
        if not uid or uid == ctx.self_id or uid in ops.own_devices:
            return
        if not event.get_messages():
            return
        store = self.app.store
        await store.touch_chat(pid, uid, str(event.get_sender_name() or ""))
        if event.is_admin() or self.exempt(pid, uid):
            return
        if store.paused_until(pid, uid):
            event.stop_event()
            return
        if await self._refused(ops, ctx, uid):
            event.stop_event()
            text = store.peek(pid, chat_scope(uid), "chat")["text"].strip()
            if text and self._first_hint(pid, uid):
                await self._say(event, text)
            return
        await self._guard(ops, ctx, event, uid)

    async def _refused(self, ops: BaseOps, ctx: Ctx, uid: str) -> bool:
        store, pid, scope = self.app.store, ctx.platform_id, chat_scope(uid)
        data = store.peek(pid, scope, "chat")
        if not data["enabled"]:
            return True
        if data["quiet"] and in_window(
            clock.now().strftime("%H:%M"), data["start"], data["end"]
        ):
            return True
        # 给这个人单独设置过就以「回应私聊」为准，不再看是不是好友
        if not data["friend_only"] or "chat" in store.own_sections(pid, scope):
            return False
        return not await self._is_friend(ops, ctx, uid)

    async def _is_friend(self, ops: BaseOps, ctx: Ctx, uid: str) -> bool:
        """平台不提供好友列表或查询失败时当作好友，宁可回应。"""
        if "friends" not in ops.caps:
            return True
        key, now = (ctx.platform_id, ctx.self_id), time.monotonic()
        at, known = self._friends.get(key, (None, set()))
        if at is not None:
            if uid in known and now - at < FRIENDS_SECONDS:
                return True
            if now - at < FRIENDS_RETRY:
                return uid in known
        try:
            rows = await asyncio.wait_for(ops.friends(ctx), FRIENDS_TIMEOUT)
        except Exception as exc:
            logger.warning("[社交] 获取好友列表失败，照常回应私聊：%s", exc)
            return True
        known = {row["id"] for row in rows}
        self._friends[key] = (now, known)
        return uid in known

    def forget_friends(self, pid: str) -> None:
        """好友有变化时清掉缓存。"""
        self._friends = {k: v for k, v in self._friends.items() if k[0] != pid}

    async def _guard(self, ops: BaseOps, ctx: Ctx, event: Any, uid: str) -> None:
        pid, guard = ctx.platform_id, self.app.guard
        data = self.app.store.peek(pid, chat_scope(uid), "chat_guard")
        seconds = data["spamming_ban_time"]
        spam = seconds > 0 and guard.is_spam(ctx, uid, seconds)
        text = args.plain_text(event, ops.strip_mentions).lower()
        word = guard.match(data, text)
        if not spam and not word:
            return
        event.stop_event()
        if spam:
            reason = "消息发得太快了"
        else:
            reason, seconds = "消息里有违禁词", data["word_ban_time"]
            logger.info("[社交] 私聊 %s 触发违禁词「%s」", uid, word)
        if seconds > 0:
            await self.app.store.touch_chat(pid, uid, paused=int(time.time()) + seconds)
            reason += f"，{args.format_duration(seconds)}内不再回应"
        if data["notice"]:
            await self._say(event, reason)

    def _first_hint(self, pid: str, uid: str) -> bool:
        now = time.monotonic()
        self._hinted = {k: t for k, t in self._hinted.items() if now - t < HINT_SECONDS}
        if (pid, uid) in self._hinted:
            return False
        self._hinted[(pid, uid)] = now
        return True

    @staticmethod
    async def _say(event: Any, text: str) -> None:
        try:
            await event.send(event.plain_result(text))
        except Exception as exc:
            logger.warning("[社交] 私聊提示发送失败：%s", exc)
