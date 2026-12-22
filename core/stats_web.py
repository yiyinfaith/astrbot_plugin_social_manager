"""「数据统计」页面的接口：发言数据、分析报告、群漫画，以及模型和提示词。"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Image
from astrbot.core.provider.entities import ProviderType

from . import clock
from .platforms.base import BaseOps, Ctx, OpError, brief, read_image
from .schema import STATS_SECTIONS, ConfigError
from .services.ranking import Board
from .services.report import AIGEN, DAYS_MAX
from .stats.options import (
    CARD_THEMES,
    KEEPS,
    LABELS,
    MODULES,
    NO_PERSONA,
    OUTPUTS,
    RATIOS,
    REPEATS,
    RESOLUTIONS,
    STYLE_ORDERS,
    THEMES,
    comic_styles,
)
from .stats.periods import TITLES, Period, PeriodError, make, parse
from .stats.prompts import PROMPTS
from .stats.render import data_url
from .store import STATS_USES

if TYPE_CHECKING:
    from .app import App

Handler = Callable[[dict[str, Any]], Awaitable[Any]]
CHART_DAYS = 30
ROWS_MAX = 100
PROMPT_MAX = 20_000
# 后台任务做完后，结果最多留这么久等页面来取
JOB_KEEP = 1800
REPORT, COMIC = "report", "comic"
USE_LABELS = {
    "topics": "话题",
    "titles": "群友称号",
    "quotes": "金句",
    "quality": "聊天锐评",
    "rank_titles": "发言榜头衔",
    "comic": "漫画分镜",
}
TRIGGERS = {"auto": "定时", "command": "指令", "tool": "对话", "page": "页面"}


class StatsApi:
    """scope 把请求里的平台和群取出来；caps 是这个群能用的平台功能。"""

    def __init__(
        self,
        app: App,
        scope: Callable[[dict[str, Any]], tuple[str, str, BaseOps | None]],
        caps: Callable[[BaseOps | None, str], list[str]],
        groups: Handler,
    ) -> None:
        self.app = app
        self._scope, self._caps, self._groups = scope, caps, groups
        # (平台, 群) -> 正在做或刚做完的事情
        self._jobs: dict[tuple[str, str], dict[str, Any]] = {}

    def routes(self) -> list[tuple[str, Handler, str, str]]:
        return [
            ("stats/groups", self.groups, "POST", "每个群的发言数"),
            ("stats/group", self.group, "POST", "统计、分析和漫画的设置"),
            ("stats/delete", self.delete, "POST", "删除一个群的统计数据"),
            ("stats/speech", self.speech, "POST", "一个群的发言数据"),
            ("stats/speech/image", self.speech_image, "POST", "预览发言榜图片"),
            ("stats/speech/send", self.speech_send, "POST", "把发言榜发到群里"),
            ("stats/speech/clear", self.speech_clear, "POST", "清空发言统计"),
            ("stats/reports", self.reports, "POST", "一个群的分析报告"),
            ("stats/report", self.report, "POST", "一份报告的内容"),
            ("stats/report/image", self.report_image, "POST", "报告图片"),
            ("stats/report/send", self.report_send, "POST", "把报告发到群里"),
            ("stats/report/delete", self.report_delete, "POST", "删除一份报告"),
            ("stats/run", self.run, "POST", "开始分析或画漫画"),
            ("stats/job", self.job, "POST", "分析或漫画的进度"),
            ("stats/comic/send", self.comic_send, "POST", "把漫画发到群里"),
            ("stats/settings", self.settings, "POST", "保存模型和提示词"),
        ]

    # ---------- 公共 ----------

    def meta(self) -> dict[str, Any]:
        """页面上的选项。"""

        def same(values: Any) -> list[dict[str, str]]:
            return [{"value": x, "label": x} for x in values]

        providers = [
            {"id": pid, "model": str(getattr(item.meta(), "model", "") or "")}
            for pid, item in self.app.billing.providers().items()
            if item.meta().provider_type == ProviderType.CHAT_COMPLETION
        ]
        return {
            "sections": STATS_SECTIONS,
            "card_themes": same(CARD_THEMES),
            "periods": [{"value": k, "label": v} for k, v in TITLES.items()],
            "repeats": REPEATS,
            "modules": MODULES,
            "themes": [{"value": k, "label": v[0]} for k, v in THEMES.items()],
            "outputs": same(OUTPUTS),
            "labels": same(LABELS),
            "keeps": same(KEEPS),
            "styles": [
                {"value": k, "label": v["name"], "desc": v["description"]}
                for k, v in comic_styles().items()
            ],
            "orders": same(STYLE_ORDERS),
            "ratios": same(RATIOS),
            "resolutions": same(RESOLUTIONS),
            "days_max": DAYS_MAX,
            "no_persona": NO_PERSONA,
            "personas": [x["id"] for x in self.app.bot.personas()],
            "providers": providers,
            "uses": [{"key": k, "label": USE_LABELS[k]} for k in STATS_USES],
            "prompts": [
                {"key": key, "label": label, "builtin": text, "hint": hint}
                for key, (label, text, _, hint) in PROMPTS.items()
            ],
            "aigen": self._has_aigen(),
        }

    def _has_aigen(self) -> bool:
        star = self.app.context.get_registered_star(AIGEN)
        return star is not None and bool(getattr(star, "activated", True))

    def _group(self, body: dict[str, Any]) -> tuple[str, str]:
        pid, gid, _ = self._scope(body)
        if not gid:
            raise ConfigError("请先选择一个群")
        return pid, gid

    def _live(self, body: dict[str, Any]) -> tuple[BaseOps, Ctx]:
        pid, gid, ops = self._scope(body)
        if not gid:
            raise ConfigError("请先选择一个群")
        if ops is None:
            raise OpError("平台没有运行")
        return ops, ops.stored_context(gid)

    # ---------- 群 ----------

    async def groups(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, _ = self._scope(body)
        found = await self._groups(body)
        store = self.app.stats.store
        today = clock.now().date()
        counts = await store.overview(
            pid, today.isoformat(), (today - timedelta(1)).isoformat()
        )
        reports = await store.report_counts(pid)
        rows = {row["id"]: row for row in found["groups"]}
        for gid in counts.keys() | reports.keys():
            if gid not in rows:
                # 群已经退出，但统计数据还在
                name = self.app.store.group(pid, gid).get("name") or ""
                rows[gid] = {"id": gid, "name": name, "avatar": "", "joined": False}
        result = []
        for gid, row in rows.items():
            own = self.app.store.own_sections(pid, gid)
            empty = {"today": 0, "yesterday": 0, "total": 0, "people": 0}
            result.append(
                {
                    **{k: row.get(k) for k in ("id", "name", "avatar", "joined")},
                    "own": sorted(own & set(STATS_SECTIONS)),
                    **counts.get(gid, empty),
                    "reports": reports.get(gid, (0, 0))[0],
                    "auto": self._auto(pid, gid),
                }
            )
        result.sort(
            key=lambda x: (not x["joined"], -x["today"], -x["total"], x["name"])
        )
        return {"groups": result, "listed": found["listed"]}

    def _auto(self, pid: str, gid: str) -> list[str]:
        """这个群开了哪些定时任务。"""
        stats = self.app.store.peek(pid, gid, "stats")
        report = self.app.store.peek(pid, gid, "report")
        found = []
        if stats["enabled"] and stats["pushes"]:
            found.append("发言榜")
        if report["enabled"] and report["auto"]:
            found.append("群分析")
        return found

    async def group(self, body: dict[str, Any]) -> dict[str, Any]:
        """不写群号时是平台默认。"""
        pid, gid, ops = self._scope(body)
        store = self.app.store
        own = store.own_sections(pid, gid)
        return {
            "platform_id": pid,
            "group_id": gid,
            "sections": {
                name: {
                    "own": name in own,
                    "config": store.section(pid, gid, name),
                    "default": store.section(pid, "", name) if gid else None,
                }
                for name in STATS_SECTIONS
            },
            "caps": self._caps(ops, gid),
            # 平台有没有表情回应事件，能不能读到以前的消息
            "reactions": ops is None or type(ops).reaction is not BaseOps.reaction,
            "history": ops is None or self.app.stats.has_history(ops),
        }

    async def delete(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid = self._group(body)
        for section in STATS_SECTIONS:
            await self.app.store.drop_section(pid, gid, section)
        await self.app.stats.store.forget_group(pid, gid)
        return {"ok": True}

    # ---------- 发言数据 ----------

    @staticmethod
    def _period(body: dict[str, Any]) -> Period:
        text = str(body.get("period") or "total").strip()[:60]
        today = clock.now().date()
        if text in TITLES:
            return make(text, today)
        try:
            return parse("", text, today)[0]
        except PeriodError as exc:
            raise ConfigError(str(exc)) from None

    async def _board(self, pid: str, gid: str, body: dict[str, Any]) -> Board:
        return await self.app.stats.ranking.board(pid, gid, self._period(body))

    async def speech(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid = self._group(body)
        board = await self._board(pid, gid, body)
        today = clock.now().date()
        first = today - timedelta(CHART_DAYS - 1)
        store = self.app.stats.store
        days = await store.days(pid, gid, first.isoformat(), today.isoformat())
        total = (await store.overview(pid, today.isoformat(), "")).get(gid) or {}
        chart = []
        for i in range(CHART_DAYS):
            day = (first + timedelta(i)).isoformat()
            count, people = days.get(day, (0, 0))
            chart.append({"day": day, "count": count, "people": people})
        return {
            "chart": chart,
            "total": total.get("total", 0),
            "people": total.get("people", 0),
            "ranking": {
                "title": board.period.title,
                "from": board.period.start,
                "to": board.period.end,
                "total": board.total,
                "people": len(board.people),
                "rows": [
                    {
                        "rank": i,
                        "id": x.user_id,
                        "name": x.name,
                        "count": x.count,
                        "percent": round(board.percent(x), 1),
                        "trend": board.trends.get(x.user_id, ("", ""))[0],
                        "last_at": x.last_at,
                    }
                    for i, x in enumerate(board.people[:ROWS_MAX], 1)
                ],
            },
        }

    async def speech_image(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx = self._live(body)
        board = await self._board(ctx.platform_id, ctx.group_id, body)
        if not board.people:
            raise ConfigError("这段时间还没有发言记录")
        image, _ = await self.app.stats.ranking.picture(ops, ctx, board)
        return {"url": data_url(image, "image/jpeg")}

    async def speech_send(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx = self._live(body)
        board = await self._board(ctx.platform_id, ctx.group_id, body)
        if not board.people:
            raise ConfigError("这段时间还没有发言记录")
        stats = self.app.stats
        await stats.send(ops, ctx, await stats.ranking.reply(ops, ctx, board))
        return {"ok": True}

    async def speech_clear(self, body: dict[str, Any]) -> dict[str, Any]:
        count = await self.app.stats.store.clear_counts(*self._group(body))
        return {"count": count}

    # ---------- 分析报告 ----------

    async def _report(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid = self._group(body)
        rid = body.get("id")
        report = (
            await self.app.stats.store.report(pid, gid, rid)
            if type(rid) is int
            else None
        )
        if report is None:
            raise ConfigError("这份报告已经不存在，请刷新")
        return report

    async def reports(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid = self._group(body)
        rows = await self.app.stats.store.reports(pid, gid)
        return {
            "reports": [
                {
                    "id": x["id"],
                    "created_at": x["created_at"],
                    "days": x.get("days") or 1,
                    "trigger": TRIGGERS.get(x.get("trigger") or "", ""),
                    "messages": x["stats"]["message_count"],
                    "people": x["stats"]["participant_count"],
                    "topics": [t["topic"] for t in x["topics"]],
                    # 没有分析成功的部分
                    "errors": [f"{k}：{v}" for k, v in x.get("errors", {}).items()],
                }
                for x in rows
            ],
            "job": self._job(pid, gid),
        }

    async def report(self, body: dict[str, Any]) -> dict[str, Any]:
        report = await self._report(body)
        ctx = Ctx(report["platform_id"], report["group_id"])
        return {"text": self.app.stats.report.text(ctx, report)}

    async def report_image(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx = self._live(body)
        report = await self._report(body)
        theme = str(body.get("theme") or "")
        image = await self.app.stats.report.picture(ops, ctx, report, theme)
        return {"url": data_url(image, "image/jpeg")}

    async def report_send(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx = self._live(body)
        report = await self._report(body)
        stats, theme = self.app.stats, str(body.get("theme") or "")
        await stats.send(ops, ctx, await stats.report.reply(ops, ctx, report, theme))
        return {"ok": True}

    async def report_delete(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid = self._group(body)
        report = await self._report(body)
        await self.app.stats.store.delete_report(pid, gid, report["id"])
        return {"ok": True}

    # ---------- 后台任务 ----------

    def _job(self, pid: str, gid: str) -> dict[str, Any] | None:
        """页面发起的任务；没有时，看看有没有指令或定时发起的。"""
        for key, job in list(self._jobs.items()):
            if job["state"] != "running" and time.time() - job["at"] > JOB_KEEP:
                del self._jobs[key]
        job = self._jobs.get((pid, gid))
        if job and (job["state"] == "running" or not job["seen"]):
            return {k: job[k] for k in ("id", "kind", "state", "error", "url")}
        if busy := self.app.stats.report.busy(pid, gid):
            return {"id": 0, "kind": "", "state": "busy", "error": busy, "url": ""}
        return None

    async def run(self, body: dict[str, Any]) -> dict[str, Any]:
        """分析和画图要几分钟，放在后台做，页面定时来问进度。"""
        ops, ctx = self._live(body)
        pid, gid = ctx.platform_id, ctx.group_id
        kind, days = body.get("kind"), body.get("days") or 0
        if kind not in (REPORT, COMIC):
            raise ConfigError("未知的操作")
        if type(days) is not int or not 0 <= days <= DAYS_MAX:
            raise ConfigError(f"天数应在 1～{DAYS_MAX} 之间")
        stats = self.app.stats
        old = self._jobs.get((pid, gid))
        if busy := stats.report.busy(pid, gid):
            raise ConfigError(f"这个群{busy}，请稍候")
        if old and old["state"] == "running":
            raise ConfigError("上一次操作还没有完成，请稍候")
        if not stats.config(ctx, "report")["enabled"]:
            raise ConfigError("这个群没有开启群分析")
        if kind == COMIC:
            stats.report.aigen()
        job = self._jobs[(pid, gid)] = {
            "id": time.time_ns() // 1000,
            "kind": kind,
            "state": "running",
            "error": "",
            "url": "",
            "at": time.time(),
            "seen": False,
            "chain": [],
        }
        style = str(body.get("style") or "")[:40]
        ops.spawn(self._work(ops, ctx, job, days, style), fresh=True)
        return {"job": self._job(pid, gid)}

    async def _work(
        self, ops: BaseOps, ctx: Ctx, job: dict[str, Any], days: int, style: str
    ) -> None:
        stats = self.app.stats
        event = ctx.event = stats.background(ops, ctx)
        try:
            if job["kind"] == REPORT:
                await stats.report.analyze(ops, ctx, days, "page")
            else:
                chain = await stats.report.comic(ops, ctx, event, style)
                image = next(x for x in chain if isinstance(x, Image))
                data = await read_image(await image.convert_to_file_path())
                job["chain"] = [Image.fromBytes(data)]
                job["url"] = data_url(data, "image/png")
            job["state"] = "done"
        except Exception as exc:
            if not isinstance(exc, OpError):
                logger.warning(
                    "[社交] 群 %s 的页面任务失败", ctx.group_id, exc_info=True
                )
            job["error"] = brief(str(exc) or type(exc).__name__, 300)
            job["state"] = "failed"
        finally:
            job["at"] = time.time()
            if job["state"] == "running":
                # 平台停用等原因被取消
                job["state"], job["error"] = "failed", "操作已中断"

    async def job(self, body: dict[str, Any]) -> dict[str, Any]:
        """进度；带上 seen 表示页面已经展示过结果，不用再给。"""
        pid, gid = self._group(body)
        job = self._jobs.get((pid, gid))
        if job and job["id"] == body.get("seen") and job["state"] != "running":
            job["seen"] = True
        return {"job": self._job(pid, gid)}

    async def comic_send(self, body: dict[str, Any]) -> dict[str, Any]:
        ops, ctx = self._live(body)
        job = self._jobs.get((ctx.platform_id, ctx.group_id))
        if not job or job["id"] != body.get("id") or not job["chain"]:
            raise ConfigError("这张漫画已经不在了，请重新画一张")
        await self.app.stats.send(ops, ctx, list(job["chain"]))
        return {"ok": True}

    # ---------- 模型和提示词 ----------

    async def settings(self, body: dict[str, Any]) -> dict[str, Any]:
        values: dict[str, Any] = {}
        ranges = {
            "stats_parallel": (1, 8, "同时调用"),
            "stats_keep_days": (1, 30, "保留天数"),
        }
        for key, value in body.items():
            if key in ranges:
                low, high, label = ranges[key]
                if type(value) is not int or not low <= value <= high:
                    raise ConfigError(f"{label}应为 {low}～{high} 的整数")
                values[key] = value
            elif key == "stats_overseas":
                values[key] = bool(value)
            elif key.startswith(("stats_provider", "stats_prompt_")):
                text = str(value or "").replace("\r\n", "\n").strip()
                if len(text) > PROMPT_MAX:
                    raise ConfigError(f"提示词不能超过 {PROMPT_MAX} 个字符")
                name = key.removeprefix("stats_prompt_")
                if name in PROMPTS and text == PROMPTS[name][1].strip():
                    # 和内置的一样就不用存，以后内置的更新了能跟上
                    text = ""
                values[key] = text
        await self.app.store.save_settings(values)
        return {"settings": self.app.store.settings()}
