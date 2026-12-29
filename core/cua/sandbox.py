"""接管后的沙盒对象：在官方 CuaBooter 外面加上权限检查、恢复和保存。

鼠标、键盘、截图、命令和文件操作仍然由官方组件完成。
"""

from __future__ import annotations

import inspect
import secrets
import shlex
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .options import CuaError

if TYPE_CHECKING:
    from .service import CuaService

NAME_PREFIX = "social-"
# 会让文件变多的操作，超出容量后不再执行；命令仍然能用，不然没法清理
WRITES = ("write_file", "create_file", "edit_file")


def new_name() -> str:
    return NAME_PREFIX + secrets.token_hex(8)


class Owned:
    """代替官方的临时沙盒：只有明确退出时才删除。

    官方的是异步生成器，被垃圾回收或 AstrBot 退出时也会删掉沙盒，没保存的内容就没了，
    所以把沙盒从它那里解绑。
    """

    def __init__(self, service: CuaService, name: str, sandbox: Any) -> None:
        self.service = service
        self.name = name
        self.sandbox = sandbox

        async def keep() -> None:
            return None

        sandbox.destroy = keep

    async def __aexit__(self, *_exc: Any) -> None:
        await self.service.adapter.disconnect(self.sandbox)
        await self.service.adapter.delete(self.name)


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


class SandboxChannel:
    """插件自己和沙盒打交道用的通道，不经过权限检查，也不算群友的操作。"""

    def __init__(self, booter: Any, official: type) -> None:
        self.booter = booter
        self.official = official

    async def run(self, command: str, timeout: int) -> str:
        runtime = self.booter._runtime
        if runtime is None:
            raise CuaError("沙盒没有运行")
        try:
            result = await runtime.shell.exec(command, timeout=timeout)
        except Exception as exc:
            raise CuaError(f"沙盒没有响应：{_brief(exc)}") from exc
        code = result.get("exit_code")
        if code not in (0, None):
            detail = str(result.get("stderr") or result.get("stdout") or "")
            raise CuaError(f"沙盒里的命令失败（{code}）：{detail.strip()[:200]}")
        return str(result.get("stdout") or "")

    async def _client(self) -> Any:
        """CUA 自带的文件传输，比逐块写快很多；镜像不支持时为空。"""
        sandbox = self.booter._runtime.sandbox
        try:
            client = await sandbox.spacesd()
        except Exception:
            return None
        return client if hasattr(client, "upload_file") else None

    async def put(self, local: Path, remote: str) -> None:
        try:
            if client := await self._client():
                await client.upload_file(str(local), remote, None)
                return
            result = await self.official.upload_file(self.booter, str(local), remote)
        except Exception as exc:
            raise CuaError(f"往沙盒传文件失败：{_brief(exc)}") from exc
        if isinstance(result, dict) and result.get("success") is False:
            raise CuaError(f"往沙盒传文件失败：{str(result.get('error'))[:200]}")

    async def get(self, remote: str, local: Path) -> None:
        try:
            if client := await self._client():
                await client.download_file(remote, str(local))
                return
            await self.official.download_file(self.booter, remote, str(local))
        except Exception as exc:
            raise CuaError(f"从沙盒取文件失败：{_brief(exc)}") from exc

    async def size(self, path: str) -> int:
        """沙盒里一个文件的大小，看不出来时为 0。"""
        try:
            text = await self.run(f"stat -Lc %s -- {shlex.quote(path)}", 15)
            return int(text.strip())
        except (CuaError, ValueError):
            return 0


def _brief(exc: BaseException) -> str:
    return (str(exc) or type(exc).__name__)[:200]


@lru_cache(maxsize=4)
def managed(official: type) -> type:
    """按官方的 CuaBooter 做一个子类；AstrBot 会比较类型，同一个父类只能有一个。"""

    class ManagedCuaBooter(official):  # type: ignore[misc, valid-type]
        def __init__(self, service: CuaService, umo: str, **options: Any) -> None:
            super().__init__(**options)
            self.service = service
            self.umo = umo
            self.sandbox_name = ""
            self.channel = SandboxChannel(self, official)

        # ---------- 生命周期 ----------

        async def boot(self, session_id: str) -> None:
            await self.service.boot(self, session_id)

        async def boot_official(self, session_id: str) -> None:
            await super().boot(session_id)

        def _build_ephemeral_kwargs(self, ephemeral: Any) -> dict[str, Any]:
            return {
                **super()._build_ephemeral_kwargs(ephemeral),
                **self.service.create_options(self),
            }

        async def available(self) -> bool:
            return await self.service.available(self)

        async def probe(self) -> bool:
            return await super().available()

        async def shutdown(self) -> None:
            await self.service.shutdown(self)

        async def shutdown_official(self) -> None:
            await super().shutdown()

        # ---------- 官方组件 ----------

        @property
        def shell(self) -> Any:
            return Guarded(super().shell, self)

        @property
        def python(self) -> Any:
            return Guarded(super().python, self)

        @property
        def fs(self) -> Any:
            return Guarded(super().fs, self)

        @property
        def gui(self) -> Any:
            found = super().gui
            return None if found is None else Guarded(found, self)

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
            return await self.service.reset_workspace(session_id)

    return ManagedCuaBooter
