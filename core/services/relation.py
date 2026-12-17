"""群列表、好友列表、退群、加删好友、推荐名片和抽查聊天记录。"""

from __future__ import annotations

import random
import re
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from ..args import number
from ..platforms.base import BaseOps, Ctx, OpError, brief

if TYPE_CHECKING:
    from ..app import App, Call

# 列表发出后这么久之内，序号都以发出的那份为准
LIST_SECONDS = 600
# 对同一个人反复申请容易触发风控
ADD_COOLDOWN = 600
MAX_BATCH = 50
_RANGE = re.compile(r"(\d{1,6})[-~～](\d{1,6})")


class RelationService:
    def __init__(self, app: App) -> None:
        self.app = app
        # (平台, 机器人, 发送者, 种类) -> (时间, 列表)
        self._lists: dict[tuple[str, ...], tuple[float, list[dict[str, Any]]]] = {}
        self._added: dict[tuple[str, str, str], float] = {}

    def handlers(self) -> dict[str, Any]:
        return {
            "group_list": self.cmd_group_list,
            "leave": self.cmd_leave,
            "friend_list": self.cmd_friend_list,
            "friend_add": self.cmd_friend_add,
            "friend_delete": self.cmd_friend_delete,
            "share": self.cmd_share,
            "chat_log": self.cmd_chat_log,
        }

    # ---------- 列表 ----------

    async def fetch(self, ops: BaseOps, ctx: Ctx, kind: str) -> list[dict[str, Any]]:
        if kind == "friend":
            return list(await ops.friends(ctx))
        rows = await ops.own_groups(ctx)
        if rows is None:
            # 平台不提供群列表，用收到过消息的群代替
            rows = [
                {"id": gid, "name": info.get("name") or ""}
                for gid, info in self.app.store.groups(ctx.platform_id).items()
            ]
        return rows

    @staticmethod
    def _key(call: Call, kind: str) -> tuple[str, ...]:
        sender = str(call.event.get_sender_id())
        return (call.ctx.platform_id, call.ctx.self_id, sender, kind)

    async def listing(self, call: Call, kind: str) -> str:
        friend, devices = kind == "friend", []
        if friend:
            contacts = await call.ops.contacts(call.ctx)
            rows = [row for row in contacts if not row.get("device")]
            devices = [row["name"] for row in contacts if row.get("device")]
        else:
            rows = await self.fetch(call.ops, call.ctx, kind)
        now = time.monotonic()
        self._lists = {
            k: v for k, v in self._lists.items() if now - v[0] < LIST_SECONDS
        }
        self._lists[self._key(call, kind)] = (now, rows)
        if rows:
            lines = [f"共 {len(rows)} 个{'好友' if friend else '群'}"]
        else:
            lines = ["还没有好友" if friend else "还没有加入任何群"]
        for index, row in enumerate(rows, 1):
            count = row.get("member_count")
            lines.append(
                f"{index}. {brief(row.get('name') or '未命名', 30)}（{row['id']}）"
                + (f" {count} 人" if count else "")
            )
        if devices:
            lines.append(f"自己的设备：{'、'.join(devices)}")
        return "\n".join(lines)

    async def cmd_group_list(self, call: Call) -> str:
        return await self.listing(call, "group")

    async def cmd_friend_list(self, call: Call) -> str:
        return await self.listing(call, "friend")

    async def _pick(
        self, call: Call, kind: str, tokens: list[str], ids: list[str] | None = None
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """把序号、区间和 ID 换成列表里的条目，返回 (条目, 认不出的)。"""
        rows = await self.fetch(call.ops, call.ctx, kind)
        by_id = {row["id"]: row for row in rows}
        shown = self._lists.get(self._key(call, kind))
        if shown and time.monotonic() - shown[0] < LIST_SECONDS:
            numbered = shown[1]
        else:
            numbered = rows
        picked: dict[str, dict[str, Any]] = {}
        unknown: list[str] = []

        def add(uid: str, label: str) -> None:
            if uid in by_id:
                picked[uid] = by_id[uid]
            else:
                unknown.append(label)

        for uid in ids or []:
            add(uid, uid)
        for token in tokens:
            if token in by_id:
                add(token, token)
            elif match := _RANGE.fullmatch(token):
                low, high = sorted(map(int, match.groups()))
                if not 1 <= low <= len(numbered):
                    unknown.append(token)
                    continue
                for index in range(low, min(high, len(numbered)) + 1):
                    add(numbered[index - 1]["id"], str(index))
            elif token.isdecimal() and 1 <= number(token) <= len(numbered):
                add(numbered[number(token) - 1]["id"], token)
            else:
                unknown.append(token)
        if len(picked) > MAX_BATCH:
            raise OpError(f"一次最多处理 {MAX_BATCH} 个")
        return list(picked.values()), unknown

    # ---------- 退群与删好友 ----------

    @staticmethod
    def _label(row: dict[str, Any]) -> str:
        return f"{row.get('name') or '未命名'}（{row['id']}）"

    async def cmd_leave(self, call: Call) -> str | None:
        if not (tokens := call.args.split()):
            return "请填写群号，或「群列表」里的序号，可以写多个"
        rows, unknown = await self._pick(call, "group", tokens)
        here = call.ctx.group_id
        lines = [
            await self.leave(call.ops, call.ctx, row)
            for row in rows
            if row["id"] != here
        ]
        lines += [f"没有加入这个群：{x}" for x in unknown]
        current = next((row for row in rows if row["id"] == here), None)
        if current is None:
            return "\n".join(lines)
        # 当前群最后退，退完就发不出消息了
        lines.append(f"正在退出本群 {self._label(current)}")
        await call.event.send(call.event.plain_result("\n".join(lines)))
        result = await self.leave(call.ops, call.ctx, current)
        return None if result.startswith("已") else result

    async def leave(self, ops: BaseOps, ctx: Ctx, row: dict[str, Any]) -> str:
        try:
            await ops.leave(Ctx(ctx.platform_id, row["id"], row["id"], ctx.self_id))
        except OpError as exc:
            return f"退出 {self._label(row)} 失败：{exc}"
        logger.info("[社交] 已退出群 %s", row["id"])
        return f"已退出 {self._label(row)}"

    async def cmd_friend_delete(self, call: Call) -> str:
        mentioned = [t.user_id for t in call.targets]
        if not (tokens := call.args.split()) and not mentioned:
            return "请 @ 好友，或填写 QQ 号、「好友列表」里的序号，可以写多个"
        rows, unknown = await self._pick(call, "friend", tokens, mentioned)
        lines = [await self.delete_friend(call.ops, call.ctx, row) for row in rows]
        lines += [f"不是好友：{x}" for x in unknown]
        return "\n".join(lines)

    async def delete_friend(self, ops: BaseOps, ctx: Ctx, row: dict[str, Any]) -> str:
        try:
            await ops.delete_friend(ctx, row["id"])
        except OpError as exc:
            return f"删除好友 {self._label(row)} 失败：{exc}"
        self.app.chat.forget_friends(ctx.platform_id)
        logger.info("[社交] 已删除好友 %s", row["id"])
        return f"已删除好友 {self._label(row)}"

    # ---------- 大模型工具 ----------

    async def tool_leave(self, call: Call, gid: str) -> str:
        """gid 为空表示当前群。工具不接受序号，免得模型把群号写错时误退别的群。"""
        gid = gid or call.ctx.group_id
        if not gid:
            return "请填写要退出的群号"
        rows = await self.fetch(call.ops, call.ctx, "group")
        row = next((r for r in rows if r["id"] == gid), None)
        if row is None:
            return f"没有加入这个群：{gid}"
        return await self.leave(call.ops, call.ctx, row)

    async def tool_delete(self, call: Call, uid: str) -> str:
        rows = await self.fetch(call.ops, call.ctx, "friend")
        row = next((r for r in rows if r["id"] == uid), None)
        if row is None:
            return f"不是好友：{uid}"
        return await self.delete_friend(call.ops, call.ctx, row)

    async def tool_add(self, call: Call, uid: str, text: str, remark: str) -> str:
        # 模型只看得到发送者的编号，从自己的设备说「加我」会加到同号的陌生人
        if uid == str(call.event.get_sender_id()) and call.ops.from_device(call.event):
            return "对方是机器人账号自己的设备，不用加好友"
        return await self.add_friend(call, uid, text, remark)

    async def tool_share(self, call: Call, kind: str, target: str) -> str:
        if not target:
            kind, target = await self.random_target(call.ops, call.ctx)
        await self.share(call, kind, target)
        return f"已发送{'群' if kind == 'group' else '个人'}名片：{target}"

    async def tool_chat_log(
        self, call: Call, kind: str, target: str, count: int
    ) -> str:
        return await self.chat_log(call, kind, target, count) or (
            "聊天记录已转发到当前会话"
        )

    # ---------- 加好友 ----------

    async def cmd_friend_add(self, call: Call) -> str:
        tokens = call.args.split()
        if call.targets:
            uid = call.targets[0].user_id
        elif tokens:
            uid = tokens.pop(0)
        else:
            return "请填写 QQ 号或 @ 群友，后面可以写验证消息和备注"
        text = tokens[0] if tokens else ""
        return await self.add_friend(call, uid, text, " ".join(tokens[1:]))

    async def add_friend(
        self, call: Call, uid: str, text: str = "", remark: str = ""
    ) -> str:
        ops, ctx = call.ops, call.ctx
        if uid == ctx.self_id:
            return "不能加自己为好友"
        if any(row["id"] == uid for row in await ops.friends(ctx)):
            return f"{uid} 已经是好友了"
        key, now = (ctx.platform_id, ctx.self_id, uid), time.monotonic()
        self._added = {k: t for k, t in self._added.items() if now - t < ADD_COOLDOWN}
        if key in self._added:
            return "十分钟内已经向 TA 申请过了，反复申请容易被 QQ 限制"
        if not text:
            text = "你好，想加你为好友"
            if ctx.group_id and (name := (await ops.group_info(ctx)).get("name")):
                text = f"我是群「{name}」的机器人"
        accepted = await ops.add_friend(ctx, uid, brief(text, 50), brief(remark, 30))
        self._added[key] = now
        logger.info("[社交] 已向 %s 提交好友申请", uid)
        if accepted:
            return f"已向 {uid} 发送好友申请"
        return (
            f"好友申请已提交给 {uid}，但 QQ 没有返回结果，不能确定对方一定收到。"
            "对方没看到的话，可以看看好友通知里「已过滤」的申请"
        )

    # ---------- 推荐与抽查 ----------

    async def resolve(self, ops: BaseOps, ctx: Ctx, target: str) -> tuple[str, str]:
        """分辨一个号码是好友还是群：是好友就按好友，其余当成群号。"""
        try:
            if any(row["id"] == target for row in await ops.friends(ctx)):
                return "user", target
        except OpError as exc:
            logger.debug("[社交] 获取好友列表失败：%s", exc)
        return "group", target

    async def cmd_share(self, call: Call) -> None:
        targets = [("user", t.user_id) for t in call.targets]
        for token in call.args.split():
            targets.append(await self.resolve(call.ops, call.ctx, token))
        if not targets:
            targets = [await self.random_target(call.ops, call.ctx)]
        for kind, target in targets[:5]:
            await self.share(call, kind, target)

    async def random_target(self, ops: BaseOps, ctx: Ctx) -> tuple[str, str]:
        pool = [("group", row["id"]) for row in await self.fetch(ops, ctx, "group")]
        pool += [("user", row["id"]) for row in await ops.friends(ctx)]
        if not pool:
            raise OpError("还没有可以推荐的好友或群")
        return random.choice(pool)

    async def share(self, call: Call, kind: str, target: str) -> None:
        await call.ops.share(call.ctx, self._receiver(call), kind, target)

    @staticmethod
    def _receiver(call: Call) -> str:
        return "" if call.ctx.group_id else str(call.event.get_sender_id())

    async def cmd_chat_log(self, call: Call) -> str | None:
        tokens = call.args.split()
        kind, target = "", ""
        if call.targets:
            kind, target = "user", call.targets[0].user_id
        elif tokens:
            token = tokens.pop(0)
            rows, _ = await self._pick(call, "group", [token])
            if rows:
                kind, target = "group", rows[0]["id"]
            else:
                kind, target = await self.resolve(call.ops, call.ctx, token)
        if tokens and not tokens[0].isdecimal():
            return "数量应为数字，例如：抽查 123456 30"
        count = number(tokens[0]) if tokens else 0
        return await self.chat_log(call, kind, target, count)

    async def chat_log(
        self, call: Call, kind: str, target: str, count: int = 0
    ) -> str | None:
        """把聊天记录转发到当前会话；没有可转发的内容时返回说明。"""
        ops, ctx = call.ops, call.ctx
        data = self.app.store.peek(ctx.platform_id, "", "inspect")
        if not target:
            # 抽查当前群没有意义
            rows = [
                row
                for row in await self.fetch(ops, ctx, "group")
                if row["id"] != ctx.group_id
            ]
            if not rows:
                return "没有其他群可以抽查"
            kind, target = "group", random.choice(rows)["id"]
        count = min(max(count or data["count"], 1), 200)
        rows = await ops.chat_log(ctx, kind, target, count)
        if not rows:
            return f"没有拿到 {target} 的聊天记录"
        await ops.forward(ctx, self._receiver(call), rows, data["batch"])
        return None
