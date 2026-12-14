"""按平台类型加载对应的实现；平台的 SDK 缺失时退回没有管理能力的通用实现。"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from astrbot.api import logger

from .base import (
    CAPS,
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    Quote,
    Unsupported,
)

_REGISTRY = {
    "aiocqhttp": ("onebot", "OneBotOps"),
    "telegram": ("telegram", "TelegramOps"),
    "discord": ("discord", "DiscordOps"),
    "slack": ("slack", "SlackOps"),
    "lark": ("lark", "LarkOps"),
    "kook": ("kook", "KookOps"),
    "mattermost": ("mattermost", "MattermostOps"),
    "satori": ("satori", "SatoriOps"),
    "qq_official": ("qqofficial", "QQOfficialOps"),
    "qq_official_webhook": ("qqofficial", "QQOfficialOps"),
    "line": ("line", "LineOps"),
}

LABELS = {
    "aiocqhttp": "OneBot v11",
    "qq_official": "QQ 官方机器人",
    "qq_official_webhook": "QQ 官方机器人（Webhook）",
    "telegram": "Telegram",
    "discord": "Discord",
    "slack": "Slack",
    "lark": "飞书 / Lark",
    "kook": "KOOK",
    "mattermost": "Mattermost",
    "satori": "Satori",
    "line": "LINE",
    "dingtalk": "钉钉",
    "wecom": "企业微信",
    "wecom_ai_bot": "企业微信智能机器人",
    "weixin_official_account": "微信公众号",
    "weixin_oc": "个人微信",
    "misskey": "Misskey",
    "webchat": "WebChat",
}


def ops_class(name: str) -> type[BaseOps]:
    entry = _REGISTRY.get(name)
    if entry is None:
        return BaseOps
    try:
        return getattr(import_module(f".{entry[0]}", __package__), entry[1])
    except ImportError as exc:
        logger.warning("[群管] 无法加载 %s 的管理接口：%s", name, exc)
        return BaseOps


def make_ops(inst: Any, store: Any) -> BaseOps:
    return ops_class(str(inst.meta().name))(inst, store)


def capability_table() -> list[dict[str, Any]]:
    """平台能力表，供 WebUI 展示。"""
    return [
        {
            "name": name,
            "label": label,
            "caps": sorted(PLATFORM_CAPS.get(name, ())),
        }
        for name, label in LABELS.items()
        if name != "webchat"
    ]


__all__ = [
    "CAPS",
    "LABELS",
    "BaseOps",
    "Ctx",
    "GroupEvent",
    "Member",
    "OpError",
    "Quote",
    "Unsupported",
    "capability_table",
    "make_ops",
    "ops_class",
]
