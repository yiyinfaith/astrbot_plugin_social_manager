"""Shipyard Neo：由 Bay 服务创建，文件在单独的存储（cargo）里，容器可以随时换。

所以用 cargo 的编号认沙盒：容器到期、空闲停止后，接上同一个 cargo 就能继续用。
"""

from __future__ import annotations

import asyncio
import importlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from ..options import CuaError, Elsewhere, Gone
from .base import Driver, ShellChannel, need, need_params

if TYPE_CHECKING:
    from ..database import Sandbox

HOME = "/workspace"
# Bay 的一条命令最多执行这么久
EXEC_MAX = 300
SDK_METHODS = {
    "create_sandbox": ("profile", "cargo_id", "ttl"),
    "get_sandbox": ("sandbox_id",),
}


def code_of(exc: BaseException) -> Any:
    return getattr(exc, "status_code", None)


class NeoChannel(ShellChannel):
    # 上传下载只能用工作目录里的路径
    temp = f"{HOME}/.social-tmp"
    root = HOME
    # 工作目录是单独的存储，里面没有镜像自带的文件；容器换过以后也不能按启动时间区分
    everything = True

    async def _exec(self, command: str, timeout: int) -> dict[str, Any]:
        return await super()._exec(command, min(timeout, EXEC_MAX))

    async def settle(self) -> None:
        """浏览器在另一个容器里，先正常关掉，登录状态才会写进文件。"""
        if "browser" not in (self.booter.capabilities or ()):
            return
        try:
            await self.booter.sandbox.browser.exec("close", timeout=15)
        except Exception as exc:
            logger.debug("[社交] 关闭沙盒里的浏览器失败：%s", exc)


class NeoDriver(Driver):
    kind = "shipyard_neo"
    label = "Shipyard Neo"
    module = "shipyard_neo"
    booter = "ShipyardNeoBooter"
    packages = (("Shipyard Neo SDK", "shipyard-neo-sdk", ((0, 2), (0, 3))),)
    install = (
        "没有安装 Shipyard Neo SDK，请在 AstrBot 的环境里执行 "
        "pip install shipyard-neo-sdk"
    )
    channel = NeoChannel

    def verify(self, module: Any, official: Any) -> None:
        need(
            official,
            "AstrBot 的 ShipyardNeoBooter",
            (
                "boot",
                "shutdown",
                "available",
                "upload_file",
                "download_file",
                "reset_workspace",
                "cargo_id",
                "sandbox",
                "browser",
                "_ensure_connection",
                "_boot_persistent_sandbox",
            ),
        )
        need(module, "AstrBot 的 Shipyard Neo 沙盒", ("NEO_WORKSPACE_PREF_KEY", "sp"))
        try:
            sdk = importlib.import_module("shipyard_neo")
            cargo = importlib.import_module("shipyard_neo.cargo")
            sandbox = importlib.import_module("shipyard_neo.sandbox")
        except ImportError as exc:
            raise CuaError(self.install) from exc
        need_params(sdk.BayClient, "Shipyard Neo SDK", SDK_METHODS)
        need(cargo.CargoManager, "Shipyard Neo SDK", ("get", "delete"))
        need(sandbox.Sandbox, "Shipyard Neo SDK", ("stop", "delete", "extend_ttl"))
        self.host, self.sdk = module, sdk

    def shell(self, booter: Any) -> Any:
        return booter._shell if getattr(booter, "_sandbox", None) else None

    def ref_of(self, booter: Any) -> str:
        return str(booter.cargo_id or "")

    def place_of(self, booter: Any) -> str:
        return booter._endpoint_url.rstrip("/")

    # ---------- AstrBot 记着的工作区 ----------

    async def _saved(self, umo: str) -> dict[str, Any]:
        found = await self.host.sp.session_get(umo, self.host.NEO_WORKSPACE_PREF_KEY)
        return found if isinstance(found, dict) else {}

    async def _forget(self, umo: str, cargo: str) -> None:
        if (await self._saved(umo)).get("cargo_id") == cargo:
            await self.host.sp.session_remove(umo, self.host.NEO_WORKSPACE_PREF_KEY)

    # ---------- 连接 ----------

    async def _connect(self, booter: Any) -> Any:
        """连上 Bay，不创建沙盒；地址和密钥以现在的配置为准。"""
        if booter._client is None:
            endpoint, token = await booter._ensure_connection()
            client = self.sdk.BayClient(endpoint_url=endpoint, access_token=token)
            booter._client = await client.__aenter__()
        return booter._client

    async def _renew(self, booter: Any) -> None:
        """断开，换成现在的配置。"""
        await self.close(booter)
        fresh = booter.renew()
        for name in ("_endpoint_url", "_access_token", "_profile", "_ttl"):
            setattr(booter, name, getattr(fresh, name))

    async def _boot(self, booter: Any, session_id: str) -> None:
        await self._renew(booter)
        await booter.boot_official(session_id)
        if "shell" not in (booter.capabilities or ()):
            raise CuaError("这个 Profile 没有 shell 能力，不能保存文件，请换一个")

    def _same_place(self, booter: Any, item: Sandbox) -> None:
        here = self.place_of(booter)
        if item.place and here != item.place:
            raise Elsewhere(f"上次的沙盒在 {item.place}，AstrBot 的配置现在是 {here}")

    # ---------- 生命周期 ----------

    async def create(self, booter: Any, item: Sandbox, session_id: str) -> bool:
        before = (await self._saved(booter.umo)).get("cargo_id")
        await self._boot(booter, session_id)
        self.claim(booter, item)
        # 启用沙盒管理之前就有的工作区，里面有用户的文件
        return item.ref != before

    async def status(self, booter: Any, item: Sandbox) -> str:
        if not item.ref:
            return ""
        client = await self._connect(booter)
        self._same_place(booter, item)
        try:
            await client.cargos.get(item.ref)
        except Exception as exc:
            if code_of(exc) == 404:
                return ""
            raise
        if booter._sandbox is None:
            return "stopped"
        try:
            await booter._sandbox.refresh()
        except Exception as exc:
            if code_of(exc) == 404:
                return "stopped"
            raise
        status = str(getattr(booter._sandbox.status, "value", booter._sandbox.status))
        return "stopped" if status in ("failed", "expired") else "running"

    async def attach(self, booter: Any, item: Sandbox) -> None:
        await self._renew(booter)
        if not await self.status(booter, item):
            raise Gone(item.name)
        saved = await self._saved(booter.umo)
        if (saved.get("cargo_id"), saved.get("endpoint")) != (item.ref, item.place):
            # AstrBot 的记录没了或指向别处，改回这一个，官方的流程才会接上它
            await self.host.sp.session_put(
                booter.umo,
                self.host.NEO_WORKSPACE_PREF_KEY,
                {"endpoint": item.place, "cargo_id": item.ref},
            )
        await self._boot(booter, "")
        if booter.cargo_id != item.ref:
            raise Gone(item.name)

    async def suspend(self, booter: Any, item: Sandbox) -> None:
        await booter._sandbox.stop()

    async def delete(self, booter: Any, item: Sandbox) -> None:
        if not item.ref:
            return
        if status := await self.status(booter, item):
            try:
                if status != "running":
                    await self.attach(booter, item)
                # 0.4.2 的服务端删除 cargo 时会把文件留在磁盘上，先清空
                await booter.channel.wipe()
            except Exception as exc:
                logger.warning("[社交] 清空沙盒的文件失败：%s", exc)
        client = await self._connect(booter)
        sandbox = booter._sandbox
        known = await self._saved(booter.umo)
        try:
            if sandbox is None and known.get("cargo_id") == item.ref:
                if name := known.get("sandbox_id"):
                    sandbox = await client.get_sandbox(name)
            if sandbox is not None:
                await sandbox.delete()
        except Exception as exc:
            if code_of(exc) != 404:
                raise
        try:
            await client.cargos.delete(item.ref)
        except Exception as exc:
            if code_of(exc) != 404:
                raise
        await self._forget(booter.umo, item.ref)
        await self.close(booter)

    async def close(self, booter: Any) -> None:
        await booter.shutdown_official()

    async def keep(self, booter: Any) -> None:
        sandbox, ttl = booter._sandbox, int(booter._ttl or 0)
        if sandbox is None or sandbox.expires_at is None or ttl <= 0:
            return
        end = sandbox.expires_at
        end = end if end.tzinfo else end.replace(tzinfo=UTC)
        if (end - datetime.now(UTC)).total_seconds() < max(ttl / 2, 120):
            await asyncio.wait_for(sandbox.extend_ttl(max(ttl, 600)), 15)

    async def reset(self, booter: Any, umo: str) -> str | None:
        return await booter.reset_official(umo)
