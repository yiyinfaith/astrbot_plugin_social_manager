"""Cron 表达式：分 时 日 月 星期，写法和 Linux 的 crontab 相同，0 和 7 都是周日。"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache

MINUTE = timedelta(minutes=1)
# 后台任务停了很久时，最多往回看这么多分钟
LOOK_BACK = 1440
# 闰年 2 月 29 日最多隔 8 年
DAYS_AHEAD = 366 * 8 + 1

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_WEEKDAYS = "sun mon tue wed thu fri sat".split()
_FIELDS = (
    ("分钟", 0, 59, {}),
    ("小时", 0, 23, {}),
    ("日期", 1, 31, {}),
    ("月份", 1, 12, {name: i for i, name in enumerate(_MONTHS, 1)}),
    ("星期", 0, 7, {name: i for i, name in enumerate(_WEEKDAYS)}),
)
_PART = re.compile(r"(?:\*|(\w+)(?:-(\w+))?)(?:/(\d{1,2}))?", re.A)


class CronError(ValueError):
    pass


@dataclass(frozen=True)
class Cron:
    text: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    # 日期和星期都写了时，符合其中一个就算
    either: bool

    def on(self, day: datetime) -> bool:
        if day.month not in self.months:
            return False
        date, week = day.day in self.days, day.isoweekday() % 7 in self.weekdays
        return date or week if self.either else date and week

    def matches(self, at: datetime) -> bool:
        return at.minute in self.minutes and at.hour in self.hours and self.on(at)

    def after(self, now: datetime, count: int) -> list[datetime]:
        """now 之后的 count 次时间。"""
        found: list[datetime] = []
        for offset in range(DAYS_AHEAD):
            day = now + timedelta(offset)
            if not self.on(day):
                continue
            for hour in sorted(self.hours):
                for minute in sorted(self.minutes):
                    at = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    if at > now:
                        found.append(at)
                        if len(found) == count:
                            return found
        return found


def _field(text: str, name: str, low: int, high: int, names: dict[str, int]):
    def number(word: str) -> int:
        value = names.get(word, int(word) if word.isdecimal() else -1)
        if not low <= value <= high:
            raise CronError(f"{name}应在 {low}～{high} 之间：{word}")
        return value

    result: set[int] = set()
    for part in text.split(","):
        found = _PART.fullmatch(part)
        if not found:
            raise CronError(f"{name}的写法不对：{part or '（空）'}")
        first, last, step = found[1], found[2], int(found[3] or 1)
        if not step:
            raise CronError(f"{name}的间隔不能为 0")
        # 星期的 7 只是周日的另一种写法，不参与间隔
        top = 6 if name == "星期" else high
        start = low if first is None else number(first)
        if last is not None:
            end = number(last)
        else:
            end = max(start, top) if first is None or found[3] else start
        if end < start:
            raise CronError(f"{name}的范围应从小到大：{part}")
        result.update(range(start, end + 1, step))
    return frozenset(x % 7 for x in result) if name == "星期" else frozenset(result)


@lru_cache(maxsize=256)
def parse(text: str) -> Cron:
    words = text.lower().split()
    if clock := re.fullmatch(r"(\d{1,2})[:：](\d{2})", text.strip(), re.A):
        # 只写时间就是每天
        words = [str(int(clock[2])), str(int(clock[1])), "*", "*", "*"]
    if len(words) != 5:
        raise CronError("应为「分 时 日 月 星期」五段，用空格隔开，如 30 23 * * *")
    sets = [_field(x, *field) for x, field in zip(words, _FIELDS, strict=True)]
    either = not words[2].startswith("*") and not words[4].startswith("*")
    cron = Cron(" ".join(words), *sets, either)
    if not cron.after(datetime(2024, 1, 1), 1):
        raise CronError("这个日期不存在")
    return cron


def due(crons: Iterable[str], start: datetime, end: datetime) -> bool:
    """(start, end] 之间有没有到过其中一个时间。"""
    rules = [parse(x) for x in crons]
    at = end.replace(second=0, microsecond=0)
    for _ in range(LOOK_BACK if rules else 0):
        if at <= start:
            break
        if any(rule.matches(at) for rule in rules):
            return True
        at -= MINUTE
    return False


def upcoming(crons: Iterable[str], now: datetime, count: int = 3) -> list[datetime]:
    """按这些表达式，接下来的几次时间。"""
    return sorted({at for x in crons for at in parse(x).after(now, count)})[:count]
