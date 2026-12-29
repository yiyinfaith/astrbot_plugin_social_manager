"""接管 AstrBot 自带的 CUA 沙盒。

AstrBot 没有沙盒生命周期的公共钩子，所以换掉 computer_client 里的两个函数：创建沙盒对象
的，和读取空闲时间的（空闲回收由插件负责，要先保存文件）。AstrBot 和 CUA 更新后接口
可能变化，启用前逐项核对，有任何一项对不上就不启用。
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import inspect
from collections.abc import Callable
from typing import Any

from astrbot.api import logger

from .options import CuaError

MODULES = (
    "astrbot.core.astr_agent_runtime.computer.computer_client",
    # 4.30 之前的位置
    "astrbot.core.computer.computer_client",
)
# (最低, 不含的最高)；没有在这个范围里验证过的版本不启用
ASTRBOT_RANGE = ((4, 30), (5,))
CUA_RANGE = ((0, 31), (0, 32))
SANDBOX_RANGE = ((0, 10), (0, 11))

# computer_client 里用到的名称 -> 参数（按顺序）；变量为 None
HOST_NAMES: dict[str, tuple[str, ...] | None] = {
    "create_session_booter": ("sandbox_cfg", "session_id"),
    "_get_cua_idle_timeout": ("config",),
    "_schedule_cua_idle_cleanup": ("session_id", "timeout"),
    "_clear_cua_idle_state": ("session_id",),
    "get_booter": ("context", "session_id"),
    "reset_session_sandbox": ("context", "session_id"),
    "session_booter": None,
    "_session_locks": None,
}
# 要能从这些函数里看到对模块变量的引用，换掉才有用
CALLERS = {
    "get_booter": ("create_session_booter", "_get_cua_idle_timeout"),
    "reset_session_sandbox": ("create_session_booter",),
}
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


def version_of(name: str) -> tuple[int, ...]:
    parts = []
    for part in importlib.metadata.version(name).split("."):
        digits = part[: len(part) - len(part.lstrip("0123456789"))]
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _astrbot_version() -> str:
    from astrbot.core.config.default import VERSION

    return str(VERSION)


def _text(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


class Adapter:
    """宿主和 CUA SDK 的入口；check 通过后才能使用。"""

    def __init__(self) -> None:
        self.host: Any = None
        self.cua: Any = None
        self.sdk: Any = None
        self.versions: dict[str, str] = {}
        self._installed: list[tuple[str, Any, Any]] = []
        # 已经失效、但被别人又包了一层而还原不了的包装，要继续原样转给原来的函数
        self._active = [False]

    # ---------- 核对 ----------

    def check(self) -> None:
        """核对版本和接口；对不上时抛出 CuaError，说明原因。"""
        self.versions = {}
        host = self._find_host()
        self._versions()
        for name, params in HOST_NAMES.items():
            found = getattr(host, name, None)
            if found is None:
                raise CuaError(f"AstrBot 的沙盒接口有变化：缺少 {name}")
            if params is not None:
                original = inspect.unwrap(found)
                got = tuple(inspect.signature(original).parameters)
                if got[: len(params)] != params:
                    raise CuaError(f"AstrBot 的沙盒接口有变化：{name} 的参数不同")
        for name, used in CALLERS.items():
            code = inspect.unwrap(getattr(host, name)).__code__
            if missing := [x for x in used if x not in code.co_names]:
                raise CuaError(
                    f"AstrBot 的沙盒接口有变化：{name} 不再使用 {missing[0]}"
                )
        cua = self._import(f"{host.__package__}.booters.cua")
        booter = getattr(cua, "CuaBooter", None)
        runtime = getattr(cua, "_CuaRuntime", None)
        if booter is None or runtime is None:
            raise CuaError("AstrBot 的沙盒接口有变化：缺少 CuaBooter")
        if missing := [x for x in BOOTER_NAMES if not hasattr(booter, x)]:
            raise CuaError(f"AstrBot 的沙盒接口有变化：CuaBooter 缺少 {missing[0]}")
        if tuple(runtime.__dataclass_fields__) != RUNTIME_FIELDS:
            raise CuaError("AstrBot 的沙盒接口有变化：运行时的结构不同")
        for name in ("CuaShellComponent", "CuaPythonComponent"):
            if not hasattr(cua, name):
                raise CuaError(f"AstrBot 的沙盒接口有变化：缺少 {name}")
        sdk = getattr(self._import("cua"), "Sandbox", None)
        for name, params in SDK_METHODS.items():
            method = getattr(sdk, name, None)
            if method is None:
                raise CuaError(f"CUA SDK 的接口有变化：缺少 {name}")
            known = inspect.signature(method).parameters
            if missing := [x for x in params if x not in known]:
                raise CuaError(f"CUA SDK 的接口有变化：{name} 缺少参数 {missing[0]}")
        self.host, self.cua, self.sdk = host, cua, sdk

    def _find_host(self) -> Any:
        for name in MODULES:
            try:
                return importlib.import_module(name)
            except ImportError:
                continue
        raise CuaError("当前的 AstrBot 没有自带 CUA 沙盒，请更新 AstrBot")

    @staticmethod
    def _import(name: str) -> Any:
        try:
            return importlib.import_module(name)
        except ImportError as exc:
            if name == "cua":
                raise CuaError(
                    "没有安装 CUA SDK，请在 AstrBot 的环境里执行 pip install cua"
                ) from exc
            raise CuaError(f"AstrBot 的沙盒接口有变化：找不到 {name}") from exc

    def _versions(self) -> None:
        text = _astrbot_version()
        self.versions["AstrBot"] = text
        numbers = tuple(int(x) for x in text.split("-")[0].split(".") if x.isdigit())
        self._within("AstrBot", numbers, ASTRBOT_RANGE)
        for label, package, limits in (
            ("CUA", "cua", CUA_RANGE),
            ("CUA Sandbox", "cua-sandbox", SANDBOX_RANGE),
        ):
            try:
                numbers = version_of(package)
            except importlib.metadata.PackageNotFoundError:
                raise CuaError(
                    "没有安装 CUA SDK，请在 AstrBot 的环境里执行 pip install cua"
                ) from None
            self.versions[label] = _text(numbers)
            self._within(label, numbers, limits)

    @staticmethod
    def _within(label: str, version: tuple[int, ...], limits: tuple[Any, Any]) -> None:
        low, high = limits
        if not low <= version < high:
            raise CuaError(
                f"没有验证过 {label} {_text(version)}，为了安全不启用；"
                f"支持 {_text(low)} 到 {_text(high)}（不含）"
            )

    # ---------- 接管和还原 ----------

    def install(self, make: Callable[[dict[str, Any], str], Any]) -> None:
        """make 收到 (沙盒配置, 会话)，返回要用的沙盒对象。"""
        if self._installed:
            return
        active = self._active = [True]
        create = self.host.create_session_booter
        idle = self.host._get_cua_idle_timeout

        def create_session_booter(sandbox_cfg: dict, session_id: str) -> Any:
            if active[0] and sandbox_cfg.get("booter", "shipyard_neo") == "cua":
                return make(sandbox_cfg, session_id)
            return create(sandbox_cfg, session_id)

        def _get_cua_idle_timeout(config: dict) -> float:
            return 0.0 if active[0] else idle(config)

        for original, wrapper in (
            (create, create_session_booter),
            (idle, _get_cua_idle_timeout),
        ):
            name = wrapper.__name__
            wrapper.__wrapped__ = original
            setattr(self.host, name, wrapper)
            self._installed.append((name, original, wrapper))

    def uninstall(self) -> None:
        """还原；已经被别人又包了一层的还原不了，失效后直接转给原来的函数。"""
        self._active[0] = False
        for name, original, wrapper in self._installed:
            if getattr(self.host, name, None) is wrapper:
                setattr(self.host, name, original)
            else:
                logger.warning("[社交] %s 被其他插件改过，沙盒的接管已停用", name)
        self._installed.clear()

    @property
    def installed(self) -> bool:
        return bool(self._installed)

    # ---------- 宿主的状态 ----------

    def booters(self) -> dict[str, Any]:
        return self.host.session_booter

    def lock(self, umo: str) -> Any:
        """宿主创建、使用沙盒时用的锁，回收时也要拿。"""
        return self.host._session_locks.setdefault(umo, asyncio.Lock())

    def is_cua(self, booter: Any) -> bool:
        return isinstance(booter, self.cua.CuaBooter)

    def runtime(self, sandbox: Any, cm: Any, os_type: str) -> Any:
        """按官方的方式给已经连上的沙盒配好各个组件。"""
        cua = self.cua
        return cua._CuaRuntime(
            sandbox_cm=cm,
            sandbox=sandbox,
            shell=cua.CuaShellComponent(sandbox, os_type=os_type),
            python=cua.CuaPythonComponent(sandbox, os_type=os_type),
            fs=cua.CuaFileSystemComponent(sandbox, os_type=os_type),
            gui=cua.CuaGUIComponent(sandbox),
        )

    # ---------- CUA SDK ----------

    async def connect(self, name: str) -> Any:
        return await self.sdk.connect(name, local=True, telemetry_enabled=False)

    async def disconnect(self, sandbox: Any) -> None:
        """断开连接，不影响沙盒运行；断不开也没有关系。"""
        try:
            await asyncio.wait_for(sandbox.disconnect(), 10)
        except Exception as exc:
            logger.debug("[社交] 断开沙盒连接失败：%s", exc)

    async def suspend(self, name: str) -> None:
        await self.sdk.suspend(name, local=True)

    async def resume(self, name: str) -> Any:
        return await self.sdk.resume(name, local=True)

    @staticmethod
    def missing(exc: BaseException, name: str) -> bool:
        """这个错误是不是说沙盒已经不存在了；连不上 Docker 等其他错误都不算。"""
        text = str(exc)
        return name in text and "not found" in text.lower()

    async def status(self, name: str) -> str:
        """沙盒的状态；确定已经不存在时返回空。"""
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

    async def delete(self, name: str) -> None:
        """删除沙盒；本来就没有时不算错，删不掉时抛出异常。"""
        try:
            await self.sdk.delete(name, local=True)
        except ValueError:
            if await self.status(name):
                raise
