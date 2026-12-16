"""用真实的 AstrBot 适配器、唤醒阶段和假的协议端跑插件。"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent))

from aiocqhttp import ActionFailed, Event  # noqa: E402
from astrbot.core.pipeline.context_utils import call_handler  # noqa: E402
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage  # noqa: E402
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (  # noqa: E402
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (  # noqa: E402
    AiocqhttpAdapter,
)
from astrbot.core.star.star import star_map  # noqa: E402

PACKAGE = ROOT.name
main = importlib.import_module(f"{PACKAGE}.main")
star_map[main.__name__].name = "astrbot_plugin_social_manager"

BOT, OWNER, ADMIN, MEMBER, OTHER, SUPER = "10000", "1", "2", "3", "4", "9"
GROUP = "100"


class FakeQQ:
    """记录调用并模拟常见返回的协议端。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: dict[str, str] = {}
        self.messages: dict[int, dict[str, Any]] = {}
        self.roles = {
            BOT: "admin",
            OWNER: "owner",
            ADMIN: "admin",
            MEMBER: "member",
            OTHER: "member",
            SUPER: "member",
        }
        self.names = {
            BOT: "机器人",
            OWNER: "群主",
            ADMIN: "管理",
            MEMBER: "小 明",
            OTHER: "小红",
            SUPER: "主人",
        }
        self.levels = dict.fromkeys(self.roles, 10)
        self.replies: dict[str, Any] = {}
        self.qq_level = 20

    async def call_action(self, action: str, **params: Any) -> Any:
        self.calls.append((action, params))
        if action in self.fail:
            raise ActionFailed(
                {"status": "failed", "retcode": 1, "wording": self.fail[action]}
            )
        if action in self.replies:
            reply = self.replies[action]
            return reply(params) if callable(reply) else reply
        uid = str(params.get("user_id", ""))
        if action == "get_group_member_info":
            if uid not in self.roles:
                raise ActionFailed({"status": "failed", "retcode": 100})
            return self.member(uid)
        if action == "get_group_member_list":
            return [self.member(uid) for uid in self.roles]
        if action == "get_stranger_info":
            return {
                "user_id": int(uid),
                "nickname": self.names.get(uid, f"网友{uid}"),
                "qqLevel": self.qq_level,
            }
        if action == "get_group_info":
            return {
                "group_id": params["group_id"],
                "group_name": "测试群",
                "member_count": 6,
            }
        if action == "get_group_list":
            return [{"group_id": 100, "group_name": "测试群", "member_count": 6}]
        if action == "get_msg":
            return self.messages[params["message_id"]]
        return None

    def member(self, uid: str) -> dict[str, Any]:
        return {
            "user_id": int(uid),
            "nickname": self.names[uid],
            "card": "",
            "role": self.roles[uid],
            "level": str(self.levels[uid]),
            "join_time": 1700000000,
            "last_sent_time": 1700000000,
        }

    def named(self, action: str) -> list[dict[str, Any]]:
        return [p for name, p in self.calls if name == action]


class Harness:
    def __init__(self, data: Path, platforms: list[Any] | None = None) -> None:
        self.settings = {
            "wake_prefix": ["/"],
            "admins_id": [SUPER],
            "platform_settings": {},
            "plugin_set": ["*"],
            "timezone": "Asia/Shanghai",
        }
        self.qq = FakeQQ()
        self.adapter = AiocqhttpAdapter(
            {"id": "qq", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 1},
            {},
            asyncio.Queue(),
        )
        self.adapter.bot.call_action = self.qq.call_action
        self.adapter.bot._wsr_api_clients = {BOT: object()}
        self.routes: dict[str, Any] = {}
        self.context = SimpleNamespace(
            platform_manager=SimpleNamespace(
                platform_insts=[self.adapter, *(platforms or [])]
            ),
            get_config=lambda umo=None: self.settings,
            register_web_api=lambda path, view, methods, desc: self.routes.__setitem__(
                path, view
            ),
            get_registered_star=lambda name: None,
            persona_manager=SimpleNamespace(
                personas_v3=[
                    {"name": "猫娘", "prompt": "你是一只猫娘，说话带喵"},
                    {"name": "管 家", "prompt": "你是管家" * 30},
                ],
                resolve_selected_persona=self._persona,
            ),
            conversation_manager=SimpleNamespace(update_conversation=self._switch),
        )
        self.persona = "猫娘"
        main.get_astrbot_plugin_data_path = lambda: str(data)
        self.plugin = main.SocialManagerPlugin(self.context)
        self.app = self.plugin.app
        self.sent: list[Any] = []
        self.stopped = False
        self.woken = False
        self._mid = 1000

    async def start(self) -> None:
        # 测试里不下载字体
        self.app.fonts.prepare = lambda: None
        await self.plugin.initialize()
        await self.app.store.save_settings(
            {"spam_count": 3, "spam_interval": 5, "welcome_delay": 0}
        )
        self.stage = WakingCheckStage()
        await self.stage.initialize(
            SimpleNamespace(
                astrbot_config=self.settings,
                astrbot_config_id="default",
                db_helper=None,
                plugin_manager=SimpleNamespace(context=self.context),
            )
        )
        self.stage._umo_auto_name_recorder = SimpleNamespace(schedule=lambda e: None)

    async def _persona(self, *, umo: str, platform_name: str) -> tuple:
        found = next(
            (
                x
                for x in self.context.persona_manager.personas_v3
                if x["name"] == self.persona
            ),
            None,
        )
        return self.persona, found, False

    async def _switch(self, *, unified_msg_origin: str, persona_id: str) -> None:
        self.persona = persona_id

    # ---------- 造事件 ----------

    def remember(self, uid: str, *message: Any) -> int:
        """往协议端放一条历史消息，供引用。"""
        self._mid += 1
        self.qq.messages[self._mid] = self._payload(uid, message, GROUP, self._mid)
        return self._mid

    def _payload(self, uid: str, message: Any, group: str, mid: int) -> dict[str, Any]:
        segments = [
            {"type": "text", "data": {"text": x}} if isinstance(x, str) else x
            for x in message
        ]
        payload = {
            "post_type": "message",
            "message_type": "group" if group else "private",
            "sub_type": "normal",
            "time": 1700000000,
            "self_id": int(BOT),
            "user_id": int(uid),
            "message_id": mid,
            "message": segments,
            "raw_message": "",
            "sender": {
                "user_id": int(uid),
                "nickname": self.qq.names.get(uid, uid),
                "role": self.qq.roles.get(uid, "member"),
            },
        }
        if group:
            payload["group_id"] = int(group)
        return payload

    async def event(self, payload: dict[str, Any]) -> AiocqhttpMessageEvent:
        abm = await self.adapter.convert_message(Event.from_payload(payload))
        event = AiocqhttpMessageEvent(
            message_str=abm.message_str,
            message_obj=abm,
            platform_meta=self.adapter.meta(),
            session_id=abm.session_id,
            bot=self.adapter.bot,
        )

        async def send(chain: Any) -> None:
            self.sent.append(chain)

        event.send = send
        return event

    async def dispatch(self, event: Any) -> list[str]:
        """走一遍宿主的唤醒检查和插件调用，返回机器人回复的文本。"""
        self.sent = []
        self.components: list[Any] = []
        await self.stage.process(event)
        self.woken = not event.is_stopped()
        if self.woken:
            for handler in event.get_extra("activated_handlers"):
                func = handler.handler.__get__(self.plugin)
                async for _ in call_handler(event, func):
                    result = event.get_result()
                    if result is not None and result.chain:
                        self.sent.append(result)
                    event.clear_result() if not event.is_stopped() else None
                if event.is_stopped():
                    break
        self.stopped = event.is_stopped()
        await self.settle()
        self.components = [seg for item in self.sent for seg in item.chain]
        return [
            "".join(getattr(seg, "text", "") for seg in item.chain)
            for item in self.sent
        ]

    async def settle(self) -> None:
        for _ in range(3):
            tasks = [t for ops in self.app.ops.values() for t in ops._tasks]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)

    async def say(self, uid: str, *message: Any, group: str = GROUP) -> str:
        self._mid += 1
        self.qq.calls.clear()
        payload = self._payload(uid, message, group, self._mid)
        return "\n".join(await self.dispatch(await self.event(payload)))

    async def notice(self, kind: str, uid: str, **extra: Any) -> None:
        self.qq.calls.clear()
        await self.dispatch(
            await self.event(
                {
                    "post_type": "notice",
                    "notice_type": kind,
                    "time": 1700000000,
                    "self_id": int(BOT),
                    "group_id": int(GROUP),
                    "user_id": int(uid),
                    "operator_id": 0,
                    **extra,
                }
            )
        )

    async def request(self, uid: str, comment: str = "", flag: str = "f1") -> None:
        self.qq.calls.clear()
        await self.dispatch(
            await self.event(
                {
                    "post_type": "request",
                    "request_type": "group",
                    "sub_type": "add",
                    "time": 1700000000,
                    "self_id": int(BOT),
                    "group_id": int(GROUP),
                    "user_id": int(uid),
                    "comment": comment,
                    "flag": flag,
                }
            )
        )

    def private_texts(self, uid: str = "") -> list[str]:
        """发出的私聊；含有非文字内容的给出 JSON。"""
        return [
            "".join(seg["data"]["text"] for seg in params["message"])
            if all(seg["type"] == "text" for seg in params["message"])
            else json.dumps(params["message"])
            for params in self.qq.named("send_private_msg")
            if uid in ("", str(params["user_id"]))
        ]

    def group_texts(self) -> list[str]:
        """协议端收到的群消息（主动发送），图片记为 [图片]。"""
        rows = []
        for params in self.qq.named("send_group_msg"):
            rows.append(
                "".join(
                    seg["data"].get("text", "")
                    if seg["type"] == "text"
                    else f"[@{seg['data']['qq']}]"
                    if seg["type"] == "at"
                    else "[图片]"
                    for seg in params["message"]
                )
            )
        return rows


def at(uid: str) -> dict[str, Any]:
    return {"type": "at", "data": {"qq": uid}}


def reply(mid: int) -> dict[str, Any]:
    return {"type": "reply", "data": {"id": str(mid)}}


@pytest.fixture
async def bot(tmp_path):
    harness = Harness(tmp_path)
    await harness.start()
    yield harness
    await harness.plugin.terminate()
