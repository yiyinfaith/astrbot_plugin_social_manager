"""权限等级与判定。"""

from __future__ import annotations

from enum import IntEnum

from .platforms.base import Member


class Level(IntEnum):
    """数字越小权限越高。"""

    SUPERUSER = 0
    OWNER = 1
    ADMIN = 2
    HIGH = 3
    MEMBER = 4
    UNKNOWN = 5

    @property
    def label(self) -> str:
        return _LABELS[self]


_LABELS = {
    Level.SUPERUSER: "超管",
    Level.OWNER: "群主",
    Level.ADMIN: "管理员",
    Level.HIGH: "高等级成员",
    Level.MEMBER: "成员",
    Level.UNKNOWN: "未知身份",
}
_BY_LABEL = {v: k for k, v in _LABELS.items()}
BOT_LEVELS = {"owner": Level.OWNER, "admin": Level.ADMIN, "member": Level.MEMBER}


def from_label(label: str) -> Level:
    return _BY_LABEL.get(label, Level.ADMIN)


def member_level(member: Member | None, threshold: int) -> Level:
    if member is None or not member.role:
        return Level.UNKNOWN
    if member.role == "owner":
        return Level.OWNER
    if member.role == "admin":
        return Level.ADMIN
    if member.level is not None and member.level >= threshold > 0:
        return Level.HIGH
    return Level.MEMBER
