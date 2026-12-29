"""Shipyard Neo 和 Shipyard 的沙盒：用真实的 AstrBot 沙盒对象和官方 SDK，只有服务端是假的。

服务端在本机的目录里用 bash 执行命令，所以沙盒里的小工具也是真的在跑。
"""

from __future__ import annotations

import asyncio
import importlib
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiohttp import web
from astrbot.core.astr_agent_runtime.computer import computer_client as host
from astrbot.core.astr_agent_runtime.computer.booters import shipyard as old_official
from astrbot.core.astr_agent_runtime.computer.booters import shipyard_neo as official
from conftest import PACKAGE
from test_cua_service import (  # noqa: F401
    ACCOUNT,
    MONEY,
    OTHER_UMO,
    UMO,
    Lab,
    machine,
    options,
    service_module,
)

console_module = importlib.import_module(f"{PACKAGE}.core.cua.console")
drivers = importlib.import_module(f"{PACKAGE}.core.cua.drivers.base")
CuaError = options.CuaError
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(not BASH, reason="要有 bash")


def posix(path: Path) -> str:
    """bash 里的写法。"""
    text = path.as_posix()
    return f"/{text[0].lower()}{text[2:]}" if text[1:2] == ":" else text


class Bay:
    """两种服务共用的部分：在一个目录里执行命令。"""

    kind = ""
    token = "right"
    config: dict = {}

    def __init__(self, root: Path) -> None:
        self.root = root
        self.commands: list[str] = []
        self.down = False
        self.url = ""

    def shell(self, command: str, home: Path) -> dict:
        self.commands.append(command)
        if self.kind == "shipyard_neo":
            command = re.sub(r"/workspace\b", posix(home), command)
        # Windows 的目录改不了权限
        command = command.replace("mkdir -m 700 ", "mkdir ")
        python = f"'{Path(sys.executable).as_posix()}'"
        command = command.replace("python3 ", f"{python} ").replace("setsid ", "")
        env = {**os.environ, "HOME": posix(home), "PYTHONUTF8": "1"}
        done = subprocess.run(
            [BASH, "-c", command], capture_output=True, env=env, cwd=home, timeout=60
        )
        code, out = done.returncode, done.stdout.decode("utf-8")
        return {
            "success": code == 0,
            "output": out,
            "error": done.stderr.decode("utf-8", "replace") or None,
            "exit_code": code,
        }

    def write(self, path: Path, data: bytes, home: Path) -> None:
        # 参数文件里的路径换成本机的
        data = data.replace(b'"/workspace', f'"{home.as_posix()}'.encode())
        data = data.replace(f'"{posix(home)}'.encode(), f'"{home.as_posix()}'.encode())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    @web.middleware
    async def guard(self, request, handler):
        if self.down:
            return web.json_response({"error": {"message": "坏了"}}, status=503)
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return web.json_response({"error": {"code": "unauthorized"}}, status=401)
        return await handler(request)

    def routes(self) -> list:
        raise NotImplementedError

    async def start(self) -> None:
        app = web.Application(middlewares=[self.guard], client_max_size=1 << 30)
        app.add_routes(self.routes())
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{self.runner.addresses[0][1]}"


class NeoBay(Bay):
    """文件在 cargo 里，沙盒可以随时换。"""

    kind = "shipyard_neo"

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.cargos: dict[str, Path] = {}
        self.boxes: dict[str, dict] = {}

    def settings(self) -> dict:
        return {
            "booter": self.kind,
            "shipyard_neo_endpoint": self.url,
            "shipyard_neo_access_token": self.token,
            "shipyard_neo_ttl": 3600,
            "shipyard_neo_profile": "python-default",
        }

    def files(self) -> dict[str, bytes]:
        (home,) = self.cargos.values()
        return tree(home)

    def running(self) -> list:
        return [x for x in self.boxes.values() if x["status"] == "ready"]

    def routes(self) -> list:
        box = "/v1/sandboxes/{id}"
        return [
            web.post("/v1/cargos", self.new_cargo),
            web.get("/v1/cargos/{id}", self.get_cargo),
            web.delete("/v1/cargos/{id}", self.drop_cargo),
            web.post("/v1/sandboxes", self.new_box),
            web.get(box, self.get_box),
            web.delete(box, self.drop_box),
            web.post(f"{box}/stop", self.stop),
            web.post(f"{box}/extend_ttl", self.extend),
            web.post(f"{box}/shell/exec", self.exec),
            web.post(f"{box}/filesystem/upload", self.upload),
            web.get(f"{box}/filesystem/download", self.download),
        ]

    @staticmethod
    def lost(what: str) -> web.Response:
        error = {"error": {"code": "not_found", "message": f"{what} not found"}}
        return web.json_response(error, status=404)

    async def new_cargo(self, _request):
        name = f"ws-{uuid.uuid4().hex[:12]}"
        self.cargos[name] = self.root / name
        self.cargos[name].mkdir(parents=True)
        return web.json_response(self.cargo(name), status=201)

    @staticmethod
    def cargo(name: str) -> dict:
        now = datetime.now(UTC).isoformat()
        return {
            "id": name,
            "managed": False,
            "managed_by_sandbox_id": None,
            "backend": "docker_volume",
            "size_limit_mb": 1024,
            "created_at": now,
            "last_accessed_at": now,
        }

    async def get_cargo(self, request):
        name = request.match_info["id"]
        if name not in self.cargos:
            return self.lost("cargo")
        return web.json_response(self.cargo(name))

    async def drop_cargo(self, request):
        home = self.cargos.pop(request.match_info["id"], None)
        if home is None:
            return self.lost("cargo")
        shutil.rmtree(home)
        return web.Response(status=204)

    async def new_box(self, request):
        body = await request.json()
        if body["cargo_id"] not in self.cargos:
            return self.lost("cargo")
        now = datetime.now(UTC)
        name = f"sandbox-{uuid.uuid4().hex[:12]}"
        self.boxes[name] = {
            "id": name,
            "status": "ready",
            "profile": body["profile"],
            "cargo_id": body["cargo_id"],
            "capabilities": ["python", "shell", "filesystem"],
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=body["ttl"])).isoformat(),
            "idle_expires_at": None,
        }
        return web.json_response(self.boxes[name], status=201)

    async def get_box(self, request):
        found = self.boxes.get(request.match_info["id"])
        return web.json_response(found) if found else self.lost("sandbox")

    async def drop_box(self, request):
        if self.boxes.pop(request.match_info["id"], None) is None:
            return self.lost("sandbox")
        return web.Response(status=204)

    async def stop(self, request):
        self.boxes[request.match_info["id"]]["status"] = "idle"
        return web.Response(status=200)

    async def extend(self, request):
        box = self.boxes[request.match_info["id"]]
        seconds = (await request.json())["extend_by"]
        end = datetime.fromisoformat(box["expires_at"]) + timedelta(seconds=seconds)
        box["expires_at"] = end.isoformat()
        return web.json_response(box)

    def _home(self, request) -> Path | None:
        box = self.boxes.get(request.match_info["id"])
        if box is None or box["status"] in ("expired", "failed"):
            return None
        box["status"] = "ready"
        return self.cargos[box["cargo_id"]]

    async def exec(self, request):
        if not (home := self._home(request)):
            return self.lost("sandbox")
        body = await request.json()
        assert 1 <= body["timeout"] <= 300
        return web.json_response(
            await asyncio.to_thread(self.shell, body["command"], home)
        )

    async def upload(self, request):
        if not (home := self._home(request)):
            return self.lost("sandbox")
        form = await request.post()
        assert not form["path"].startswith("/")
        self.write(home / form["path"], form["file"].file.read(), home)
        return web.json_response({"status": "ok"})

    async def download(self, request):
        if not (home := self._home(request)):
            return self.lost("sandbox")
        path = home / request.query["path"]
        if not path.is_file():
            return self.lost("file")
        return web.Response(body=path.read_bytes())


class ShipBay(Bay):
    """按会话分配容器，停了以后文件还在。"""

    kind = "shipyard"

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.ships: dict[str, dict] = {}
        self.sessions: dict[str, str] = {}

    def settings(self) -> dict:
        return {
            "booter": self.kind,
            "shipyard_endpoint": self.url,
            "shipyard_access_token": self.token,
            "shipyard_ttl": 3600,
            "shipyard_max_sessions": 10,
        }

    def home(self, ship: str) -> Path:
        return self.root / ship / "home"

    def files(self) -> dict[str, bytes]:
        (ship,) = self.ships
        return tree(self.home(ship) / "workspace")

    def running(self) -> list:
        return [x for x in self.ships.values() if x["status"] == 1]

    def routes(self) -> list:
        return [
            web.post("/ship", self.create),
            web.get("/ship/{id}", self.get),
            web.delete("/ship/{id}", self.stop),
            web.delete("/ship/{id}/permanent", self.drop),
            web.post("/ship/{id}/exec", self.exec),
            web.post("/ship/{id}/upload", self.upload),
            web.get("/ship/{id}/download", self.download),
        ]

    async def create(self, request):
        body, session = await request.json(), request.headers["X-SESSION-ID"]
        ship = self.sessions.get(session)
        if ship not in self.ships:
            ship = self.sessions[session] = uuid.uuid4().hex
            (self.home(ship) / "workspace").mkdir(parents=True)
            self.ships[ship] = {
                "id": ship,
                "created_at": datetime.now(UTC).isoformat(),
                "current_session_num": 1,
                **body,
            }
        self.ships[ship]["status"] = 1
        return web.json_response(self.ships[ship], status=201)

    async def get(self, request):
        found = self.ships.get(request.match_info["id"])
        return web.json_response(found) if found else web.Response(status=404)

    async def stop(self, request):
        self.ships[request.match_info["id"]]["status"] = 0
        return web.Response(status=204)

    async def drop(self, request):
        found = self.ships.pop(request.match_info["id"], None)
        return web.Response(status=204 if found else 404)

    def _live(self, request) -> Path | None:
        ship = request.match_info["id"]
        assert self.sessions[request.headers["X-SESSION-ID"]] == ship
        return self.home(ship) if self.ships.get(ship, {}).get("status") else None

    async def exec(self, request):
        if not (home := self._live(request)):
            return web.Response(status=404, text="Ship not found or not running")
        payload = (await request.json())["payload"]
        started = time.monotonic()
        result = await asyncio.to_thread(self.shell, payload["command"], home)
        assert time.monotonic() - started < 30, "Bay 只等 30 秒"
        data = {
            "stdout": result["output"],
            "stderr": result["error"] or "",
            "return_code": result["exit_code"],
            "success": result["success"],
        }
        return web.json_response({"success": True, "data": data})

    def _path(self, home: Path, text: str) -> Path:
        prefix = posix(home) + "/"
        assert text.startswith(prefix), text
        return home / text.removeprefix(prefix)

    async def upload(self, request):
        home, form = self._live(request), await request.post()
        path = self._path(home, form["file_path"])
        self.write(path, form["file"].file.read(), home)
        return web.json_response({"success": True, "file_path": str(path)})

    async def download(self, request):
        path = self._path(self._live(request), request.query["file_path"])
        if not path.is_file():
            return web.Response(status=404)
        return web.Response(body=path.read_bytes())


def tree(home: Path) -> dict[str, bytes]:
    return {
        x.relative_to(home).as_posix(): x.read_bytes()
        for x in home.rglob("*")
        if x.is_file()
    }


@pytest.fixture(params=[NeoBay, ShipBay])
async def bay(request, tmp_path, machine, monkeypatch):  # noqa: F811
    known = {"shipyard-neo-sdk": (0, 2, 0), "shipyard-python-sdk": (0, 2, 4)}
    monkeypatch.setattr(drivers, "version_of", lambda x: known.get(x, (0, 31)))
    saved: dict = {}

    class Prefs:
        async def session_get(self, umo, key, default=None):
            return saved.get((umo, key), default)

        async def session_put(self, umo, key, value):
            saved[umo, key] = dict(value)

        async def session_remove(self, umo, key):
            saved.pop((umo, key), None)

    monkeypatch.setattr(official, "sp", Prefs())
    item = request.param(tmp_path / "bay")
    item.prefs = saved
    await item.start()
    yield item
    await item.runner.cleanup()


@pytest.fixture
async def lab(tmp_path, bay):
    item = Lab(tmp_path / "data", bay)
    item.settings["provider_settings"]["sandbox"] = bay.settings()
    await item.start()
    yield item
    await item.plugin.terminate()
    # 还给官方的连接，由官方关掉
    for booter in list(host.session_booter.values()):
        for client in (
            getattr(booter, "_client", None),
            getattr(booter, "_sandbox_client", None),
        ):
            if client:
                await client.__aexit__(None, None, None)


HOME = {"shipyard_neo": "/workspace", "shipyard": "$HOME/workspace"}


async def write(lab, name, text, umo=UMO):
    root = HOME[lab.machine.kind]
    result = await lab.use(f'cd "{root}" && printf %s {text} > {name}', umo)
    assert result["exit_code"] == 0, result


async def test_create_save_and_restore(lab, bay):
    await lab.on(cua_cpu=2, cua_memory_mb=1024)
    assert lab.cua.active, lab.cua.problem
    assert type(host.create_session_booter(bay.settings(), UMO)).__name__ == "Managed"
    await write(lab, "a.txt", "hello")
    await write(lab, "中文.txt", "1")
    if bay.kind == "shipyard":
        (ship,) = bay.ships.values()
        assert ship["spec"] == {"cpus": 2.0, "memory": "1024m"}
        # 一个容器只给一个会话用
        assert ship["max_session_num"] == 1
    await lab.later(301)
    assert lab.space().files == 2, lab.space().error
    await lab.later(3601)
    # 空闲超时：保存以后连服务端的文件一起删掉
    assert not bay.running() and not host.session_booter and not lab.cua.db.sandboxes
    if bay.kind == "shipyard_neo":
        assert not bay.cargos and not bay.boxes and not bay.prefs
    else:
        assert not bay.ships and not tree(bay.root)
    await lab.use()
    assert bay.files() == {"a.txt": b"hello", "中文.txt": b"1"}
    # 自己的临时文件不留下，也不保存
    assert not any(".social" in x for x in await lab.cua.db.files(UMO))


async def test_same_sandbox_after_restart(lab, bay):
    await lab.on()
    await write(lab, "a.txt", "unsaved")
    booter = host.session_booter[UMO]
    first = booter.driver.ref_of(booter)
    await lab.cua._close(booter)
    host.session_booter.clear()
    lab.cua.live.clear()
    await lab.tick()
    assert UMO in lab.cua.live and lab.cua.db.sandboxes[UMO].ref == first
    await write(lab, "b.txt", "2")
    assert set(bay.files()) == {"a.txt", "b.txt"}
    assert (await lab.cua.act(UMO, "recycle")) == "已保存并回收"
    assert lab.space().files == 2


async def test_stop_and_start(lab, bay):
    await lab.on()
    await write(lab, "a.txt", "1")
    assert await lab.cua.act(UMO, "stop") == "已停止"
    assert not bay.running()
    await lab.tick()
    # 有人用时自动恢复，还是原来的文件
    await write(lab, "b.txt", "2")
    assert set(bay.files()) == {"a.txt", "b.txt"} and len(bay.running()) == 1
    await lab.cua.act(UMO, "stop")
    await lab.later(3601)
    assert lab.space().files == 2 and not lab.cua.db.sandboxes


async def test_stopped_by_the_server(lab, bay):
    """服务端到期停掉以后，用的时候和后台保存的时候都会重新接上。"""
    await lab.on()
    for name in ("a", "b"):
        await write(lab, name, "1")
        if bay.kind == "shipyard_neo":
            for box in bay.boxes.values():
                box["status"] = "expired"
        else:
            for ship in bay.ships.values():
                ship["status"] = 0
        if name == "a":
            await lab.later(301)
            assert lab.space().files == 1 and not lab.space().error
    await write(lab, "c", "1")
    assert set(bay.files()) == {"a", "b", "c"}


async def test_deleted_on_the_server(lab, bay):
    await lab.on()
    await write(lab, "a.txt", "1")
    await lab.later(301)
    await write(lab, "b.txt", "unsaved")
    if bay.kind == "shipyard_neo":
        bay.boxes.clear()
        bay.cargos.clear()
    else:
        bay.ships.clear()
    await lab.use()
    assert bay.files() == {"a.txt": b"1"}
    assert any("改动已丢失" in x for x in await lab.events("lost"))


async def test_server_down_keeps_everything(lab, bay):
    await lab.on()
    await write(lab, "a.txt", "unsaved")
    bay.down = True
    with pytest.raises(CuaError):
        await lab.use()
    await lab.later(3601)
    assert UMO in lab.cua.live and lab.space().error
    bay.down = False
    await lab.use()
    assert bay.files() == {"a.txt": b"unsaved"}
    await lab.later(4000)
    assert lab.space().files == 1 and not lab.cua.db.sandboxes


async def test_new_token(lab, bay):
    await lab.on()
    await write(lab, "a.txt", "1")
    bay.token = "changed"
    with pytest.raises(CuaError):
        await lab.use()
    lab.settings["provider_settings"]["sandbox"] = bay.settings()
    await lab.use()
    assert bay.files() == {"a.txt": b"1"} and len(bay.running()) == 1


async def test_official_one_in_use_is_taken_over(lab, bay):
    """启用之前就在用：里面的文件一个都不动，并且能保存。"""
    booter = await host.get_booter(lab.context, UMO)
    await write(lab, "mine.txt", "old")
    await lab.on()
    assert host.session_booter[UMO] is booter and UMO in lab.cua.live
    await lab.tick()
    assert lab.space().files == 1
    assert set(bay.files()) == {"mine.txt"}
    # 停用后变回官方的，还能继续用
    await lab.app.store.save_settings({"cua_enabled": False})
    await lab.tick()
    kinds = (official.ShipyardNeoBooter, old_official.ShipyardBooter)
    assert type(host.session_booter[UMO]) in kinds
    await write(lab, "more.txt", "1")
    # 没有人用时也不删服务端的文件
    booter = host.session_booter.pop(UMO)
    lab.cua._sweep_at = 0
    await lab.tick()
    assert not lab.cua.db.sandboxes and set(bay.files()) == {"mine.txt", "more.txt"}
    host.session_booter[UMO] = booter


async def test_existing_workspace_is_kept(lab, bay):
    """以前留在服务端的文件比插件保存的新，不能被覆盖或删掉。"""
    await host.get_booter(lab.context, UMO)
    await write(lab, "a.txt", "server")
    left = host.session_booter.pop(UMO)
    await lab.on()
    source = lab.app.data_dir / "x"
    source.write_bytes(b"page")
    for name in ("a.txt", "b.txt"):
        await lab.cua.upload(UMO, name, source)
    await lab.use()
    assert bay.files() == {"a.txt": b"server", "b.txt": b"page"}
    assert not lab.cua.db.sandboxes[UMO].fresh
    await lab.tick()
    row = (await lab.cua.db.files(UMO))["a.txt"]
    assert row.size == 6
    host.session_booter["left"] = left


async def test_failed_restore_does_not_delete_old_files(lab, bay, monkeypatch):
    await host.get_booter(lab.context, UMO)
    await write(lab, "a.txt", "server")
    left = host.session_booter.pop(UMO)
    await lab.on()

    async def broken(*_args, **_kw):
        raise CuaError("存储桶连不上")

    with monkeypatch.context() as patch:
        patch.setattr(lab.cua.store, "restore", broken)
        with pytest.raises(CuaError, match="连不上"):
            await lab.use()
    assert not lab.cua.db.sandboxes and bay.files() == {"a.txt": b"server"}
    await lab.use()
    assert bay.files() == {"a.txt": b"server"}
    host.session_booter["left"] = left


async def test_reset_command(lab, bay):
    await lab.on()
    await write(lab, "a.txt", "1")
    await lab.cua.act(UMO, "save")
    had, _ = await host.reset_session_sandbox(lab.context, UMO)
    assert had and not lab.cua.db.sandboxes and not host.session_booter
    assert not lab.space().files
    await lab.use()
    assert not bay.files()


async def test_reset_command_without_a_record(lab, bay):
    if bay.kind != "shipyard_neo":
        pytest.skip("只有 Shipyard Neo 会自己留下工作区")
    await host.get_booter(lab.context, UMO)
    left = host.session_booter.pop(UMO)
    await lab.on()
    had, name = await host.reset_session_sandbox(lab.context, UMO)
    assert had and name.startswith("ws-") and not bay.cargos and not bay.prefs
    host.session_booter["left"] = left


async def test_moved_to_another_server(lab, bay, tmp_path):
    await lab.on()
    await write(lab, "a.txt", "1")
    await lab.cua._close(host.session_booter[UMO])
    host.session_booter.clear()
    lab.cua.live.clear()
    other = type(bay)(tmp_path / "other")
    await other.start()
    try:
        lab.settings["provider_settings"]["sandbox"] = other.settings()
        # 原来的服务里还有没保存的文件：不能悄悄换成新的
        with pytest.raises(CuaError, match="重建"):
            await lab.use()
        assert bay.files() == {"a.txt": b"1"}
        assert await lab.cua.act(UMO, "rebuild") == "已重建"
        assert len(other.running()) == 1 and bay.files() == {"a.txt": b"1"}
        await lab.cua.act(UMO, "recycle")
    finally:
        await other.runner.cleanup()


async def test_changed_to_another_kind(lab, bay, tmp_path):
    """AstrBot 换成另一种沙盒：上次的先保存，文件带到新的里面。"""
    other = (ShipBay if bay.kind == "shipyard_neo" else NeoBay)(tmp_path / "other")
    await other.start()
    try:
        await lab.on()
        await write(lab, "a.txt", "1")
        await lab.cua._close(host.session_booter[UMO])
        host.session_booter.clear()
        lab.cua.live.clear()
        lab.settings["provider_settings"]["sandbox"] = {
            **bay.settings(),
            **other.settings(),
        }
        await lab.use()
        assert not bay.running() and other.files() == {"a.txt": b"1"}
        assert lab.cua.db.sandboxes[UMO].kind == other.kind
        await lab.cua.act(UMO, "recycle")
    finally:
        await other.runner.cleanup()


async def test_upload_from_the_page(lab, bay, tmp_path):
    await lab.on()
    await lab.use()
    source = tmp_path / "x"
    source.write_bytes(os.urandom(3 * options.MIB))
    await lab.cua.upload(UMO, "新 目录/大文件.bin", source)
    assert bay.files() == {"新 目录/大文件.bin": source.read_bytes()}
    await lab.cua.download(UMO, "新 目录/大文件.bin", tmp_path / "y")
    assert (tmp_path / "y").read_bytes() == source.read_bytes()


async def test_sessions_and_charges(lab, bay):
    await lab.on(cua_create_price=1, cua_run_price=1)
    await lab.rich()
    await lab.rich(account=("qq", "200"))
    await asyncio.gather(write(lab, "a", "1"), write(lab, "b", "1", OTHER_UMO))
    assert len(bay.running()) == 2
    # 两个群各有各的余额
    assert lab.balance() == 99 * MONEY
    live = lab.cua.live[UMO]
    live.ticked = time.time() - 50
    await lab.tick()
    assert lab.balance(ACCOUNT) == 98 * MONEY
    # 重新接上以后接着算，不会重复收
    await lab.cua.act(UMO, "stop")
    await lab.use()
    assert lab.balance() == 98 * MONEY


async def test_console(lab, bay, monkeypatch):
    """没有桌面的显示命令行；每条命令接着上一条所在的文件夹。"""
    await lab.on()
    await lab.use()
    console, home = lab.cua.console, await lab.cua.live[UMO].booter.channel.home()
    assert not console.desktop(UMO)
    opened = await console.open(UMO)
    assert opened["mode"] == "shell" and opened["cwd"] == home

    async def run(command, cwd=home):
        return await console.run(UMO, command, cwd)

    out = await run(
        "mkdir -p '新 目录' && cd '新 目录' && echo hi > a; printf 没有换行"
    )
    assert (out["stdout"], out["code"]) == ("没有换行", 0)
    # 假的 Neo 把 /workspace 换成了本机的目录
    assert out["cwd"].endswith("/新 目录")
    out = await run("cat a; echo bad >&2; exit 3", out["cwd"])
    assert (out["stdout"], out["code"]) == ("hi\n", 3) and "bad" in out["stderr"]
    assert out["cwd"].endswith("新 目录") and not out["timeout"]
    assert (await run("pwd", "/没有"))["stdout"] != "/没有\n"
    assert (await run("if then"))["code"]
    assert (await run("cat <<X\n$((6*7)) '\"\nX"))["stdout"] == "42 '\"\n"
    assert (await run("printf '\\033[31mred\\033[0m'"))["stdout"] == "red"
    monkeypatch.setattr(console_module, "RUN_SECONDS", 1)
    out = await run("echo before; sleep 20; echo after")
    assert out["timeout"] and out["stdout"].strip() == "before"
    with pytest.raises(CuaError, match="没有桌面"):
        await console.screen(UMO, "")
    await lab.cua.act(UMO, "save")
    assert bay.files()["新 目录/a"] == b"hi\n"


async def test_crash_while_deleting(lab, bay):
    await lab.on()
    await write(lab, "a.txt", "1")
    bay.down = True
    live = lab.cua.live[UMO]
    live.discard = True
    with pytest.raises(Exception, match="."):
        await lab.cua.recycle(UMO, "测试", discard=True)
    assert lab.cua.db.sandboxes[UMO].state == options.REMOVING
    bay.down = False
    await lab.tick()
    assert not lab.cua.db.sandboxes and not bay.running()


async def test_time_is_extended(lab, bay):
    if bay.kind != "shipyard_neo":
        pytest.skip("Shipyard 每次操作都会自动续期")
    await lab.on()
    await lab.use()
    (box,) = bay.boxes.values()
    booter = host.session_booter[UMO]
    before = box["expires_at"]
    await lab.tick()
    assert box["expires_at"] == before
    box["expires_at"] = (datetime.now(UTC) + timedelta(seconds=300)).isoformat()
    await booter.sandbox.refresh()
    await lab.tick()
    left = datetime.fromisoformat(box["expires_at"]) - datetime.now(UTC)
    assert left > timedelta(seconds=3600)


async def test_long_commands_on_shipyard(lab, bay):
    """Bay 只等 30 秒，插件自己的长命令要放到后台。"""
    if bay.kind != "shipyard":
        pytest.skip("只有 Shipyard 有这个限制")
    await lab.on()
    await lab.use()
    channel = host.session_booter[UMO].channel
    out = await channel.run("sleep 1; echo ok; echo bad >&2", 600)
    assert out == "ok\n"
    with pytest.raises(CuaError, match="失败（3）：bad"):
        await channel.run("echo bad >&2; exit 3", 600)
    assert not bay.files()
