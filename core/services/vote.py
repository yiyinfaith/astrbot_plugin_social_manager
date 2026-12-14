"""投票禁言。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from .. import args
from ..platforms.base import OpError
from ..schema import BAN_TIME_MAX

if TYPE_CHECKING:
    from ..app import App, Call, Target


@dataclass
class Poll:
    call: Call
    target: Target
    seconds: int
    threshold: int
    votes: dict[str, bool] = field(default_factory=dict)
    timer: asyncio.Task | None = None

    def tally(self) -> tuple[int, int]:
        agree = sum(self.votes.values())
        return agree, len(self.votes) - agree


class VoteService:
    def __init__(self, app: App) -> None:
        self.app = app
        self._polls: dict[tuple[str, str], Poll] = {}

    def handlers(self) -> dict[str, Any]:
        return {
            "vote_start": self.cmd_start,
            "vote_agree": self.cmd_agree,
            "vote_against": self.cmd_against,
        }

    def close(self) -> None:
        for poll in self._polls.values():
            if poll.timer:
                poll.timer.cancel()
        self._polls.clear()

    def _finish(self, key: tuple[str, str], poll: Poll) -> bool:
        """结束一场投票；返回 False 说明它已经被别处结算了。"""
        if self._polls.get(key) is not poll:
            return False
        del self._polls[key]
        if poll.timer and poll.timer is not asyncio.current_task():
            poll.timer.cancel()
        return True

    async def _mute(self, poll: Poll) -> str:
        name = poll.target.name or poll.target.user_id
        try:
            await poll.call.ops.mute(poll.call.ctx, poll.target.user_id, poll.seconds)
        except OpError as exc:
            return f"投票通过，但禁言 {name} 失败：{exc}"
        except Exception:
            logger.exception("[群管] 执行投票禁言出错")
            return f"投票通过，但禁言 {name} 失败，详情见日志"
        return f"投票通过，已禁言 {name} {args.format_duration(poll.seconds)}"

    async def cmd_start(self, call: Call) -> str:
        if not call.targets:
            return f"用法：投票禁言 {call.command.usage}"
        key = (call.ctx.platform_id, call.ctx.group_id)
        if key in self._polls:
            return "群里已经有一场禁言投票了"
        seconds = args.find_duration(call.args)
        if seconds is None:
            if call.args:
                return f"没看懂时长「{call.args}」。写法：60、10分钟、1小时"
            seconds = self.app.moderation.random_ban_time(*key)
        if not 1 <= seconds <= BAN_TIME_MAX:
            return "禁言时长应在 1 秒到 30 天之间"
        data = self.app.store.section(*key, "vote")
        poll = Poll(call, call.targets[0], seconds, data["threshold"])
        self._polls[key] = poll
        poll.timer = asyncio.create_task(self._expire(key, poll, data["ttl"]))
        return (
            f"发起投票：禁言 {poll.target.name or poll.target.user_id} "
            f"{args.format_duration(seconds)}\n"
            f"发送「赞同禁言」或「反对禁言」表态，先到 {data['threshold']} 票生效，"
            f"{args.format_duration(data['ttl'])}后按多数结算"
        )

    async def _expire(self, key: tuple[str, str], poll: Poll, ttl: int) -> None:
        await asyncio.sleep(ttl)
        if not self._finish(key, poll):
            return
        agree, against = poll.tally()
        name = poll.target.name or poll.target.user_id
        if agree > against:
            text = f"投票结束（{agree} : {against}），" + await self._mute(poll)
        else:
            text = f"投票结束（{agree} : {against}），没有通过，{name} 安全了"
        try:
            await poll.call.event.send(poll.call.event.plain_result(text))
        except Exception:
            logger.warning("[群管] 发送投票结果失败", exc_info=True)

    async def _vote(self, call: Call, agree: bool) -> str:
        key = (call.ctx.platform_id, call.ctx.group_id)
        poll = self._polls.get(key)
        if poll is None:
            return "现在没有进行中的禁言投票"
        poll.votes[str(call.event.get_sender_id())] = agree
        yes, no = poll.tally()
        name = poll.target.name or poll.target.user_id
        if yes >= poll.threshold:
            self._finish(key, poll)
            return await self._mute(poll)
        if no >= poll.threshold:
            self._finish(key, poll)
            return f"投票没有通过，{name} 安全了"
        return f"禁言 {name}\n赞同 {yes}/{poll.threshold}\n反对 {no}/{poll.threshold}"

    async def cmd_agree(self, call: Call) -> str:
        return await self._vote(call, True)

    async def cmd_against(self, call: Call) -> str:
        return await self._vote(call, False)
