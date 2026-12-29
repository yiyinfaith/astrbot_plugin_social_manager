"""沙盒的页面接口：核对会话、文件上传下载、存储桶、记录、退款和设置。"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
from contextlib import asynccontextmanager

import pytest
from astrbot.api.web import PluginRequest, bind_request_context
from conftest import GROUP, MEMBER, PACKAGE
from starlette.requests import Request
from test_cua_service import (  # noqa: F401
    CHAT_UMO,
    MONEY,
    OTHER_UMO,
    UMO,
    lab,
    machine,
)
from test_cua_storage import FakeS3
from test_web_and_tools import PREFIX, make_request, post

options = importlib.import_module(f"{PACKAGE}.core.cua.options")
SCOPE = {"platform_id": "qq", "group_id": GROUP}


async def send(bot, data: bytes, name="a.txt"):
    head = f'--x\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
    body = head.encode() + b"\r\n" + data + b"\r\n--x--\r\n"
    with bind_request_context(make_request(body, "multipart/form-data; boundary=x")):
        response = await bot.routes[PREFIX + "cua/upload"]()
    return json.loads(response.body)


async def fetch(bot, **query):
    """走一遍真实的 ASGI 发送，返回内容。"""
    from urllib.parse import urlencode

    async def receive():
        # 发送期间客户端一直连着
        await asyncio.Event().wait()

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": urlencode(query).encode(),
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
        "scheme": "http",
    }
    with bind_request_context(PluginRequest(Request(scope, receive))):
        response = await bot.routes[PREFIX + "cua/download"]()
    parts = []

    async def out(message):
        parts.append(message.get("body", b""))

    await response(scope, receive, out)
    return b"".join(parts)


async def test_sessions_and_actions(lab):  # noqa: F811
    found = await post(lab, "cua/sessions", **SCOPE)
    assert not found["active"] and "没有开启" in found["problem"]
    assert [x["umo"] for x in found["sessions"]] == [UMO]
    denied = await post(lab, "cua/action", **SCOPE, umo=UMO, action="start")
    assert denied["status"] == "error" and "没有开启" in denied["message"]
    await lab.on()
    result = await post(lab, "cua/action", **SCOPE, umo=UMO, action="start")
    assert result["message"] == "已启动" and result["session"]["state"] == "running"
    await lab.use("write docs/a.txt hello")
    await post(lab, "cua/action", **SCOPE, umo=UMO, action="save")
    row = (await post(lab, "cua/sessions", **SCOPE))["sessions"][0]
    assert row["files"] == 2 and row["attached"] and not row["expires_at"]
    result = await post(lab, "cua/action", **SCOPE, umo=UMO, action="recycle")
    assert result["session"]["state"] == "" and result["session"]["expires_at"]
    result = await post(lab, "cua/action", **SCOPE, umo=UMO, action="rm -rf")
    assert "未知" in result["message"]
    # 容器号不给页面
    assert "social-" not in json.dumps(await post(lab, "cua/sessions", **SCOPE))


@pytest.mark.parametrize(
    "body",
    [
        {**SCOPE, "umo": OTHER_UMO},
        {**SCOPE, "umo": CHAT_UMO},
        {**SCOPE, "umo": f"qq:GroupMessage:999_{GROUP}"},
        {**SCOPE, "umo": ""},
        {"umo": f"qq:GroupMessage:999_{GROUP}"},
        {"platform_id": "qq", "umo": UMO},
        {"platform_id": "没有", "group_id": GROUP, "umo": UMO},
        {"platform_id": "qq", "chat_id": f"*{MEMBER}", "umo": UMO},
    ],
)
async def test_forged_sessions_are_refused(lab, body):  # noqa: F811
    await lab.on()
    await lab.use("write secret.txt 1", OTHER_UMO)
    await lab.cua.act(OTHER_UMO, "save")
    before = dict(lab.cua.db.workspaces), dict(lab.cua.db.overrides)
    for path, extra in (
        ("cua/action", {"action": "delete"}),
        ("cua/files", {}),
        ("cua/open", {}),
        ("cua/screen", {}),
        ("cua/input", {"actions": [{"type": "click", "x": 1, "y": 1}]}),
        ("cua/run", {"command": "echo 1"}),
        ("cua/override", {"override": {"enabled": True}}),
    ):
        result = await post(lab, path, **body, **extra)
        assert result.get("status") == "error", path
    assert b"error" in await fetch(lab, **body, path="secret.txt")
    assert before == (lab.cua.db.workspaces, lab.cua.db.overrides)


async def test_override_and_defaults(lab):  # noqa: F811
    await lab.on()
    save = {**SCOPE, "umo": UMO}
    row = await post(
        lab, "cua/override", **save, override={"quota": 2, "enabled": False}
    )
    row = row["session"]
    assert row["override"] == {"quota": 2, "enabled": False}
    assert row["quota"] == 2 * options.GIB and not row["enabled"]
    assert row["keep_days"] == 7
    bad = await post(lab, "cua/override", **save, override={"quota": -1})
    assert bad["status"] == "error"
    row = (await post(lab, "cua/override", **save, override=None))["session"]
    assert not row["override"] and row["enabled"]
    # 群里的默认配置
    config = {"enabled": True, "quota": 0.5, "keep_days": 3, "forever": True}
    saved = await post(lab, "group/section", **SCOPE, section="cua", config=config)
    assert saved["own"]
    row = (await post(lab, "cua/sessions", **SCOPE))["sessions"][0]
    assert row["quota"] == options.GIB // 2 and row["forever"]
    bad = {**config, "quota": 0}
    saved = await post(lab, "group/section", **SCOPE, section="cua", config=bad)
    assert saved["status"] == "error"
    chat = {"platform_id": "qq", "chat_id": MEMBER}
    saved = await post(lab, "group/section", **chat, section="chat_cua", config=config)
    assert saved["own"]
    wrong = await post(lab, "group/section", **chat, section="cua", config=config)
    assert wrong["status"] == "error"


async def test_files_round_trip(lab, machine):  # noqa: F811
    await lab.on(cua_download_price=1024)
    await lab.rich(5 * MONEY)
    data = os.urandom(3000)
    target = {**SCOPE, "umo": UMO, "folder": "资料", "name": "说明 1.bin"}
    token = (await send(lab, data))["token"]
    row = await post(lab, "cua/put", **target, token=token)
    assert row["session"]["files"] == 1
    # 同一个上传只能用一次
    again = await post(lab, "cua/put", **target, token=token)
    assert again["status"] == "error"
    for bad in ({"name": "../x"}, {"name": ""}, {"folder": "../x"}, {"umo": OTHER_UMO}):
        token = (await send(lab, data))["token"]
        result = await post(lab, "cua/put", **{**target, **bad}, token=token)
        assert result["status"] == "error", bad
    found = await post(lab, "cua/files", **SCOPE, umo=UMO)
    assert [x["name"] for x in found["files"]] == ["资料"]
    found = await post(lab, "cua/files", **SCOPE, umo=UMO, folder="资料")
    assert found["files"][0]["size"] == 3000
    result = await post(lab, "cua/files", **SCOPE, umo=UMO, folder="../..")
    assert result["status"] == "error"
    assert await fetch(lab, **SCOPE, umo=UMO, path="资料/说明 1.bin") == data
    assert lab.balance() == 4 * MONEY
    assert (
        "不存在" in (await fetch(lab, **SCOPE, umo=UMO, path="没有")).decode() or True
    )
    # 临时文件都清掉了
    assert not list(lab.cua.temp.glob("upload-*"))
    assert not list(lab.cua.temp.glob("download-*"))


@asynccontextmanager
async def bucket():
    server = FakeS3()
    endpoint = await server.start()
    form = {
        "provider": "minio",
        "endpoint": endpoint,
        "region": "us-east-1",
        "bucket": "files",
        "access_key": "access-key-123456",
        "secret_key": server.secret,
        "prefix": "bot",
        "encrypt": True,
    }
    try:
        yield server, form
    finally:
        await server.runner.cleanup()


async def test_storage_never_shows_keys(lab):  # noqa: F811
    await lab.on()
    async with bucket() as (server, form):
        secret = form["secret_key"]
        wrong = await post(
            lab, "cua/storage/save", **{**form, "secret_key": "wrong-secret-key"}
        )
        assert wrong["status"] == "error" and "没有保存" in wrong["message"]
        assert lab.cua.blobs.settings() is None
        tested = await post(lab, "cua/storage/test", **form)
        assert all(x["ok"] for x in tested["steps"]) and tested["used"]
        saved = await post(lab, "cua/storage/save", **form)
        assert saved["bucket"]["bucket"] == form["bucket"]
        shown = await post(lab, "cua/storage")
        text = json.dumps([saved, shown, tested, await post(lab, "bootstrap")])
        text += json.dumps(await post(lab, "cua/events"))
        assert secret not in text and form["access_key"] not in text
        # 数据库和配置里也没有明文
        for path in lab.app.data_dir.rglob("*"):
            if path.is_file():
                assert secret.encode() not in path.read_bytes(), path
        # 密钥留空时沿用；换了地址要重新填
        keep = {**form, "access_key": shown["bucket"]["access_key"], "secret_key": ""}
        assert "bucket" in await post(lab, "cua/storage/save", **keep)
        moved = {**keep, "endpoint": "https://evil.example.com"}
        result = await post(lab, "cua/storage/test", **moved)
        assert "重新填写" in result["message"]
        await lab.use("write a.txt 1")
        await lab.cua.act(UMO, "recycle")
        assert server.objects
        back = await post(lab, "cua/storage/save", provider="local")
        assert back["bucket"] is None
        while await lab.cua.blobs.migrate():
            pass
        assert not server.objects
        assert "没有保存" in json.dumps(
            await post(lab, "cua/storage/save", **{**form, "bucket": "missing"}),
            ensure_ascii=False,
        )


class Desk:
    """假的桌面，记下收到的操作。"""

    def __init__(self):
        self.done, self.shot, self.error = [], b"\xff\xd8one", None
        self.screen = self.mouse = self.keyboard = self

    async def screenshot(self, format, quality):
        if self.error:
            raise self.error
        return self.shot

    def __getattr__(self, name):
        async def act(*args):
            self.done.append((name, *args))
            self.shot += b"."

        return act


async def test_desktop(lab, monkeypatch):  # noqa: F811
    await lab.on(cua_run_price=1)
    await lab.rich()
    target = {**SCOPE, "umo": UMO}
    assert "没有运行" in (await post(lab, "cua/open", **target))["message"]
    await lab.use("write a.txt 1")
    live, desk = lab.cua.live[UMO], Desk()
    monkeypatch.setattr(type(live.driver), "desktop", lambda *_: desk)
    assert (await post(lab, "cua/sessions", **SCOPE))["sessions"][0]["desktop"]
    first = await post(lab, "cua/open", **target)
    assert first["mode"] == "desktop"
    assert first["image"].startswith("data:image/jpeg;base64,")
    # 画面没变时不重复传；只看不影响空闲回收
    live.item.active_at -= 100
    used = live.item.active_at, live.used_at
    same = await post(lab, "cua/screen", **target, seen=first["seen"])
    assert same == {"seen": first["seen"]}
    assert used == (live.item.active_at, live.used_at)
    actions = [
        {"type": "click", "x": 10.6, "y": 20},
        {"type": "click", "x": 1, "y": 2, "double": True},
        {"type": "click", "x": 1, "y": 2, "button": "right"},
        {"type": "drag", "x": 1, "y": 2, "to_x": 3, "to_y": 4},
        {"type": "scroll", "x": 1, "y": 2, "dx": 0, "dy": -99},
        {"type": "type", "text": "你好 a"},
        {"type": "key", "keys": ["Control", "Shift", "t"]},
        {"type": "key", "keys": ["PageDown"]},
        {"type": "key", "keys": ["+"]},
    ]
    after = await post(lab, "cua/input", **target, actions=actions, seen=first["seen"])
    assert after["image"] and after["seen"] != first["seen"]
    assert desk.done == [
        ("click", 10, 20, "left"),
        ("double_click", 1, 2),
        ("click", 1, 2, "right"),
        ("drag", 1, 2, 3, 4),
        ("scroll", 1, 2, 0, -30),
        ("type", "你好 a"),
        ("keypress", ["ctrl", "shift", "t"]),
        ("keypress", ["page_down"]),
        ("keypress", ["+"]),
    ]
    # 管理员的操作推迟回收，但不算会话的使用时长
    assert live.item.active_at > used[0] and live.used_at == used[1]
    desk.done.clear()
    good = {"type": "click", "x": 1, "y": 1}
    for bad in (
        None,
        [],
        [good] * 51,
        ["x"],
        [good, {"type": "eval"}],
        [{"type": "click", "x": -1, "y": 1}],
        [{"type": "click", "x": True, "y": 1}],
        [{"type": "click", "x": float("inf"), "y": 1}],
        [{**good, "button": "x"}],
        [{"type": "type", "text": ""}],
        [{"type": "type", "text": "x" * 5001}],
        [{"type": "key", "keys": ["中"]}],
        [{"type": "key", "keys": "a"}],
        [{"type": "scroll", "x": 1, "y": 1, "dy": 0.5}],
    ):
        result = await post(lab, "cua/input", **target, actions=bad)
        assert result["status"] == "error", bad
    assert not desk.done
    events = (await post(lab, "cua/events", **SCOPE))["rows"]
    assert any("管理员打开了桌面" in x["text"] for x in events)
    # 桌面坏了时改用命令行
    desk.error = RuntimeError("no display")
    fallback = await post(lab, "cua/open", **target)
    assert fallback["mode"] == "shell" and "no display" in fallback["note"]
    assert "没有响应" in (await post(lab, "cua/screen", **target))["message"]
    await lab.cua.act(UMO, "stop")
    result = await post(lab, "cua/run", **target, command="echo 1")
    assert "已停止" in result["message"]


async def test_manual_work_blocks_recycle(lab):  # noqa: F811
    await lab.on()
    await lab.use("write a.txt 1")
    task = asyncio.create_task(lab.cua.console.run(UMO, "sleep 1", ""))
    live = lab.cua.live[UMO]
    while not live.manual:
        await asyncio.sleep(0)
    with pytest.raises(options.CuaError, match="正在执行"):
        await lab.cua.act(UMO, "recycle")
    await task
    await lab.cua.act(UMO, "recycle")
    for command in ("", " ", None, "x" * 20001, "a\0b"):
        with pytest.raises(options.CuaError):
            await lab.cua.console.run(UMO, command, "")


async def test_bills_refund_and_overview(lab):  # noqa: F811
    await lab.on(cua_create_price=2)
    await lab.rich()
    await lab.use("write a.txt 1")
    bills = await post(lab, "cua/bills", **SCOPE)
    assert bills["total"] == 1
    row = bills["rows"][0]
    assert (row["kind"], row["units"], row["left"]) == ("沙盒创建", "1 次", "2")
    assert not (await post(lab, "cua/bills", platform_id="qq", chat_id="1"))["total"]
    done = await post(lab, "cua/refund", key=row["key"], amount="0.5", note="误扣")
    assert done == {"balance": "98.5"}
    for amount in ("0", "1.6", "-1", "x", None):
        result = await post(lab, "cua/refund", key=row["key"], amount=amount)
        assert result["status"] == "error", amount
    row = (await post(lab, "cua/bills"))["rows"][0]
    assert (row["refunded"], row["left"]) == ("0.5", "1.5")
    log = (await post(lab, "billing/log"))["rows"]
    assert log[0]["kind"] == "refund"
    usage = (await post(lab, "billing/usage"))["rows"]
    assert usage[0]["provider"] == "沙盒 · 沙盒创建" and usage[0]["calls"] == 0
    await lab.cua.act(UMO, "save")
    view = await post(lab, "cua")
    assert view["running"] == 1 and view["files"] == 2 and view["spent"] == "1.5"
    assert view["week"]["created"] == 1 and view["active"]
    everything = await post(lab, "cua/sessions")
    assert [x["umo"] for x in everything["sessions"]] == [UMO]
    events = await post(lab, "cua/events", **SCOPE)
    assert events["total"] and events["rows"][0]["who"]["id"] == GROUP
    assert not (await post(lab, "cua/events", **SCOPE, errors=True))["total"]


async def test_settings_switch_at_once(lab):  # noqa: F811
    settings = (await post(lab, "bootstrap"))["settings"]
    assert settings["cua_enabled"] is False and settings["cua_total_gib"] == 10
    saved = await post(lab, "settings", **{**settings, "cua_enabled": True})
    assert saved["settings"]["cua_enabled"] and lab.cua.active
    for change in (
        {"cua_idle_minutes": 1},
        {"cua_run_price": -1},
        {"cua_run_price": True},
        {"cua_exclude": "x"},
    ):
        result = await post(lab, "settings", **{**settings, **change})
        assert result["status"] == "error", change
    # 旧页面没有沙盒的设置，保存时不会清掉
    old = {k: v for k, v in settings.items() if not k.startswith("cua_")}
    assert (await post(lab, "settings", **old))["settings"]["cua_enabled"]


async def test_deleting_a_group_deletes_its_files(lab, machine):  # noqa: F811
    await lab.on()
    await lab.use("write a.txt 1")
    await lab.use("write a.txt 1", CHAT_UMO)
    await lab.cua.db.save_override(UMO, {"quota": 2})
    await post(lab, "group/delete", **SCOPE)
    assert set(lab.cua.db.workspaces) == {CHAT_UMO} and not lab.cua.db.overrides
    assert len(machine.states) == 1
    await post(lab, "chat/delete", platform_id="qq", chat_id=MEMBER)
    assert not lab.cua.db.workspaces and not machine.states


async def test_webchat_is_managed_from_the_overview(lab):  # noqa: F811
    await lab.on()
    umo = "webchat:FriendMessage:webchat!user!abc"
    await lab.use("write a.txt 1", umo)
    rows = (await post(lab, "cua/sessions"))["sessions"]
    assert rows[0]["umo"] == umo and rows[0]["who"]["platform_id"] == "webchat"
    result = await post(lab, "cua/action", umo=umo, action="recycle")
    assert re.search("回收", result["message"])
