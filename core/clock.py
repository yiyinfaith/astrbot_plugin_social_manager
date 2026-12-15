"""按 AstrBot 配置的时区显示时间。

服务器常在 UTC，直接用 datetime.now() 会和群友看到的时间差好几个小时。
"""

from __future__ import annotations

from datetime import datetime, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo

_name = ""


def configure(name: object) -> None:
    """记下 AstrBot 配置里的时区名，后台任务会定期刷新。"""
    global _name
    _name = str(name or "")


@lru_cache(maxsize=8)
def _zone(name: str) -> tzinfo | None:
    try:
        return ZoneInfo(name) if name else None
    except Exception:
        return None


def zone() -> tzinfo | None:
    return _zone(_name)


def now() -> datetime:
    return datetime.now(zone())


def local(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, zone())
