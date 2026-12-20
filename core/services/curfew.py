"""宵禁：每日时段在插件页面设置；「开启宵禁」「关闭宵禁」立即生效。

不使用按时间点触发的定时任务，而是周期性比较「现在是否该宵禁」和「是否已经宵禁」，
这样重启、断线或执行失败后都能自己恢复到正确状态。
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain

from .. import clock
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

    def _clock(self) -> datetime:
        clock.configure(self.app.context.get_config().get("timezone"))
        return clock.now()

    def now(self) -> str:
        return self._clock().strftime("%H:%M")

    def next_time(self, clock: str) -> int:
        """下一次到达 HH:MM 的时间戳。"""
        now = self._clock()
        hour, minute = map(int, clock.split(":"))
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        return int(at.timestamp())

    def _lock(self, pid: str, gid: str) -> asyncio.Lock:
        """同一个群的宵禁操作排队，否则取消时正在执行的开启会把记录写回来。"""
        return self._locks.setdefault((pid, gid), asyncio.Lock())

    @staticmethod
    def _blank() -> dict[str, Any]:
        return {"start": "", "end": "", "active": False, "hold": None, "until": 0}

    def _in_schedule(self, data: dict[str, Any], now: str) -> bool:
        return bool(data["start"]) and in_window(now, data["start"], data["end"])

    def _wanted(self, data: dict[str, Any], now: str) -> bool:
        if data["hold"] is not None:
            return data["hold"]
        return self._in_schedule(data, now)

    async def _save(self, pid: str, gid: str, data: dict[str, Any]) -> None:
        """没有时段、也没有临时状态的记录不再需要。"""
        if not data["start"] and not data["active"] and data["hold"] is None:
            await self.app.store.delete_curfew(pid, gid)
            return
        await self.app.store.save_curfew(
            pid,
            gid,
            data["start"],
            data["end"],
            data["active"],
            data["hold"],
            data["until"],
        )

    async def _halted(self, pid: str, gid: str) -> bool:
        """群不能使用机器人时不再开始宵禁；已经开始的照常结束。"""
        return self.app.access.group_denied(
            pid, gid
        ) or await self.app.billing.group_stopped(pid, gid)

    async def tick(self) -> None:
        now, stamp = self.now(), time.time()
        for pid, gid, _ in self.app.store.curfews():
            async with self._lock(pid, gid):
                data = self.app.store.curfew(pid, gid)
                if data is None:
                    continue
                if (
                    data["hold"] is not None
                    and data["until"]
                    and stamp >= data["until"]
                ):
                    data["hold"], data["until"] = None, 0
                    await self._save(pid, gid, data)
                wanted = self._wanted(data, now)
                if wanted and not data["active"] and await self._halted(pid, gid):
                    continue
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
                    "[社交] 群 %s %s宵禁失败，会继续重试：%s", gid, action, exc
                )
            return False
        self._warned.discard(key)
        await self._save(pid, gid, {**data, "active": enable})
        if enable and data["end"]:
            text = f"宵禁开始，全体禁言至 {data['end']}，大家早点休息"
        else:
            text = "宵禁开始，全体禁言" if enable else "宵禁结束，可以发言了"
        try:
            if ops.has_channels:
                ctx.channel_id = await ops.default_channel(gid)
            await ops.send(ctx, [Plain(text)])
        except Exception:
            logger.warning("[社交] 群 %s 宵禁通知发送失败", gid, exc_info=True)
        return True

    async def set(self, pid: str, gid: str, start: str, end: str) -> bool:
        """保存每日时段并立即应用；返回 False 表示已保存但暂时没能切换。"""
        start, end = parse_clock(start), parse_clock(end)
        if start == end:
            raise OpError("开始时间和结束时间不能相同")
        async with self._lock(pid, gid):
            data = self.app.store.curfew(pid, gid) or self._blank()
            data.update(start=start, end=end)
            if data["hold"]:
                # 「开启宵禁」跟着新时段的结束时间走
                data["until"] = self.next_time(end)
            else:
                # 「关闭宵禁」跳过的是旧时段的那一次，换了时段就按新时段来
                data["hold"], data["until"] = None, 0
            await self._save(pid, gid, data)
            self._warned.discard((pid, gid))
            wanted = self._wanted(data, self.now())
            if wanted == data["active"]:
                return True
            return await self._switch(pid, gid, data, wanted)

    async def clear(self, pid: str, gid: str) -> bool:
        """删除宵禁记录；正在宵禁时先解除全体禁言，解除失败则保留记录并报错。"""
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
        if call.args.strip():
            return "开启宵禁不需要参数，会立即全体禁言；每天的宵禁时段请在插件页面设置"
        pid, gid = call.ctx.platform_id, call.ctx.group_id
        async with self._lock(pid, gid):
            data = self.app.store.curfew(pid, gid) or self._blank()
            await call.ops.whole_mute(call.ctx, True)
            data.update(
                active=True,
                hold=True,
                until=self.next_time(data["end"]) if data["start"] else 0,
            )
            await self._save(pid, gid, data)
            self._warned.discard((pid, gid))
        if data["start"]:
            return f"宵禁已开启，全体禁言至 {data['end']}"
        return "宵禁已开启，全体禁言，发送「关闭宵禁」解除"

    async def cmd_off(self, call: Call) -> str:
        pid, gid = call.ctx.platform_id, call.ctx.group_id
        async with self._lock(pid, gid):
            data = self.app.store.curfew(pid, gid)
            scheduled = bool(data) and self._in_schedule(data, self.now())
            if data is None or not (data["active"] or scheduled):
                return "本群现在没有在宵禁"
            await call.ops.whole_mute(call.ctx, False)
            if scheduled:
                # 在每日时段内解除，要跳过本次，否则下一轮检查又会禁言
                data.update(hold=False, until=self.next_time(data["end"]))
            else:
                data.update(hold=None, until=0)
            data["active"] = False
            await self._save(pid, gid, data)
            self._warned.discard((pid, gid))
        if scheduled:
            return f"宵禁已解除，本次跳过，下次 {data['start']} 照常开始"
        return "宵禁已解除"
