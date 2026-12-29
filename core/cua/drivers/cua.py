"""CUA：直接在本机创建，由 SDK 按名称管理。

Linux 是 Docker 容器，Windows 和 macOS 是虚拟机，Android 是模拟器。
"""

from __future__ import annotations

import asyncio
import importlib
import os
import platform
import shutil
import sys
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from ..options import PAUSED, CuaError, Gone
from ..systems import ANDROID, LINUX, MACOS, SYSTEMS, WINDOWS, System, system_of
from .android import (
    AndroidChannel,
    AndroidFiles,
    AndroidKeyboard,
    AndroidMouse,
    AndroidSearch,
    AndroidShell,
    Emulators,
)
from .base import Driver, ShellChannel, need, need_params, version_of
from .channel import (
    CuaChannel,
    MacChannel,
    WindowsChannel,
    WindowsFiles,
    WindowsKeyboard,
    WindowsPython,
    WindowsSearch,
    WindowsShell,
)
from .plain import FilePython

if TYPE_CHECKING:
    from ..database import Sandbox

BOOTER_NAMES = (
    "boot",
    "shutdown",
    "available",
    "upload_file",
    "download_file",
    "_build_image",
    "_build_ephemeral_kwargs",
    "fs",
    "python",
    "shell",
    "gui",
    "capabilities",
)
RUNTIME_FIELDS = ("sandbox_cm", "sandbox", "shell", "python", "fs", "gui")
SDK_METHODS = {
    "ephemeral": ("name", "local", "cpu", "memory_mb", "telemetry_enabled"),
    "connect": ("name", "local", "telemetry_enabled"),
    "get_info": ("name", "local"),
    "suspend": ("name", "local"),
    "resume": ("name", "local"),
    "delete": ("name", "local"),
    "destroy": (),
    "disconnect": (),
}


WINDOWS_SINCE = (0, 35)
POWER_SECONDS = 300


class Owned:
    """代替官方的临时沙盒：只有明确退出时才删除。

    官方的是异步生成器，被垃圾回收或 AstrBot 退出时也会删掉沙盒，没保存的内容就没了，
    所以把沙盒从它那里解绑。
    """

    def __init__(self, driver: CuaDriver, name: str, sandbox: Any) -> None:
        self.driver = driver
        self.name = name
        self.sandbox = sandbox

        async def keep() -> None:
            return None

        sandbox.destroy = keep

    async def __aexit__(self, *_exc: Any) -> None:
        await self.driver.disconnect(self.sandbox)
        await self.driver.remove(self.name)


CHANNELS: dict[str, type[ShellChannel]] = {
    LINUX.key: CuaChannel,
    MACOS.key: MacChannel,
    WINDOWS.key: WindowsChannel,
    ANDROID.key: AndroidChannel,
}


def require(system: System) -> None:
    """这台机器能不能运行这种系统；不能时说明缺什么。"""
    if system is LINUX:
        return
    if system is MACOS:
        if sys.platform != "darwin" or platform.machine() != "arm64":
            raise CuaError("macOS 沙盒只能在 Apple 芯片的 Mac 上运行")
        return
    if sys.platform.startswith("linux") and not os.access(
        "/dev/kvm", os.R_OK | os.W_OK
    ):
        raise CuaError(f"这台机器没有 KVM 虚拟化，不能运行 {system.label} 沙盒")
    if system is WINDOWS and sys.platform.startswith("linux"):
        if not shutil.which("qemu-system-x86_64"):
            raise CuaError("没有安装 QEMU，不能运行 Windows 沙盒，安装方法见说明文档")
    if system is ANDROID and not (os.environ.get("JAVA_HOME") or shutil.which("java")):
        raise CuaError("没有安装 Java，不能运行 Android 沙盒，安装方法见说明文档")


class CuaDriver(Driver):
    kind = "cua"
    label = "CUA"
    module = "cua"
    booter = "CuaBooter"
    packages = (
        ("CUA", "cua", ((0, 31), (0, 36))),
        ("CUA Sandbox", "cua-sandbox", ((0, 10), (0, 11))),
    )
    install = "没有安装 CUA SDK，请在 AstrBot 的环境里执行 pip install cua"
    served = False

    def verify(self, module: Any, official: Any) -> None:
        need(official, "AstrBot 的 CuaBooter", BOOTER_NAMES)
        runtime = getattr(module, "_CuaRuntime", None)
        if tuple(getattr(runtime, "__dataclass_fields__", ())) != RUNTIME_FIELDS:
            raise CuaError("AstrBot 的沙盒接口有变化：CUA 运行时的结构不同")
        need(module, "AstrBot 的 CUA 沙盒", ("CuaShellComponent", "CuaPythonComponent"))
        try:
            sdk = getattr(importlib.import_module("cua"), "Sandbox", None)
        except ImportError as exc:
            raise CuaError(self.install) from exc
        need_params(sdk, "CUA SDK", SDK_METHODS)
        self.host, self.sdk = module, sdk
        # Android 的接口有变化时，其他系统照样能用
        self.emulators: Emulators | None = None
        self.no_android = ""
        try:
            self.emulators = Emulators()
        except CuaError as exc:
            self.no_android = str(exc)

    def shell(self, booter: Any) -> Any:
        runtime = getattr(booter, "_runtime", None)
        return runtime and runtime.shell

    def desktop(self, booter: Any) -> Any:
        sandbox = getattr(getattr(booter, "_runtime", None), "sandbox", None)
        parts = ("screen", "mouse", "keyboard")
        return sandbox if all(hasattr(sandbox, x) for x in parts) else None

    def ref_of(self, booter: Any) -> str:
        return str(getattr(booter._runtime.sandbox, "name", "") or "")

    # ---------- 系统 ----------

    def system(self, booter: Any) -> System:
        """配置的系统；已经在运行的以实际的为准。"""
        sandbox = getattr(getattr(booter, "_runtime", None), "sandbox", None)
        info = getattr(sandbox, "_runtime_info", None)
        actual = getattr(info, "environment", None)
        return system_of(actual or booter.os_type) or LINUX

    def usable(self, booter: Any) -> None:
        if getattr(booter, "_runtime", None):
            system = self.system(booter)
        else:
            system = system_of(booter.os_type)
        if system is None:
            raise CuaError(f"沙盒管理不支持 {booter.os_type}，请修改 CUA 的系统类型")
        if system is ANDROID and self.no_android:
            raise CuaError(self.no_android)
        # AstrBot 按镜像的名称决定系统，没有改过镜像时会一直是 Linux
        if system_of(booter.image):
            booter.image = system.key
        booter.os_type = system.key

    def channel_for(self, booter: Any) -> ShellChannel:
        return CHANNELS[self.system(booter).key](self, booter)

    def place_of(self, booter: Any) -> str:
        """都在本机，记的是哪种系统；Linux 和以前的记录为空。"""
        system = self.system(booter)
        return "" if system is LINUX else system.key

    def changed(self, booter: Any, item: Sandbox) -> bool:
        return item.place != self.place_of(booter)

    async def slow(self, booter: Any, item: Sandbox | None) -> bool:
        system = self.system(booter)
        if system is LINUX:
            return False
        if item and item.ready and not self.changed(booter, item):
            return await self.status(booter, item) not in ("running", "suspended")
        require(system)
        if system is WINDOWS and version_of("cua") < WINDOWS_SINCE:
            # 以前的版本连不上现在的镜像
            raise CuaError(
                "Windows 沙盒需要 CUA 0.35 或更高版本，请更新：pip install -U cua"
            )
        return True

    def config_of(self, item: Sandbox, sandbox_cfg: dict[str, Any]) -> dict[str, Any]:
        # 配置改过系统以后，上次的仍然按原来的系统接上，才能保存里面的文件
        key = item.place if item.place in SYSTEMS else LINUX.key
        if system_of(sandbox_cfg.get("cua_os_type", "")) is SYSTEMS[key]:
            return sandbox_cfg
        return {**sandbox_cfg, "cua_os_type": key, "cua_image": key}

    def _android(self, name: str) -> Emulators | None:
        """这个沙盒是 Android 的时候，返回管理它的对象。"""
        found = self.emulators
        return found if found and found.knows(name) else None

    def _complete(self, booter: Any) -> None:
        """补上官方组件在这种系统里不能用的部分。"""
        runtime, system = booter._runtime, self.system(booter)
        booter.channel = channel = CHANNELS[system.key](self, booter)
        sandbox = runtime.sandbox
        if system in (LINUX, MACOS) or isinstance(runtime.python, FilePython):
            return
        host, package = self.host, self.host.__package__.rpartition(".")[0]
        if system is ANDROID:
            sandbox.shell = AndroidShell(sandbox.shell, channel)
            sandbox.files = AndroidFiles(channel)
            sandbox.mouse = AndroidMouse(sandbox.mouse, channel)
            sandbox.keyboard = AndroidKeyboard(sandbox._transport, channel)
            runtime.shell = host.CuaShellComponent(sandbox, os_type=system.key)
            # 列出、读取和搜索用的命令 Android 都有
            runtime.fs = host.CuaFileSystemComponent(sandbox, os_type=LINUX.key)
            runtime.fs._fallback = AndroidSearch(runtime.fs._fallback)
            runtime.gui = host.CuaGUIComponent(sandbox)
        else:
            sandbox.shell = WindowsShell(channel)
            sandbox.files = WindowsFiles(channel)
            sandbox.keyboard = WindowsKeyboard(sandbox.keyboard)
            runtime.shell = host.CuaShellComponent(sandbox, os_type=system.key)
            runtime.fs = host.CuaFileSystemComponent(sandbox, os_type=system.key)
            runtime.fs._fallback = WindowsSearch(channel, runtime.fs._fallback)
            runtime.python = WindowsPython(channel)
        sandbox.download_file = channel.fetch
        runtime.python = FilePython(package, channel, runtime.python)

    def options(self, booter: Any, settings: dict[str, Any]) -> dict[str, Any]:
        options = {"name": booter.sandbox_name}
        if settings["cua_cpu"]:
            options["cpu"] = settings["cua_cpu"]
        if settings["cua_memory_mb"]:
            options["memory_mb"] = settings["cua_memory_mb"]
        return options

    # ---------- 生命周期 ----------

    def claim(self, booter: Any, item: Sandbox) -> None:
        super().claim(booter, item)
        booter.sandbox_name = item.ref
        info = getattr(booter._runtime.sandbox, "_runtime_info", None)
        if self.system(booter) is ANDROID and self.emulators and info:
            self.emulators.remember(item.ref, info.api_port)
        self.own(booter, item)
        self._complete(booter)

    async def create(self, booter: Any, item: Sandbox, session_id: str) -> bool:
        booter.sandbox_name = item.ref = item.name
        item.place = self.place_of(booter)
        system = self.system(booter)
        require(system)
        if system is ANDROID and self.emulators:
            await self._boot(booter, item)
            self._wire(booter, item.ref, await self.connect(item.ref))
        else:
            await booter.boot_official(session_id)
            self.own(booter, item)
        self._complete(booter)
        return True

    async def _boot(self, booter: Any, item: Sandbox) -> None:
        options = booter.create_options()
        await self.emulators.boot(
            item.ref, options.get("cpu", 0), options.get("memory_mb", 0)
        )

    def own(self, booter: Any, item: Sandbox) -> None:
        """沙盒从此只由插件删除。"""
        runtime = booter._runtime
        if not isinstance(runtime.sandbox_cm, Owned):
            runtime.sandbox_cm = Owned(self, item.ref, runtime.sandbox)

    async def attach(self, booter: Any, item: Sandbox) -> None:
        # 以前的记录里没有编号
        item.ref = item.ref or item.name
        status = await self.status(booter, item)
        if not status:
            raise Gone(item.name)
        old = booter._runtime
        try:
            if android := self._android(item.ref):
                if status == "running":
                    await android.wake(item.ref)
                else:
                    # 服务器重启过，用原来的虚拟设备再启动
                    await self._boot(booter, item)
                sandbox = await self.connect(item.ref)
            elif status == "running" and item.state != PAUSED:
                sandbox = await self.connect(item.ref)
            else:
                if status == "stopped" and self.system(booter) is not LINUX:
                    await self.power_on(item.ref)
                sandbox = await self.sdk.resume(item.ref, local=True)
        except Exception as exc:
            if self.missing(exc, item.ref):
                raise Gone(item.name) from exc
            raise
        self._wire(booter, item.ref, sandbox)
        self._complete(booter)
        if old is not None:
            await self.disconnect(old.sandbox)

    def _wire(self, booter: Any, name: str, sandbox: Any) -> None:
        """按官方的方式配好各个组件。"""
        host, os_type = self.host, booter.os_type
        booter.sandbox_name = name
        booter._runtime = host._CuaRuntime(
            sandbox_cm=Owned(self, name, sandbox),
            sandbox=sandbox,
            shell=host.CuaShellComponent(sandbox, os_type=os_type),
            python=host.CuaPythonComponent(sandbox, os_type=os_type),
            fs=host.CuaFileSystemComponent(sandbox, os_type=os_type),
            gui=host.CuaGUIComponent(sandbox),
        )

    async def reconnect(self, booter: Any) -> None:
        old, name = booter._runtime.sandbox, booter.sandbox_name
        logger.debug("[社交] 重新连接沙盒 %s", name)
        self._wire(booter, name, await asyncio.wait_for(self.connect(name), 15))
        self._complete(booter)
        await self.disconnect(old)

    async def rejoin(self, booter: Any, item: Sandbox) -> None:
        # 容器重新启动后端口会变，SDK 只在恢复运行时更新它的记录
        if self.system(booter) is LINUX:
            await self.suspend(booter, item)
        await self.attach(booter, item)

    async def suspend(self, booter: Any, item: Sandbox) -> None:
        name = item.ref or item.name
        if android := self._android(name):
            await android.suspend(name)
        else:
            await self.sdk.suspend(name, local=True)

    async def delete(self, booter: Any, item: Sandbox) -> None:
        # 创建到一半就退出的，编号和名称相同
        item.ref = item.ref or item.name
        booter.sandbox_name = item.ref
        await booter.shutdown_official()
        await self.remove(item.ref)

    # ---------- CUA SDK ----------

    async def connect(self, name: str) -> Any:
        return await self.sdk.connect(name, local=True, telemetry_enabled=False)

    async def power_on(self, name: str) -> None:
        """启动关机的虚拟机。

        SDK 恢复运行前要先连接，关机的连不上，只有它自带的命令行能启动。
        """
        state = importlib.import_module("cua_sandbox.sandbox_state").state_dir()
        command = ("-m", "cua._cli", "sandbox", "resume", name)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *command,
            "--embedded",
            "--state-dir",
            str(state),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "DO_NOT_TRACK": "1"},
        )
        try:
            _, error = await asyncio.wait_for(process.communicate(), POWER_SECONDS)
        except (TimeoutError, asyncio.CancelledError):
            process.kill()
            raise
        if process.returncode:
            text = error.decode("utf-8", "replace").strip()
            raise CuaError(f"沙盒启动失败：{text[-300:] or process.returncode}")

    async def disconnect(self, sandbox: Any) -> None:
        """断开连接，不影响沙盒运行；断不开也没有关系。"""
        try:
            await asyncio.wait_for(sandbox.disconnect(), 10)
        except Exception as exc:
            logger.debug("[社交] 断开沙盒连接失败：%s", exc)

    @staticmethod
    def missing(exc: BaseException, name: str) -> bool:
        """这个错误是不是说沙盒已经不存在了；连不上 Docker 等其他错误都不算。"""
        text = str(exc)
        return name in text and "not found" in text.lower()

    async def status(self, booter: Any, item: Sandbox) -> str:
        return await self._status(item.ref or item.name)

    async def _status(self, name: str) -> str:
        if android := self._android(name):
            return await android.status(name)
        try:
            info = await self.sdk.get_info(name, local=True)
        except ValueError:
            return ""
        status = str(getattr(info, "status", "") or "unknown")
        if status == "running":
            # 容器被手动删除后，SDK 的记录仍然是运行中，要连一次才知道
            try:
                sandbox = await asyncio.wait_for(self.connect(name), 15)
            except Exception as exc:
                if self.missing(exc, name):
                    return ""
                return "stopped" if "is stopped" in str(exc).lower() else status
            await self.disconnect(sandbox)
        return status

    async def remove(self, name: str) -> None:
        if android := self._android(name):
            return await android.delete(name)
        try:
            await self.sdk.delete(name, local=True)
        except ValueError:
            if await self._status(name):
                raise
