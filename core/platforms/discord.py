"""Discord。管理单位是服务器（guild），频道只作为发消息的位置。"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import re
from typing import Any

import aiohttp
import discord
from astrbot.api.message_components import Image, Plain

from .. import clock
from .base import (
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    Quote,
    Record,
    brief,
    is_id,
    read_media,
)

# 断网时 py-cord 直接抛出底层异常
_OFFLINE = (aiohttp.ClientError, OSError)
_MENTION = re.compile(r"<@!?(\d+)>")
TIMEOUT_MAX = 28 * 86400
AUDIT_DELAY = 1.5  # 审核日志常比成员离开事件晚一点写入


class DiscordOps(BaseOps):
    name = "discord"
    caps = PLATFORM_CAPS["discord"]
    has_channels = True

    def __init__(self, inst: Any, store: Any) -> None:
        super().__init__(inst, store)
        self._client: Any = None

    @property
    def client(self) -> Any:
        client = getattr(self.inst, "client", None)
        if client is None or client.user is None:
            raise OpError("Discord 还没有连接成功")
        return client

    def bot_id(self, ctx: Ctx) -> str:
        return str(self.client.user.id)

    async def _call(self, coro: Any) -> Any:
        try:
            return await coro
        except discord.Forbidden as exc:
            raise OpError("机器人没有对应的服务器权限，或目标的身份组更高") from exc
        except discord.NotFound as exc:
            raise OpError("目标不存在") from exc
        except discord.HTTPException as exc:
            raise OpError(brief(exc.text or exc, 120)) from exc
        except _OFFLINE as exc:
            raise OpError(f"连接 Discord 失败（{type(exc).__name__}）") from exc

    def context(self, event: Any) -> Ctx:
        channel = str(event.get_group_id() or "")
        raw = event.message_obj.raw_message
        guild = getattr(raw, "guild", None)
        guild_id = getattr(guild, "id", None) or getattr(raw, "guild_id", None)
        return Ctx(
            self.platform_id,
            str(guild_id or ""),
            channel,
            str(event.get_self_id() or ""),
            event,
        )

    def _guild(self, gid: str) -> discord.Guild:
        guild = self.client.get_guild(int(gid)) if is_id(gid) else None
        if guild is None:
            raise OpError("机器人不在这个服务器里")
        return guild

    async def _member(self, gid: str, uid: str) -> discord.Member:
        if not is_id(uid):
            raise OpError(f"无效的用户 ID：{uid}")
        guild = self._guild(gid)
        member = guild.get_member(int(uid))
        return member or await self._call(guild.fetch_member(int(uid)))

    async def mentions(self, event: Any) -> list[tuple[str, str]]:
        raw = event.message_obj.raw_message
        names = {
            str(u.id): u.display_name for u in getattr(raw, "mentions", None) or []
        }
        text = getattr(raw, "content", None) or event.message_str
        bot = str(self.client.user.id)
        return [
            (uid, names.get(uid, ""))
            for uid in dict.fromkeys(_MENTION.findall(text))
            if uid != bot
        ]

    def strip_mentions(self, text: str) -> str:
        return _MENTION.sub(" ", text)

    def quoted(self, event: Any) -> Quote | None:
        ref = getattr(event.message_obj.raw_message, "reference", None)
        if ref is None or not ref.message_id:
            return super().quoted(event)
        message = ref.resolved
        if not isinstance(message, discord.Message):
            return Quote(str(ref.message_id))
        chain: list[Any] = [Plain(message.content)] if message.content else []
        chain += [
            Image(file=a.url, url=a.url)
            for a in message.attachments
            if (a.content_type or "").startswith("image/")
        ]
        return Quote(
            str(message.id),
            str(message.author.id),
            message.author.display_name,
            message.content,
            chain,
        )

    # ---------- 事件 ----------

    def attach(self, emit: Any) -> None:
        super().attach(emit)
        client = getattr(self.inst, "client", None)
        if client is None or client is self._client:
            return
        client.add_listener(self._on_join, "on_member_join")
        client.add_listener(self._on_remove, "on_member_remove")
        client.add_listener(self._on_guild_join, "on_guild_join")
        client.add_listener(self._on_guild_remove, "on_guild_remove")
        self._client = client

    def detach(self) -> None:
        if self._client is not None:
            self._client.remove_listener(self._on_join, "on_member_join")
            self._client.remove_listener(self._on_remove, "on_member_remove")
            self._client.remove_listener(self._on_guild_join, "on_guild_join")
            self._client.remove_listener(self._on_guild_remove, "on_guild_remove")
            self._client = None
        super().detach()

    async def _on_guild_join(self, guild: discord.Guild) -> None:
        self._emit_self("bot_joined", guild)

    async def _on_guild_remove(self, guild: discord.Guild) -> None:
        # 不告诉是谁移出的，也分不清是被移出还是主动退出
        self._emit_self("bot_left", guild)

    def _emit_self(self, kind: str, guild: discord.Guild) -> None:
        me = str(self.client.user.id)
        self.emit(
            GroupEvent(
                kind,
                Ctx(self.platform_id, str(guild.id), "", me),
                me,
                extra={"group_name": guild.name},
            )
        )

    async def _on_join(self, member: discord.Member) -> None:
        if member.id == self.client.user.id:
            return
        gid = str(member.guild.id)
        self.emit(
            GroupEvent(
                "join",
                Ctx(self.platform_id, gid, "", str(self.client.user.id)),
                str(member.id),
                member.display_name,
            )
        )

    async def _on_remove(self, member: discord.Member) -> None:
        gid = str(member.guild.id)
        ctx = Ctx(self.platform_id, gid, "", str(self.client.user.id))
        if member.id == self.client.user.id:
            return
        await asyncio.sleep(AUDIT_DELAY)
        operator = await self._kicked_by(member)
        self.emit(
            GroupEvent(
                "kick" if operator else "leave",
                ctx,
                str(member.id),
                member.display_name,
                str(operator.id) if operator else "",
                operator.display_name if operator else "",
            )
        )

    async def _kicked_by(self, member: discord.Member) -> Any:
        """成员离开事件不说明原因，只能查审核日志；没有权限时按主动退出处理。"""
        since = discord.utils.utcnow() - dt.timedelta(seconds=15)
        for action in (discord.AuditLogAction.kick, discord.AuditLogAction.ban):
            try:
                async for entry in member.guild.audit_logs(limit=5, action=action):
                    if entry.created_at < since:
                        break
                    if entry.target and entry.target.id == member.id:
                        return entry.user
            except (discord.HTTPException, *_OFFLINE):
                return None
        return None

    # ---------- 查询 ----------

    async def groups(self) -> list[dict[str, Any]] | None:
        try:
            client = self.client
        except OpError:
            return None
        return [
            {
                "id": str(g.id),
                "name": g.name,
                "member_count": g.member_count,
                "avatar": str(g.icon.url) if g.icon else "",
            }
            for g in client.guilds
        ]

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        guild = self._guild(ctx.group_id)
        return {"name": guild.name, "member_count": guild.member_count}

    async def channels(self, gid: str) -> list[dict[str, str]]:
        guild = self._guild(gid)
        return [
            {"id": str(c.id), "name": c.name}
            for c in guild.text_channels
            if c.permissions_for(guild.me).send_messages
        ]

    async def default_channel(self, gid: str) -> str:
        guild = self._guild(gid)
        channel = guild.system_channel
        if channel and channel.permissions_for(guild.me).send_messages:
            return str(channel.id)
        stored = self.store.group(self.platform_id, gid).get("channel_id")
        if is_id(stored) and guild.get_channel(int(stored)):
            return str(stored)
        rows = await self.channels(gid)
        if not rows:
            raise OpError("没有可以发言的频道")
        return rows[0]["id"]

    @staticmethod
    def _to_member(member: discord.Member) -> Member:
        perms = member.guild_permissions
        if member.id == member.guild.owner_id:
            role = "owner"
        elif perms.administrator or perms.manage_guild or perms.moderate_members:
            role = "admin"
        else:
            role = "member"
        return Member(
            str(member.id),
            member.name,
            member.nick or member.global_name or "",
            role,
            join_time=int(member.joined_at.timestamp()) if member.joined_at else 0,
        )

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        try:
            return self._to_member(await self._member(ctx.group_id, uid))
        except OpError:
            return None

    async def members(self, ctx: Ctx) -> list[Member]:
        guild = self._guild(ctx.group_id)
        if not guild.chunked:
            await self._call(guild.chunk())
        return [self._to_member(m) for m in guild.members if not m.bot]

    # ---------- 管理 ----------

    async def mute(self, ctx: Ctx, uid: str, seconds: int) -> None:
        member = await self._member(ctx.group_id, uid)
        if seconds <= 0:
            await self._call(member.remove_timeout())
        else:
            duration = dt.timedelta(seconds=min(seconds, TIMEOUT_MAX))
            await self._call(member.timeout_for(duration))

    async def muted(self, ctx: Ctx) -> list[tuple[str, str, int]]:
        guild = self._guild(ctx.group_id)
        if not guild.chunked:
            await self._call(guild.chunk())
        now = discord.utils.utcnow()
        return [
            (str(m.id), m.display_name, int(until.timestamp()))
            for m in guild.members
            if (until := m.communication_disabled_until) and until > now
        ]

    async def whole_mute(self, ctx: Ctx, enable: bool) -> None:
        """改服务器的 @everyone 发言权限；频道单独允许发言的身份组不受影响。"""
        role = self._guild(ctx.group_id).default_role
        perms = role.permissions
        saved = self.store.group(ctx.platform_id, ctx.group_id).get("everyone") or {}
        if enable:
            if not perms.send_messages:
                if saved:
                    return
                # 服务器自己关的，不能当成是机器人关的，否则宵禁结束时会把它打开
                raise OpError("服务器原本就没有给 @everyone 发言权限")
            saved = {"threads": perms.send_messages_in_threads}
            perms.update(send_messages=False, send_messages_in_threads=False)
        else:
            perms.update(
                send_messages=True,
                send_messages_in_threads=saved.get("threads", True),
            )
        await self._call(role.edit(permissions=perms))
        await self.store.touch_group(
            ctx.platform_id, ctx.group_id, everyone=saved if enable else {}
        )

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        member = await self._member(ctx.group_id, uid)
        await self._call(
            member.ban(delete_message_seconds=0) if block else member.kick()
        )

    async def leave(self, ctx: Ctx) -> None:
        await self._call(self._guild(ctx.group_id).leave())

    async def unblock(self, ctx: Ctx, uid: str) -> None:
        if not is_id(uid):
            raise OpError(f"无效的用户 ID：{uid}")
        guild = self._guild(ctx.group_id)
        await self._call(guild.unban(discord.Object(id=int(uid))))

    async def card(self, ctx: Ctx, uid: str, card: str) -> None:
        member = await self._member(ctx.group_id, uid)
        await self._call(member.edit(nick=card[:32] or None))

    def _partial(self, ctx: Ctx, message_id: str) -> discord.PartialMessage:
        channel = self.client.get_channel(int(ctx.target))
        if channel is None or not is_id(message_id):
            raise OpError("找不到这条消息")
        return channel.get_partial_message(int(message_id))

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        await self._call(self._partial(ctx, message_id).delete())

    async def history(self, ctx: Ctx, limit: int) -> list[tuple[str, str]] | None:
        channel = self.client.get_channel(int(ctx.target))
        if channel is None:
            return None
        try:
            return [
                (str(m.id), str(m.author.id))
                async for m in channel.history(limit=limit)
            ]
        except (discord.HTTPException, *_OFFLINE):
            return None

    async def records(self, ctx: Ctx, since: int, limit: int) -> list[Record] | None:
        guild = self._guild(ctx.group_id)
        after = dt.datetime.fromtimestamp(since, dt.UTC)
        result: list[Record] = []
        for channel in guild.text_channels:
            perms = channel.permissions_for(guild.me)
            last = channel.last_message_id
            if not perms.read_message_history or not perms.read_messages:
                continue
            if not last or discord.utils.snowflake_time(last) < after:
                continue
            try:
                async for m in channel.history(
                    limit=limit, after=after, oldest_first=False
                ):
                    if not m.author.bot:
                        result.append(
                            Record(
                                str(m.author.id),
                                m.author.display_name,
                                int(m.created_at.timestamp()),
                                re.sub(r"<@!?(\d+)>", r"@[\1]", m.content),
                                len(m.stickers),
                                str(m.id),
                            )
                        )
            except (discord.HTTPException, *_OFFLINE):
                continue
        return sorted(result, key=lambda x: x.at)[-limit:]

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        member = await self._member(ctx.group_id, uid)
        asset = member.display_avatar.with_size(128 if size <= 128 else 512)
        return await self._call(asset.read())

    async def essence(self, ctx: Ctx, message_id: str, enable: bool) -> None:
        message = self._partial(ctx, message_id)
        await self._call(message.pin() if enable else message.unpin())

    async def essence_list(self, ctx: Ctx) -> list[str]:
        channel = self.client.get_channel(int(ctx.target))
        if channel is None:
            raise OpError("找不到当前频道")
        pins = channel.pins()
        rows = (
            [m async for m in pins]
            if hasattr(pins, "__aiter__")
            else await self._call(pins)
        )
        result = []
        for row in rows:
            message = getattr(row, "message", row)
            text = brief(message.content or "[消息]", 80)
            result.append(
                f"{clock.local(message.created_at.timestamp()):%Y-%m-%d} "
                f"{message.author.display_name}：{text}"
            )
        return result

    async def portrait(self, ctx: Ctx, image: str) -> None:
        guild = self._guild(ctx.group_id)
        await self._call(guild.edit(icon=await read_media(image)))

    async def rename(self, ctx: Ctx, name: str) -> None:
        if not 2 <= len(name) <= 100:
            raise OpError("服务器名称应为 2～100 个字符")
        await self._call(self._guild(ctx.group_id).edit(name=name))

    async def notice(self, ctx: Ctx, text: str, image: str) -> None:
        channel = self.client.get_channel(int(ctx.target))
        if channel is None:
            raise OpError("找不到当前频道")
        kwargs: dict[str, Any] = {}
        if image:
            kwargs["file"] = discord.File(
                io.BytesIO(await read_media(image)), "notice.png"
            )
        message = await self._call(channel.send(text[:2000], **kwargs))
        await self._call(message.pin())

    async def notice_list(self, ctx: Ctx) -> list[str]:
        return await self.essence_list(ctx)

    # ---------- 机器人资料 ----------

    async def bots(self) -> list[dict[str, str]]:
        return [await self.bot_info(Ctx(self.platform_id, ""))]

    async def bot_info(self, ctx: Ctx) -> dict[str, str]:
        user = self.client.user
        return {
            "id": str(user.id),
            "name": str(user.name),
            "avatar": str(user.display_avatar.url),
            "signature": "",
            "status": "",
        }

    async def set_bot_name(self, ctx: Ctx, name: str) -> None:
        if not 2 <= len(name) <= 32:
            raise OpError("Discord 机器人的昵称应为 2～32 个字符")
        await self._call(self.client.user.edit(username=name))

    async def set_bot_avatar(self, ctx: Ctx, data: bytes) -> None:
        await self._call(self.client.user.edit(avatar=data))
