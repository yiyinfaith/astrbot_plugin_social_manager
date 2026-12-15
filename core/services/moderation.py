"""禁言、踢人、改名、精华、公告、撤回等即时操作。"""

from __future__ import annotations

import asyncio
import random
import time
from typing import TYPE_CHECKING, Any

from astrbot.api.message_components import Image

from .. import args, clock
from ..platforms.base import OpError, brief, fetch_public
from ..schema import BAN_TIME_MAX, parse_range

if TYPE_CHECKING:
    from ..app import App, Call, Target

RECALL_DEFAULT = 10
RECALL_MAX = 100
# 公告列表发出后这么久之内，序号都以发出的那份为准
LIST_SECONDS = 600


class ModerationService:
    def __init__(self, app: App) -> None:
        self.app = app
        # (平台, 群, 发送者) -> (时间, 公告)，删除时的序号以看到的那份为准
        self._notices: dict[
            tuple[str, str, str], tuple[float, list[tuple[str, str]]]
        ] = {}

    def handlers(self) -> dict[str, Any]:
        return {
            "ban": self.cmd_ban,
            "unban": self.cmd_unban,
            "whole_ban": self.cmd_whole_ban,
            "ban_list": self.cmd_ban_list,
            "card": self.cmd_card,
            "title": self.cmd_title,
            "title_me": self.cmd_title_me,
            "kick": self.cmd_kick,
            "block": self.cmd_block,
            "admin_on": self.cmd_admin_on,
            "admin_off": self.cmd_admin_off,
            "recall": self.cmd_recall,
            "essence_on": self.cmd_essence_on,
            "essence_off": self.cmd_essence_off,
            "essence_list": self.cmd_essence_list,
            "notice_send": self.cmd_notice_send,
            "notice_list": self.cmd_notice_list,
            "notice_delete": self.cmd_notice_delete,
            "portrait": self.cmd_portrait,
            "group_name": self.cmd_group_name,
        }

    # ---------- 共用 ----------

    def random_ban_time(self, pid: str, gid: str) -> int:
        data = self.app.store.peek(pid, gid, "vote")
        return random.randint(*parse_range(data["random_ban_time"]))

    async def _each(self, call: Call, action: Any, done: str, failed: str) -> str:
        """逐个处理目标，一个人失败不影响其他人。"""
        if not call.targets:
            return f"用法：{call.command.name} {call.command.usage}"
        lines = []
        for target in call.targets:
            # 不能用 format：昵称、头衔里可能带花括号
            try:
                await action(target)
                lines.append(done.replace("{}", target.label, 1))
            except OpError as exc:
                lines.append(f"{failed.replace('{}', target.label, 1)}：{exc}")
        return "\n".join(lines)

    @staticmethod
    def self_target(call: Call) -> Target:
        from ..app import Target

        event = call.event
        return Target(str(event.get_sender_id()), event.get_sender_name() or "")

    @staticmethod
    def find_image(call: Call) -> str:
        """本条消息附的图优先，其次是引用消息里的图。"""
        chain = list(call.event.get_messages())
        chain += call.quote.chain if call.quote else []
        for seg in chain:
            if isinstance(seg, Image):
                return str(seg.url or seg.file or seg.path or "")
        return ""

    # ---------- 成员 ----------

    async def ban(self, call: Call, seconds: int | None) -> str:
        if seconds is None:
            seconds = self.random_ban_time(call.ctx.platform_id, call.ctx.group_id)
        if not 0 <= seconds <= BAN_TIME_MAX:
            return "禁言时长应在 0 秒到 30 天之间"
        if seconds == 0:
            return await self.unban(call)
        return await self._each(
            call,
            lambda t: call.ops.mute(call.ctx, t.user_id, seconds),
            f"已将 {{}} 禁言 {args.format_duration(seconds)}",
            "禁言 {} 失败",
        )

    async def unban(self, call: Call) -> str:
        return await self._each(
            call,
            lambda t: call.ops.mute(call.ctx, t.user_id, 0),
            "已解除 {} 的禁言",
            "解除 {} 的禁言失败",
        )

    async def cmd_ban(self, call: Call) -> str:
        seconds = args.find_duration(call.args)
        if seconds is None and call.args:
            return f"没看懂时长「{call.args}」。写法：60、10分钟、1小时，不写则随机"
        return await self.ban(call, seconds)

    async def cmd_unban(self, call: Call) -> str:
        return await self.unban(call)

    async def whole_ban(self, call: Call, enable: bool) -> str:
        await call.ops.whole_mute(call.ctx, enable)
        return f"已{'开启' if enable else '关闭'}全体禁言"

    async def cmd_whole_ban(self, call: Call) -> str:
        mode = args.parse_switch(call.args)
        if mode is None and call.args:
            return "用法：全禁 开 / 关"
        return await self.whole_ban(call, mode is not False)

    async def cmd_ban_list(self, call: Call) -> str:
        rows = sorted(await call.ops.muted(call.ctx), key=lambda row: row[2])
        if not rows:
            return "现在没有人被禁言"
        now = time.time()
        lines = [f"正在禁言的有 {len(rows)} 人"]
        for index, (uid, name, until) in enumerate(rows[:50], 1):
            left = args.format_duration(max(60, int(until - now)) // 60 * 60)
            lines.append(
                f"{index}. {brief(name, 30) or uid}（{uid}）还剩 {left}，"
                f"{clock.local(until):%m-%d %H:%M} 解除"
            )
        if len(rows) > 50:
            lines.append(f"……还有 {len(rows) - 50} 人")
        return "\n".join(lines)

    async def card(self, call: Call, card: str) -> str:
        done = f"已把 {{}} 的群昵称改为「{card}」" if card else "已清除 {} 的群昵称"
        return await self._each(
            call,
            lambda t: call.ops.card(call.ctx, t.user_id, card),
            done,
            "修改 {} 的群昵称失败",
        )

    async def cmd_card(self, call: Call) -> str:
        if not call.targets:
            if not call.args:
                return f"用法：改名 {call.command.usage}"
            call.targets = [self.self_target(call)]
        return await self.card(call, " ".join(call.args.split()))

    async def title(self, call: Call, title: str) -> str:
        done = f"已把 {{}} 的头衔改为「{title}」" if title else "已清除 {} 的头衔"
        return await self._each(
            call,
            lambda t: call.ops.title(call.ctx, t.user_id, title),
            done,
            "修改 {} 的头衔失败",
        )

    async def cmd_title(self, call: Call) -> str:
        if not call.targets:
            if not call.args:
                return f"用法：改头衔 {call.command.usage}"
            call.targets = [self.self_target(call)]
        return await self.title(call, " ".join(call.args.split()))

    async def cmd_title_me(self, call: Call) -> str:
        call.targets = [self.self_target(call)]
        return await self.title(call, " ".join(call.args.split()))

    async def kick(self, call: Call) -> str:
        return await self._each(
            call,
            lambda t: call.ops.kick(call.ctx, t.user_id),
            "已将 {} 移出本群",
            "移出 {} 失败",
        )

    async def cmd_kick(self, call: Call) -> str:
        return await self.kick(call)

    async def block(self, call: Call) -> str:
        async def action(target: Target) -> None:
            # 先进黑名单：即使踢出失败，对方退群后也进不来
            await self.app.store.block(
                call.ctx.platform_id, call.ctx.group_id, target.user_id, "群拉黑"
            )
            await call.ops.kick(call.ctx, target.user_id, block=True)

        return await self._each(
            call, action, "已将 {} 移出本群并拉黑", "{} 已加入黑名单，但移出失败"
        )

    async def cmd_block(self, call: Call) -> str:
        return await self.block(call)

    async def cmd_admin_on(self, call: Call) -> str:
        return await self._each(
            call,
            lambda t: call.ops.admin(call.ctx, t.user_id, True),
            "已将 {} 设为管理员",
            "设置 {} 为管理员失败",
        )

    async def cmd_admin_off(self, call: Call) -> str:
        return await self._each(
            call,
            lambda t: call.ops.admin(call.ctx, t.user_id, False),
            "已取消 {} 的管理员",
            "取消 {} 的管理员失败",
        )

    # ---------- 消息 ----------

    async def cmd_recall(self, call: Call) -> str | None:
        if call.quote and not call.args:
            await call.ops.recall(call.ctx, call.quote.message_id)
            return None
        count = RECALL_DEFAULT
        if call.args:
            if not call.args.isdecimal() or args.number(call.args) < 1:
                return f"用法：撤回 {call.command.usage}"
            count = min(args.number(call.args), RECALL_MAX)
        wanted = {t.user_id for t in call.targets}
        if not wanted and call.quote:
            if not call.quote.user_id:
                return "认不出引用的消息是谁发的，请改为 @ 对方"
            wanted = {call.quote.user_id}
        wanted = wanted or {call.ops.bot_id(call.ctx)}
        rows = await call.ops.history(call.ctx, 300)
        if rows is None:
            key = (call.ctx.platform_id, call.ctx.target)
            rows = list(self.app.recent.get(key, ()))[::-1]
        current = call.ops.message_id(call.event)
        chosen = [mid for mid, uid in rows if uid in wanted and mid != current][:count]
        if not chosen:
            return "没有找到可以撤回的消息"
        gate = asyncio.Semaphore(5)

        async def recall(mid: str) -> bool:
            async with gate:
                try:
                    await call.ops.recall(call.ctx, mid)
                    return True
                except OpError:
                    return False

        done = sum(await asyncio.gather(*(recall(mid) for mid in chosen)))
        if done == len(chosen):
            return f"已撤回 {done} 条消息"
        return (
            f"已撤回 {done} 条，{len(chosen) - done} 条失败（可能已过时限或没有权限）"
        )

    async def essence(self, call: Call, message_id: str, enable: bool) -> str:
        await call.ops.essence(call.ctx, message_id, enable)
        noun = "精华" if call.ops.name in ("aiocqhttp", "qq_official") else "置顶"
        return f"已设为{noun}" if enable else f"已取消{noun}"

    async def _cmd_essence(self, call: Call, enable: bool) -> str:
        if not call.quote:
            return f"请引用一条消息再发「{call.command.name}」"
        return await self.essence(call, call.quote.message_id, enable)

    async def cmd_essence_on(self, call: Call) -> str:
        return await self._cmd_essence(call, True)

    async def cmd_essence_off(self, call: Call) -> str:
        return await self._cmd_essence(call, False)

    async def cmd_essence_list(self, call: Call) -> str:
        rows = await call.ops.essence_list(call.ctx)
        if not rows:
            return "还没有精华消息"
        head = f"精华消息（{len(rows)}）"
        shown = [f"{i}. {row}" for i, row in enumerate(rows[:20], 1)]
        if len(rows) > 20:
            shown.append(f"……还有 {len(rows) - 20} 条")
        return "\n".join([head, *shown])

    # ---------- 群资料 ----------

    async def tool_portrait(self, call: Call, url: str) -> str:
        return await self.portrait(call, await fetch_public(url))

    async def tool_notice(self, call: Call, text: str, url: str) -> str:
        return await self.notice(call, text, await fetch_public(url) if url else "")

    async def notice(self, call: Call, text: str, image: str) -> str:
        if not text.strip():
            return f"用法：发布群公告 {call.command.usage}"
        await call.ops.notice(call.ctx, text, image)
        return "群公告已发布"

    async def cmd_notice_send(self, call: Call) -> str:
        return await self.notice(call, call.args, self.find_image(call))

    async def cmd_notice_list(self, call: Call) -> str:
        if "notice_delete" in call.ops.caps:
            notices = await call.ops.notices(call.ctx)
            now = time.monotonic()
            self._notices = {
                k: v for k, v in self._notices.items() if now - v[0] < LIST_SECONDS
            }
            self._notices[self._notice_key(call)] = (now, notices)
            rows = [f"{i}. {text}" for i, (_, text) in enumerate(notices, 1)]
        else:
            rows = await call.ops.notice_list(call.ctx)
        if not rows:
            return "当前没有群公告"
        shown = "\n\n".join(rows[:10])
        return shown if len(rows) <= 10 else f"{shown}\n\n……还有 {len(rows) - 10} 条"

    @staticmethod
    def _notice_key(call: Call) -> tuple[str, str, str]:
        sender = str(call.event.get_sender_id())
        return (call.ctx.platform_id, call.ctx.group_id, sender)

    async def notice_delete(self, call: Call, tokens: list[str]) -> str:
        current = await call.ops.notices(call.ctx)
        shown = self._notices.get(self._notice_key(call))
        fresh = shown and time.monotonic() - shown[0] < LIST_SECONDS
        numbered = shown[1] if fresh else current
        numbers = list(dict.fromkeys(args.number(t) for t in tokens if t.isdecimal()))
        if len(numbers) != len(set(tokens)) or not numbers:
            return f"用法：删除群公告 {call.command.usage}，序号见「群公告」"
        if bad := [n for n in numbers if not 1 <= n <= len(numbered)]:
            return f"没有第 {bad[0]} 条公告"
        alive = {notice_id for notice_id, _ in current}
        lines = []
        for number in numbers:
            notice_id, text = numbered[number - 1]
            label = f"第 {number} 条公告「{brief(text.partition(chr(10))[2], 30)}」"
            if not notice_id or notice_id not in alive:
                lines.append(f"{label}已经不在了")
                continue
            try:
                await call.ops.notice_delete(call.ctx, notice_id)
                lines.append(f"已删除{label}")
            except OpError as exc:
                lines.append(f"删除{label}失败：{exc}")
        return "\n".join(lines)

    async def cmd_notice_delete(self, call: Call) -> str:
        return await self.notice_delete(call, call.args.split())

    async def portrait(self, call: Call, image: str) -> str:
        if not image:
            return "请附上图片，或引用一张图片再发「设置群头像」"
        await call.ops.portrait(call.ctx, image)
        return "群头像已更新"

    async def cmd_portrait(self, call: Call) -> str:
        return await self.portrait(call, self.find_image(call))

    async def group_name(self, call: Call, name: str) -> str:
        name = " ".join(name.split())
        if not name:
            return "用法：设置群名 <新群名>"
        await call.ops.rename(call.ctx, name)
        return f"群名已改为「{name}」"

    async def cmd_group_name(self, call: Call) -> str:
        return await self.group_name(call, call.args)
