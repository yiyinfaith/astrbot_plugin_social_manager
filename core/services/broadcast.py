"""广播：把一条消息发到多个群和好友，发过的可以撤回。

指令转发引用的原消息，页面发送填写的文字和图片。同一个机器人账号一次只进行一轮。
"""

from __future__ import annotations

import asyncio
import random
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain

from ..platforms.base import BaseOps, Ctx, OpError, Quote, brief
from ..store import chat_scope

if TYPE_CHECKING:
    from ..app import App, Call

GROUP, FRIEND = "group", "friend"
# 写在指令后面的范围 -> 发给哪些会话
SCOPES = {
    "群聊": (GROUP,),
    "私聊": (FRIEND,),
    "全部": (GROUP, FRIEND),
}
_ALIASES = {
    "群": "群聊",
    "group": "群聊",
    "g": "群聊",
    "好友": "私聊",
    "friend": "私聊",
    "f": "私聊",
    "all": "全部",
    "a": "全部",
}
# 加在指令后面表示不跳过最近收到过广播的会话
FORCE = ("强制", "false")
# 每个机器人账号保留最近多少轮的记录
KEEP = 10
# 发出广播的那个会话的消息编号要查聊天记录才知道，刚发完可能还查不到
FIND_TRIES = 3
FIND_WAIT = 0.5


@dataclass
class Target:
    kind: str
    id: str
    name: str = ""

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"


@dataclass
class Content:
    """要群发的内容：转发一条消息，或者发一组消息段。"""

    text: str
    quote: Quote | None = None
    chain: list[Any] = field(default_factory=list)


@dataclass
class Job:
    """一轮正在进行的广播。"""

    record: dict[str, Any]
    targets: list[Target] = field(default_factory=list)
    stopping: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def total(self) -> int:
        return len(self.targets)

    @property
    def done(self) -> int:
        return sum(len(self.record[k]) for k in ("sent", "skipped", "failed"))


def summary(record: dict[str, Any]) -> str:
    """一轮广播的结果。"""
    lost = sum(not x["mid"] for x in record["sent"])
    parts = [f"成功 {len(record['sent'])} 个"]
    if record["skipped"]:
        parts.append(f"跳过 {len(record['skipped'])} 个")
    if record["failed"]:
        parts.append(f"失败 {len(record['failed'])} 个")
    if lost:
        parts.append(f"其中 {lost} 个不能撤回")
    return "，".join(parts)


class BroadcastService:
    def __init__(self, app: App) -> None:
        self.app = app
        # (平台, 机器人账号) -> 正在进行的一轮
        self._jobs: dict[tuple[str, str], Job] = {}
        self._recalling: set[tuple[str, str]] = set()

    def handlers(self) -> dict[str, Any]:
        return {
            "broadcast": self.cmd_send,
            "broadcast_append": self.cmd_append,
            "broadcast_recall": self.cmd_recall,
            "broadcast_cancel": self.cmd_cancel,
        }

    @staticmethod
    def bot_id(ops: BaseOps, ctx: Ctx) -> str:
        """记录归哪个账号；一个平台只有一个账号时为空，页面和指令才对得上。"""
        return ctx.self_id if ops.multi_account else ""

    def job(self, pid: str, bot_id: str) -> Job | None:
        return self._jobs.get((pid, bot_id))

    # ---------- 收件人 ----------

    async def _groups(self, ops: BaseOps, ctx: Ctx) -> list[Target]:
        rows = await ops.own_groups(ctx)
        if rows is None:
            # 平台不提供群列表，用收到过消息的群代替
            known = self.app.store.groups(ctx.platform_id)
            rows = [{"id": gid, **info} for gid, info in known.items()]
        return [Target(GROUP, str(x["id"]), str(x.get("name") or "")) for x in rows]

    async def _friends(self, ops: BaseOps, ctx: Ctx) -> list[Target]:
        if "friends" in ops.caps:
            rows = await ops.friends(ctx)
        else:
            known = self.app.store.chats(ctx.platform_id)
            rows = [{"id": uid, **info} for uid, info in known.items()]
        return [Target(FRIEND, str(x["id"]), str(x.get("name") or "")) for x in rows]

    def _accepts(self, pid: str, target: Target) -> bool:
        store, access = self.app.store, self.app.access
        if target.kind == GROUP:
            on = store.peek(pid, target.id, "broadcast")["enabled"]
            return on and not access.group_denied(pid, target.id)
        scope = chat_scope(target.id)
        on = store.peek(pid, scope, "chat_broadcast")["enabled"]
        return on and not access.user_denied(pid, "", target.id)

    async def targets(
        self,
        ops: BaseOps,
        ctx: Ctx,
        kinds: tuple[str, ...],
        only: set[str] | None = None,
    ) -> list[Target]:
        """收件人；only 是指定的那些（Target.key），不写就是全部。"""
        found: list[Target] = []
        own = set(ops.own_ids())
        for kind, read in ((GROUP, self._groups), (FRIEND, self._friends)):
            if kind in kinds:
                found += await read(ops, ctx)
        source = Target(GROUP, ctx.group_id) if ctx.group_id else None
        if ctx.event is not None and source is None:
            source = Target(FRIEND, str(ctx.event.get_sender_id()))
        return [
            x
            for x in sorted(found, key=lambda x: (x.kind != GROUP, x.id))
            if (only is None or x.key in only)
            # 发起广播的会话里已经有原消息了
            and (source is None or x.key != source.key)
            and not (x.kind == FRIEND and x.id in own)
            and self._accepts(ops.platform_id, x)
        ]

    async def last_receivers(self, pid: str, bot_id: str) -> set[str]:
        for record in await self.app.store.broadcasts(pid, bot_id):
            if not record["append"]:
                return {f"{x['kind']}:{x['id']}" for x in record["sent"]}
        return set()

    # ---------- 发送 ----------

    async def start(
        self,
        ops: BaseOps,
        ctx: Ctx,
        content: Content,
        kinds: tuple[str, ...] = (),
        only: set[str] | None = None,
        append: bool = False,
        force: bool = False,
    ) -> Job:
        """开始一轮广播；真正的发送在 run 里。"""
        pid, bot_id = ops.platform_id, self.bot_id(ops, ctx)
        key = (pid, bot_id)
        if key in self._jobs or key in self._recalling:
            raise OpError("上一次广播还没有结束，请稍后再试或先取消")
        job = self._jobs[key] = Job(
            {
                "id": 0,
                "platform_id": pid,
                "bot_id": bot_id,
                "source": content.quote.message_id if content.quote else "",
                "text": brief(content.text, 200),
                "append": append,
                "force": force or append,
                "created_at": int(time.time()),
                "cancelled": False,
                "sent": [],
                "skipped": [],
                "failed": [],
            }
        )
        try:
            if append:
                only = await self.last_receivers(pid, bot_id)
                kinds = (GROUP, FRIEND)
                if not only:
                    raise OpError("还没有可以追加的广播")
            targets = await self.targets(ops, ctx, kinds, only)
            if not targets:
                raise OpError("没有能接收广播的会话")
            job.targets = targets
            job.record["id"] = await self.app.store.add_broadcast(job.record, KEEP)
        except BaseException:
            del self._jobs[key]
            raise
        return job

    async def run(self, ops: BaseOps, ctx: Ctx, content: Content, job: Job) -> None:
        store, record = self.app.store, job.record
        settings = store.settings()
        recent = 0 if record["force"] else settings["broadcast_recent"]
        previous = await self._previous(ops.platform_id, record)
        try:
            for index, target in enumerate(job.targets):
                if index:
                    # 间隔随机，连续发得太快容易被平台限制
                    pause = random.uniform(0, settings["broadcast_delay"])
                    with suppress(TimeoutError):
                        await asyncio.wait_for(job.stopping.wait(), pause)
                        record["cancelled"] = True
                        break
                row = {"kind": target.kind, "id": target.id, "name": target.name}
                try:
                    place, to_user = await self._place(ops, ctx, target)
                    if recent and await self._still_there(
                        ops, place, to_user, previous.get(target.key), recent
                    ):
                        record["skipped"].append(row)
                    else:
                        mid = await self._deliver(ops, place, to_user, content)
                        record["sent"].append({**row, "mid": mid})
                except Exception as exc:
                    reason = brief(str(exc) or type(exc).__name__, 80)
                    record["failed"].append({**row, "reason": reason})
                    logger.warning("[社交] 广播发到 %s 失败：%s", target.key, reason)
                await store.save_broadcast(record)
            await store.save_broadcast(record)
        finally:
            self._jobs.pop((ops.platform_id, record["bot_id"]), None)

    async def _place(self, ops: BaseOps, ctx: Ctx, target: Target) -> tuple[Ctx, str]:
        """(发送位置, 好友的账号)；发到群里时账号为空。"""
        pid = ops.platform_id
        if target.kind == FRIEND:
            return Ctx(pid, "", "", ctx.self_id), target.id
        channel = await ops.default_channel(target.id) if ops.has_channels else ""
        return Ctx(pid, target.id, channel or target.id, ctx.self_id), ""

    @staticmethod
    async def _deliver(ops: BaseOps, ctx: Ctx, to_user: str, content: Content) -> str:
        if content.quote is None:
            return await ops.deliver(ctx, to_user, content.chain)
        before = {x["message_id"] for x in await ops.latest(ctx, to_user, 10) or []}
        mid = await ops.relay(ctx, to_user, content.quote)
        for _ in range(0 if mid else FIND_TRIES):
            rows = await ops.latest(ctx, to_user, 10)
            if rows is None:
                break
            fresh = [
                x["message_id"]
                for x in rows
                if x["message_id"] not in before and x["user_id"] == ops.bot_id(ctx)
            ]
            if len(fresh) == 1:
                return fresh[0]
            if fresh:
                # 同时还发了别的消息，分不清是哪条
                break
            await asyncio.sleep(FIND_WAIT)
        return mid

    async def _previous(self, pid: str, record: dict[str, Any]) -> dict[str, str]:
        """每个会话最近一次收到的广播：Target.key -> 消息编号。"""
        found: dict[str, str] = {}
        for old in await self.app.store.broadcasts(pid, record["bot_id"]):
            if old["id"] == record["id"]:
                continue
            for x in old["sent"]:
                if x["mid"] and not x.get("recalled"):
                    found.setdefault(f"{x['kind']}:{x['id']}", x["mid"])
        return found

    @staticmethod
    async def _still_there(
        ops: BaseOps, ctx: Ctx, to_user: str, mid: str | None, count: int
    ) -> bool:
        """上一次的广播还在最近几条消息里，说明之后没什么人说话，不再打扰。"""
        if not mid:
            return False
        rows = await ops.latest(ctx, to_user, count)
        return any(x["message_id"] == mid for x in rows or [])

    def launch(
        self, ops: BaseOps, ctx: Ctx, content: Content, job: Job, notify: Any = None
    ) -> None:
        """在后台发送；notify 用来报告结果。"""

        async def work() -> None:
            await self.run(ops, ctx, content, job)
            if notify is not None:
                what = "追加广播" if job.record["append"] else "广播"
                state = "已取消" if job.record["cancelled"] else "完成"
                await notify(f"{what}{state}：{summary(job.record)}")

        ops.spawn(work(), fresh=True)

    # ---------- 撤回 ----------

    async def recall(self, ops: BaseOps, record: dict[str, Any]) -> tuple[int, int]:
        """撤回一轮广播，返回 (成功, 失败)；失败的可以再试。"""
        key = (ops.platform_id, record["bot_id"])
        if key in self._jobs:
            raise OpError("广播还在进行，请先取消或等它结束")
        if key in self._recalling:
            raise OpError("正在撤回，请稍后再试")
        self._recalling.add(key)
        done = failed = 0
        try:
            for x in record["sent"]:
                if not x["mid"] or x.get("recalled"):
                    continue
                gid = x["id"] if x["kind"] == GROUP else ""
                try:
                    await ops.recall(
                        Ctx(ops.platform_id, gid, gid, record["bot_id"]), x["mid"]
                    )
                except OpError as exc:
                    failed += 1
                    logger.warning("[社交] 撤回发到 %s 的广播失败：%s", x["id"], exc)
                    continue
                x["recalled"] = True
                done += 1
                await self.app.store.save_broadcast(record)
        finally:
            self._recalling.discard(key)
        return done, failed

    # ---------- 指令 ----------

    async def cmd_send(self, call: Call) -> str:
        kinds, force = SCOPES["群聊"], False
        for word in call.args.lower().split():
            name = _ALIASES.get(word, word)
            if name in SCOPES:
                kinds = SCOPES[name]
            elif word in FORCE:
                force = True
            elif word != "true":
                return "广播范围应为：群聊、私聊或全部"
        return await self._begin(call, kinds, force=force)

    async def _begin(
        self, call: Call, kinds: tuple[str, ...] = (), **options: Any
    ) -> str:
        if call.quote is None:
            return "请引用要广播的消息"
        content = Content(call.quote.text, call.quote)
        event = call.event
        job = await self.start(call.ops, call.ctx, content, kinds, **options)

        async def notify(text: str) -> None:
            try:
                await event.send(event.plain_result(text))
            except Exception as exc:
                logger.warning("[社交] 广播结果发送失败：%s", exc)

        self.launch(call.ops, call.ctx, content, job, notify)
        what = "追加" if job.record["append"] else "发送"
        return f"正在{what}广播，共 {job.total} 个会话，发「取消广播」可以停止"

    async def cmd_append(self, call: Call) -> str:
        return await self._begin(call, append=True)

    async def cmd_recall(self, call: Call) -> str:
        if call.quote is None:
            return "请引用广播的原消息，或者机器人发出的广播"
        mid = call.quote.message_id
        records = [
            x
            for x in await self.app.store.broadcasts(
                call.ops.platform_id, self.bot_id(call.ops, call.ctx)
            )
            if x["source"] == mid or any(s["mid"] == mid for s in x["sent"])
        ]
        if not records:
            return "没有找到这条消息的广播记录"
        done = failed = 0
        for record in records:
            one, other = await self.recall(call.ops, record)
            done, failed = done + one, failed + other
        if not done and not failed:
            return "这次广播没有可以撤回的消息"
        text = f"已撤回 {done} 条"
        return f"{text}，{failed} 条失败，可以重试" if failed else text

    async def cmd_cancel(self, call: Call) -> str:
        job = self.job(call.ops.platform_id, self.bot_id(call.ops, call.ctx))
        if job is None:
            return "没有正在进行的广播"
        job.stopping.set()
        return "正在取消广播"


def text_content(text: str, images: list[Any]) -> Content:
    """页面填写的内容。"""
    chain = [Plain(text)] if text else []
    return Content(text or f"[图片 {len(images)} 张]", None, [*chain, *images])
