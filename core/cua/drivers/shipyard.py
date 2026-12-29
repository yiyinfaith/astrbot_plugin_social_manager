"""Shipyard（旧版）：Bay 按会话分配容器（ship），停止后文件留在服务器上。"""

from __future__ import annotations

import asyncio
import importlib
import secrets
import shlex
import uuid
from typing import TYPE_CHECKING, Any

from ..options import CuaError, Elsewhere, Gone
from .base import Driver, ShellChannel, need, need_params

if TYPE_CHECKING:
    from ..database import Sandbox

# Bay 转发一条命令最多等 30 秒，更久的放到后台执行，再看结果
EXEC_MAX = 25
BUSY = "not found or not running"
RUNNING = 1


def session_of(umo: str) -> str:
    """AstrBot 传给 Bay 的会话编号。"""
    return uuid.uuid5(uuid.NAMESPACE_DNS, umo).hex


class ShipChannel(ShellChannel):
    everything = True

    async def prepare(self) -> None:
        """每个会话在容器里是一个单独的用户，目录名要问了才知道。"""
        if not self.root:
            home = (await self.run('printf %s "$HOME/workspace"', 20)).strip()
            if not home.startswith("/"):
                raise CuaError("看不出沙盒的工作目录在哪里")
            self.root, self.temp = home, f"{home}/.social-tmp"

    async def _run(self, command: str, timeout: int) -> dict[str, Any]:
        """几个会话同时用时，Bay 偶尔会说找不到正在运行的容器，过一会儿就好。"""
        for wait in (0.3, 1, 0):
            try:
                return await super()._exec(command, timeout)
            except Exception as exc:
                if not wait or BUSY not in str(exc):
                    raise
                await asyncio.sleep(wait)
        raise AssertionError

    async def _exec(self, command: str, timeout: int) -> dict[str, Any]:
        run = self._run
        if timeout <= EXEC_MAX or not self.root:
            return await run(command, min(timeout, EXEC_MAX))
        folder = f"{self.temp}/run-{secrets.token_hex(6)}"
        inner = f"({command}) >{folder}/out 2>{folder}/err; echo $? >{folder}/new"
        inner += f"; mv {folder}/new {folder}/code"
        start = f"mkdir -p {folder}; setsid nohup bash -c {shlex.quote(inner)}"
        await run(f"{start} >/dev/null 2>&1 </dev/null &", EXEC_MAX)
        loop = asyncio.get_running_loop()
        end, wait = loop.time() + timeout, 0.1
        try:
            while True:
                await asyncio.sleep(wait)
                wait = min(wait * 1.5, 2)
                got = await run(f"cat {folder}/code 2>/dev/null || true", EXEC_MAX)
                if code := str(got.get("stdout") or "").strip():
                    break
                if loop.time() > end:
                    raise CuaError("沙盒里的命令超时")
            out = await run(f"cat {folder}/out", EXEC_MAX)
            err = await run(f"tail -c 2000 {folder}/err", EXEC_MAX)
        finally:
            await run(f"rm -rf {folder}", EXEC_MAX)
        return {
            "stdout": out.get("stdout"),
            "stderr": err.get("stdout"),
            "exit_code": int(code),
        }


class ShipyardDriver(Driver):
    kind = "shipyard"
    label = "Shipyard"
    module = "shipyard"
    booter = "ShipyardBooter"
    # 服务端约 30 秒没有结果就断开
    patience = 25
    packages = (("Shipyard SDK", "shipyard-python-sdk", ((0, 2), (0, 3))),)
    install = (
        "没有安装 Shipyard SDK，请在 AstrBot 的环境里执行 "
        "pip install shipyard-python-sdk"
    )
    channel = ShipChannel

    def __init__(self) -> None:
        super().__init__()
        self._creating = asyncio.Lock()

    def verify(self, module: Any, official: Any) -> None:
        need(
            official,
            "AstrBot 的 ShipyardBooter",
            ("boot", "shutdown", "available", "upload_file", "download_file"),
        )
        try:
            sdk = importlib.import_module("shipyard")
        except ImportError as exc:
            raise CuaError(self.install) from exc
        need_params(
            sdk.ShipyardClient,
            "Shipyard SDK",
            {
                "create_ship": ("ttl", "spec", "max_session_num", "session_id"),
                "get_ship": ("ship_id",),
                "_get_session": (),
                "close": (),
            },
        )
        self.sdk = sdk

    def shell(self, booter: Any) -> Any:
        return getattr(booter, "_shell", None)

    def ref_of(self, booter: Any) -> str:
        return str(booter._ship.id)

    def place_of(self, booter: Any) -> str:
        return str(booter._sandbox_client.endpoint_url)

    def options(self, booter: Any, settings: dict[str, Any]) -> dict[str, Any]:
        options: dict[str, Any] = {}
        if settings["cua_cpu"]:
            options["cpus"] = float(settings["cua_cpu"])
        if settings["cua_memory_mb"]:
            options["memory"] = f"{settings['cua_memory_mb']}m"
        return options

    # ---------- Bay ----------

    async def _call(self, booter: Any, method: str, path: str) -> int:
        """SDK 里没有的接口；返回状态码，404 不算错。"""
        client = booter._sandbox_client
        session = await client._get_session()
        url = f"{client.endpoint_url}/{path}"
        async with session.request(method, url) as response:
            if response.status not in (200, 204, 404):
                text = (await response.text())[:200]
                raise CuaError(f"Shipyard 返回 {response.status}：{text}")
            return response.status

    @staticmethod
    async def _shared(booter: Any) -> bool:
        """启用沙盒管理之前创建的容器里，可能还有别的会话。"""
        found = await booter._sandbox_client.get_ship(booter._ship.id) or {}
        return found.get("current_session_num", 1) > 1

    async def _boot(self, booter: Any) -> None:
        client, options = booter._sandbox_client, booter.create_options()
        official = type(client).create_ship

        async def create_ship(**values: Any) -> Any:
            spec = values.get("spec")
            for name, value in options.items():
                setattr(spec, name, value)
            # 一个容器只给一个会话用，回收时才不会影响别人
            return await official(client, **{**values, "max_session_num": 1})

        client.create_ship = create_ship
        try:
            # Bay 处理不了同时创建，会报错，所以一个一个来；
            # 别的沙盒正在用时也可能报错，再试时会接着用刚才建的
            async with self._creating:
                for wait in (1, 2, 0):
                    try:
                        await booter.boot_official(session_of(booter.umo))
                        break
                    except Exception as exc:
                        if not wait or "Failed to create ship: 500" not in str(exc):
                            raise
                        await asyncio.sleep(wait)
        finally:
            del client.create_ship
        booter.channel = self.channel(self, booter)
        await booter.channel.prepare()

    def _same_place(self, booter: Any, item: Sandbox) -> None:
        here = self.place_of(booter)
        if item.place and here != item.place:
            raise Elsewhere(f"上次的沙盒在 {item.place}，AstrBot 的配置现在是 {here}")

    # ---------- 生命周期 ----------

    async def create(self, booter: Any, item: Sandbox, session_id: str) -> bool:
        await self._boot(booter)
        self.claim(booter, item)
        root = shlex.quote(booter.channel.root)
        left = await booter.channel.run(
            f"find {root} -mindepth 1 -maxdepth 1 ! -name skills ! -name .social-tmp"
            " | head -n 1",
            20,
        )
        return not left.strip()

    async def status(self, booter: Any, item: Sandbox) -> str:
        if not item.ref:
            return ""
        self._same_place(booter, item)
        found = await booter._sandbox_client.get_ship(item.ref)
        if not found:
            return ""
        return "running" if found.get("status") == RUNNING else "stopped"

    async def attach(self, booter: Any, item: Sandbox) -> None:
        fresh = booter.renew()
        old, booter._sandbox_client = booter._sandbox_client, fresh._sandbox_client
        await old.close()
        if not await self.status(booter, item):
            raise Gone(item.name)
        await self._boot(booter)
        if self.ref_of(booter) != item.ref:
            # 服务器上的文件没了，Bay 给了一个新的
            raise Gone(item.name)

    async def suspend(self, booter: Any, item: Sandbox) -> None:
        if await self._shared(booter):
            raise CuaError("这个沙盒里还有其他会话，不能单独停止，可以先回收")
        await self._call(booter, "DELETE", f"ship/{item.ref}")

    async def delete(self, booter: Any, item: Sandbox) -> None:
        status = await self.status(booter, item)
        if status:
            if status != "running" or self.shell(booter) is None:
                # Bay 删除时不清理服务器上的文件，要先进去清空
                try:
                    await self.attach(booter, item)
                except Gone:
                    await self.close(booter)
                    return
            await booter.channel.wipe()
            if await self._shared(booter):
                await self._call(booter, "DELETE", f"sessions/{session_of(booter.umo)}")
            else:
                await self._call(booter, "DELETE", f"ship/{item.ref}/permanent")
        await self.close(booter)

    async def close(self, booter: Any) -> None:
        await booter._sandbox_client.close()
