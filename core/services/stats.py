"""数据统计：记录群里的发言，按时间推送发言榜和分析报告。

具体的榜单在 ranking.py，群分析和漫画在 report.py，这里是它们共用的部分。
"""

from __future__ import annotations

import asyncio
import calendar
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Image, Plain
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.astr_message_event import (
    MessageSesion,
    current_message_event,
)
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter

from .. import args, clock
from ..platforms.base import BaseOps, Ctx, OpError
from ..schema import PLUGIN_NAME
from ..stats.analysis import AnalysisError, Models
from ..stats.options import FOLLOW_PERSONA, MONTHLY, NO_PERSONA, WEEKLY
from ..stats.prompts import PROMPTS
from ..stats.render import Avatars, Renderer
from ..stats.store import Message, StatsStore
from ..store import chat_scope
from .billing import is_blocked
from .ranking import RankingService
from .report import ReportService

if TYPE_CHECKING:
    from ..app import App

# 同一个群里有几个机器人账号时只由一个计数；它这么久没收到消息就换一个
SEAT_SECONDS = 600
# 停用超过这么久，期间的聊天要重新从平台读
GAP_SECONDS = 120
ALIVE_SECONDS = 60
PRUNE_SECONDS = 3600
BATCH_SECONDS = 300
# 重启后，错过不超过这么久的定时推送会补发
LATE_SECONDS = 600


class NoModel(AnalysisError):
    """没有能用的模型，再试也没有用。"""


def is_command(event: Any, prefixes: list[str], text: str) -> bool:
    """是在给机器人发指令，不算发言。"""
    for handler in event.get_extra("activated_handlers") or []:
        if any(
            isinstance(flt, CommandFilter | CommandGroupFilter)
            for flt in handler.event_filters
        ):
            return True
    # 唤醒词可能是机器人的名字，那样的消息是在聊天；「/」这类符号开头的才是指令
    return any(
        p and text.startswith(p) and not any(c.isalnum() for c in p) for p in prefixes
    )


def due(start: datetime, end: datetime, moment: str) -> datetime | None:
    """(start, end] 之间有没有到过这个时刻。"""
    hour, minute = map(int, moment.split(":"))
    for day in (end, end - timedelta(1)):
        at = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if start < at <= end:
            return at
    return None


def on_day(push: dict[str, Any], at: datetime) -> bool:
    if push["every"] == WEEKLY:
        return at.isoweekday() == push["day"]
    if push["every"] == MONTHLY:
        # 没有这一天的月份在最后一天推送
        last = calendar.monthrange(at.year, at.month)[1]
        return at.day == min(push["day"], last)
    return True


class StatsService:
    def __init__(self, app: App) -> None:
        self.app = app
        self.store = StatsStore(app.data_dir / "stats.db")
        self.renderer = Renderer(app.render)
        self.avatars = Avatars()
        self.ranking = RankingService(self)
        self.report = ReportService(self)
        # (平台, 群) -> (负责计数的机器人账号, 最近一次收到消息)
        self._seats: dict[tuple[str, str], tuple[str, float]] = {}
        self._checked: datetime | None = None
        self._done: dict[str, float] = {}

    def handlers(self) -> dict[str, Any]:
        return {**self.ranking.handlers(), **self.report.handlers()}

    async def start(self) -> None:
        await self.store.open()
        alive = await self.store.meta("alive")
        if not alive or time.time() - float(alive) > GAP_SECONDS:
            await self.store.restart_log()

    async def stop(self) -> None:
        if self.store.is_open:
            await self.store.set_meta("alive", str(time.time()))
            if self._checked is not None:
                # 重载后从这里接着检查，已经推送过的不再推送
                await self.store.set_meta("checked", str(self._checked.timestamp()))
        await self.store.close()

    def config(self, ctx: Ctx, section: str) -> dict[str, Any]:
        return self.app.store.peek(ctx.platform_id, ctx.group_id, section)

    # ---------- 记录 ----------

    def _seated(self, ctx: Ctx) -> bool:
        """同一条消息，在群里的每个机器人账号都会收到一次。"""
        key, now = (ctx.platform_id, ctx.group_id), time.monotonic()
        holder, seen = self._seats.get(key, ("", 0.0))
        if holder not in ("", ctx.self_id) and now - seen < SEAT_SECONDS:
            return False
        self._seats[key] = (ctx.self_id, now)
        return True

    def _is_bot(self, uid: str) -> bool:
        return any(uid in ops.own_ids() for ops in self.app.ops.values())

    def logging(self, ops: BaseOps, pid: str, gid: str) -> bool:
        """平时要不要把聊天文字存下来。

        能从平台读到历史消息的，只有定时或分批分析时才需要；读不到的，从第一次
        使用群分析开始存。
        """
        data = self.app.store.peek(pid, gid, "report")
        if not data["enabled"]:
            return False
        if data["auto"] or data["incremental"]:
            return True
        return not self.has_history(ops) and self.store.logged_since(pid, gid) > 0

    @staticmethod
    def has_history(ops: BaseOps) -> bool:
        return type(ops).records is not BaseOps.records

    async def observe(self, ops: BaseOps, ctx: Ctx, event: Any, command: bool) -> None:
        """每条群消息都会经过这里，只写内存。"""
        pid, gid = ctx.platform_id, ctx.group_id
        data = self.config(ctx, "stats")
        uid = str(event.get_sender_id() or "")
        if not uid or uid == ctx.self_id or uid in data["ignore"]:
            return
        if self._is_bot(uid) or not self._seated(ctx):
            return
        message = ops.record(event)
        reaction = message is None and data["reactions"] and ops.reaction(event)
        if message is None and not reaction:
            return
        if message is None:
            name = str(event.get_sender_name() or "")
            message = Message(uid, "" if name == uid else name, int(time.time()))
        elif not message.text and not message.emoji and not event.get_messages():
            return
        text = args.plain_text(event, ops.strip_mentions)
        if command or is_command(event, self.app.prefixes(event), text):
            return
        if not reaction and self.logging(ops, pid, gid):
            self.store.log(pid, gid, message)
        if not data["enabled"]:
            return
        day = clock.now().strftime("%Y-%m-%d")
        self.store.count(pid, gid, day, message, message.emoji > 0)
        if data["milestone"] and data["milestones"]:
            total = await self.store.total(pid, gid, uid)
            if total in data["milestones"]:
                ops.spawn(self.ranking.celebrate(ops, ctx, uid, total))

    async def observe_chat(
        self, ops: BaseOps, ctx: Ctx, event: Any, command: bool
    ) -> None:
        """私聊只记每天说了多少条。"""
        pid, uid = ctx.platform_id, str(event.get_sender_id() or "")
        if not uid or uid == ctx.self_id or self._is_bot(uid):
            return
        scope = chat_scope(uid)
        if not self.app.store.peek(pid, scope, "chat_stats")["enabled"]:
            return
        message = ops.record(event)
        if message is None or not (
            message.text or message.emoji or event.get_messages()
        ):
            return
        text = args.plain_text(event, ops.strip_mentions)
        if command or is_command(event, self.app.prefixes(event), text):
            return
        day = clock.now().strftime("%Y-%m-%d")
        self.store.count(pid, scope, day, message, message.emoji > 0)

    # ---------- 定时 ----------

    def _every(self, key: str, seconds: float) -> bool:
        now = time.monotonic()
        if now - self._done.get(key, -seconds) < seconds:
            return False
        self._done[key] = now
        return True

    def _paused(self, pid: str, gid: str) -> bool:
        return self.app.access.group_denied(pid, gid)

    async def tick(self) -> None:
        await self.store.flush()
        now = clock.now()
        if self._checked is None:
            saved = await self.store.meta("checked")
            late = now - timedelta(seconds=LATE_SECONDS)
            last = clock.local(float(saved)) if saved else now
            self._checked = min(max(last, late), now)
        start, self._checked = self._checked, now
        batches = self._every("batch", BATCH_SECONDS)
        for pid, ops in list(self.app.ops.items()):
            for gid in list(self.app.store.groups(pid)):
                if not self._paused(pid, gid):
                    self._schedule(ops, gid, start, now)
                    if batches:
                        await self._maintain(ops, gid)
        if self._every("alive", ALIVE_SECONDS):
            await self.store.set_meta("alive", str(time.time()))
            await self.store.set_meta("checked", str(now.timestamp()))
        if self._every("prune", PRUNE_SECONDS):
            await self.store.prune(self.app.store.settings()["stats_keep_days"])

    def _schedule(self, ops: BaseOps, gid: str, start: datetime, now: datetime) -> None:
        pid = ops.platform_id
        data = self.app.store.peek(pid, gid, "stats")
        if data["enabled"]:
            for push in data["pushes"]:
                at = due(start, now, push["time"])
                if at and on_day(push, at):
                    ops.spawn(self.ranking.push(ops, gid, push["range"]), fresh=True)
        data = self.app.store.peek(pid, gid, "report")
        if data["enabled"] and data["auto"]:
            if any(due(start, now, x) for x in data["times"]):
                ops.spawn(self.report.push(ops, gid), fresh=True)

    async def _maintain(self, ops: BaseOps, gid: str) -> None:
        pid = ops.platform_id
        since = self.store.logged_since(pid, gid)
        if since and not self.logging(ops, pid, gid):
            # 不再需要的聊天文字马上删掉
            await self.store.drop_log(pid, gid)
            return
        data = self.app.store.peek(pid, gid, "report")
        if since and data["enabled"] and data["incremental"]:
            last = await self.store.last_batch(pid, gid)
            if await self.store.waiting(pid, gid, last) >= data["batch"]:
                ops.spawn(self.report.batch(ops, gid), fresh=True)

    def background(self, ops: BaseOps, ctx: Ctx) -> Any:
        """后台执行时代替消息的事件：用到的模型记到这个群的账上。"""
        kind = MessageType.GROUP_MESSAGE
        session = MessageSesion(ctx.platform_id, kind, ctx.target)
        event = AgentWakeupEvent(
            context=self.app.context,
            session=session,
            platform_meta=ops.inst.meta(),
            prompt="",
            source="plugin",
            source_id=PLUGIN_NAME,
        )
        if admins := self.app.superusers(str(session)):
            event.message_obj.sender.user_id = admins[0]
        current_message_event.set(event)
        return event

    # ---------- 大模型 ----------

    def _providers(self, umo: str) -> list[str]:
        """按顺序尝试的模型：设置里指定的、会话的、会话的备用模型。"""
        found = [self.app.store.settings()["stats_provider"]]
        context = self.app.context
        try:
            using = context.get_using_provider(umo=umo)
            found.append(str(using.meta().id) if using else "")
            agent = context.get_config(umo=umo).get("agent") or {}
            model = (agent.get("config") or {}).get("model") or {}
            spare = model.get("fallback_provider_ids")
            found += spare if isinstance(spare, list) else []
        except Exception as exc:
            logger.debug("[社交] 读取会话的模型失败：%s", exc)
        alive = self.app.billing.providers()
        return [x for x in dict.fromkeys(found) if x and x in alive]

    async def _persona(self, choice: str, umo: str, platform: str) -> str:
        manager = getattr(self.app.context, "persona_manager", None)
        if choice == NO_PERSONA or manager is None:
            return ""
        try:
            if choice == FOLLOW_PERSONA:
                _, persona, *_ = await manager.resolve_selected_persona(
                    umo=umo, platform_name=platform
                )
            else:
                persona = manager.get_persona_v3_by_id(choice)
        except Exception as exc:
            logger.warning("[社交] 读取人格失败：%s", exc)
            return ""
        return str((persona or {}).get("prompt") or "")

    async def models(self, umo: str, persona: str, platform: str) -> Models:
        system = await self._persona(persona, umo, platform)
        settings = self.app.store.settings()
        tried: dict[str, int] = {}

        async def ask(kind: str, prompt: str) -> Any:
            ids = self._providers(umo)
            if not ids:
                raise NoModel(
                    "没有可用的模型，请先在 AstrBot 里添加，或在插件页面的"
                    "「全局设置」里指定"
                )
            # 第二次换下一个模型
            index = tried[kind] = tried.get(kind, -1) + 1
            return await self.app.context.llm_generate(
                chat_provider_id=ids[min(index, len(ids) - 1)],
                prompt=prompt,
                system_prompt=system or None,
            )

        return Models(
            ask,
            {key: settings[f"stats_prompt_{key}"] for key in PROMPTS},
            lambda exc: isinstance(exc, NoModel) or is_blocked(exc),
        )

    # ---------- 输出 ----------

    async def group_name(self, ops: BaseOps, ctx: Ctx) -> str:
        try:
            info = await ops.group_info(ctx)
        except OpError:
            info = self.app.store.group(ctx.platform_id, ctx.group_id)
        return str(info.get("name") or "") or f"群 {ctx.group_id}"

    async def names(
        self, ops: BaseOps, ctx: Ctx, people: dict[str, str]
    ) -> dict[str, str]:
        """补上没有昵称的人；查不到的仍用账号。"""
        lost = [uid for uid, name in people.items() if not name or name == uid]
        found = await asyncio.gather(
            *(self.app.name_of(ops, ctx, uid) for uid in lost[:50]),
            return_exceptions=True,
        )
        names = {
            uid: name
            for uid, name in zip(lost, found, strict=False)
            if isinstance(name, str)
        }
        return {uid: names.get(uid) or name or uid for uid, name in people.items()}

    @staticmethod
    def picture(data: bytes, caption: str = "") -> list[Any]:
        chain: list[Any] = [Plain(f"{caption.strip()}\n")] if caption.strip() else []
        return [*chain, Image.fromBytes(data)]

    async def send(self, ops: BaseOps, ctx: Ctx, chain: list[Any]) -> None:
        if ops.has_channels and ctx.channel_id in ("", ctx.group_id):
            channel = await ops.default_channel(ctx.group_id)
            ctx = Ctx(ctx.platform_id, ctx.group_id, channel, ctx.self_id)
        await ops.send(ctx, chain)
