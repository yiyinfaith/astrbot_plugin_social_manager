"""宵禁：每天固定时段全体禁言。

不使用按时间点触发的定时任务，而是周期性比较「现在是否该宵禁」和「是否已经宵禁」，
这样重启、断线或执行失败后都能自己恢复到正确状态。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from astrbot.api import logger
from astrbot.api.message_components import Plain

from ..platforms.base import OpError

if TYPE_CHECKING:
    from ..app import App, Call


def parse_clock(text: str) -> str:
    match = re.fullmatch(r"(\d{1,2})[:：](\d{1,2})", text.strip())
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise OpError("时间格式应为 HH:MM，如 23:00")
    return f"{int(match[1]):02d}:{int(match[2]):02d}"


def in_window(now: str, start: str, end: str) -> bool:
    """判断时刻是否落在时段内，支持 23:00～06:00 这样的跨天时段。"""
    if start < end:
        return start <= now < end
    return now >= start or now < end


class CurfewService:
    def __init__(self, app: App) -> None:
        self.app = app
        self._warned: set[tuple[str, str]] = set()
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def handlers(self) -> dict[str, Any]:
        return {"curfew_on": self.cmd_on, "curfew_off": self.cmd_off}

    def now(self) -> str:
        zone = self.app.context.get_config().get("timezone")
        try:
            tz = ZoneInfo(zone) if zone else None
        except Exception:
            tz = None
        return datetime.now(tz).strftime("%H:%M")

    def _lock(self, pid: str, gid: str) -> asyncio.Lock:
        """同一个群的宵禁操作排队，否则取消时正在执行的开启会把记录写回来。"""
        return self._locks.setdefault((pid, gid), asyncio.Lock())

    async def tick(self) -> None:
        now = self.now()
        for pid, gid, _ in self.app.store.curfews():
            async with self._lock(pid, gid):
                data = self.app.store.curfew(pid, gid)
                if data is None:
                    continue
                wanted = in_window(now, data["start"], data["end"])
                if wanted != data["active"]:
                    await self._switch(pid, gid, data, wanted)

    async def _switch(
        self, pid: str, gid: str, data: dict[str, Any], enable: bool
    ) -> bool:
        """切换宵禁状态；失败时保持原状态，下一轮继续尝试。"""
        key = (pid, gid)
        ops = self.app.ops.get(pid)
        if ops is None:
            return False
        ctx = ops.stored_context(gid)
        try:
            await ops.whole_mute(ctx, enable)
        except Exception as exc:
            if key not in self._warned:
                self._warned.add(key)
                action = "开启" if enable else "解除"
                logger.warning(
                    "[群管] 群 %s %s宵禁失败，会继续重试：%s", gid, action, exc
                )
            return False
        self._warned.discard(key)
        await self.app.store.save_curfew(pid, gid, data["start"], data["end"], enable)
        text = (
            f"宵禁开始，全体禁言至 {data['end']}，大家早点休息"
            if enable
            else "宵禁结束，可以发言了"
        )
        try:
            await ops.send(ctx, [Plain(text)])
        except Exception:
            logger.warning("[群管] 群 %s 宵禁通知发送失败", gid, exc_info=True)
        return True

    async def set(self, pid: str, gid: str, start: str, end: str) -> bool:
        """保存时段并立即应用；返回 False 表示已保存但暂时没能切换。"""
        start, end = parse_clock(start), parse_clock(end)
        if start == end:
            raise OpError("开始时间和结束时间不能相同")
        async with self._lock(pid, gid):
            old = self.app.store.curfew(pid, gid)
            active = bool(old and old["active"])
            await self.app.store.save_curfew(pid, gid, start, end, active)
            self._warned.discard((pid, gid))
            wanted = in_window(self.now(), start, end)
            if wanted == active:
                return True
            data = {"start": start, "end": end}
            return await self._switch(pid, gid, data, wanted)

    async def clear(self, pid: str, gid: str) -> bool:
        """取消宵禁；正在宵禁时先解除全体禁言，解除失败则保留记录并报错。"""
        async with self._lock(pid, gid):
            data = self.app.store.curfew(pid, gid)
            if data is None:
                return False
            if data["active"]:
                ops = self.app.ops.get(pid)
                if ops is None:
                    raise OpError("机器人不在线，暂时无法解除全体禁言")
                await ops.whole_mute(ops.stored_context(gid), False)
            await self.app.store.delete_curfew(pid, gid)
            return True

    async def cmd_on(self, call: Call) -> str:
        times = re.findall(r"\d{1,2}[:：]\d{1,2}", call.args)
        if len(times) != 2:
            current = self.app.store.curfew(call.ctx.platform_id, call.ctx.group_id)
            if current and not call.args:
                return f"本群宵禁时段：{current['start']}～{current['end']}"
            return "用法：开启宵禁 HH:MM HH:MM，如 开启宵禁 23:00 06:00"
        applied = await self.set(call.ctx.platform_id, call.ctx.group_id, *times)
        start, end = map(parse_clock, times)
        text = f"本群宵禁已设置：每天 {start}～{end} 全体禁言"
        return text if applied else f"{text}\n全体禁言暂时没有切换成功，会自动重试"

    async def cmd_off(self, call: Call) -> str:
        if await self.clear(call.ctx.platform_id, call.ctx.group_id):
            return "本群宵禁已取消"
        return "本群没有设置宵禁"
