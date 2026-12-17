"""QQ 资料卡片：查询指令、进退群自动展示和大模型工具。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from ..platforms.base import BaseOps, Ctx, GroupEvent, OpError, is_id, read_image
from ..profile_image import ProfileImage, profile_lines

if TYPE_CHECKING:
    from ..app import App, Call

MAX_USERS = 5
DEVICE = "这是机器人账号自己的设备，没有资料卡片；查别人请写 QQ 号"


class ProfileService:
    def __init__(self, app: App) -> None:
        self.app = app
        self.image = ProfileImage(app.fonts)
        self._lock = asyncio.Lock()

    def handlers(self) -> dict[str, Any]:
        return {"profile": self.cmd_profile}

    def _config(self, ctx: Ctx) -> dict[str, Any]:
        return self.app.store.peek(ctx.platform_id, ctx.group_id, "profile")

    def _protected(self, ctx: Ctx, umo: str | None = None) -> set[str]:
        """默认配置里的名单在单独设置过的群里也有效；机器人管理员始终受保护。"""
        common = self.app.store.peek(ctx.platform_id, "", "profile")["protect"]
        return {
            *common,
            *self._config(ctx)["protect"],
            *self.app.superusers(umo),
        }

    def _refusal(self, call: Call, uid: str) -> str:
        """不能查的原因；查自己始终可以。"""
        if uid == call.ops.bot_id(call.ctx):
            return "不能查机器人自己的资料"
        if uid == str(call.event.get_sender_id()):
            return ""
        required = self.app.required(call.ctx, call.command.perm)
        if call.level > required:
            return f"查别人的资料需要{required.label}权限"
        if uid in self._protected(call.ctx, call.event.unified_msg_origin):
            return f"{uid} 在保护名单里，不能查"
        return ""

    async def _lines(self, ops: BaseOps, ctx: Ctx, uid: str) -> list[str]:
        stranger, member = await ops.profile(ctx, uid)
        # 号码不存在时协议端不一定报错，只是没有昵称
        if not any(x.get(k) for x in (stranger, member) for k in ("nickname", "nick")):
            raise OpError(f"没有查到 {uid} 的资料")
        data = self._config(ctx)
        lines = profile_lines(
            {"user_id": uid, **stranger}, member, data["items"], data["desensitize"]
        )
        if not lines:
            raise OpError("没有可以显示的内容，请检查「资料卡片」的显示内容")
        return lines

    async def send(self, ops: BaseOps, ctx: Ctx, to_user: str, uid: str) -> None:
        lines = await self._lines(ops, ctx, uid)
        try:
            avatar = await read_image(ops.avatar(uid, 640))
        except OpError as exc:
            logger.info("[社交] 下载 %s 的头像失败：%s", uid, exc)
            avatar = b""
        async with self._lock:
            image = await asyncio.to_thread(self.image.render, avatar, lines)
        message_id = await ops.send_image(ctx, to_user, image)
        if message_id and (delay := self._config(ctx)["recall_time"]):
            ops.spawn(self._recall(ops, ctx, message_id, delay))

    @staticmethod
    async def _recall(ops: BaseOps, ctx: Ctx, message_id: str, delay: int) -> None:
        await asyncio.sleep(delay)
        try:
            await ops.recall(ctx, message_id)
        except OpError as exc:
            logger.warning("[社交] 撤回资料卡片失败：%s", exc)

    # ---------- 指令 ----------

    async def cmd_profile(self, call: Call) -> str | None:
        tokens = call.args.split()
        if bad := next((x for x in tokens if not is_id(x.removeprefix("@"))), None):
            return f"「{bad[:30]}」不是 QQ 号。用法：盒 {call.command.usage}"
        users = [t.user_id for t in call.targets]
        users += [x.removeprefix("@") for x in tokens]
        sender = str(call.event.get_sender_id())
        if not users and call.ops.from_device(call.event):
            return DEVICE
        receiver = "" if call.ctx.group_id else sender
        problems = []
        for uid in list(dict.fromkeys(users or [sender]))[:MAX_USERS]:
            reason = self._refusal(call, uid)
            if not reason:
                try:
                    await self.send(call.ops, call.ctx, receiver, uid)
                except OpError as exc:
                    reason = str(exc)
            if reason:
                problems.append(reason)
        return "\n".join(dict.fromkeys(problems)) or None

    async def tool(self, call: Call, uid: str, send_image: bool) -> str:
        sender = str(call.event.get_sender_id())
        uid = uid or sender
        if not is_id(uid):
            return "user_id 应为 QQ 号"
        if uid == sender and call.ops.from_device(call.event):
            return DEVICE
        if reason := self._refusal(call, uid):
            return reason
        if not send_image:
            return "\n".join(await self._lines(call.ops, call.ctx, uid))
        receiver = "" if call.ctx.group_id else sender
        await self.send(call.ops, call.ctx, receiver, uid)
        return "资料卡片已发到当前会话"

    # ---------- 进退群 ----------

    async def show(self, ops: BaseOps, event: GroupEvent, key: str) -> None:
        """key 为 enter 或 leave，对应设置里的开关。"""
        ctx = event.ctx
        if "profile" not in ops.caps or not self._config(ctx)[key]:
            return
        if event.user_id in self._protected(ctx):
            return
        try:
            await self.send(ops, ctx, "", event.user_id)
        except Exception as exc:
            logger.warning("[社交] 展示 %s 的资料卡片失败：%s", event.user_id, exc)
