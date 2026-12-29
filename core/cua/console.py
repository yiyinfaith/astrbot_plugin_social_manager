"""管理员在页面上直接操作沙盒：有桌面的看画面、点击和打字，没有桌面的执行命令。

都通过官方 SDK 完成，不另外开放端口。只有 AstrBot 面板能调用，所以不检查会话的权限和余额；
这些操作不算群友的使用，不计入使用时长。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import secrets
import shlex
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from .drivers.base import brief
from .options import RUNNING, CuaError

if TYPE_CHECKING:
    from .service import CuaService, Live

SHOT_SECONDS = 15
INPUT_SECONDS = 30
# 操作之后等多久再截图，让画面来得及变化
SETTLE = 0.15
QUALITY = 75
ACTIONS_MAX = 50
TEXT_MAX = 5000
POINT_MAX = 20000
NOTCH_MAX = 30
# 面板前面常有代理，等太久会断开
RUN_SECONDS = 60
COMMAND_MAX = 20000
OUTPUT_MAX = 200_000
BUTTONS = ("left", "right", "middle")
# 浏览器的按键名 -> SDK 的按键名
KEYS = {
    "control": "ctrl",
    "ctrl": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "meta": "super",
    "enter": "enter",
    "escape": "escape",
    "tab": "tab",
    " ": "space",
    "backspace": "backspace",
    "delete": "delete",
    "insert": "insert",
    "home": "home",
    "end": "end",
    "pageup": "page_up",
    "pagedown": "page_down",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    **{f"f{i}": f"f{i}" for i in range(1, 13)},
}
_ESCAPES = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|[@-_])")


def _point(action: dict[str, Any], *names: str) -> list[int]:
    values = [action.get(x) for x in names]
    for value in values:
        good = isinstance(value, (int, float)) and not isinstance(value, bool)
        if not good or not 0 <= value <= POINT_MAX:
            raise CuaError("坐标无效")
    return [int(x) for x in values]


def _notches(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise CuaError("滚动的距离无效")
    return max(-NOTCH_MAX, min(NOTCH_MAX, value))


def _keys(value: Any) -> list[str]:
    if not isinstance(value, list) or not 0 < len(value) <= 5:
        raise CuaError("按键无效")
    found = []
    for name in value:
        name = str(name)
        key = KEYS.get(name.lower())
        if key is None and len(name) == 1 and "!" <= name <= "~":
            key = name
        if key is None:
            raise CuaError(f"不支持按键 {name[:20]}")
        found.append(key)
    return found


def parse(actions: Any) -> list[tuple[str, tuple[Any, ...]]]:
    """核对页面传来的操作，全部有效才执行。"""
    if not isinstance(actions, list) or not 0 < len(actions) <= ACTIONS_MAX:
        raise CuaError("操作无效")
    result: list[tuple[str, tuple[Any, ...]]] = []
    for action in actions:
        kind = action.get("type") if isinstance(action, dict) else None
        if kind == "click":
            x, y = _point(action, "x", "y")
            button = action.get("button") or "left"
            if button not in BUTTONS:
                raise CuaError("鼠标按键无效")
            if action.get("double") is True:
                result.append(("double_click", (x, y)))
            else:
                result.append(("click", (x, y, button)))
        elif kind == "drag":
            result.append(("drag", tuple(_point(action, "x", "y", "to_x", "to_y"))))
        elif kind == "scroll":
            x, y = _point(action, "x", "y")
            dx, dy = _notches(action.get("dx", 0)), _notches(action.get("dy", 0))
            result.append(("scroll", (x, y, dx, dy)))
        elif kind == "type":
            text = action.get("text")
            if not isinstance(text, str) or not 0 < len(text) <= TEXT_MAX:
                raise CuaError(f"文字应为 1～{TEXT_MAX} 个字")
            result.append(("type", (text,)))
        elif kind == "key":
            result.append(("keypress", (_keys(action.get("keys")),)))
        else:
            raise CuaError("操作无效")
    return result


class Console:
    def __init__(self, service: CuaService) -> None:
        self.service = service

    def desktop(self, umo: str) -> bool:
        live = self.service.live.get(umo)
        return bool(live and live.driver.desktop(live.booter))

    def _live(self, umo: str) -> Live:
        self.service.need_active()
        live = self.service.live.get(umo)
        if live is None:
            raise CuaError("沙盒没有运行，请先启动")
        if live.closing or live.discard:
            raise CuaError("沙盒正在回收")
        if live.item.state != RUNNING:
            raise CuaError("沙盒已停止，请先启动")
        return live

    @asynccontextmanager
    async def _operate(self, umo: str) -> AsyncIterator[Live]:
        """操作期间不回收；之后重新计算空闲时间，并保存改动。"""
        live = self._live(umo)
        live.manual += 1
        live.dirty = True
        try:
            yield live
        finally:
            live.manual -= 1
            live.item.active_at = int(time.time())
            live.dirty = True

    # ---------- 桌面 ----------

    async def open(self, umo: str) -> dict[str, Any]:
        """打开操作界面；桌面没有响应时改用命令行。"""
        live, note = self._live(umo), ""
        shown = None
        if live.driver.desktop(live.booter):
            try:
                shown = await self._shot(live, "")
            except CuaError as exc:
                note = f"{exc}，已改用命令行"
        what = "桌面" if shown else "命令行"
        await self.service.note_for(umo, "console", f"管理员打开了{what}")
        if shown:
            return {"mode": "desktop", **shown}
        home = await live.booter.channel.home()
        seconds = self._limit(live)
        return {"mode": "shell", "note": note, "cwd": home, "seconds": seconds}

    async def screen(self, umo: str, seen: str) -> dict[str, Any]:
        """现在的画面；和页面上的一样时不重复传。只看不算使用，不影响空闲回收。"""
        return await self._shot(self._live(umo), seen)

    async def _shot(self, live: Live, seen: str) -> dict[str, Any]:
        sandbox = live.driver.desktop(live.booter)
        if sandbox is None:
            raise CuaError("这个沙盒没有桌面")
        try:
            raw = await asyncio.wait_for(
                sandbox.screen.screenshot(format="jpeg", quality=QUALITY), SHOT_SECONDS
            )
        except Exception as exc:
            raise CuaError(f"桌面没有响应（{brief(exc)}）") from exc
        mark = hashlib.blake2b(raw, digest_size=8).hexdigest()
        if mark == seen:
            return {"seen": mark}
        kind = "png" if raw.startswith(b"\x89PNG") else "jpeg"
        image = f"data:image/{kind};base64,{base64.b64encode(raw).decode()}"
        return {"seen": mark, "image": image}

    async def input(self, umo: str, actions: Any, seen: str) -> dict[str, Any]:
        """依次执行鼠标和键盘操作，返回之后的画面。"""
        steps = parse(actions)
        async with self._operate(umo) as live:
            sandbox = live.driver.desktop(live.booter)
            if sandbox is None:
                raise CuaError("这个沙盒没有桌面")
            try:
                async with asyncio.timeout(INPUT_SECONDS):
                    for name, args in steps:
                        keyboard = name in ("type", "keypress")
                        target = sandbox.keyboard if keyboard else sandbox.mouse
                        await getattr(target, name)(*args)
            except Exception as exc:
                raise CuaError(f"操作没有完成：{brief(exc)}") from exc
            await asyncio.sleep(SETTLE)
            return await self._shot(live, seen)

    # ---------- 命令行 ----------

    @staticmethod
    def _limit(live: Live) -> int:
        return min(RUN_SECONDS, live.driver.patience)

    async def run(self, umo: str, command: Any, cwd: Any) -> dict[str, Any]:
        """执行一条命令；每条都是新的进程，所以把所在的文件夹带到下一条。"""
        if not isinstance(command, str) or not command.strip():
            raise CuaError("请输入命令")
        if len(command) > COMMAND_MAX or "\0" in command:
            raise CuaError(f"命令太长，最多 {COMMAND_MAX} 个字")
        cwd = cwd if isinstance(cwd, str) and "\0" not in cwd else ""
        mark = secrets.token_hex(8)
        script = (
            f"""trap 'c=$?; printf "\\n{mark}%s\\n" "$PWD"; exit $c' EXIT\n"""
            f"cd -- {shlex.quote(cwd or '.')} 2>/dev/null || cd\n{command}\n"
        )
        limit = self._limit(self._live(umo))
        # 超时由沙盒里的 timeout 结束，已经输出的内容还在
        full = (
            "S=$(command -v bash || echo sh); if command -v timeout >/dev/null; then"
            f' timeout -k 2 {limit} "$S" -c {shlex.quote(script)};'
            f' else "$S" -c {shlex.quote(script)}; fi </dev/null'
        )
        async with self._operate(umo) as live:
            if not await self.service.resume(live):
                raise CuaError("沙盒已经不在了，请重新启动")
            shell, start = live.driver.shell(live.booter), time.monotonic()
            try:
                result = await shell.exec(full, timeout=limit + 10)
            except Exception as exc:
                raise CuaError(f"命令没有执行完：{brief(exc)}") from exc
        out, err = str(result.get("stdout") or ""), str(result.get("stderr") or "")
        # 标记前面加了一个换行；有的服务端会去掉输出首尾的空白
        out, found, rest = out.rpartition(mark)
        if found:
            cwd, _, tail = rest.partition("\n")
            out = out.removesuffix("\n") + tail
        else:
            out = rest
        code = result.get("exit_code")
        return {
            "stdout": _tidy(out),
            "stderr": _tidy(err),
            "code": code,
            "timeout": bool(code) and time.monotonic() - start >= limit,
            "cwd": cwd,
        }


def _tidy(text: str) -> str:
    text = _ESCAPES.sub("", text).replace("\r\n", "\n")
    if len(text) > OUTPUT_MAX:
        text = f"（前面的 {len(text) - OUTPUT_MAX} 个字没有显示）\n{text[-OUTPUT_MAX:]}"
    return text
