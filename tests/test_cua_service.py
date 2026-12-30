"""沙盒的生命周期、权限、收费和重启接管。

用真实的 AstrBot computer_client 和 CuaBooter，只把 CUA SDK 换成假的，沙盒是本机的一个目录。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import shlex
import sys
import time
from contextlib import asynccontextmanager
from types import ModuleType, SimpleNamespace

import pytest
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_runtime.computer import computer_client as host
from astrbot.core.astr_agent_runtime.computer.booters import cua as official
from astrbot.core.platform.astr_message_event import current_message_event
from conftest import GROUP, MEMBER, PACKAGE, SUPER, Harness
from test_cua_storage import HostChannel

adapter = importlib.import_module(f"{PACKAGE}.core.cua.adapter")
drivers = importlib.import_module(f"{PACKAGE}.core.cua.drivers.base")
cua_driver = importlib.import_module(f"{PACKAGE}.core.cua.drivers.cua")
options = importlib.import_module(f"{PACKAGE}.core.cua.options")
sandboxes = importlib.import_module(f"{PACKAGE}.core.cua.sandbox")
service_module = importlib.import_module(f"{PACKAGE}.core.cua.service")
ledger_module = importlib.import_module(f"{PACKAGE}.core.ledger")

CuaError, CuaDenied = options.CuaError, options.CuaDenied
UMO = f"qq:GroupMessage:{GROUP}"
OTHER_UMO = "qq:GroupMessage:200"
CHAT_UMO = f"qq:FriendMessage:{MEMBER}"
ACCOUNT = ("qq", GROUP)
MONEY = 1_000_000


class Machine:
    """假的 Docker：记着有哪些沙盒、是什么状态。"""

    def __init__(self, root) -> None:
        self.root = root
        self.boxes: dict[str, HostChannel] = {}
        self.states: dict[str, str] = {}
        # SDK 的记录；容器被手动删除后还留着
        self.known: set[str] = set()
        self.options: dict[str, dict] = {}
        self.created: list[str] = []
        self.commands: list[str] = []
        # 名称 -> 没有响应
        self.dead: set[str] = set()
        # 已经失效的连接
        self.old: set[object] = set()
        self.boot_error: Exception | None = None
        self.boot_delay = 0.0
        self.stuck_delete = False

    def box(self, umo=UMO) -> HostChannel:
        return self.boxes[host.session_booter[umo]._runtime.sandbox.name]

    def running(self) -> list[str]:
        return [k for k, v in self.states.items() if v == "running"]


class FakeSandbox:
    def __init__(self, machine: Machine, name: str) -> None:
        self.machine, self.name = machine, name
        self.shell = SimpleNamespace(run=self.run)
        self.screenshot = self.shot

    def alive(self) -> HostChannel:
        gone = self.name in self.machine.dead or self in self.machine.old
        if gone or (self.machine.states.get(self.name) != "running"):
            raise RuntimeError("container is not responding")
        return self.machine.boxes[self.name]

    async def run(self, command: str, **_options):
        box = self.alive()
        self.machine.commands.append(command)
        await asyncio.sleep(0)
        words = shlex.split(command) if "<<" not in command else ["skills"]
        out = ""
        if words[0] == "echo":
            out = " ".join(words[1:]) + "\n"
        elif words[0] == "printf":
            out = "/home/cua"
        elif words[0] == "mkdir" and words[1] == "-p":
            target = words[-1]
            if target.startswith("/home/cua"):
                (box.home / target[10:]).mkdir(parents=True, exist_ok=True)
        elif words[0] == "write":
            box.write(words[1], words[2])
        elif words[0] == "sleep":
            await asyncio.sleep(float(words[1]))
        elif words[0] == "S=$(command":
            # 页面上的命令行；真的执行在 test_cua_bay 里试
            await asyncio.sleep(0.2)
        elif words[0] in ("mkdir", "rm", "python3"):
            out = await box.run(command, 10)
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    async def destroy(self):
        self.machine.states.pop(self.name, None)
        self.machine.known.discard(self.name)

    async def disconnect(self):
        raise RuntimeError("断不开也不影响")

    async def shot(self):
        self.alive()
        return b"png"

    async def spacesd(self):
        box = self.alive()

        def path(remote):
            if remote.startswith("/home/cua/"):
                return box.home / remote[10:]
            return box._map(remote)

        async def upload_file(local, remote, _mode):
            self.alive()
            path(remote).parent.mkdir(parents=True, exist_ok=True)
            path(remote).write_bytes(open(local, "rb").read())

        async def download_file(remote, local):
            self.alive()
            data = path(remote).read_bytes()
            open(local, "wb").write(data)

        return SimpleNamespace(upload_file=upload_file, download_file=download_file)

    async def upload_file(self, local, remote):
        client = await self.spacesd()
        await client.upload_file(local, f"/home/cua/{remote}", None)
        return {"success": True, "file_path": remote}

    async def download_file(self, remote, local):
        client = await self.spacesd()
        await client.download_file(f"/home/cua/{remote}", local)


def make_sdk(machine: Machine) -> type:
    def check(name):
        if name not in machine.known:
            raise ValueError(f"No local sandbox named {name!r}")
        if name not in machine.states:
            raise RuntimeError(f"local runtime: instance {name} not found")

    class Sandbox:
        @classmethod
        @asynccontextmanager
        async def ephemeral(
            cls, image=None, *, name=None, local=None, cpu=None, memory_mb=None,
            telemetry_enabled=True,
        ):  # fmt: skip
            await asyncio.sleep(machine.boot_delay)
            name = name or f"cua-{len(machine.created)}"
            machine.created.append(name)
            machine.boxes[name] = HostChannel(machine.root / name)
            machine.boxes[name].write(".bashrc", "镜像自带")
            machine.states[name] = "running"
            machine.known.add(name)
            machine.options[name] = {"cpu": cpu, "memory_mb": memory_mb}
            if machine.boot_error:
                raise machine.boot_error
            box = FakeSandbox(machine, name)
            try:
                yield box
            finally:
                await box.destroy()

        async def destroy(self): ...

        async def disconnect(self): ...

        @staticmethod
        def connect(name=None, *, local=None, telemetry_enabled=True):
            async def run():
                check(name)
                if machine.states[name] != "running":
                    raise RuntimeError("not running")
                return FakeSandbox(machine, name)

            return run()

        @staticmethod
        async def get_info(name, *, local=None):
            if name not in machine.known:
                raise ValueError(f"Local sandbox {name!r} not found.")
            return SimpleNamespace(status=machine.states.get(name, "running"))

        @staticmethod
        async def suspend(name, *, local=None):
            check(name)
            machine.states[name] = "suspended"

        @staticmethod
        async def resume(name, *, local=None):
            check(name)
            machine.states[name] = "running"
            return FakeSandbox(machine, name)

        @staticmethod
        async def delete(name, *, local=None):
            if name not in machine.known:
                raise ValueError(f"No local sandbox named {name!r}")
            if machine.stuck_delete:
                raise RuntimeError("docker 没有响应")
            machine.states.pop(name, None)
            machine.known.discard(name)

    return Sandbox


class Lab(Harness):
    """带沙盒的机器人。"""

    def __init__(self, data, machine) -> None:
        super().__init__(data)
        self.machine = machine
        self.settings["provider_settings"] = {
            "computer_use_runtime": "sandbox",
            "sandbox": {"booter": "cua", "cua_image": "linux", "cua_idle_timeout": 99},
        }

    @property
    def cua(self):
        return self.app.cua

    async def on(self, **settings) -> None:
        """打开沙盒管理；后台循环由测试自己推进。"""
        await self.app.store.save_settings({"cua_enabled": True, **settings})
        if self.cua._loop_task:
            self.cua._loop_task.cancel()
            await asyncio.gather(self.cua._loop_task, return_exceptions=True)
            self.cua._loop_task = None
        self.cua._check_at = 0
        await self.tick()

    async def tick(self) -> None:
        self.cua.db  # noqa: B018
        await self.cua.tick()
        await self.jobs()

    async def jobs(self) -> None:
        while jobs := list(self.cua.jobs.values()):
            await asyncio.gather(*jobs)

    async def use(self, command="echo 1", umo=UMO, event=None):
        """像 AstrBot 的工具那样用沙盒。"""
        token = current_message_event.set(event)
        try:
            booter = await host.get_booter(self.context, umo)
            return await booter.shell.exec(command)
        finally:
            current_message_event.reset(token)

    async def later(self, seconds: float) -> None:
        """假装过了一段时间。"""
        for live in self.cua.live.values():
            live.item.active_at -= seconds
            live.ticked -= seconds
            live.used_at -= seconds
            live.saved_at -= seconds
            live.retry_at -= seconds
            live.admin_at -= seconds
        for space in self.cua.db.workspaces.values():
            space.active_at -= seconds
            space.metered_at -= seconds
        await self.tick()

    def space(self, umo=UMO):
        return self.cua.db.workspaces[umo]

    async def events(self, kind=None):
        rows, _ = await self.cua.db.events(None, False, 1)
        return [x["text"] for x in rows if kind in (None, x["kind"])]

    async def rich(self, balance=100 * MONEY, account=ACCOUNT) -> None:
        section = "chat_billing" if account[1].startswith("*") else "billing"
        await self.app.store.save_section("qq", "", section, {"mode": "按用量"})
        await self.app.ledger.set_wallet(account, balance, None, "")

    def balance(self, account=ACCOUNT) -> int:
        return self.app.ledger.wallet(account).balance


@pytest.fixture
async def machine(tmp_path, monkeypatch):
    item = Machine(tmp_path / "machine")
    module = ModuleType("cua")
    module.Sandbox = make_sdk(item)
    module.Image = SimpleNamespace(linux=lambda: "linux")
    monkeypatch.setitem(sys.modules, "cua", module)
    monkeypatch.setattr(
        drivers, "version_of", lambda name: {"cua": (0, 31, 28)}.get(name, (0, 10, 2))
    )

    # AstrBot 的技能同步和这里无关，只留一条命令证明它照常执行
    async def skills(booter):
        await booter.shell.exec("echo skills")

    monkeypatch.setattr(host, "_sync_skills_to_sandbox", skills)
    monkeypatch.setattr(service_module, "READY_SECONDS", 1)
    monkeypatch.setattr(service_module, "PROBES", (0, 0, 0))
    monkeypatch.setattr(service_module, "REJOIN_SECONDS", 1)
    yield item
    for umo in list(host.cua_idle_state):
        host._clear_cua_idle_state(umo)
    host.session_booter.clear()


@pytest.fixture
async def lab(tmp_path, machine):
    item = Lab(tmp_path / "data", machine)
    await item.start()
    yield item
    await item.plugin.terminate()


async def reopen(lab) -> Lab:
    """AstrBot 重启：进程里的状态全没了，数据和沙盒还在。"""
    for umo in list(host.cua_idle_state):
        host._clear_cua_idle_state(umo)
    host.session_booter.clear()
    fresh = Lab(lab.app.data_dir.parent, lab.machine)
    await fresh.start()
    await fresh.app.store.save_settings(lab.app.store.settings())
    await fresh.on()
    return fresh


# ---------- 开关和适配 ----------


async def test_off_by_default_and_restored(lab):
    create, idle = host.create_session_booter, host._get_cua_idle_timeout
    assert type(await host.get_booter(lab.context, UMO)) is official.CuaBooter
    assert not lab.cua.active
    host.session_booter.clear()
    await lab.on()
    assert lab.cua.active and host.create_session_booter is not create
    # 没有验证过的种类仍然走官方的
    other = {"shipyard_access_token": "x", "shipyard_endpoint": "http://x"}
    other = host.create_session_booter({"booter": "shipyard", **other}, UMO)
    assert type(other).__name__ == "ShipyardBooter"
    assert "没有验证过" in lab.cua.adapter.problems["shipyard"]
    await lab.use("write a.txt 1")
    assert isinstance(host.session_booter[UMO], official.CuaBooter)
    await lab.app.store.save_settings({"cua_enabled": False})
    await lab.tick()
    assert not lab.cua.active
    assert host.create_session_booter is create and host._get_cua_idle_timeout is idle
    # 还在用的沙盒还给 AstrBot，继续能用，并按官方的空闲时间回收
    left = host.session_booter[UMO]
    assert type(left) is official.CuaBooter and await left.available()
    assert UMO in host.cua_idle_state
    assert lab.space().files == 2


async def test_wrapped_by_someone_else(lab, monkeypatch):
    await lab.on()
    mine = host.create_session_booter
    monkeypatch.setattr(host, "create_session_booter", lambda *a: mine(*a))
    await lab.app.store.save_settings({"cua_enabled": False})
    await lab.tick()
    # 还原不了时，包装失效后原样转给官方的
    assert (
        type(host.create_session_booter({"booter": "cua"}, UMO)) is official.CuaBooter
    )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda m: m.setattr(drivers, "version_of", lambda n: (9, 9)), "没有验证过"),
        (
            lambda m: m.setattr(adapter, "_astrbot_version", lambda: "5.0.0"),
            "AstrBot 5",
        ),
        (lambda m: m.delattr(host, "_schedule_cua_idle_cleanup"), "缺少 _schedule"),
        (
            lambda m: m.setattr(host, "create_session_booter", lambda a, b: 1),
            "参数不同",
        ),
        (lambda m: m.delattr(official.CuaBooter, "_build_image"), "缺少 _build"),
        (lambda m: m.delattr(sys.modules["cua"].Sandbox, "suspend"), "suspend"),
        (lambda m: m.setitem(sys.modules, "cua", None), "pip install cua"),
    ],
)
async def test_unknown_versions_are_refused(lab, monkeypatch, change, expected):
    change(monkeypatch)
    before = host.create_session_booter
    await lab.on()
    assert not lab.cua.active and expected in lab.cua.problem
    assert host.create_session_booter is before
    with pytest.raises(CuaError, match="缺少|不同|没有"):
        await lab.cua.act(UMO, "start")


def test_real_sdk_signature():
    """假的 SDK 要和适配器要求的参数一致，否则上面的测试没有意义。"""
    sdk = make_sdk(None)
    for name, params in cua_driver.SDK_METHODS.items():
        assert set(params) <= set(inspect.signature(getattr(sdk, name)).parameters)


# ---------- 生命周期 ----------


async def test_create_reuse_recycle_and_restore(lab, machine):
    await lab.on(cua_cpu=1, cua_memory_mb=2048)
    await lab.use("write work/a.txt hello")
    await lab.use()
    assert len(machine.created) == 1 and "echo skills" in machine.commands
    name = machine.created[0]
    assert name.startswith("social-")
    assert machine.options[name] == {"cpu": 1, "memory_mb": 2048}
    await lab.later(301)
    assert lab.space().files == 2 and machine.running() == [name]
    await lab.use("write b.txt later")
    await lab.later(3601)
    # 空闲超时：先保存再删除，文件留着
    assert not machine.states and UMO not in host.session_booter
    assert not lab.cua.db.sandboxes and not lab.cua.live
    await lab.use()
    assert len(machine.created) == 2
    tree = machine.box().tree()
    assert tree["work/a.txt"] == b"hello" and tree["b.txt"] == b"later"
    assert any("空闲超时" in x for x in await lab.events("recycle"))


async def test_sessions_are_isolated(lab, machine):
    await lab.on()
    await asyncio.gather(
        lab.use("write mine.txt 1"), lab.use("write other.txt 2", OTHER_UMO)
    )
    assert len(machine.created) == 2
    assert "other.txt" not in machine.box().tree()
    assert "mine.txt" not in machine.box(OTHER_UMO).tree()
    await lab.later(3601)
    await lab.use(umo=OTHER_UMO)
    assert set(machine.box(OTHER_UMO).tree()) == {"other.txt", ".bashrc"}


async def test_concurrent_creation_of_one_session(lab, machine):
    await lab.on()
    machine.boot_delay = 0.05
    await asyncio.gather(*(lab.use(f"write {i}.txt {i}") for i in range(5)))
    assert len(machine.created) == 1 and len(machine.box().tree()) == 6


def umos(count):
    return [f"qq:GroupMessage:{300 + i}" for i in range(count)]


async def test_running_limit(lab, machine):
    """到上限时回收最久没用的空闲沙盒；都在使用时拒绝，已有的不受影响。"""
    assert lab.app.store.settings()["cua_max_running"] == 3
    await lab.on(cua_max_running=2)
    a, b, c = umos(3)
    await lab.use("write a.txt 1", a)
    await lab.use(umo=b)
    for _ in range(2):
        with pytest.raises(CuaError, match="上限（2 个）"):
            await lab.use(umo=c)
    assert len(await lab.events("create")) == 3, "拒绝的记录不能刷屏"
    await lab.use(umo=a)
    assert set(lab.cua.live) == {a, b} and len(machine.created) == 2
    await lab.later(301)
    await lab.use(umo=b)
    # a 空闲，让出名额；它的文件已经保存，下次还能恢复
    await lab.use(umo=c)
    assert set(lab.cua.live) == {b, c} == set(host.session_booter)
    assert "腾出名额" in (await lab.events("recycle"))[0]
    lab.cua.live[b].item.active_at -= 301
    await lab.use(umo=a)
    assert "a.txt" in machine.box(a).tree() and len(machine.running()) == 2


async def test_running_limit_when_created_together(lab, machine):
    await lab.on()
    machine.boot_delay = 0.05
    results = await asyncio.gather(
        *(lab.use(umo=x) for x in umos(6)), return_exceptions=True
    )
    assert sum(isinstance(x, CuaError) for x in results) == 3
    assert len(machine.created) == 3 and not lab.cua.admitted
    # 都空闲时，同时来的几个各回收一个，不会互相卡住
    await lab.later(301)
    async with asyncio.timeout(20):
        results = await asyncio.gather(
            *(lab.use(umo=f"qq:GroupMessage:{400 + i}") for i in range(3)),
            return_exceptions=True,
        )
    assert not [x for x in results if isinstance(x, Exception)]
    assert len(machine.running()) == 3
    # 创建失败要让出名额
    await lab.cua.act("qq:GroupMessage:400", "recycle")
    machine.boot_error = RuntimeError("镜像不存在")
    with pytest.raises(CuaError, match="镜像不存在"):
        await lab.use()
    machine.boot_error = None
    await lab.use()
    await lab.on(cua_max_running=0)
    await asyncio.gather(*(lab.use(umo=x) for x in umos(3)))
    assert len(machine.running()) == 6


async def test_running_limit_keeps_what_is_not_saved(lab, machine, monkeypatch):
    """保存失败的、正在用的不回收；已停止的占名额，也可以回收。"""
    await lab.on(cua_max_running=1)
    a, b = umos(2)
    await lab.use("write a.txt 1", a)
    await lab.later(301)
    lab.cua.live[a].inflight += 1
    with pytest.raises(CuaError, match="上限"):
        await lab.use(umo=b)
    lab.cua.live[a].inflight -= 1
    lab.cua.live[a].item.active_at -= 301

    async def broken(*_args, **_kw):
        raise CuaError("存储桶连不上")

    with monkeypatch.context() as patch:
        patch.setattr(lab.cua.store, "save", broken)
        with pytest.raises(CuaError, match="上限"):
            await lab.use(umo=b)
    assert "a.txt" in machine.box(a).tree()
    lab.cua.live[a].failures = 0
    await lab.cua.act(a, "stop")
    await lab.use(umo=b)
    assert set(lab.cua.live) == {b} and lab.space(a).files


async def test_creation_failure_leaves_nothing(lab, machine):
    await lab.on(cua_create_price=1)
    await lab.rich()
    machine.boot_error = RuntimeError("镜像不存在")
    with pytest.raises(CuaError, match="镜像不存在"):
        await lab.use()
    assert not machine.states and not lab.cua.db.sandboxes and not lab.cua.live
    assert lab.balance() == 100 * MONEY
    machine.boot_error = None
    await lab.use()
    assert lab.balance() == 99 * MONEY


async def test_restore_failure_does_not_start_empty(lab, machine, monkeypatch):
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.cua.act(UMO, "recycle")

    async def broken(*_args, **_kw):
        raise CuaError("存储桶连不上")

    with monkeypatch.context() as patch:
        patch.setattr(lab.cua.store, "restore", broken)
        with pytest.raises(CuaError, match="连不上"):
            await lab.use()
    # 不能给一个空的沙盒，否则接下来会把空的保存上去
    assert not machine.states and lab.space().files == 2
    await lab.use()
    assert "a.txt" in machine.box().tree()


async def test_failed_save_keeps_the_sandbox(lab, machine):
    await lab.on()
    await lab.use("write a.txt precious")
    machine.box().fail = "scan"
    await lab.later(3601)
    assert len(machine.running()) == 1 and UMO in lab.cua.live
    assert "没有响应" in lab.space().error
    assert len(await lab.events("save")) == 1
    # 一直失败就一直留着，每次等得更久
    first = lab.cua.live[UMO].retry_at - time.time()
    await lab.later(first + 10)
    assert machine.running() and lab.cua.live[UMO].retry_at - time.time() > first
    # 管理员要回收也不行，只有明确放弃时才删除
    with pytest.raises(CuaError, match="保存失败"):
        await lab.cua.act(UMO, "recycle")
    assert machine.running()
    machine.box().fail = ""
    await lab.later(4000)
    assert not machine.states and lab.space().files == 2 and not lab.space().error


async def test_unresponsive_sandbox_is_not_replaced(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    name = machine.created[0]
    machine.dead.add(name)
    with pytest.raises(CuaError, match="没有响应"):
        await lab.use()
    assert host.session_booter[UMO].sandbox_name == name and name in machine.states
    machine.dead.clear()
    assert (await lab.use("echo back"))["stdout"] == "back\n"


@pytest.mark.parametrize("used", [True, False])
@pytest.mark.parametrize("state", ["running", "stopped"])
async def test_container_restarted_outside(lab, machine, used, state):
    """容器重新启动过：旧的连接失效了，重新连一次；没有人用时后台也能保存。"""
    await lab.on()
    await lab.use("write a.txt 1")
    name = machine.created[0]
    machine.old.add(host.session_booter[UMO]._runtime.sandbox)
    machine.states[name] = state
    if used:
        assert (await lab.use("echo back"))["stdout"] == "back\n"
    else:
        await lab.later(301)
    assert machine.created == [name] and lab.cua.live[UMO].item.name == name
    if not used:
        assert not await lab.events("save") or lab.space().files
        assert lab.space().files == 2 and not lab.space().error


async def test_sandbox_deleted_outside(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.later(301)
    await lab.use("write b.txt unsaved")
    del machine.states[machine.created[0]]
    await lab.use()
    assert len(machine.created) == 2
    assert set(machine.box().tree()) == {".bashrc", "a.txt"}
    assert any("改动已丢失" in x for x in await lab.events("lost"))
    # 后台保存时发现没了也一样
    del machine.states[machine.created[1]]
    await lab.later(301)
    assert UMO not in lab.cua.live and UMO not in host.session_booter


async def test_lost_sandbox_is_not_counted(lab, machine):
    """没了的沙盒不能继续占名额、计时，也不能把记录写回去。"""
    await lab.on(cua_max_running=1)
    await lab.use()
    del machine.states[machine.created[0]]
    machine.boot_error = RuntimeError("镜像不存在")
    with pytest.raises(CuaError, match="镜像不存在"):
        await lab.use()
    assert UMO not in lab.cua.live and UMO not in lab.cua.db.sandboxes
    await lab.tick()
    assert UMO not in lab.cua.db.sandboxes
    machine.boot_error = None
    await lab.use(umo=OTHER_UMO)
    assert set(lab.cua.live) == {OTHER_UMO}


async def test_failed_restore_is_not_remembered(lab, machine):
    """恢复时没有创建成，下一次普通的创建仍然要检查文件是否完整。"""
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.cua.act(UMO, "recycle")
    machine.boot_error = RuntimeError("镜像不存在")
    with pytest.raises(CuaError):
        await lab.cua.act(UMO, "restore")
    assert UMO not in lab.cua.lenient


async def test_container_stopped_outside(lab, machine):
    """Docker 重启后容器是停着的：恢复运行，不换新的。"""
    await lab.on()
    await lab.use("write a.txt unsaved")
    machine.states[machine.created[0]] = "stopped"
    await lab.use()
    assert len(machine.created) == 1 and "a.txt" in machine.box().tree()
    # 停止期间被删掉：从已保存的文件重新开始
    await lab.cua.act(UMO, "stop")
    del machine.states[machine.created[0]]
    await lab.use()
    assert len(machine.created) == 2 and "a.txt" in machine.box().tree()
    assert machine.known == {machine.created[1]}


async def test_cua_runtime_files_are_never_saved(lab, machine):
    await lab.on(cua_exclude=[])
    await lab.use("write .cua/spacesd/machine-seal.key 1")
    await lab.use("write __pycache__/a.pyc 1")
    await lab.cua.act(UMO, "save")
    files = await lab.cua.db.files(UMO)
    assert "__pycache__/a.pyc" in files and not any(".cua" in x for x in files)


async def test_restart_reconnects(lab, machine):
    await lab.on()
    await lab.use("write a.txt unsaved")
    fresh = await reopen(lab)
    try:
        assert list(fresh.cua.live) == [UMO] and len(machine.created) == 1
        await fresh.use("write b.txt 2")
        assert len(machine.created) == 1
        await fresh.later(3601)
        assert not machine.states and fresh.space().files == 3
    finally:
        await fresh.plugin.terminate()


async def test_use_right_after_restart(lab, machine):
    """后台还没接上时就有人用：接上原来的，不再创建一个。"""
    await lab.on()
    await lab.use("write a.txt unsaved")
    host.session_booter.clear()
    lab.cua.live.clear()
    await lab.use()
    assert len(machine.created) == 1 and "a.txt" in machine.box().tree()


async def test_official_handle_cannot_delete_it(lab, machine):
    """官方的临时沙盒是异步生成器：被回收、AstrBot 退出时都会删除沙盒。"""
    boot = official.CuaBooter.boot
    handles = []

    async def keep(self, session_id):
        await boot(self, session_id)
        handles.append(self._runtime.sandbox_cm.gen)

    official.CuaBooter.boot = keep
    try:
        await lab.on()
        await lab.use("write a.txt unsaved")
    finally:
        official.CuaBooter.boot = boot
    await handles[0].aclose()
    assert machine.running() and (await lab.use())["success"]


async def test_leftovers_are_removed_when_disabled(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.app.store.save_settings({"cua_enabled": False})
    await lab.tick()
    await lab.tick()
    assert machine.running(), "AstrBot 还在用"
    # AstrBot 重启后没有人再管它
    host._clear_cua_idle_state(UMO)
    host.session_booter.clear()
    lab.space().error = "没能保存"
    lab.cua._sweep_at = 0
    await lab.tick()
    assert machine.running()
    lab.space().error, lab.cua._sweep_at = "", 0
    await lab.tick()
    assert not machine.states and not lab.cua.db.sandboxes and lab.space().files == 2


async def test_restart_with_unreachable_sandbox(lab, machine):
    await lab.on()
    await lab.use("write a.txt unsaved")
    name = machine.created[0]
    machine.dead.add(name)
    fresh = await reopen(lab)
    try:
        with pytest.raises(CuaError, match="重建"):
            await fresh.use()
        assert name in machine.states and len(machine.created) == 1
        machine.dead.clear()
        await fresh.use()
        assert "a.txt" in machine.box().tree()
    finally:
        await fresh.plugin.terminate()


async def test_crash_while_creating_is_cleaned(lab, machine):
    await lab.on()
    item = service_module.Sandbox("social-half", UMO, options.CREATING)
    await lab.cua.db.save_sandbox(item)
    machine.states["social-half"] = "running"
    machine.known.add("social-half")
    await lab.tick()
    assert not machine.states and not lab.cua.db.sandboxes


async def test_plugin_reload(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.plugin.terminate()
    # 停用后还给官方，文件已经保存
    assert type(host.session_booter[UMO]) is official.CuaBooter
    fresh = Lab(lab.app.data_dir.parent, machine)
    await fresh.start()
    try:
        await fresh.app.store.save_settings({"cua_enabled": True})
        await fresh.on()
        assert len(machine.created) == 1 and UMO in fresh.cua.live
        assert UMO not in host.cua_idle_state and fresh.space().files == 2
        await fresh.use("write b.txt 2")
        assert (await fresh.cua.act(UMO, "recycle")) == "已保存并回收"
        assert fresh.space().files == 3 and not machine.states
    finally:
        await fresh.plugin.terminate()
        await lab.app.store.open()
        await lab.app.ledger.open()


async def test_official_sandbox_in_use_is_taken_over(lab, machine):
    await lab.on()
    await lab.use("write old.txt 旧")
    await lab.use("write same.txt 旧")
    await lab.cua.act(UMO, "recycle")
    await lab.app.store.save_settings({"cua_enabled": False})
    await lab.tick()
    booter = await host.get_booter(lab.context, UMO)
    await booter.shell.exec("write same.txt 新")
    await lab.on()
    assert UMO in lab.cua.live
    tree = machine.box().tree()
    assert (tree["old.txt"], tree["same.txt"]) == ("旧".encode(), "新".encode())
    # 对象还是原来那个，AstrBot 正在用的不受影响
    assert host.session_booter[UMO] is booter and hasattr(booter, "service")


async def test_delete_failure_is_retried(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    machine.stuck_delete = True
    await lab.later(3601)
    assert machine.states and not lab.cua.live and lab.space().files == 2
    machine.stuck_delete = False
    await lab.tick()
    assert not machine.states and not lab.cua.db.sandboxes


async def test_busy_sandbox_is_not_recycled(lab, machine):
    await lab.on()
    await lab.use()
    booter = host.session_booter[UMO]
    task = asyncio.create_task(booter.shell.exec("sleep 0.3"))
    await asyncio.sleep(0.05)
    lab.cua.live[UMO].item.active_at -= 9999
    await lab.tick()
    assert machine.running()
    with pytest.raises(CuaError, match="正在执行"):
        await lab.cua.act(UMO, "recycle")
    await task


async def test_no_writes_after_the_final_scan(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    booter, said = host.session_booter[UMO], []

    def late(step):
        if step == "scan":
            loop.call_soon_threadsafe(lambda: jobs.append(loop.create_task(write())))

    async def write():
        try:
            await booter.shell.exec("write late.txt 1")
        except CuaError as exc:
            said.append(str(exc))

    loop, jobs = asyncio.get_running_loop(), []
    machine.box().hook = late
    await lab.cua.act(UMO, "recycle")
    await asyncio.gather(*jobs)
    assert said and "正在保存并回收" in said[0]
    # 保存失败后又能继续用
    await lab.use("write b.txt 1")
    machine.box().fail = "scan"
    with pytest.raises(CuaError, match="保存失败"):
        await lab.cua.act(UMO, "recycle")
    await lab.use("write c.txt 1")


async def test_used_again_while_waiting_to_recycle(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    live = lab.cua.live[UMO]
    live.item.active_at -= 9999
    async with lab.cua.adapter.lock(UMO):
        await lab.cua.tick()
        await asyncio.sleep(0.05)
        live.item.active_at = int(time.time())
    await lab.jobs()
    assert machine.running() and UMO in lab.cua.live


# ---------- 容量 ----------


async def test_over_quota_is_held_then_released(lab, machine):
    await lab.on()
    await lab.app.store.save_section("qq", GROUP, "cua", {"quota": 0.01})
    await lab.use("write small.txt 1")
    machine.box().write("big.bin", os.urandom(11 * options.MIB))
    await lab.later(301)
    assert lab.space().over
    result = await lab.use()
    assert "超出容量" in result["stderr"]
    booter = host.session_booter[UMO]
    with pytest.raises(CuaDenied, match="超出容量"):
        await booter.fs.write_file("x.txt", "1")
    with pytest.raises(CuaDenied, match="超出容量"):
        await booter.upload_file(__file__, "x.py")
    await lab.later(3601)
    assert machine.running(), "先保留，不能直接丢掉没保存的文件"
    await lab.later(3600)
    assert machine.running()
    lab.cua.live[UMO].item.held_at -= 25 * 3600
    await lab.later(3601)
    assert not machine.states
    await lab.use()
    assert set(machine.box().tree()) == {".bashrc", "small.txt"}
    # 大文件已经不在了，新沙盒马上可以写
    assert not lab.space().over
    await host.session_booter[UMO].fs.write_file("x.txt", "1")


async def test_expired_files_are_deleted(lab):
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.use("write a.txt 1", OTHER_UMO)
    await lab.cua.db.save_override(OTHER_UMO, {"forever": True})
    await lab.later(3601)
    lab.cua._hourly = 0
    await lab.later(6 * 86400)
    assert set(lab.cua.db.workspaces) == {UMO, OTHER_UMO}
    lab.cua._hourly = 0
    await lab.later(2 * 86400)
    assert set(lab.cua.db.workspaces) == {OTHER_UMO}
    assert not await lab.cua.db.files(UMO) and await lab.cua.db.files(OTHER_UMO)
    assert any("7 天没有使用" in x for x in await lab.events("expire"))


# ---------- 权限 ----------


class Tools(ToolSet):
    def __init__(self) -> None:
        blank = {"type": "object", "properties": {}}
        names = (*options.TOOLS, "web_search")
        super().__init__(
            [FunctionTool(name=x, parameters=blank, description="说明") for x in names]
        )

    @property
    def names(self) -> set[str]:
        return {x.name for x in self.tools}


async def test_model_is_told_how_long_files_are_kept(lab):
    shared = Tools()

    def told(umo=UMO):
        tools = Tools()
        tools.tools = list(shared.tools)
        lab.cua.filter_tools(umo, tools)
        lab.cua.filter_tools(umo, tools)
        changed = [x for x in tools.tools if x.description != "说明"]
        assert len(tools.tools) == len(shared.tools)
        assert all(x.name == "astrbot_execute_shell" for x in changed)
        return changed[0].description if changed else ""

    assert not told()
    await lab.on()
    assert told().count("连续 7 天") == 1
    # 各个会话按自己的设置
    await lab.app.store.save_section("qq", GROUP, "cua", {"keep_days": 30})
    assert "连续 30 天" in told() and "连续 7 天" in told(CHAT_UMO)
    await lab.app.store.save_section("qq", GROUP, "cua", {"forever": True})
    assert not told()
    # 几个会话共用的工具对象没有被改
    assert all(x.description == "说明" for x in shared.tools)
    # 没有使用沙盒的不写
    lab.settings["provider_settings"]["computer_use_runtime"] = "local"
    assert not told(CHAT_UMO)


async def test_permission_levels(lab, machine):
    await lab.on()
    store = lab.app.store
    await store.save_section("qq", "", "cua", {"enabled": False})
    with pytest.raises(CuaDenied, match="没有开放"):
        await lab.use()
    tools = Tools()
    lab.cua.filter_tools(UMO, tools)
    assert tools.names == {"web_search"}
    # 私聊的设置和群分开
    await lab.use(umo=CHAT_UMO)
    # 单独打开这个群，再单独关掉其中一个会话
    await store.save_section("qq", GROUP, "cua", {"enabled": True})
    tools = Tools()
    lab.cua.filter_tools(UMO, tools)
    assert len(tools.names) == len(options.TOOLS) + 1
    await lab.use()
    with pytest.raises(CuaDenied):
        await lab.use(umo=OTHER_UMO)
    booter = host.session_booter[UMO]
    await lab.cua.db.save_override(UMO, {"enabled": False})
    ran = machine.commands.count("echo 1")
    # 已经拿到沙盒对象的，下一次操作同样被拦下
    for call in (
        lambda: booter.shell.exec("echo 1"),
        lambda: booter.python.exec("1"),
        lambda: booter.fs.read_file("a"),
        lambda: booter.gui.screenshot(),
        lambda: booter.download_file("a", "b"),
        lambda: lab.use(),
    ):
        with pytest.raises(CuaDenied):
            await call()
    assert machine.commands.count("echo 1") == ran
    await lab.tick()
    assert UMO not in lab.cua.live and lab.space().files == 1


async def test_local_runtime_tools_are_not_touched(lab):
    await lab.on()
    await lab.app.store.save_section("qq", "", "cua", {"enabled": False})
    lab.settings["provider_settings"]["computer_use_runtime"] = "local"
    tools = Tools()
    lab.cua.filter_tools(UMO, tools)
    assert options.TOOLS[0] in tools.names


async def test_blocked_sessions(lab):
    await lab.on()
    await lab.app.store.block("qq", "*use_group", GROUP)
    await lab.app.store.block("qq", "*use_user", MEMBER)
    for umo in (UMO, CHAT_UMO):
        with pytest.raises(CuaDenied, match="不能使用机器人"):
            await lab.use(umo=umo)


async def event(lab, uid, text="你好", group=GROUP):
    lab._mid += 1
    item = await lab.event(lab._payload(uid, [text], group, lab._mid))
    await lab.dispatch(item)
    return item


async def test_balance_gate_and_admin(lab, machine):
    await lab.on(cua_run_price=1)
    await lab.rich(0)
    asker = await event(lab, MEMBER, "/你好")
    with pytest.raises(CuaDenied, match="余额不足"):
        await lab.use(event=asker)
    assert not machine.created
    # 管理员在用时放行；别处的消息冒充不了
    boss = await event(lab, SUPER, "/你好")
    await lab.use("write a.txt 1", event=boss)
    with pytest.raises(CuaDenied):
        await lab.use(event=asker)
    with pytest.raises(CuaDenied):
        await lab.use(umo=OTHER_UMO, event=boss)
    await lab.tick()
    assert machine.running()
    await lab.later(service_module.ADMIN_SECONDS + 1)
    assert not machine.states and lab.space().files == 2
    # 充值后继续
    await lab.app.ledger.set_wallet(ACCOUNT, MONEY, None, "")
    await lab.use(event=asker)
    assert "a.txt" in machine.box().tree()


async def test_free_when_nothing_is_priced(lab):
    await lab.on()
    await lab.rich(0)
    await lab.use()
    await lab.app.store.save_section(
        "qq", "", "billing", {"mode": "按天", "day_price": 1}
    )
    with pytest.raises(CuaDenied, match="到期"):
        await lab.use()


# ---------- 收费 ----------


async def test_run_and_create_prices(lab, machine):
    await lab.on(cua_run_price=0.1, cua_create_price=0.5)
    await lab.rich()
    await lab.use()
    assert lab.balance() == 99_500_000
    live = lab.cua.live[UMO]

    async def run(seconds):
        live.ticked = time.time() - seconds
        await lab.tick()

    await run(30)
    # 不足一分钟按一分钟
    assert lab.balance() == 99_400_000
    await run(20)
    assert lab.balance() == 99_400_000
    await run(20)
    assert lab.balance() == 99_300_000
    await lab.app.store.save_section("qq", "", "billing", {"mode": "按用量", "rate": 2})
    await run(59)
    assert lab.balance() == 99_100_000
    spent = await lab.app.ledger.spent("umo", UMO, "2000-01-01")
    assert spent["run"][1] == 400_000 and spent["create"] == [1, 500_000]
    # 停止和空闲后不再计时
    await lab.cua.act(UMO, "stop")
    before = lab.balance()
    await run(60)
    assert lab.balance() == before
    # 汇总进会话的用量，但不算调用模型
    today, _ = lab.app.ledger.totals(ACCOUNT, lab.cua.billing._today())
    assert today == [0, 0, 900_000]


async def test_prices_only_apply_to_usage_mode(lab, tmp_path):
    """按天和免费的会话不收沙盒费用；改成按用量后才开始收，之前的不补收。"""
    await lab.on(
        cua_run_price=1,
        cua_create_price=1,
        cua_store_price=1440 * 1024,
        cua_upload_price=1024,
        cua_download_price=1024,
    )
    await lab.rich()
    path = tmp_path / "a.bin"
    path.write_bytes(os.urandom(options.MIB))

    async def everything():
        await lab.use()
        booter = host.session_booter[UMO]
        await booter.upload_file(str(path), "a.bin")
        await booter.download_file("a.bin", str(tmp_path / "b.bin"))
        lab.cua.live[UMO].ticked -= 20
        await lab.cua.act(UMO, "recycle")
        await lab.later(601)
        await lab.later(601)
        spent = await lab.app.ledger.spent("umo", UMO, "2000-01-01")
        assert set(spent) == {"run", "create", "store", "upload", "download"}
        return sum(cost for _, cost in spent.values())

    for mode in ("免费", "按天"):
        await lab.app.store.save_section(
            "qq", "", "billing", {"mode": mode, "day_price": 5}
        )
        until = int(time.time()) + 86400 if mode == "按天" else None
        await lab.app.ledger.set_wallet(ACCOUNT, 100 * MONEY, until, "")
        assert await everything() == 0
        assert lab.balance() == 100 * MONEY
    await lab.app.ledger.set_wallet(ACCOUNT, 100 * MONEY, 0, "")
    await lab.app.store.save_section("qq", "", "billing", {"mode": "按用量"})
    assert 5 * MONEY <= await everything() < 100 * MONEY


async def test_price_words(lab):
    """群友看到的沙盒价格：乘好倍率，不收费的项和用不了沙盒的会话不显示。"""
    outline = lab.cua.billing.outline
    await lab.on()
    assert outline(UMO, ACCOUNT, 1) == ""
    await lab.on(cua_run_price=0.01, cua_store_price=0.3)
    assert outline(UMO, ACCOUNT, 2) == "运行 0.02 元/分钟，文件存储 0.6 元/GiB·天"
    await lab.app.store.save_section("qq", "", "cua", {"enabled": False})
    assert outline(UMO, ACCOUNT, 2) == ""


async def test_idle_time(lab):
    """默认只收使用中的时间；开启后收整个运行期间的。"""
    await lab.on(cua_run_price=1)
    await lab.rich()
    await lab.use()
    live, now = lab.cua.live[UMO], time.time()

    async def idle(seconds):
        live.ticked = live.used_at = now - seconds
        live.item.active_at = int(now - seconds)
        live.item.seconds = 0
        await lab.tick()
        return round(live.item.seconds)

    assert await idle(20) == 20
    # 只执行一条命令，不会算成 2 分钟
    assert await idle(50) == service_module.IDLE_SECONDS == 30
    assert lab.balance() == 99 * MONEY
    await lab.tick()
    assert round(live.item.seconds) == 30
    # 空闲之后又用到：中间的不算
    live.ticked = live.used_at = time.time() - 50
    await lab.use()
    assert round(live.item.seconds) == 60
    # 执行时间很长的命令，全程都算
    live.item.seconds, live.inflight = 0, 1
    live.used_at = time.time() - 1000
    live.ticked = time.time() - 15
    await lab.tick()
    live.inflight = 0
    assert round(live.item.seconds) == 15
    await lab.app.store.save_settings({"cua_idle_charge": True})
    assert await idle(50) == 50


async def test_free_accounts_are_not_charged_later(lab):
    await lab.on(cua_run_price=0.1)
    await lab.use()
    lab.cua.live[UMO].ticked -= 30
    await lab.tick()
    # 免费的会话只记用量；之后开启收费不会补收
    assert (await lab.app.ledger.spent("umo", UMO, "2000-01-01"))["run"] == [60, 0]
    await lab.rich()
    lab.cua.live[UMO].ticked -= 20
    await lab.tick()
    assert lab.balance() == 100 * MONEY
    lab.cua.live[UMO].item.seconds = 3601
    await lab.tick()
    # 之前的 1 分钟不收，只收后面的 60 分钟
    assert lab.balance() == 94 * MONEY


async def test_traffic_price(lab, tmp_path):
    await lab.on(cua_upload_price=1024, cua_download_price=2048)
    await lab.rich()
    path = tmp_path / "in.bin"
    path.write_bytes(os.urandom(options.MIB + 1))
    await lab.use()
    booter = host.session_booter[UMO]
    await booter.upload_file(str(path), "in.bin")
    # 1 MiB 多一点按 2 MiB 收，每 MiB 1
    assert lab.balance() == 98 * MONEY
    await booter.download_file("in.bin", str(tmp_path / "out.bin"))
    assert (tmp_path / "out.bin").read_bytes() == path.read_bytes()
    assert lab.balance() == 94 * MONEY
    # 没传成功的不收
    with pytest.raises(FileNotFoundError):
        await booter.download_file("none", str(tmp_path / "none"))
    assert (await booter.upload_file(str(tmp_path / "none"), "x"))["success"] is False
    assert lab.balance() == 94 * MONEY


async def test_store_price_and_empty_balance(lab):
    await lab.on(cua_store_price=1440, cua_store_raw=True)
    await lab.rich(3 * MONEY)
    await lab.use()
    lab.cua.live[UMO].booter.channel  # noqa: B018
    lab.machine.box().write("a.bin", os.urandom(1024 * options.MIB // 1024))
    await lab.cua.act(UMO, "recycle")
    space = lab.space()
    space.logical = 1024 * options.MIB
    await lab.later(601)
    before = lab.balance()
    await lab.later(601)
    # 1 GiB 存 10 分钟：1440 / 144 = 10，但余额只有 3，扣到 0 为止，文件不删
    assert before == 0 or lab.balance() == 0
    assert lab.balance() == 0 and await lab.cua.db.files(UMO)
    await lab.app.ledger.set_wallet(ACCOUNT, 50 * MONEY, None, "")
    await lab.later(601)
    assert 39 * MONEY < lab.balance() < 41 * MONEY
    # 停用很久之后不补收
    space.metered_at -= 5 * 86400
    now = lab.balance()
    await lab.tick()
    assert lab.balance() == now


async def test_settling_twice_charges_once(lab):
    await lab.on(cua_run_price=1, cua_create_price=1)
    await lab.rich()
    await lab.use()
    lab.cua.live[UMO].ticked -= 50
    await lab.tick()
    paid = lab.balance()
    for _ in range(3):
        await lab.cua.billing.settle()
    await asyncio.gather(
        *(lab.cua.billing.ran(lab.cua.live[UMO].item) for _ in range(5))
    )
    assert lab.balance() == paid
    # 用量记下了、还没扣就退出：重启后补上，只补一次
    lab.cua.live[UMO].item.seconds += 60
    await lab.cua.db.save_sandbox(lab.cua.live[UMO].item)
    fresh = await reopen(lab)
    try:
        assert fresh.balance() == paid - MONEY
        await fresh.cua.billing.settle()
        assert fresh.balance() == paid - MONEY
    finally:
        await fresh.plugin.terminate()


async def test_group_sessions_share_one_wallet(lab):
    """开了会话隔离的群：每人一个沙盒，花同一个群的钱。"""
    await lab.on(cua_create_price=1)
    await lab.rich()
    await event(lab, MEMBER)
    for uid in ("2", "3"):
        await lab.use(f"write {uid}.txt 1", f"qq:GroupMessage:{uid}_{GROUP}")
    assert len(lab.machine.created) == 2 and lab.balance() == 98 * MONEY
    # 私聊用个人的
    chat = ("qq", f"*chat:{MEMBER}")
    await lab.rich(5 * MONEY, chat)
    await lab.use(umo=CHAT_UMO)
    assert lab.balance(chat) == 4 * MONEY and lab.balance() == 98 * MONEY


async def test_refund(lab):
    await lab.on(cua_create_price=2)
    await lab.rich()
    await lab.use()
    rows, total = await lab.app.ledger.items(ACCOUNT, "", 1)
    assert total == 1 and rows[0]["amount"] == 2 * MONEY
    key = rows[0]["key"]
    await lab.app.ledger.refund(key, MONEY, "误扣")
    assert lab.balance() == 99 * MONEY
    config_error = ledger_module.ConfigError
    for amount in (0, -1, MONEY + 1):
        with pytest.raises(config_error):
            await lab.app.ledger.refund(key, amount, "")
    with pytest.raises(config_error):
        await lab.app.ledger.refund("none", 1, "")
    log, _ = await lab.app.ledger.log(ACCOUNT, "", 1)
    assert log[0]["kind"] == "refund" and "沙盒退款" in lab.app.billing.log_line(log[0])


async def test_parallel_charges_never_lose_money(lab):
    await lab.on(cua_upload_price=1024)
    await lab.rich()
    await asyncio.gather(
        *(lab.cua.traffic(UMO, uploaded=options.MIB) for _ in range(20))
    )
    assert lab.balance() == 80 * MONEY


# ---------- 页面上的操作 ----------


async def test_actions(lab, machine):
    await lab.on()
    act = lab.cua.act
    assert await act(UMO, "start") == "已启动"
    with pytest.raises(CuaError, match="已经在运行"):
        await act(UMO, "start")
    await lab.use("write a.txt 1")
    assert await act(UMO, "save") == "已保存"
    assert await act(UMO, "stop") == "已停止"
    assert list(machine.states.values()) == ["suspended"]
    with pytest.raises(CuaError, match="已停止"):
        await act(UMO, "save")
    # 有人用时自动恢复运行
    await lab.use("write b.txt 2")
    assert len(machine.created) == 1
    await act(UMO, "stop")
    assert await act(UMO, "start") == "已启动"
    await act(UMO, "stop")
    await lab.later(3601)
    assert not machine.states and lab.space().files == 3
    await act(UMO, "start")
    assert await act(UMO, "restart") == "已重启" and len(machine.created) == 3
    # 重建不保存；恢复把已保存的写回来
    await lab.use("write c.txt 3")
    assert await act(UMO, "rebuild") == "已重建"
    assert "c.txt" not in machine.box().tree()
    (machine.box().home / "a.txt").unlink()
    assert await act(UMO, "restore") == "已恢复"
    assert "a.txt" in machine.box().tree()
    assert await act(UMO, "recycle") == "已保存并回收"
    for action in ("stop", "save", "recycle", "restart"):
        with pytest.raises(CuaError, match="没有运行"):
            await act(UMO, action)
    await act(UMO, "start")
    assert await act(UMO, "clear") == "已清空"
    assert not machine.states and lab.space().files == 0
    assert await act(UMO, "delete") == "已删除" and UMO not in lab.cua.db.workspaces


async def test_paused_sandbox_after_restart(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.cua.act(UMO, "stop")
    fresh = await reopen(lab)
    try:
        assert list(machine.states.values()) == ["suspended"] and fresh.cua.live
        await fresh.use()
        assert machine.running() and len(machine.created) == 1
    finally:
        await fresh.plugin.terminate()


async def test_rebuild_an_unreachable_sandbox(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.cua.act(UMO, "save")
    machine.dead.add(machine.created[0])
    assert await lab.cua.act(UMO, "rebuild") == "已重建"
    assert len(machine.states) == 1 and "a.txt" in machine.box().tree()


async def test_upload_and_download(lab, machine, tmp_path):
    await lab.on()
    source, target = tmp_path / "in", tmp_path / "out"
    source.write_text("内容", "utf-8")
    await lab.cua.upload(UMO, "docs/a.txt", source)
    await lab.use()
    assert machine.box().tree()["docs/a.txt"] == "内容".encode()
    await lab.cua.upload(UMO, "docs/b b.txt", source)
    assert "docs/b b.txt" in machine.box().tree() and lab.space().files == 3
    assert await lab.cua.download(UMO, "docs/b b.txt", target) == "b b.txt"
    assert target.read_text("utf-8") == "内容"
    for path in ("../x", "/etc/passwd", ""):
        with pytest.raises(CuaError):
            await lab.cua.upload(UMO, path, source)
    await lab.app.store.save_section("qq", GROUP, "cua", {"quota": 0.01})
    source.write_bytes(os.urandom(11 * options.MIB))
    with pytest.raises(CuaError, match="放不下"):
        await lab.cua.upload(UMO, "big", source)


async def test_builtin_sandbox_command(lab, machine):
    await lab.on()
    assert await host.reset_session_sandbox(lab.context, UMO) == (False, None)
    await lab.use("write a.txt 1")
    await lab.cua.act(UMO, "save")
    status = await host.session_booter[UMO].get_workspace_status(UMO)
    assert (
        status["sandbox_id"] == machine.created[0]
        and "2 个文件" in status["workspace_id"]
    )
    had, workspace = await host.reset_session_sandbox(lab.context, UMO)
    assert had and "2 个文件" in workspace
    assert not machine.states and lab.space().files == 0
    await lab.use()
    assert set(machine.box().tree()) == {".bashrc"}


async def test_forget_group(lab, machine):
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.use("write a.txt 1", OTHER_UMO)
    await lab.cua.forget(ACCOUNT)
    assert list(lab.cua.db.workspaces) == [OTHER_UMO] and len(machine.states) == 1


async def test_wrong_runtime_is_explained(lab):
    await lab.on()
    lab.settings["provider_settings"]["sandbox"]["booter"] = "boxlite"
    with pytest.raises(CuaError, match="boxlite，沙盒管理不支持"):
        await lab.cua.act(UMO, "start")
    lab.settings["provider_settings"]["computer_use_runtime"] = "none"
    with pytest.raises(CuaError, match="没有使用沙盒"):
        await lab.cua.act(UMO, "start")
