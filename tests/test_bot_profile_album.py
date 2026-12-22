"""bot管理、资料卡片、群相册和群信息工具。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
from functools import partial

import pytest
from conftest import ADMIN, BOT, GROUP, MEMBER, OTHER, OWNER, PACKAGE, SUPER, at, reply
from PIL import Image
from test_web_and_tools import member_event, picture, post

schema = sys.modules[f"{PACKAGE}.core.schema"]
profile_image = sys.modules[f"{PACKAGE}.core.profile_image"]
chat_image = sys.modules[f"{PACKAGE}.core.chat_image"]
base = sys.modules[f"{PACKAGE}.core.platforms.base"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """头像和表情图都不联网。"""

    async def read(source):
        if source.startswith("base64://"):
            return base64.b64decode(source[9:])
        if source.startswith("http://img/"):
            return picture()
        raise base.OpError("没有网络")

    for name in ("profile", "album", "bot"):
        monkeypatch.setattr(
            sys.modules[f"{PACKAGE}.core.services.{name}"], "read_image", read
        )
    monkeypatch.setattr(chat_image.EmojiSource, "offline_until", float("inf"))


def image_segment():
    return {"type": "image", "data": {"file": "a.png", "url": "http://img/a.png"}}


def decode(text: str) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(text.removeprefix("base64://"))))


def sent_images(bot, action="send_group_msg"):
    return [p["message"][0] for p in bot.qq.named(action)]


# ---------- 资料卡片 ----------


async def test_profile_command(bot):
    bot.qq.replies["send_group_msg"] = {"message_id": 5}
    await bot.app.store.save_section("qq", "", "profile", {"recall_time": 0})
    assert await bot.say(MEMBER, "/盒") == ""
    assert bot.stopped
    assert str(bot.qq.named("get_stranger_info")[-1]["user_id"]) == MEMBER
    assert decode(sent_images(bot)[0]["data"]["file"]).width > 200
    await bot.say(MEMBER, "/开盒 ", at(OTHER), " 55")
    assert len(sent_images(bot)) == 2
    quoted = bot.remember(ADMIN, "hi")
    await bot.say(MEMBER, reply(quoted), "/盒")
    assert str(bot.qq.named("get_stranger_info")[-1]["user_id"]) == ADMIN
    assert "不是 QQ 号" in await bot.say(MEMBER, "/盒 小红")
    assert "机器人自己" in await bot.say(MEMBER, f"/盒 {BOT}")
    assert not sent_images(bot)


async def test_profile_protect_and_permission(bot):
    store = bot.app.store
    await store.save_section("qq", "", "profile", {"protect": [OTHER]})
    # 群里单独设置后，默认名单仍然有效
    await store.save_section("qq", GROUP, "profile", {"protect": [ADMIN]})
    for uid in (OTHER, ADMIN, SUPER):
        assert "保护名单" in await bot.say(MEMBER, f"/盒 {uid}")
        assert not sent_images(bot)
    assert await bot.say(OTHER, "/盒") == ""
    items = store.section("qq", GROUP, "perms")["items"]
    await store.save_section(
        "qq", GROUP, "perms", {"items": {**items, "get_qq_profile": "管理员"}}
    )
    assert "管理员" in await bot.say(MEMBER, f"/盒 {OWNER}")
    # 查自己不受权限限制
    assert await bot.say(MEMBER, "/盒") == ""
    assert sent_images(bot)


async def test_profile_private_is_open_by_default(bot):
    assert await bot.say(MEMBER, "/盒", group="") == ""
    assert sent_images(bot, "send_private_msg")
    assert await bot.say(MEMBER, "/群列表", group="") == ""
    assert not bot.qq.named("get_group_list")
    await bot.app.store.save_section("qq", "", "chat_perms", {"allow": []})
    await bot.say(MEMBER, "/盒", group="")
    assert not sent_images(bot, "send_private_msg") and bot.woken


async def test_profile_unknown_user_and_recall(bot, monkeypatch):
    bot.qq.replies["get_stranger_info"] = {"user_id": 77, "nickname": ""}
    assert "没有查到" in await bot.say(MEMBER, "/盒 77")
    del bot.qq.replies["get_stranger_info"]
    bot.qq.replies["send_group_msg"] = {"message_id": 5}
    real = asyncio.sleep
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        await real(0)

    service = sys.modules[f"{PACKAGE}.core.services.profile"]
    monkeypatch.setattr(service.asyncio, "sleep", sleep)
    await bot.say(MEMBER, "/盒")
    assert 10 in waits
    assert bot.qq.named("delete_msg") == [{"message_id": 5, "self_id": int(BOT)}]


async def test_profile_shown_on_join_and_leave(bot):
    await bot.notice("group_increase", "55")
    assert not sent_images(bot)
    config = {"enter": True, "leave": True, "protect": ["66"]}
    await bot.app.store.save_section("qq", GROUP, "profile", config)
    await bot.notice("group_increase", "56")
    assert len(sent_images(bot)) == 1
    await bot.notice("group_increase", "66")
    assert not sent_images(bot)
    await bot.notice("group_decrease", "56", sub_type="leave")
    assert len(sent_images(bot)) == 1
    await bot.notice("group_decrease", "57", sub_type="kick", operator_id=int(ADMIN))
    assert not sent_images(bot)
    # 黑名单里的人进群会被移出，不展示
    await bot.app.store.block("qq", GROUP, "58")
    await bot.notice("group_increase", "58")
    assert not sent_images(bot)


def test_profile_lines():
    assert list(profile_image._FIELDS) == list(schema.PROFILE_FIELDS)
    stranger = {
        "user_id": 1,
        "nickname": "小明",
        "phone_num": "13812345678",
        "birthday_year": 2020,
        "birthday_month": 1,
        "birthday_day": 10,
        "qqLevel": 85,
        "country": "中国",
        "province": "四川",
        "city": "成都",
        "homeTown": "49-98-1",
        "makeFriendCareer": 13,
        "labels": ["a", "b"],
        "long_nick": "签" * 40,
        "reg_time": 1500000000,
    }
    member = {"level": "12", "role": "admin", "join_time": 1700000000, "card": "名片"}
    lines = profile_image.profile_lines(stranger, member, schema.PROFILE_FIELDS)
    for line in (
        "电话：138****5678",
        "星座：摩羯座",
        "生肖：猪🐖",  # 2020 年春节前
        "QQ等级：👑🌞🌙⭐(85)",
        "现居：四川-成都",
        "家乡：北京",
        "职业：学生",
        "个性标签：a、b",
        "群身份：管理员",
        "群等级：12级",
        "群昵称：名片",
        "加群时间：2023-11-15",
    ):
        assert line in lines
    assert all(len(line) <= 30 for line in lines)
    lines = profile_image.profile_lines(stranger, {}, ["电话", "群身份", "年龄"], False)
    assert lines == ["电话：13812345678"]


@pytest.mark.parametrize(
    "stranger",
    [
        {"qqLevel": "x", "birthday_year": 0, "labels": None, "reg_time": 10**30},
        {"birthday_year": 2020, "birthday_month": 13, "birthday_day": 40, "age": "?"},
        {"homeTown": "1", "kBloodType": [], "makeFriendCareer": 99, "country": "美国"},
    ],
)
def test_profile_lines_survive_odd_values(stranger):
    profile_image.profile_lines(stranger, {"level": None}, schema.PROFILE_FIELDS)


async def test_profile_tool(bot):
    async def tool(event, uid, send_image=True):
        return await bot.plugin.manage_contact(
            event, "view_profile", uid, send_image=send_image
        )

    event = await member_event(bot, MEMBER)
    text = await tool(event, OTHER, False)
    assert "昵称：小红" in text and not sent_images(bot)
    assert "已发到" in await tool(event, OTHER, "true")
    assert sent_images(bot)
    assert "保护名单" in await tool(event, SUPER)
    assert "QQ 号" in await tool(event, "abc")


# ---------- 群相册 ----------

ALBUMS = [
    {"id": "a", "name": "日常", "picNum": 3},
    {"id": "b", "name": "旅行 2024"},
    {"id": "c", "name": "7"},
]


def uploads(bot):
    return bot.qq.named("upload_image_to_qun_album")


def history(bot, rows):
    """rows 为 (消息 ID, 发送者, 内容)，旧的在前。"""
    messages = [
        {
            "message_id": mid,
            "user_id": int(uid),
            "time": 1700000000 + i,
            "message": content
            if isinstance(content, list)
            else [{"type": "text", "data": {"text": content}}],
        }
        for i, (mid, uid, content) in enumerate(rows)
    ]

    def answer(params):
        if anchor := params.get("message_id"):
            end = next(i for i, m in enumerate(messages) if m["message_id"] == anchor)
            return {"messages": messages[: end + 1][-params["count"] :]}
        return {"messages": messages[-params["count"] :]}

    bot.qq.replies["get_group_msg_history"] = answer


async def test_album_upload_image(bot):
    bot.qq.replies["get_group_album_list"] = ALBUMS
    for text, album in (("", "a"), (" 旅行 2024", "b"), (" 7", "c")):
        mid = bot.remember(OTHER, image_segment())
        answer = await bot.say(MEMBER, reply(mid), f"/上传群相册{text}")
        assert "已上传" in answer
        assert uploads(bot)[0]["album_id"] == album
        assert uploads(bot)[0]["file"].startswith("base64://")
    assert "日常" in await bot.say(MEMBER, "/上传群相册 没有", image_segment())
    assert not uploads(bot)
    await bot.app.store.save_section("qq", GROUP, "album", {"name": "旅行 2024"})
    await bot.say(MEMBER, "/上传群相册", image_segment())
    assert uploads(bot)[0]["album_id"] == "b"
    assert "引用" in await bot.say(MEMBER, "/上传群相册")


async def test_album_upload_chat_image(bot):
    bot.qq.replies["get_group_album_list"] = ALBUMS
    rows = [(i, (MEMBER, OTHER)[i % 2], f"第{i}条 😀") for i in range(1, 8)]
    rows.insert(5, (50, OWNER, [image_segment()]))
    rows.insert(6, (51, OWNER, [at(OTHER), {"type": "text", "data": {"text": "在吗"}}]))
    history(bot, rows)
    ops = bot.app.ops["qq"]
    ctx = base.Ctx("qq", GROUP, GROUP, BOT)
    # 图片不算；引用之后的消息不算；@ 换成名字
    got = await ops.messages_until(ctx, "6", 3)
    assert got == [(OTHER, "第5条 😀"), (OWNER, "@小红 在吗"), (MEMBER, "第6条 😀")]
    # 更早的没有了就停下，不去重新翻最新的消息
    bot.qq.calls.clear()
    assert len(await ops.messages_until(ctx, "6", 20)) == 7
    assert len(bot.qq.named("get_group_msg_history")) == 1
    heights = []
    for text in ("", " 3", " 日常 3"):
        bot.qq.messages[6] = bot._payload(MEMBER, ["第6条"], GROUP, 6)
        assert "「日常」" in await bot.say(MEMBER, reply(6), f"/上传群相册{text}")
        heights.append(decode(uploads(bot)[0]["file"]).height)
    assert heights[0] * 2 < heights[1] == heights[2]


async def test_messages_until_without_anchor(bot):
    """不支持从指定消息往前翻的协议端：从最新的消息里找。"""
    rows = [
        {"message_id": i, "user_id": 3, "time": i, "message": f"第{i}条"}
        for i in range(1, 301)
    ]
    bot.qq.replies["get_group_msg_history"] = lambda p: rows[-p["count"] :]
    ops = bot.app.ops["qq"]
    ctx = base.Ctx("qq", GROUP, GROUP, BOT)
    got = await ops.messages_until(ctx, "120", 2)
    assert got == [("3", "第119条"), ("3", "第120条")]
    assert await ops.messages_until(ctx, "999", 2) == []


async def test_album_api_fallbacks(bot):
    """没有某个接口时换另一种写法，真正的失败不重试。"""
    unknown = "不支持的Api"
    bot.qq.fail["get_group_album_list"] = unknown
    pages = {
        "": {"album_list": ALBUMS[:1], "has_more": True, "attach_info": "x"},
        "x": {"album_list": ALBUMS[1:], "has_more": False},
    }
    bot.qq.replies["get_qun_album_list"] = lambda p: pages[p.get("attach_info", "")]
    bot.qq.fail["upload_image_to_qun_album"] = unknown
    assert "「7」" in await bot.say(MEMBER, "/上传群相册 7", image_segment())
    assert bot.qq.named("upload_group_album")[0]["album_id"] == "c"
    bot.qq.fail["upload_image_to_qun_album"] = "不支持的图片格式"
    assert "图片格式" in await bot.say(MEMBER, "/上传群相册 7", image_segment())
    assert not bot.qq.named("upload_group_album")


def test_chat_image_limits(tmp_path):
    fonts = sys.modules[f"{PACKAGE}.core.fonts"].Fonts(tmp_path)
    image = chat_image.ChatImage(fonts)
    data = image.render([chat_image.Bubble("名字", "长" * 20000, b"bad", level=3)])
    assert Image.open(io.BytesIO(data)).height < 20000
    with pytest.raises(ValueError):
        image.render([chat_image.Bubble("x", "\n" * 300)] * 20)


# ---------- 群信息工具 ----------


async def test_group_information(bot):
    tool = bot.plugin.get_group_information
    event = await member_event(bot, MEMBER)
    bot.qq.replies["get_group_info"] = {
        "group_name": "测试群",
        "member_count": 6,
        "max_member_count": 200,
        "group_create_time": 1500000000,
        "group_description": "简介",
        "group_all_shut": -1,
    }
    info = json.loads(await tool(event))
    assert info["owner"][0]["user_id"] == OWNER
    assert {x["user_id"] for x in info["admins"]} == {ADMIN, BOT}
    assert info["my_role"] == "管理员" and info["whole_ban"] is True
    assert info["description"] == "简介" and info["max_member_count"] == 200
    data = json.loads(await tool(event, "members"))
    assert data["count"] == 6 and data["members"][0]["role"] == "群主"
    data = json.loads(await tool(event, "members", "小红"))
    assert [x["user_id"] for x in data["members"]] == [OTHER]
    assert data["members"][0]["join_time"]
    bot.qq.replies["get_group_shut_list"] = []
    assert "没有人" in await tool(event, "muted")
    bot.qq.replies["get_group_album_list"] = ALBUMS
    assert json.loads(await tool(event, "albums"))["albums"][0]["name"] == "日常"
    assert "kind" in await tool(event, "bad")


async def test_group_information_truncates(bot):
    many = [
        {"user_id": i, "nickname": f"n{i}", "role": "member"} for i in range(1, 500)
    ] + [{"user_id": 999, "nickname": "主", "role": "owner"}]
    bot.qq.replies["get_group_member_list"] = many
    event = await member_event(bot, MEMBER)
    data = json.loads(await bot.plugin.get_group_information(event, "members"))
    assert data["count"] == 500 and len(data["members"]) == 200 and data["note"]
    assert data["members"][0]["user_id"] == "999"
    assert "join_time" not in data["members"][0]


# ---------- bot管理 ----------


async def test_bot_commands(bot):
    assert "超管" in await bot.say(ADMIN, "/设置bot昵称 新名")
    assert not bot.qq.named("set_qq_profile")
    assert "新 名" in await bot.say(SUPER, "/设置bot昵称 新 名")
    assert bot.qq.named("set_qq_profile")[0]["nickname"] == "新 名"
    # 不写昵称用当前人格的名字
    await bot.say(SUPER, "/设置bot昵称")
    assert bot.qq.named("set_qq_profile")[0]["nickname"] == "猫娘"
    await bot.say(SUPER, "/设置bot签名 你好 呀", group="")
    assert bot.qq.named("set_self_longnick")[0]["longNick"] == "你好 呀"
    assert "用法" in await bot.say(SUPER, "/设置bot签名")
    assert "已改为「emo中」" in await bot.say(SUPER, "/设置bot状态 EMO中")
    sent = bot.qq.named("set_online_status")[0]
    assert (sent["status"], sent["ext_status"]) == (10, 1401)
    assert "听歌中" in await bot.say(SUPER, "/设置bot状态 不存在")
    assert "听歌中" in await bot.say(SUPER, "/设置bot状态")
    assert not bot.qq.named("set_online_status")
    # 普通用户私聊说到这些词照常聊天
    await bot.say(MEMBER, "/设置bot昵称 x", group="")
    assert not bot.qq.named("set_qq_profile") and not bot.stopped


async def test_bot_avatar_is_remembered_for_persona(bot):
    assert "图片" in await bot.say(SUPER, "/设置bot头像")
    assert "已更新" in await bot.say(SUPER, "/设置bot头像", image_segment())
    assert bot.qq.named("set_qq_avatar")[0]["file"].startswith("base64://")
    looks = bot.app.store.peek("qq", "", "persona")["looks"]
    assert bot.app.images.path(looks["猫娘"]["avatar"])
    # 人格在用的头像不会被当成无用图片清掉
    assert looks["猫娘"]["avatar"].removeprefix("local:") in bot.app.images.used()


async def test_profile_follows_persona(bot, monkeypatch):
    """人格用 AstrBot 自带的方式切换，昵称和头像跟着换。"""
    module = type(bot.app.bot).__module__
    monkeypatch.setattr(f"{module}.SWITCH_DELAY", 0)
    ref = await bot.app.images.save(picture())
    looks = {"猫娘": {"name": "喵喵", "avatar": ref}}
    data = {"sync": False, "looks": looks}
    await bot.app.store.save_section("qq", "", "persona", data)
    await bot.say(SUPER, "/a")
    bot.persona = "管 家"
    await bot.say(SUPER, "/a")
    assert not bot.qq.named("set_qq_profile")
    await bot.app.store.save_section("qq", "", "persona", {**data, "sync": True})
    # 开启后第一次看到的不算切换
    await bot.say(SUPER, "/a")
    assert not bot.qq.named("set_qq_profile")
    bot.persona = "猫娘"
    await bot.say(MEMBER, "没有叫机器人的消息不检查")
    assert not bot.qq.named("set_qq_profile")
    await bot.say(SUPER, "/a")
    assert bot.qq.named("set_qq_profile")[0]["nickname"] == "喵喵"
    assert bot.qq.named("set_qq_avatar")
    # 没设置昵称的人格用人格名，没设置头像的不动头像
    bot.persona = "管 家"
    await bot.say(SUPER, "/a")
    assert bot.qq.named("set_qq_profile")[0]["nickname"] == "管 家"
    assert not bot.qq.named("set_qq_avatar")
    # 头像没变不重复上传；别的会话人格不同也不会来回改
    bot.persona = "猫娘"
    await bot.say(SUPER, "/a", group="")
    assert not bot.qq.named("set_qq_profile")
    await bot.say(SUPER, "/a")
    assert bot.qq.named("set_qq_profile") and not bot.qq.named("set_qq_avatar")
    bot.persona = ""
    await bot.say(SUPER, "/a")
    assert not bot.qq.named("set_qq_profile")


async def test_persona_commands_are_left_to_astrbot(bot):
    assert not await bot.say(SUPER, "/切换人格 管 家")
    assert not await bot.say(SUPER, "/人格列表") and not bot.stopped
    assert not hasattr(bot.plugin, "manage_persona")


async def test_bot_tools(bot):
    tool = partial(bot.plugin.manage_bot, action="edit_profile")
    event = await member_event(bot, MEMBER)
    assert "超管" in await tool(event, nickname="x")
    event = await member_event(bot, SUPER)
    event.role = "admin"
    assert "至少" in await tool(event)
    text = await tool(event, nickname="新名", signature="新签名", status="忙碌")
    assert len(text.splitlines()) == 3 and "失败" not in text
    assert bot.qq.named("set_self_longnick") and bot.qq.named("set_online_status")
    assert "没有图片" in await tool(event, avatar="message")
    text = await tool(event, avatar="http://127.0.0.1/a.png")
    assert "失败" in text and not bot.qq.named("set_qq_avatar")


async def test_bot_page(bot):
    stranger = {
        "user_id": int(BOT),
        "nickname": "机器人",
        "long_nick": "签名",
        "status": 10,
        "ext_status": 2000,
        "customStatusDescInfo": "发呆",
    }
    bot.qq.replies["get_stranger_info"] = stranger
    rows = (await post(bot, "bots", platform_id="qq"))["bots"]
    assert [x["id"] for x in rows] == [BOT] and rows[0]["status"] == "自定义：发呆"
    scope = {"platform_id": "qq", "bot_id": BOT}
    detail = await post(bot, "bot", **scope)
    assert detail["bot"]["signature"] == "签名" and "忙碌" in detail["statuses"]
    assert [x["id"] for x in detail["personas"]] == ["猫娘", "管 家"]
    bot.qq.calls.clear()
    bot.qq.fail["set_self_longnick"] = "签名违规"
    result = await post(
        bot, "bot/profile", **scope, changes={"name": "新名", "signature": "坏"}
    )
    # 一项失败不影响其他项；平台返回的旧昵称以刚改好的为准
    assert result["done"] == ["name"] and "签名违规" in result["errors"][0]
    assert result["bot"]["name"] == "新名" and result["bot"]["signature"] == "签名"
    assert not bot.qq.named("set_online_status")
    for changes in ({}, {"avatar": "file:///etc/passwd"}):
        result = await post(bot, "bot/profile", **scope, changes=changes)
        assert result["status"] == "error"
    assert (await post(bot, "bot", platform_id="qq"))["status"] == "error"
    assert "persona" not in (await post(bot, "account", platform_id="qq"))["sections"]


async def test_persona_section_is_validated(bot):
    scope = {"platform_id": "qq", "group_id": "", "section": "persona"}
    looks = {"a": {"name": "", "avatar": ""}, "b": {"name": " 小 b "}}
    saved = await post(bot, "group/section", **scope, config={"looks": looks})
    assert saved["config"]["looks"] == {"b": {"name": "小 b", "avatar": ""}}
    for look in ({"avatar": "local:none.png"}, {"avatar": "/etc/a.png"}, "x"):
        bad = {"looks": {"a": look}}
        result = await post(bot, "group/section", **scope, config=bad)
        assert result["status"] == "error"


async def test_avatar_converts_other_formats(bot):
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, "WEBP")
    ref = await bot.app.images.save(buffer.getvalue())
    scope = {"platform_id": "qq", "bot_id": BOT}
    result = await post(bot, "bot/profile", **scope, changes={"avatar": ref})
    assert result["done"] == ["avatar"]
    assert decode(bot.qq.named("set_qq_avatar")[0]["file"]).format == "PNG"


async def test_multiple_accounts_use_their_own_id(bot):
    """同一个平台连着多个 QQ 号时，改的是页面上选中的那个。"""
    bot.adapter.bot._wsr_api_clients = {BOT: object(), "20000": object()}
    scope = {"platform_id": "qq", "bot_id": "20000"}
    await post(bot, "bot/profile", **scope, changes={"name": "二号"})
    assert bot.qq.named("set_qq_profile")[0]["self_id"] == 20000
