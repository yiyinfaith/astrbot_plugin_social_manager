"""插件页面接口、图片管理与大模型工具。"""

from __future__ import annotations

import io
import json

import pytest
from astrbot.api.provider import ProviderRequest
from astrbot.api.web import PluginRequest, bind_request_context
from conftest import ADMIN, GROUP, MEMBER, OTHER
from PIL import Image
from starlette.requests import Request

PREFIX = "/astrbot_plugin_social_manager/"


def make_request(body: bytes, content_type: str) -> PluginRequest:
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "query_string": b"",
        "headers": [(b"content-type", content_type.encode())],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
        "scheme": "http",
    }
    return PluginRequest(Request(scope, receive))


async def post(bot, path, **body):
    req = make_request(json.dumps(body).encode(), "application/json")
    with bind_request_context(req):
        response = await bot.routes[PREFIX + path]()
    return json.loads(response.body)


async def upload(bot, data: bytes):
    body = (
        b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\n'
        b"Content-Type: image/png\r\n\r\n" + data + b"\r\n--x--\r\n"
    )
    req = make_request(body, "multipart/form-data; boundary=x")
    with bind_request_context(req):
        response = await bot.routes[PREFIX + "images/upload"]()
    return json.loads(response.body)


def picture() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(buffer, "PNG")
    return buffer.getvalue()


SCOPE = {"platform_id": "qq", "group_id": GROUP}


async def test_bootstrap_groups_and_detail(bot):
    meta = await post(bot, "bootstrap")
    assert [p["id"] for p in meta["platforms"]] == ["qq"]
    assert len(meta["platforms"][0]["caps"]) == len(meta["caps"])
    assert all(p["category"] for p in meta["perms"])
    groups = await post(bot, "groups", platform_id="qq")
    assert groups["listed"]
    assert groups["groups"][0]["name"] == "测试群"
    detail = await post(bot, "group", **SCOPE)
    assert set(detail["sections"]) == set(meta["sections"]) - {
        "audit",
        "alert",
        "access",
        "inspect",
        "usable",
        "refuse",
        "persona",
        "qzone",
        "chat",
        "chat_guard",
        "chat_stats",
        "chat_broadcast",
        "chat_perms",
        "chat_cua",
        "chat_billing",
    }
    assert not any(s["own"] for s in detail["sections"].values())
    assert (await post(bot, "group", platform_id="没有"))["status"] == "error"


async def test_save_follow_and_reset(bot):
    config = (await post(bot, "group", **SCOPE))["sections"]["guard"]["config"]
    config["custom_ban_words"] = ["坏话"]
    saved = await post(bot, "group/section", **SCOPE, section="guard", config=config)
    assert saved["own"]
    assert saved["config"]["custom_ban_words"] == ["坏话"]
    # SDK 会拆开名为 data 的字段，响应里不能出现
    assert "data" not in saved
    saved = await post(bot, "group/section", **SCOPE, section="guard", config=None)
    assert not saved["own"]
    assert saved["config"]["custom_ban_words"] == []
    bad = {**config, "word_ban_time": -5}
    result = await post(bot, "group/section", **SCOPE, section="guard", config=bad)
    assert result["status"] == "error"
    assert not bot.app.store.own_sections("qq", GROUP)
    await post(bot, "group/section", **SCOPE, section="guard", config=config)
    await post(bot, "group/reset", **SCOPE)
    assert not bot.app.store.own_sections("qq", GROUP)


async def test_upload_preview_and_test_message(bot):
    result = await upload(bot, picture())
    assert result["url"].startswith("data:image/png;base64,")
    ref = result["ref"]
    assert (await post(bot, "image", ref=ref))["url"] == result["url"]
    config = {"enabled": False, "at": True, "text": "hi {nickname}", "images": [ref]}
    bot.qq.calls.clear()
    result = await post(bot, "test", **SCOPE, section="welcome", config=config)
    assert result == {"ok": True}
    assert bot.group_texts()[0].endswith("hi 测试用户[图片]")
    for section in ("leave", "kick"):
        config = {"text": "{nickname} {operator_name}", "images": []}
        assert (await post(bot, "test", **SCOPE, section=section, config=config))["ok"]
    result = await post(
        bot, "test", **SCOPE, section="leave", config={"text": "", "images": []}
    )
    assert "空" in result["message"]


@pytest.mark.parametrize("data", [b"", b"<svg></svg>", b"GIF89a"])
async def test_upload_rejects_non_images(bot, data):
    assert (await upload(bot, data))["status"] == "error"


@pytest.mark.parametrize("ref", ["local:../../a.png", "local:none.png", "file:///a"])
async def test_bad_image_refs(bot, ref):
    assert (await post(bot, "image", ref=ref))["status"] == "error"
    result = await post(
        bot, "group/section", **SCOPE, section="welcome", config={"images": [ref]}
    )
    assert result["status"] == "error"


async def test_unused_images_are_collected(bot, monkeypatch):
    used = await bot.app.images.save(picture())
    buffer = io.BytesIO()
    Image.new("RGB", (9, 9)).save(buffer, "PNG")
    unused = await bot.app.images.save(buffer.getvalue())
    await bot.app.store.save_section("qq", "", "welcome", {"images": [used]})
    assert await bot.app.images.collect_garbage() == 0
    monkeypatch.setitem(
        bot.app.images.collect_garbage.__func__.__globals__, "_GRACE", -10
    )
    assert await bot.app.images.collect_garbage() == 1
    assert bot.app.images.path(used)
    assert not bot.app.images.path(unused)


async def test_blacklist_curfew_and_delete(bot, monkeypatch):
    monkeypatch.setattr(bot.app.curfew, "now", lambda: "12:00")
    result = await post(bot, "blacklist", **SCOPE, users=["55", "66", "55"])
    assert [x["id"] for x in result["blacklist"]] == ["55", "66"]
    result = await post(bot, "curfew", **SCOPE, enable=True, start="23:00", end="6:00")
    assert result["curfew"]["end"] == "06:00"
    result = await post(bot, "curfew", **SCOPE, enable=True, start="25:00", end="6:00")
    assert result["status"] == "error"
    assert (await post(bot, "curfew", **SCOPE, enable=False))["curfew"] is None
    await post(bot, "group/delete", **SCOPE)
    assert not bot.app.store.blacklist("qq", GROUP)


async def test_clean_left_groups(bot, monkeypatch):
    store = bot.app.store
    await bot.say(MEMBER, "你好")
    for gid in ("901", "902", "903"):
        await store.save_section("qq", gid, "guard", {"word_ban_time": 5})
    # 903 所属的账号没有连接，不能当成已退出
    store._groups["qq", "903"] = {"self_ids": ["777"]}
    rows = (await post(bot, "groups", platform_id="qq"))["groups"]
    left = {x["id"]: x["gone"] for x in rows if not x["joined"]}
    assert left == {"901": True, "902": True, "903": False}
    result = await post(bot, "group/clean", platform_id="qq", ids=["901", "903", GROUP])
    assert result["deleted"] == ["901"]
    assert {"902", "903", GROUP} <= {
        x["id"] for x in (await post(bot, "groups", platform_id="qq"))["groups"]
    }
    # 另一个账号的群列表没查到，不知道属于谁的群也不能当成已退出
    ops = bot.app.ops["qq"]
    mine = ops.own_ids()
    monkeypatch.setattr(type(ops), "own_ids", lambda self: [*mine, "888"])
    result = await post(bot, "group/clean", platform_id="qq", ids=["902"])
    assert result["deleted"] == []
    monkeypatch.undo()
    # 协议端说一个群都没有，多半是还没加载好
    bot.qq.replies["get_group_list"] = []
    result = await post(bot, "group/clean", platform_id="qq", ids=["902"])
    assert result["deleted"] == []


async def test_default_blacklist_covers_groups(bot):
    await post(bot, "blacklist", platform_id="qq", group_id="", users=["55"])
    await bot.request("55")
    assert bot.qq.named("set_group_add_request")[0]["approve"] is False


async def test_settings(bot):
    body = {
        "admins": ["5", "6"],
        "llm_auth": True,
        "at_enabled": False,
        "at_all_auth": False,
        "at_prompt": "写 [at:QQ号]",
        "spam_count": 8,
        "spam_interval": 1.5,
    }
    saved = (await post(bot, "settings", **body))["settings"]
    assert {key: saved[key] for key in body} == body
    bad = {**body, "spam_count": 1}
    assert (await post(bot, "settings", **bad))["status"] == "error"
    # 重新打开数据库后设置还在
    await bot.app.store.close()
    await bot.app.store.open()
    assert bot.app.store.settings() == saved


async def test_reset_all_groups(bot):
    await bot.app.store.save_section("qq", GROUP, "guard", {"word_ban_time": 5})
    await bot.app.store.save_section("qq", "", "guard", {"word_ban_time": 9})
    assert (await post(bot, "default/reset", platform_id="qq", kind="group"))["ok"]
    assert not bot.app.store.own_sections("qq", GROUP)
    # 平台默认保留
    assert bot.app.store.section("qq", GROUP, "guard")["word_ban_time"] == 9


async def member_event(bot, uid):
    event = await bot.event(bot._payload(uid, ["帮我"], GROUP, 1))
    bot.qq.calls.clear()
    return event


async def test_llm_tools_respect_permission(bot):
    tool = bot.plugin.manage_group
    text = await tool(await member_event(bot, MEMBER), "ban", OTHER, 60, need_auth=True)
    assert "权限" in text
    assert not bot.qq.named("set_group_ban")
    text = await tool(await member_event(bot, ADMIN), "ban", OTHER, 60, need_auth=True)
    assert "已将" in text
    # 机器人自主决定：允许时放行，关闭后按发言人权限判断
    text = await tool(
        await member_event(bot, MEMBER), "ban", OTHER, 60, need_auth=False
    )
    assert "已将" in text
    # 字符串 "true" 也要当成需要鉴权
    text = await tool(
        await member_event(bot, MEMBER), "ban", OTHER, 60, need_auth="true"
    )
    assert "权限" in text
    await bot.app.store.save_settings({"llm_auth": True})
    text = await tool(
        await member_event(bot, MEMBER), "ban", OTHER, 60, need_auth=False
    )
    assert "权限" in text


async def test_llm_tools_kept_in_group(bot):
    removed = []

    class Tools:
        def remove_tool(self, name):
            removed.append(name)

    request = ProviderRequest(func_tool=Tools())
    event = await member_event(bot, MEMBER)
    await bot.plugin.prepare_request(event, request)
    assert removed == []


async def test_llm_upload_rejects_private_address(bot):
    event = await member_event(bot, ADMIN)
    upload = bot.plugin.manage_group
    text = await upload(event, "upload_file", path="a.txt", url="http://127.0.0.1/a")
    assert "已上传" not in str(text)
    text = await upload(event, "upload_file", path="a.txt", url="/etc/passwd")
    assert "http" in str(text)


async def test_merged_tools(bot):
    event = await member_event(bot, ADMIN)
    tools = bot.plugin
    group = tools.manage_group
    assert "action" in await group(event, "rename")
    assert "action" in await group(event, None, OTHER)
    assert "card" in await group(event, "edit_member", OTHER)
    text = await group(event, "edit_member", OTHER, card="新名", title="头衔")
    assert len(text.splitlines()) == 2 and "群昵称" in text
    assert bot.qq.named("set_group_card")[0]["card"] == "新名"
    # 只改一项时不碰另一项
    assert len((await group(event, "edit_member", OTHER, card="")).splitlines()) == 1
    assert bot.qq.named("set_group_card")[1]["card"] == ""
    assert "message_id" in await group(event, "set_essence")
    assert "name" in await group(event, "edit_group")
    assert "url" in await group(event, "upload_file")
    await group(event, "set_essence", message_id="7")
    await group(event, "unset_essence", message_id="7")
    assert bot.qq.named("set_essence_msg") and bot.qq.named("delete_essence_msg")
    await group(event, "edit_group", name="新群名")
    assert bot.qq.named("set_group_name")[0]["group_name"] == "新群名"


async def test_whole_ban_needs_explicit_action(bot):
    """漏写 user_id 只能报错，不能变成全体禁言。"""
    tool, event = bot.plugin.manage_group, await member_event(bot, ADMIN)
    for action in ("ban", "unban", "kick", "block", "edit_member"):
        assert "user_id" in await tool(event, action)
    assert "全体成员" in await tool(event, "ban_all", OTHER)
    assert not bot.qq.named("set_group_whole_ban")
    await tool(event, "ban_all")
    await tool(event, "unban_all")
    assert [c["enable"] for c in bot.qq.named("set_group_whole_ban")] == [True, False]


async def test_kick_tools_always_check_permission(bot):
    tool = bot.plugin.manage_group
    for action in ("kick", "block"):
        event = await member_event(bot, MEMBER)
        assert "权限" in await tool(event, action, OTHER, need_auth=False)
    assert not bot.qq.named("set_group_kick")
    assert "失败" not in await tool(await member_event(bot, ADMIN), "block", OTHER)
    assert bot.qq.named("set_group_kick")


async def test_empty_need_auth_still_checks_permission(bot):
    tool = bot.plugin.manage_group
    for value in (None, "", "null"):
        event = await member_event(bot, MEMBER)
        assert "权限" in await tool(event, "ban", OTHER, 60, need_auth=value)
    assert not bot.qq.named("set_group_ban")


async def test_group_information_lists(bot):
    tool, event = bot.plugin.get_group_information, await member_event(bot, ADMIN)
    bot.qq.replies["_get_group_notice"] = [
        {
            "notice_id": "n",
            "sender_id": 1,
            "publish_time": 0,
            "message": {"text": "甲&nbsp;&amp;&#10;&lt;乙&gt;"},
        }
    ]
    text = await tool(event, "notices")
    assert "甲 &\n<乙>" in text
    for kind in ("essence", "files"):
        assert "kind" not in await tool(event, kind)
    assert bot.qq.named("get_essence_msg_list")
    assert bot.qq.named("get_group_root_files")


async def test_filter_keeps_tool_with_any_command(bot, monkeypatch):
    import sys

    main = sys.modules[type(bot.plugin).__module__]
    removed = []

    class Tools:
        def remove_tool(self, name):
            removed.append(name)

    # 只让「取消禁言」可用：禁言工具应保留，其他全部移除
    monkeypatch.setattr(main, "available", lambda cmd, caps: cmd.key == "unban")
    request = ProviderRequest(func_tool=Tools())
    await bot.plugin.prepare_request(await member_event(bot, MEMBER), request)
    assert "manage_group" not in removed
    assert set(removed) == set(main.TOOL_COMMANDS) - {"manage_group"}
