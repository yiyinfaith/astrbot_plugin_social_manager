"""Windows、macOS 和 Android 沙盒：文件规则、没有 python3 时的保存、换系统、模拟器的管理。

真实的沙盒在 test_cua_systems_live 里试。
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot.core.astr_agent_runtime.computer import computer_client as host
from astrbot.core.astr_agent_runtime.computer import file_read_utils
from conftest import PACKAGE
from test_cua_service import UMO, lab, machine, official, reopen  # noqa: F401
from test_cua_storage import CHUNK, HostChannel, bench  # noqa: F401

systems = importlib.import_module(f"{PACKAGE}.core.cua.systems")
plain = importlib.import_module(f"{PACKAGE}.core.cua.plain")
channels = importlib.import_module(f"{PACKAGE}.core.cua.drivers.channel")
readers = importlib.import_module(f"{PACKAGE}.core.cua.drivers.plain")
android = importlib.import_module(f"{PACKAGE}.core.cua.drivers.android")
cua_driver = importlib.import_module(f"{PACKAGE}.core.cua.drivers.cua")
service = importlib.import_module(f"{PACKAGE}.core.cua.service")
options = importlib.import_module(f"{PACKAGE}.core.cua.options")
CuaError = options.CuaError
SPACE = "qq:GroupMessage:100"

posix = pytest.mark.skipif(os.name == "nt", reason="要用 find、stat 和 tar")


# ---------- 文件名规则 ----------


def test_refused_names():
    def rows(*names):
        return [SimpleNamespace(path=x, kind="f") for x in names]

    names = "a.txt", "A.txt", "a:b", "nul", "con.txt", "dot.", "目录", "x/y"
    bad = systems.WINDOWS.refused(rows(*names))
    assert bad == {"a.txt", "a:b", "nul", "con.txt", "dot."}
    assert systems.LINUX.refused(rows(*names)) == set()
    # macOS 只是不分大小写
    assert systems.MACOS.refused(rows(*names)) == {"a.txt"}
    link = SimpleNamespace(path="l", kind="l")
    assert systems.ANDROID.refused([link]) == {"l"}
    # 目录放不进去，里面的也放不进去
    inside = [SimpleNamespace(path="a?", kind="d"), *rows("a?/b")]
    assert systems.ANDROID.refused(inside) == {"a?", "a?/b"}


def test_system_names():
    assert systems.system_of("Darwin") is systems.MACOS
    assert systems.system_of("") is systems.LINUX
    assert systems.system_of("beos") is None
    assert channels.quoted("it's") == "'it''s'"


# ---------- 没有 python3 的沙盒 ----------


class Phone(HostChannel):
    """用本机的 find、stat 和 tar 代替 Android 里的。"""

    system = replace(systems.ANDROID, excludes=["/Android", ".thumbnails"])
    everything = True

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.root = str(self.home)
        self.temp = str(self.box / "tmp")

    def guest(self, temp):
        return plain.PlainGuest(self, temp)

    async def install(self, folder): ...

    def _map(self, remote):
        return Path(remote)

    def _run(self, command):
        if self.hook:
            self.hook(command)
        done = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
        if done.returncode:
            raise CuaError(done.stderr)
        return done.stdout


@posix
async def test_phone_files(bench):  # noqa: F811
    phone = Phone(bench.root / "a")
    big = os.urandom(CHUNK * 9 + 5)
    phone.write("下载/a b.txt", "1")
    phone.write("big.bin", big)
    phone.write("empty", "")
    phone.write("Android/data/x", "系统的")
    phone.write("DCIM/.thumbnails/x", "缩略图")
    (phone.home / "空").mkdir()
    os.utime(phone.home / "big.bin", (10**9, 10**9))
    result = await bench.save(phone)
    assert not result.skipped and result.received == len(big) + 1
    files = set(await bench.db.files(SPACE))
    assert files == {"下载", "下载/a b.txt", "big.bin", "empty", "DCIM", "空"}
    # 没有改动时什么都不传
    phone.uploaded = 0
    assert (await bench.save(phone)).received == 0

    fresh = Phone(bench.root / "b")
    fresh.write("下载", "这里应该是目录")
    (fresh.home / "empty").mkdir()
    assert await bench.store.restore(bench.space(), fresh) == []
    assert (fresh.home / "big.bin").read_bytes() == big
    assert (fresh.home / "big.bin").stat().st_mtime == 10**9
    assert (fresh.home / "下载/a b.txt").read_text() == "1"
    assert (fresh.home / "empty").is_file() and (fresh.home / "空").is_dir()
    assert not list(Path(fresh.temp).iterdir())
    # 恢复以后和保存的一致，不用再传
    assert (await bench.save(fresh)).received == 0
    with (fresh.home / "big.bin").open("r+b") as file:
        file.seek(CHUNK * 3)
        file.write(b"changed")
    assert (await bench.save(fresh)).received == CHUNK


@posix
async def test_phone_file_changes_while_reading(bench):  # noqa: F811
    phone = Phone(bench.root / "a")
    phone.write("log", "1" * 100)
    phone.write("still", "2")

    def touch(command):
        if "tar -c" in command:
            phone.write("log", "3" * 200)

    phone.hook = touch
    await bench.save(phone)
    phone.hook = None
    # 打包时还在变的，下次重新保存
    assert (await bench.save(phone)).received <= 200
    fresh = Phone(bench.root / "b")
    await bench.store.restore(bench.space(), fresh)
    assert (fresh.home / "log").read_text() == "3" * 200
    assert (fresh.home / "still").read_text() == "2"


@posix
async def test_phone_storage_goes_away_while_listing(bench):  # noqa: F811
    """列到一半时存储断开了，不能当成文件都删了。"""
    phone = Phone(bench.root / "a")
    phone.write("a.txt", "1")
    await bench.save(phone)
    real = phone._run

    def broken(command):
        find = "find() { echo ./x: Transport endpoint is not connected >&2; }"
        return real(f"{find}\n{command}")

    phone._run = broken
    with pytest.raises(CuaError):
        await bench.save(phone)
    assert set(await bench.db.files(SPACE)) == {"a.txt"}


async def test_phone_waits_for_storage():
    """界面自己重启时，/sdcard 会断开一会儿；命令还没有执行，可以重试。"""
    code, waited, ran = [97], [], []

    async def run(command, timeout):
        ran.append(command)
        lost = f"sh: cd: {android.HOME}: Transport endpoint is not connected"
        failed = code.pop() if code else 0
        return SimpleNamespace(
            returncode=failed, stdout="", stderr=lost if failed == 97 else ""
        )

    async def ready():
        waited.append(1)

    channel = SimpleNamespace(ready=ready)
    shell = android.AndroidShell(SimpleNamespace(run=run), channel)
    assert (await shell.run("ls")).returncode == 0
    assert len(ran) == 2 and waited == [1]
    code.append(1)
    assert (await shell.run("false")).returncode == 1
    assert len(ran) == 3


@posix
async def test_files_move_between_systems(bench):  # noqa: F811
    """Linux 里放得下、Android 里放不下的文件，换回来以后还在。"""
    box = bench.box()
    box.write("a:b.txt", "冒号")
    box.write("Case", "1")
    box.write("case", "2")
    box.write("run.sh", "#!/bin/sh")
    (box.home / "run.sh").chmod(0o755)
    (box.home / "link").symlink_to("run.sh")
    await bench.save(box)

    phone = Phone(bench.root / "phone")
    await bench.store.restore(bench.space(), phone)
    assert set(phone.tree()) == {"Case", "run.sh"}
    phone.write("new.txt", "手机上的")
    phone.write("run.sh", "改过")
    await bench.save(phone)

    back = bench.box()
    await bench.store.restore(bench.space(), back)
    assert set(back.tree()) >= {"a:b.txt", "Case", "case", "run.sh", "new.txt"}
    assert (back.home / "run.sh").read_text() == "改过"
    assert (back.home / "run.sh").stat().st_mode & 0o777 == 0o755
    assert (back.home / "link").is_symlink()


async def test_read_tool_without_python(tmp_path):
    asked = []

    class Fake:
        async def size(self, path):
            return (tmp_path / path).stat().st_size

        async def get(self, path, local):
            local.write_bytes((tmp_path / path).read_bytes())

    async def original(code, *_args):
        asked.append(code)
        return {"error": "没有 python3"}

    python = readers.FilePython(
        host.__package__, Fake(), SimpleNamespace(exec=original)
    )
    (tmp_path / "it's 文.txt").write_bytes("一\r\n二\r\n三".encode())
    (tmp_path / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(100))
    booter = SimpleNamespace(python=python)

    async def read(path, offset=None, limit=None):
        return await file_read_utils.read_file_tool_result(
            booter, local_mode=False, path=path, offset=offset, limit=limit
        )

    assert "三" in await read("it's 文.txt")
    assert (await read("it's 文.txt", 1, 1)).strip() == "二"
    assert not asked
    # 别的代码不会在插件这边执行
    script = file_read_utils._build_probe_script("a") + "\nimport os"
    assert (await python.exec(script))["error"] == "没有 python3"
    assert (await python.exec("path = Path(__import__('os'))"))["error"]
    assert len(asked) == 2
    script = file_read_utils._build_image_read_script("a.png")
    found = json.loads((await python.exec(script))["output"])
    assert found["size_bytes"] == 108
    with pytest.raises(RuntimeError, match="No such file|找不到|cannot find"):
        await read("none")


# ---------- 切换系统 ----------


async def started(lab):  # noqa: F811
    """等后台启动完。"""
    await asyncio.gather(*lab.cua.jobs.values())


async def test_unknown_system_is_refused(lab):  # noqa: F811
    lab.settings["provider_settings"]["sandbox"]["cua_os_type"] = "beos"
    await lab.on()
    with pytest.raises(CuaError, match="不支持 beos"):
        await lab.use()


async def test_missing_requirements(lab, machine, monkeypatch):  # noqa: F811
    config = lab.settings["provider_settings"]["sandbox"]
    await lab.on()
    config["cua_os_type"] = "macos"
    with pytest.raises(CuaError, match="Apple"):
        await lab.use()
    monkeypatch.setattr(cua_driver.os, "access", lambda *_: False)
    for name in ("windows", "android"):
        config["cua_os_type"] = name
        with pytest.raises(CuaError, match="没有 KVM"):
            await lab.use()
    monkeypatch.setattr(cua_driver, "require", lambda _: None)
    config["cua_os_type"] = "windows"
    with pytest.raises(CuaError, match="CUA 0.35"):
        await lab.use()
    assert not machine.created and not lab.cua.db.sandboxes


async def test_changing_the_system_keeps_files(lab, machine, monkeypatch):  # noqa: F811
    config = lab.settings["provider_settings"]["sandbox"]
    images = []

    def image(name):
        return lambda: images.append(name) or name

    sdk = sys.modules["cua"]
    sdk.Image = SimpleNamespace(linux=image("linux"), macos=image("macos"))
    monkeypatch.setattr(cua_driver, "require", lambda _: None)
    await lab.on()
    await lab.use("write a.txt 1")
    first = lab.cua.db.sandboxes[UMO]
    assert first.place == ""
    # AstrBot 按镜像的名称决定系统；只改了系统类型也要生效
    config["cua_os_type"] = "macos"
    host.session_booter.clear()
    lab.cua.live.clear()
    with pytest.raises(options.Starting, match="macOS 沙盒正在启动"):
        await lab.use()
    await started(lab)
    await lab.use()
    second = lab.cua.db.sandboxes[UMO]
    assert images == ["linux", "macos"]
    assert second.place == "macos" and second.name != first.name
    assert first.name not in machine.states
    assert machine.box().tree()["a.txt"] == b"1"
    assert host.session_booter[UMO].channel.system is systems.MACOS
    # 换回来：上次的仍然按 macOS 接上，保存以后再删
    await lab.use("write b.txt 2")
    config["cua_os_type"] = "linux"
    host.session_booter.clear()
    lab.cua.live.clear()
    await lab.use()
    assert lab.cua.db.sandboxes[UMO].place == ""
    assert {"a.txt", "b.txt"} <= set(machine.box().tree())


async def test_slow_start_in_background(lab, machine, monkeypatch):  # noqa: F811
    """AstrBot 的工具等不了几分钟，超时以后创建不能被取消。"""
    config = lab.settings["provider_settings"]["sandbox"]
    sdk = sys.modules["cua"]
    sdk.Image = SimpleNamespace(linux=lambda: "linux", macos=lambda: "macos")
    monkeypatch.setattr(cua_driver, "require", lambda _: None)
    config["cua_os_type"] = "macos"
    await lab.on()
    go = asyncio.Event()
    real, fail = cua_driver.CuaDriver.create, [True]

    async def create(self, booter, item, session_id):
        await go.wait()
        if fail.pop() if fail else False:
            raise CuaError("内存不够")
        return await real(self, booter, item, session_id)

    monkeypatch.setattr(cua_driver.CuaDriver, "create", create)
    with pytest.raises(options.Starting):
        await lab.use()
    await asyncio.sleep(0.05)
    # 这时再用会等着；工具超时取消了，也不影响启动
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(lab.use(), 0.05)
    assert lab.cua.jobs and not lab.cua.live
    with pytest.raises(CuaError, match="后台正在处理"):
        await lab.cua.act(UMO, "start")
    go.set()
    await started(lab)
    # 没有启动成的，下次使用时说明原因，再下次重新启动
    with pytest.raises(CuaError, match="上次启动失败.*内存不够"):
        await lab.use()
    assert not lab.cua.jobs
    assert "正在启动" in await lab.cua.act(UMO, "start")
    await started(lab)
    assert not (await lab.use("echo ok"))["exit_code"]
    # 还在运行的直接接上；停止的不算慢
    host.session_booter.clear()
    lab.cua.live.clear()
    await lab.use()
    await lab.cua.act(UMO, "stop")
    await lab.use()
    assert not lab.cua.jobs


async def test_powered_off_vm_starts_in_background(lab, machine, monkeypatch):  # noqa: F811
    """虚拟机在插件之外关机：后台开机，里面的文件还在。"""
    sdk, powered = sys.modules["cua"], []
    sdk.Image = SimpleNamespace(linux=lambda: "linux", macos=lambda: "macos")
    monkeypatch.setattr(cua_driver, "require", lambda _: None)

    async def power_on(self, name):
        powered.append(name)
        machine.states[name] = "suspended"

    monkeypatch.setattr(cua_driver.CuaDriver, "power_on", power_on)
    lab.settings["provider_settings"]["sandbox"]["cua_os_type"] = "macos"
    await lab.on()
    with pytest.raises(options.Starting):
        await lab.use()
    await started(lab)
    await lab.use("write a.txt 1")
    name = lab.cua.db.sandboxes[UMO].name
    # 正在用的时候关机
    machine.states[name] = "stopped"
    with pytest.raises(options.Starting):
        await lab.cua.console.run(UMO, "ls", "")
    with pytest.raises(options.Starting):
        await lab.use()
    await started(lab)
    await lab.use()
    assert powered == [name] and machine.box().tree()["a.txt"] == b"1"
    # 插件重新启动时已经关机，由后台自己接上；连上时系统还没有启动完，那个连接会卡住
    machine.states[name] = "stopped"
    real, stuck = official.CuaBooter.available, []

    async def available(self):
        if not stuck:
            stuck.append(self._runtime.sandbox)
        if self._runtime.sandbox is stuck[0]:
            await asyncio.sleep(60)
        return await real(self)

    monkeypatch.setattr(service, "PROBE_SECONDS", 0.1)
    monkeypatch.setattr(official.CuaBooter, "available", available)
    fresh = await reopen(lab)
    await fresh.cua.tick()
    await started(fresh)
    assert powered == [name, name] and UMO in fresh.cua.live
    assert machine.box().tree()["a.txt"] == b"1"
    await fresh.plugin.terminate()


async def test_skills_need_python(lab, machine):  # noqa: F811
    await lab.on()
    await lab.use()
    booter = host.session_booter[UMO]
    count = machine.commands.count("echo skills")
    booter.channel.system = systems.WINDOWS
    await host._sync_skills_to_sandbox(booter)
    assert machine.commands.count("echo skills") == count
    booter.channel.system = systems.LINUX
    await host._sync_skills_to_sandbox(booter)
    assert machine.commands.count("echo skills") == count + 1


# ---------- 模拟器 ----------


@pytest.fixture
def emulators(tmp_path, monkeypatch):
    pytest.importorskip("cua_sandbox")
    monkeypatch.setenv("CUA_HOME", str(tmp_path / "cua"))
    item = android.Emulators()
    state = tmp_path / "state"
    monkeypatch.setattr(item.state, "SANDBOX_STATE_DIR", state)
    monkeypatch.setattr(item.sdk, "_AVD_HOME", tmp_path / "avd")
    monkeypatch.setattr(item, "_adb", lambda: "adb")
    item.sent = []
    item.booted = True

    async def run_adb(_adb, serial, *args, seconds=30):
        item.sent.append((serial, *args))
        if args[-1] == "kill":
            android.psutil.Process(item.process.pid).kill()
        return "ready" if "getprop" in args[-1] else "OK"

    class Runtime:
        def __init__(self, **options):
            self.options = options

        async def start(self, _image, name):
            (tmp_path / "avd" / f"{name}.avd").mkdir(parents=True, exist_ok=True)
            (tmp_path / "avd" / f"{name}.ini").touch()
            code = "import sys,time; sys.stderr.write('x' * 200000); time.sleep(60)"
            self._proc = item.process = subprocess.Popen(
                [sys.executable, "-c", code, "-avd", name], stderr=subprocess.PIPE
            )
            await self.is_ready(None)

        async def is_ready(self, _info, _timeout=0):
            await asyncio.sleep(0.05)
            if not item.booted:
                raise TimeoutError
            return True

    monkeypatch.setattr(android, "run_adb", run_adb)
    monkeypatch.setattr(item.sdk, "AndroidEmulatorRuntime", Runtime)
    yield item
    if process := getattr(item, "process", None):
        process.kill()


async def test_emulator_lifecycle(emulators, tmp_path):
    name = "social-1"
    assert not emulators.knows(name) and await emulators.status(name) == ""
    await emulators.boot(name, 2, 2048)
    assert emulators.knows(name) and await emulators.status(name) == "running"
    state = emulators.state.load(name)
    assert state["os_type"] == "android" and state["adb_serial"].startswith("emulator-")
    await emulators.suspend(name)
    await emulators.wake(name)
    sent = [x[1:] for x in emulators.sent]
    assert ("emu", "avd", "stop") in sent and ("emu", "avd", "start") in sent
    # 服务器重启：进程没了，虚拟设备还在
    emulators.process.kill()
    emulators.process.wait()
    assert await emulators.status(name) == "stopped"
    await emulators.boot(name, 0, 0)
    await emulators.delete(name)
    assert await emulators.status(name) == "" and not emulators.knows(name)
    assert not list((tmp_path / "avd").iterdir())
    await emulators.delete(name)


async def test_emulator_deleted_while_booting(emulators, tmp_path):
    emulators.booted = False
    task = asyncio.create_task(emulators.boot("social-2", 2, 2048))
    while not getattr(emulators, "process", None):
        await asyncio.sleep(0.02)
    await emulators.delete("social-2")
    with pytest.raises(CuaError):
        await asyncio.wait_for(task, 20)
    assert emulators.process.wait(5) is not None
    assert not emulators.knows("social-2")


async def test_emulators_use_different_ports(emulators):
    ports = await asyncio.gather(*(asyncio.to_thread(emulators._port) for _ in "1234"))
    assert len(set(ports)) == 4 and all(x % 2 for x in ports)


async def test_phone_keyboard():
    sent, copied = [], []

    async def run(command, _timeout):
        sent.append(shlex.split(command))

    keyboard = android.AndroidKeyboard(None, SimpleNamespace(run=run))
    keyboard._copy = copied.append
    await keyboard.type("it's ok\n你好")
    assert sent == [
        ["input", "text", "it's ok"],
        ["input", "keyevent", "66"],
        ["input", "keyevent", "279"],
    ]
    assert copied == ["你好"]
    sent.clear()
    await keyboard.keypress(["ctrl", "a"])
    await keyboard.keypress(["escape"])
    await keyboard.keypress(["A"])
    assert sent == [
        ["input", "keycombination", "113", "29"],
        ["input", "keyevent", "4"],
        ["input", "text", "A"],
    ]
    with pytest.raises(CuaError, match="不支持按键"):
        await keyboard.keypress(["ctrl", "!"])
