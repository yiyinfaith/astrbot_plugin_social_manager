"""违禁词与刷屏检测。"""

from __future__ import annotations

import json
import re
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from .. import args
from ..permission import Level
from ..platforms.base import BaseOps, Ctx, OpError

if TYPE_CHECKING:
    from ..app import App, Call


class GuardService:
    def __init__(self, app: App) -> None:
        self.app = app
        self._builtin: re.Pattern[str] | None = None
        self._custom: dict[tuple[str, ...], re.Pattern[str]] = {}
        self._times: dict[tuple[str, str, str, str], deque[float]] = {}
        self._muted: dict[tuple[str, str, str, str], float] = {}

    def handlers(self) -> dict[str, Any]:
        return {
            "ban_words": self.cmd_ban_words,
            "builtin_words": self.cmd_builtin_words,
            "word_ban_time": self.cmd_word_ban_time,
            "spam_ban_time": self.cmd_spam_ban_time,
        }

    # ---------- 词库 ----------

    @staticmethod
    def _compile(words: list[str]) -> re.Pattern[str]:
        parts = sorted({w.lower() for w in words if w}, key=len, reverse=True)
        return re.compile("|".join(map(re.escape, parts)) or r"(?!)")

    def builtin(self) -> re.Pattern[str]:
        if self._builtin is None:
            path = self.app.plugin_dir / "SensitiveLexicon.json"
            try:
                words = json.loads(path.read_text(encoding="utf-8"))["words"]
            except (OSError, ValueError, KeyError) as exc:
                logger.error("[群管] 读取内置词库失败：%s", exc)
                words = []
            self._builtin = self._compile(words)
        return self._builtin

    def custom(self, words: list[str]) -> re.Pattern[str]:
        key = tuple(words)
        if key not in self._custom:
            if len(self._custom) > 200:
                self._custom.clear()
            self._custom[key] = self._compile(words)
        return self._custom[key]

    # ---------- 检测 ----------

    async def inspect(
        self, ops: BaseOps, ctx: Ctx, event: Any, command: str | None
    ) -> None:
        caps = ops.caps_for(ctx)
        if not caps & {"recall", "mute"}:
            return
        data = self.app.store.peek(ctx.platform_id, ctx.group_id, "guard")
        uid = str(event.get_sender_id() or "")
        if not uid or event.is_admin():
            return
        spam = (
            data["spamming_ban_time"] > 0
            and "mute" in caps
            and self._is_spam(ctx, uid, data["spamming_ban_time"])
        )
        text = args.plain_text(event, ops.strip_mentions).lower()
        word = self._match(data, text)
        if not spam and not word:
            return
        # 管理员和群主不受限制；放在命中之后查，平时不产生接口请求
        level = await self.app.cached_level(ops, ctx, event, uid)
        if level <= Level.ADMIN:
            return
        if command == "ban_words" and level <= self.app.required(ctx, "word_ban"):
            # 有权设置禁词的人，指令里必然会写到这些词
            word = None
            if not spam:
                return
        if word:
            await self._punish_word(ops, ctx, event, uid, data, word)
        if spam:
            await self._punish_spam(ops, ctx, event, uid, data["spamming_ban_time"])
        # 命中后不再交给其他插件和大模型处理
        event.stop_event()

    def _match(self, data: dict[str, Any], text: str) -> str | None:
        if not text:
            return None
        if data["custom_ban_words"] and (
            found := self.custom(data["custom_ban_words"]).search(text)
        ):
            return found.group(0)
        if data["builtin_ban"] and (found := self.builtin().search(text)):
            return found.group(0)
        return None

    async def _punish_word(
        self,
        ops: BaseOps,
        ctx: Ctx,
        event: Any,
        uid: str,
        data: dict[str, Any],
        word: str,
    ) -> None:
        caps = ops.caps_for(ctx)
        logger.info("[群管] 群 %s 的 %s 触发违禁词「%s」", ctx.group_id, uid, word)
        if "recall" in caps and (mid := ops.message_id(event)):
            try:
                await ops.recall(ctx, mid)
            except OpError as exc:
                logger.warning("[群管] 撤回违禁消息失败：%s", exc)
        if data["word_ban_time"] > 0 and "mute" in caps:
            try:
                await ops.mute(ctx, uid, data["word_ban_time"])
            except OpError as exc:
                logger.warning("[群管] 违禁词禁言失败：%s", exc)

    def _is_spam(self, ctx: Ctx, uid: str, ban_time: int) -> bool:
        """连续若干条消息的间隔都小于阈值。按机器人分开计数，避免多号重复累加。"""
        key = (ctx.platform_id, ctx.self_id, ctx.group_id, uid)
        now = time.monotonic()
        if now < self._muted.get(key, 0):
            return False
        settings = self.app.store.settings()
        count = max(2, int(settings["spam_count"]))
        interval = float(settings["spam_interval"])
        times = self._times.get(key)
        if times is None or times.maxlen != count:
            times = self._times[key] = deque(times or (), maxlen=count)
        if times and now - times[-1] >= interval:
            times.clear()
        times.append(now)
        if len(times) < count:
            return False
        times.clear()
        self._muted[key] = now + min(ban_time, 60)
        return True

    async def _punish_spam(
        self, ops: BaseOps, ctx: Ctx, event: Any, uid: str, seconds: int
    ) -> None:
        try:
            await ops.mute(ctx, uid, seconds)
        except OpError as exc:
            logger.warning("[群管] 刷屏禁言失败：%s", exc)
            return
        name = event.get_sender_name() or uid
        await event.send(
            event.plain_result(
                f"检测到 {name} 刷屏，已禁言 {args.format_duration(seconds)}"
            )
        )

    def prune(self) -> None:
        now = time.monotonic()
        self._times = {k: v for k, v in self._times.items() if v and now - v[-1] < 60}
        self._muted = {k: t for k, t in self._muted.items() if t > now}

    # ---------- 指令 ----------

    async def cmd_ban_words(self, call: Call) -> str:
        return await self.app.setting.words(call, "guard", "custom_ban_words", "违禁词")

    async def cmd_builtin_words(self, call: Call) -> str:
        return await self.app.setting.switch(call, "guard", "builtin_ban", "内置禁词")

    async def cmd_word_ban_time(self, call: Call) -> str:
        return await self.app.setting.duration(
            call, "guard", "word_ban_time", "禁词禁言", "命中后只撤回，不禁言"
        )

    async def cmd_spam_ban_time(self, call: Call) -> str:
        return await self.app.setting.duration(
            call, "guard", "spamming_ban_time", "刷屏禁言", "不检测刷屏"
        )
