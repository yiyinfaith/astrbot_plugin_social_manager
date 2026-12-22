"""发言榜、个人发言数据和里程碑。"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Plain
from astrbot.api.util import SessionController, session_waiter

from .. import clock
from ..platforms.base import BaseOps, Ctx, OpError, brief, is_id
from ..stats.analysis import parse_json
from ..stats.options import BY_TIME, CARD_THEMES, FOLLOW_PERSONA
from ..stats.periods import RANK_NAME, Period, PeriodError, make, parse, previous
from ..stats.prompts import fill
from ..stats.render import RenderError
from ..stats.report_page import cards, mirror_fonts
from ..stats.store import Person
from .members import SenderFilter

if TYPE_CHECKING:
    from ..app import Call
    from .stats import StatsService

SIMPLE, LIGHT, DARK, _ = CARD_THEMES
# 样式 -> (发言榜模板, 宽度, 个人数据模板, 宽度)
_CARDS = {
    SIMPLE: ("rank_simple", 980, "member_simple", 520),
    LIGHT: ("rank_light", 648, "member_light", 520),
    DARK: ("rank_dark", 648, "member_dark", 520),
}
MILESTONE_WIDTH = 540
# 样式选「昼夜切换」时，这几个小时用深色
NIGHT = (18, 6)
CONFIRM_SECONDS = 60
TITLE_SECONDS = 120
TOOL_ROWS = 50

UP, DOWN, FLAT, NEW = "up", "down", "flat", "new"


@dataclass
class Board:
    """一个群在某段时间里的发言榜。"""

    period: Period
    people: list[Person]
    total: int
    # 用户 -> (变化的说明, 变化的方向)
    trends: dict[str, tuple[str, str]] = field(default_factory=dict)

    def rank(self, uid: str) -> int:
        """第几名，不在榜上为 0。"""
        return next((i for i, x in enumerate(self.people, 1) if x.user_id == uid), 0)

    def percent(self, person: Person) -> float:
        return person.count * 100 / self.total if self.total else 0.0


def compare(
    people: list[Person], before: list[Person], label: str
) -> dict[str, tuple[str, str]]:
    """和上一段时间比，发言数和名次的变化。"""
    if not before:
        return {}
    old = {x.user_id: (x.count, i) for i, x in enumerate(before, 1)}
    result: dict[str, tuple[str, str]] = {}
    for rank, person in enumerate(people, 1):
        count, last = old.get(person.user_id, (0, 0))
        if not count:
            result[person.user_id] = (f"相比{label}新上榜", NEW)
            continue
        change = round((person.count - count) * 100 / count)
        kind = UP if change > 0 else DOWN if change < 0 else FLAT
        text = {
            UP: f"相比{label}增长 {change}%",
            DOWN: f"相比{label}减少 {-change}%",
            FLAT: f"相比{label}持平",
        }[kind]
        if last != rank:
            text += f"，{'上升' if last > rank else '下降'} {abs(last - rank)} 名"
        result[person.user_id] = (text, kind)
    return result


def recent_trends(
    people: list[Person], days: dict[str, dict[str, int]], today: date, size: int
) -> dict[str, tuple[str, str]]:
    """总榜没有上一段时间，看最近几天前后两半的差别。"""
    half = max(1, size // 2)
    late = {(today - timedelta(i)).isoformat() for i in range(half)}
    early = {(today - timedelta(i)).isoformat() for i in range(half, half * 2)}
    result = {}
    for person in people:
        counts = days.get(person.user_id) or {}
        if not counts:
            continue
        new = sum(n for day, n in counts.items() if day in late) / half
        old = sum(n for day, n in counts.items() if day in early) / half
        margin = max(1.0, (new + old) / 2 * 0.2)
        if new - old > margin:
            result[person.user_id] = ("近期趋势：上升", UP)
        elif old - new > margin:
            result[person.user_id] = ("近期趋势：下降", DOWN)
        else:
            result[person.user_id] = ("近期趋势：平稳", FLAT)
    return result


def _day(timestamp: int) -> str:
    return clock.local(timestamp).strftime("%Y-%m-%d") if timestamp else "—"


def _color(value: Any) -> str:
    text = str(value or "").strip()
    return text if re.fullmatch(r"#[0-9a-fA-F]{6}", text) else "#7C3AED"


def clean_titles(data: Any, known: set[str]) -> dict[str, tuple[str, str]]:
    """模型给的头衔：{用户: (头衔, 颜色)}。"""
    if isinstance(data, dict):
        data = data.get("titles", data)
    if isinstance(data, list):
        data = {str(x.get("user_id")): x for x in data if isinstance(x, dict)}
    if not isinstance(data, dict):
        raise ValueError("模型返回的格式不对")
    result = {}
    for uid, item in data.items():
        row = item if isinstance(item, dict) else {"title": item}
        title = " ".join(str(row.get("title") or "").split())[:12]
        uid = str(uid).strip("[] ")
        if title and uid in known:
            result[uid] = (title, _color(row.get("color")))
    if not result:
        raise ValueError("模型没有给出可用的头衔")
    return result


class RankingService:
    def __init__(self, stats: StatsService) -> None:
        self.stats = stats
        self.app = stats.app
        self.store = stats.store
        self._naming: set[tuple[str, str]] = set()

    def handlers(self) -> dict[str, Any]:
        return {
            "rank": self.cmd_rank,
            "rank_me": self.cmd_me,
            "milestone": self.cmd_milestone,
            "rank_clear": self.cmd_clear,
        }

    # ---------- 计算 ----------

    async def board(self, pid: str, gid: str, period: Period) -> Board:
        data = self.app.store.peek(pid, gid, "stats")
        people = await self.store.ranking(pid, gid, period.start, period.end)
        ignored = set(data["ignore"])
        people = [x for x in people if x.user_id not in ignored]
        board = Board(period, people, sum(x.count for x in people))
        if not data["trend"] or not people:
            return board
        today = clock.now().date()
        if last := previous(period, today):
            before = await self.store.ranking(pid, gid, last.start, last.end)
            before = [x for x in before if x.user_id not in ignored]
            board.trends = compare(people, before, period.before)
        elif not period.start:
            size = data["trend_days"]
            start = (today - timedelta(size - 1)).isoformat()
            days = await self.store.user_days(pid, gid, start, today.isoformat())
            board.trends = recent_trends(people, days, today, size)
        return board

    async def _named(
        self, ops: BaseOps, ctx: Ctx, people: list[Person]
    ) -> dict[str, str]:
        return await self.stats.names(ops, ctx, {x.user_id: x.name for x in people})

    async def title_people(self, ops: BaseOps, ctx: Ctx, people: list[Person]) -> None:
        """每天给榜上的人起一次头衔；失败了不影响出榜。"""
        pid, gid = ctx.platform_id, ctx.group_id
        today = clock.now().strftime("%Y-%m-%d")
        if (pid, gid) in self._naming or not people:
            return
        if await self.store.titled_on(pid, gid) == today:
            return
        self._naming.add((pid, gid))
        try:
            active = await self.store.active_days(pid, gid)
            total = await self.store.ranking(pid, gid)
            counts = {x.user_id: (i, x.count) for i, x in enumerate(total, 1)}
            names = await self._named(ops, ctx, people)
            users = "\n".join(
                f"- [{x.user_id}] 昵称 {brief(names[x.user_id], 30)}：总发言 "
                f"{counts.get(x.user_id, (0, x.count))[1]} 条，总排名第 "
                f"{counts.get(x.user_id, (0, 0))[0]} 名，活跃 "
                f"{active.get(x.user_id, 0)} 天"
                for x in people
            )
            umo = self._umo(ctx)
            models = await self.stats.models(umo, FOLLOW_PERSONA, ops.name)
            prompt = fill("rank_titles", models.prompts["rank_titles"], users=users)
            async with asyncio.timeout(TITLE_SECONDS):
                reply = await models.ask("rank_titles", prompt)
            known = {x.user_id for x in people}
            titles = clean_titles(parse_json(str(reply.completion_text or "")), known)
            await self.store.save_titles(pid, gid, today, titles)
            for person in people:
                if found := titles.get(person.user_id):
                    person.title, person.color = found
        except Exception as exc:
            logger.warning(
                "[社交] 群 %s 生成头衔失败：%s", gid, brief(str(exc) or repr(exc), 200)
            )
            # 今天不再重试，免得每次看榜都等
            await self.store.save_titles(pid, gid, today, {})
        finally:
            self._naming.discard((pid, gid))

    @staticmethod
    def _umo(ctx: Ctx) -> str:
        if ctx.event is not None:
            return ctx.event.unified_msg_origin
        return f"{ctx.platform_id}:GroupMessage:{ctx.target}"

    # ---------- 画图 ----------

    @staticmethod
    def _style(name: str) -> str:
        if name == BY_TIME:
            hour = clock.now().hour
            return DARK if hour >= NIGHT[0] or hour < NIGHT[1] else LIGHT
        return name if name in _CARDS else SIMPLE

    async def _draw(self, template: str, width: int, **values: Any) -> bytes:
        overseas = self.app.store.settings()["stats_overseas"]
        page = cards().get_template(f"{template}.html").render(**values)
        return await self.stats.renderer.image(mirror_fonts(page, overseas), width)

    async def picture(
        self, ops: BaseOps, ctx: Ctx, board: Board, limit: int = 0, me: str = ""
    ) -> tuple[bytes, list[Person]]:
        """返回 (图片, 图上的人)；画不出来时抛 RenderError。"""
        data = self.stats.config(ctx, "stats")
        rows = self.rows(board, limit or data["limit"], me)
        if data["titles"]:
            await self.title_people(ops, ctx, rows)
        names = await self._named(ops, ctx, rows)
        avatars = await self.stats.avatars.load(ops, ctx, names)
        shown = []
        for person in rows:
            rank = board.rank(person.user_id)
            text, kind = board.trends.get(person.user_id, ("", ""))
            shown.append(
                {
                    "rank": rank,
                    "nickname": names[person.user_id],
                    "avatar_url": avatars[person.user_id],
                    "title": person.title if data["titles"] else "",
                    "title_color": _color(person.color),
                    "last_date": _day(person.last_at),
                    "trend_label": text,
                    "trend_type": kind,
                    "total": person.count,
                    "percentage": board.percent(person),
                    "is_current_user": person.user_id == me,
                    "is_separator": rank != len(shown) + 1,
                }
            )
        template, width, _, _ = _CARDS[self._style(data["theme"])]
        image = await self._draw(
            template,
            width,
            title=board.period.title,
            group_name=await self.stats.group_name(ops, ctx),
            group_id=ctx.group_id,
            show_group_id=is_id(ctx.group_id),
            total_messages=board.total,
            rows=shown,
            current_time=clock.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        return image, rows

    @staticmethod
    def rows(board: Board, limit: int, me: str = "") -> list[Person]:
        """榜上显示的人；自己没进前几名时接在最后。"""
        rows = board.people[:limit]
        if me and all(x.user_id != me for x in rows):
            rows = [*rows, *(x for x in board.people if x.user_id == me)]
        return rows

    async def text(
        self, ops: BaseOps, ctx: Ctx, board: Board, limit: int = 0, me: str = ""
    ) -> str:
        rows = self.rows(board, limit or self.stats.config(ctx, "stats")["limit"], me)
        names = await self._named(ops, ctx, rows)
        lines = [
            f"{board.period.title}｜{await self.stats.group_name(ops, ctx)}",
            f"总发言 {board.total} 条，共 {len(board.people)} 人",
        ]
        lines += [
            f"{board.rank(x.user_id)}. {names[x.user_id]}：{x.count} 条"
            f"（{board.percent(x):.1f}%）"
            for x in rows
        ]
        return "\n".join(lines)

    async def reply(
        self, ops: BaseOps, ctx: Ctx, board: Board, limit: int = 0, me: str = ""
    ) -> list[Any]:
        """发言榜图片；画不出来时改用文字。"""
        try:
            image, _ = await self.picture(ops, ctx, board, limit, me)
            return self.stats.picture(image)
        except RenderError as exc:
            logger.warning("[社交] 发言榜图片生成失败，改发文字：%s", exc)
        return [Plain(await self.text(ops, ctx, board, limit, me))]

    async def member(self, pid: str, gid: str, uid: str) -> dict[str, Any] | None:
        """一个人的发言数据；没有发过言时为 None。"""
        board = await self.board(pid, gid, Period("total", ""))
        rank = board.rank(uid)
        if not rank:
            return None
        today = clock.now().date()
        week, month = make("week", today).start, make("month", today).start
        yesterday = (today - timedelta(1)).isoformat()
        first = min(week, month, yesterday)
        days = await self.store.days(pid, gid, first, today.isoformat(), uid)
        active = await self.store.active_days(pid, gid)
        person = board.people[rank - 1]
        return {
            "person": person,
            "rank": rank,
            "people": len(board.people),
            "daily": days.get(today.isoformat(), (0, 0))[0],
            "yesterday": days.get(yesterday, (0, 0))[0],
            "weekly": sum(n for day, (n, _) in days.items() if day >= week),
            "monthly": sum(n for day, (n, _) in days.items() if day >= month),
            "active_days": active.get(uid, 0),
        }

    async def _milestone(
        self, ops: BaseOps, ctx: Ctx, uid: str, count: int
    ) -> tuple[bytes, str]:
        """返回 (成就卡片, 昵称)。"""
        board = await self.board(
            ctx.platform_id, ctx.group_id, Period("total", RANK_NAME)
        )
        rank = board.rank(uid)
        if not rank:
            raise OpError("还没有发言记录")
        person = board.people[rank - 1]
        name = (await self._named(ops, ctx, [person]))[uid]
        avatars = await self.stats.avatars.load(ops, ctx, {uid: name}, 240)
        behind = (len(board.people) - rank) * 100 / len(board.people)
        image = await self._draw(
            "milestone",
            MILESTONE_WIDTH,
            avatar_url=avatars[uid],
            nickname=name,
            milestone_count=count,
            rank=rank,
            percentage=f"{behind:.1f}",
            sticker_count=person.stickers,
            sticker_percentage=f"{person.stickers * 100 / person.count:.1f}",
            group_name=await self.stats.group_name(ops, ctx),
        )
        return image, name

    async def celebrate(self, ops: BaseOps, ctx: Ctx, uid: str, count: int) -> None:
        """有人达到里程碑时，在群里发成就卡片。"""
        try:
            image, name = await self._milestone(ops, ctx, uid, count)
            text = Plain(f"在本群的发言达到 {count} 条\n")
            chain = [ops.at(uid, name), text, *self.stats.picture(image)]
            await self.stats.send(ops, ctx, chain)
        except Exception as exc:
            logger.warning("[社交] 发送里程碑卡片失败：%s", exc)

    # ---------- 定时推送 ----------

    async def push(self, ops: BaseOps, gid: str, kind: str) -> None:
        pid = ops.platform_id
        if await self.app.billing.group_stopped(pid, gid):
            return
        ctx = ops.stored_context(gid)
        ctx.event = self.stats.background(ops, ctx)
        try:
            board = await self.board(pid, gid, make(kind, clock.now().date()))
            if not board.people:
                logger.info("[社交] 群 %s 没有发言，跳过定时发言榜", gid)
                return
            await self.stats.send(ops, ctx, await self.reply(ops, ctx, board))
        except Exception as exc:
            logger.warning("[社交] 群 %s 的定时发言榜没有发出：%s", gid, exc)

    # ---------- 指令 ----------

    def _enabled(self, ctx: Ctx) -> None:
        if not self.stats.config(ctx, "stats")["enabled"]:
            raise OpError("这个群没有开启发言统计")

    async def cmd_rank(self, call: Call) -> str | list[Any]:
        self._enabled(call.ctx)
        try:
            period, limit = parse(call.name, call.args, clock.now().date())
        except PeriodError as exc:
            return str(exc)
        board = await self.board(call.ctx.platform_id, call.ctx.group_id, period)
        if not board.people:
            return "这段时间还没有发言记录"
        return await self.reply(
            call.ops, call.ctx, board, min(limit, 100), me=call.sender
        )

    async def cmd_me(self, call: Call) -> str | list[Any]:
        self._enabled(call.ctx)
        ops, ctx = call.ops, call.ctx
        uid = call.targets[0].user_id if call.targets else call.sender
        data = await self.member(ctx.platform_id, ctx.group_id, uid)
        if data is None:
            return "还没有发言记录"
        person = data["person"]
        name = (await self._named(ops, ctx, [person]))[uid]
        settings = self.stats.config(ctx, "stats")
        style = self._style(settings["theme"])
        _, _, template, width = _CARDS[style]
        avatars = await self.stats.avatars.load(ops, ctx, {uid: name}, 160)
        try:
            image = await self._draw(
                template,
                width,
                is_dark=style == DARK,
                avatar_url=avatars[uid],
                nickname=name,
                user_id=uid,
                llm_title=person.title if settings["titles"] else "",
                llm_color=_color(person.color),
                rank=data["rank"],
                total=person.count,
                daily=data["daily"],
                yesterday=data["yesterday"],
                weekly=data["weekly"],
                monthly=data["monthly"],
                active_days=data["active_days"],
                last_date=_day(person.last_at),
                current_time=clock.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            return self.stats.picture(image)
        except RenderError as exc:
            logger.warning("[社交] 发言数据图片生成失败，改发文字：%s", exc)
        return (
            f"{name}\n总发言 {person.count} 条，第 {data['rank']} 名\n"
            f"今日 {data['daily']}｜昨日 {data['yesterday']}｜本周 {data['weekly']}"
            f"｜本月 {data['monthly']}\n活跃 {data['active_days']} 天，"
            f"最近发言 {_day(person.last_at)}"
        )

    async def cmd_milestone(self, call: Call) -> str | list[Any]:
        self._enabled(call.ctx)
        ctx = call.ctx
        goals = self.stats.config(ctx, "stats")["milestones"]
        if not goals:
            return "这个群没有设置里程碑"
        total = await self.store.total(ctx.platform_id, ctx.group_id, call.sender)
        reached = [x for x in goals if x <= total]
        if not reached:
            return f"再发 {goals[0] - total} 条就能达到第一个里程碑（{goals[0]} 条）"
        try:
            image, _ = await self._milestone(call.ops, ctx, call.sender, reached[-1])
        except RenderError as exc:
            logger.warning("[社交] 里程碑图片生成失败：%s", exc)
            return f"你在本群的发言已经达到 {reached[-1]} 条"
        return self.stats.picture(image)

    async def cmd_clear(self, call: Call) -> str | None:
        ctx = call.ctx
        board = await self.board(
            ctx.platform_id, ctx.group_id, Period("total", RANK_NAME)
        )
        if not board.people:
            return "这个群还没有发言记录"
        await call.event.send(
            call.event.plain_result(
                f"将清空本群 {len(board.people)} 人共 {board.total} 条发言的统计，"
                f"不能恢复。{CONFIRM_SECONDS} 秒内发送「确认清除」执行，"
                "或「取消清除」放弃"
            )
        )

        @session_waiter(timeout=CONFIRM_SECONDS)
        async def confirm(controller: SessionController, event: Any) -> None:
            text = event.message_str.strip()
            if text == "取消清除":
                await event.send(event.plain_result("已取消"))
                controller.stop()
            elif text == "确认清除":
                controller.stop()
                count = await self.store.clear_counts(ctx.platform_id, ctx.group_id)
                await event.send(event.plain_result(f"已清空，共 {count} 条"))

        try:
            await confirm(call.event, SenderFilter())
        except TimeoutError:
            return "没有收到确认，已取消"
        return None

    # ---------- 大模型工具 ----------

    async def tool_board(self, call: Call, when: str, send: bool) -> dict[str, Any]:
        self._enabled(call.ctx)
        try:
            period, limit = parse("", when, clock.now().date())
        except PeriodError as exc:
            raise OpError(str(exc)) from None
        ops, ctx = call.ops, call.ctx
        board = await self.board(ctx.platform_id, ctx.group_id, period)
        if not board.people:
            raise OpError("这段时间还没有发言记录")
        if send:
            chain = await self.reply(ops, ctx, board, limit, call.sender)
            await call.event.send(call.event.chain_result(chain))
        rows = board.people[: min(limit or 10, TOOL_ROWS)]
        names = await self._named(ops, ctx, rows)
        return {
            "title": period.title,
            "from": period.start or "开始统计以来",
            "to": period.end or "现在",
            "total_messages": board.total,
            "people": len(board.people),
            "ranking": [
                {
                    "rank": i,
                    "user_id": x.user_id,
                    "name": names[x.user_id],
                    "count": x.count,
                }
                for i, x in enumerate(rows, 1)
            ],
            **({"image_sent": True} if send else {}),
        }

    async def tool_member(self, call: Call, uid: str) -> dict[str, Any]:
        self._enabled(call.ctx)
        ctx = call.ctx
        uid = uid or call.sender
        data = await self.member(ctx.platform_id, ctx.group_id, uid)
        if data is None:
            raise OpError("这个人还没有发言记录")
        person = data.pop("person")
        names = await self._named(call.ops, ctx, [person])
        return {
            "user_id": uid,
            "name": names[uid],
            "total": person.count,
            "stickers": person.stickers,
            "last_date": _day(person.last_at),
            **data,
        }
