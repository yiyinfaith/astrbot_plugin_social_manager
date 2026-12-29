"""沙盒管理的总入口：创建、复用、保存、回收和重启后的接管。

原则：没有成功保存过的沙盒不会被自动删除；删除沙盒和删除文件是两件事。
"""

from __future__ import annotations

import asyncio
import shlex
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from .adapter import Adapter
from .billing import CuaBilling
from .blobs import BlobStore
from .database import Database, Sandbox, Workspace
from .options import (
    CREATING,
    FIXED_EXCLUDES,
    GIB,
    PAUSED,
    RUNNING,
    TOOLS,
    CuaDenied,
    CuaError,
    size_text,
)
from .permissions import Permissions
from .persistence import Persistence, clean_path
from .sandbox import Owned, managed, new_name
from .vault import Vault

if TYPE_CHECKING:
    from ..app import App

TICK = 15
READY_SECONDS = 30
# 沙盒没有响应时，隔几秒再试
PROBES = (0, 1, 3)
# 停用插件时最多花多久保存；AstrBot 关闭时系统只等几十秒
STOP_SECONDS = 20
HOUR = 3600
RETRY_MAX = 1800
# 版本或接口不符合时，隔多久再核对一次
CHECK_SECONDS = 300
# 管理员用过之后多久内，不因为会话没余额而回收
ADMIN_SECONDS = 1800
RESTARTING = "社交管理插件正在重启，请稍后再试"


@dataclass
class Live:
    """正在运行或已停止的沙盒，在内存里的状态。"""

    booter: Any
    item: Sandbox
    ticked: float
    inflight: int = 0
    # 上次成功保存是什么时候开始的
    saved_at: float = 0
    # 上次保存之后有没有用过
    dirty: bool = True
    failures: int = 0
    retry_at: float = 0
    admin_at: float = 0
    # 不保存就删除：已经确定不要里面的内容
    discard: bool = False
    # 正在做最后一次保存，不能再写入，否则会丢
    closing: bool = False
    # 有超出容量的文件也继续回收
    force: bool = False


class CuaService:
    def __init__(self, app: App) -> None:
        self.app = app
        root = app.data_dir / "cua"
        self.temp = root / "tmp"
        self.db = Database(root / "cua.db")
        self.vault = Vault(root / "secret.key")
        self.blobs = BlobStore(self.db, root, self.vault)
        self.store = Persistence(self.db, self.blobs, self.temp)
        self.permissions = Permissions(app, self.db)
        self.billing = CuaBilling(app, self.db, self.permissions)
        self.adapter = Adapter()
        self.live: dict[str, Live] = {}
        # 正在创建的会话
        self.booting: set[str] = set()
        # 下次创建时跳过损坏文件的会话
        self.lenient: set[str] = set()
        self.opened = False
        # 没有启用的原因
        self.problem = ""
        self._loop_task: asyncio.Task | None = None
        self.jobs: dict[str, asyncio.Task] = {}
        self._wake = asyncio.Event()
        self._hourly = 0.0
        self._migrate_at = 0.0
        self._check_at = 0.0
        self._sweep_at = 0.0
        self._settled = False
        # 重启后接不上的沙盒：会话 -> (什么时候再试, 失败次数)
        self._retries: dict[str, tuple[float, int]] = {}

    # ---------- 开关 ----------

    @property
    def active(self) -> bool:
        return self.adapter.installed

    @property
    def settings(self) -> dict[str, Any]:
        return self.app.store.settings()

    async def start(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.temp, True)
        await self.db.open()
        await self.blobs.open()
        self.opened = True
        await self.switch()
        self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._loop_task:
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
            self._loop_task = None
        if self.opened:
            await self._release()
            self.opened = False
            await self.blobs.close()
            await self.db.close()

    async def switch(self) -> None:
        """按全局开关启用；停用要先保存，由后台循环完成。"""
        self.blobs.budget = int(self.settings["cua_budget_gib"] * GIB)
        if not self.settings["cua_enabled"]:
            self.problem, self._check_at = "", 0
            return
        if self.active or time.monotonic() < self._check_at:
            return
        self._check_at = time.monotonic() + CHECK_SECONDS
        try:
            # 第一次导入 CUA SDK 要一两秒，不占着事件循环
            await asyncio.to_thread(self.adapter.check)
        except CuaError as exc:
            if self.problem != str(exc):
                logger.warning("[社交] 沙盒管理没有启用：%s", exc)
            self.problem = str(exc)
            return
        self.problem = ""
        self.adapter.install(self._make)
        logger.info("[社交] 沙盒管理已启用：%s", self.adapter.versions)

    def poke(self) -> None:
        """设置改过了，后台马上看一遍，不用等到下一次。"""
        self._check_at = 0
        self._wake.set()

    async def refresh(self) -> None:
        """全局设置保存后调用：马上启用；停用要先保存文件，交给后台。"""
        if self.opened:
            self._check_at = 0
            await self.switch()
            self.poke()

    def migrate_soon(self) -> None:
        self._migrate_at = 0
        self._wake.set()

    async def note(self, kind: str, text: str, level: str = "info") -> None:
        await self._event(kind, text, None, level)

    async def _release(self) -> None:
        """停用：尽量保存，然后把还在运行的沙盒还给 AstrBot，由它按空闲时间回收。"""
        if not self.active:
            return
        self.adapter.uninstall()
        jobs = [*self.jobs.values()]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self.jobs.clear()
        lives = list(self.live.values())

        async def save(live: Live) -> None:
            if live.item.state == RUNNING:
                await self._save(live)

        saves = [asyncio.create_task(save(x)) for x in lives]
        if saves:
            _, late = await asyncio.wait(saves, timeout=STOP_SECONDS)
            for task in late:
                task.cancel()
            await asyncio.gather(*saves, return_exceptions=True)
        for live in lives:
            await self._account_time(live, time.time())
            try:
                self._hand_back(live)
            except Exception:
                logger.exception("[社交] 归还沙盒失败")
        self.live.clear()

    def _hand_back(self, live: Live) -> None:
        booters, umo, mine = self.adapter.booters(), live.item.umo, live.booter
        if booters.get(umo) is not mine:
            return
        plain = self.adapter.cua.CuaBooter(
            image=mine.image,
            os_type=mine.os_type,
            ttl=mine.ttl,
            telemetry_enabled=mine.telemetry_enabled,
            local=mine.local,
            api_key=mine.api_key,
        )
        plain._runtime = mine._runtime
        # 重新启用时靠它认出来
        plain.social_name = live.item.name
        booters[umo] = plain
        timeout = self.adapter.host._get_cua_idle_timeout(self._config(umo))
        timeout = timeout or self.settings["cua_idle_minutes"] * 60
        self.adapter.host._schedule_cua_idle_cleanup(umo, timeout)

    # ---------- 创建 ----------

    def _config(self, umo: str) -> dict[str, Any]:
        return self.app.context.get_config(umo=umo) or {}

    def _make(self, sandbox_cfg: dict[str, Any], umo: str) -> Any:
        cua = self.adapter.cua
        options = cua.build_cua_booter_kwargs(sandbox_cfg)
        return managed(cua.CuaBooter)(self, umo, **options)

    def create_options(self, booter: Any) -> dict[str, Any]:
        """创建沙盒时额外传给 CUA 的参数。"""
        settings, options = self.settings, {"name": booter.sandbox_name}
        if settings["cua_cpu"]:
            options["cpu"] = settings["cua_cpu"]
        if settings["cua_memory_mb"]:
            options["memory_mb"] = settings["cua_memory_mb"]
        return options

    def _check(self, umo: str) -> bool:
        event = self.app.billing.current_event()
        return self.permissions.check(umo, event, self.billing.charged())

    def workspace(self, umo: str) -> Workspace:
        """会话的工作区；还没有时按服务端查到的账户新建，不相信外面传来的。"""
        if found := self.db.workspaces.get(umo):
            return found
        pid, scope = self.permissions.account_of(umo)
        now = int(time.time())
        return Workspace(umo, pid, scope, created_at=now, active_at=now)

    async def boot(self, booter: Any, session_id: str) -> None:
        """宿主要创建沙盒时调用，已经拿着这个会话的锁。"""
        umo = booter.umo
        if not self.active:
            raise CuaError(RESTARTING)
        admin = self._check(umo)
        if (booter.os_type or "linux").lower() != "linux":
            raise CuaError("沙盒管理只支持 Linux 沙盒，请修改 CUA 的系统类型")
        self.booting.add(umo)
        try:
            if item := self.db.sandboxes.get(umo):
                if await self._attach(booter, item):
                    self._register(booter, item, admin)
                    return
            await self._create(booter, session_id, admin)
        finally:
            self.booting.discard(umo)

    async def _create(self, booter: Any, session_id: str, admin: bool) -> None:
        umo, now = booter.umo, int(time.time())
        space = self.workspace(umo)
        booter.sandbox_name = new_name()
        item = Sandbox(booter.sandbox_name, umo, CREATING, now, active_at=now)
        # 先记下名字：创建到一半退出时，重启后能找到并删掉
        await self.db.save_sandbox(item)
        lenient = umo in self.lenient
        self.lenient.discard(umo)
        try:
            await booter.boot_official(session_id)
            self._own(booter)
            await self._wait_ready(booter)
            lost = await self.store.restore(space, booter.channel, skip_broken=lenient)
        except Exception as exc:
            if isinstance(exc, CuaError):
                text = f"沙盒创建失败：{exc}"
            else:
                text = f"沙盒创建失败：{str(exc)[:200] or type(exc).__name__}"
            await self._event("create", text, space, "error")
            raise CuaError(text) from exc
        if not self.active:
            raise CuaError(RESTARTING)
        item.state, item.ready = RUNNING, True
        space.active_at = now
        await self.db.save_sandbox(item)
        await self.db.save_workspace(space)
        live = self._register(booter, item, admin)
        # 刚恢复完，和保存的一致
        live.saved_at, live.dirty = time.time(), False
        await self.billing.created(item)
        text = "创建了沙盒"
        if space.files:
            text += f"，恢复了 {space.files} 个文件（{size_text(space.logical)}）"
        await self._event("create", text, space)
        if lost:
            shown = "、".join(lost[:5])
            await self._event(
                "restore", f"跳过 {len(lost)} 个损坏的文件：{shown}", space, "error"
            )

    def _own(self, booter: Any) -> None:
        """沙盒从此只由插件删除。"""
        runtime = booter._runtime
        if not isinstance(runtime.sandbox_cm, Owned):
            name = booter.sandbox_name
            runtime.sandbox_cm = Owned(self, name, runtime.sandbox)

    async def _wait_ready(self, booter: Any) -> None:
        end = time.monotonic() + READY_SECONDS
        while not await booter.probe():
            if time.monotonic() > end:
                raise CuaError("沙盒启动后没有响应")
            await asyncio.sleep(0.3)

    def _register(self, booter: Any, item: Sandbox, admin: bool) -> Live:
        now = time.time()
        live = Live(booter, item, now, admin_at=now if admin else 0)
        self.live[item.umo] = live
        return live

    async def _attach(self, booter: Any, item: Sandbox) -> bool:
        """接上以前创建的沙盒；已经没了时返回 False，连不上时抛出异常。"""
        try:
            status = await self.adapter.status(item.name)
        except Exception as exc:
            raise CuaError(f"查不到沙盒的状态：{exc}") from exc
        if status and not item.ready:
            # 没创建完，里面没有用户的内容
            await self.adapter.delete(item.name)
            status = ""
        if not status:
            await self._lost(item)
            return False
        try:
            if status == "running" and item.state != PAUSED:
                sandbox = await self.adapter.connect(item.name)
            else:
                sandbox = await self.adapter.resume(item.name)
            owned = Owned(self, item.name, sandbox)
            booter._runtime = self.adapter.runtime(sandbox, owned, booter.os_type)
            await self._wait_ready(booter)
        except Exception as exc:
            booter._runtime = None
            if self.adapter.missing(exc, item.name):
                await self._lost(item)
                return False
            raise CuaError(
                "上次的沙盒暂时连不上，里面可能有没保存的文件，已经保留；"
                "机器人管理员可以在插件页面里「重建」，从上次保存的文件重新开始"
            ) from exc
        booter.sandbox_name = item.name
        if item.state != RUNNING:
            item.state = RUNNING
            await self.db.save_sandbox(item)
        return True

    async def _lost(self, item: Sandbox) -> None:
        """沙盒已经不在了（被手动删除、服务器重装等）。"""
        space = self.workspace(item.umo)
        try:
            # 清掉 SDK 里留下的记录
            await self.adapter.delete(item.name)
        except Exception as exc:
            logger.debug("[社交] 清理沙盒 %s 的记录失败：%s", item.name, exc)
        await self.db.drop_sandbox(item)
        await self._forget_unsaved(item.umo)
        if item.ready and item.active_at >= space.saved_at:
            when = "没有保存过" if not space.saved_at else "上次保存之后的改动已丢失"
            await self._event("lost", f"沙盒在插件之外被删除，{when}", space, "error")

    # ---------- 使用 ----------

    def _live(self, booter: Any) -> Live:
        live = self.live.get(booter.umo)
        if live is None or live.booter is not booter or live.discard:
            raise CuaError("沙盒已经回收，请重试")
        if live.closing:
            raise CuaError("沙盒正在保存并回收，请稍后重试")
        return live

    async def available(self, booter: Any) -> bool:
        """宿主每次操作前调用：检查权限，并确认沙盒还活着。"""
        live = self.live.get(booter.umo)
        if live is None or live.booter is not booter:
            return False
        admin = self._check(booter.umo)
        live.item.active_at = int(time.time())
        if admin:
            live.admin_at = time.time()
        if live.item.state == PAUSED:
            if not await self._resume(live):
                return False
        for delay in PROBES:
            await asyncio.sleep(delay)
            if await booter.probe():
                return True
        status = await self.adapter.status(live.item.name)
        if not status:
            live.discard = True
            await self._lost(live.item)
            return False
        if status not in ("running", "unknown"):
            # 容器在插件之外停了（Docker 重启等），内容还在
            return await self._resume(live)
        # 返回 False 会让宿主马上换一个新的，没保存的内容就没了
        raise CuaError(
            "沙盒没有响应，里面可能有没保存的文件，已经保留；"
            "请稍后重试，或由机器人管理员在插件页面里「重建」"
        )

    @asynccontextmanager
    async def operation(self, booter: Any, writes: bool = False) -> AsyncIterator[None]:
        live = self._live(booter)
        admin = self._check(booter.umo)
        space = self.workspace(booter.umo)
        if writes and space.over:
            quota = self.permissions.rules(booter.umo).quota
            raise CuaDenied(
                f"沙盒里的文件有 {size_text(space.seen)}，超出容量"
                f" {size_text(quota)}，请先用命令删除不需要的文件"
            )
        live.inflight += 1
        live.dirty = True
        try:
            yield
        finally:
            live.inflight -= 1
            live.item.active_at = int(time.time())
            live.dirty = True
            if admin:
                live.admin_at = time.time()

    def remark(self, booter: Any, result: Any) -> Any:
        """超出容量时在命令结果里告诉大模型，不然它不知道文件没有保存。"""
        space = self.workspace(booter.umo)
        if not space.over or not isinstance(result, dict) or "stderr" not in result:
            return result
        note = (
            f"[沙盒] 主目录的文件超出容量，有 {space.skipped_count} 个没有保存，"
            "沙盒回收后会丢失，请删除不需要的文件"
        )
        text = str(result["stderr"] or "")
        return {**result, "stderr": f"{text}\n{note}" if text else note}

    async def traffic(self, umo: str, uploaded: int = 0, downloaded: int = 0) -> None:
        await self.billing.traffic(umo, uploaded, downloaded)

    async def _resume(self, live: Live) -> bool:
        """恢复运行；沙盒已经不在了时返回 False。"""
        item, old = live.item, live.booter._runtime
        try:
            sandbox = await self.adapter.resume(item.name)
            live.booter._runtime = self.adapter.runtime(
                sandbox, Owned(self, item.name, sandbox), live.booter.os_type
            )
            if old is not None:
                await self.adapter.disconnect(old.sandbox)
            await self._wait_ready(live.booter)
        except Exception as exc:
            if self.adapter.missing(exc, item.name):
                live.discard = True
                await self._lost(item)
                return False
            raise CuaError(f"沙盒恢复运行失败：{str(exc)[:200]}") from exc
        item.state, live.ticked = RUNNING, time.time()
        await self.db.save_sandbox(item)
        await self._event("start", "沙盒恢复运行", self.workspace(item.umo))
        return True

    # ---------- 保存 ----------

    async def _save(self, live: Live, final: bool = False) -> None:
        item, started = live.item, time.time()
        space = self.workspace(item.umo)
        rules = self.permissions.rules(item.umo)
        touched = item.active_at
        exclude = [*FIXED_EXCLUDES, *self.settings["cua_exclude"]]
        try:
            result = await self.store.save(
                space, live.booter.channel, exclude, rules.quota, final
            )
        except Exception as exc:
            if not isinstance(exc, CuaError):
                logger.exception("[社交] 保存沙盒文件出错")
            if await self._gone(live):
                raise CuaError("沙盒在插件之外被删除") from exc
            text = str(exc)[:200] or type(exc).__name__
            live.failures += 1
            live.retry_at = time.time() + min(60 * 2**live.failures, RETRY_MAX)
            if text != space.error:
                await self._event("save", f"保存失败：{text}", space, "error")
            space.error, space.error_at = text, int(time.time())
            await self.db.save_workspace(space)
            raise CuaError(f"保存失败，沙盒会保留并继续重试：{text}") from exc
        live.saved_at, live.failures, live.retry_at = started, 0, 0
        live.dirty = bool(live.inflight or item.active_at != touched)
        if not result.over:
            item.held_at = 0
        if result.changed:
            text = f"保存了 {result.changed} 处改动，共 {space.files} 个文件"
            text += f"，{size_text(space.logical)}"
            await self._event("save", text, space)
        if result.over and not item.held_at:
            item.held_at = int(started)
            await self.db.save_sandbox(item)
            await self._event(
                "quota",
                f"文件超出容量 {size_text(rules.quota)}，"
                f"{space.skipped_count} 个没有保存",
                space,
                "warning",
            )

    async def _gone(self, live: Live) -> bool:
        """保存失败时看看沙盒是不是已经不在了；查不到时当作还在。"""
        umo, booters = live.item.umo, self.adapter.booters()
        try:
            if await self.adapter.status(live.item.name):
                return False
        except Exception:
            return False
        live.discard = True
        if self.live.get(umo) is live:
            del self.live[umo]
        if booters.get(umo) is live.booter:
            booters.pop(umo, None)
        await self._lost(live.item)
        return True

    # ---------- 回收 ----------

    async def shutdown(self, booter: Any) -> None:
        """宿主或插件要关掉沙盒：保存成功后才删除，失败时抛出异常并保留。"""
        live = self.live.get(booter.umo)
        if live is None or live.booter is not booter:
            await self._abandon(booter)
            return
        live.closing = True
        try:
            if not live.discard:
                if live.item.state == RUNNING:
                    await self._save(live, final=True)
                if self.workspace(booter.umo).over and not live.force:
                    raise CuaError("有文件超出容量没有保存，沙盒已保留")
        except BaseException:
            live.closing = False
            raise
        await self._destroy(live)

    async def _abandon(self, booter: Any) -> None:
        """没有创建完的沙盒，里面没有用户的内容。"""
        item = self.db.sandboxes.get(booter.umo)
        if not booter.sandbox_name or not item or item.name != booter.sandbox_name:
            return
        if item.ready:
            return
        await booter.shutdown_official()
        await self.adapter.delete(item.name)
        if self.opened:
            await self.db.drop_sandbox(item)

    async def _destroy(self, live: Live) -> None:
        item, umo = live.item, live.item.umo
        await self._account_time(live, time.time())
        # 从这里开始里面的内容不再需要；删到一半失败时由后台继续删
        item.ready, item.state = False, CREATING
        await self.db.save_sandbox(item)
        if self.live.get(umo) is live:
            del self.live[umo]
        await live.booter.shutdown_official()
        await self.adapter.delete(item.name)
        await self.db.drop_sandbox(item)
        await self._forget_unsaved(umo)

    async def _forget_unsaved(self, umo: str) -> None:
        """沙盒没了，里面没保存的文件也就没了，不再算超出容量。"""
        space = self.db.workspaces.get(umo)
        if space and (space.over or space.skipped_count):
            space.over, space.skipped, space.skipped_count = False, [], 0
            space.seen = space.logical
            await self.db.save_workspace(space)

    async def recycle(
        self,
        umo: str,
        reason: str,
        discard: bool = False,
        force: bool = False,
        used: int | None = None,
    ) -> None:
        """回收一个沙盒；正在执行操作时不动它。

        used 是决定回收时的最后使用时间，等到锁以后又被用过的就不回收了。
        """
        async with self.adapter.lock(umo):
            live = self.live.get(umo)
            if live is None or used not in (None, live.item.active_at):
                return
            if live.inflight and not discard:
                raise CuaError("沙盒正在执行操作，请稍后再试")
            live.discard, live.force = live.discard or discard, force
            booters, booter = self.adapter.booters(), live.booter
            try:
                await booter.shutdown()
            finally:
                # 保存失败时还留着；删到一半失败的由后台继续删
                if umo not in self.live and booters.get(umo) is booter:
                    self.adapter.host._clear_cua_idle_state(umo)
                    booters.pop(umo, None)
            await self._event("recycle", f"回收了沙盒：{reason}", self.workspace(umo))

    async def _drop_unattached(self, umo: str) -> None:
        """删掉有记录但没有接上的沙盒。"""
        async with self.adapter.lock(umo):
            item = self.db.sandboxes.get(umo)
            if item and umo not in self.live:
                await self.adapter.delete(item.name)
                await self.db.drop_sandbox(item)
                await self._forget_unsaved(umo)

    async def _pause(self, live: Live) -> None:
        await self._save(live)
        await self._account_time(live, time.time())
        await self.adapter.suspend(live.item.name)
        live.item.state = PAUSED
        await self.db.save_sandbox(live.item)
        await self._event("stop", "停止了沙盒", self.workspace(live.item.umo))

    # ---------- 官方的 /sandbox 指令 ----------

    def workspace_status(self, umo: str) -> dict[str, Any]:
        space, item = self.db.workspaces.get(umo), self.db.sandboxes.get(umo)
        result: dict[str, Any] = {}
        if item:
            result["sandbox_id"] = item.name
        if space and space.files:
            size = size_text(space.logical)
            result["workspace_id"] = f"{space.files} 个文件，{size}"
        return result

    async def reset_workspace(self, umo: str) -> str | None:
        """「/sandbox reset」：删除已保存的文件；随后宿主会关掉沙盒。"""
        if live := self.live.get(umo):
            live.discard = True
        space = self.db.workspaces.get(umo)
        if space is None or not space.files:
            return None
        text = self.workspace_status(umo)["workspace_id"]
        await self.store.clear(space)
        await self._event("clear", f"用指令清空了工作区：{text}", space, "warning")
        return text

    # ---------- 后台 ----------

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("[社交] 沙盒后台任务出错")
            try:
                await asyncio.wait_for(self._wake.wait(), TICK)
            except TimeoutError:
                pass
            self._wake.clear()

    async def tick(self) -> None:
        await self.switch()
        if not self.settings["cua_enabled"]:
            await self._release()
            await self._sweep()
        if not self.active:
            return
        if not self._settled:
            await self.billing.settle()
            self._settled = True
        now = time.time()
        await self._adopt(now)
        for live in list(self.live.values()):
            await self._account_time(live, now)
            umo = live.item.umo
            if umo not in self.jobs and (job := self._due(live, now)):
                self._spawn(umo, job)
        for space in list(self.db.workspaces.values()):
            await self.billing.stored(space, int(now))
        if now - self._hourly >= HOUR and "*" not in self.jobs:
            self._hourly = now
            self._spawn("*", self._maintain())
        elif now >= self._migrate_at and "*" not in self.jobs:
            self._spawn("*", self._migrate())

    async def _sweep(self) -> None:
        """停用后：还给 AstrBot 的沙盒不再使用时删掉，避免一直占着内存。"""
        if not self.db.sandboxes or time.monotonic() < self._sweep_at:
            return
        self._sweep_at = time.monotonic() + CHECK_SECONDS
        try:
            await asyncio.to_thread(self.adapter.check)
        except CuaError:
            return
        for umo, item in list(self.db.sandboxes.items()):
            if umo in self.adapter.booters():
                continue
            space = self.workspace(umo)
            if item.ready and space.error and await self.adapter.status(item.name):
                # 停用时没能保存，等重新启用后处理
                continue
            await self.adapter.delete(item.name)
            await self.db.drop_sandbox(item)

    def _spawn(self, key: str, job: Any) -> None:
        async def run() -> None:
            try:
                await job
            except CuaError as exc:
                logger.warning("[社交] 沙盒后台操作没有完成：%s", exc)
            except Exception:
                logger.exception("[社交] 沙盒后台操作出错")
            finally:
                self.jobs.pop(key, None)

        self.jobs[key] = asyncio.create_task(run())

    async def _account_time(self, live: Live, now: float) -> None:
        """累计运行时间；停止、以及空闲后因为没保存完而保留的时间不算。"""
        passed, live.ticked = now - live.ticked, now
        if live.item.state != RUNNING or not live.item.ready:
            return
        if live.inflight:
            live.item.active_at = int(now)
        if (
            now - live.item.active_at
            > self.settings["cua_idle_minutes"] * 60 + TICK * 2
        ):
            return
        live.item.seconds += min(max(passed, 0), TICK * 4)
        await self.db.save_sandbox(live.item)
        await self.billing.ran(live.item)
        space = self.workspace(live.item.umo)
        space.active_at = max(space.active_at, live.item.active_at)

    def _due(self, live: Live, now: float) -> Any:
        """这个沙盒现在该做什么；没有时为空。"""
        settings, item = self.settings, live.item
        if live.inflight == 0 and now >= live.retry_at:
            account = self.permissions.account_of(item.umo)
            if not self.permissions.rules(item.umo, account).enabled:
                return self._auto_recycle(live, "已关闭这个会话的沙盒")
            unpaid = account[0] in self.app.ops and self.permissions.unpaid(
                account, self.billing.charged()
            )
            if unpaid and now - live.admin_at > ADMIN_SECONDS:
                return self._auto_recycle(live, "会话余额不足或已到期")
            if now - item.active_at >= settings["cua_idle_minutes"] * 60:
                return self._auto_recycle(live, "空闲超时")
        if item.state == RUNNING and now >= live.retry_at:
            if now - live.saved_at >= settings["cua_sync_minutes"] * 60:
                return self._save(live)
        return None

    async def _auto_recycle(self, live: Live, reason: str) -> None:
        """自动回收：有超出容量的文件时先保留一段时间，让用户有机会清理或调大容量。"""
        hours, item = self.settings["cua_hold_hours"], live.item
        used = item.active_at
        try:
            await self.recycle(item.umo, reason, used=used)
        except CuaError:
            if live.failures or not self.workspace(item.umo).over:
                raise
            held = time.time() - item.held_at
            if hours and held >= hours * HOUR:
                text = f"{reason}，超出容量的文件没有保存"
                await self.recycle(item.umo, text, force=True, used=used)
            else:
                live.retry_at = time.time() + RETRY_MAX

    async def _adopt(self, now: float) -> None:
        """接上重启前留下的沙盒，以及启用时已经在用的官方沙盒。"""
        for umo, booter in list(self.adapter.booters().items()):
            if umo in self.live or umo in self.jobs or umo in self.booting:
                continue
            if self.adapter.is_cua(booter) and getattr(booter, "_runtime", None):
                self._spawn(umo, self._take_over(umo))
        for umo, item in list(self.db.sandboxes.items()):
            if umo in self.live or umo in self.jobs or umo in self.booting:
                continue
            if umo in self.adapter.booters():
                continue
            if now < self._retries.get(umo, (0, 0))[0]:
                continue
            self._spawn(umo, self._reconnect(item))

    async def _take_over(self, umo: str) -> None:
        async with self.adapter.lock(umo):
            old = self.adapter.booters().get(umo)
            if old is None or umo in self.live or not self.adapter.is_cua(old):
                return
            if old._runtime is None or (old.os_type or "linux").lower() != "linux":
                return
            name = str(getattr(old._runtime.sandbox, "name", "") or "")
            item, space = self.db.sandboxes.get(umo), self.workspace(umo)
            if not name:
                return
            booter = self._make(
                self._config(umo).get("provider_settings", {}).get("sandbox", {}), umo
            )
            booter._runtime, booter.sandbox_name = old._runtime, name
            self._own(booter)
            if item is None or item.name != name:
                if item:
                    await self.adapter.delete(item.name)
                    await self.db.drop_sandbox(item)
                # 启用之前就在用的：把以前保存的文件补进去，已有的不覆盖
                await self.store.restore(space, booter.channel, keep=True)
                now = int(time.time())
                item = Sandbox(name, umo, RUNNING, now, ready=True, active_at=now)
                await self.db.save_sandbox(item)
                await self.db.save_workspace(space)
                await self._event("create", "接管了正在使用的沙盒", space)
            self.adapter.host._clear_cua_idle_state(umo)
            self._register(booter, item, False)
            self.adapter.booters()[umo] = booter

    async def _reconnect(self, item: Sandbox) -> None:
        umo = item.umo
        async with self.adapter.lock(umo):
            if umo in self.live or self.db.sandboxes.get(umo) is not item:
                return
            sandbox_cfg = self._config(umo).get("provider_settings", {}).get("sandbox")
            booter = self._make(sandbox_cfg or {}, umo)
            if item.state == PAUSED and await self.adapter.status(item.name):
                # 保持停止，用到时再恢复运行
                live = self._register(booter, item, False)
                live.dirty = False
                booter.sandbox_name = item.name
                self.adapter.booters()[umo] = booter
                return
            try:
                attached = await self._attach(booter, item)
            except CuaError:
                count = self._retries.get(umo, (0, 0))[1] + 1
                wait = min(60 * 2**count, RETRY_MAX)
                self._retries[umo] = (time.time() + wait, count)
                raise
            self._retries.pop(umo, None)
            if attached:
                self._register(booter, item, False)
                self.adapter.booters()[umo] = booter

    def _clean_temp(self) -> None:
        """清理没有放进工作区的上传、没有下载完的文件。"""
        if not self.temp.is_dir():
            return
        for path in self.temp.iterdir():
            old = time.time() - path.stat().st_mtime > HOUR
            if old and path.name.startswith(("upload-", "download-")):
                path.unlink(missing_ok=True)

    async def _maintain(self) -> None:
        """清理到期的文件和没有引用的内容。"""
        now = time.time()
        await asyncio.to_thread(self._clean_temp)
        for space in list(self.db.workspaces.values()):
            umo = space.umo
            if umo in self.live or umo in self.db.sandboxes or umo in self.booting:
                continue
            rules = self.permissions.rules(umo, space.account)
            if rules.forever or now - space.active_at < rules.keep_seconds:
                continue
            async with self.adapter.lock(umo):
                if umo in self.live or umo in self.db.sandboxes:
                    continue
                if space.files:
                    days = rules.keep_seconds // 86400
                    text = f"{days} 天没有使用，删除了 {space.files} 个文件"
                    await self.store.clear(space)
                    await self._event("expire", text, space, "warning")
                if umo not in self.db.overrides:
                    await self.db.drop_workspace(umo)
        while await self.blobs.collect():
            pass

    async def _migrate(self) -> None:
        """换过存储位置后，把旧位置的内容慢慢搬过来。"""
        self._migrate_at = time.time() + 600
        if await self.blobs.migrate():
            self._migrate_at = 0

    async def _event(
        self, kind: str, text: str, space: Workspace | None, level: str = "info"
    ) -> None:
        if level != "info":
            where = space.umo if space else "全部"
            logger.warning("[社交] 沙盒（%s）：%s", where, text)
        if self.opened:
            umo, account = (space.umo, space.account) if space else ("", ("", ""))
            await self.db.event(kind, text, umo, account, level)

    # ---------- 工具 ----------

    def hides_tools(self, umo: str) -> bool:
        """这个会话不能用沙盒，不用把工具给大模型。"""
        if not self.active:
            return False
        if self.config_problem(umo):
            return False
        return not self.permissions.rules(umo).enabled

    def filter_tools(self, umo: str, tools: Any) -> None:
        if self.hides_tools(umo):
            for name in TOOLS:
                tools.remove_tool(name)

    # ---------- 页面上的操作 ----------

    def _need_active(self) -> None:
        if not self.active:
            raise CuaError(self.problem or "沙盒管理没有开启，请先在全局设置里开启")

    def config_problem(self, umo: str) -> str:
        """这个会话的 AstrBot 配置能不能用 CUA 沙盒，不能时说明原因。"""
        config = self._config(umo).get("provider_settings", {})
        if config.get("computer_use_runtime") != "sandbox":
            return "这个会话的 AstrBot 配置没有使用沙盒，请先在 AstrBot 的配置里开启"
        if config.get("sandbox", {}).get("booter") != "cua":
            return "这个会话的 AstrBot 配置用的不是 CUA 沙盒"
        return ""

    async def start_sandbox(self, umo: str) -> None:
        """按官方的流程创建或启动。"""
        self._need_active()
        if problem := self.config_problem(umo):
            raise CuaError(problem)
        self.permissions.check(umo, None, self.billing.charged())
        try:
            await self.adapter.host.get_booter(self.app.context, umo)
        except CuaError:
            raise
        except Exception as exc:
            raise CuaError(f"启动失败：{str(exc)[:200] or type(exc).__name__}") from exc

    async def act(self, umo: str, action: str) -> str:
        """页面上对一个会话的操作；umo 必须已经由服务端核对过。"""
        self._need_active()
        if umo in self.jobs:
            raise CuaError("后台正在处理这个沙盒，请稍后再试")
        live = self.live.get(umo)
        if action == "start":
            if live and live.item.state == RUNNING:
                raise CuaError("沙盒已经在运行")
            await self.start_sandbox(umo)
            return "已启动"
        if action == "restore" and live is None:
            self.lenient.add(umo)
            await self.start_sandbox(umo)
            return "已恢复"
        if action in ("rebuild", "clear", "delete"):
            return await self._reset(umo, action)
        if live is None:
            raise CuaError("沙盒没有运行")
        if action == "recycle":
            await self.recycle(umo, "管理员操作")
            return "已保存并回收"
        if action == "force":
            await self.recycle(umo, "管理员操作，超出容量的文件没有保存", force=True)
            return "已回收"
        if action == "restart":
            await self.recycle(umo, "管理员重启")
            await self.start_sandbox(umo)
            return "已重启"
        async with self.adapter.lock(umo):
            if self.live.get(umo) is not live:
                raise CuaError("沙盒已经回收，请刷新")
            if live.item.state != RUNNING:
                raise CuaError("沙盒已停止，请先启动")
            if action == "stop":
                if live.inflight:
                    raise CuaError("沙盒正在执行操作，请稍后再试")
                await self._pause(live)
                return "已停止"
            if action == "save":
                await self._save(live)
                return "已保存"
            if action == "restore":
                lost = await self.store.restore(
                    self.workspace(umo), live.booter.channel, skip_broken=True
                )
                live.dirty = True
                return f"已恢复，跳过 {len(lost)} 个损坏的文件" if lost else "已恢复"
        raise CuaError("未知的操作")

    async def _reset(self, umo: str, action: str) -> str:
        """丢弃沙盒；重建时从上次保存的文件开始，另外两种连文件一起删。"""
        await self.recycle(umo, "管理员操作，没有保存", discard=True)
        await self._drop_unattached(umo)
        if action == "rebuild":
            await self.start_sandbox(umo)
            return "已重建"
        if space := self.db.workspaces.get(umo):
            text = f"删除了 {space.files} 个文件（{size_text(space.logical)}）"
            await self.store.clear(space)
            await self._event("clear", text, space, "warning")
            if action == "delete":
                await self.db.drop_workspace(umo)
        return "已清空" if action == "clear" else "已删除"

    async def forget(self, account: tuple[str, str]) -> None:
        """删除一个群或私聊的全部沙盒数据。"""
        if not self.opened:
            return
        for umo in list(self.db.overrides):
            if self.permissions.account_of(umo) == account:
                await self.db.save_override(umo, None)
        for umo in [x.umo for x in self.db.workspaces.values() if x.account == account]:
            if self.active:
                await self._reset(umo, "delete")
            else:
                await self.store.clear(self.db.workspaces[umo])
                await self.db.drop_workspace(umo)

    async def upload(self, umo: str, path: str, source: Path) -> None:
        """放一个文件进工作区；沙盒在运行时直接写进沙盒并保存。"""
        path = clean_path(path)
        if not path:
            raise CuaError("文件名无效")
        self._need_active()
        size = source.stat().st_size
        space, rules = self.workspace(umo), self.permissions.rules(umo)
        async with self.adapter.lock(umo):
            live = self.live.get(umo)
            if live is None:
                if umo in self.db.sandboxes:
                    raise CuaError("沙盒还没有连上，请稍后再试")
                await self.store.add(space, path, source, rules.quota)
            else:
                if live.item.state != RUNNING:
                    raise CuaError("沙盒已停止，请先启动")
                if max(space.seen, space.logical) + size > rules.quota:
                    raise CuaError(f"放不下，容量是 {size_text(rules.quota)}")
                channel = live.booter.channel
                home = (await channel.run('printf %s "$HOME"', 15)).strip()
                full = f"{home}/{path}"
                folder = shlex.quote(full.rpartition("/")[0])
                await channel.run(f"mkdir -p -- {folder}", 15)
                await channel.put(source, full)
                live.dirty = True
                await self._save(live)
            space.active_at = int(time.time())
            await self.db.save_workspace(space)
        await self.traffic(umo, uploaded=size)
        await self._event("upload", f"上传了 {path}（{size_text(size)}）", space)

    async def download(self, umo: str, path: str, target: Path) -> str:
        """取一个已保存的文件，返回文件名。"""
        row = await self.store.export(umo, clean_path(path), target)
        await self.traffic(umo, downloaded=row.size)
        return row.path.rpartition("/")[2]
