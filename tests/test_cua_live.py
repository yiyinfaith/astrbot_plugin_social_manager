"""用真实的 CUA 和 Docker 走一遍，平时跳过。

    SM_CUA_LIVE=1 CUA_HOME=/tmp/cua-test pytest tests/test_cua_live.py -s

要在装了 AstrBot、CUA 和 Docker 的机器上运行；会创建几个名称以 social- 开头的容器，
结束后删除。CUA_HOME 要指向一个空目录，免得和正在用的混在一起。
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import os
import re
import shutil
import time

import pytest
from astrbot.core.astr_agent_runtime.computer import computer_client as host
from conftest import GROUP, PACKAGE
from test_cua_service import CHAT_UMO, UMO, Lab

pytestmark = pytest.mark.skipif(
    not os.environ.get("SM_CUA_LIVE"), reason="需要真实的 CUA 和 Docker"
)
options = importlib.import_module(f"{PACKAGE}.core.cua.options")
OTHER = f"qq:GroupMessage:7_{GROUP}"


async def docker(*args) -> str:
    task = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await task.communicate()
    return out.decode()


async def boxes() -> list[str]:
    return (
        await docker("ps", "-a", "--filter", "name=social-", "--format", "{{.Names}}")
    ).split()


class Clock:
    def __init__(self) -> None:
        self.at = time.perf_counter()

    def lap(self, text) -> None:
        now = time.perf_counter()
        print(f"\n  {text}: {now - self.at:.2f} 秒", end="", flush=True)
        self.at = time.perf_counter()


@pytest.fixture
async def lab(tmp_path):
    assert os.environ.get("CUA_HOME"), "先设置 CUA_HOME"
    made = []

    async def build() -> Lab:
        item = Lab(tmp_path / "data", None)
        await item.start()
        made.append(item)
        return item

    first = await build()
    first.build = build
    yield first
    names = {x.name for x in made[-1].cua.db.sandboxes.values()}
    for umo in list(made[-1].cua.db.sandboxes):
        await made[-1].cua.act(umo, "delete")
    await made[-1].plugin.terminate()
    host.session_booter.clear()
    assert not names & set(await boxes())


async def test_lifecycle(lab):
    clock = Clock()
    await lab.on(cua_cpu=1, cua_memory_mb=2048)
    assert lab.cua.active, lab.cua.problem
    clock.lap("启用")
    out = await lab.use("echo hi && id -un && pwd")
    clock.lap("创建")
    assert out["stdout"].startswith("hi")
    name = lab.cua.db.sandboxes[UMO].name
    limits = await docker(
        "inspect", "-f", "{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}", name
    )
    assert limits.split() == ["1000000000", str(2048 * options.MIB)]
    booter = host.session_booter[UMO]
    ran = await booter.python.exec("print(6*7)")
    assert "42" in str(ran)
    assert await booter.gui.screenshot(str(lab.app.data_dir / "a.png"))
    clock.lap("截图和 Python")
    await lab.use(
        "mkdir -p ~/项目/src ~/node_modules/.bin ~/.cache/x && cd ~/项目 &&"
        " echo 'print(1)' > src/a.py && chmod 755 src/a.py && ln -s src/a.py link &&"
        " echo junk > ~/.cache/x/y && printf 'x%.0s' {1..100} > '名 字.txt'"
    )
    await lab.cua.act(UMO, "save")
    clock.lap("第一次保存")
    files = await lab.cua.db.files(UMO)
    print("\n  保存的文件", len(files), sorted(files)[:40])
    assert "项目/src/a.py" in files and ".cache/x/y" not in files
    await lab.use("dd if=/dev/urandom of=~/big.bin bs=1M count=200 2>/dev/null")
    await lab.use(
        "mkdir -p ~/many && cd ~/many && for i in $(seq 5000); do echo $i > f$i; done"
    )
    clock.lap("生成 200 MiB 和 5000 个小文件")
    await lab.cua.act(UMO, "save")
    clock.lap("保存它们")
    await lab.cua.act(UMO, "save")
    clock.lap("没有改动时保存")
    await lab.use(
        "printf changed | dd of=~/big.bin bs=1 seek=100000000 conv=notrunc 2>/dev/null"
    )
    want = (await lab.use("cd ~ && sha256sum big.bin && ls many | wc -l"))["stdout"]
    await lab.cua.act(UMO, "save")
    clock.lap("改了 7 个字节后保存")
    await lab.cua.act(UMO, "recycle")
    clock.lap("回收")
    assert name not in await boxes()
    got = await lab.use("cd ~ && sha256sum big.bin && ls many | wc -l")
    clock.lap("重新创建并恢复")
    assert got["stdout"] == want
    listing = await lab.use("cd ~/项目 && ls -l . src && ./link 2>&1; cat link")
    print("\n", listing["stdout"])
    assert "-rwxr-xr-x" in listing["stdout"] and "link -> src/a.py" in listing["stdout"]
    owner = (await lab.use("stat -c %U ~/项目 ~/big.bin | sort -u"))["stdout"].split()
    assert owner == (await lab.use("id -un"))["stdout"].split()


async def test_pause_stop_and_kill(lab):
    clock = Clock()
    await lab.on()
    await lab.use("echo 1 > ~/a.txt")
    name = lab.cua.db.sandboxes[UMO].name
    await lab.cua.act(UMO, "stop")
    clock.lap("创建后停止")
    assert "Paused" in await docker("ps", "-a", "--filter", f"name={name}")
    assert (await lab.use("cat ~/a.txt"))["stdout"].strip() == "1"
    clock.lap("用到时恢复运行")
    # 服务器重启后容器是停着的，没保存的文件还在里面
    await lab.use("echo 2 > ~/unsaved.txt")
    await docker("stop", "-t", "2", name)
    clock.lap("停掉容器")
    try:
        await lab.use()
        print("\n  停掉的容器自动恢复了", end="")
    except options.CuaError as exc:
        print("\n  停掉后：", exc, end="")
    clock.lap("停掉后使用")
    host.session_booter.clear()
    for umo in list(host.cua_idle_state):
        host._clear_cua_idle_state(umo)
    fresh = await lab.build()
    await fresh.app.store.save_settings({"cua_enabled": True})
    await fresh.on()
    out = await fresh.use("cat ~/unsaved.txt")
    clock.lap("重启插件后接上停掉的容器")
    assert out["stdout"].strip() == "2"
    # 被手动删除：从上次保存的文件重新开始
    await fresh.cua.act(UMO, "save")
    await docker("rm", "-f", name)
    out = await fresh.use("cat ~/unsaved.txt")
    clock.lap("手动删除后重新创建")
    assert out["stdout"].strip() == "2"
    assert await fresh.events("lost") == [] or fresh.cua.db.sandboxes[UMO].name != name


async def test_files_from_before_a_restart(lab, tmp_path, monkeypatch):
    """容器重新启动后，启动之前写的文件照样保存和恢复。"""
    guests = importlib.import_module(f"{PACKAGE}.core.cua.guest")
    # 余量改短，不用真的等两分钟
    text = guests.AGENT.read_text("utf-8").replace("MARGIN = 120 *", "MARGIN = 2 *")
    agent = tmp_path / "agent.py"
    agent.write_text(text, "utf-8")
    monkeypatch.setattr(guests, "AGENT", agent)
    clock = Clock()
    await lab.on()
    await lab.use("echo 1 > ~/mine.txt")
    name = lab.cua.db.sandboxes[UMO].name
    await asyncio.sleep(6)
    await docker("restart", "-t", "1", name)
    clock.lap("重新启动容器")
    await lab.use("echo 2 > ~/later.txt")
    assert lab.cua.db.sandboxes[UMO].name == name
    await lab.cua.act(UMO, "save")
    files = set(await lab.cua.db.files(UMO))
    print("\n  保存的文件", sorted(files))
    assert {"mine.txt", "later.txt"} <= files
    await lab.cua.act(UMO, "recycle")
    got = await lab.use("cat ~/mine.txt ~/later.txt")
    clock.lap("保存、回收并恢复")
    assert got["stdout"].split() == ["1", "2"]


async def test_isolation_reload_and_disable(lab):
    clock = Clock()
    await lab.on()
    await asyncio.gather(
        lab.use("echo 群 > ~/who.txt"),
        lab.use("echo 成员 > ~/who.txt", OTHER),
        lab.use("echo 私聊 > ~/who.txt", CHAT_UMO),
    )
    clock.lap("同时创建三个")
    names = {x.name for x in lab.cua.db.sandboxes.values()}
    assert len(names) == 3
    said = [
        (await lab.use("cat ~/who.txt; ls ~", x))["stdout"].split()[0]
        for x in (UMO, OTHER, CHAT_UMO)
    ]
    assert said == ["群", "成员", "私聊"]
    # 热重载插件：沙盒还给 AstrBot，再接回来，不重新创建
    await lab.plugin.terminate()
    clock.lap("停用插件（保存三个）")
    assert (await lab.use("cat ~/who.txt"))["stdout"].strip() == "群"
    fresh = await lab.build()
    await fresh.app.store.save_settings({"cua_enabled": True})
    await fresh.on()
    assert {x.name for x in fresh.cua.db.sandboxes.values()} == names
    assert len(fresh.cua.live) == 3
    clock.lap("重新接管三个")
    await fresh.app.store.save_settings({"cua_enabled": False})
    await fresh.tick()
    assert not fresh.cua.active and (await fresh.use())["stdout"].strip() == "1"
    await fresh.app.store.save_settings({"cua_enabled": True})
    await fresh.on()


async def test_desktop(lab, tmp_path):
    """在页面上操作桌面：打开编辑器，输入中文，保存。"""
    await lab.on()
    out = await lab.use("command -v mousepad; echo $DISPLAY")
    if "mousepad" not in out["stdout"]:
        pytest.skip("镜像里没有 mousepad")
    console, clock = lab.cua.console, Clock()

    async def do(*actions):
        return await console.input(UMO, list(actions), "")

    async def text():
        return (await lab.use("cat ~/t.txt"))["stdout"]

    def key(*keys):
        return {"type": "key", "keys": list(keys)}

    opened = await console.open(UMO)
    clock.lap("打开桌面")
    assert opened["mode"] == "desktop" and len(opened["image"]) > 10000
    await console.run(UMO, "echo 'one two' > ~/t.txt", "")
    await lab.use("(DISPLAY=${DISPLAY:-:1} setsid mousepad ~/t.txt >/dev/null 2>&1 &)")
    await asyncio.sleep(2)
    where = await lab.use(
        "export DISPLAY=${DISPLAY:-:1}; W=$(xdotool search --name t.txt | tail -1);"
        " xdotool windowactivate $W; xdotool getwindowgeometry --shell $W"
    )
    spot = dict(x.split("=") for x in where["stdout"].split() if "=" in x)
    left, top = int(spot["X"]), int(spot["Y"])
    print("\n ", spot)
    clock.lap("打开编辑器")
    await do(key("Control", "End"), {"type": "type", "text": "你好，world\n第二行"})
    shown = await do(key("Control", "s"))
    clock.lap("输入并保存")
    await asyncio.sleep(0.5)
    assert await text() == "one two\n你好，world\n第二行"
    # 拖动选中第一行，再双击选中一个词，都用打字替换来确认
    found = []
    for y in range(top + 10, top + 90, 8):
        point = {"x": left + 14, "y": y}
        await do(
            {"type": "click", **point, "double": True}, {"type": "type", "text": "X"}
        )
        await do(key("Control", "s"))
        await asyncio.sleep(0.3)
        now = await text()
        if now.startswith("X two"):
            found = [y]
            break
        assert now == "one two\n你好，world\n第二行" or "X" in now, now
        await do(key("Control", "z"), key("Control", "z"))
    assert found, now
    line = {"x": left + 4, "y": found[0]}
    await do({"type": "drag", **line, "to_x": left + 300, "to_y": found[0]})
    shown = await do({"type": "type", "text": "Y"}, key("Control", "s"))
    await asyncio.sleep(0.5)
    assert await text() == "Y\n你好，world\n第二行"
    path = tmp_path / "shot.jpg"
    path.write_bytes(base64.b64decode(shown["image"].split(",")[1]))
    print("  截图：", path)
    same = await console.screen(UMO, "")
    clock.lap("截图")
    print("  画面大小：", options.size_text(len(same["image"])))
    before = lab.cua.live[UMO].item.active_at
    await console.screen(UMO, same["seen"])
    assert lab.cua.live[UMO].item.active_at == before


async def test_browser_login_survives(lab):
    await lab.on()
    found = await lab.use(
        "command -v chromium google-chrome chromium-browser firefox-esr firefox; true"
    )
    browser = next(iter(found["stdout"].split()), "")
    if "chrom" not in browser and "chrome" not in browser:
        pytest.skip(f"镜像里没有 Chromium：{found['stdout']!r}")
    server = (
        "import http.server\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        got = self.headers.get('Cookie', '')\n"
        "        self.send_response(200)\n"
        "        self.send_header('Set-Cookie', 'login=me; Max-Age=99999')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(f'<p>cookie[{got}]</p>'.encode())\n"
        "http.server.HTTPServer(('127.0.0.1', 8123), H).serve_forever()\n"
    )
    visit = (
        "(python3 ~/s.py >/dev/null 2>&1 &) ; sleep 1; timeout 25"
        f" {browser} --headless=new --no-sandbox --disable-gpu --password-store=basic"
        " --user-data-dir=$HOME/.config/chromium --dump-dom http://127.0.0.1:8123/"
        " 2>/dev/null"
    )
    await lab.use("true")
    await host.session_booter[UMO].fs.write_file("/home/cua/s.py", server)
    first = (await lab.use(visit))["stdout"]
    assert "cookie[]" in first, first
    await asyncio.sleep(1)
    await lab.cua.act(UMO, "recycle")
    second = (await lab.use(visit))["stdout"]
    assert re.search(r"cookie\[login=me\]", second), second
    print("\n  主目录占用", options.size_text(lab.space().logical), lab.space().files)


async def test_leftover_temp_is_small(lab):
    await lab.on()
    await lab.use("echo 1 > ~/a.txt")
    for _ in range(3):
        await lab.cua.act(UMO, "save")
    left = (await lab.use("ls -A /tmp | grep -i social; true"))["stdout"]
    assert not left.strip(), left
    assert not list(lab.cua.temp.glob("*")) and shutil.disk_usage("/").free
