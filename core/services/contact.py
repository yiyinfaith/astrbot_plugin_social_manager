"""好友申请、群邀请的审批，以及机器人自己进群、被踢、被禁言时的处理。"""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain

from .. import args
from ..platforms.base import BaseOps, Ctx, GroupEvent, OpError, Unreachable, brief
from ..schema import AUTO_AGREE, AUTO_REJECT, IGNORE
from ..store import CONTACT_SCOPE, GROUP_SCOPE, USER_SCOPE, WHITE_SCOPES
from .join import FILTERED, NOTICE_HEAD

if TYPE_CHECKING:
    from ..app import App, Call

FRIEND_HEAD = "【好友申请】"
INVITE_HEAD = "【群邀请】"
HEADS = {FRIEND_HEAD: "friend", INVITE_HEAD: "invite"}
HOW_TO = {
    "friend": "引用本条发送「同意」「拒绝」「忽略」或「拉黑」；同意时可以在后面写好友备注，不写也行",
    "invite": "引用本条发送「同意」「拒绝」「忽略」或「拉黑」（拉黑这个群）；后面可以写理由，不写也行",
}
DEDUP_SECONDS = 15
# 人工同意的群邀请，在这段时间内进群不再按规则退出
TRUST_SECONDS = 86400
LEAVE_DELAY = 3
GREET_DELAY = 2
# 打开页面时不能等太久；后台检查可以慢慢来
SYNC_TIMEOUT = 5
POLL_TIMEOUT = 60
# 多久检查一次被平台拦下的申请，启动后先等一分钟让协议端连上
POLL_SECONDS = 300
FIRST_POLL = 60
# 一次发现的超过这个数就只发一条汇总
MAX_ANNOUNCE = 5
DONE = "这条申请已经处理过了，或者已经失效"


class ContactService:
    def __init__(self, app: App) -> None:
        self.app = app
        self._seen: dict[tuple[str, ...], float] = {}
        self._trusted: dict[tuple[str, str], float] = {}
        # 自动同意的群邀请，邀请人已经按名单查过
        self._vetted: dict[tuple[str, str], float] = {}
        self._handling: set[tuple[str, str]] = set()
        self._polled = time.monotonic() - POLL_SECONDS + FIRST_POLL

    def handlers(self) -> dict[str, Any]:
        return {
            "approve": self.cmd_approve,
            "refuse": self.cmd_refuse,
            "reject": self.cmd_reject,
            "ignore": self.cmd_ignore,
        }

    # ---------- 公共 ----------

    def is_auditor(self, pid: str, uid: str) -> bool:
        """审批员；超管始终是。"""
        audit = self.app.store.peek(pid, "", "audit")
        return uid in audit["users"] or uid in self.app.superusers()

    def _denied(self, pid: str, uid: str, gid: str = "") -> str:
        """按黑白名单该拒绝的原因，没有则返回空。审批员不受白名单限制。"""
        store = self.app.store
        white = store.peek(pid, "", "access")
        for key, scope, value, who in (
            ("users", USER_SCOPE, uid, "对方"),
            ("groups", GROUP_SCOPE, gid, "群"),
        ):
            if not value:
                continue
            if not white[key]:
                if store.listed(pid, scope, value):
                    return f"{who}在黑名单里"
            elif not store.listed(
                pid, WHITE_SCOPES[scope], value
            ) and not self.is_auditor(pid, uid):
                return f"{who}不在白名单里"
        return ""

    def _first(self, *key: str) -> bool:
        """协议端会重复上报同一事件。"""
        now = time.monotonic()
        self._seen = {k: t for k, t in self._seen.items() if now - t < DEDUP_SECONDS}
        if key in self._seen:
            return False
        self._seen[key] = now
        return True

    def recipients(self, pid: str) -> tuple[str, list[str]]:
        """(审批群, 审批员)；审批群发不出去时改为私聊审批员。"""
        audit = self.app.store.peek(pid, "", "audit")
        users = dict.fromkeys([*self.app.superusers(), *audit["users"]])
        return audit["group"].strip(), list(users)

    @staticmethod
    def audit_ctx(ops: BaseOps, group: str, self_id: str) -> Ctx:
        ctx = ops.stored_context(group)
        return Ctx(ctx.platform_id, group, ctx.channel_id, self_id or ctx.self_id)

    async def notify(self, ops: BaseOps, self_id: str, text: str) -> None:
        group, users = self.recipients(ops.platform_id)
        if group:
            try:
                await ops.send(self.audit_ctx(ops, group, self_id), [Plain(text)])
                return
            except Exception as exc:
                logger.warning(
                    "[社交] 发送到审批群 %s 失败，改为私聊审批员：%s", group, exc
                )
        failed = []
        for uid in users:
            try:
                await ops.send_private(uid, text, self_id)
            except Exception as exc:
                failed.append(f"{uid}（{exc}）")
        if failed and len(failed) == len(users):
            logger.warning("[社交] 没有审批员收到通知：%s", "、".join(failed))

    # ---------- 好友申请与群邀请 ----------

    async def on_request(self, ops: BaseOps, event: GroupEvent) -> None:
        ctx, store, pid = event.ctx, self.app.store, event.ctx.platform_id
        if not self._first("request", pid, ctx.self_id, event.flag):
            return
        friend = event.kind == "friend"
        mode = store.peek(pid, "", "audit")[event.kind]
        reason = self._denied(pid, event.user_id, "" if friend else ctx.group_id)
        if not reason and mode == IGNORE:
            return
        nickname = event.nickname or (await ops.user_level(ctx, event.user_id))[0]
        request: dict[str, Any] = {
            "kind": event.kind,
            "user_id": event.user_id,
            # 通知按行解析，昵称和群名里不能有换行
            "nickname": brief(nickname) or "未知昵称",
            "comment": event.comment,
            "self_id": ctx.self_id,
            "flag": event.flag,
        }
        count = None
        if not friend:
            info = await ops.group_info(ctx)
            name = brief(event.extra.get("group_name") or info.get("name"))
            request.update(target=ctx.group_id, target_name=name or "未知群名")
            count = info.get("member_count")
        lines = self._describe(request, count)

        approve = None
        if reason or mode == AUTO_REJECT:
            approve = False
        elif mode == AUTO_AGREE:
            approve = True
        if approve is not None:
            verb = "同意" if approve else "拒绝"
            if approve and not friend:
                # 进群事件里的操作者可能是放行的群管理，不一定是邀请人
                self._vetted[(pid, ctx.group_id)] = time.monotonic()
            try:
                await ops.handle_contact(ctx, request, approve, "")
                lines.append(f"已自动{verb}" + (f"：{reason}" if reason else ""))
            except OpError as exc:
                logger.warning("[社交] 自动%s失败：%s", verb, exc)
                lines.append(f"自动{verb}失败：{exc}")
                approve = None
        if approve is None:
            await store.save_request(pid, event.flag, CONTACT_SCOPE, request)
            lines.append(HOW_TO[event.kind])
            if not friend:
                await self._tell(
                    ops, event.user_id, "群邀请已收到，审批通过后我会加入", ctx.self_id
                )
        await self.notify(ops, ctx.self_id, "\n".join(lines))
        if approve and friend:
            await self._greet(ops, ctx, event.user_id)

    @staticmethod
    def _describe(request: dict[str, Any], count: int | None = None) -> list[str]:
        """通知正文。审批时按行解析，申请人填写的内容都放在账号后面。"""
        mark = FILTERED if request.get("filtered") else ""
        if request["kind"] == "friend":
            lines = [
                FRIEND_HEAD + mark,
                f"昵称：{request['nickname']}",
                f"账号：{request['user_id']}",
            ]
        else:
            lines = [
                INVITE_HEAD + mark,
                f"账号：{request['user_id']}",
                f"群号：{request['target']}",
                f"邀请人：{request['nickname']}",
                f"群名：{request['target_name']}",
            ]
            if count:
                lines.append(f"人数：{count}")
        for label, key in (("来源", "source"), ("QQ 提示", "note")):
            if request.get(key):
                lines.append(f"{label}：{brief(request[key])}")
        if request["comment"]:
            lines.append(f"验证信息：{request['comment']}")
        return lines

    async def settle(self, event: GroupEvent) -> None:
        """申请在平台上直接处理过了，就不再挂在待处理里。"""
        ctx, store = event.ctx, self.app.store
        pid, uid, me = ctx.platform_id, event.user_id, ctx.self_id
        if event.kind == "join":
            for each in (uid, *(u for u, _ in event.extra.get("more") or ())):
                await store.settle_requests(pid, ctx.group_id, user_id=each)
        elif event.kind == "bot_joined":
            await store.settle_requests(
                pid, CONTACT_SCOPE, kind="invite", target=ctx.group_id, self_id=me
            )
        elif event.kind == "friend_added":
            self.app.chat.forget_friends(pid)
            await store.settle_requests(
                pid, CONTACT_SCOPE, kind="friend", user_id=uid, self_id=me
            )

    async def refresh(self, ops: BaseOps, limit: float = SYNC_TIMEOUT) -> None:
        """去掉在别处处理过的，补上被平台拦下的。"""
        await asyncio.gather(self.sync(ops, limit), self._collect(ops, limit))

    def poll(self) -> None:
        """被平台拦下的申请没有事件，定时去读。放到后台，不耽误宵禁。"""
        now = time.monotonic()
        if now - self._polled < POLL_SECONDS:
            return
        self._polled = now
        for ops in self.app.ops.values():
            ops.spawn(self._poll(ops))

    async def _poll(self, ops: BaseOps) -> None:
        try:
            await self.refresh(ops, POLL_TIMEOUT)
            await self._announce(ops)
        except Exception:
            logger.exception("[社交] 检查 %s 被拦下的申请出错", ops.platform_id)

    async def _announce(self, ops: BaseOps) -> None:
        """通知新出现的被拦下的申请，每条只通知一次。"""
        pid, store = ops.platform_id, self.app.store
        rows = [
            row
            for row in await store.pending_requests(pid)
            if row.get("filtered") and not row.get("notified")
        ]
        for row in rows:
            await store.mark_notified(pid, row["flag"])
        if len(rows) > MAX_ANNOUNCE:
            text = (
                f"有 {len(rows)} 条申请被 QQ 拦下，数量较多，不逐条通知。"
                "请到社交管理页面的「bot管理 → 待处理的申请」处理"
            )
            await self.notify(ops, str(rows[0].get("self_id") or ""), text)
            return
        # 先来的先通知
        for row in reversed(rows):
            try:
                if row["group_id"] != CONTACT_SCOPE:
                    await self.app.join.announce(ops, row)
                    continue
                lines = [*self._describe(row), HOW_TO[row["kind"]]]
                await self.notify(ops, str(row["self_id"]), "\n".join(lines))
            except Exception as exc:
                logger.warning("[社交] 通知被拦下的申请失败：%s", exc)

    async def _collect(self, ops: BaseOps, limit: float) -> None:
        pid, store = ops.platform_id, self.app.store
        try:
            events, complete = await asyncio.wait_for(ops.filtered_requests(), limit)
        except Exception:
            logger.debug("[社交] 读取 %s 被拦下的申请失败", pid, exc_info=True)
            return
        now = int(time.time())
        for event in events:
            if not self._wanted(pid, event):
                continue
            ctx, when = event.ctx, event.extra.get("time") or now
            request = {
                **event.extra,
                "user_id": event.user_id,
                "nickname": brief(event.nickname) or "未知昵称",
                "comment": event.comment,
                "self_id": ctx.self_id,
            }
            scope = ctx.group_id
            if event.kind != "request":
                scope = CONTACT_SCOPE
                request["kind"] = event.kind
            if event.kind == "invite":
                name = brief(event.extra.get("group_name")) or "未知群名"
                request.update(target=ctx.group_id, target_name=name)
            await store.add_filtered(pid, event.flag, scope, request, min(when, now))
        # 已经不在 QQ 那边的列表里，说明在别处处理过了
        flags = {event.flag for event in events}
        for row in await store.pending_requests(pid, CONTACT_SCOPE):
            if (
                row.get("doubt")
                and row["self_id"] in complete
                and row["flag"] not in flags
            ):
                await store.forget_request(pid, row["flag"])

    def _wanted(self, pid: str, event: GroupEvent) -> bool:
        """本来就不会交给人工的不列出来：设成不处理或自动拒绝的、没开审核的、名单不放行的。"""
        store, gid = self.app.store, event.ctx.group_id
        if event.kind == "request":
            return store.peek(pid, gid, "join")["switch"] and not store.is_blocked(
                pid, gid, event.user_id
            )
        mode = store.peek(pid, "", "audit")[event.kind]
        return mode not in (AUTO_REJECT, IGNORE) and not self._denied(
            pid, event.user_id, gid if event.kind == "invite" else ""
        )

    async def sync(self, ops: BaseOps, limit: float = SYNC_TIMEOUT) -> None:
        """在平台上拒绝申请不会有通知，列出申请前先对一遍。"""
        pid, store = ops.platform_id, self.app.store
        rows = await store.pending_requests(pid)
        if all(row.get("kind") == "friend" for row in rows):
            return
        try:
            done = await asyncio.wait_for(ops.handled_requests(), limit)
        except Exception:
            logger.debug("[社交] 核对 %s 的申请失败", pid, exc_info=True)
            return
        for row in rows:
            if row.get("kind") != "friend" and str(row["flag"]) in done:
                await store.close_request(pid, row["flag"], "settled")

    @staticmethod
    async def _tell(ops: BaseOps, uid: str, text: str, self_id: str) -> None:
        """对方不是好友时发不出去，不影响审批。"""
        try:
            await ops.send_private(uid, text, self_id)
        except Exception as exc:
            logger.debug("[社交] 私聊 %s 失败：%s", uid, exc)

    async def _greet(self, ops: BaseOps, ctx: Ctx, uid: str) -> None:
        text = self.app.store.peek(ctx.platform_id, "", "audit")["greet"].strip()
        # 让「只回应好友」马上认得这位新好友
        self.app.chat.forget_friends(ctx.platform_id)
        if text:
            # 刚通过时好友关系还没同步，马上发会失败
            await asyncio.sleep(GREET_DELAY)
            await self._tell(ops, uid, text, ctx.self_id)

    async def find(self, call: Call) -> dict[str, Any] | None:
        """按引用的通知找到要处理的申请。"""
        pid = call.ctx.platform_id
        private = call.event.is_private_chat()
        text = call.quote.text or "".join(
            str(getattr(seg, "text", "")) for seg in call.quote.chain
        )
        # 昵称和验证信息由申请人填写，里面可能写着别的标题，只认最前面的
        heads = [h for h in (NOTICE_HEAD, *HEADS) if h in text]
        if not heads:
            raise OpError("引用的不是申请通知")
        head = min(heads, key=text.index)
        # 同一个人可能既有正常的申请，又有被拦下的
        filtered = text[text.index(head) + len(head) :].startswith(FILTERED)
        if head != NOTICE_HEAD:
            return await self._find_contact(pid, HEADS[head], text, filtered)
        if private and not call.event.is_admin():
            raise OpError("只有机器人管理员能在私聊里处理进群申请")
        scope = None if private else call.ctx.group_id
        return await self.app.join.find(pid, text, scope, filtered)

    async def _find_contact(
        self, pid: str, kind: str, text: str, filtered: bool
    ) -> dict[str, Any] | None:
        # 群邀请的账号和群号写在最前面，好友申请的账号在昵称之后、验证信息之前；
        # 昵称不会换行，所以每个字段都取第一次出现的
        first: dict[str, str] = {}
        for match in re.finditer(r"^(账号|群号)：\s*(\S+)\s*$", text, re.M):
            first.setdefault(match.group(1), match.group(2))
        if "账号" not in first:
            raise OpError("引用的通知不完整，找不到账号")
        for row in await self.app.store.pending_requests(pid, CONTACT_SCOPE):
            if row["kind"] != kind or str(row["user_id"]) != first["账号"]:
                continue
            if bool(row.get("filtered")) is not filtered:
                continue
            if kind == "invite" and str(row["target"]) != first.get("群号"):
                continue
            return row
        return None

    async def handle(
        self,
        ops: BaseOps,
        request: dict[str, Any],
        approve: bool,
        text: str = "",
        block: bool = False,
    ) -> str:
        """人工处理一条申请，返回结果说明。"""
        key = (ops.platform_id, str(request["flag"]))
        if key in self._handling:
            return "这条申请正在处理"
        self._handling.add(key)
        try:
            # 查到申请之后、轮到处理之前，可能已经被别的审批员处理了
            if not await self.app.store.is_pending(*key):
                return DONE
            return await self._handle(ops, request, approve, text, block)
        finally:
            self._handling.discard(key)

    async def _handle(
        self,
        ops: BaseOps,
        request: dict[str, Any],
        approve: bool,
        text: str,
        block: bool,
    ) -> str:
        if request["group_id"] != CONTACT_SCOPE:
            return await self.app.join.handle(
                ops, request, approve, "" if approve else text, block
            )
        store, pid = self.app.store, ops.platform_id
        friend = request["kind"] == "friend"
        uid = str(request["user_id"])
        gid = "" if friend else str(request["target"])
        ctx = Ctx(pid, gid, gid, str(request.get("self_id") or ""))
        scope, value = (USER_SCOPE, uid) if friend else (GROUP_SCOPE, gid)
        who = (
            f"{request['nickname']}（{uid}）的好友申请"
            if friend
            else f"{request['target_name']}（{gid}）的群邀请"
        )
        if block:
            # 先拉黑：申请可能已经失效，但「以后都拒绝」仍然有效
            await store.ban(pid, scope, value, text or "审批时拉黑")
        elif approve:
            await store.unblock(pid, scope, value)
            if not friend:
                # 同意后协议端可能马上上报进群，要在处理之前记下
                self._trusted[(pid, gid)] = time.monotonic()
        try:
            await ops.handle_contact(ctx, request, approve, text)
        except Unreachable as exc:
            done = "已拉黑，但" if block else ""
            return f"{done}处理 {who}失败：{exc}，申请还留着，可以稍后再试"
        except OpError as exc:
            self._trusted.pop((pid, gid), None)
            await store.close_request(pid, request["flag"], "failed")
            if approve and await self._already(ops, ctx, friend, uid):
                return "已经是好友了" if friend else "我已经在这个群里了"
            done = "已拉黑，但" if block else ""
            return f"{done}处理 {who}失败：{exc}"
        status = "approved" if approve else "refused"
        await store.close_request(pid, request["flag"], status)
        if approve and friend:
            # 放到后台，不让回复等着
            ops.spawn(self._greet(ops, ctx, uid))
            return f"已同意 {who}" + (f"，备注：{text}" if text else "")
        if approve:
            return f"已同意 {who}"
        verb = "已拒绝并拉黑" if block else "已拒绝"
        return f"{verb} {who}" + (f"，理由：{text}" if text else "")

    @staticmethod
    async def _already(ops: BaseOps, ctx: Ctx, friend: bool, uid: str) -> bool:
        try:
            if friend:
                return any(f["id"] == uid for f in await ops.friends(ctx))
            rows = await ops.own_groups(ctx) or []
            return any(g["id"] == ctx.group_id for g in rows)
        except OpError:
            return False

    async def ignore(self, pid: str, request: dict[str, Any]) -> str:
        """只从待处理里移除，不回应平台，所以平台离线时也能用。"""
        key = (pid, str(request["flag"]))
        if key in self._handling:
            return "这条申请正在处理"
        if not await self.app.store.is_pending(*key):
            return DONE
        await self.app.store.close_request(*key, "ignored")
        who = f"{request.get('nickname') or '未知昵称'}（{request['user_id']}）"
        return f"已忽略 {who} 的申请，对方不会收到结果"

    async def _command(self, call: Call, approve: bool, block: bool = False) -> str:
        if call.request is None:
            return DONE
        return await self.handle(call.ops, call.request, approve, call.args, block)

    async def cmd_approve(self, call: Call) -> str:
        return await self._command(call, True)

    async def cmd_refuse(self, call: Call) -> str:
        return await self._command(call, False)

    async def cmd_reject(self, call: Call) -> str:
        return await self._command(call, False, block=True)

    async def cmd_ignore(self, call: Call) -> str:
        if call.request is None:
            return DONE
        return await self.ignore(call.ctx.platform_id, call.request)

    # ---------- 机器人动态 ----------

    async def on_bot(self, ops: BaseOps, event: GroupEvent) -> None:
        ctx, pid = event.ctx, event.ctx.platform_id
        detail = str(event.extra.get("duration", event.extra.get("enable", "")))
        if event.kind == "bot_left" or not self._first(
            event.kind, pid, ctx.self_id, ctx.group_id, detail
        ):
            return
        data = self.app.store.peek(pid, "", "alert")
        name = event.extra.get("group_name")
        name = name or (await ops.group_info(ctx)).get("name") or "未知群"
        group = f"{name}（{ctx.group_id}）"
        by = await self._operator(ops, event)
        stay = False
        if event.kind == "bot_joined":
            text, stay = await self._joined(ops, event, data, group, by)
        elif event.kind == "bot_kicked":
            text = await self._kicked(event, data, group, by)
        elif event.kind == "bot_mute":
            text = await self._muted(ops, event, data, group, by)
        else:
            text = await self._admin(ops, event, data, group)
        if data["enabled"]:
            await self.notify(ops, ctx.self_id, text)
        if stay:
            await self._inspect(ops, ctx, group)

    async def _operator(self, ops: BaseOps, event: GroupEvent) -> str:
        uid = event.operator_id
        if not uid or uid == event.ctx.self_id:
            return ""
        # 已经不在群里时查不到群成员，所以先用账号资料的昵称
        name = event.operator_name or (await ops.user_level(event.ctx, uid))[0]
        name = name or await self.app.name_of(ops, event.ctx, uid)
        return uid if name == uid else f"{name}（{uid}）"

    @staticmethod
    async def _say(ops: BaseOps, ctx: Ctx, data: dict[str, Any], text: str) -> None:
        if not data["reply"]:
            return
        try:
            if ops.has_channels:
                channel = await ops.default_channel(ctx.group_id)
                ctx = Ctx(ctx.platform_id, ctx.group_id, channel, ctx.self_id)
            await ops.send(ctx, [Plain(text)])
        except Exception as exc:
            logger.info("[社交] 在群 %s 发言失败：%s", ctx.group_id, exc)

    @staticmethod
    async def _leave(ops: BaseOps, ctx: Ctx) -> str:
        """按规则退群，返回写进通知的结果。"""
        if "leave" not in ops.caps:
            return "但这个平台不支持自动退群，请手动处理"
        await asyncio.sleep(LEAVE_DELAY)
        try:
            await ops.leave(ctx)
        except OpError as exc:
            logger.warning("[社交] 自动退出群 %s 失败：%s", ctx.group_id, exc)
            return f"自动退群失败：{exc}"
        return "已自动退群"

    async def _admin(
        self, ops: BaseOps, event: GroupEvent, data: dict[str, Any], group: str
    ) -> str:
        if event.extra["enable"]:
            await self._say(ops, event.ctx, data, "收到，我现在是管理员了")
            return f"我成为了 {group} 的管理员"
        await self._say(ops, event.ctx, data, "我的管理员身份被取消了")
        return f"我在 {group} 的管理员身份被取消了"

    async def _muted(
        self,
        ops: BaseOps,
        event: GroupEvent,
        data: dict[str, Any],
        group: str,
        by: str,
    ) -> str:
        by, seconds = by or "管理员", event.extra["duration"]
        if seconds <= 0:
            return f"{by} 在 {group} 解除了我的禁言"
        text = f"我在 {group} 被 {by} 禁言了 {args.format_duration(seconds)}"
        if 0 < data["ban_time"] < seconds:
            limit = args.format_duration(data["ban_time"])
            text += f"\n超过了设定的 {limit}，{await self._leave(ops, event.ctx)}"
        return text

    async def _kicked(
        self, event: GroupEvent, data: dict[str, Any], group: str, by: str
    ) -> str:
        store, pid, uid = self.app.store, event.ctx.platform_id, event.operator_id
        done = []
        if data["block_group"]:
            await store.ban(pid, GROUP_SCOPE, event.ctx.group_id, "把机器人移出了群")
            done.append("这个群")
        if data["block_user"] and by and not self.is_auditor(pid, uid):
            await store.ban(pid, USER_SCOPE, uid, f"把机器人移出了 {group}")
            done.append("操作者")
        text = f"我被 {by or '管理员'} 移出了 {group}"
        return text + (f"\n已拉黑{'和'.join(done)}" if done else "")

    async def _joined(
        self,
        ops: BaseOps,
        event: GroupEvent,
        data: dict[str, Any],
        group: str,
        by: str,
    ) -> tuple[str, bool]:
        """返回 (通知, 是否留在群里)。"""
        ctx, pid = event.ctx, event.ctx.platform_id
        text = f"{by} 把我拉进了 {group}" if by else f"我加入了 {group}"
        approved = self._trusted.pop((pid, ctx.group_id), None)
        vetted = self._vetted.pop((pid, ctx.group_id), None)
        if approved is not None and time.monotonic() - approved < TRUST_SECONDS:
            return text, True
        if by and self.is_auditor(pid, event.operator_id):
            return text, True
        known = vetted is not None and time.monotonic() - vetted < TRUST_SECONDS
        if not (reason := await self._refusal(ops, event, data, known)):
            return text, True
        await self._say(ops, ctx, data, f"{reason}，我先退群了")
        return f"{text}\n{reason}，{await self._leave(ops, ctx)}", False

    async def _refusal(
        self, ops: BaseOps, event: GroupEvent, data: dict[str, Any], known: bool
    ) -> str:
        """不该留在这个群的原因，没有则返回空。查询失败时宁可留下。"""
        ctx = event.ctx
        by = "" if event.operator_id == ctx.self_id else event.operator_id
        if not known and (reason := self._denied(ctx.platform_id, by, ctx.group_id)):
            if reason.startswith("群"):
                return f"这个{reason}"
            return reason.replace("对方", "拉我进群的人")
        if data["min_size"] or data["max_size"]:
            count = (await ops.group_info(ctx)).get("member_count")
            if count and count < data["min_size"]:
                return f"群人数 {count} 少于 {data['min_size']}"
            if count and 0 < data["max_size"] < count:
                return f"群人数 {count} 超过 {data['max_size']}"
        if data["max_groups"]:
            rows = await ops.own_groups(ctx)
            if rows and len(rows) > data["max_groups"]:
                return f"我加的群已经超过 {data['max_groups']} 个"
        if mutual := set(data["mutual"]) - {ctx.self_id}:
            try:
                members = await ops.members(ctx)
            except OpError as exc:
                logger.info("[社交] 查询群 %s 的成员失败：%s", ctx.group_id, exc)
                return ""
            if found := next((m for m in members if m.user_id in mutual), None):
                return f"群里有互斥成员 {found.name}（{found.user_id}）"
        return ""

    async def _inspect(self, ops: BaseOps, ctx: Ctx, group: str) -> None:
        """进新群后把聊天记录转给审批员。"""
        data = self.app.store.peek(ctx.platform_id, "", "inspect")
        if not data["new_group"] or "chat_log" not in ops.caps:
            return
        await asyncio.sleep(data["delay"])
        rows = await ops.chat_log(ctx, "group", ctx.group_id, data["count"])
        if not rows:
            return
        title = f"{group} 最近的聊天记录："
        audit_group, users = self.recipients(ctx.platform_id)
        if audit_group:
            try:
                target = self.audit_ctx(ops, audit_group, ctx.self_id)
                await ops.send(target, [Plain(title)])
                await ops.forward(target, "", rows, data["batch"])
                return
            except OpError as exc:
                logger.warning("[社交] 转发到审批群失败，改为私聊审批员：%s", exc)
        for uid in users:
            try:
                await ops.send_private(uid, title, ctx.self_id)
                await ops.forward(ctx, uid, rows, data["batch"])
            except OpError as exc:
                logger.info("[社交] 转发聊天记录给 %s 失败：%s", uid, exc)
