"""禁言、踢人、改名、精华、公告、撤回等即时操作。"""

from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING, Any

from astrbot.api.message_components import Image

from .. import args
from ..platforms.base import OpError, ensure_public, is_http
from ..schema import BAN_TIME_MAX, parse_range

if TYPE_CHECKING:
    from ..app import App, Call, Target

RECALL_DEFAULT = 10
RECALL_MAX = 100


class ModerationService:
    def __init__(self, app: App) -> None:
        self.app = app

    def handlers(self) -> dict[str, Any]:
        return {
            "ban": self.cmd_ban,
            "unban": self.cmd_unban,
            "whole_ban": self.cmd_whole_ban,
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
            try:
                await action(target)
                lines.append(done.format(target.label))
            except OpError as exc:
                lines.append(f"{failed.format(target.label)}：{exc}")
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
            if not call.args.isdigit() or int(call.args) < 1:
                return f"用法：撤回 {call.command.usage}"
            count = min(int(call.args), RECALL_MAX)
        wanted = {t.user_id for t in call.targets} or {call.ops.bot_id(call.ctx)}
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

    @staticmethod
    async def _require_public(url: str) -> None:
        """模型给出的图片只接受公网链接，避免读到服务器上的文件或内网服务。"""
        if not is_http(url):
            raise OpError("图片只支持 http(s) 链接")
        await ensure_public(url)

    async def tool_portrait(self, call: Call, url: str) -> str:
        await self._require_public(url)
        return await self.portrait(call, url)

    async def tool_notice(self, call: Call, text: str, url: str) -> str:
        if url:
            await self._require_public(url)
        return await self.notice(call, text, url)

    async def notice(self, call: Call, text: str, image: str) -> str:
        if not text.strip():
            return f"用法：发布群公告 {call.command.usage}"
        await call.ops.notice(call.ctx, text, image)
        return "群公告已发布"

    async def cmd_notice_send(self, call: Call) -> str:
        return await self.notice(call, call.args, self.find_image(call))

    async def cmd_notice_list(self, call: Call) -> str:
        rows = await call.ops.notice_list(call.ctx)
        if not rows:
            return "当前没有群公告"
        shown = "\n\n".join(rows[:10])
        return shown if len(rows) <= 10 else f"{shown}\n\n……还有 {len(rows) - 10} 条"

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
