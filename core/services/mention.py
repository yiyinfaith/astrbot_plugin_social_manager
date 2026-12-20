"""@ 群友：告诉大模型怎么在回复里 @ 人，发送前把 [at:QQ号] 标签转成真实的 @。

QQ 私聊发 @ 会让整条消息发送失败，所以只在 QQ 群聊里说明用法；
其他场景里模型仍然写出的标签，发送前直接删掉。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.agents import TextPart
from astrbot.api.message_components import At, Plain
from astrbot.api.platform import MessageType

from ..permission import Level
from ..store import AT_PROMPT

if TYPE_CHECKING:
    from ..app import App

TAG = re.compile(r"\[at:(\d+|all)\]")
TAG_AND_SPACES = re.compile(r"\[at:(?:\d+|all)\][ \t]*")
# 会被其他插件渲染成图片的 Markdown 块，要保持完整
MD_BLOCK = re.compile(r"(<md>.*?</md>)", re.S)
# @ 后面补的零宽字符，避免后面的文字和 @ 粘连
AFTER_AT = "​ ​"

ALLOWED_KEY = "_social_at_all_allowed"
NOTE_TAG = "<at_all_permission>"
RULE = (
    "\n【@全体权限规则】\n"
    "只有群主、群管理员或 Bot 超级管理员才能艾特全体成员。"
    "\n本轮操作者是否具备该权限，以本轮用户消息后附带的权限说明为准。"
)
ALLOWED_NOTE = (
    f"\n{NOTE_TAG}"
    "\n当前操作者具备@全体权限。"
    "\n如用户明确要求且场景确有必要，你可以输出 [at:all]。"
    "\n</at_all_permission>"
)
DENIED_NOTE = (
    f"\n{NOTE_TAG}"
    "\n当前操作者不是群主、管理员或 Bot 超级管理员，不具备@全体权限。"
    "\n禁止输出 [at:all]。"
    "\n如果用户要求@全体，请直接用自然语言说明无法执行，不要输出任何 @全体 标签。"
    "\n</at_all_permission>"
)


def supports_at(event: Any) -> bool:
    # 定时任务里没有群号，只能看会话的类型
    return (
        event.get_platform_name() == "aiocqhttp"
        and event.get_message_type() == MessageType.GROUP_MESSAGE
    )


def has_tag(chain: list[Any]) -> bool:
    return any(isinstance(x, Plain) and TAG.search(x.text or "") for x in chain)


def strip_tags(chain: list[Any]) -> list[Any]:
    """删掉文字里的标签，只剩空白的文字段一并去掉。"""
    result = []
    for seg in chain:
        if isinstance(seg, Plain) and TAG.search(seg.text or ""):
            text = TAG_AND_SPACES.sub("", seg.text)
            if not text.strip():
                continue
            seg = Plain(text)
        result.append(seg)
    return result


def _split(text: str, allow_all: bool) -> list[Any]:
    """把一段文字拆成文字和 @；没有权限的 @全体 改成普通文字。"""
    parts: list[Any] = []
    # 有捕获组，奇数位是标签里的账号
    for index, piece in enumerate(TAG.split(text)):
        if index % 2 == 0:
            parts.append(Plain(piece))
        elif piece == "all" and not allow_all:
            parts.append(Plain("@全体成员"))
        else:
            parts.append(At(qq=piece))
    return [x for x in parts if not isinstance(x, Plain) or x.text]


def convert_tags(chain: list[Any], allow_all: bool) -> list[Any]:
    """把标签转成 @，并整理 @ 前后的空白。"""
    parts: list[Any] = []
    for seg in chain:
        if not isinstance(seg, Plain):
            parts.append(seg)
            continue
        for piece in MD_BLOCK.split(seg.text or ""):
            if MD_BLOCK.fullmatch(piece):
                # 图片里 @ 不了人
                parts.append(Plain(TAG_AND_SPACES.sub("", piece)))
            elif piece:
                parts.extend(_split(piece, allow_all))
    result: list[Any] = []
    for index, seg in enumerate(parts):
        before = parts[index - 1] if index else None
        after = parts[index + 1] if index + 1 < len(parts) else None
        if not isinstance(seg, Plain):
            result.append(seg)
            if isinstance(seg, At) and not isinstance(after, (Plain, At)):
                result.append(Plain(AFTER_AT))
            elif isinstance(seg, At) and isinstance(after, At):
                result.append(Plain(AFTER_AT))
            continue
        text = seg.text
        if isinstance(after, At):
            text = text.rstrip(" \t")
        if isinstance(before, At):
            text = AFTER_AT + text.lstrip(" \t")
        if text:
            result.append(Plain(text))
    return result


class MentionService:
    def __init__(self, app: App) -> None:
        self.app = app

    async def _may_at_all(self, event: Any) -> bool:
        """发言人能不能让机器人 @全体；请求前和发送前都要用，同一条消息只查一次。"""
        allowed = event.get_extra(ALLOWED_KEY)
        if allowed is None:
            allowed = self.app.is_admin(event)
            ops = self.app.ops_for(event)
            if not allowed and ops is not None:
                schedule = self.app.schedule
                sender = await schedule.actor(event)
                ctx = schedule.place(ops, event)
                level = await self.app.sender_level(ops, ctx, event, sender)
                allowed = level <= Level.ADMIN
            event.set_extra(ALLOWED_KEY, allowed)
        return allowed

    async def inject(self, event: Any, req: Any) -> None:
        """请求大模型前写上 @ 的用法。"""
        settings = self.app.store.settings()
        if not settings["at_enabled"] or not supports_at(event):
            return
        prompt = settings["at_prompt"].strip() or AT_PROMPT
        system = req.system_prompt or ""
        if prompt not in system:
            system = f"{system}\n\n{prompt}" if system else prompt
        if settings["at_all_auth"]:
            if RULE not in system:
                system += RULE
            # 结论随发言人变化，放在本轮用户消息后面，不进系统提示词和历史
            parts = req.extra_user_content_parts
            if not any(NOTE_TAG in (getattr(x, "text", "") or "") for x in parts):
                allowed = await self._may_at_all(event)
                note = ALLOWED_NOTE if allowed else DENIED_NOTE
                parts.append(TextPart(text=note).mark_as_temp())
        req.system_prompt = system

    async def convert(self, event: Any) -> None:
        """发送前处理标签。"""
        settings = self.app.store.settings()
        result = event.get_result()
        chain = getattr(result, "chain", None)
        if not settings["at_enabled"] or not chain or not has_tag(chain):
            return
        if not supports_at(event):
            result.chain = strip_tags(chain)
            return
        allow_all = True
        if settings["at_all_auth"] and any(
            isinstance(x, Plain) and "[at:all]" in (x.text or "") for x in chain
        ):
            allow_all = await self._may_at_all(event)
            if not allow_all:
                logger.info(
                    "[社交] 群 %s 的 %s 没有权限 @全体，已改成普通文字",
                    event.get_group_id() or event.unified_msg_origin,
                    event.get_sender_id(),
                )
        result.chain = convert_tags(chain, allow_all)
