"""插件核心：平台实例管理、指令调度、权限检查和后台任务。"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.permission import PermissionTypeFilter
from astrbot.core.star.star_handler import star_handlers_registry

from . import args, clock
from .commands import COMMANDS, Command, available
from .cua.service import CuaService
from .fonts import Fonts
from .ledger import Ledger
from .permission import BOT_LEVELS, Level, from_label, member_level
from .platforms import BaseOps, Ctx, GroupEvent, OpError, Unsupported, make_ops
from .platforms.base import Quote, is_ref
from .schema import ConfigError
from .services.access import AccessService
from .services.album import AlbumService
from .services.billing import BillingService
from .services.bot import BotService
from .services.broadcast import BroadcastService
from .services.chat import ChatService
from .services.contact import DONE, ContactService
from .services.curfew import CurfewService
from .services.files import FileService
from .services.greet import GreetService
from .services.guard import GuardService
from .services.images import ImageService
from .services.join import JoinService
from .services.members import MemberService
from .services.mention import MentionService
from .services.moderation import ModerationService
from .services.profile import ProfileService
from .services.qzone import QzoneService
from .services.relation import RelationService
from .services.schedule import ScheduleService, is_wakeup
from .services.setting import SettingService
from .services.stats import StatsService
from .stats.periods import split_dated
from .store import CONTACT_SCOPE, Store, chat_scope

TICK_SECONDS = 20
COMMAND_PREFIX = "cmd_"
MAX_TARGETS = 20
# 处理申请的指令：先找到是哪条申请，再决定按什么权限检查
REVIEW_COMMANDS = ("approve", "refuse", "reject", "ignore")


@dataclass
class Target:
    user_id: str
    name: str = ""

    @property
    def label(self) -> str:
        if self.name and self.name != self.user_id:
            return f"{self.name}（{self.user_id}）"
        return self.user_id


@dataclass
class Call:
    """一次指令调用的全部输入。"""

    command: Command
    event: Any
    ops: BaseOps
    ctx: Ctx
    args: str = ""
    targets: list[Target] = field(default_factory=list)
    quote: Quote | None = None
    level: Level = Level.UNKNOWN
    # 要处理的申请，只有审批类指令才有
    request: dict[str, Any] | None = None
    # 操作算谁的；查不到定时任务的创建者时为空
    sender: str = ""
    # 群友实际发的指令名，可能是别名
    name: str = ""


class App:
    def __init__(
        self,
        context: Any,
        data_dir: Path,
        plugin_dir: Path,
        render: Callable[..., Any],
        module: str,
        config: Any = None,
    ) -> None:
        self.context = context
        self.data_dir = data_dir
        self.plugin_dir = plugin_dir
        self.render = render
        self.module = module
        self.store = Store(data_dir / "social_manager.db")
        self.store.config = config
        self.ledger = Ledger(self.store.path)
        self.ops: dict[str, BaseOps] = {}
        self.recent: dict[tuple[str, str], deque[tuple[str, str]]] = {}
        self._task: asyncio.Task | None = None
        self._levels: dict[tuple[str, str, str], tuple[float, Level]] = {}

        self.fonts = Fonts(data_dir / "fonts")
        self.images = ImageService(self)
        self.greet = GreetService(self)
        self.join = JoinService(self)
        self.guard = GuardService(self)
        self.curfew = CurfewService(self)
        self.moderation = ModerationService(self)
        self.files = FileService(self)
        self.members = MemberService(self)
        self.contact = ContactService(self)
        self.chat = ChatService(self)
        self.relation = RelationService(self)
        self.profile = ProfileService(self)
        self.album = AlbumService(self)
        self.bot = BotService(self)
        self.mention = MentionService(self)
        self.setting = SettingService(self)
        self.access = AccessService(self)
        self.billing = BillingService(self)
        self.schedule = ScheduleService(self)
        self.stats = StatsService(self)
        self.broadcast = BroadcastService(self)
        self.qzone = QzoneService(self)
        self.cua = CuaService(self)
        self._handlers: dict[str, Callable[[Call], Any]] = {}
        for service in (
            self.setting,
            self.moderation,
            self.files,
            self.members,
            self.curfew,
            self.contact,
            self.relation,
            self.profile,
            self.album,
            self.bot,
            self.billing,
            self.stats,
            self.broadcast,
            self.qzone,
        ):
            self._handlers.update(service.handlers())

    # ---------- 生命周期 ----------

    def sync_zone(self) -> None:
        clock.configure(self.context.get_config().get("timezone"))

    async def start(self) -> None:
        self.sync_zone()
        await self.store.open()
        await self.ledger.open()
        await self.stats.start()
        self.refresh_ops()
        self.billing.start()
        try:
            await self.cua.start()
        except Exception:
            # 沙盒是附加功能，出错时其他功能照常使用
            logger.exception("[社交] 沙盒管理启动失败")
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        try:
            await self.cua.stop()
        except Exception:
            logger.exception("[社交] 沙盒管理停用出错")
        self.billing.stop()
        await self.fonts.stop()
        for ops in self.ops.values():
            self._safely(ops.detach)
        self.ops.clear()
        await self.stats.stop()
        await self.ledger.close()
        await self.store.close()

    @staticmethod
    def _safely(func: Callable[..., Any], *params: Any) -> None:
        try:
            func(*params)
        except Exception:
            logger.warning("[社交] 平台事件挂接处理失败", exc_info=True)

    async def _loop(self) -> None:
        while True:
            try:
                self.sync_zone()
                self.refresh_ops()
                self.billing.attach()
                await self.schedule.sync()
                await self.curfew.tick()
                self.contact.poll()
                self.guard.prune()
                await self.stats.tick()
                self.qzone.tick()
                if any("album" in ops.caps for ops in self.ops.values()):
                    self.fonts.prepare()
            except Exception:
                logger.exception("[社交] 后台任务出错")
            await asyncio.sleep(TICK_SECONDS)

    def refresh_ops(self) -> None:
        """同步平台实例；用户在面板里增删或重启平台后会自动跟上。"""
        alive: dict[str, Any] = {
            str(inst.meta().id): inst
            for inst in self.context.platform_manager.platform_insts
            if inst.meta().name != "webchat"
        }
        for pid in list(self.ops):
            if alive.get(pid) is not self.ops[pid].inst:
                self._safely(self.ops.pop(pid).detach)
        for pid, inst in alive.items():
            if pid not in self.ops:
                self.ops[pid] = make_ops(inst, self.store)
            self._safely(self.ops[pid].attach, self.on_group_event)

    def ops_for(self, event: Any) -> BaseOps | None:
        pid = event.get_platform_id()
        if pid not in self.ops:
            self.refresh_ops()
        return self.ops.get(pid)

    # ---------- 身份 ----------

    def is_admin(self, event: Any) -> bool:
        """发言人是不是机器人管理员；私聊里的定时任务看对方。"""
        if admins := self.store.settings()["admins"]:
            return self.schedule.chat_user(event) in admins
        return event.is_admin()

    def is_superuser(self, event: Any, uid: str | None = None) -> bool:
        if uid is None or uid == str(event.get_sender_id()):
            return self.is_admin(event)
        return uid in self.superusers(event.unified_msg_origin)

    def superusers(self, umo: str | None = None) -> list[str]:
        """机器人管理员：以全局设置里填的为准，没填时用 AstrBot 的。"""
        if admins := self.store.settings()["admins"]:
            return admins
        conf = self.context.get_config(umo=umo) if umo else self.context.get_config()
        return [str(x) for x in conf.get("admins_id", []) if str(x).strip()]

    def threshold(self, ctx: Ctx) -> int:
        data = self.store.peek(ctx.platform_id, ctx.group_id, "perms")
        return int(data["level_threshold"])

    async def level(self, ops: BaseOps, ctx: Ctx, event: Any, uid: str) -> Level:
        if self.is_superuser(event, uid):
            return Level.SUPERUSER
        level = member_level(await ops.member(ctx, uid), self.threshold(ctx))
        if level is Level.UNKNOWN and uid == str(event.get_sender_id()):
            # 能在群里发言就至少是成员
            return Level.MEMBER
        return level

    async def sender_level(
        self, ops: BaseOps, ctx: Ctx, event: Any, sender: str
    ) -> Level:
        """发言人的身份；定时任务看创建它的人现在在群里的身份。"""
        if not is_wakeup(event):
            return await self.level(ops, ctx, event, sender)
        if self.is_admin(event) or sender in self.store.settings()["admins"]:
            return Level.SUPERUSER
        if not sender:
            return Level.MEMBER
        return member_level(await ops.member(ctx, sender), self.threshold(ctx))

    async def cached_level(self, ops: BaseOps, ctx: Ctx, event: Any, uid: str) -> Level:
        """监听器用的身份查询，缓存一分钟避免频繁请求接口。"""
        key = (ctx.platform_id, ctx.group_id, uid)
        hit = self._levels.get(key)
        if hit and time.monotonic() - hit[0] < 60:
            return hit[1]
        level = await self.level(ops, ctx, event, uid)
        if len(self._levels) > 2000:
            self._levels.clear()
        self._levels[key] = (time.monotonic(), level)
        return level

    async def name_of(self, ops: BaseOps, ctx: Ctx, uid: str, known: str = "") -> str:
        if known:
            return known
        member = await ops.member(ctx, uid)
        return member.name if member else uid

    def required(self, ctx: Ctx, perm: str) -> Level:
        items = self.store.peek(ctx.platform_id, ctx.group_id, "perms")["items"]
        return from_label(items.get(perm, "管理员"))

    async def check(
        self,
        command: Command,
        ops: BaseOps,
        ctx: Ctx,
        event: Any,
        targets: list[Target],
        level: Level,
    ) -> str | None:
        """返回拒绝原因；None 表示可以执行。"""
        if command.perm and not command.own_free:
            required = self.required(ctx, command.perm)
            if level > required:
                return f"「{command.name}」需要{required.label}权限"
        bot_level: Level | None = None
        need = BOT_LEVELS[ops.bot_levels.get(command.key, command.bot)]
        if ops.strict_bot_role and (need < Level.MEMBER or command.check != "none"):
            member = await ops.member(ctx, ops.bot_id(ctx))
            bot_level = member_level(member, 0)
            if bot_level is not Level.UNKNOWN and bot_level > need:
                return f"我不是{need.label}，无法执行「{command.name}」"
        if command.check == "none":
            return None
        superusers = self.superusers(event.unified_msg_origin)
        for target in targets:
            if target.user_id == ops.bot_id(ctx):
                return "不能对我自己执行这个操作"
            if level is not Level.SUPERUSER and target.user_id in superusers:
                return f"{target.name or target.user_id}是超管，你不能对其执行这个操作"
            role = member_level(
                await ops.member(ctx, target.user_id), self.threshold(ctx)
            )
            if (
                bot_level not in (None, Level.UNKNOWN)
                and role <= Level.ADMIN
                and bot_level >= role
                and target.user_id != str(event.get_sender_id())
            ):
                return f"{target.name or target.user_id}是{role.label}，我无法对其执行这个操作"
            if command.check == "both" and level > role and role <= Level.ADMIN:
                return f"{target.name or target.user_id}是{role.label}，你不能对其执行这个操作"
        return None

    # ---------- 指令 ----------

    def command_names(self, event: Any | None = None) -> dict[str, list[str]]:
        """每条指令当前生效的名称，包含用户在面板里改过的名字和别名。"""
        result: dict[str, list[str]] = {}
        for handler in star_handlers_registry:
            if handler.handler_module_path != self.module or not handler.enabled:
                continue
            key = handler.handler_name.removeprefix(COMMAND_PREFIX)
            if key == handler.handler_name or key not in COMMANDS:
                continue
            names: list[str] = []
            allowed = True
            for flt in handler.event_filters:
                if isinstance(flt, CommandFilter):
                    names = list(flt.get_complete_command_names())
                elif isinstance(flt, PermissionTypeFilter) and event is not None:
                    conf = self.context.get_config(umo=event.unified_msg_origin)
                    allowed = flt.filter(event, conf)
            if names and allowed:
                result[key] = names
        return result

    def active_command(self, event: Any) -> str | None:
        """宿主已经匹配到的本插件指令。"""
        for handler in event.get_extra("activated_handlers") or []:
            if handler.handler_module_path == self.module:
                key = handler.handler_name.removeprefix(COMMAND_PREFIX)
                if key != handler.handler_name and key in COMMANDS:
                    return key
        return None

    def prefixes(self, event: Any) -> list[str]:
        conf = self.context.get_config(umo=event.unified_msg_origin)
        return [str(x) for x in conf.get("wake_prefix", [])]

    def missed_command(self, event: Any) -> str | None:
        """找出宿主没识别的指令。

        在 QQ 里引用消息时会自动带上 @被引用者，宿主把「开头 @ 别人」的消息视为
        没有唤醒，导致「引用 + 指令」用不了；部分平台的回复也会插入多余的 @。
        """
        ops = self.ops_for(event)
        if ops is None or self.active_command(event):
            return None
        text = args.plain_text(event, ops.strip_mentions)
        prefixes = [p for p in self.prefixes(event) if p]
        if not event.is_at_or_wake_command and not any(
            text.startswith(p) for p in prefixes
        ):
            return None
        found = self.command_names(event)
        for key, names in found.items():
            if args.split_command(text, names, prefixes):
                return key
        # 「2026年6月1日发言榜」把日期写在了指令前面
        if split_dated(text, found.get("rank", ()), prefixes):
            return "rank"
        return None

    def _arguments(self, key: str, event: Any, ops: BaseOps) -> tuple[str, str]:
        """返回 (群友发的指令名, 参数)。"""
        text = args.plain_text(event, ops.strip_mentions)
        names = self.command_names().get(key) or [COMMANDS[key].name]
        found = args.split_command(text, names, self.prefixes(event))
        if not found and key == "rank":
            found = split_dated(text, names, self.prefixes(event))
        if found:
            return found
        # 斜杠指令等场景消息组件里没有指令名，退回宿主处理过的文本
        found = args.split_command(
            ops.strip_mentions(event.message_str), names, self.prefixes(event)
        )
        return found or (names[0], "")

    async def _targets(
        self, command: Command, ops: BaseOps, event: Any, quote: Quote | None
    ) -> list[Target]:
        targets: list[Target] = []
        if not command.takes_users:
            return targets
        for uid, name in await ops.mentions(event):
            if not uid:
                raise OpError(f"找不到用户 {name}，请引用对方的消息重新发送")
            if all(t.user_id != uid for t in targets):
                targets.append(Target(uid, name))
        if not targets and command.quote and quote and quote.user_id:
            if quote.user_id not in (str(event.get_self_id()), "0"):
                targets.append(Target(quote.user_id, quote.name))
        return targets[:MAX_TARGETS]

    def accepts(self, key: str, event: Any) -> bool:
        """发指令的人能不能在当前会话用这条指令；只有私聊需要判断。

        「同意」「推荐」这类指令是日常用语，普通用户私聊时说到它们应该照常聊天。
        """
        private = self.schedule.is_private(event)
        command = COMMANDS[key]
        if not private or not command.private or command.open or self.is_admin(event):
            return True
        pid, uid = event.get_platform_id(), self.schedule.chat_user(event)
        if key in REVIEW_COMMANDS:
            return self.contact.is_auditor(pid, uid)
        return key in self.store.peek(pid, chat_scope(uid), "chat_perms")["allow"]

    async def run(self, key: str, event: Any) -> str | list[Any] | None:
        """执行指令，返回要回复的文本或消息组件。"""
        command = COMMANDS[key]
        try:
            return await self._run(command, event)
        except (OpError, ConfigError) as exc:
            return str(exc)
        except Exception as exc:
            logger.exception("[社交] 执行「%s」出错", command.name)
            return f"执行失败（{type(exc).__name__}），详情见日志"

    async def _run(self, command: Command, event: Any) -> str | list[Any] | None:
        ops = self.ops_for(event)
        private = event.is_private_chat() or not event.get_group_id()
        if command.key == "help" and (private or ops is None):
            return await self.setting.help(ops, event, ops.caps if ops else None)
        if ops is None and command.open:
            return "这里不收费，也不能充值；请在群里或私聊里使用"
        if ops is None or (private and not command.private):
            return f"「{command.name}」只能在群里使用"
        if not self.accepts(command.key, event):
            return f"你没有在私聊里使用「{command.name}」的权限"
        sender = str(event.get_sender_id())
        review = command.key in REVIEW_COMMANDS
        ctx = ops.context(event)
        caps = ops.caps if private else ops.caps_for(ctx)
        if not available(command, caps):
            raise Unsupported(f"「{command.name}」")
        quote = ops.quoted(event)
        if review:
            # 必须引用通知，才能确定是哪一条；别人发的消息可以随便写，不能作数
            if quote is None:
                return "请引用我发的申请通知"
            if quote.user_id not in ("", "0", ops.bot_id(ctx)):
                # 引用的是同在群里的另一个号，由那个号处理
                if any(quote.user_id in x.own_ids() for x in self.ops.values()):
                    return None
                return "请引用我发的申请通知"
        name, arguments = self._arguments(command.key, event, ops)
        call = Call(
            command,
            event,
            ops,
            ctx,
            arguments,
            await self._targets(command, ops, event, quote),
            quote,
            sender=sender,
            name=name,
        )
        if review:
            call.request = await self.contact.find(call)
            if call.request is None:
                # 已经处理过或失效的申请没有归属，查不了权限，直接说明
                return DONE
        if call.request and call.request["group_id"] == CONTACT_SCOPE:
            # 好友申请和群邀请是机器人账号的事，不看这个群的指令权限
            if not (
                self.is_admin(event) or self.contact.is_auditor(ops.platform_id, sender)
            ):
                return "只有审批员能处理好友申请和群邀请"
        elif private:
            call.level = Level.SUPERUSER
        else:
            if command.perm:
                call.level = await self.level(ops, ctx, event, sender)
            for target in call.targets:
                if not target.name:
                    target.name = await self.name_of(ops, ctx, target.user_id)
            if reason := await self.check(
                command, ops, ctx, event, call.targets, call.level
            ):
                return reason
        return await self._handlers[command.key](call)

    async def run_tool(
        self, key: str, event: Any, uid: str = "", auth: bool = True
    ) -> tuple[Call | None, str]:
        """LLM 工具的前置检查，返回 (调用对象, 错误)。"""
        command = COMMANDS[key]
        ops = self.ops_for(event)
        private = self.schedule.is_private(event)
        if ops is None or (private and not command.private):
            return None, "该工具只能在群聊中使用"
        if not self.accepts(key, event):
            return None, "当前用户没有在私聊里使用该工具的权限"
        ctx = self.schedule.place(ops, event)
        sender = await self.schedule.actor(event)
        if not available(command, ops.caps if private else ops.caps_for(ctx)):
            return None, f"当前平台不支持「{command.name}」"
        targets = []
        if uid and not is_ref(uid):
            return None, "用户 ID 格式错误"
        if uid:
            targets = [Target(uid, await self.name_of(ops, ctx, uid))]
        if private:
            level = Level.SUPERUSER
            return Call(
                command, event, ops, ctx, "", targets, None, level, sender=sender
            ), ""
        if self.store.settings()["llm_auth"]:
            auth = True
        level = await self.sender_level(ops, ctx, event, sender)
        if not auth:
            # 机器人自主操作不看发言者身份，按群主处理：机器人管不动的人、
            # 机器人管理员（超管）依然不能动，否则群友可以诱导它对超管下手
            level = Level.OWNER
        call = Call(command, event, ops, ctx, "", targets, None, level, sender=sender)
        reason = await self.check(command, ops, ctx, event, targets, level)
        return (None, reason) if reason else (call, "")

    # ---------- 事件 ----------

    async def on_message(self, event: Any) -> str | None:
        """处理消息和平台事件，返回需要补执行的指令。"""
        ops = self.ops_for(event)
        if ops is None:
            return None
        if is_wakeup(event):
            # 定时任务等后台唤醒借用了会话的编号，不是有人在发言；能不能用在对话开始前查
            self.billing.attach()
            return None
        if ops.inline_events and (found := ops.inline_event(event)):
            # 欢迎有延迟，放到后台，不占着其他插件的处理时间
            ops.emit(found)
            return None
        ctx = ops.context(event)
        pid, uid = ctx.platform_id, str(event.get_sender_id() or "")
        me = bool(uid) and uid == ctx.self_id
        self.access.mark(event)
        self.billing.attach()
        if not me:
            await self.billing.remember(event, pid, ctx.group_id)
        denied = not me and self.access.denied(event, pid, ctx.group_id)
        if denied and (not ctx.group_id or self.access.group_denied(pid, ctx.group_id)):
            if not ctx.group_id and uid:
                await self.store.touch_chat(
                    pid, uid, str(event.get_sender_name() or "")
                )
            await self.access.refuse(event, pid)
            return None
        key = self.active_command(event) or self.missed_command(event)
        if not me and not denied and await self.billing.screen(event, key):
            return None
        await self.bot.watch(ops, ctx, event)
        if event.is_private_chat():
            await self.stats.observe_chat(ops, ctx, event, bool(key))
            await self.chat.inspect(ops, ctx, event)
            return None
        if not ctx.group_id:
            return None
        await ops.observe(event)
        group = event.message_obj.group
        await self.store.touch_group(
            ctx.platform_id,
            ctx.group_id,
            name=(group.group_name if group else "") if not ops.has_channels else "",
            channel_id=ctx.channel_id,
            self_id=ctx.self_id,
        )
        await self.stats.observe(ops, ctx, event, bool(key))
        used = bool(key)
        mid = ops.message_id(event)
        if uid and mid:
            key = (ctx.platform_id, ctx.target)
            self.recent.setdefault(key, deque(maxlen=200)).append((mid, uid))
        if me or not event.get_messages():
            return None
        key = self.missed_command(event)
        await self.guard.inspect(ops, ctx, event)
        if event.is_stopped():
            return None
        if denied:
            # 只拉黑了这个人：发言照样查违禁词，但不能用机器人
            await self.access.refuse(event, pid)
            return None
        self.qzone.observe(ops, ctx, event, used)
        return key

    async def on_group_event(self, event: GroupEvent) -> None:
        """平台无关的群事件入口，任何异常都不能影响平台自身的消息循环。"""
        ops = self.ops.get(event.ctx.platform_id)
        if ops is None:
            return
        try:
            # 邀请机器人加入的群还没有加入，不记到已知群里
            name = event.extra.get("group_name")
            if name and event.kind not in ("bot_left", "bot_kicked", "invite"):
                await self.store.touch_group(
                    event.ctx.platform_id, event.ctx.group_id, name=name
                )
            await self.contact.settle(event)
            if event.kind == "friend_added":
                return
            pid, gid = event.ctx.platform_id, event.ctx.group_id
            if event.kind in ("request", "join", "leave", "kick") and (
                self.access.group_denied(pid, gid)
                or await self.billing.group_stopped(pid, gid)
            ):
                return
            if event.kind.startswith("bot_"):
                await self.contact.on_bot(ops, event)
            elif event.kind in ("friend", "invite"):
                await self.contact.on_request(ops, event)
            elif event.kind == "request":
                await self.join.on_request(ops, event)
            elif event.kind == "join":
                await self.greet.on_join(ops, event)
            else:
                await self.greet.on_leave(ops, event)
        except OpError as exc:
            logger.warning(
                "[社交] 处理 %s 群 %s 的%s事件失败：%s",
                event.ctx.platform_id,
                event.ctx.group_id,
                event.kind,
                exc,
            )
        except Exception:
            logger.exception("[社交] 处理群事件出错")
