"""用真实的 Windows 或 Android 沙盒走一遍，平时跳过。

    SM_CUA_LIVE_OS=android CUA_HOME=/tmp/cua-test pytest tests/test_cua_systems_live.py -s

要在装了 AstrBot 和 CUA、有 KVM 虚拟化的机器上运行，Windows 还要 QEMU，Android 还要 Java。
第一次会下载几个 GB 的镜像，最好先下载好。
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import os
import time
from pathlib import Path

import psutil
import pytest
from astrbot.core.astr_agent_runtime.computer import computer_client as host
from astrbot.core.astr_agent_runtime.computer import file_read_utils
from conftest import PACKAGE
from test_cua_live import Clock
from test_cua_service import UMO, Lab

SYSTEM = os.environ.get("SM_CUA_LIVE_OS", "")
pytestmark = pytest.mark.skipif(not SYSTEM, reason="需要真实的 CUA 和 KVM")
options = importlib.import_module(f"{PACKAGE}.core.cua.options")
WINDOWS = SYSTEM == "windows"


def machine(name) -> psutil.Process | None:
    for process in psutil.process_iter(["cmdline", "name"]):
        line = process.info["cmdline"] or [""]
        # 外面还有一层管网络的，命令行里也有这个名字
        if "qemu-system" in line[0] and any(name in x for x in line):
            return process
    return None


def patient(lab: Lab) -> Lab:
    """第一次使用时在后台启动，等启动完再执行。"""
    use = lab.use

    async def wait(command: str, umo: str = UMO):
        while True:
            try:
                return await use(command, umo)
            except options.Starting as exc:
                print("\n ", exc, end="")
                assert umo in lab.cua.jobs
                await lab.cua.jobs[umo]

    lab.use = wait
    return lab


@pytest.fixture
async def lab(tmp_path):
    assert os.environ.get("CUA_HOME"), "先设置 CUA_HOME"
    made = []

    async def build() -> Lab:
        item = Lab(tmp_path / "data", None)
        await item.start()
        item.settings["provider_settings"]["sandbox"]["cua_os_type"] = SYSTEM
        made.append(item)
        return patient(item)

    first = await build()
    first.build = build
    yield first
    names = {x.name for x in made[-1].cua.db.sandboxes.values()}
    for umo in list(made[-1].cua.db.sandboxes):
        await made[-1].cua.act(umo, "delete")
    await made[-1].plugin.terminate()
    host.session_booter.clear()
    assert not [x for x in names if machine(x)]


async def test_everything(lab, tmp_path):
    """创建一次要几分钟，所以放在一个用例里。"""
    clock = Clock()
    await lab.on(cua_cpu=4, cua_memory_mb=4096 if WINDOWS else 3072)
    assert lab.cua.active, lab.cua.problem
    await lab.use("echo hi")
    clock.lap("创建")
    item = lab.cua.db.sandboxes[UMO]
    assert item.place == SYSTEM and machine(item.name)
    for step in (file_tools, page, desktop, saving, restarts, recycling):
        lab = await step(lab, tmp_path, clock) or lab


def parts(lab):
    booter = host.session_booter[UMO]
    return booter, booter.channel, lab.cua.console


async def read(path, offset=None, limit=None) -> str:
    return await file_read_utils.read_file_tool_result(
        host.session_booter[UMO],
        local_mode=False,
        path=path,
        offset=offset,
        limit=limit,
    )


async def sha(lab, name) -> str:
    command = f"(Get-FileHash {name}).Hash" if WINDOWS else f"sha256sum {name}"
    # 服务器慢时，刚启动完的前几条命令会超时
    for _ in range(5):
        if found := (await lab.use(command))["stdout"].split():
            return found[0].lower()
    raise AssertionError("算不出校验值")


async def file_tools(lab, folder, clock):
    """AstrBot 的文件工具。"""
    booter, channel, _ = parts(lab)
    home = await channel.home()
    print("\n  用户目录", home)
    note = f"{home}/项目/说明 书.txt"
    await channel.place(made(folder, "第一行\n第二行\nthird line\n"), note)
    assert (await read(note, 1, 1)).strip() == "第二行"
    full = await read(note)
    assert "第一行" in full and "third line" in full
    assert (await booter.fs.write_file(f"{home}/w.txt", "写入 100%\n"))["success"]
    edited = await booter.fs.edit_file(f"{home}/w.txt", "写入", "改成")
    assert edited["success"], edited
    got = await booter.fs.read_file(f"{home}/w.txt")
    assert got["content"].splitlines() == ["改成 100%"], got
    found = await booter.fs.search_files("third", path=home)
    assert found["success"] and "说明 书.txt:3:third line" in found["content"], found
    listed = await booter.fs.list_dir(home)
    assert listed["success"] and "w.txt" in str(listed["entries"]), listed
    source = made(folder, os.urandom(3_000_000))
    assert (await booter.upload_file(str(source), "up.bin"))["success"]
    await booter.download_file("up.bin", str(folder / "new" / "down.bin"))
    assert (folder / "new" / "down.bin").read_bytes() == source.read_bytes()
    assert (await booter.fs.delete_file(f"{home}/w.txt"))["success"]
    ran = await booter.python.exec("print(1)")
    print("\n  Python 组件：", ran["output"], ran["error"][:200])
    clock.lap("文件工具")


async def page(lab, folder, clock):
    """页面上的命令行。"""
    _, channel, console = parts(lab)
    home = await channel.home()
    ran = await console.run(UMO, "echo 你好; cd 项目; ls", home)
    print("\n ", ran)
    assert (
        "你好" in ran["stdout"] and "说明 书.txt" in ran["stdout"] and not ran["code"]
    )
    again = await console.run(UMO, "ls", ran["cwd"])
    assert "说明 书.txt" in again["stdout"], again
    failed = await console.run(UMO, "ls no-such-file", home)
    assert failed["code"], failed
    assert (await console.run(UMO, "exit 3", home))["code"] == 3
    clock.lap("页面的命令行")


async def desktop(lab, folder, clock):
    _, channel, console = parts(lab)
    opened = await console.open(UMO)
    assert opened["mode"] == "desktop", opened
    clock.lap("打开桌面")
    if WINDOWS:
        await desktop_windows(lab, console, folder)
    else:
        await desktop_android(lab, console, folder)
    clock.lap("桌面操作")


async def saving(lab, folder, clock):
    _, channel, console = parts(lab)
    home = await channel.home()
    big = made(folder, os.urandom(50_000_000))
    await channel.place(big, f"{home}/big.bin")
    many = '1..500 | % { Set-Content "many\\f$_" $_ }'
    if not WINDOWS:
        many = "for i in $(seq 500); do echo $i > many/f$i; done"
    done = await console.run(UMO, f"mkdir many; {many}", home)
    assert not done["code"], done
    clock.lap("生成 50 MB 和 500 个小文件")
    await lab.cua.act(UMO, "save")
    clock.lap("第一次保存")
    files = await lab.cua.db.files(UMO)
    names = sorted(x for x in files if not x.startswith("many/"))
    print("\n  保存的文件", len(files), names[:60])
    assert {"项目/说明 书.txt", "up.bin", "big.bin", "many/f500"} <= set(files)
    assert len(names) < 60
    await lab.cua.act(UMO, "save")
    clock.lap("没有改动时保存")


async def restarts(lab, folder, clock):
    name = lab.cua.db.sandboxes[UMO].name
    await lab.cua.act(UMO, "stop")
    clock.lap("暂停")
    assert (await lab.use("echo back"))["stdout"].strip() == "back"
    clock.lap("恢复运行")
    assert lab.cua.db.sandboxes[UMO].name == name
    # 插件重启后接上
    await lab.plugin.terminate()
    host.session_booter.clear()
    lab = await lab.build()
    await lab.on()
    assert (await lab.use("echo again"))["stdout"].strip() == "again"
    assert lab.cua.db.sandboxes[UMO].name == name
    clock.lap("重启插件后接上")
    # 服务器重启：虚拟机没了，里面的文件还在
    await lab.use("echo unsaved > unsaved.txt")
    await asyncio.sleep(5)
    if not WINDOWS:
        await lab.use("sync")
    machine(name).kill()
    await asyncio.sleep(2)
    host.session_booter.clear()
    lab = await lab.build()
    await lab.on()
    out = await lab.use("cat unsaved.txt")
    clock.lap("虚拟机被结束后重新启动")
    print("\n  没保存的文件：", out["stdout"].strip())
    assert lab.cua.db.sandboxes[UMO].name == name
    assert out["stdout"].strip() == "unsaved"
    return lab


async def recycling(lab, folder, clock):
    """回收，再创建时恢复。"""
    name, want = lab.cua.db.sandboxes[UMO].name, await sha(lab, "big.bin")
    await lab.cua.act(UMO, "recycle")
    clock.lap("回收")
    assert not machine(name) and UMO not in lab.cua.db.sandboxes
    await lab.use("echo new")
    clock.lap("重新创建并恢复")
    assert lab.cua.db.sandboxes[UMO].name != name
    _, channel, console = parts(lab)
    home = await channel.home()
    assert await sha(lab, "big.bin") == want
    assert "第一行" in await read(f"{home}/项目/说明 书.txt")
    count = "(ls many).Count" if WINDOWS else "ls many | wc -l"
    assert (await console.run(UMO, count, home))["stdout"].strip() == "500"
    left = await lab.use("ls $env:TEMP -Name" if WINDOWS else "ls -a /data/local/tmp")
    # 编译好的保存工具一直留着
    left = [x for x in left["stdout"].splitlines() if "social" in x]
    assert not left or (WINDOWS and len(left) == 1 and "social-agent" in left[0]), left


def made(folder, data) -> Path:
    path = folder / f"file-{time.monotonic_ns()}"
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def shot(folder, shown, name) -> None:
    path = folder / name
    path.write_bytes(base64.b64decode(shown["image"].split(",")[1]))
    print("\n  截图：", path, end="")


async def desktop_android(lab, console, tmp_path):
    """打开设置的搜索框，输入英文、中文和符号，再读出来。"""

    async def text() -> str:
        await lab.use("uiautomator dump /data/local/tmp/ui.xml")
        return (await lab.use("cat /data/local/tmp/ui.xml; rm /data/local/tmp/ui.xml"))[
            "stdout"
        ]

    async def until(want) -> str:
        """服务器慢时，界面要过一会儿才出来。"""
        for _ in range(30):
            if want(page := await text()):
                break
            await asyncio.sleep(2)
        return page

    await lab.use("am start -a android.settings.APP_SEARCH_SETTINGS")
    await until(lambda x: "EditText" in x)
    await asyncio.sleep(2)
    actions = [{"type": "type", "text": "wifi 100%你好"}]
    shown = await console.input(UMO, actions, "")
    page = await until(lambda x: "wifi 100%你好" in x)
    shot(tmp_path, shown, "typed.jpg")
    assert "wifi 100%你好" in page, page[:3000]
    keys = [{"type": "key", "keys": [x]} for x in ("Backspace", "Backspace", "A")]
    await console.input(UMO, keys, "")
    assert "wifi 100%A" in await until(lambda x: "wifi 100%A" in x)
    await lab.use("input keyevent 3; am start -a android.settings.SETTINGS")
    before = await until(lambda x: "Connected devices" in x)
    await asyncio.sleep(2)
    await console.input(
        UMO, [{"type": "scroll", "x": 500, "y": 1200, "dx": 0, "dy": -6}], ""
    )
    after = await until(lambda x: x != before)
    assert before != after
    drag = {"type": "drag", "x": 500, "y": 600, "to_x": 500, "to_y": 1500}
    shown = await console.input(UMO, [drag], "")
    assert await until(lambda x: x != after) != after
    shot(tmp_path, shown, "settings.jpg")


async def desktop_windows(lab, console, folder):
    """打开记事本，输入英文、中文和符号，用快捷键保存，再读出来。"""

    async def act(*actions, wait=2):
        shown = await console.input(UMO, list(actions), "")
        await asyncio.sleep(wait)
        return shown

    _, channel, _ = parts(lab)
    note = f"{await channel.home()}/记事.txt"
    await channel.place(made(folder, "\ufeff"), note)
    await console.run(UMO, "Start-Process notepad 记事.txt", await channel.home())
    await asyncio.sleep(8)
    await act({"type": "type", "text": "wifi 100%你好\nline 2"})
    await act({"type": "key", "keys": ["Backspace"]}, {"type": "key", "keys": ["A"]})
    shown = await act({"type": "key", "keys": ["ctrl", "s"]}, wait=3)
    shot(folder, shown, "notepad.jpg")
    text = (await read(note)).lstrip("\ufeff").splitlines()
    assert text == ["wifi 100%你好", "line A"], text
    # 右键菜单、拖动和滚动
    await act({"type": "scroll", "x": 640, "y": 400, "dx": 0, "dy": 3})
    await act({"type": "drag", "x": 300, "y": 300, "to_x": 600, "to_y": 500})
    shown = await act({"type": "click", "x": 640, "y": 400, "button": "right"})
    shot(folder, shown, "menu.jpg")
    await act({"type": "key", "keys": ["escape"]})
    await lab.use("taskkill /f /im notepad.exe")
