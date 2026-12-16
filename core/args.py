"""指令参数解析。

宿主把消息里的换行和连续空格压缩后再分割参数，而且 @ 的显示名也混在文本里，
含空格的名字、多行配置都会被切坏，所以这里直接从消息组件取原文自己解析。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from astrbot.api.message_components import Plain, Reply

_ON = {"开", "开启", "启用", "打开", "on", "true", "yes", "1", "是", "真"}
_OFF = {"关", "关闭", "禁用", "停用", "off", "false", "no", "0", "否", "假"}

_UNITS = {
    "秒": 1,
    "秒钟": 1,
    "s": 1,
    "sec": 1,
    "分": 60,
    "分钟": 60,
    "m": 60,
    "min": 60,
    "时": 3600,
    "小时": 3600,
    "个小时": 3600,
    "钟头": 3600,
    "h": 3600,
    "hour": 3600,
    "天": 86400,
    "日": 86400,
    "d": 86400,
    "day": 86400,
    "周": 604800,
    "星期": 604800,
    "w": 604800,
    "个月": 2592000,
    "月": 2592000,
}
# 超过这个值的数字一律按这个值算：反正都超出了各处的上限，
# 又能避免超长数字让 int()/float() 出错
NUMBER_CAP = 10**12

_UNIT_RE = "|".join(sorted(_UNITS, key=len, reverse=True))
_DURATION_RE = re.compile(rf"(\d+(?:\.\d+)?)\s*({_UNIT_RE})", re.I)
_DURATION_FULL_RE = re.compile(rf"(?:\d+(?:\.\d+)?\s*(?:{_UNIT_RE})\s*)+", re.I)


def parse_switch(text: str) -> bool | None:
    """开/关 → bool；空或认不出时返回 None（由调用方当成查看或提示）。"""
    value = text.strip().lower()
    if value in _ON:
        return True
    if value in _OFF:
        return False
    return None


def number(text: str) -> int:
    """十进制数字串转整数，过长的按 NUMBER_CAP 算。调用方要先确认 isdecimal。"""
    text = text.lstrip("0") or "0"
    return int(text) if len(text) <= 12 else NUMBER_CAP


def parse_duration(text: str) -> int | None:
    """`60`、`10分钟`、`1h30m`、`2天` → 秒数；不是时长返回 None。"""
    value = text.strip().lower()
    if value.isdecimal():
        return number(value)
    if not _DURATION_FULL_RE.fullmatch(value):
        return None
    total = 0.0
    for amount, unit in _DURATION_RE.findall(value):
        whole, _, fraction = amount.partition(".")
        part = number(whole) + (float(f"0.{fraction[:6]}") if fraction else 0)
        total += part * _UNITS[unit.lower()]
    return int(min(total, NUMBER_CAP))


def find_duration(text: str) -> int | None:
    """在参数里找第一个时长，兼容 `10 分钟` 这种带空格的写法。"""
    whole = parse_duration(text)
    if whole is not None:
        return whole
    tokens = text.split()
    for index, token in enumerate(tokens):
        if token.isdecimal() and index + 1 < len(tokens):
            pair = parse_duration(f"{token} {tokens[index + 1]}")
            if pair is not None:
                return pair
        value = parse_duration(token)
        if value is not None:
            return value
    return None


def format_duration(seconds: int) -> str:
    """把秒数写成人能一眼看懂的样子。"""
    if seconds <= 0:
        return "0 秒"
    parts = []
    for size, unit in ((86400, "天"), (3600, "小时"), (60, "分钟"), (1, "秒")):
        value, seconds = divmod(seconds, size)
        if value:
            parts.append(f"{value} {unit}")
    return " ".join(parts[:2])


def plain_text(event: Any, strip_mentions: Callable[[str], str]) -> str:
    """当前消息里用户自己输入的文本；@ 变成空格，引用内容不算。"""
    parts = []
    for seg in event.get_messages():
        if isinstance(seg, Reply):
            continue
        parts.append(seg.text if isinstance(seg, Plain) else " ")
    return strip_mentions("".join(parts)).strip()


def split_command(
    text: str, names: Iterable[str], prefixes: Iterable[str]
) -> tuple[str, str] | None:
    """从文本开头识别指令，返回 (指令名, 参数原文)，不是指令返回 None。

    允许开头有唤醒前缀和 `@机器人`（部分平台的回复消息会插入 `/@bot `）。
    """
    marks = "|".join(re.escape(p) for p in prefixes if p)
    head = rf"(?:(?:{marks})\s*)?" if marks else ""
    body = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    match = re.match(rf"\s*{head}(?:@\S+\s+)?{head}({body})(?=\s|$)", text)
    if not match:
        return None
    return match.group(1), text[match.end() :].strip()
