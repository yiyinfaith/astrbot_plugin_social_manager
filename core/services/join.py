"""进群申请审核与黑名单。"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain

from ..platforms.base import BaseOps, Ctx, GroupEvent, OpError

if TYPE_CHECKING:
    from ..app import App, Call

DEDUP_SECONDS = 15
NOTICE_HEAD = "【进群申请】"


class JoinService:
    def __init__(self, app: App) -> None:
        self.app = app
        # 未通过次数只防短期反复申请，重启清零即可
        self._fails: dict[tuple[str, str, str], int] = {}
        self._seen: dict[tuple[str, str, str], tuple[float, str, str]] = {}

    def handlers(self) -> dict[str, Any]:
        return {
            "join_switch": self.cmd_switch,
            "join_accept": self.cmd_accept,
            "join_reject": self.cmd_reject,
            "join_no_match": self.cmd_no_match,
            "join_level": self.cmd_level,
            "join_times": self.cmd_times,
            "join_block": self.cmd_block,
            "approve": self.cmd_approve,
            "refuse": self.cmd_refuse,
        }

    # ---------- 自动审核 ----------

    async def decide(
        self, ctx: Ctx, data: dict[str, Any], uid: str, comment: str, level: int | None
    ) -> tuple[bool | None, str]:
        """返回 (是否通过, 原因)；None 表示交给人工。"""
        pid, gid = ctx.platform_id, ctx.group_id
        if data["min_level"] > 0 and level is not None and level < data["min_level"]:
            return False, f"等级过低（{level}<{data['min_level']}）"
        # QQ 的附言是「问题：…\n答案：…」，只匹配答案部分
        answer = re.split(r"\n?答案[:：]", comment, maxsplit=1)[-1].lower()
        if any(w.lower() in answer for w in data["reject_words"]):
            if data["reject_word_block"]:
                await self.app.store.block(pid, gid, uid, "命中进群黑词")
                return False, "命中进群黑词，已拉黑"
            return False, "命中进群黑词"
        if any(w.lower() in answer for w in data["accept_words"]):
            return True, "命中进群白词"
        if data["max_time"] > 0:
            key = (pid, gid, uid)
            self._fails[key] = self._fails.get(key, 0) + 1
            if self._fails[key] >= data["max_time"]:
                self._fails.pop(key, None)
                await self.app.store.block(pid, gid, uid, "多次申请未通过")
                return False, f"申请次数已达上限（{data['max_time']} 次），已拉黑"
        if data["no_match_reject"]:
            return False, "未命中进群关键词"
        return None, ""

    async def on_request(self, ops: BaseOps, event: GroupEvent) -> None:
        ctx, store = event.ctx, self.app.store
        now = time.monotonic()
        self._seen = {k: v for k, v in self._seen.items() if now - v[0] < DEDUP_SECONDS}
        key = (ctx.platform_id, ctx.group_id, event.user_id)
        if seen := self._seen.get(key):
            # 群里其他机器人收到的同一条，或协议端重复上报；被驳回后马上重新申请的不算
            if seen[1] != ctx.self_id or seen[2] == event.flag:
                return
        self._seen[key] = (now, ctx.self_id, event.flag)
        request = {
            **event.extra,
            "user_id": event.user_id,
            "nickname": event.nickname,
            "comment": event.comment,
            "self_id": ctx.self_id,
            "flag": event.flag,
        }
        # 黑名单不受审核开关影响，否则「群拉黑」「退群拉黑」形同虚设
        if store.is_blocked(ctx.platform_id, ctx.group_id, event.user_id):
            await ops.handle_request(ctx, request, False, "黑名单用户")
            logger.info(
                "[群管] 已驳回黑名单用户 %s 申请进群 %s", event.user_id, ctx.group_id
            )
            return
        data = store.section(ctx.platform_id, ctx.group_id, "join")
        if not data["switch"]:
            return
        nickname, level = await ops.user_level(ctx, event.user_id)
        request["nickname"] = event.nickname or nickname or "未知昵称"
        approve, reason = await self.decide(
            ctx, data, event.user_id, event.comment, level
        )
        lines = [
            NOTICE_HEAD,
            f"昵称：{request['nickname']}",
            f"账号：{event.user_id}",
        ]
        if level is not None:
            lines.append(f"等级：{level}")
        if event.comment:
            lines.append(event.comment)
        if approve is None:
            await store.save_request(ctx.platform_id, event.flag, ctx.group_id, request)
            lines.append("引用本条发送「批准」或「驳回 理由」")
        else:
            verb = "批准" if approve else "驳回"
            try:
                await ops.handle_request(ctx, request, approve, reason)
                lines.append(f"自动{verb}：{reason}")
                if approve:
                    self._fails.pop(key, None)
            except OpError as exc:
                logger.warning("[群管] 自动%s失败：%s", verb, exc)
                lines.append(f"自动{verb}失败（{reason}）：{exc}")
                # 留给人工处理，否则这条申请在群里就再也处理不了
                await store.save_request(
                    ctx.platform_id, event.flag, ctx.group_id, request
                )
                lines.append("引用本条发送「批准」或「驳回 理由」")
        await self._notify(ops, ctx, data, lines)

    async def _notify(
        self, ops: BaseOps, ctx: Ctx, data: dict[str, Any], lines: list[str]
    ) -> None:
        if data["admin_audit"]:
            name = (await ops.group_info(ctx)).get("name") or "未知群"
            text = "\n".join([*lines, f"来自群：{name}（{ctx.group_id}）"])
            for uid in self.app.superusers():
                try:
                    await ops.send_private(uid, text)
                except Exception as exc:
                    logger.warning("[群管] 私聊通知管理员 %s 失败：%s", uid, exc)
            return
        if ops.has_channels:
            channel = ctx.channel_id or await ops.default_channel(ctx.group_id)
            ctx = Ctx(ctx.platform_id, ctx.group_id, channel, ctx.self_id, ctx.event)
        await ops.send(ctx, [Plain("\n".join(lines))])

    # ---------- 人工处理 ----------

    async def _find(self, call: Call) -> dict[str, Any] | None:
        gid = None if call.event.is_private_chat() else call.ctx.group_id
        rows = await self.app.store.pending_requests(call.ctx.platform_id, gid)
        if call.quote is None:
            return rows[0] if rows else None
        text = call.quote.text or "".join(
            str(getattr(seg, "text", "")) for seg in call.quote.chain
        )
        # 优先按行首匹配：昵称由申请人自己填，里面可能写着别人的「账号：」
        match = re.search(r"^账号[:：]\s*(\S+)", text, re.M) or re.search(
            r"账号[:：]\s*(\S+)", text
        )
        if not match or NOTICE_HEAD not in text:
            raise OpError("引用的不是进群申请通知")
        return next((r for r in rows if str(r["user_id"]) == match.group(1)), None)

    async def handle(self, call: Call, approve: bool, reason: str) -> str:
        request = await self._find(call)
        if request is None:
            return "没有待处理的进群申请（可能已经处理过了）"
        pid, gid, uid = (
            call.ctx.platform_id,
            str(request["group_id"]),
            str(request["user_id"]),
        )
        ctx = Ctx(pid, gid, gid, str(request.get("self_id") or call.ctx.self_id))
        who = f"{request.get('nickname') or ''}（{uid}）"
        try:
            await call.ops.handle_request(ctx, request, approve, reason)
        except OpError as exc:
            # 申请可能已在别处处理；标记掉，免得一直挡在最前面
            await self.app.store.close_request(pid, request["flag"], "failed")
            return f"处理 {who} 的申请失败：{exc}"
        status = "approved" if approve else "refused"
        await self.app.store.close_request(pid, request["flag"], status)
        if approve:
            self._fails.pop((pid, gid, uid), None)
            await self.app.store.unblock(pid, gid, uid)
            return f"已同意 {who} 进群"
        return f"已拒绝 {who} 进群" + (f"，理由：{reason}" if reason else "")

    async def cmd_approve(self, call: Call) -> str:
        return await self.handle(call, True, "")

    async def cmd_refuse(self, call: Call) -> str:
        return await self.handle(call, False, call.args)

    # ---------- 设置 ----------

    async def cmd_switch(self, call: Call) -> str:
        return await self.app.setting.switch(call, "join", "switch", "进群审核")

    async def cmd_no_match(self, call: Call) -> str:
        return await self.app.setting.switch(
            call, "join", "no_match_reject", "未命中白词自动驳回"
        )

    async def cmd_accept(self, call: Call) -> str:
        return await self.app.setting.words(call, "join", "accept_words", "进群白词")

    async def cmd_reject(self, call: Call) -> str:
        return await self.app.setting.words(call, "join", "reject_words", "进群黑词")

    async def cmd_level(self, call: Call) -> str:
        return await self.app.setting.number(
            call, "join", "min_level", "进群等级门槛", "不限制"
        )

    async def cmd_times(self, call: Call) -> str:
        return await self.app.setting.number(
            call, "join", "max_time", "进群最大尝试次数", "不限制"
        )

    async def replace_blacklist(
        self, ops: BaseOps | None, pid: str, scope: str, wanted: list[str], reason: str
    ) -> tuple[list[str], list[str]]:
        """把黑名单改成 wanted，返回 (新增, 移除)；移除时同步解除平台侧封禁。"""
        store = self.app.store
        current = list(store.blacklist(pid, scope))
        added = [u for u in wanted if u not in current]
        removed = [u for u in current if u not in wanted]
        for uid in added:
            await store.block(pid, scope, uid, reason)
        for uid in removed:
            await store.unblock(pid, scope, uid)
            if ops is not None and scope:
                try:
                    await ops.unblock(ops.stored_context(scope), uid)
                except Exception as exc:
                    logger.info("[群管] 解除平台侧封禁 %s 未成功：%s", uid, exc)
        return added, removed

    async def cmd_block(self, call: Call) -> str:
        pid, gid = call.ctx.platform_id, call.ctx.group_id
        current = list(self.app.store.blacklist(pid, gid))
        # 手机上 @ 人比抄号码方便，@ 等同于 +ID
        text = call.args + "".join(f" +{t.user_id}" for t in call.targets)
        if not text.strip():
            shown = "、".join(current[:100]) or "空"
            return f"本群进群黑名单（{len(current)}）：{shown}"
        wanted, _ = self.app.setting.edit_words(current, text)
        added, removed = await self.replace_blacklist(
            call.ops, pid, gid, wanted, "指令添加"
        )
        lines = ["本群进群黑名单"]
        if added:
            lines.append(f"新增：{'、'.join(added)}")
        if removed:
            lines.append(f"移除：{'、'.join(removed)}")
        if not added and not removed:
            lines.append("没有变化")
        return "\n".join(lines)
