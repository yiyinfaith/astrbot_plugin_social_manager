"""群友信息、清理不活跃成员和给大模型的群信息。"""

from __future__ import annotations

import html
import json
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Image, Plain
from astrbot.api.util import SessionController, SessionFilter, session_waiter

from .. import args, clock
from ..platforms.base import Member, OpError

if TYPE_CHECKING:
    from ..app import App, Call

PAGE_ROWS = 300
CLEAN_MAX = 100
CONFIRM_SECONDS = 60
# 给大模型的成员数：全量返回会撑爆上下文；人少时才附上等级、进群时间这些
TOOL_MEMBERS = 200
TOOL_DETAILED = 20
_ROLES = {"owner": "群主", "admin": "管理员"}
_HEADS = ["进群时间", "昵称", "ID", "身份"]
_LEVEL_HEADS = ["群等级", "最后发言"]

_TEMPLATE = """<!doctype html><meta charset="utf-8"><style>
body{margin:0;padding:24px;background:#fff;color:#1b1c1d;width:760px;
font:14px/1.6 "Noto Sans CJK SC","Noto Sans SC","Microsoft YaHei",sans-serif}
h1{font-size:20px;margin:0 0 4px}p{margin:0 0 16px;color:#666}
table{width:100%;border-collapse:collapse}
th,td{padding:6px 10px;text-align:left;border-bottom:1px solid #eee;white-space:nowrap}
th{background:#e8f3fa;font-weight:500}
</style><h1>{{ title }}</h1><p>{{ note }}</p>
<table><tr>{% for h in heads %}<th>{{ h }}</th>{% endfor %}</tr>
{% for row in rows %}<tr>{% for c in row %}<td>{{ c }}</td>{% endfor %}</tr>
{% endfor %}</table>"""


class SenderFilter(SessionFilter):
    """只拦截发起人自己的消息；默认的过滤器会在等待期间吞掉整个群的消息。"""

    def filter(self, event: Any) -> str:
        return f"social_manager:{event.unified_msg_origin}:{event.get_sender_id()}"


def day(timestamp: int | None) -> str:
    if not timestamp:
        return "—"
    return clock.local(timestamp).strftime("%Y-%m-%d")


class MemberService:
    def __init__(self, app: App) -> None:
        self.app = app

    def handlers(self) -> dict[str, Any]:
        return {"members": self.cmd_members, "clean": self.cmd_clean}

    async def _table(
        self, title: str, note: str, heads: list[str], rows: list[list[str]]
    ) -> list[Any]:
        """把表格渲染成图片；渲染服务不可用时退回文本。"""
        data = {
            "title": html.escape(title),
            "note": html.escape(note),
            "heads": heads,
            "rows": [[html.escape(c) for c in row] for row in rows],
        }
        try:
            url = str(await self.app.render(_TEMPLATE, data))
            return [Image.fromURL(url) if url.startswith("http") else Image(file=url)]
        except Exception as exc:
            logger.warning("[社交] 渲染成员图片失败，改发文本：%s", exc)
            lines = [title, note, *(" | ".join(r) for r in rows[:60])]
            if len(rows) > 60:
                lines.append(f"……还有 {len(rows) - 60} 人")
            return [Plain("\n".join(lines))]

    # ---------- 大模型工具 ----------

    @staticmethod
    def _dump(**data: Any) -> str:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _brief(member: Member, detailed: bool) -> dict[str, Any]:
        row: dict[str, Any] = {
            "user_id": member.user_id,
            "nickname": member.nickname,
            "group_card": member.card,
            "role": _ROLES.get(member.role, "成员"),
        }
        if detailed:
            row.update(
                title=member.title,
                level=member.level,
                join_time=day(member.join_time),
                last_sent_time=day(member.last_sent),
            )
        return {k: v for k, v in row.items() if v not in (None, "", "—")}

    async def tool_members(self, call: Call, keyword: str) -> str:
        needle = keyword.strip().casefold()
        found = [
            m
            for m in await call.ops.members(call.ctx)
            if not needle
            or any(
                needle in x.casefold() for x in (m.user_id, m.nickname, m.card, m.title)
            )
        ]
        # 群主和管理员排在前面，名单被截断时也能看到
        found.sort(
            key=lambda m: ("owner", "admin").index(m.role) if m.role in _ROLES else 2
        )
        detailed = len(found) <= TOOL_DETAILED
        data: dict[str, Any] = {
            "group_id": call.ctx.group_id,
            "count": len(found),
            "members": [self._brief(m, detailed) for m in found[:TOOL_MEMBERS]],
        }
        if len(found) > TOOL_MEMBERS:
            data["note"] = f"只列出前 {TOOL_MEMBERS} 人，请用 keyword 缩小范围"
        return self._dump(**data)

    async def tool_group(self, call: Call) -> str:
        info = await call.ops.group_detail(call.ctx)
        members = await call.ops.members(call.ctx)
        me = call.ops.bot_id(call.ctx)
        data = {
            "group_id": call.ctx.group_id,
            **info,
            "member_count": info.get("member_count") or len(members),
            "owner": [self._brief(m, False) for m in members if m.role == "owner"],
            "admins": [self._brief(m, False) for m in members if m.role == "admin"],
            "my_role": next(
                (_ROLES.get(m.role, "成员") for m in members if m.user_id == me), ""
            ),
        }
        return self._dump(**{k: v for k, v in data.items() if v not in (None, "", [])})

    async def tool_albums(self, call: Call) -> str:
        albums = await call.ops.albums(call.ctx)
        return self._dump(
            albums=[{"name": x["name"], "count": x["count"]} for x in albums]
        )

    # ---------- 指令 ----------

    @staticmethod
    def _row(member: Member, has_level: bool) -> list[str]:
        row = [
            day(member.join_time),
            member.name[:20],
            member.user_id,
            _ROLES.get(member.role, "成员"),
        ]
        if has_level:
            row += [str(member.level or 0), day(member.last_sent)]
        return row

    async def cmd_members(self, call: Call) -> None:
        members = await call.ops.members(call.ctx)
        if not members:
            raise OpError("没有获取到成员")
        members.sort(key=lambda m: m.join_time)
        info = await call.ops.group_info(call.ctx)
        has_level = any(m.level is not None for m in members)
        note = f"共 {len(members)} 人"
        if len(members) > PAGE_ROWS:
            note += f"，只显示最早进群的 {PAGE_ROWS} 人"
        chain = await self._table(
            f"{info.get('name') or '本群'} · 群友信息",
            note,
            _HEADS + (_LEVEL_HEADS if has_level else []),
            [self._row(m, has_level) for m in members[:PAGE_ROWS]],
        )
        await call.event.send(call.event.chain_result(chain))

    async def inactive(self, call: Call, days: int, level: int) -> list[Member]:
        """找出可清理的成员，排除机器人、群主、管理员、超管和发指令的人。"""
        limit = time.time() - days * 86400
        keep = {call.ops.bot_id(call.ctx), str(call.event.get_sender_id())}
        keep.update(self.app.superusers(call.event.unified_msg_origin))
        result = []
        for member in await call.ops.members(call.ctx):
            # 没发过言的新人按进群时间算，避免刚进来就被清理
            active = max(member.last_sent or 0, member.join_time)
            if (
                member.user_id not in keep
                and member.role == "member"
                and 0 < active < limit
                and (member.level or 0) < level
            ):
                result.append(member)
        result.sort(key=lambda m: m.last_sent or 0)
        return result

    async def cmd_clean(self, call: Call) -> str | None:
        numbers = call.args.split()
        if len(numbers) > 2 or not all(x.isdecimal() for x in numbers):
            return "用法：清理群友 [未发言天数] [群等级]，默认 30 天、10 级"
        days = args.number(numbers[0]) if numbers else 30
        level = args.number(numbers[1]) if len(numbers) > 1 else 10
        if not 1 <= days <= 3650:
            return "未发言天数应在 1～3650 之间"
        found = await self.inactive(call, days, level)
        if not found:
            return "没有符合条件的群友"
        batch = found[:CLEAN_MAX]
        note = f"{days} 天内没有发言且群等级低于 {level} 的共 {len(found)} 人"
        if len(found) > CLEAN_MAX:
            note += f"，本次处理前 {CLEAN_MAX} 人"
        chain = await self._table(
            "待清理的群友",
            note,
            _HEADS + _LEVEL_HEADS,
            [self._row(m, True) for m in batch],
        )
        chain.append(
            Plain(
                f"\n{note}。{CONFIRM_SECONDS} 秒内发送「确认清理」执行，"
                "或「取消清理」放弃"
            )
        )
        await call.event.send(call.event.chain_result(chain))

        @session_waiter(timeout=CONFIRM_SECONDS)
        async def confirm(controller: SessionController, event: Any) -> None:
            text = event.message_str.strip()
            if text == "取消清理":
                await event.send(event.plain_result("已取消"))
                controller.stop()
            elif text == "确认清理":
                # 先结束等待：踢人可能超过等待时长，重复确认也不能再执行一遍
                controller.stop()
                await event.send(event.plain_result(await self._kick(call, batch)))

        try:
            await confirm(call.event, SenderFilter())
        except TimeoutError:
            return "没有收到确认，已取消清理"
        return None

    async def _kick(self, call: Call, batch: list[Member]) -> str:
        done, failed = 0, []
        for member in batch:
            try:
                await call.ops.kick(call.ctx, member.user_id)
                done += 1
            except OpError as exc:
                failed.append(f"{member.name}（{member.user_id}）：{exc}")
        lines = [f"清理完成，移出 {done} 人"]
        if failed:
            lines.append(f"{len(failed)} 人失败：")
            lines += failed[:10]
        return "\n".join(lines)
