"""入群欢迎、主动退群通知、被踢通知。"""

from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain

from .. import args
from ..platforms.base import BaseOps, Ctx, GroupEvent, OpError
from ..schema import render

if TYPE_CHECKING:
    from ..app import App, Call

DEDUP_SECONDS = 15


class GreetService:
    def __init__(self, app: App) -> None:
        self.app = app
        self._seen: dict[tuple[str, str, str, str], float] = {}

    def handlers(self) -> dict[str, Any]:
        return {
            "welcome": self.cmd_welcome,
            "leave_notify": self.cmd_leave_notify,
            "leave_block": self.cmd_leave_block,
            "join_mute": self.cmd_join_mute,
        }

    # ---------- 事件 ----------

    def _first(self, event: GroupEvent) -> bool:
        """同一个群里有多个机器人时，每个号都会收到同一事件，只处理第一次。"""
        now = time.monotonic()
        self._seen = {k: t for k, t in self._seen.items() if now - t < DEDUP_SECONDS}
        kind = "join" if event.kind == "join" else "leave"
        key = (event.ctx.platform_id, event.ctx.group_id, event.user_id, kind)
        if key in self._seen:
            return False
        self._seen[key] = now
        # 退了又进（或进了又退）是新的事件，不能被上一轮的记录挡掉
        self._seen.pop((*key[:3], "leave" if kind == "join" else "join"), None)
        return True

    async def on_join(self, ops: BaseOps, event: GroupEvent) -> None:
        for uid, name in event.extra.get("more") or []:
            # 一次拉进来多个人时各自处理，一个人失败不影响其他人
            ops.emit(
                GroupEvent(
                    "join",
                    event.ctx,
                    uid,
                    name,
                    event.operator_id,
                    event.operator_name,
                )
            )
        if not self._first(event):
            return
        ctx, store = event.ctx, self.app.store
        if ops.name != "aiocqhttp" and store.is_blocked(
            ctx.platform_id, ctx.group_id, event.user_id
        ):
            # QQ 在申请时就会驳回；其他平台多数没有申请环节，进来后再移出
            if "kick" in ops.caps:
                await ops.kick(ctx, event.user_id, block=True)
                return
        data = store.section(ctx.platform_id, ctx.group_id, "welcome")
        if data["mute_time"] > 0 and "mute" in ops.caps:
            try:
                await ops.mute(ctx, event.user_id, data["mute_time"])
            except OpError as exc:
                logger.warning("[群管] 群 %s 进群禁言失败：%s", ctx.group_id, exc)
        if data["enabled"]:
            await asyncio.sleep(
                max(0.0, float(self.app.option("welcome_delay", default=1.5)))
            )
            await self.send(ops, event, data, at=data["at"])

    async def on_leave(self, ops: BaseOps, event: GroupEvent) -> None:
        if not self._first(event):
            return
        ctx, store = event.ctx, self.app.store
        section = "kick" if event.kind == "kick" else "leave"
        data = store.section(ctx.platform_id, ctx.group_id, section)
        if section == "leave" and data["block"]:
            await store.block(ctx.platform_id, ctx.group_id, event.user_id, "主动退群")
        if data["enabled"]:
            await self.send(ops, event, data)

    async def values(self, ops: BaseOps, event: GroupEvent) -> dict[str, Any]:
        ctx = event.ctx
        info = await ops.group_info(ctx)
        nickname = event.nickname or await self.app.name_of(ops, ctx, event.user_id)
        operator = event.operator_name
        if event.operator_id and not operator:
            operator = await self.app.name_of(ops, ctx, event.operator_id)
        return {
            "nickname": nickname,
            "user_id": event.user_id,
            "group_name": info.get("name") or "本群",
            "group_id": ctx.group_id,
            "member_count": info.get("member_count") or "",
            "operator_name": operator or "管理员",
            "operator_id": event.operator_id,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    async def send(
        self, ops: BaseOps, event: GroupEvent, data: dict[str, Any], at: bool = False
    ) -> None:
        values = await self.values(ops, event)
        chain: list[Any] = []
        if at:
            chain.append(ops.at(event.user_id, values["nickname"]))
        if text := render(data["text"], values).strip():
            chain.append(Plain(text))
        images = list(data["images"])
        random.shuffle(images)
        for ref in images:
            # 图片可能已被手动删除，随机到丢失的就换下一张
            if image := self.app.images.component(ref):
                chain.append(image)
                break
        if not chain:
            return
        ctx = event.ctx
        if ops.has_channels:
            channel = data.get("channel") or await ops.default_channel(ctx.group_id)
            ctx = Ctx(ctx.platform_id, ctx.group_id, channel, ctx.self_id, ctx.event)
        await ops.send(ctx, chain)

    # ---------- 指令 ----------

    async def cmd_welcome(self, call: Call) -> str:
        ctx, store = call.ctx, self.app.store
        mode = args.parse_switch(call.args)
        if mode is None and call.args:
            return "用法：进群欢迎 开 / 关。欢迎词和图片请在插件的「群管助手」页面设置"
        if mode is not None:
            await store.set_field(
                ctx.platform_id, ctx.group_id, "welcome", "enabled", mode
            )
            return f"本群进群欢迎已{'开启' if mode else '关闭'}"
        data = store.section(ctx.platform_id, ctx.group_id, "welcome")
        lines = [f"本群进群欢迎：{'开' if data['enabled'] else '关'}"]
        if data["text"]:
            lines.append(f"欢迎词：{data['text']}")
        if data["images"]:
            lines.append(f"图片：{len(data['images'])} 张")
        return "\n".join(lines)

    async def cmd_leave_notify(self, call: Call) -> str:
        ctx, store = call.ctx, self.app.store
        mode = args.parse_switch(call.args)
        if mode is None:
            states = [
                f"{label}：{'开' if store.section(ctx.platform_id, ctx.group_id, key)['enabled'] else '关'}"
                for key, label in (("leave", "主动退群"), ("kick", "被踢出群"))
            ]
            return "本群退群通知\n" + "\n".join(states)
        for key in ("leave", "kick"):
            await store.set_field(ctx.platform_id, ctx.group_id, key, "enabled", mode)
        return f"本群退群通知已{'开启' if mode else '关闭'}（主动退群和被踢）"

    async def cmd_leave_block(self, call: Call) -> str:
        return await self.app.setting.switch(call, "leave", "block", "退群拉黑")

    async def cmd_join_mute(self, call: Call) -> str:
        return await self.app.setting.duration(
            call, "welcome", "mute_time", "进群禁言", "新成员不会被禁言"
        )
