"""接管后的沙盒对象：在官方的沙盒对象外面加上权限检查、恢复和保存。

鼠标、键盘、浏览器、截图、命令和文件操作仍然由官方组件完成。
"""

from __future__ import annotations

import inspect
import secrets
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .drivers import Driver
    from .service import CuaService

NAME_PREFIX = "social-"
# 会让文件变多的操作，超出容量后不再执行；命令仍然能用，不然没法清理
WRITES = ("write_file", "create_file", "edit_file")


def new_name() -> str:
    return NAME_PREFIX + secrets.token_hex(8)


class Guarded:
    """包住官方组件，每次操作前检查，操作期间不会被回收。"""

    def __init__(self, target: Any, booter: Any) -> None:
        self._target = target
        self._booter = booter

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._target, name)
        if name.startswith("_") or not inspect.iscoroutinefunction(value):
            return value
        booter = self._booter

        async def call(*args: Any, **kwargs: Any) -> Any:
            async with booter.service.operation(booter, writes=name in WRITES):
                result = await value(*args, **kwargs)
            return booter.service.remark(booter, result)

        return call


def adopt(service: CuaService, driver: Driver, booter: Any, umo: str) -> Any:
    """把官方的沙盒对象换成加上检查的子类，已经接上的沙盒照样能用。"""
    booter.service, booter.driver, booter.umo = service, driver, umo
    booter.sandbox_name = ""
    booter.channel = driver.channel(driver, booter)
    booter.__class__ = managed(driver.official)
    return booter


def release(booter: Any) -> None:
    """变回官方的对象。"""
    booter.__class__ = booter.driver.official
    for name in ("service", "driver", "umo", "sandbox_name", "channel"):
        delattr(booter, name)


@lru_cache(maxsize=8)
def managed(official: type) -> type:
    """按官方的类做一个子类；AstrBot 会比较类型，同一个父类只能有一个。"""

    class Managed(official):  # type: ignore[misc, valid-type]
        def _guard(self, target: Any) -> Any:
            return None if target is None else Guarded(target, self)

        def renew(self) -> Any:
            """按现在的配置新建一个官方对象，用来更新地址和密钥。"""
            return self.service.official(self.driver.kind, self.umo)

        # ---------- 生命周期 ----------

        async def boot(self, session_id: str) -> None:
            await self.service.boot(self, session_id)

        async def boot_official(self, session_id: str) -> None:
            await super().boot(session_id)

        def create_options(self) -> dict[str, Any]:
            return self.driver.options(self, self.service.settings)

        def _build_ephemeral_kwargs(self, ephemeral: Any) -> dict[str, Any]:
            # 只有 CUA 会用到
            return {
                **super()._build_ephemeral_kwargs(ephemeral),
                **self.create_options(),
            }

        async def available(self) -> bool:
            return await self.service.available(self)

        async def probe(self) -> bool:
            return await super().available()

        async def shutdown(self, **_options: Any) -> None:
            # 删不删由插件决定，不看 AstrBot 传来的 delete_sandbox
            await self.service.shutdown(self)

        async def shutdown_official(self) -> None:
            await super().shutdown()

        # ---------- 官方组件 ----------

        @property
        def shell(self) -> Any:
            return self._guard(super().shell)

        @property
        def python(self) -> Any:
            return self._guard(super().python)

        @property
        def fs(self) -> Any:
            return self._guard(super().fs)

        @property
        def gui(self) -> Any:
            return self._guard(super().gui)

        @property
        def browser(self) -> Any:
            return self._guard(super().browser)

        async def upload_file(self, path: str, file_name: str) -> dict:
            async with self.service.operation(self, writes=True):
                result = await super().upload_file(path, file_name)
                if result.get("success") is not False and Path(path).is_file():
                    size = Path(path).stat().st_size
                    await self.service.traffic(self.umo, uploaded=size)
            return result

        async def download_file(self, remote_path: str, local_path: str) -> None:
            async with self.service.operation(self):
                await super().download_file(remote_path, local_path)
                if Path(local_path).is_file():
                    size = Path(local_path).stat().st_size
                    await self.service.traffic(self.umo, downloaded=size)

        # ---------- 工作区 ----------

        async def get_workspace_status(self, session_id: str) -> dict[str, Any]:
            return self.service.workspace_status(session_id)

        async def reset_workspace(self, session_id: str) -> str | None:
            return await self.service.reset_workspace(self, session_id)

        async def reset_official(self, session_id: str) -> str | None:
            return await super().reset_workspace(session_id)

    return Managed
