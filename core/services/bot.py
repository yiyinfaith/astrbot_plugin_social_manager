"""bot管理：机器人自己的昵称、头像、签名、状态，以及人格切换和资料同步。"""

from __future__ import annotations

import asyncio
import io
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from PIL import Image

from ..platforms.base import BaseOps, Ctx, OpError, brief, fetch_public, read_image

if TYPE_CHECKING:
    from ..app import App, Call

# 没有人格时宿主给出的标识
NO_PERSONA = "[%None]"
MESSAGE_IMAGE = "message"


class BotService:
    def __init__(self, app: App) -> None:
        self.app = app
        # (平台, 机器人) -> 最近一次同步上去的头像，没变就不重复上传
        self._avatars: dict[tuple[str, str], str] = {}

    def handlers(self) -> dict[str, Any]:
        return {
            "bot_avatar": self.cmd_avatar,
            "bot_name": self.cmd_name,
            "bot_signature": self.cmd_signature,
            "bot_status": self.cmd_status,
            "persona": self.cmd_persona,
            "persona_list": self.cmd_persona_list,
        }

    # ---------- 资料 ----------

    async def set_name(self, ops: BaseOps, ctx: Ctx, name: str) -> str:
        name = " ".join(name.split())
        if not name:
            raise OpError("昵称不能为空")
        if len(name) > 60:
            raise OpError("昵称不能超过 60 个字符")
        await ops.set_bot_name(ctx, name)
        logger.info("[社交] 机器人 %s 的昵称已改为「%s」", ops.bot_id(ctx), name)
        return f"昵称已改为「{name}」"

    async def set_signature(self, ops: BaseOps, ctx: Ctx, text: str) -> str:
        text = text.strip()
        if len(text) > 200:
            raise OpError("签名不能超过 200 个字符")
        await ops.set_bot_signature(ctx, text)
        return f"签名已改为「{text}」" if text else "签名已清空"

    async def set_status(self, ops: BaseOps, ctx: Ctx, status: str) -> str:
        wanted = status.strip().lower()
        found = next((x for x in ops.statuses if x.lower() == wanted), "")
        if not found:
            names = "、".join(ops.statuses)
            raise OpError(f"没有「{brief(status, 20)}」这个状态。能用的有：{names}")
        await ops.set_bot_status(ctx, found)
        return f"状态已改为「{found}」"

    async def set_avatar(self, ops: BaseOps, ctx: Ctx, data: bytes) -> str:
        """返回保存下来的图片引用。"""
        ref = await self.app.images.save(data)
        await self._apply_avatar(ops, ctx, ref)
        return ref

    async def _apply_avatar(self, ops: BaseOps, ctx: Ctx, ref: str) -> None:
        path = self.app.images.path(ref)
        if path is None:
            data = await read_image(ref) if ref.startswith("http") else b""
            if not data:
                raise OpError("头像图片已经不存在，请重新上传")
        else:
            data = await asyncio.to_thread(path.read_bytes)
        await ops.set_bot_avatar(ctx, await asyncio.to_thread(self._still, data))
        self._avatars[(ctx.platform_id, ops.bot_id(ctx))] = ref

    @staticmethod
    def _still(data: bytes) -> bytes:
        """头像接口普遍只认 JPG 和 PNG，其他格式转成 PNG。"""
        try:
            with Image.open(io.BytesIO(data)) as image:
                if image.format in ("PNG", "JPEG"):
                    return data
                buffer = io.BytesIO()
                image.convert("RGBA").save(buffer, "PNG")
        except Exception:
            raise OpError("这不是有效的图片文件") from None
        return buffer.getvalue()

    async def update(
        self, ops: BaseOps, ctx: Ctx, changes: dict[str, str]
    ) -> tuple[list[str], list[str]]:
        """页面一次改几项，返回 (改好的, 失败原因)；一项失败不影响其他的。"""
        actions = {
            "name": ("昵称", self.set_name),
            "signature": ("签名", self.set_signature),
            "status": ("状态", self.set_status),
            "avatar": ("头像", self._apply_avatar),
        }
        done, errors = [], []
        for key, (label, action) in actions.items():
            if key not in changes:
                continue
            try:
                await action(ops, ctx, changes[key])
                done.append(key)
            except OpError as exc:
                errors.append(f"{label}：{exc}")
        return done, errors

    # ---------- 人格 ----------

    def personas(self) -> list[dict[str, str]]:
        return [
            {"id": str(x["name"]), "prompt": str(x.get("prompt") or "")}
            for x in self.app.context.persona_manager.personas_v3
        ]

    async def current(self, event: Any) -> str:
        """当前会话正在用的人格，没有时为空。"""
        (
            persona_id,
            persona,
            *_,
        ) = await self.app.context.persona_manager.resolve_selected_persona(
            umo=event.unified_msg_origin, platform_name=event.get_platform_name()
        )
        return str(persona_id) if persona and persona_id != NO_PERSONA else ""

    def look(self, pid: str, persona: str) -> dict[str, str]:
        """这个人格对应的昵称和头像；没设置昵称时用人格名。"""
        look = self.app.store.peek(pid, "", "persona")["looks"].get(persona, {})
        return {"name": look.get("name") or persona, "avatar": look.get("avatar", "")}

    async def _remember_avatar(self, call: Call, ref: str) -> None:
        """改头像时记到当前人格上，下次切回来可以一起换回。"""
        if persona := await self.current(call.event):
            data = self.app.store.section(call.ctx.platform_id, "", "persona")
            data["looks"].setdefault(persona, {"name": ""})["avatar"] = ref
            await self.app.store.save_section(call.ctx.platform_id, "", "persona", data)

    async def _sync(
        self, ops: BaseOps, ctx: Ctx, persona: str, force: bool = False
    ) -> list[str]:
        """把机器人的昵称和头像换成这个人格的，返回失败原因。"""
        look, problems = self.look(ctx.platform_id, persona), []
        if "bot_name" in ops.caps:
            try:
                if (await ops.bot_info(ctx))["name"] != look["name"]:
                    await self.set_name(ops, ctx, look["name"])
            except OpError as exc:
                problems.append(f"昵称没有同步：{exc}")
        same = look["avatar"] == self._avatars.get((ctx.platform_id, ops.bot_id(ctx)))
        if "bot_avatar" in ops.caps and look["avatar"] and (force or not same):
            try:
                await self._apply_avatar(ops, ctx, look["avatar"])
            except OpError as exc:
                problems.append(f"头像没有同步：{exc}")
        return problems

    async def switch(self, call: Call, persona: str) -> str:
        names = [x["id"] for x in self.personas()]
        if persona not in names:
            return f"没有「{brief(persona, 30)}」这个人格，发送「人格列表」查看"
        await self.app.context.conversation_manager.update_conversation(
            unified_msg_origin=call.event.unified_msg_origin, persona_id=persona
        )
        lines = [f"已切换到人格「{persona}」"]
        if self.app.store.peek(call.ctx.platform_id, "", "persona")["sync"]:
            lines += await self._sync(call.ops, call.ctx, persona)
        return "\n".join(lines)

    async def list_personas(self, call: Call, name: str = "") -> str:
        rows = self.personas()
        if name:
            row = next((x for x in rows if x["id"] == name), None)
            if row is None:
                return f"没有「{brief(name, 30)}」这个人格"
            return f"【{row['id']}】\n{row['prompt'] or '（没有写设定）'}"
        if not rows:
            return "还没有人格，请先在 AstrBot 面板里添加"
        current = await self.current(call.event)
        lines = [f"共 {len(rows)} 个人格"]
        for index, row in enumerate(rows, 1):
            mark = "（当前）" if row["id"] == current else ""
            lines.append(f"{index}. {row['id']}{mark}：{brief(row['prompt'], 40)}")
        return "\n".join(lines)

    # ---------- 指令 ----------

    async def cmd_avatar(self, call: Call) -> str:
        source = self.app.moderation.find_image(call)
        if not source:
            return "请附上图片，或引用一张图片再发「设置头像」"
        ref = await self.set_avatar(call.ops, call.ctx, await read_image(source))
        await self._remember_avatar(call, ref)
        return "头像已更新"

    async def cmd_name(self, call: Call) -> str:
        name = call.args
        if not name:
            persona = await self.current(call.event)
            if not persona:
                return f"用法：设置昵称 {call.command.usage}"
            name = self.look(call.ctx.platform_id, persona)["name"]
        return await self.set_name(call.ops, call.ctx, name)

    async def cmd_signature(self, call: Call) -> str:
        if not call.args:
            return f"用法：设置签名 {call.command.usage}"
        return await self.set_signature(call.ops, call.ctx, call.args)

    async def cmd_status(self, call: Call) -> str:
        if not call.args:
            return "能用的状态：" + "、".join(call.ops.statuses)
        return await self.set_status(call.ops, call.ctx, call.args)

    async def cmd_persona(self, call: Call) -> str:
        if call.args:
            return await self.switch(call, call.args)
        current = await self.current(call.event)
        usage = f"用法：切换人格 {call.command.usage}"
        if not current:
            return usage
        if not self.app.store.peek(call.ctx.platform_id, "", "persona")["sync"]:
            return f"当前人格是「{current}」。{usage}"
        problems = await self._sync(call.ops, call.ctx, current, force=True)
        return "\n".join(problems) or f"已按当前人格「{current}」同步资料"

    async def cmd_persona_list(self, call: Call) -> str:
        return await self.list_personas(call, call.args)

    # ---------- 大模型工具 ----------

    async def tool_avatar(self, call: Call, source: str) -> str:
        """source 为公网链接，或 message 表示用当前消息里的图。"""
        if source == MESSAGE_IMAGE:
            source = self.app.moderation.find_image(call)
            if not source:
                return "当前消息里没有图片，也没有引用图片"
            data = await read_image(source)
        else:
            data = await read_image(await fetch_public(source))
        await self._remember_avatar(
            call, await self.set_avatar(call.ops, call.ctx, data)
        )
        return "头像已更新"
