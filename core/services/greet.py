"""入群欢迎、主动退群通知、被踢通知。"""

from __future__ import annotations

import asyncio
import random
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain

from .. import clock
from ..platforms.base import BaseOps, Ctx, GroupEvent, OpError
from ..schema import render

if TYPE_CHECKING:
    from ..app import App

DEDUP_SECONDS = 15


class GreetService:
    def __init__(self, app: App) -> None:
        self.app = app
        self._seen: dict[tuple[str, str, str, str], float] = {}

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
        if store.is_blocked(ctx.platform_id, ctx.group_id, event.user_id):
            # 申请进群时已经拒绝；没有申请环节的平台、QQ 被群友邀请进来的，进群后再移出
            # 黑名单用户不欢迎、不禁言；移出失败（比如机器人不是管理）只记日志
            if "kick" in ops.caps:
                try:
                    await ops.kick(ctx, event.user_id, block=True)
                    logger.info(
                        "[社交] 已移出进群的黑名单用户 %s（群 %s）",
                        event.user_id,
                        ctx.group_id,
                    )
                except OpError as exc:
                    logger.warning(
                        "[社交] 移出黑名单用户 %s 失败：%s", event.user_id, exc
                    )
            return
        # 在后台进行，画卡片慢或失败都不影响欢迎
        ops.spawn(self.app.profile.show(ops, event, "enter"))
        data = store.section(ctx.platform_id, ctx.group_id, "welcome")
        if data["mute_time"] > 0 and "mute" in ops.caps:
            try:
                await ops.mute(ctx, event.user_id, data["mute_time"])
            except OpError as exc:
                logger.warning("[社交] 群 %s 进群禁言失败：%s", ctx.group_id, exc)
        if data["enabled"]:
            await asyncio.sleep(
                max(0.0, float(self.app.store.settings()["welcome_delay"]))
            )
            await self.send(ops, event, data, at=data["at"])

    async def on_leave(self, ops: BaseOps, event: GroupEvent) -> None:
        if not self._first(event):
            return
        ctx, store = event.ctx, self.app.store
        section = "kick" if event.kind == "kick" else "leave"
        if section == "leave":
            ops.spawn(self.app.profile.show(ops, event, "leave"))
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
            "time": clock.now().strftime("%Y-%m-%d %H:%M"),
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
