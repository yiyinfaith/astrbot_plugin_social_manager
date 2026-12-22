"""「群聊管理」和「私聊管理」里广播的页面接口。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .platforms.base import BaseOps, Ctx, OpError
from .schema import ConfigError, clean_image
from .services.broadcast import FRIEND, GROUP, SCOPES, Target, text_content

if TYPE_CHECKING:
    from .app import App

Handler = Callable[[dict[str, Any]], Awaitable[Any]]
TEXT_MAX = 5000
IMAGES_MAX = 9
TARGETS_MAX = 5000
# 页面上的收件人选项 -> 会话的种类；「上次」是追加
KINDS = {
    "groups": SCOPES["broadcast"],
    "friends": SCOPES["broadcast_chat"],
    "all": SCOPES["broadcast_all"],
    "picked_groups": (GROUP,),
    "picked_friends": (FRIEND,),
    "last": (),
}


class BroadcastApi:
    def __init__(
        self,
        app: App,
        scope: Callable[[dict[str, Any]], tuple[str, str, BaseOps | None]],
    ) -> None:
        self.app = app
        self._scope = scope

    def routes(self) -> list[tuple[str, Handler, str, str]]:
        return [
            ("broadcast", self.info, "POST", "广播的进度和记录"),
            ("broadcast/send", self.send, "POST", "开始广播"),
            ("broadcast/cancel", self.cancel, "POST", "取消正在进行的广播"),
            ("broadcast/recall", self.recall, "POST", "撤回一次广播"),
        ]

    def _live(self, body: dict[str, Any]) -> BaseOps:
        _, _, ops = self._scope(body)
        if ops is None:
            raise OpError("平台没有运行")
        return ops

    @staticmethod
    def _bots(ops: BaseOps | None) -> list[str]:
        """能选的机器人账号；一个平台只有一个账号时不用选。"""
        return sorted(ops.own_ids()) if ops and ops.multi_account else [""]

    async def info(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, ops = self._scope(body)
        service = self.app.broadcast
        bots = self._bots(ops)
        rows = []
        for record in await self.app.store.broadcasts(pid):
            job = service.job(pid, record["bot_id"])
            running = job is not None and job.record["id"] == record["id"]
            sent = record["sent"]
            reached = [*sent, *record["skipped"], *record["failed"]]
            rows.append(
                {
                    "id": record["id"],
                    "bot_id": record["bot_id"],
                    "text": record["text"],
                    "append": record["append"],
                    # 发给了群、私聊还是都有；刚开始还没有结果时看收件人
                    "kinds": sorted(
                        {x["kind"] for x in reached}
                        | {x.kind for x in (job.targets if job and running else ())}
                    ),
                    "created_at": record["created_at"],
                    "cancelled": record["cancelled"],
                    "sent": len(sent),
                    "recalled": sum(bool(x.get("recalled")) for x in sent),
                    # 有消息编号、还没有撤回的才能撤回
                    "recallable": sum(
                        bool(x["mid"]) and not x.get("recalled") for x in sent
                    ),
                    "skipped": self._names(record["skipped"]),
                    "failed": self._names(record["failed"]),
                    "running": running,
                    "done": job.done if job and running else 0,
                    "total": job.total if job and running else 0,
                }
            )
        return {
            "bots": bots,
            "records": rows,
            "friends": ops is None or "friends" in ops.caps,
            "recall": ops is not None and "recall" in ops.caps,
        }

    @staticmethod
    def _names(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
        return [
            {
                "id": x["id"],
                "name": x["name"],
                "kind": x["kind"],
                "reason": x.get("reason", ""),
            }
            for x in rows
        ]

    async def send(self, body: dict[str, Any]) -> dict[str, Any]:
        ops = self._live(body)
        bot_id = str(body.get("bot_id") or "")
        if bot_id not in self._bots(ops):
            raise ConfigError("请选择一个在线的机器人账号")
        to = body.get("to")
        if to not in KINDS:
            raise ConfigError("请选择发给谁")
        text = str(body.get("text") or "").strip()
        refs = body.get("images") or []
        if len(text) > TEXT_MAX:
            raise ConfigError(f"内容不能超过 {TEXT_MAX} 个字符")
        if not isinstance(refs, list) or len(refs) > IMAGES_MAX:
            raise ConfigError(f"图片最多 {IMAGES_MAX} 张")
        images = [self.app.images.component(clean_image(x)) for x in refs]
        if None in images:
            raise ConfigError("有图片文件已经不存在，请移除后重新上传")
        if not text and not images:
            raise ConfigError("请填写内容或添加图片")
        only = None
        picked = str(to).startswith("picked")
        if picked:
            (kind,), ids = KINDS[to], body.get("ids")
            if not isinstance(ids, list) or not 0 < len(ids) <= TARGETS_MAX:
                raise ConfigError(f"请选择要发送的{'群' if kind == GROUP else '人'}")
            only = {Target(kind, str(x)).key for x in ids}
        ctx = Ctx(ops.platform_id, "", "", bot_id)
        content = text_content(text, images)
        service = self.app.broadcast
        job = await service.start(
            ops,
            ctx,
            content,
            KINDS[to],
            only,
            append=to == "last",
            # 指定了收件人就是要发，不看最近有没有发过
            force=picked or body.get("skip_recent") is False,
        )
        service.launch(ops, ctx, content, job)
        return {"total": job.total}

    async def cancel(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, _ = self._scope(body)
        job = self.app.broadcast.job(pid, str(body.get("bot_id") or ""))
        if job is None:
            raise OpError("广播已经结束")
        job.stopping.set()
        return {"ok": True}

    async def recall(self, body: dict[str, Any]) -> dict[str, Any]:
        ops = self._live(body)
        records = await self.app.store.broadcasts(ops.platform_id)
        record = next((x for x in records if x["id"] == body.get("id")), None)
        if record is None:
            raise ConfigError("这次广播的记录已经不存在，请刷新")
        done, failed = await self.app.broadcast.recall(ops, record)
        return {"done": done, "failed": failed}
