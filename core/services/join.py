"""进群申请审核与黑名单。"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain

from ..platforms.base import BaseOps, Ctx, GroupEvent, OpError, Unreachable, brief
from ..store import CONTACT_SCOPE

if TYPE_CHECKING:
    from ..app import App

DEDUP_SECONDS = 15
NOTICE_HEAD = "【进群申请】"
FROM_GROUP = "来自群："
# 接在通知标题后面
FILTERED = "被 QQ 拦下"
HOW_TO = "引用本条发送「同意」「拒绝」「忽略」或「拉黑」，后面可以写理由，不写也行"


class JoinService:
    def __init__(self, app: App) -> None:
        self.app = app
        # 未通过次数只防短期反复申请，重启清零即可
        self._fails: dict[tuple[str, str, str], int] = {}
        self._seen: dict[tuple[str, str, str], tuple[float, str, str]] = {}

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
            # 群里其他机器人收到的同一条，或协议端重复上报；被拒绝后马上重新申请的不算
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
                "[社交] 已拒绝黑名单用户 %s 申请进群 %s", event.user_id, ctx.group_id
            )
            return
        data = store.section(ctx.platform_id, ctx.group_id, "join")
        if not data["switch"]:
            return
        nickname, level = await ops.user_level(ctx, event.user_id)
        # 通知按行解析，昵称里不能有换行
        request["nickname"] = brief(event.nickname or nickname) or "未知昵称"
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
            lines.append(HOW_TO)
        else:
            verb = "同意" if approve else "拒绝"
            try:
                await ops.handle_request(ctx, request, approve, reason)
                lines.append(f"自动{verb}：{reason}")
                if approve:
                    self._fails.pop(key, None)
            except OpError as exc:
                logger.warning("[社交] 自动%s失败：%s", verb, exc)
                lines.append(f"自动{verb}失败（{reason}）：{exc}")
                # 留给人工处理，否则这条申请在群里就再也处理不了
                await store.save_request(
                    ctx.platform_id, event.flag, ctx.group_id, request
                )
                lines.append(HOW_TO)
        await self._notify(ops, ctx, data, lines)

    async def announce(self, ops: BaseOps, request: dict[str, Any]) -> None:
        """通知一条被平台拦下的进群申请。"""
        gid = str(request["group_id"])
        ctx = Ctx(ops.platform_id, gid, gid, str(request.get("self_id") or ""))
        lines = [
            NOTICE_HEAD + FILTERED,
            f"昵称：{request['nickname']}",
            f"账号：{request['user_id']}",
        ]
        if request["comment"]:
            lines.append(request["comment"])
        data = self.app.store.section(ctx.platform_id, gid, "join")
        await self._notify(ops, ctx, data, [*lines, HOW_TO])

    async def _notify(
        self, ops: BaseOps, ctx: Ctx, data: dict[str, Any], lines: list[str]
    ) -> None:
        if data["admin_audit"]:
            name = (await ops.group_info(ctx)).get("name") or "未知群"
            text = "\n".join([*lines, f"{FROM_GROUP}{name}（{ctx.group_id}）"])
            for uid in self.app.superusers():
                try:
                    await ops.send_private(uid, text, ctx.self_id)
                except Exception as exc:
                    logger.warning("[社交] 私聊通知管理员 %s 失败：%s", uid, exc)
            return
        if ops.has_channels:
            channel = ctx.channel_id or await ops.default_channel(ctx.group_id)
            ctx = Ctx(ctx.platform_id, ctx.group_id, channel, ctx.self_id, ctx.event)
        await ops.send(ctx, [Plain("\n".join(lines))])

    # ---------- 人工处理 ----------

    async def find(
        self, pid: str, text: str, gid: str | None, filtered: bool
    ) -> dict[str, Any] | None:
        """按引用的通知内容找到对应的申请；gid 为 None 表示不限群（私聊）。"""
        # 优先按行首匹配：昵称由申请人自己填，里面可能写着别人的「账号：」
        match = re.search(r"^账号[:：]\s*(\S+)", text, re.M) or re.search(
            r"账号[:：]\s*(\S+)", text
        )
        if not match:
            raise OpError("引用的不是申请通知")
        rows = [
            r
            for r in await self.app.store.pending_requests(pid, gid)
            if str(r["user_id"]) == match.group(1)
            and r["group_id"] != CONTACT_SCOPE
            and bool(r.get("filtered")) is filtered
        ]
        # 私聊收到的通知末尾写着群号，同一个人申请了多个群时按它区分；
        # 验证信息里可能写着一样的话，只认最后一处
        where = re.findall(rf"^{FROM_GROUP}.*（(\S+?)）\s*$", text, re.M)
        if gid is None and where:
            rows = [r for r in rows if str(r["group_id"]) == where[-1]]
        return rows[0] if rows else None

    async def handle(
        self,
        ops: BaseOps,
        request: dict[str, Any],
        approve: bool,
        reason: str,
        block: bool = False,
    ) -> str:
        pid, store = ops.platform_id, self.app.store
        gid, uid = str(request["group_id"]), str(request["user_id"])
        ctx = Ctx(pid, gid, gid, str(request.get("self_id") or ""))
        who = f"{request.get('nickname') or ''}（{uid}）"
        if block:
            # 先拉黑：申请可能已在别处处理，但「以后都拒绝」仍然有效
            await store.block(pid, gid, uid, reason or "审批时拉黑")
        try:
            await ops.handle_request(ctx, request, approve, reason)
        except Unreachable as exc:
            done = "已拉黑，但" if block else ""
            return f"{done}处理 {who} 的申请失败：{exc}，申请还留着，可以稍后再试"
        except OpError as exc:
            # 申请可能已在别处处理；标记掉，免得一直挡在最前面
            await store.close_request(pid, request["flag"], "failed")
            done = "已拉黑，但" if block else ""
            return f"{done}处理 {who} 的申请失败：{exc}"
        status = "approved" if approve else "refused"
        await store.close_request(pid, request["flag"], status)
        if approve:
            self._fails.pop((pid, gid, uid), None)
            await store.unblock(pid, gid, uid)
            return f"已同意 {who} 进群"
        verb = f"已拒绝并拉黑 {who}" if block else f"已拒绝 {who} 进群"
        return verb + (f"，理由：{reason}" if reason else "")

    # ---------- 黑名单 ----------

    async def replace_blacklist(
        self,
        ops: BaseOps | None,
        pid: str,
        scope: str,
        wanted: list[str],
        reason: str,
        before: list[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """把黑名单改成 wanted，返回 (新增, 移除)；移除时同步解除平台侧封禁。

        before 是修改前看到的名单。编辑期间可能有人被自动拉黑，只应用真正改动的部分，
        免得把刚拉黑的人放出来。
        """
        store = self.app.store
        current = list(store.blacklist(pid, scope))
        before = current if before is None else before
        added = [u for u in wanted if u not in before and u not in current]
        removed = [u for u in current if u in before and u not in wanted]
        for uid in added:
            await store.block(pid, scope, uid, reason)
        for uid in removed:
            await store.unblock(pid, scope, uid)
            if ops is not None and scope:
                try:
                    await ops.unblock(ops.stored_context(scope), uid)
                except Exception as exc:
                    logger.info("[社交] 解除平台侧封禁 %s 未成功：%s", uid, exc)
        return added, removed
