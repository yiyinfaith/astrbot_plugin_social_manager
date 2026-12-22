"""Telegram。管理单位是整个群，话题只作为发消息的位置。"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from astrbot.api.message_components import At, Plain
from telegram import ChatPermissions, MessageEntity
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import ChatJoinRequestHandler

from .. import clock
from .base import (
    PLATFORM_CAPS,
    BaseOps,
    Ctx,
    GroupEvent,
    Member,
    OpError,
    Unreachable,
    brief,
    is_id,
    read_media,
)

_HINTS = {
    "not enough rights": "机器人没有对应的管理员权限",
    "user is an administrator": "不能对管理员执行这个操作",
    "can't remove chat owner": "不能对群主执行这个操作",
    "can't restrict self": "不能对机器人自己执行这个操作",
    "participant_id_invalid": "这个用户不在群里",
    "user not found": "找不到这个用户",
    "message to delete not found": "消息不存在或已被撤回",
    "message can't be deleted": "这条消息不能撤回（超过 48 小时或没有权限）",
    "supergroup": "只有超级群支持这个操作",
    "right_forbidden": "机器人没有对应的管理员权限",
    "hide_requester_missing": "这条申请已处理",
}


class TelegramOps(BaseOps):
    name = "telegram"
    caps = PLATFORM_CAPS["telegram"]
    inline_events = True
    strict_bot_role = True
    bot_levels = {
        "title": "admin",
        "title_me": "admin",
        "admin_on": "admin",
        "admin_off": "admin",
    }

    def __init__(self, inst: Any, store: Any) -> None:
        super().__init__(inst, store)
        self._handler: ChatJoinRequestHandler | None = None
        self._app: Any = None

    @property
    def bot(self) -> Any:
        return self.inst.client

    def bot_id(self, ctx: Ctx) -> str:
        return str(self.bot.id)

    @staticmethod
    def _id(value: str, what: str = "用户 ID") -> int:
        """Telegram 的用户和群 ID 可能带负号。"""
        text = str(value)
        if not is_id(text.removeprefix("-")):
            raise OpError(f"无效的{what}：{value}")
        return int(text)

    async def _call(self, coro: Any) -> Any:
        try:
            return await coro
        except TelegramError as exc:
            text = str(exc.message or exc)
            lower = text.lower()
            for key, hint in _HINTS.items():
                if key in lower:
                    raise OpError(hint) from exc
            # BadRequest 也是 NetworkError 的子类，但它表示 Telegram 已经明确拒绝
            if isinstance(exc, NetworkError) and not isinstance(exc, BadRequest):
                raise Unreachable(
                    f"连接 Telegram 失败（{type(exc).__name__}）"
                ) from exc
            raise OpError(brief(text, 120)) from exc

    def context(self, event: Any) -> Ctx:
        gid = str(event.get_group_id() or "")
        return Ctx(
            self.platform_id,
            gid.split("#")[0],
            gid,
            str(event.get_self_id() or ""),
            event,
        )

    @staticmethod
    def _message(event: Any) -> Any:
        raw = event.message_obj.raw_message
        return getattr(raw, "message", None) or getattr(raw, "effective_message", None)

    async def avatar_data(self, ctx: Ctx, uid: str, size: int) -> bytes:
        photos = await self._call(
            self.bot.get_user_profile_photos(self._id(uid), limit=1)
        )
        if not photos.photos:
            return b""
        sizes = sorted(photos.photos[0], key=lambda x: x.width)
        photo = next((x for x in sizes if x.width >= size), sizes[-1])
        file = await self._call(self.bot.get_file(photo.file_id))
        return bytes(await self._call(file.download_as_bytearray()))

    async def observe(self, event: Any) -> None:
        """记住 用户名 → ID：Telegram 没有按用户名查普通用户的接口。"""
        message = self._message(event)
        users = [getattr(message, "from_user", None)]
        reply = getattr(message, "reply_to_message", None)
        users.append(getattr(reply, "from_user", None))
        for user in users:
            if user is not None and user.username:
                await self.store.remember_user(
                    self.platform_id, user.username, str(user.id), user.full_name
                )

    async def mentions(self, event: Any) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        message = self._message(event)
        # 带图的消息，文字和其中的 @ 在图片说明里
        entities = getattr(message, "entities", None) or getattr(
            message, "caption_entities", None
        )
        for entity in entities or ():
            # 没有用户名的人被 @ 时是 text_mention，实体里直接带用户
            if entity.type == MessageEntity.TEXT_MENTION and entity.user:
                if entity.user.id != self.bot.id:
                    result.append((str(entity.user.id), entity.user.full_name))
        self_name = str(event.get_self_id()).lower()
        for seg in event.get_messages():
            if not isinstance(seg, At) or str(seg.qq).lower() == self_name:
                continue
            name = str(seg.qq)
            if is_id(name):
                result.append((name, str(seg.name or "")))
            elif known := self.store.find_user(self.platform_id, name):
                result.append(known)
            else:
                result.append(("", f"@{name}"))
        return result

    # ---------- 事件 ----------

    def inline_event(self, event: Any) -> GroupEvent | None:
        message = self._message(event)
        if message is None:
            return None
        ctx = self.context(event)
        operator = getattr(message, "from_user", None)
        op_id = str(operator.id) if operator else ""
        op_name = operator.full_name if operator else ""
        members = message.new_chat_members or ()
        joined = [u for u in members if u.id != self.bot.id]
        if len(joined) < len(members):
            self.emit(
                GroupEvent(
                    "bot_joined",
                    ctx,
                    str(self.bot.id),
                    operator_id=op_id,
                    operator_name=op_name,
                )
            )
        if joined:
            first = joined[0]
            return GroupEvent(
                "join",
                ctx,
                str(first.id),
                first.full_name,
                "" if op_id == str(first.id) else op_id,
                op_name,
                extra={"more": [(str(u.id), u.full_name) for u in joined[1:]]},
            )
        left = message.left_chat_member
        if left is None:
            return None
        if left.id == self.bot.id:
            kicked = op_id and op_id != str(left.id)
            return GroupEvent(
                "bot_kicked" if kicked else "bot_left",
                ctx,
                str(left.id),
                operator_id=op_id,
                operator_name=op_name,
            )
        kicked = op_id and op_id != str(left.id)
        return GroupEvent(
            "kick" if kicked else "leave",
            ctx,
            str(left.id),
            left.full_name,
            op_id if kicked else "",
            op_name if kicked else "",
        )

    def attach(self, emit: Any) -> None:
        super().attach(emit)
        app = getattr(self.inst, "application", None)
        if app is None or app is self._app:
            return
        # 适配器恢复连接时会重建 application，所以按对象身份判断是否需要重新挂接
        self._handler = ChatJoinRequestHandler(self._on_join_request)
        app.add_handler(self._handler, group=-57)
        self._app = app

    def detach(self) -> None:
        if self._app is not None and self._handler is not None:
            try:
                self._app.remove_handler(self._handler, group=-57)
            except (KeyError, ValueError):
                pass
        self._app = self._handler = None
        super().detach()

    async def _on_join_request(self, update: Any, _context: Any) -> None:
        req = update.chat_join_request
        if req is None:
            return
        gid = str(req.chat.id)
        ctx = Ctx(self.platform_id, gid, gid, str(self.bot.username or ""))
        self.emit(
            GroupEvent(
                "request",
                ctx,
                str(req.from_user.id),
                req.from_user.full_name,
                comment=req.bio or "",
                flag=f"{gid}:{req.from_user.id}:{int(time.time())}",
                extra={"group_name": req.chat.title or ""},
            )
        )

    # ---------- 查询 ----------

    async def group_info(self, ctx: Ctx) -> dict[str, Any]:
        info = await super().group_info(ctx)
        try:
            info["name"] = (await self.bot.get_chat(ctx.group_id)).title or info["name"]
            info["member_count"] = await self.bot.get_chat_member_count(ctx.group_id)
        except TelegramError:
            pass
        return info

    async def member(self, ctx: Ctx, uid: str) -> Member | None:
        if not is_id(uid.removeprefix("-")):
            return None
        try:
            row = await self.bot.get_chat_member(ctx.group_id, int(uid))
        except TelegramError:
            return None
        role = {"creator": "owner", "administrator": "admin"}.get(row.status, "member")
        if row.status in ("left", "kicked"):
            role = ""
        return Member(uid, row.user.full_name, role=role)

    # ---------- 管理 ----------

    async def mute(self, ctx: Ctx, uid: str, seconds: int) -> None:
        if seconds <= 0:
            chat = await self._call(self.bot.get_chat(ctx.group_id))
            permissions = chat.permissions or ChatPermissions.all_permissions()
            # 宵禁期间群默认权限是关闭的，解禁个人时不能把这个状态写给他
            if not permissions.can_send_messages:
                permissions = ChatPermissions.all_permissions()
            await self._call(
                self.bot.restrict_chat_member(ctx.group_id, self._id(uid), permissions)
            )
            return
        # Telegram 把少于 30 秒的限制当成永久，按 31 秒处理
        until = datetime.fromtimestamp(time.time() + max(seconds, 31), UTC)
        await self._call(
            self.bot.restrict_chat_member(
                ctx.group_id,
                self._id(uid),
                ChatPermissions.no_permissions(),
                until_date=until,
            )
        )

    async def whole_mute(self, ctx: Ctx, enable: bool) -> None:
        key = f"tg_permissions:{ctx.group_id}"
        info = self.store.group(ctx.platform_id, ctx.group_id)
        if enable:
            chat = await self._call(self.bot.get_chat(ctx.group_id))
            current = chat.permissions
            if current is not None and current.can_send_messages:
                # 记下原来的默认权限，解除时原样恢复
                await self.store.touch_group(
                    ctx.platform_id, ctx.group_id, **{key: current.to_dict()}
                )
            elif current is not None and not info.get(key):
                # 群主自己关的，不能当成是机器人关的，否则宵禁结束时会替群主打开
                raise OpError("群里原本就不允许成员发言")
            permissions = ChatPermissions.no_permissions()
        else:
            saved = info.get(key)
            permissions = (
                ChatPermissions(**saved)
                if saved
                else ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=True,
                    can_send_documents=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_video_notes=True,
                    can_send_voice_notes=True,
                    can_send_polls=True,
                    can_send_other_messages=True,
                    can_add_web_page_previews=True,
                    can_invite_users=True,
                )
            )
        await self._call(self.bot.set_chat_permissions(ctx.group_id, permissions))
        if not enable:
            await self.store.touch_group(ctx.platform_id, ctx.group_id, **{key: {}})

    async def kick(self, ctx: Ctx, uid: str, block: bool = False) -> None:
        await self._call(self.bot.ban_chat_member(ctx.group_id, self._id(uid)))
        if block:
            return
        try:
            await self.bot.unban_chat_member(
                ctx.group_id, self._id(uid), only_if_banned=True
            )
        except TelegramError as exc:
            # 普通群没有封禁列表，移出就已经完成了
            if "supergroup" not in str(exc).lower():
                raise OpError("已移出，但没能解除封禁，对方暂时无法再次加入") from exc

    async def leave(self, ctx: Ctx) -> None:
        await self._call(self.bot.leave_chat(ctx.group_id))

    async def unblock(self, ctx: Ctx, uid: str) -> None:
        await self._call(
            self.bot.unban_chat_member(ctx.group_id, self._id(uid), only_if_banned=True)
        )

    async def title(self, ctx: Ctx, uid: str, title: str) -> None:
        member = await self.member(ctx, uid)
        if member is None or member.role != "admin":
            raise OpError("Telegram 只能给机器人任命的管理员设置头衔")
        await self._call(
            self.bot.set_chat_administrator_custom_title(
                ctx.group_id, self._id(uid), title[:16]
            )
        )

    async def admin(self, ctx: Ctx, uid: str, enable: bool) -> None:
        rights = dict.fromkeys(
            (
                "can_delete_messages",
                "can_restrict_members",
                "can_pin_messages",
                "can_invite_users",
                "can_manage_chat",
            ),
            enable,
        )
        await self._call(
            self.bot.promote_chat_member(ctx.group_id, self._id(uid), **rights)
        )

    async def recall(self, ctx: Ctx, message_id: str) -> None:
        await self._call(
            self.bot.delete_message(ctx.group_id, self._id(message_id, "消息 ID"))
        )

    async def essence(self, ctx: Ctx, message_id: str, enable: bool) -> None:
        call = self.bot.pin_chat_message if enable else self.bot.unpin_chat_message
        kwargs = {"disable_notification": True} if enable else {}
        await self._call(
            call(ctx.group_id, message_id=self._id(message_id, "消息 ID"), **kwargs)
        )

    async def essence_list(self, ctx: Ctx) -> list[str]:
        chat = await self._call(self.bot.get_chat(ctx.group_id))
        pinned = chat.pinned_message
        if pinned is None:
            return []
        who = pinned.from_user.full_name if pinned.from_user else ""
        text = pinned.text or pinned.caption or "[消息]"
        # Bot API 只提供最近一条置顶
        day = clock.local(pinned.date.timestamp())
        return [f"{day:%Y-%m-%d} {who}：{brief(text, 80)}"]

    async def portrait(self, ctx: Ctx, image: str) -> None:
        await self._call(self.bot.set_chat_photo(ctx.group_id, await read_media(image)))

    async def rename(self, ctx: Ctx, name: str) -> None:
        await self._call(self.bot.set_chat_title(ctx.group_id, name[:128]))

    async def notice(self, ctx: Ctx, text: str, image: str) -> None:
        if image:
            message = await self._call(
                self.bot.send_photo(
                    ctx.group_id, await read_media(image), caption=text[:1024]
                )
            )
        else:
            message = await self._call(self.bot.send_message(ctx.group_id, text[:4096]))
        await self._call(
            self.bot.pin_chat_message(ctx.group_id, message_id=message.message_id)
        )

    async def notice_list(self, ctx: Ctx) -> list[str]:
        return await self.essence_list(ctx)

    async def bots(self) -> list[dict[str, str]]:
        return [await self.bot_info(Ctx(self.platform_id, ""))]

    async def bot_info(self, ctx: Ctx) -> dict[str, str]:
        me = await self._call(self.bot.get_me())
        name = await self._call(self.bot.get_my_name())
        about = await self._call(self.bot.get_my_short_description())
        return {
            "id": str(me.id),
            "name": str(name.name or me.full_name or ""),
            "avatar": "",
            "signature": str(about.short_description or ""),
            "status": "",
        }

    async def set_bot_name(self, ctx: Ctx, name: str) -> None:
        if len(name) > 64:
            raise OpError("Telegram 机器人的昵称不能超过 64 个字符")
        await self._call(self.bot.set_my_name(name))

    async def set_bot_signature(self, ctx: Ctx, text: str) -> None:
        if len(text) > 120:
            raise OpError("Telegram 机器人的简介不能超过 120 个字符")
        await self._call(self.bot.set_my_short_description(text))

    async def handle_request(
        self, ctx: Ctx, request: dict[str, Any], approve: bool, reason: str
    ) -> None:
        call = (
            self.bot.approve_chat_join_request
            if approve
            else self.bot.decline_chat_join_request
        )
        await self._call(call(ctx.group_id, self._id(request["user_id"])))

    def at(self, uid: str, name: str) -> Any:
        label = name.replace("[", "(").replace("]", ")").replace("\\", "") or uid
        return Plain(f"[{label}](tg://user?id={uid}) ")
