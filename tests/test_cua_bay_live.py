"""用真实的 Shipyard Neo 和 Shipyard 服务走一遍，平时跳过。

    SM_NEO_LIVE=http://127.0.0.1:8114,密钥 SM_SHIP_LIVE=http://127.0.0.1:8156,密钥 \
        pytest tests/test_cua_bay_live.py -s

要在能访问这两个服务的机器上运行；会创建几个沙盒，结束后删除。
"""

from __future__ import annotations

import asyncio
import importlib
import os

import pytest
from astrbot.core.astr_agent_runtime.computer import computer_client as host
from astrbot.core.astr_agent_runtime.computer.booters import shipyard_neo as official
from conftest import PACKAGE
from test_cua_live import OTHER, Clock, options
from test_cua_service import CHAT_UMO, UMO, Lab

console_module = importlib.import_module(f"{PACKAGE}.core.cua.console")
SERVERS = {
    "shipyard_neo": ("SM_NEO_LIVE", "shipyard_neo", "/workspace"),
    "shipyard": ("SM_SHIP_LIVE", "shipyard", "$HOME/workspace"),
}


@pytest.fixture(params=SERVERS)
async def lab(request, tmp_path, monkeypatch):
    env, prefix, root = SERVERS[request.param]
    if not os.environ.get(env):
        pytest.skip(f"没有设置 {env}")
    saved: dict = {}

    class Prefs:
        async def session_get(self, umo, key, default=None):
            return saved.get((umo, key), default)

        async def session_put(self, umo, key, value):
            saved[umo, key] = dict(value)

        async def session_remove(self, umo, key):
            saved.pop((umo, key), None)

    monkeypatch.setattr(official, "sp", Prefs())
    url, token = os.environ[env].split(",")
    made = []

    async def build() -> Lab:
        item = Lab(tmp_path / "data", None)
        item.settings["provider_settings"]["sandbox"] = {
            "booter": request.param,
            f"{prefix}_endpoint": url,
            f"{prefix}_access_token": token,
            f"{prefix}_ttl": 3600,
            "shipyard_neo_profile": os.environ.get("SM_NEO_PROFILE", "python-default"),
        }
        await item.start()
        item.build, item.home, item.kind = build, root, request.param
        made.append(item)
        return item

    yield await build()
    lab = made[-1]
    for umo in list(lab.cua.db.sandboxes):
        await lab.cua.act(umo, "delete")
    await lab.plugin.terminate()
    host.session_booter.clear()


async def sh(lab, command, umo=UMO):
    out = await lab.use(f'cd "{lab.home}" && {command}', umo)
    assert out["exit_code"] == 0, out
    return out["stdout"]


async def test_lifecycle(lab):
    clock = Clock()
    await lab.on(cua_cpu=1, cua_memory_mb=1024)
    assert lab.cua.active, lab.cua.problem
    clock.lap("启用")
    await sh(lab, "echo hi")
    clock.lap("创建")
    booter = host.session_booter[UMO]
    assert "42" in str(await booter.python.exec("print(6*7)"))
    await sh(
        lab,
        "mkdir -p 项目/src .cache/x && echo 'print(1)' > 项目/src/a.py &&"
        " chmod 755 项目/src/a.py && ln -s src/a.py 项目/link && echo x > .cache/x/y",
    )
    await sh(lab, "dd if=/dev/urandom of=big.bin bs=1M count=80 2>/dev/null")
    await sh(lab, "mkdir many; for i in $(seq 2000); do echo $i > many/f$i; done")
    clock.lap("生成 80 MiB 和 2000 个小文件")
    await lab.cua.act(UMO, "save")
    clock.lap("保存它们")
    files = await lab.cua.db.files(UMO)
    assert "项目/src/a.py" in files and ".cache/x/y" not in files
    assert not any("social" in x for x in files), sorted(files)[:20]
    await lab.cua.act(UMO, "save")
    clock.lap("没有改动时保存")
    want = await sh(lab, "sha256sum big.bin; ls many | wc -l")
    ref = lab.cua.db.sandboxes[UMO].ref
    await lab.cua.act(UMO, "recycle")
    clock.lap("回收")
    assert not lab.cua.db.sandboxes
    assert await sh(lab, "sha256sum big.bin; ls many | wc -l") == want
    clock.lap("重新创建并恢复")
    assert lab.cua.db.sandboxes[UMO].ref != ref
    listing = await sh(lab, "ls -l 项目 项目/src; cat 项目/link; id -un; ls -A")
    print("\n", listing)
    assert "-rwxr-xr-x" in listing and "link -> src/a.py" in listing
    # 沙盒里的用户能改恢复出来的文件
    await sh(lab, "echo more >> 项目/src/a.py && rm big.bin")


async def test_console(lab, monkeypatch):
    monkeypatch.setattr(console_module, "RUN_SECONDS", 25)
    await lab.on()
    await lab.use()
    console = lab.cua.console
    opened = await console.open(UMO)
    print("\n ", opened)
    assert opened["mode"] == "shell"
    out = await console.run(
        UMO, "mkdir -p 文件 && cd 文件 && echo 你好 > a", opened["cwd"]
    )
    assert out["cwd"] == f"{opened['cwd']}/文件" and not out["code"], out
    out = await console.run(UMO, "cat a; echo bad >&2; exit 3", out["cwd"])
    assert out["stdout"].startswith("你好\n") and out["code"] == 3, out
    assert "bad" in out["stdout"] + out["stderr"], out
    out = await console.run(UMO, "echo before; sleep 100; echo after", out["cwd"])
    print("  超时：", out)
    assert out["timeout"] and "before" in out["stdout"] and "after" not in out["stdout"]
    assert (await console.run(UMO, "echo ok", out["cwd"]))["stdout"].strip() == "ok"


async def test_stop_restart_and_reload(lab):
    clock = Clock()
    await lab.on()
    await asyncio.gather(
        sh(lab, "echo 群 > who.txt"),
        sh(lab, "echo 成员 > who.txt", OTHER),
        sh(lab, "echo 私聊 > who.txt", CHAT_UMO),
    )
    clock.lap("同时创建三个")
    refs = {x.ref for x in lab.cua.db.sandboxes.values()}
    assert len(refs) == 3
    said = [(await sh(lab, "cat who.txt", x)).strip() for x in (UMO, OTHER, CHAT_UMO)]
    assert said == ["群", "成员", "私聊"]
    await lab.cua.act(UMO, "stop")
    clock.lap("停止")
    assert (await sh(lab, "cat who.txt")).strip() == "群"
    clock.lap("用到时恢复运行")
    # 热重载插件
    await lab.plugin.terminate()
    clock.lap("停用插件（保存三个）")
    assert (await sh(lab, "cat who.txt")).strip() == "群"
    fresh = await lab.build()
    await fresh.app.store.save_settings({"cua_enabled": True})
    await fresh.on()
    assert {x.ref for x in fresh.cua.db.sandboxes.values()} == refs
    assert len(fresh.cua.live) == 3
    clock.lap("重新接管三个")
    # AstrBot 重启：没保存的文件还在
    await sh(fresh, "echo 2 > unsaved.txt")
    for booter in host.session_booter.values():
        await fresh.cua._close(booter)
    host.session_booter.clear()
    fresh.cua.live.clear()
    await fresh.tick()
    assert (await sh(fresh, "cat unsaved.txt")).strip() == "2"
    clock.lap("重启后接上")
    had, _ = await host.reset_session_sandbox(fresh.context, UMO)
    assert had and not (await sh(fresh, "ls")).replace("skills", "").strip()
    clock.lap("/sandbox reset 后重新创建")


async def test_create_together(lab):
    """几个会话同时创建。"""
    await lab.on()
    umos = [f"qq:GroupMessage:{i}_100" for i in range(1, 5)]
    await asyncio.gather(*(sh(lab, f"echo {x} > a.txt", x) for x in umos))
    for umo in umos:
        assert (await sh(lab, "cat a.txt", umo)).strip() == umo


async def test_existing_files_are_kept(lab):
    """启用以前就在用。"""
    await sh(lab, "echo old > mine.txt")
    await lab.on()
    await lab.tick()
    assert lab.space().files == 1 and not lab.space().error, lab.space()
    assert (await sh(lab, "cat mine.txt")).strip() == "old"


@pytest.mark.parametrize("profile", ["browser-python", "browser-own"])
async def test_browser_login(lab, profile):
    """共用浏览器和每个沙盒自带浏览器两种配置。"""
    if lab.kind != "shipyard_neo":
        pytest.skip("Shipyard 没有浏览器")
    lab.settings["provider_settings"]["sandbox"]["shipyard_neo_profile"] = profile
    await lab.on()
    page = "https://httpbin.org/cookies"

    async def cookie(umo=UMO):
        await lab.use(umo=umo)
        browser = host.session_booter[umo].browser
        await browser.exec(f"open {page}", timeout=90)
        return (await browser.exec("eval document.cookie", timeout=30))["output"]

    # 共用的浏览器一直开着，之前别的沙盒登录过的也看得到
    print("\n  刚创建时看到的：", (await cookie()).strip(), end="")
    browser = host.session_booter[UMO].browser
    script = "document.cookie='login=me; Max-Age=99999; path=/'"
    await browser.exec(f'eval "{script}"', timeout=30)
    assert "login=me" in await cookie()
    print("\n  别的会话看到的：", (await cookie(OTHER)).strip(), end="")
    await lab.cua.act(UMO, "recycle")
    size = options.size_text(lab.space().logical)
    print(f"\n  保存了 {lab.space().files} 个文件，{size}", end="")
    print("\n  重新创建后看到的：", (await cookie()).strip())
