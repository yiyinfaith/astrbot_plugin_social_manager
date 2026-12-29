"""沙盒的页面接口：会话的状态和操作、文件、存储位置、记录和账单。

页面传来的会话号、账户和路径都不可信：会话必须是插件自己记录过的，属于哪个账户由服务端
查，容器号只在服务端使用。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.web import error_response, file_response, json_response, request

from . import clock
from .billing_web import BillingApi, whole
from .cua.blobs import LOCAL
from .cua.options import GIB, KINDS, STATES, CuaError, size_text
from .cua.persistence import clean_path
from .cua.storage.providers import ADDRESSING, PROVIDERS
from .cua.storage.s3 import S3Backend, merge
from .ledger import PAGE, Account
from .pricing import money, units
from .schema import ConfigError
from .store import CHAT_PREFIX, SETTING_DEFAULTS, SETTING_RANGES, chat_scope

if TYPE_CHECKING:
    from .app import App
    from .platforms.base import BaseOps

Handler = Callable[[dict[str, Any]], Awaitable[Any]]
SESSIONS_MAX = 200
FILES_MAX = 1000
# 选好文件后多久没有放进工作区就作废
UPLOAD_SECONDS = 600
ACTIONS = {
    "start",
    "stop",
    "restart",
    "recycle",
    "force",
    "rebuild",
    "save",
    "restore",
    "clear",
    "delete",
}


def clean_settings(body: dict[str, Any]) -> dict[str, Any]:
    """全局设置里沙盒的部分；没有传来的不改。"""
    result = {}
    for key, default in SETTING_DEFAULTS.items():
        if not key.startswith("cua_") or key not in body:
            continue
        value = body[key]
        if isinstance(default, bool):
            value = value is True
        elif isinstance(default, list):
            if not isinstance(value, list) or len(value) > 200:
                raise ConfigError("保存排除项应为列表，最多 200 项")
            value = list(dict.fromkeys(str(x).strip()[:200] for x in value))
            value = [x for x in value if x]
        else:
            low, high = SETTING_RANGES[key]
            good = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not good or not low <= value <= high:
                raise ConfigError(f"沙盒设置里有数值不在 {low:g}～{high:g} 之间")
            if isinstance(default, int):
                value = int(value)
        result[key] = value
    return result


class CuaApi:
    def __init__(
        self,
        app: App,
        scope: Callable[[dict[str, Any]], tuple[str, str, BaseOps | None]],
        billing: BillingApi,
    ) -> None:
        self.app = app
        self._scope = scope
        self._billing = billing
        # 已经收到、还没有放进工作区的文件
        self._uploads: dict[str, tuple[Path, float]] = {}

    def routes(self) -> list[tuple[str, Handler, str, str]]:
        return [
            ("cua", self.overview, "POST", "沙盒的总体情况"),
            ("cua/sessions", self.sessions, "POST", "一个群、私聊或全部会话的沙盒"),
            ("cua/action", self.action, "POST", "启动、停止、回收等操作"),
            ("cua/open", self.open, "POST", "打开沙盒的桌面或命令行"),
            ("cua/screen", self.screen, "POST", "沙盒桌面现在的画面"),
            ("cua/input", self.input, "POST", "在沙盒桌面上点击和打字"),
            ("cua/run", self.run, "POST", "在沙盒里执行命令"),
            ("cua/override", self.override, "POST", "单独设置一个会话"),
            ("cua/files", self.files, "POST", "已保存的文件"),
            ("cua/put", self.put, "POST", "把上传的文件放进工作区"),
            ("cua/storage", self.storage, "POST", "存储位置"),
            ("cua/storage/save", self.save_storage, "POST", "修改存储位置"),
            ("cua/storage/test", self.test_storage, "POST", "测试存储桶"),
            ("cua/events", self.events, "POST", "沙盒的运行记录"),
            ("cua/bills", self.bills, "POST", "沙盒的收费记录"),
            ("cua/refund", self.refund, "POST", "退款"),
        ]

    @property
    def cua(self) -> Any:
        service = self.app.cua
        if not service.opened:
            raise ConfigError("沙盒管理没有启动成功，详情见日志")
        return service

    # ---------- 核对会话 ----------

    def _account(self, body: dict[str, Any]) -> Account | None:
        """页面正在看的群或私聊；没有选时为空。"""
        if not body.get("platform_id"):
            return None
        pid, gid, _ = self._scope(body)
        uid = str(body.get("chat_id") or "")
        if len(uid) > 128 or uid.startswith("*"):
            raise ConfigError("账号无效")
        if not gid and not uid:
            raise ConfigError("请先选择一个群或私聊")
        return pid, gid or chat_scope(uid)

    @staticmethod
    def _default_umo(account: Account) -> str:
        pid, scope = account
        if scope.startswith(CHAT_PREFIX):
            return f"{pid}:FriendMessage:{scope.removeprefix(CHAT_PREFIX)}"
        return f"{pid}:GroupMessage:{scope}"

    def _umos(self, account: Account | None) -> list[str]:
        """属于一个账户的会话，都是服务端见过的。"""
        db = self.cua.db
        found = {*db.workspaces, *db.sandboxes, *db.overrides}
        if account is None:
            return sorted(found)
        account_of = self.cua.permissions.account_of
        found = {x for x in found if account_of(x) == account}
        found |= set(self.app.ledger.sessions_of(account))
        # 还没有人说过话的群，也可以先放文件
        return sorted(found or {self._default_umo(account)})

    def _umo(self, body: dict[str, Any]) -> str:
        umo = str(body.get("umo") or "")
        if umo not in self._umos(self._account(body)):
            raise ConfigError("会话不存在，请刷新页面")
        return umo

    # ---------- 会话 ----------

    async def _session(self, umo: str, month: str) -> dict[str, Any]:
        cua = self.cua
        account = cua.permissions.account_of(umo)
        rules = cua.permissions.rules(umo, account)
        space, item = cua.db.workspaces.get(umo), cua.db.sandboxes.get(umo)
        live = cua.live.get(umo)
        spent = await self.app.ledger.spent("umo", umo, month)
        sid = umo.split(":", 2)[-1]
        whole_group = sid == account[1].removeprefix(CHAT_PREFIX)
        state = item.state if item else ""
        if umo in cua.booting:
            state = "creating"
        return {
            "umo": umo,
            "who": self._billing.who(*account),
            # 开了会话隔离的群，每个成员一个会话
            "part": "" if whole_group else sid,
            "state": state,
            "state_label": STATES.get(state, "没有运行"),
            # 有记录但没有接上的，不能保存，只能重试或重建
            "attached": live is not None,
            "desktop": cua.console.desktop(umo),
            "busy": umo in cua.jobs or umo in cua.booting,
            "created_at": item.created_at if item else 0,
            "active_at": max(
                item.active_at if item else 0, space.active_at if space else 0
            ),
            "saved_at": space.saved_at if space else 0,
            "files": space.files if space else 0,
            "logical": space.logical if space else 0,
            "physical": space.physical if space else 0,
            "seen": space.seen if space else 0,
            "over": space.over if space else False,
            "skipped": space.skipped[:20] if space else [],
            "skipped_count": space.skipped_count if space else 0,
            "error": space.error if space else "",
            "error_at": space.error_at if space else 0,
            "expires_at": 0
            if rules.forever or not space or item
            else space.active_at + rules.keep_seconds,
            "enabled": rules.enabled,
            "quota": rules.quota,
            "keep_days": rules.keep_seconds // 86400,
            "forever": rules.forever,
            "override": {
                k: v for k, v in cua.db.overrides.get(umo, {}).items() if k in rules.own
            },
            "spent": money(sum(cost for _, cost in spent.values())),
        }

    async def sessions(self, body: dict[str, Any]) -> dict[str, Any]:
        cua, account = self.cua, self._account(body)
        umos = self._umos(account)
        month = clock.now().strftime("%Y-%m-01")

        def order(umo: str) -> tuple[bool, float]:
            space = cua.db.workspaces.get(umo)
            return umo not in cua.db.sandboxes, -(space.active_at if space else 0)

        umos.sort(key=order)
        rows = [await self._session(x, month) for x in umos[:SESSIONS_MAX]]
        result = {
            "active": cua.active,
            "problem": self._problem(),
            "sessions": rows,
            "total": len(umos),
            "charged": cua.billing.charged(),
        }
        if account:
            result["wallet"] = self._billing.wallet(account)
            result["mode"] = self.app.billing.config(account)["mode"]
            if cua.active:
                result["problem"] = cua.config_problem(umos[0])
        return result

    def _problem(self) -> str:
        if self.cua.active:
            return ""
        if not self.cua.settings["cua_enabled"]:
            return "沙盒管理没有开启，可以在「全局设置」里开启"
        return self.cua.problem or "正在启用，请稍后刷新"

    async def action(self, body: dict[str, Any]) -> dict[str, Any]:
        umo, action = self._umo(body), str(body.get("action") or "")
        if action not in ACTIONS:
            raise ConfigError("未知的操作")
        message = await self.cua.act(umo, action)
        month = clock.now().strftime("%Y-%m-01")
        return {"message": message, "session": await self._session(umo, month)}

    # ---------- 直接操作 ----------

    async def open(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self.cua.console.open(self._umo(body))

    async def screen(self, body: dict[str, Any]) -> dict[str, Any]:
        seen = str(body.get("seen") or "")
        return await self.cua.console.screen(self._umo(body), seen)

    async def input(self, body: dict[str, Any]) -> dict[str, Any]:
        umo, seen = self._umo(body), str(body.get("seen") or "")
        return await self.cua.console.input(umo, body.get("actions"), seen)

    async def run(self, body: dict[str, Any]) -> dict[str, Any]:
        umo, cwd = self._umo(body), body.get("cwd")
        return await self.cua.console.run(umo, body.get("command"), cwd)

    async def override(self, body: dict[str, Any]) -> dict[str, Any]:
        umo = self._umo(body)
        values = self.cua.permissions.clean_override(body.get("override"))
        await self.cua.db.save_override(umo, values)
        self.cua.poke()
        month = clock.now().strftime("%Y-%m-01")
        return {"session": await self._session(umo, month)}

    # ---------- 文件 ----------

    @staticmethod
    def _folder(body: dict[str, Any]) -> str:
        value = body.get("folder") or ""
        if value and not clean_path(value):
            raise ConfigError("文件夹无效")
        return value

    async def files(self, body: dict[str, Any]) -> dict[str, Any]:
        umo = self._umo(body)
        folder = self._folder(body)
        rows = await self.cua.store.listing(umo, folder)
        return {"folder": folder, "files": rows[:FILES_MAX], "total": len(rows)}

    def _expire(self) -> None:
        now = time.monotonic()
        for token, (path, at) in list(self._uploads.items()):
            if now - at > UPLOAD_SECONDS:
                del self._uploads[token]
                path.unlink(missing_ok=True)

    async def upload(self) -> Any:
        """先收下文件；放到哪个会话由 put 指定（页面的上传接口只能传一个文件）。"""
        temp = None
        try:
            self._expire()
            found = (await request.files()).get("file")
            if found is None:
                return error_response("没有收到文件")
            token = uuid.uuid4().hex
            folder = self.cua.temp
            await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
            temp = folder / f"upload-{token}"
            await found.save(temp)
            size = temp.stat().st_size
            if size > self.cua.blobs.budget:
                return error_response("文件超过了总容量上限")
            self._uploads[token], temp = (temp, time.monotonic()), None
            return json_response({"token": token, "size": size})
        except (ConfigError, CuaError) as exc:
            return error_response(str(exc))
        except Exception as exc:
            logger.exception("[社交] 上传文件出错")
            return error_response(f"上传失败（{type(exc).__name__}），详情见日志")
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    async def put(self, body: dict[str, Any]) -> dict[str, Any]:
        found = self._uploads.pop(str(body.get("token") or ""), None)
        if found is None:
            raise ConfigError("上传已经失效，请重新选择文件")
        path = found[0]
        try:
            umo = self._umo(body)
            folder = self._folder(body)
            name = str(body.get("name") or "").strip()
            if not name or "/" in name or "\\" in name:
                raise ConfigError("文件名无效")
            target = f"{folder}/{name}" if folder else name
            await self.cua.upload(umo, target, path)
        finally:
            path.unlink(missing_ok=True)
        month = clock.now().strftime("%Y-%m-01")
        return {"session": await self._session(umo, month)}

    async def download(self) -> Any:
        """下载一个已保存的文件。"""
        target = None
        try:
            query = {k: str(v) for k, v in request.query.items()}
            umo = self._umo(query)
            folder = self.cua.temp
            await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
            target = folder / f"download-{uuid.uuid4().hex}"
            name = await self.cua.download(umo, query.get("path", ""), target)
            response = file_response(
                target, filename=name, content_type="application/octet-stream"
            )
            path, target = target, None

            async def clean() -> None:
                await asyncio.to_thread(path.unlink, True)

            # 发送完就删；没有发送成功的由后台每小时清理
            response.background = clean
            return response
        except (ConfigError, CuaError) as exc:
            return error_response(str(exc))
        except Exception as exc:
            logger.exception("[社交] 下载文件出错")
            return error_response(f"下载失败（{type(exc).__name__}），详情见日志")
        finally:
            if target is not None:
                target.unlink(missing_ok=True)

    # ---------- 总体情况和存储 ----------

    async def overview(self, _body: dict[str, Any]) -> dict[str, Any]:
        cua, now = self.cua, clock.now()
        states = [x.state for x in cua.db.sandboxes.values()]
        spaces = cua.db.workspaces.values()
        week = int(time.time()) - 7 * 86400
        counts = await cua.db.rows(
            "SELECT kind, SUM(level != 'info'), COUNT(*) FROM events"
            " WHERE at >= ? GROUP BY kind",
            (week,),
        )
        return {
            "active": cua.active,
            "problem": self._problem(),
            # 配置里用到、但版本不支持的几种沙盒
            "notes": list(cua.adapter.problems.values()) if cua.active else [],
            "versions": cua.adapter.versions,
            "running": states.count("running"),
            "paused": states.count("paused"),
            "spaces": sum(1 for x in spaces if x.files),
            "files": sum(x.files for x in spaces),
            "logical": sum(x.logical for x in spaces),
            "physical": cua.blobs.physical,
            "budget": cua.blobs.budget,
            "week": {
                "created": sum(n for k, _, n in counts if k == "create"),
                "recycled": sum(n for k, _, n in counts if k == "recycle"),
                "errors": sum(bad or 0 for _, bad, _ in counts),
            },
            "spent": money(await self.app.ledger.spent_since(now.strftime("%Y-%m-01"))),
            "sessions": len(self._umos(None)),
        }

    async def storage(self, _body: dict[str, Any]) -> dict[str, Any]:
        cua = self.cua
        now = cua.blobs.settings()
        return {
            "bucket": now.public() if now else None,
            "places": await cua.blobs.places(),
            "budget": cua.blobs.budget,
            "physical": cua.blobs.physical,
            "providers": [{"key": k, **asdict(v)} for k, v in PROVIDERS.items()],
            "addressing": ADDRESSING,
        }

    async def test_storage(self, body: dict[str, Any]) -> dict[str, Any]:
        """依次试每个步骤，不改变正在用的设置。"""
        backend = S3Backend(merge(self.cua.blobs.settings(), body))
        try:
            steps = await asyncio.wait_for(backend.test(), 120)
            used = None
            if all(x["ok"] for x in steps):
                count, size, complete = await backend.usage()
                more = "" if complete else "以上"
                used = f"这个目录里有 {count} 个文件，共 {size_text(size)}{more}"
        finally:
            await backend.close()
        failed = "；".join(f"{x['label']}：{x['error']}" for x in steps if not x["ok"])
        text = f"测试存储桶 {backend.settings.label}："
        await self.cua.note(
            "bucket", text + (failed or "正常"), "error" if failed else "info"
        )
        return {"steps": steps, "used": used}

    async def save_storage(self, body: dict[str, Any]) -> dict[str, Any]:
        cua, fresh = self.cua, None
        if body.get("provider") != LOCAL:
            fresh = merge(cua.blobs.settings(), body)
            backend = S3Backend(fresh)
            try:
                steps = await asyncio.wait_for(backend.test(), 120)
            finally:
                await backend.close()
            # 分段上传平时用不到（分块只有 4 MiB），不行也可以保存
            bad = [x for x in steps if not x["ok"] and x["label"] != "分段上传"]
            if bad:
                raise ConfigError(f"没有保存，{bad[0]['label']}失败：{bad[0]['error']}")
        await cua.blobs.use(fresh)
        cua.migrate_soon()
        label = fresh.label if fresh else "本地"
        await cua.note("bucket", f"存储位置改为{label}，已有的文件会在后台搬过去")
        return await self.storage({})

    # ---------- 记录和账单 ----------

    @staticmethod
    def _page(body: dict[str, Any]) -> int:
        return whole(body.get("page") or 1, 1, 10**6, "页码")

    async def events(self, body: dict[str, Any]) -> dict[str, Any]:
        rows, total = await self.cua.db.events(
            self._account(body), bool(body.get("errors")), self._page(body)
        )
        return {
            "rows": [
                {
                    "time": x["at"],
                    "level": x["level"],
                    "text": x["text"],
                    "umo": x["umo"],
                    "who": self._billing.who(x["platform_id"], x["scope"])
                    if x["scope"]
                    else None,
                }
                for x in rows
            ],
            "total": total,
            "page_size": PAGE,
        }

    async def bills(self, body: dict[str, Any]) -> dict[str, Any]:
        query = str(body.get("query") or "").strip()[:100]
        rows, total = await self.app.ledger.items(
            self._account(body), query, self._page(body)
        )
        await self._billing.load_names({x["platform_id"] for x in rows})
        return {
            "rows": [
                {
                    **self._billing.who(x["platform_id"], x["scope"]),
                    "key": x["key"],
                    "day": x["day"],
                    "umo": x["umo"],
                    "kind": KINDS.get(x["kind"], x["kind"]),
                    "units": self._units(x["kind"], x["units"]),
                    "amount": money(x["amount"]),
                    "refunded": money(x["refunded"]),
                    "left": money(x["amount"] - x["refunded"]),
                    "time": x["updated_at"],
                }
                for x in rows
            ],
            "total": total,
            "page_size": PAGE,
        }

    @staticmethod
    def _units(kind: str, count: int) -> str:
        if kind == "run":
            return f"{count / 60:g} 分钟"
        if kind == "create":
            return f"{count} 次"
        if kind == "store":
            return f"{count * 1024**2 / GIB / 1440:.4g} GiB·天"
        return size_text(count * 1024**2)

    async def refund(self, body: dict[str, Any]) -> dict[str, Any]:
        note = " ".join(str(body.get("note") or "").split())[:50]
        amount = units(body.get("amount"))
        wallet = await self.app.ledger.refund(str(body.get("key") or ""), amount, note)
        return {"balance": money(wallet.balance)}
