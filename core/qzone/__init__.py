"""QQ 空间说说：读取、发表、点赞、评论和删除。

优先用 QQ 空间的网页接口，协议端给不出登录凭据时改用它自带的说说接口。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_EMOJI = re.compile(r"\[em\].*?\[/em\]")
_MENTION = re.compile(r"@?\{uin:[^{}]*?nick:([^{},]*)[^{}]*\}")


def clean(text: object) -> str:
    """去掉表情代码，把 `@{uin:1,nick:小明}` 写成 @小明。"""
    value = _MENTION.sub(lambda m: f"@{m[1].strip()} ", str(text or ""))
    return _EMOJI.sub("", value).strip()


@dataclass
class Comment:
    id: str
    user_id: str
    name: str
    text: str
    at: int = 0
    # 楼中楼所在的主评论和它的作者
    parent: str = ""
    parent_user: str = ""


@dataclass
class Post:
    user_id: str
    tid: str
    name: str = ""
    text: str = ""
    # 转发的原文
    forward: str = ""
    images: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    at: int = 0
    comments: list[Comment] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return self.user_id, self.tid

    @property
    def content(self) -> str:
        """给大模型看的内容。"""
        parts = [self.text]
        if self.forward:
            parts.append(f"（转发：{self.forward}）")
        if self.images:
            parts.append(f"（{len(self.images)} 张图片）")
        return "\n".join(x for x in parts if x)


@dataclass
class Visitor:
    user_id: str
    name: str
    at: int
    source: str = ""
    note: str = ""
