"""接管 AstrBot 自带的沙盒。

AstrBot 没有沙盒生命周期的公共钩子，所以换掉 computer_client 里的三个函数：创建沙盒对象
的，读取空闲时间的（空闲回收由插件负责，要先保存文件），和往沙盒里放技能的。AstrBot 和各种沙盒的 SDK 更新后
接口可能变化，启用前逐项核对，有任何一项对不上就不启用那一种。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from collections.abc import Callable, Iterable
from typing import Any

from astrbot.api import logger

from .drivers import DRIVERS, Driver
from .drivers.base import brief, within
from .options import CuaError

MODULES = (
    "astrbot.core.astr_agent_runtime.computer.computer_client",
    # 4.30 之前的位置
    "astrbot.core.computer.computer_client",
)
# (最低, 不含的最高)；没有在这个范围里验证过的版本不启用
ASTRBOT_RANGE = ((4, 30), (5,))

# computer_client 里用到的名称 -> 参数（按顺序）；变量为 None
HOST_NAMES: dict[str, tuple[str, ...] | None] = {
    "create_session_booter": ("sandbox_cfg", "session_id"),
    "_get_cua_idle_timeout": ("config",),
    "_schedule_cua_idle_cleanup": ("session_id", "timeout"),
    "_clear_cua_idle_state": ("session_id",),
    "get_booter": ("context", "session_id"),
    "reset_session_sandbox": ("context", "session_id"),
    "_sync_skills_to_sandbox": ("booter",),
    "session_booter": None,
    "_session_locks": None,
}
# 要能从这些函数里看到对模块变量的引用，换掉才有用
CALLERS = {
    "get_booter": (
        "create_session_booter",
        "_get_cua_idle_timeout",
        "_sync_skills_to_sandbox",
    ),
    "reset_session_sandbox": ("create_session_booter",),
}
# AstrBot 没有写用哪种沙盒时的默认值
DEFAULT_KIND = "shipyard_neo"


def _astrbot_version() -> str:
    from astrbot.core.config.default import VERSION

    return str(VERSION)


class Adapter:
    """宿主的入口；check 通过后才能使用。"""

    def __init__(self) -> None:
        self.host: Any = None
        self.drivers: dict[str, Driver] = {}
        # 种类 -> 不能用的原因
        self.problems: dict[str, str] = {}
        self.versions: dict[str, str] = {}
        self._installed: list[tuple[str, Any, Any]] = []
        self._create: Any = None
        # 已经失效、但被别人又包了一层而还原不了的包装，要继续原样转给原来的函数
        self._active = [False]

    # ---------- 核对 ----------

    def check(self, kinds: Iterable[str]) -> None:
        """核对 AstrBot 和正在用的几种沙盒；一种都不能用时抛出 CuaError，说明原因。"""
        self.versions, self.problems, self.drivers = {}, {}, {}
        host = self._find_host()
        text = _astrbot_version()
        self.versions["AstrBot"] = text
        numbers = tuple(int(x) for x in text.split("-")[0].split(".") if x.isdigit())
        within("AstrBot", numbers, ASTRBOT_RANGE)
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
        self.host = host
        wanted = [x for x in kinds if x in DRIVERS]
        if wanted and not any([self.prepare(x) for x in wanted]):
            raise CuaError(self.problems[wanted[0]])

    def recheck(self, kinds: Iterable[str]) -> None:
        """启用以后再看一遍：配置里新用到的，和之前不能用的。"""
        self.problems = {}
        for kind in kinds:
            if kind in DRIVERS:
                self.prepare(kind)

    def _find_host(self) -> Any:
        for name in MODULES:
            try:
                return importlib.import_module(name)
            except ImportError:
                continue
        raise CuaError("当前的 AstrBot 没有自带沙盒，请更新 AstrBot")

    def prepare(self, kind: str) -> Driver | None:
        """核对一种沙盒，结果会记住；不能用时返回空，原因在 problems 里。"""
        if kind not in self.drivers and kind not in self.problems:
            driver = DRIVERS[kind]()
            try:
                driver.check(self.host.__package__)
            except CuaError as exc:
                self.problems[kind] = str(exc)
            except Exception as exc:
                logger.exception("[社交] 核对 %s 沙盒出错", driver.label)
                self.problems[kind] = f"{driver.label} 的接口有变化：{brief(exc)}"
            else:
                self.drivers[kind] = driver
                self.versions.update(driver.versions)
        return self.drivers.get(kind)

    def driver(self, kind: str) -> Driver:
        if kind not in DRIVERS:
            raise CuaError(f"沙盒管理不支持 {kind}")
        if found := self.prepare(kind):
            return found
        raise CuaError(self.problems[kind])

    # ---------- 接管和还原 ----------

    def install(self, make: Callable[[str, dict[str, Any], str], Any]) -> None:
        """make 收到 (种类, 沙盒配置, 会话)，返回要用的沙盒对象。"""
        if self._installed:
            return
        active = self._active = [True]
        create = self._create = self.host.create_session_booter
        idle = self.host._get_cua_idle_timeout
        sync = self.host._sync_skills_to_sandbox

        def create_session_booter(sandbox_cfg: dict, session_id: str) -> Any:
            kind = sandbox_cfg.get("booter", DEFAULT_KIND)
            if active[0] and kind in DRIVERS and self.prepare(kind):
                return make(kind, sandbox_cfg, session_id)
            return create(sandbox_cfg, session_id)

        def _get_cua_idle_timeout(config: dict) -> float:
            return 0.0 if active[0] else idle(config)

        async def _sync_skills_to_sandbox(booter: Any) -> None:
            channel = getattr(booter, "channel", None)
            if active[0] and channel and not channel.system.python:
                # 放技能的脚本只能在有 python3 的系统里执行，失败时 AstrBot 会关掉沙盒
                logger.debug("[社交] %s 沙盒里不放技能", channel.system.label)
                return
            await sync(booter)

        for original, wrapper in (
            (create, create_session_booter),
            (idle, _get_cua_idle_timeout),
            (sync, _sync_skills_to_sandbox),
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

    def create(self, kind: str, sandbox_cfg: dict[str, Any], umo: str) -> Any:
        """用 AstrBot 自己的函数新建一个官方的沙盒对象，还没有创建沙盒。"""
        create = self._create or self.host.create_session_booter
        try:
            return create({**sandbox_cfg, "booter": kind}, umo)
        except CuaError:
            raise
        except Exception as exc:
            raise CuaError(f"AstrBot 的沙盒配置有误：{str(exc)[:200]}") from exc

    # ---------- 宿主的状态 ----------

    def booters(self) -> dict[str, Any]:
        return self.host.session_booter

    def lock(self, umo: str) -> Any:
        """宿主创建、使用沙盒时用的锁，回收时也要拿。"""
        return self.host._session_locks.setdefault(umo, asyncio.Lock())

    def owner(self, booter: Any) -> Driver | None:
        """官方正在用的沙盒是哪一种；不支持或还没接上时为空。"""
        for driver in self.drivers.values():
            if driver.owns(booter):
                return driver
        return None
