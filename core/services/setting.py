"""社交帮助。配置只在插件页面里修改，没有配置类指令。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Image

from ..commands import COMMANDS, available
from ..help_image import help_image
from ..platforms import LABELS
from .billing import OPEN_COMMANDS

if TYPE_CHECKING:
    from ..app import App, Call
    from ..platforms.base import BaseOps


class SettingService:
    def __init__(self, app: App) -> None:
        self.app = app

    def handlers(self) -> dict[str, Any]:
        return {"help": self.cmd_help}

    # ---------- 帮助 ----------

    async def cmd_help(self, call: Call) -> str | list[Any]:
        return await self.help(call.ops, call.event, call.ops.caps_for(call.ctx))

    async def help(
        self, ops: BaseOps | None, event: Any, caps: frozenset[str] | None
    ) -> str | list[Any]:
        """列出平台能用的指令；图片渲染不了时退回文本。

        caps 为 None 表示没有对应的群平台（如 WebChat），此时列出全部指令。
        """
        active = self.app.command_names(event)
        # 没有会话收费时，充值和余额没有意义
        hidden = set() if self.app.billing.in_use() else set(OPEN_COMMANDS)
        groups: dict[str, list[tuple[str, str]]] = {}
        for key, command in COMMANDS.items():
            if key in hidden:
                continue
            if key in active and (caps is None or available(command, caps)):
                name = f"{active[key][0]} {command.usage}".rstrip()
                groups.setdefault(command.category, []).append((name, command.desc))
        sections = tuple((title, tuple(rows)) for title, rows in groups.items())
        total = sum(len(rows) for _, rows in sections)
        prefix = next((p for p in self.app.prefixes(event) if p), "")
        if ops is None or caps is None:
            scope = f"全部 {total} 条指令，各平台能用的不同"
        else:
            label = LABELS.get(ops.name, ops.name)
            scope = f"当前平台 {label}，可用 {total} 条指令"
        subtitle = f"{scope}｜在群里发送，{f'加上「{prefix}」或' if prefix else '需要'} @ 机器人"
        footer = (
            "<参数> 必填，[参数] 可选｜@群友 可以用引用消息代替"
            "｜申请审批、好友与群、bot管理的指令也能私聊用"
        )
        if caps is not None and len(caps) < 3:
            footer = "当前平台没有开放群管理接口，大部分指令不可用"
        try:
            data = await asyncio.to_thread(help_image, sections, subtitle, footer)
            return [Image.fromBytes(data)]
        except Exception:
            logger.warning("[社交] 帮助图片生成失败，改发文本", exc_info=True)
        lines = ["社交管理 · 指令帮助", subtitle]
        for title, rows in sections:
            lines.append(f"\n【{title}】")
            lines += [f"· {name}：{desc}" for name, desc in rows]
        return "\n".join([*lines, "", footer])
