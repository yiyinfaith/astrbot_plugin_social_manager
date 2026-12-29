"""一种沙盒要实现的操作。

沙盒对象始终是官方的那个，只是换成了加上检查的子类；驱动负责认出、接上、暂停和删除它。
"""

from __future__ import annotations

import importlib
import importlib.metadata
import inspect
import shlex
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..guest import Channel
from ..options import CuaError

if TYPE_CHECKING:
    from ..database import Sandbox


def version_of(name: str) -> tuple[int, ...]:
    parts = []
    for part in importlib.metadata.version(name).split("."):
        digits = part[: len(part) - len(part.lstrip("0123456789"))]
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def version_text(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def within(label: str, version: tuple[int, ...], limits: tuple[Any, Any]) -> None:
    low, high = limits
    if not low <= version < high:
        raise CuaError(
            f"没有验证过 {label} {version_text(version)}，为了安全不启用；"
            f"支持 {version_text(low)} 到 {version_text(high)}（不含）"
        )


def brief(exc: BaseException) -> str:
    return (str(exc) or type(exc).__name__)[:200]


def need(target: Any, label: str, names: Iterable[str]) -> None:
    """确认这些名称都在，不然说明缺了哪个。"""
    if missing := [x for x in names if not hasattr(target, x)]:
        raise CuaError(f"{label} 的接口有变化：缺少 {missing[0]}")


def need_params(target: Any, label: str, methods: dict[str, tuple[str, ...]]) -> None:
    need(target, label, methods)
    for name, params in methods.items():
        known = inspect.signature(getattr(target, name)).parameters
        if missing := [x for x in params if x not in known]:
            raise CuaError(f"{label} 的接口有变化：{name} 缺少参数 {missing[0]}")


class ShellChannel(Channel):
    """用官方组件执行命令和传文件，不经过权限检查，也不算群友的操作。"""

    def __init__(self, driver: Driver, booter: Any) -> None:
        self.driver = driver
        self.booter = booter

    async def run(self, command: str, timeout: int) -> str:
        try:
            result = await self._exec(command, timeout)
        except CuaError:
            raise
        except Exception as exc:
            raise CuaError(f"沙盒没有响应：{brief(exc)}") from exc
        code = result.get("exit_code")
        if code not in (0, None) or result.get("success") is False:
            detail = str(result.get("stderr") or result.get("stdout") or "")
            raise CuaError(f"沙盒里的命令失败（{code}）：{detail.strip()[:200]}")
        return str(result.get("stdout") or "")

    async def _exec(self, command: str, timeout: int) -> dict[str, Any]:
        shell = self.driver.shell(self.booter)
        if shell is None:
            raise CuaError("沙盒没有运行")
        return await shell.exec(command, timeout=timeout)

    async def wipe(self) -> None:
        """清空保存的目录：有的服务端删除沙盒时会把文件留在磁盘上。"""
        await self.run(
            f"find {shlex.quote(self.root)} -mindepth 1 -maxdepth 1"
            " ! -name .social-tmp -exec rm -rf {} + || true",
            600,
        )

    async def fetch(self, remote: str, local: str) -> None:
        """AstrBot 从沙盒下载文件时用，本机的目录没有时新建。"""
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        await self.get(remote, Path(local))

    async def console(self, command: str, cwd: str, mark: str, limit: int) -> str:
        """页面上执行一条命令：输出的最后带上标记和所在的文件夹。"""
        script = (
            f"""trap 'c=$?; printf "\\n{mark}%s\\n" "$PWD"; exit $c' EXIT\n"""
            f"cd -- {shlex.quote(cwd or '.')} 2>/dev/null || cd\n{command}\n"
        )
        # 超时由沙盒里的 timeout 结束，已经输出的内容还在
        return (
            "S=$(command -v bash || echo sh); if command -v timeout >/dev/null; then"
            f' timeout -k 2 {limit} "$S" -c {shlex.quote(script)};'
            f' else "$S" -c {shlex.quote(script)}; fi </dev/null'
        )

    async def put(self, local: Path, remote: str) -> None:
        try:
            result = await self.driver.official.upload_file(
                self.booter, str(local), remote
            )
        except Exception as exc:
            raise CuaError(f"往沙盒传文件失败：{brief(exc)}") from exc
        if isinstance(result, dict) and result.get("success") is False:
            raise CuaError(f"往沙盒传文件失败：{str(result.get('error'))[:200]}")

    async def get(self, remote: str, local: Path) -> None:
        try:
            await self.driver.official.download_file(self.booter, remote, str(local))
        except Exception as exc:
            raise CuaError(f"从沙盒取文件失败：{brief(exc)}") from exc


class Driver:
    # AstrBot 配置里的名称
    kind = ""
    label = ""
    # 官方对象所在的模块和类名
    module = ""
    booter = ""
    # (显示的名称, 包名, 支持的版本范围)
    packages: tuple[tuple[str, str, tuple[Any, Any]], ...] = ()
    install = ""
    channel: type[ShellChannel] = ShellChannel
    # 由单独的服务管理：会自己停掉不用的，文件留着；地址、密钥改过以后可以重新接上
    served = True
    # 一条命令最多能等多久
    patience = 60

    def __init__(self) -> None:
        self.versions: dict[str, str] = {}
        self.official: Any = None

    # ---------- 核对 ----------

    def check(self, package: str) -> None:
        """核对版本和接口；对不上时抛出 CuaError。"""
        self.versions = {}
        for label, name, limits in self.packages:
            try:
                version = version_of(name)
            except importlib.metadata.PackageNotFoundError:
                raise CuaError(self.install) from None
            self.versions[label] = version_text(version)
            within(label, version, limits)
        name = f"{package}.booters.{self.module}"
        try:
            module = importlib.import_module(name)
        except ImportError as exc:
            raise CuaError(f"AstrBot 的沙盒接口有变化：找不到 {name}") from exc
        official = getattr(module, self.booter, None)
        if official is None:
            raise CuaError(f"AstrBot 的沙盒接口有变化：缺少 {self.booter}")
        self.verify(module, official)
        self.official = official

    def verify(self, module: Any, official: Any) -> None:
        raise NotImplementedError

    # ---------- 认出 ----------

    def shell(self, booter: Any) -> Any:
        """官方的命令组件；沙盒没有接上时为空。"""
        raise NotImplementedError

    def desktop(self, booter: Any) -> Any:
        """有桌面的返回官方 SDK 的沙盒，可以截图和操作鼠标、键盘；没有时为空。"""
        return None

    def owns(self, booter: Any) -> bool:
        """是不是这种沙盒，并且已经在运行。"""
        return isinstance(booter, self.official) and self.shell(booter) is not None

    def ref_of(self, booter: Any) -> str:
        """已经接上的沙盒在它自己的服务里的编号。"""
        raise NotImplementedError

    def place_of(self, booter: Any) -> str:
        """服务的地址；在本机的为空。"""
        return ""

    def claim(self, booter: Any, item: Sandbox) -> None:
        """接管一个正在运行的，记下它在哪里。"""
        item.ref, item.place = self.ref_of(booter), self.place_of(booter)

    def channel_for(self, booter: Any) -> ShellChannel:
        return self.channel(self, booter)

    def changed(self, booter: Any, item: Sandbox) -> bool:
        """配置改过，上次的沙盒不能再给这个对象用，要保存后换新的。"""
        return False

    async def slow(self, booter: Any, item: Sandbox | None) -> bool:
        """这次启动要不要好几分钟；item 是上次的沙盒，没有时为空。"""
        return False

    async def reconnect(self, booter: Any) -> None:
        """连接卡住了，换一个新的；每次都新建连接的不用管。"""

    def config_of(self, item: Sandbox, sandbox_cfg: dict[str, Any]) -> dict[str, Any]:
        """接上次的沙盒时用的配置。"""
        return sandbox_cfg

    def options(self, booter: Any, settings: dict[str, Any]) -> dict[str, Any]:
        """创建时额外传的参数。"""
        return {}

    def usable(self, booter: Any) -> None:
        """这样配置的沙盒不支持时抛出 CuaError。"""

    # ---------- 生命周期；booter 是官方对象的子类，可能还没有接上 ----------

    async def create(self, booter: Any, item: Sandbox, session_id: str) -> bool:
        """创建；返回里面是不是一定没有用户的内容。"""
        raise NotImplementedError

    async def attach(self, booter: Any, item: Sandbox) -> None:
        """接上以前创建的，停着的恢复运行；已经不在了时抛出 Gone。"""
        raise NotImplementedError

    async def rejoin(self, booter: Any, item: Sandbox) -> None:
        """在运行、但原来的连接失效了：重新接上。"""
        await self.attach(booter, item)

    async def status(self, booter: Any, item: Sandbox) -> str:
        """running 或其他；只有确定已经不在了才返回空，查不到时抛出异常。"""
        raise NotImplementedError

    async def suspend(self, booter: Any, item: Sandbox) -> None:
        raise NotImplementedError

    async def delete(self, booter: Any, item: Sandbox) -> None:
        """连里面的文件一起删掉；本来就没有时不算错，删不掉时抛出异常。"""
        raise NotImplementedError

    async def close(self, booter: Any) -> None:
        """只断开连接，沙盒继续运行。"""

    async def keep(self, booter: Any) -> None:
        """服务端有自动到期时间的，在这里续期。"""

    async def reset(self, booter: Any, umo: str) -> str | None:
        """删掉 AstrBot 自己留下、插件没有记录的工作区，返回它的编号。"""
        return None
