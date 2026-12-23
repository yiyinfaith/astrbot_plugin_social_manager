"""大模型在回复里 @ 群友。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from astrbot.api.message_components import At, Image, Plain
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.provider.entities import ProviderRequest
from conftest import ADMIN, GROUP, MEMBER, SUPER
from test_web_and_tools import post

IMAGE = Image.fromURL("http://x/1.png")


async def make(bot, uid=MEMBER, group=GROUP):
    event = await bot.event(bot._payload(uid, ("hi",), group, 1))
    event.role = "admin" if uid == SUPER else "member"
    return event


async def ask(bot, event, system="人设"):
    req = ProviderRequest(prompt="hi", system_prompt=system)
    await bot.plugin.prepare_request(event, req)
    return req


async def send(bot, event, *chain):
    """返回发送前处理好的内容，@ 写成 <账号>。"""
    event.set_result(MessageEventResult(chain=list(chain)))
    await bot.plugin.finish_reply(event)
    return "".join(
        f"<{x.qq}>" if isinstance(x, At) else x.text if isinstance(x, Plain) else "[图]"
        for x in event.get_result().chain
    ).replace("\u200b \u200b", "|")


async def save(bot, **values):
    await bot.app.store.save_settings(values)


async def test_prompt_only_in_qq_groups(bot):
    req = await ask(bot, await make(bot, group=""))
    assert req.system_prompt == "人设" and not req.extra_user_content_parts
    event = await make(bot)
    req = await ask(bot, event)
    # 用法只随本轮消息临时发送，系统提示词保持原样
    assert req.system_prompt == "人设"
    [note] = req.extra_user_content_parts
    assert "get_group_information" in note.text
    assert "不具备@全体权限" in note.text and note._no_save
    # 重复处理同一个请求不会写两遍
    await bot.plugin.prepare_request(event, req)
    assert req.system_prompt == "人设" and len(req.extra_user_content_parts) == 1
    await save(bot, at_enabled=False)
    assert not (await ask(bot, event)).extra_user_content_parts


async def test_prompt_options(bot):
    await save(bot, at_all_auth=False, at_prompt="自己写的")
    req = await ask(bot, await make(bot), None)
    [note] = req.extra_user_content_parts
    assert not req.system_prompt and note._no_save
    assert "自己写的" in note.text and "全体" not in note.text
    body = {**bot.app.store.settings(), "at_prompt": "  "}
    saved = (await post(bot, "settings", **body))["settings"]
    assert "[at:用户ID]" in saved["at_prompt"]
    schema = json.loads(
        Path(__file__).parent.parent.joinpath("_conf_schema.json").read_text("utf-8")
    )
    assert schema["at_tool"]["items"]["llm_prompt"]["default"] == saved["at_prompt"]


@pytest.mark.parametrize(
    ("uid", "allowed"), [(SUPER, True), (ADMIN, True), (MEMBER, False)]
)
async def test_at_all_permission(bot, uid, allowed):
    event = await make(bot, uid)
    note = (await ask(bot, event)).extra_user_content_parts[0].text
    assert ("禁止输出" not in note) is allowed
    text = await send(bot, event, Plain("[at:all]开会"))
    assert text == ("<all>|开会" if allowed else "@全体成员开会")


async def test_at_all_without_verification(bot):
    await save(bot, at_all_auth=False)
    assert await send(bot, await make(bot), Plain("[at:all]开会")) == "<all>|开会"


@pytest.mark.parametrize(
    ("chain", "expected"),
    [
        ((Plain("你好 [at:123] 在吗"),), "你好<123>|在吗"),
        ((Plain("  [at:123]"),), "<123>|"),
        ((Plain("[at:1][at:2]hi"),), "<1>|<2>|hi"),
        ((Plain("[at:1] [at:2] hi"),), "<1>|<2>|hi"),
        ((IMAGE, Plain("[at:1]"), IMAGE), "[图]<1>|[图]"),
        ((Plain("看 "), Plain("[at:1]"), Plain(" 好")), "看<1>|好"),
        ((Plain("普通 [at:] 文字"),), "普通 [at:] 文字"),
        (
            (Plain("[at:1]看<md>$a*b$ [at:9]\n\n| x |</md>完[at:2]"),),
            "<1>|看<md>$a*b$ \n\n| x |</md>完<2>|",
        ),
    ],
)
async def test_convert(bot, chain, expected):
    assert await send(bot, await make(bot), *chain) == expected


async def test_private_chat_strips_tags(bot):
    event = await make(bot, group="")
    assert await send(bot, event, Plain("你好[at:1]，[at:all] 再见")) == "你好，再见"
    assert await send(bot, event, Plain("[at:1]"), IMAGE) == "[图]"
    await save(bot, at_enabled=False)
    assert await send(bot, event, Plain("[at:1]")) == "[at:1]"
