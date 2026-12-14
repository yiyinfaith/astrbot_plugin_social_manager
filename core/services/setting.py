"""配置类指令：查看、导入导出、重置，以及各服务共用的开关/数值/词表处理。"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Image

from .. import args
from ..commands import COMMANDS, available
from ..help_image import help_image
from ..permission import Level, from_label
from ..platforms import LABELS
from ..platforms.base import OpError, brief
from ..schema import (
    BAN_TIME_MAX,
    LEVELS,
    PERMS,
    SECTION_LABELS,
    SECTIONS,
    ConfigError,
    clean_section,
)

if TYPE_CHECKING:
    from ..app import App, Call
    from ..platforms.base import BaseOps

# 文案、图片和频道只在插件页面管理，指令不能改
_PAGE_ONLY = ("text", "images")


class SettingService:
    def __init__(self, app: App) -> None:
        self.app = app

    def handlers(self) -> dict[str, Any]:
        return {
            "help": self.cmd_help,
            "config": self.cmd_config,
            "reset": self.cmd_reset,
        }

    # ---------- 共用 ----------

    async def switch(self, call: Call, section: str, key: str, label: str) -> str:
        ctx, store = call.ctx, self.app.store
        mode = args.parse_switch(call.args)
        if mode is None:
            if call.args:
                return f"用法：{call.command.name} 开 / 关"
            current = store.section(ctx.platform_id, ctx.group_id, section)[key]
            return f"本群{label}：{'开' if current else '关'}"
        await store.set_field(ctx.platform_id, ctx.group_id, section, key, mode)
        return f"本群{label}已{'开启' if mode else '关闭'}"

    async def duration(
        self, call: Call, section: str, key: str, label: str, off: str
    ) -> str:
        ctx, store = call.ctx, self.app.store
        if not call.args:
            value = store.section(ctx.platform_id, ctx.group_id, section)[key]
            state = args.format_duration(value) if value else f"0（{off}）"
            return f"本群{label}时长：{state}"
        value = args.find_duration(call.args)
        if value is None or value > BAN_TIME_MAX:
            return f"用法：{call.command.name} <时长>，如 60、10分钟、1小时，最长 30 天"
        await store.set_field(ctx.platform_id, ctx.group_id, section, key, value)
        if value == 0:
            return f"本群{label}已设为 0，{off}"
        return f"本群{label}时长已设为 {args.format_duration(value)}"

    async def number(
        self, call: Call, section: str, key: str, label: str, off: str
    ) -> str:
        ctx, store = call.ctx, self.app.store
        if not call.args:
            value = store.section(ctx.platform_id, ctx.group_id, section)[key]
            return f"本群{label}：{value or f'0（{off}）'}"
        if not call.args.isdecimal():
            return f"用法：{call.command.name} <数字>，0 表示{off}"
        value = await store.set_field(
            ctx.platform_id, ctx.group_id, section, key, int(call.args)
        )
        return f"本群{label}已设为 {value}" + ("" if value else f"，{off}")

    @staticmethod
    def edit_words(current: list[str], text: str) -> tuple[list[str], str]:
        """`+词 -词` 增删，否则整表覆盖；返回 (新词表, 变化说明)。"""
        tokens = text.split()
        if not any(t.startswith(("+", "-")) and len(t) > 1 for t in tokens):
            words = list(dict.fromkeys(tokens))
            return words, f"已覆盖为 {len(words)} 项：{'、'.join(words)}"
        words = list(current)
        added, removed = [], []
        for token in tokens:
            sign, word = token[0], token[1:]
            if sign == "-" and word in words:
                words.remove(word)
                removed.append(word)
            elif sign != "-":
                word = word if sign == "+" else token
                if word and word not in words:
                    words.append(word)
                    added.append(word)
        parts = []
        if added:
            parts.append(f"新增：{'、'.join(added)}")
        if removed:
            parts.append(f"移除：{'、'.join(removed)}")
        return words, "\n".join(parts) or "没有变化"

    async def words(self, call: Call, section: str, key: str, label: str) -> str:
        ctx, store = call.ctx, self.app.store
        current = store.section(ctx.platform_id, ctx.group_id, section)[key]
        if not call.args:
            return f"本群{label}（{len(current)}）：{'、'.join(current) or '空'}"
        words, summary = self.edit_words(current, call.args)
        await store.set_field(ctx.platform_id, ctx.group_id, section, key, words)
        return f"本群{label}\n{summary}"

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
        groups: dict[str, list[tuple[str, str]]] = {}
        for key, command in COMMANDS.items():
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
        footer = "提示：<参数> 表示必填，[参数] 表示可选｜@群友 可以用引用消息代替"
        if caps is not None and len(caps) < 3:
            footer = "当前平台没有开放群管理接口，大部分指令用不了"
        try:
            data = await asyncio.to_thread(help_image, sections, subtitle, footer)
            return [Image.fromBytes(data)]
        except Exception:
            logger.warning("[群管] 帮助图片生成失败，改发文本", exc_info=True)
        lines = ["群管助手 · 指令帮助", subtitle]
        for title, rows in sections:
            lines.append(f"\n【{title}】")
            lines += [f"· {name}：{desc}" for name, desc in rows]
        return "\n".join([*lines, "", footer])

    # ---------- 导入导出 ----------

    def export(self, pid: str, gid: str) -> str:
        """每行一个字段，分区用 [名称] 隔开，可以原样改完再发回来。"""
        lines = []
        own = self.app.store.own_sections(pid, gid)
        for section, fields in SECTIONS.items():
            data = self.app.store.section(pid, gid, section)
            state = "本群" if section in own else "跟随默认"
            lines.append(f"[{SECTION_LABELS[section]}]（{state}）")
            for key, field in fields.items():
                value = data[key]
                if field.kind == "perms":
                    lines += [f"权限·{PERMS[k][0]}: {v}" for k, v in value.items()]
                elif field.kind in _PAGE_ONLY:
                    if field.kind == "images":
                        shown = f"{len(value)} 张"
                    else:
                        shown = brief(value, 40) or "未设置"
                    lines.append(f"{field.label}（在插件页面修改）: {shown}")
                else:
                    lines.append(f"{field.label}: {self._show(field.kind, value)}")
        return "\n".join(lines)

    @staticmethod
    def _show(kind: str, value: Any) -> str:
        if kind == "bool":
            return "开" if value else "关"
        if kind == "words":
            return " ".join(value)
        return str(value)

    async def load(self, pid: str, gid: str, text: str, level: Level) -> list[str]:
        """解析并保存，返回改动的字段名；有任何一行不合法就整体不保存。"""
        fields = {
            field.label: (section, key, field)
            for section, items in SECTIONS.items()
            for key, field in items.items()
            if field.kind not in ("perms", *_PAGE_ONLY)
        }
        perms = {f"权限·{label}": key for key, (label, _) in PERMS.items()}
        drafts: dict[str, dict[str, Any]] = {}
        changed: list[str] = []
        for line in text.splitlines():
            match = re.match(r"\s*([^:：\[\]]+?)\s*[:：]\s*(.*?)\s*$", line)
            if not match:
                continue
            label, raw = match.groups()
            if label in perms:
                if raw not in LEVELS:
                    raise ConfigError(f"{label} 只能填：{'、'.join(LEVELS)}")
                section, value = "perms", raw
            elif label in fields:
                section, key, field = fields[label]
                value = raw
                if field.kind == "bool":
                    value = args.parse_switch(raw)
                    if value is None:
                        raise ConfigError(f"{label} 只能填开或关")
            else:
                continue
            draft = drafts.setdefault(
                section, self.app.store.section(pid, gid, section)
            )
            if label in perms:
                current = draft["items"][perms[label]]
                if current != value:
                    if level > min(from_label(current), from_label(value)):
                        raise ConfigError(f"你的身份不能修改「{label}」")
                    draft["items"][perms[label]] = value
                    changed.append(label)
            else:
                before = draft[key]
                draft[key] = value
                draft = clean_section(section, draft)
                if draft[key] != before:
                    changed.append(label)
                drafts[section] = draft
        for section, draft in drafts.items():
            if draft != self.app.store.section(pid, gid, section):
                await self.app.store.save_section(pid, gid, section, draft)
        return changed

    def _scope(self, call: Call, gid: str) -> str:
        """跨群操作只允许机器人管理员，否则任何群管都能改别人的群。"""
        if gid == call.ctx.group_id:
            return gid
        if call.level is not Level.SUPERUSER:
            raise OpError("只有机器人管理员可以操作其他群的配置")
        if gid not in self.app.store.stored_group_ids(call.ctx.platform_id):
            raise OpError(f"没有找到群 {gid}")
        return gid

    async def cmd_config(self, call: Call) -> str:
        pid, gid, text = call.ctx.platform_id, call.ctx.group_id, call.args
        head = (text.split(maxsplit=1) or [""])[0]
        if re.fullmatch(r"-?\d{5,}", head) or head in self.app.store.stored_group_ids(
            pid
        ):
            gid = self._scope(call, head)
            text = text[len(head) :]
        if not text.strip():
            return f"【群管配置】{gid}\n{self.export(pid, gid)}"
        try:
            changed = await self.load(pid, gid, text, call.level)
        except ConfigError as exc:
            return f"没有保存：{exc}"
        if not changed:
            return "没有识别到改动。格式为每行一项「名称: 值」，可以先发「群管配置」导出再改"
        return f"【群管配置】已更新：{'、'.join(changed)}"

    async def cmd_reset(self, call: Call) -> str:
        pid, text = call.ctx.platform_id, call.args.strip()
        store = self.app.store
        if text.lower() == "all":
            if call.level is not Level.SUPERUSER:
                return "只有机器人管理员可以重置所有群"
            await store.drop_all_groups(pid)
            return "本平台所有群都已恢复跟随默认配置"
        gid = self._scope(call, text) if text else call.ctx.group_id
        await store.drop_section(pid, gid, None)
        where = "本群" if gid == call.ctx.group_id else f"群 {gid}"
        return f"{where}已恢复跟随默认配置"
