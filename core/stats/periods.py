"""发言榜的时间段：指令名、参数和自定义日期的识别，以及用来比较的上一段时间。"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

RANK_NAME = "发言榜"
# 指令名里的词 -> 时间段
_WORDS = (
    ("last_year", ("去年",)),
    ("last_month", ("上月", "上个月")),
    ("last_week", ("上周", "上星期")),
    ("yesterday", ("昨日", "昨天")),
    ("day", ("今日", "今天")),
    ("week", ("本周", "这周", "周榜")),
    ("month", ("本月", "这个月", "月榜")),
    ("year", ("本年", "今年", "年榜")),
    ("total", ("总榜", "全部")),
)
TITLES = {
    "total": "总",
    "day": "今日",
    "yesterday": "昨日",
    "week": "本周",
    "last_week": "上周",
    "month": "本月",
    "last_month": "上月",
    "year": "本年",
    "last_year": "去年",
}
# 面板里定时推送能选的时间段
PUSH_RANGES = tuple(TITLES)
_BEFORE = {
    "day": "昨天",
    "yesterday": "前天",
    "week": "上周",
    "last_week": "前一周",
    "month": "上月",
    "last_month": "前一个月",
    "year": "去年",
    "last_year": "前年",
}
_DATE = r"(\d{4})\s*(?:年|[-/.])\s*(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})\s*日?"
_RANGE = re.compile(rf"\s*{_DATE}(?:\s*(?:[-—－~～至到])+\s*{_DATE})?\s*")
_DAYS = re.compile(r"(?:最近|近)?\s*(\d{1,4})\s*[天日]")
DAYS_MAX = 3660


class PeriodError(ValueError):
    """时间写得不对，消息可以直接展示给用户。"""


@dataclass(frozen=True)
class Period:
    key: str
    title: str
    # 起止日期，两头都算；全部时间为空
    start: str = ""
    end: str = ""

    @property
    def before(self) -> str:
        """和它比较的那段时间叫什么。"""
        return _BEFORE.get(self.key, "上一段时间")


def _month_start(day: date, back: int = 0) -> date:
    index = day.year * 12 + day.month - 1 - back
    return date(index // 12, index % 12 + 1, 1)


def _same_day(day: date, year: int, month: int) -> date:
    """换个月份的同一天；没有这一天时取月底。"""
    first = date(year, month, 1)
    last = _month_start(first, -1) - timedelta(1)
    return min(first + timedelta(day.day - 1), last)


def make(key: str, today: date) -> Period:
    """按名称得到时间段。"""
    title = f"{TITLES[key]}{RANK_NAME}"
    if key == "total":
        return Period(key, title)
    monday = today - timedelta(today.weekday())
    first = _month_start(today)
    start, end = {
        "day": (today, today),
        "yesterday": (today - timedelta(1),) * 2,
        "week": (monday, today),
        "last_week": (monday - timedelta(7), monday - timedelta(1)),
        "month": (first, today),
        "last_month": (_month_start(today, 1), first - timedelta(1)),
        "year": (date(today.year, 1, 1), today),
        "last_year": (date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)),
    }[key]
    return Period(key, title, start.isoformat(), end.isoformat())


def recent(days: int, today: date) -> Period:
    start = today - timedelta(min(max(days, 1), DAYS_MAX) - 1)
    return Period(
        "range", f"近 {days} 天{RANK_NAME}", start.isoformat(), today.isoformat()
    )


def previous(period: Period, today: date) -> Period | None:
    """用来比较的上一段时间；全部时间没有。

    还没过完的周、月、年，和上一个的同一段比（周三看本周，比的是上周一到周三）。
    """
    if not period.start:
        return None
    start, end = date.fromisoformat(period.start), date.fromisoformat(period.end)
    if period.key == "week":
        old = start - timedelta(7), end - timedelta(7)
    elif period.key == "month":
        first = _month_start(today, 1)
        old = first, _same_day(end, first.year, first.month)
    elif period.key == "year":
        old = date(start.year - 1, 1, 1), _same_day(end, end.year - 1, end.month)
    elif period.key == "last_month":
        old = _month_start(start, 1), start - timedelta(1)
    elif period.key == "last_year":
        old = date(start.year - 1, 1, 1), date(start.year - 1, 12, 31)
    else:
        size = end - start + timedelta(1)
        if start.toordinal() <= size.days:
            return None
        old = start - size, start - timedelta(1)
    return Period("", "", old[0].isoformat(), old[1].isoformat())


def word(text: str) -> str:
    """文字里提到的时间段；没提到时为空。"""
    return next((key for key, words in _WORDS if any(w in text for w in words)), "")


def dates(text: str, today: date) -> Period | None:
    """「2026年6月1日」「2026-05-30 到 2026-06-01」；不是日期返回 None。"""
    match = _RANGE.fullmatch(text)
    if not match:
        return None
    parts = [int(x) for x in match.groups() if x]
    try:
        days = [date(*parts[i : i + 3]) for i in range(0, len(parts), 3)]
    except ValueError:
        raise PeriodError("日期不存在，请检查年月日") from None
    start, end = days[0], days[-1]
    if start > end:
        raise PeriodError("开始日期不能晚于结束日期")
    if start > today:
        raise PeriodError("还没到这一天，没有数据")
    end = min(end, today)
    name = f"{start.year}年{start.month}月{start.day}日"
    if end != start:
        name += f"至{end.year}年{end.month}月{end.day}日"
    return Period("range", f"{name}{RANK_NAME}", start.isoformat(), end.isoformat())


def parse(name: str, text: str, today: date) -> tuple[Period, int]:
    """从指令名和参数里得到 (时间段, 显示多少人)；没写人数时为 0。"""
    key, limit = word(name), 0
    period = make(key or "total", today)
    rest = text.strip()
    if not rest:
        return period, limit
    # 日期里可能带空格，先整个当成日期看
    if found := dates(rest, today):
        return found, limit
    head, _, tail = rest.rpartition(" ")
    if re.fullmatch(r"[1-9]\d{0,2}", tail, re.A):
        rest, limit = head.strip(), int(tail)
    if not rest:
        return period, limit
    if found := dates(rest, today):
        return found, limit
    if match := _DAYS.fullmatch(rest):
        if int(match[1]) < 1:
            raise PeriodError("天数至少为 1")
        return recent(int(match[1]), today), limit
    if len(rest) <= 6 and (key := word(rest)):
        return make(key, today), limit
    raise PeriodError(
        "没看懂时间。可以写：今日、本周、本月、本年、近7天、"
        "2026年6月1日、2026年5月30日-2026年6月1日"
    )


def split_dated(
    text: str, names: Iterable[str], prefixes: Iterable[str]
) -> tuple[str, str] | None:
    """识别「2026年6月1日发言榜」这种日期写在前面的指令，返回 (指令名, 日期)。"""
    text = text.strip()
    for prefix in sorted((p for p in prefixes if p), key=len, reverse=True):
        if text.startswith(prefix):
            text = text[len(prefix) :].lstrip()
            break
    if not text[:4].isdecimal() or len(text) > 60:
        return None
    for name in sorted(names, key=len, reverse=True):
        if text.endswith(name) and _RANGE.fullmatch(text[: -len(name)]):
            return name, text[: -len(name)].strip()
    return None
