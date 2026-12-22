"""群分析报告和群漫画。"""

from __future__ import annotations

import asyncio
import base64
import random
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Image, Plain

from .. import args, clock
from ..platforms.base import BaseOps, Ctx, OpError, brief, read_image
from ..stats import analysis
from ..stats.analysis import AnalysisError, Limits
from ..stats.options import (
    AUTO,
    BY_DAY,
    IMAGE,
    IN_ORDER,
    KEEP_ALBUM,
    KEEP_NONE,
    THEMES,
    TITLES,
    TOPICS,
    comic_styles,
)
from ..stats.render import RenderError
from ..stats.report_page import people, report_html, report_text
from ..stats.store import Message
from .billing import is_blocked

if TYPE_CHECKING:
    from ..app import Call
    from .stats import StatsService

DAY = 86400
DAYS_MAX = 7
# 从平台补读历史时最多读这么多条
HISTORY_MAX = 5000
# 分批分析后剩下的消息太少，就不再单独分析
REST_MIN = 20
# 画漫画时，这么久以内的报告里的话题可以直接用
FRESH_SECONDS = 12 * 3600
# 定时报告同时进行的群数
AUTO_PARALLEL = 2
AIGEN = "astrbot_plugin_aigen"
NO_AIGEN = "群漫画需要 AIGen 插件（astrbot_plugin_aigen），请先安装并启用"


class ReportService:
    def __init__(self, stats: StatsService) -> None:
        self.stats = stats
        self.app = stats.app
        self.store = stats.store
        self._busy: dict[tuple[str, str], str] = {}
        self._queue = asyncio.Semaphore(AUTO_PARALLEL)

    def handlers(self) -> dict[str, Any]:
        return {"report": self.cmd_report, "comic": self.cmd_comic}

    def busy(self, pid: str, gid: str) -> str:
        """这个群正在进行的事情；没有时为空。"""
        return self._busy.get((pid, gid), "")

    def _begin(self, ctx: Ctx, what: str) -> _Busy:
        return _Busy(self._busy, (ctx.platform_id, ctx.group_id), what)

    # ---------- 聊天记录 ----------

    async def collect(
        self, ops: BaseOps, ctx: Ctx, start: int, end: int
    ) -> list[Message]:
        """这段时间的聊天记录；本机存的不全时从平台补读。"""
        pid, gid = ctx.platform_id, ctx.group_id
        rows = await self.store.messages(pid, gid, start, end)
        since = self.store.logged_since(pid, gid)
        if since and since <= start:
            return rows
        if not self.stats.has_history(ops):
            if not since:
                # 从现在开始记录
                await self.store.add_history(pid, gid, end, [])
            if not rows:
                raise OpError(
                    "这个平台读不到以前的聊天记录。从现在开始记录，过一段时间再试"
                )
            return rows
        found = await ops.records(ctx, start, HISTORY_MAX)
        if found is None:
            if rows:
                return rows
            raise OpError("没有读到群里的历史消息，请稍后再试")
        ignored = set(self.stats.config(ctx, "stats")["ignore"])
        found = [x for x in found if x.at <= end and x.user_id not in ignored]
        await self._fill_names(ops, ctx, found)
        if self.stats.logging(ops, pid, gid):
            # 没读到头的，只从读到的最早一条算起
            whole = start if len(found) < HISTORY_MAX else found[0].at
            await self.store.add_history(pid, gid, whole, found)
            return await self.store.messages(pid, gid, start, end)
        ids = {x.message_id for x in found if x.message_id}
        same = {(x.user_id, x.at, x.text) for x in found}
        found += [
            x
            for x in rows
            if x.message_id not in ids and (x.user_id, x.at, x.text) not in same
        ]
        return sorted(found, key=lambda x: x.at)

    async def _fill_names(self, ops: BaseOps, ctx: Ctx, rows: list[Message]) -> None:
        """有的平台历史消息里只有用户 ID。"""
        lost = {x.user_id for x in rows if not x.name}
        if not lost:
            return
        known = await self.store.ranking(ctx.platform_id, ctx.group_id)
        names = {x.user_id: x.name for x in known if x.name}
        if lost - names.keys():
            try:
                names |= {m.user_id: m.name for m in await ops.members(ctx)}
            except OpError:
                pass
        for row in rows:
            row.name = row.name or names.get(row.user_id, "")

    # ---------- 分析 ----------

    @staticmethod
    def _limits(data: dict[str, Any]) -> Limits:
        return Limits(
            data["topics"], data["titles"], data["quotes"], data["max_messages"]
        )

    @staticmethod
    def _umo(ctx: Ctx) -> str:
        if ctx.event is not None:
            return ctx.event.unified_msg_origin
        return f"{ctx.platform_id}:GroupMessage:{ctx.target}"

    def _settings(self, ctx: Ctx) -> dict[str, Any]:
        data = self.stats.config(ctx, "report")
        if not data["enabled"]:
            raise OpError("这个群没有开启群分析")
        return data

    async def analyze(
        self, ops: BaseOps, ctx: Ctx, days: int = 0, trigger: str = ""
    ) -> dict[str, Any]:
        """分析并保存一份报告。"""
        data = self._settings(ctx)
        with self._begin(ctx, "正在分析"):
            return await self._analyze(ops, ctx, data, days or data["days"], trigger)

    async def _enough(
        self, ops: BaseOps, ctx: Ctx, data: dict[str, Any], days: int, end: int
    ) -> list[Message]:
        messages = await self.collect(ops, ctx, end - days * DAY, end)
        count = analysis.useful_count(messages)
        if count < data["min_messages"]:
            raise OpError(
                f"最近 {days} 天只有 {count} 条文字消息，"
                f"不到 {data['min_messages']} 条，暂不分析"
            )
        return messages

    async def _models(self, ops: BaseOps, ctx: Ctx, persona: str) -> Any:
        return await self.stats.models(self._umo(ctx), persona, ops.name)

    async def _analyze(
        self, ops: BaseOps, ctx: Ctx, data: dict[str, Any], days: int, trigger: str
    ) -> dict[str, Any]:
        pid, gid = ctx.platform_id, ctx.group_id
        end = int(time.time())
        start = end - days * DAY
        messages = await self._enough(ops, ctx, data, days, end)
        batches = rest = None
        since = start
        if data["incremental"]:
            found = await self.store.batches(pid, gid, start, end)
            batches = [x for _, x in found]
            since = found[-1][0] if found else start
            rest = [m for m in messages if m.at > since]
            if batches and analysis.useful_count(rest) < REST_MIN:
                rest = []
        models = await self._models(ops, ctx, data["persona"])
        report, fresh = await analysis.analyze(
            models, messages, tuple(data["modules"]), self._limits(data), batches, rest
        )
        if fresh is not None:
            await self.store.add_batch(pid, gid, since, end, fresh)
        lost = dict.fromkeys(report.pop("unnamed"), "")
        report["names"] |= await self.stats.names(ops, ctx, lost)
        report |= {
            "group_name": await self.stats.group_name(ops, ctx),
            "days": days,
            "trigger": trigger,
        }
        report["id"] = await self.store.add_report(pid, gid, start, end, report)
        return {**report, "start_at": start, "end_at": end, "created_at": end}

    async def batch(self, ops: BaseOps, gid: str) -> None:
        """消息攒够一批，先分析这一批。"""
        ctx = ops.stored_context(gid)
        pid = ctx.platform_id
        if self.busy(pid, gid) or await self.app.billing.group_stopped(pid, gid):
            return
        data = self.stats.config(ctx, "report")
        modules = tuple(x for x in data["modules"] if x != TITLES)
        if not modules:
            return
        ctx.event = self.stats.background(ops, ctx)
        try:
            with self._begin(ctx, "正在分析"):
                end = int(time.time())
                start = max(
                    await self.store.last_batch(pid, gid),
                    self.store.logged_since(pid, gid) - 1,
                )
                messages = await self.store.messages(pid, gid, start, end)
                if analysis.useful_count(messages) < REST_MIN:
                    return
                models = await self._models(ops, ctx, data["persona"])
                limits = self._limits(data)
                found = await analysis.analyze_batch(models, messages, modules, limits)
                await self.store.add_batch(pid, gid, start, end, found)
        except Exception as exc:
            logger.warning("[社交] 群 %s 分批分析失败：%s", gid, brief(exc, 200))

    # ---------- 出图 ----------

    async def picture(
        self, ops: BaseOps, ctx: Ctx, report: dict[str, Any], theme: str = ""
    ) -> bytes:
        data = self.stats.config(ctx, "report")
        names = people(report)
        avatars = await self.stats.avatars.load(ops, ctx, names)
        page, width = await asyncio.to_thread(
            report_html,
            report,
            avatars,
            theme if theme in THEMES else data["theme"],
            group_name=report.get("group_name") or ctx.group_id,
            label=data["label"],
            hide_names=data["hide_names"],
            overseas=self.app.store.settings()["stats_overseas"],
        )
        return await self.stats.renderer.image(page, width, "high")

    def text(self, ctx: Ctx, report: dict[str, Any]) -> str:
        data = self.stats.config(ctx, "report")
        name = report.get("group_name") or ctx.group_id
        return report_text(report, name, data["label"], data["hide_names"])

    async def reply(
        self, ops: BaseOps, ctx: Ctx, report: dict[str, Any], theme: str = ""
    ) -> list[Any]:
        """报告的消息内容；图片画不出来时改用文字。"""
        data = self.stats.config(ctx, "report")
        if data["output"] == IMAGE or theme:
            try:
                image = await self.picture(ops, ctx, report, theme)
            except RenderError as exc:
                logger.warning("[社交] 分析报告图片生成失败，改发文字：%s", exc)
            else:
                await self.keep(ops, ctx, "report", image)
                return self.stats.picture(image, data["caption"])
        head = f"{data['caption'].strip()}\n" if data["caption"].strip() else ""
        return [Plain(head + self.text(ctx, report))]

    async def keep(self, ops: BaseOps, ctx: Ctx, section: str, image: bytes) -> None:
        """按设置把图片另存到群相册或群文件；失败只记日志。"""
        data = self.stats.config(ctx, section)
        need = "album" if data["keep"] == KEEP_ALBUM else "files"
        if data["keep"] == KEEP_NONE or need not in ops.caps_for(ctx):
            return
        name = data["keep_name"].strip()
        try:
            if data["keep"] == KEEP_ALBUM:
                albums = await ops.albums(ctx)
                album = next((x for x in albums if x["name"] == name), None)
                if name and album is None:
                    raise OpError(f"没有找到相册「{name}」")
                if not albums:
                    raise OpError("这个群还没有相册")
                await ops.upload_album(ctx, album or albums[0], image)
                return
            source = f"base64://{base64.b64encode(image).decode()}"
            title = "群分析" if section == "report" else "群漫画"
            file = f"{title}_{clock.now():%Y%m%d_%H%M%S}.jpg"
            folder = await self.app.files.folder_id(ops, ctx, name) if name else ""
            await ops.upload_file(ctx, source, file, folder)
        except Exception as exc:
            logger.warning(
                "[社交] 群 %s 的图片没有存到%s：%s", ctx.group_id, data["keep"], exc
            )

    # ---------- 漫画 ----------

    def aigen(self) -> Any:
        """AIGen 插件；没有安装或没有启用时提示去安装。"""
        star = self.app.context.get_registered_star(AIGEN)
        plugin = getattr(star, "star_cls", None)
        if plugin is None or not getattr(star, "activated", True):
            raise OpError(NO_AIGEN)
        if not hasattr(plugin, "_generate"):
            raise OpError("AIGen 插件的版本太旧，请更新后再试")
        return plugin

    async def _style(self, ctx: Ctx, data: dict[str, Any], wanted: str) -> str:
        styles = comic_styles()
        if wanted:
            found = [k for k, v in styles.items() if wanted in (k, v["name"])] or [
                k for k, v in styles.items() if wanted in v["name"]
            ]
            if not found:
                names = "、".join(x["name"] for x in styles.values())
                raise OpError(f"没有画风「{brief(wanted, 20)}」。可以选：{names}")
            return found[0]
        choices = [x for x in data["styles"] if x in styles] or ["classic"]
        if data["order"] == BY_DAY:
            return choices[clock.now().toordinal() % len(choices)]
        if data["order"] == IN_ORDER:
            key = f"comic:{ctx.platform_id}:{ctx.group_id}"
            last = await self.store.meta(key)
            index = choices.index(last) + 1 if last in choices else 0
            style = choices[index % len(choices)]
            await self.store.set_meta(key, style)
            return style
        return random.choice(choices)

    async def _topics(
        self, ops: BaseOps, ctx: Ctx, data: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """漫画的素材：不久前的报告里的话题，没有就只分析话题。"""
        rows = await self.store.reports(ctx.platform_id, ctx.group_id, 1)
        if rows and rows[0]["created_at"] > time.time() - FRESH_SECONDS:
            if rows[0]["topics"]:
                return self._named_topics(rows[0])
        end = int(time.time())
        messages = await self._enough(ops, ctx, data, data["days"], end)
        models = await self._models(ops, ctx, data["persona"])
        found, _ = await analysis.analyze(
            models, messages, (TOPICS,), self._limits(data)
        )
        if not found["topics"]:
            raise OpError("最近没有可以画的话题")
        return self._named_topics(found)

    @staticmethod
    def _named_topics(report: dict[str, Any]) -> list[dict[str, Any]]:
        """绘图模型不认识用户 ID，换成昵称。"""
        names = report.get("names") or {}
        rows = []
        for topic in report["topics"]:
            detail = topic["detail"]
            for uid, name in names.items():
                detail = detail.replace(f"[{uid}]", name)
            rows.append({"topic": topic["topic"], "detail": detail})
        return rows

    async def _references(self, data: dict[str, Any]) -> list[bytes]:
        result = []
        for ref in data["images"][:4]:
            path = self.app.images.path(ref)
            try:
                if path:
                    result.append(await asyncio.to_thread(path.read_bytes))
                elif ref.startswith("http"):
                    result.append(await read_image(ref))
            except (OSError, OpError) as exc:
                logger.warning("[社交] 漫画参考图读取失败：%s", exc)
        return result

    async def comic(
        self,
        ops: BaseOps,
        ctx: Ctx,
        event: Any,
        style: str = "",
        topics: list[dict[str, Any]] | None = None,
    ) -> list[Any]:
        """画一张漫画，返回消息内容。event 决定 AIGen 的费用算谁的。"""
        plugin = self.aigen()
        report = self._settings(ctx)
        data = self.stats.config(ctx, "comic")
        style = await self._style(ctx, data, style.strip())
        with self._begin(ctx, "正在画漫画"):
            if refuse := plugin._register_user(event):
                raise OpError(str(refuse))
            topics = topics or await self._topics(ops, ctx, report)
            images = await self._references(data)
            template = comic_styles()[style]["prompt"]
            if images:
                template += (
                    "\n\n已提供主角的参考图：scene 里要写明以参考图中的角色为主角，"
                    "发型、服装和配色保持一致。"
                )
            models = await self._models(ops, ctx, data["persona"])
            prompt = await analysis.storyboard(models, template, topics)
            options = {
                key: data[name]
                for key, name in (("aspect_ratio", "ratio"), ("resolution",) * 2)
                if data[name] != AUTO
            }
            model = data["model"].strip() or str(plugin.conf.get("model") or "")
            result = await plugin._generate(
                event,
                prompt,
                "",
                model,
                images,
                show_progress=False,
                include_result_text=False,
                image_options=options,
            )
        found = [x for x in result or [] if isinstance(x, Image)]
        if not found:
            text = "".join(x.text for x in result or [] if isinstance(x, Plain))
            raise OpError(text.strip() or "AIGen 没有返回图片")
        if data["keep"] != KEEP_NONE:
            try:
                path = await found[0].convert_to_file_path()
                image = await read_image(path)
            except Exception as exc:
                logger.warning("[社交] 漫画读取失败，没有另存：%s", exc)
            else:
                await self.keep(ops, ctx, "comic", image)
        return found

    # ---------- 定时 ----------

    async def push(self, ops: BaseOps, gid: str) -> None:
        pid = ops.platform_id
        async with self._queue:
            if await self.app.billing.group_stopped(pid, gid):
                return
            ctx = ops.stored_context(gid)
            event = ctx.event = self.stats.background(ops, ctx)
            try:
                report = await self.analyze(ops, ctx, trigger="auto")
                await self.stats.send(ops, ctx, await self.reply(ops, ctx, report))
            except Exception as exc:
                logger.warning("[社交] 群 %s 的定时分析没有完成：%s", gid, exc)
                return
            if not self.stats.config(ctx, "comic")["auto"] or not report["topics"]:
                return
            try:
                topics = self._named_topics(report)
                chain = await self.comic(ops, ctx, event, topics=topics)
                await self.stats.send(ops, ctx, chain)
            except Exception as exc:
                logger.warning("[社交] 群 %s 的定时漫画没有完成：%s", gid, exc)

    # ---------- 指令 ----------

    @staticmethod
    def _blocked(exc: Exception) -> Exception:
        """没有余额之类的原因，直接告诉群友。"""
        return OpError(str(exc)) if is_blocked(exc) else exc

    async def cmd_report(self, call: Call) -> list[Any]:
        text = call.args.strip().removesuffix("天").strip()
        if text and not (text.isdecimal() and 1 <= args.number(text) <= DAYS_MAX):
            raise OpError(f"天数应在 1～{DAYS_MAX} 之间")
        data = self._settings(call.ctx)
        if busy := self.busy(call.ctx.platform_id, call.ctx.group_id):
            raise OpError(f"这个群{busy}，请稍候")
        days = args.number(text) if text else data["days"]
        await call.event.send(
            call.event.plain_result(f"正在分析最近 {days} 天的聊天，需要几分钟")
        )
        try:
            report = await self.analyze(call.ops, call.ctx, days, "command")
        except Exception as exc:
            raise self._blocked(exc) from exc
        return await self.reply(call.ops, call.ctx, report)

    async def cmd_comic(self, call: Call) -> list[Any]:
        # 先确认能画，再开始花钱
        self.aigen()
        self._settings(call.ctx)
        if busy := self.busy(call.ctx.platform_id, call.ctx.group_id):
            raise OpError(f"这个群{busy}，请稍候")
        await self._style(call.ctx, {"styles": [], "order": ""}, call.args.strip())
        await call.event.send(call.event.plain_result("正在画漫画，需要几分钟"))
        try:
            return await self.comic(call.ops, call.ctx, call.event, call.args)
        except Exception as exc:
            raise self._blocked(exc) from exc

    # ---------- 大模型工具 ----------

    async def tool_report(
        self, call: Call, days: int, fresh: bool, send: bool
    ) -> dict[str, Any]:
        """最近一份报告的内容，fresh 为真时重新分析。"""
        ctx = call.ctx
        self._settings(ctx)
        rows = (
            [] if fresh else await self.store.reports(ctx.platform_id, ctx.group_id, 1)
        )
        if rows:
            report = rows[0]
        else:
            days = min(max(days, 0), DAYS_MAX)
            report = await self.analyze(call.ops, ctx, days, "tool")
        if send:
            chain = await self.reply(call.ops, ctx, report)
            await call.event.send(call.event.chain_result(chain))
        return {
            "created_at": clock.local(report["created_at"]).strftime("%Y-%m-%d %H:%M"),
            "report": self.text(ctx, report),
            **({"sent": True} if send else {}),
        }

    async def tool_comic(self, call: Call, style: str) -> dict[str, Any]:
        chain = await self.comic(call.ops, call.ctx, call.event, style)
        await call.event.send(call.event.chain_result(chain))
        return {"image_sent": True}


class _Busy:
    """同一个群同时只做一件事。"""

    def __init__(self, table: dict, key: tuple[str, str], what: str) -> None:
        self.table, self.key, self.what = table, key, what

    def __enter__(self) -> None:
        if now := self.table.get(self.key):
            raise AnalysisError(f"这个群{now}，请稍候")
        self.table[self.key] = self.what

    def __exit__(self, *_: Any) -> None:
        self.table.pop(self.key, None)
