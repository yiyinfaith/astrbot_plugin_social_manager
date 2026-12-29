"""Android 沙盒：CUA 只会启动模拟器，暂停、重新连接和删除由插件用模拟器自带的命令完成。

一台模拟器的名称同时是虚拟设备的名称。关掉以后虚拟设备还在，再启动时里面的内容不变。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import psutil
from astrbot.api import logger

from ..guest import Guest
from ..options import CuaError
from ..plain import PlainGuest
from ..systems import ANDROID
from .base import ShellChannel, brief, need, need_params
from .plain import scratch

HOME = "/sdcard"
STORAGE = "/storage/emulated/0"
TEMP = "/data/local/tmp"
# 模拟器的控制端口都是偶数，后面一个是 adb 的端口
PORTS = range(5554, 5684, 2)
# 第一次启动要几分钟，服务器慢时更久
BOOT_SECONDS = 900
KILL_SECONDS = 15
COPY_SECONDS = 600
# 逐字输入很慢，长的改用粘贴
TYPE_MAX = 200
# 滚动一格相当于手指划过多少像素
NOTCH = 120
# 系统忙时会弹出「没有响应」，挡住画面；启动过程中就要设好，启动完以后再设不会马上生效
QUIET = "settings put global hide_error_dialogs 1"
# 系统启动完以后，共享存储还要过一会儿才能用；手机卡顿时界面会自己重启，也会断开一会儿
READY = (
    f'[ "$(getprop sys.boot_completed)" = 1 ] && ls {HOME}/Android >/dev/null 2>&1'
    " && echo ready"
)
READY_SECONDS = 150
# 进不了 /sdcard 时，命令还没有执行
NO_STORAGE = 97
LOST_STORAGE = "Transport endpoint is not connected"

KEYCODES = {
    "ctrl": 113,
    "shift": 59,
    "alt": 57,
    "super": 3,
    "enter": 66,
    # 手机上没有 Esc，对应的是返回键
    "escape": 4,
    "tab": 61,
    "space": 62,
    "backspace": 67,
    "delete": 112,
    "insert": 124,
    "home": 122,
    "end": 123,
    "page_up": 92,
    "page_down": 93,
    "up": 19,
    "down": 20,
    "left": 21,
    "right": 22,
    **{f"f{i}": 130 + i for i in range(1, 13)},
    **{chr(97 + i): 29 + i for i in range(26)},
    **{str(i): 7 + i for i in range(10)},
    **dict(
        zip(",.;'/\\[]-=`", (55, 56, 74, 75, 76, 73, 71, 72, 69, 70, 68), strict=True)
    ),
}


class Emulators:
    """本机上的 Android 模拟器。"""

    def __init__(self) -> None:
        name = "cua_sandbox.runtime.android_emulator"
        try:
            self.sdk = importlib.import_module(name)
            self.state = importlib.import_module("cua_sandbox.sandbox_state")
            image = importlib.import_module("cua_sandbox.image").Image
        except (ImportError, AttributeError) as exc:
            raise CuaError(f"CUA SDK 的接口有变化：{brief(exc)}") from exc
        need(self.sdk, "CUA 的 Android 模拟器", ("_AVD_HOME", "_sdk_path", "_find_bin"))
        need(self.state, "CUA 的沙盒记录", ("load", "delete"))
        need(image, "CUA 的镜像", ("android",))
        runtime = getattr(self.sdk, "AndroidEmulatorRuntime", None)
        need(runtime, "CUA 的 Android 模拟器", ("start", "is_ready"))
        fields = ("runtime_type", "image", "host", "api_port", "grpc_port")
        fields += ("adb_serial", "sdk_root", "os_type")
        need_params(self.state, "CUA 的沙盒记录", {"save": fields})
        self.image = image
        self._lock = threading.Lock()
        self._taken: set[int] = set()

    # ---------- 查询 ----------

    def _folder(self, name: str) -> Path:
        return Path(self.sdk._AVD_HOME) / f"{name}.avd"

    def knows(self, name: str) -> bool:
        """是不是 Android 的沙盒。"""
        return self._folder(name).is_dir() or (
            (self.state.load(name) or {}).get("runtime_type") == "androidemulator"
        )

    @staticmethod
    def _process(name: str) -> psutil.Process | None:
        for process in psutil.process_iter(["cmdline"]):
            line = process.info["cmdline"] or []
            if "-avd" in line and name in line:
                return process
        return None

    async def status(self, name: str) -> str:
        if await asyncio.to_thread(self._process, name):
            return "running"
        return "stopped" if self._folder(name).is_dir() else ""

    def _adb(self) -> str:
        return self.sdk._find_bin(self.sdk._sdk_path(), "adb")

    async def adb(self, name: str, *args: str, seconds: float = 30) -> str:
        state = self.state.load(name) or {}
        serial = state.get("adb_serial")
        if not serial:
            raise CuaError("没有这个 Android 沙盒的连接记录")
        return await run_adb(self._adb(), serial, *args, seconds=seconds)

    # ---------- 启动 ----------

    def remember(self, name: str, port: int, sdk_root: str | None = None) -> None:
        """写进 CUA 的记录，它按名称重新连接时要用；临时创建的它自己不写。"""
        self.state.save(
            name,
            runtime_type="androidemulator",
            image=self.image.android().to_dict(),
            host="localhost",
            api_port=port,
            grpc_port=port - 1 + 3000,
            adb_serial=f"emulator-{port - 1}",
            sdk_root=sdk_root or str(self.sdk._sdk_path()),
            os_type="android",
        )

    def _port(self) -> int:
        """找一对没有用的端口；同时启动几台时不会拿到同一对。"""
        with self._lock:
            for console in PORTS:
                if console + 1 in self._taken:
                    continue
                try:
                    for port in (console, console + 1):
                        with socket.socket() as test:
                            test.bind(("127.0.0.1", port))
                except OSError:
                    continue
                self._taken.add(console + 1)
                return console + 1
        raise CuaError("没有空闲的端口，不能再启动 Android 沙盒")

    async def boot(self, name: str, cpu: int, memory: int) -> None:
        """启动一台，还没有时新建。"""
        port = await asyncio.to_thread(self._port)
        self.remember(name, port)
        stop = threading.Event()
        try:
            # CUA 的启动过程会一直占着线程，不能放在 AstrBot 的事件循环里
            await asyncio.to_thread(self._boot, name, port, cpu, memory, stop)
            await self.ready(name)
        except subprocess.TimeoutExpired as exc:
            if "--install" in exc.cmd:
                text = "Android SDK 太大，没有在 10 分钟内装好，请按说明文档手动安装"
                raise CuaError(text) from exc
            raise CuaError("Android 模拟器启动失败：没有响应") from exc
        except (OSError, RuntimeError) as exc:
            raise CuaError(f"Android 模拟器启动失败：{brief(exc)}") from exc
        finally:
            # 插件停用时，线程里的等待也要结束，不然 AstrBot 退不出去
            stop.set()
            self._taken.discard(port)

    def _boot(
        self, name: str, port: int, cpu: int, memory: int, stop: threading.Event
    ) -> None:
        owner = self

        class Emulator(self.sdk.AndroidEmulatorRuntime):  # type: ignore[misc]
            async def is_ready(self, info: Any, timeout: float = 0) -> bool:
                process, end = self._proc, time.monotonic() + BOOT_SECONDS
                # 没有人读的话，模拟器的输出写满后会卡住
                threading.Thread(target=_drain, args=(process,), daemon=True).start()
                while time.monotonic() < end and not stop.is_set():
                    if owner.state.load(name) is None:
                        # 还没启动完就被删掉了
                        await owner.delete(name)
                        raise CuaError("沙盒已经删除")
                    if process.poll() is not None:
                        raise CuaError("模拟器启动后退出了")
                    with contextlib.suppress(CuaError):
                        await owner.adb(name, "shell", QUIET, seconds=10)
                    try:
                        return await super().is_ready(info, 5)
                    except (TimeoutError, subprocess.TimeoutExpired):
                        continue
                raise CuaError("已经取消" if stop.is_set() else "模拟器启动太慢")

        options: dict[str, Any] = {"adb_port": port}
        if cpu:
            options["cpu_count"] = cpu
        if memory:
            options["memory_mb"] = memory
        asyncio.run(Emulator(**options).start(self.image.android(), name))

    async def wake(self, name: str) -> None:
        """继续运行暂停的；没有暂停也没有关系。"""
        await self.adb(name, "emu", "avd", "start")
        await self.ready(name)
        # 暂停期间里面的时钟不走
        await self.adb(name, "shell", f"su 0 date @{int(time.time())}")

    async def ready(self, name: str) -> None:
        """等到共享存储可以用。"""
        end = time.monotonic() + READY_SECONDS
        while time.monotonic() < end:
            with contextlib.suppress(CuaError):
                if "ready" in await self.adb(name, "shell", READY):
                    return
            await asyncio.sleep(1)
        raise CuaError("Android 沙盒没有响应")

    # ---------- 暂停和删除 ----------

    async def suspend(self, name: str) -> None:
        # 先写进磁盘，暂停期间服务器重启时不会丢
        await self.adb(name, "shell", "sync")
        reply = await self.adb(name, "emu", "avd", "stop")
        if "KO" in reply:
            raise CuaError(f"Android 沙盒没能暂停：{reply.strip()[:200]}")

    async def delete(self, name: str) -> None:
        process = await asyncio.to_thread(self._process, name)
        if process:
            try:
                await self.adb(name, "emu", "kill")
            except CuaError as exc:
                logger.debug("[社交] 模拟器没有响应，直接结束：%s", exc)
            await asyncio.to_thread(_finish, process)
        folder = self._folder(name)
        if folder.is_dir():
            await asyncio.to_thread(shutil.rmtree, folder)
        folder.with_suffix(".ini").unlink(missing_ok=True)
        self.state.delete(name)


def _drain(process: subprocess.Popen[bytes]) -> None:
    if process.stderr:
        with contextlib.suppress(OSError, ValueError):
            while process.stderr.read(65536):
                pass
    process.wait()


def _finish(process: psutil.Process) -> None:
    with contextlib.suppress(psutil.NoSuchProcess):
        try:
            process.wait(KILL_SECONDS)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(KILL_SECONDS)


async def run_adb(adb: str, serial: str, *args: str, seconds: float = 30) -> str:
    process = await asyncio.create_subprocess_exec(
        adb,
        "-s",
        serial,
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), seconds)
    except TimeoutError:
        raise CuaError("Android 沙盒没有响应") from None
    finally:
        if process.returncode is None:
            process.kill()
    text = output.decode("utf-8", "replace")
    if process.returncode:
        # 原因在最后，前面是传输进度
        raise CuaError(text.strip()[-190:] or f"adb 返回了 {process.returncode}")
    return text


# ---------- 官方组件里 Android 不能用的部分 ----------


class AndroidShell:
    """命令从 /sdcard 开始执行，不然是在只读的根目录。"""

    def __init__(self, original: Any, channel: AndroidChannel) -> None:
        self._original = original
        self._channel = channel

    async def run(self, command: str, timeout: int = 30) -> Any:
        command = f"cd {HOME} || exit {NO_STORAGE}\n{command}"
        result = await self._original.run(command, timeout=timeout)
        if result.returncode == NO_STORAGE and f"cd: {HOME}" in result.stderr:
            await self._channel.ready()
            result = await self._original.run(command, timeout=timeout)
        return result


class AndroidFiles:
    """传文件；列出、读取和删除由官方组件用命令完成。"""

    def __init__(self, channel: AndroidChannel) -> None:
        self._channel = channel

    async def upload(self, local: str, remote: str) -> None:
        await self._channel.place(Path(local), full(remote))

    async def write_text(self, path: str, content: str) -> None:
        async with scratch() as folder:
            local = folder / "file"
            local.write_bytes(content.encode())
            await self.upload(str(local), path)


class AndroidSearch:
    """/sdcard 是链接，grep 不会进去，要换成它指向的目录。"""

    def __init__(self, original: Any) -> None:
        self._original = original

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)

    async def search_files(self, *, path: str | None = None, **options: Any) -> Any:
        path = re.sub(f"^{HOME}(?=/|$)", STORAGE, full(path or HOME))
        found = await self._original.search_files(path=path, **options)
        return {k: _short(v) if k == "content" else v for k, v in found.items()}


def _short(text: str) -> str:
    return text.replace(f"{STORAGE}/", f"{HOME}/")


class AndroidMouse:
    def __init__(self, original: Any, channel: AndroidChannel) -> None:
        self._original = original
        self._channel = channel

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)

    async def _swipe(self, *points: int, millis: int) -> None:
        shown = " ".join(str(max(0, int(x))) for x in points)
        await self._channel.run(f"input swipe {shown} {millis}", 20)

    async def click(self, x: int, y: int, button: str = "left") -> None:
        if button == "right":
            return await self.right_click(x, y)
        await self._original.click(x, y)

    async def right_click(self, x: int, y: int) -> None:
        # 长按相当于右键
        await self._swipe(x, y, x, y, millis=800)

    async def drag(
        self, start_x: int, start_y: int, end_x: int, end_y: int, button: str = "left"
    ) -> None:
        await self._swipe(start_x, start_y, end_x, end_y, millis=400)

    async def scroll(
        self, x: int, y: int, scroll_x: int = 0, scroll_y: int = 3
    ) -> None:
        end = x - scroll_x * NOTCH, y + scroll_y * NOTCH
        await self._swipe(x, y, *end, millis=300)


class AndroidKeyboard:
    def __init__(self, transport: Any, channel: AndroidChannel) -> None:
        self._transport = transport
        self._channel = channel

    async def type(self, text: str) -> None:
        for index, line in enumerate(text.replace("\r\n", "\n").split("\n")):
            if index:
                await self._press(66)
            if not line:
                continue
            # 百分号有特殊含义，其他文字没有对应的按键，都用粘贴
            simple = line.isascii() and line.isprintable() and "%" not in line
            if simple and len(line) <= TYPE_MAX:
                await self._channel.run(f"input text {shlex.quote(line)}", 30)
            else:
                await asyncio.to_thread(self._copy, line)
                await self._press(279)

    def _copy(self, text: str) -> None:
        from cua_sandbox.transport.grpc_emulator import pb2

        self._transport._stub.setClipboard(pb2.ClipData(text=text), timeout=10)

    async def _press(self, *codes: int) -> None:
        action = "keyevent" if len(codes) == 1 else "keycombination"
        await self._channel.run(f"input {action} {' '.join(map(str, codes))}", 20)

    async def keypress(self, keys: list[str] | str) -> None:
        keys = [keys] if isinstance(keys, str) else list(keys)
        if len(keys) == 1 and len(keys[0]) == 1 and keys[0] not in KEYCODES:
            # 大写字母和符号
            return await self.type(keys[0])
        codes = []
        for key in keys:
            code = KEYCODES.get(key.lower())
            if code is None:
                raise CuaError(f"Android 沙盒不支持按键 {key[:20]}")
            codes.append(code)
        await self._press(*codes)


def full(path: str) -> str:
    return path if path.startswith("/") else f"{HOME}/{path}"


class AndroidChannel(ShellChannel):
    system = ANDROID
    temp = TEMP
    root = HOME
    # 新的虚拟设备里只有几个空目录
    everything = True

    def guest(self, temp: Path) -> Guest:
        return PlainGuest(self, temp)

    async def install(self, folder: str) -> None:
        """不需要小工具。"""

    async def ready(self) -> None:
        await self.driver.emulators.ready(self.driver.ref_of(self.booter))

    async def run(self, command: str, timeout: int) -> str:
        # 插件自己的命令重复执行都没有关系
        try:
            return await super().run(command, timeout)
        except CuaError as exc:
            if LOST_STORAGE not in str(exc):
                raise
        await self.ready()
        return await super().run(command, timeout)

    async def _copy(self, *args: str) -> None:
        sandbox = getattr(self.booter._runtime, "sandbox", None)
        if sandbox is None:
            raise CuaError("沙盒没有运行")
        adb, serial = sandbox._transport._adb, sandbox._transport._serial
        try:
            await run_adb(adb, serial, *args, seconds=COPY_SECONDS)
        except CuaError:
            if "ready" in await run_adb(adb, serial, "shell", f"{READY}; true"):
                raise
            await self.ready()
            await run_adb(adb, serial, *args, seconds=COPY_SECONDS)

    async def put(self, local: Path, remote: str) -> None:
        try:
            await self._copy("push", str(local), full(remote))
        except (CuaError, OSError) as exc:
            raise CuaError(f"往沙盒传文件失败：{brief(exc)}") from exc

    async def get(self, remote: str, local: Path) -> None:
        try:
            await self._copy("pull", full(remote), str(local))
        except (CuaError, OSError) as exc:
            raise CuaError(f"从沙盒取文件失败：{brief(exc)}") from exc

    async def place(self, local: Path, remote: str) -> None:
        folder = shlex.quote(remote.rpartition("/")[0])
        await self.run(f"mkdir -p -- {folder}", 15)
        await self.put(local, remote)

    async def size(self, path: str) -> int:
        return int(await self.run(f"stat -L -c %s -- {shlex.quote(full(path))}", 15))
