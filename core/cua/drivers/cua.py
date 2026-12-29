"""CUA：直接在本机的 Docker 里创建，由 SDK 按名称管理。"""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from ..options import PAUSED, CuaError, Gone
from .base import Driver, ShellChannel, brief, need, need_params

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


class CuaChannel(ShellChannel):
    async def _client(self) -> Any:
        """CUA 自带的文件传输，比逐块写快很多；镜像不支持时为空。"""
        try:
            client = await self.booter._runtime.sandbox.spacesd()
        except Exception:
            return None
        return client if hasattr(client, "upload_file") else None

    async def put(self, local: Path, remote: str) -> None:
        if not (client := await self._client()):
            return await super().put(local, remote)
        try:
            await client.upload_file(str(local), remote, None)
        except Exception as exc:
            raise CuaError(f"往沙盒传文件失败：{brief(exc)}") from exc

    async def get(self, remote: str, local: Path) -> None:
        if not (client := await self._client()):
            return await super().get(remote, local)
        try:
            await client.download_file(remote, str(local))
        except Exception as exc:
            raise CuaError(f"从沙盒取文件失败：{brief(exc)}") from exc


class CuaDriver(Driver):
    kind = "cua"
    label = "CUA"
    module = "cua"
    booter = "CuaBooter"
    packages = (
        ("CUA", "cua", ((0, 31), (0, 32))),
        ("CUA Sandbox", "cua-sandbox", ((0, 10), (0, 11))),
    )
    install = "没有安装 CUA SDK，请在 AstrBot 的环境里执行 pip install cua"
    channel = CuaChannel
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

    def shell(self, booter: Any) -> Any:
        runtime = getattr(booter, "_runtime", None)
        return runtime and runtime.shell

    def desktop(self, booter: Any) -> Any:
        sandbox = getattr(getattr(booter, "_runtime", None), "sandbox", None)
        parts = ("screen", "mouse", "keyboard")
        return sandbox if all(hasattr(sandbox, x) for x in parts) else None

    def ref_of(self, booter: Any) -> str:
        return str(getattr(booter._runtime.sandbox, "name", "") or "")

    def usable(self, booter: Any) -> None:
        if (booter.os_type or "linux").lower() != "linux":
            raise CuaError("沙盒管理只支持 Linux 沙盒，请修改 CUA 的系统类型")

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
        self.own(booter, item)

    async def create(self, booter: Any, item: Sandbox, session_id: str) -> bool:
        booter.sandbox_name = item.ref = item.name
        await booter.boot_official(session_id)
        self.own(booter, item)
        return True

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
            if status == "running" and item.state != PAUSED:
                sandbox = await self.connect(item.ref)
            else:
                sandbox = await self.sdk.resume(item.ref, local=True)
        except Exception as exc:
            if self.missing(exc, item.ref):
                raise Gone(item.name) from exc
            raise
        # 按官方的方式配好各个组件
        host, os_type = self.host, booter.os_type
        booter.sandbox_name = item.ref
        booter._runtime = host._CuaRuntime(
            sandbox_cm=Owned(self, item.ref, sandbox),
            sandbox=sandbox,
            shell=host.CuaShellComponent(sandbox, os_type=os_type),
            python=host.CuaPythonComponent(sandbox, os_type=os_type),
            fs=host.CuaFileSystemComponent(sandbox, os_type=os_type),
            gui=host.CuaGUIComponent(sandbox),
        )
        if old is not None:
            await self.disconnect(old.sandbox)

    async def rejoin(self, booter: Any, item: Sandbox) -> None:
        # 容器重新启动后端口会变，SDK 只在恢复运行时更新它的记录
        await self.suspend(booter, item)
        await self.attach(booter, item)

    async def suspend(self, booter: Any, item: Sandbox) -> None:
        await self.sdk.suspend(item.ref or item.name, local=True)

    async def delete(self, booter: Any, item: Sandbox) -> None:
        # 创建到一半就退出的，编号和名称相同
        item.ref = item.ref or item.name
        booter.sandbox_name = item.ref
        await booter.shutdown_official()
        await self.remove(item.ref)

    # ---------- CUA SDK ----------

    async def connect(self, name: str) -> Any:
        return await self.sdk.connect(name, local=True, telemetry_enabled=False)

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
                return "" if self.missing(exc, name) else status
            await self.disconnect(sandbox)
        return status

    async def remove(self, name: str) -> None:
        try:
            await self.sdk.delete(name, local=True)
        except ValueError:
            if await self._status(name):
                raise
