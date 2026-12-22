"""QQ 官方机器人。只有频道（guild）开放了管理接口，QQ 群没有。"""

from __future__ import annotations

import re
from typing import Any

from .base import (
    MAX_AVATAR,
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    Member,
    OpError,
    brief,
    download,
)

_CAPS = PLATFORM_CAPS["qq_official"]
_MENTION = re.compile(r"<@!?(\w+)>")


class QQOfficialOps(BaseOps):
    name = "qq_official"
    caps = _CAPS
    has_channels = True

    @property
    def api(self) -> Any:
        return self.inst.client.api

    async def _call(self, coro: Any) -> Any:
        try:
            return await coro
        except Exception as exc:
            raise OpError(brief(exc, 120) or "QQ 拒绝了这个操作") from exc

    def context(self, event: Any) -> Ctx:
        channel = str(event.get_group_id() or "")
        guild = getattr(event.message_obj.raw_message, "guild_id", None)
        return Ctx(
            self.platform_id,
            str(guild or channel),
            channel,
            str(event.get_self_id() or ""),
            event,
        )

    @staticmethod
    def _is_guild(ctx: Ctx) -> bool:
        return ctx.group_id != ctx.channel_id

    def caps_for(self, ctx: Ctx | None) -> frozenset[str]:
        # 频道的 guild_id 与 channel_id 不同；QQ 群两者都是 group_openid
        return _CAPS if ctx is None or self._is_guild(ctx) else frozenset()

    def strip_mentions(self, text: str) -> str:
        return _MENTION.sub(" ", text)

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        if self._is_guild(ctx):
            row = await self._call(self.api.get_guild_member(ctx.group_id, uid))
            url = str((row.get("user") or {}).get("avatar") or "")
        else:
            side = 100 if size <= 100 else 640
            url = f"https://q.qlogo.cn/qqapp/{self.inst.appid}/{uid}/{side}"
        return await download(url, MAX_AVATAR) if url else b""

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        if not self._is_guild(ctx):
            return await super().member(ctx, uid)
        if uid == ctx.self_id:
            # 机器人的实际权限由频道主授予，查不到时交给接口判断
            return Member(uid, "机器人", role="admin")
        try:
            row = await self.api.get_guild_member(ctx.group_id, uid)
        except Exception:
            return None
        roles = {str(x) for x in row.get("roles") or []}
        role = "owner" if "4" in roles else "admin" if "2" in roles else "member"
        name = str((row.get("user") or {}).get("username") or "")
        return Member(uid, name, str(row.get("nick") or ""), role)

    async def mute(self, ctx: Ctx, uid: str, seconds: int) -> None:
        await self._call(
            self.api.mute_member(ctx.group_id, uid, mute_seconds=str(seconds))
        )

    async def whole_mute(self, ctx: Ctx, enable: bool) -> None:
        if enable:
            # 接口要求给出时长，宵禁会在结束时主动解除
            await self._call(
                self.api.mute_all(ctx.group_id, mute_seconds=str(30 * 86400))
            )
        else:
            await self._call(self.api.cancel_mute_all(ctx.group_id))

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        await self._call(
            self.api.get_delete_member(ctx.group_id, uid, add_blacklist=block)
        )

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        await self._call(self.api.recall_message(ctx.channel_id, message_id))

    async def essence(self, ctx: Ctx, message_id: str, enable: bool) -> None:
        call = self.api.put_pin if enable else self.api.delete_pin
        await self._call(call(ctx.channel_id, message_id))

    async def essence_list(self, ctx: Ctx) -> list[str]:
        data = await self._call(self.api.get_pins(ctx.channel_id))
        result = []
        for mid in data.get("message_ids") or []:
            try:
                row = await self.api.get_message(ctx.channel_id, mid)
                row = row.get("message", row)
                name = (row.get("author") or {}).get("username") or ""
                result.append(f"{name}：{brief(row.get('content') or '[消息]', 80)}")
            except Exception:
                result.append(f"消息 {mid}")
        return result

    async def channels(self, gid: str) -> list[dict[str, str]]:
        try:
            rows = await self.api.get_channels(gid)
        except Exception:
            return []
        return [
            {"id": str(c["id"]), "name": c.get("name") or ""}
            for c in rows
            if c.get("type") == 0
        ]
