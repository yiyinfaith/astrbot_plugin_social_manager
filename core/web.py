"""插件页面的接口。"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

from .billing_web import BillingApi
from .broadcast_web import BroadcastApi
from .commands import COMMANDS
from .cua.options import CuaError
from .cua_web import CuaApi, clean_settings
from .platforms import CAPS, LABELS, capability_table
from .platforms.base import BaseOps, Ctx, GroupEvent, OpError, brief
from .qzone_web import QzoneApi
from .schema import (
    ACCOUNT_SECTIONS,
    BILLING_MODES,
    CHAT_COMMANDS,
    CHAT_SECTIONS,
    CONTACT_MODES,
    GROUP_SECTIONS,
    LEVELS,
    PERMS,
    PLACEHOLDERS,
    PLUGIN_NAME,
    PROFILE_FIELDS,
    SECTION_LABELS,
    SECTIONS,
    ConfigError,
    clean_image,
    clean_section,
    clean_words,
    default_section,
    section_images,
)
from .stats_web import StatsApi
from .store import (
    AT_PROMPT,
    CONTACT_SCOPE,
    GROUP_SCOPE,
    USE_GROUP,
    USE_USER,
    USER_SCOPE,
    WHITE_SCOPES,
    chat_scope,
)

if TYPE_CHECKING:
    from .app import App

PLATFORM_TIMEOUT = 15
UPLOAD_TIMEOUT = 60
REQUEST_CAPS = ("join_request", "contact_request")
GREET_SECTIONS = ("welcome", "leave", "kick")
# 名单 -> (记录黑白切换的分区, 分区里的字段, 黑名单的范围)
ACCOUNT_LISTS = {
    "users": ("access", "users", USER_SCOPE),
    "groups": ("access", "groups", GROUP_SCOPE),
    "use_users": ("usable", "users", USE_USER),
    "use_groups": ("usable", "groups", USE_GROUP),
}

Handler = Callable[[dict[str, Any]], Awaitable[Any]]


class WebApi:
    def __init__(self, app: App) -> None:
        self.app = app
        self.billing = BillingApi(app)
        self.cua = CuaApi(app, self._scope, self.billing)
        self.broadcast = BroadcastApi(app, self._scope)
        self.qzone = QzoneApi(app, self._bot_ctx)
        self.stats = StatsApi(app, self._scope, self._chat_id)

    def register(self) -> None:
        routes: list[tuple[str, Handler, str, str]] = [
            ("bootstrap", self.bootstrap, "GET", "平台、字段说明与全局设置"),
            ("groups", self.groups, "POST", "某个平台的群列表"),
            ("group", self.group, "POST", "群配置详情"),
            ("group/section", self.save_section, "POST", "保存或重置一个分区"),
            ("group/reset", self.reset, "POST", "恢复跟随默认"),
            ("group/delete", self.delete, "POST", "删除群数据"),
            ("group/clean", self.clean, "POST", "删除所有已退出的群的数据"),
            ("default/copy", self.copy, "POST", "从其他平台复制默认配置"),
            ("default/reset", self.reset_all, "POST", "所有群或私聊恢复跟随默认"),
            ("blacklist", self.blacklist, "POST", "保存黑名单"),
            ("curfew", self.curfew, "POST", "设置或取消宵禁"),
            ("image", self.image, "POST", "图片预览"),
            ("test", self.test, "POST", "发送测试消息"),
            ("settings", self.settings, "POST", "保存全局设置"),
            ("chats", self.chats, "POST", "某个平台的私聊列表"),
            ("chat", self.chat, "POST", "私聊配置详情"),
            ("chat/resume", self.resume_chat, "POST", "恢复回应"),
            ("chat/delete", self.delete_chat, "POST", "删除私聊数据"),
            ("account", self.account, "POST", "申请审批、机器人动态等账号设置"),
            (
                "account/blacklist",
                self.account_blacklist,
                "POST",
                "保存申请名单或使用名单",
            ),
            ("account/request", self.account_request, "POST", "处理一条申请"),
            ("account/friend/delete", self.delete_friend, "POST", "删除好友"),
            ("account/leave", self.leave, "POST", "退出群聊"),
            ("bots", self.bots, "POST", "某个平台的机器人账号"),
            ("bot", self.bot, "POST", "机器人资料与人格设置"),
            ("bot/profile", self.save_bot, "POST", "修改机器人资料"),
            *self.billing.routes(),
            *self.stats.routes(),
            *self.broadcast.routes(),
            *self.qzone.routes(),
            *self.cua.routes(),
        ]
        for path, handler, method, desc in routes:
            self.app.context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", self._wrap(handler, method), [method], desc
            )
        self.app.context.register_web_api(
            f"/{PLUGIN_NAME}/images/upload", self.upload, ["POST"], "上传图片"
        )
        self.app.context.register_web_api(
            f"/{PLUGIN_NAME}/cua/upload", self.cua.upload, ["POST"], "上传到沙盒"
        )
        self.app.context.register_web_api(
            f"/{PLUGIN_NAME}/cua/download", self.cua.download, ["GET"], "下载沙盒文件"
        )

    def _wrap(self, handler: Handler, method: str) -> Callable[[], Awaitable[Any]]:
        async def view() -> Any:
            try:
                body: Any = {}
                if method == "POST":
                    body = await request.json(default={})
                    if not isinstance(body, dict):
                        raise ConfigError("请求格式错误")
                return json_response(await handler(body))
            except (ConfigError, OpError, CuaError) as exc:
                return error_response(str(exc))
            except TimeoutError:
                return error_response("平台响应超时，请稍后再试")
            except Exception as exc:
                logger.exception("[社交] 页面接口出错")
                return error_response(f"操作失败（{type(exc).__name__}），详情见日志")

        return view

    # ---------- 公共 ----------

    def _scope(self, body: dict[str, Any]) -> tuple[str, str, BaseOps | None]:
        pid = str(body.get("platform_id") or "")
        gid = str(body.get("group_id") or "")
        ops = self.app.ops.get(pid)
        if ops is None and pid not in self.app.store.known_platforms():
            raise ConfigError("平台不存在")
        if len(gid) > 128 or gid.startswith("*"):
            raise ConfigError("群号无效")
        return pid, gid, ops

    def _config_scope(self, body: dict[str, Any]) -> tuple[str, str, tuple[str, ...]]:
        """(平台, 配置的范围, 这个范围能保存的分区)；范围是群、私聊或平台默认。"""
        pid, gid, _ = self._scope(body)
        if body.get("chat_id"):
            return pid, chat_scope(self._chat_id(body)), CHAT_SECTIONS
        return pid, gid, GROUP_SECTIONS if gid else tuple(SECTIONS)

    @staticmethod
    def _chat_id(body: dict[str, Any]) -> str:
        uid = str(body.get("chat_id") or "")
        if not uid or len(uid) > 128:
            raise ConfigError("请先选择一个私聊")
        return uid

    def _group_scope(self, body: dict[str, Any]) -> tuple[str, str, BaseOps]:
        pid, gid, ops = self._scope(body)
        if not gid:
            raise ConfigError("请先选择一个群")
        if ops is None:
            raise OpError("平台没有运行")
        return pid, gid, ops

    def _platforms(self) -> list[dict[str, Any]]:
        result = []
        for pid, ops in self.app.ops.items():
            meta = ops.inst.meta()
            status = getattr(getattr(ops.inst, "status", None), "value", "")
            result.append(
                {
                    "id": pid,
                    "name": meta.name,
                    "label": LABELS.get(
                        meta.name, meta.adapter_display_name or meta.name
                    ),
                    "online": status == "running",
                    "caps": sorted(ops.caps),
                    "has_channels": ops.has_channels,
                }
            )
        for pid in sorted(self.app.store.known_platforms() - set(self.app.ops)):
            # 平台被停用或删除后，配置仍然保留，可以查看或删除
            result.append(
                {
                    "id": pid,
                    "name": "",
                    "label": "已停用的平台",
                    "online": False,
                    "caps": sorted(CAPS),
                    "has_channels": False,
                }
            )
        # 管理能力多的平台排前面，同级按名称
        result.sort(key=lambda p: (not p["online"], -len(p["caps"]), p["id"]))
        return result

    @staticmethod
    def _caps(ops: BaseOps | None, gid: str) -> list[str]:
        """同一平台里不同的群能力也可能不同，如 QQ 官方机器人的频道和群聊。"""
        if ops is None:
            return sorted(CAPS)
        return sorted(ops.caps_for(ops.stored_context(gid)) if gid else ops.caps)

    def _settings(self) -> dict[str, Any]:
        return self.app.store.settings()

    # ---------- 接口 ----------

    async def bootstrap(self, _body: dict[str, Any]) -> dict[str, Any]:
        self.app.refresh_ops()
        return {
            "platforms": self._platforms(),
            "caps": CAPS,
            "capability_table": capability_table(),
            "sections": SECTION_LABELS,
            "builtin": {name: default_section(name) for name in SECTIONS},
            "perms": [
                {
                    "key": key,
                    "label": label,
                    "default": level,
                    "category": commands[0].category if commands else "基础",
                    # 有任意一条指令不需要平台能力时，这项权限在所有平台都显示
                    "caps": sorted({cap for c in commands for cap in c.caps})
                    if all(c.caps for c in commands)
                    else [],
                }
                for key, (label, level) in PERMS.items()
                for commands in [[c for c in COMMANDS.values() if c.perm == key]]
            ],
            "chat_commands": [
                {"key": c.key, "label": c.name, "desc": c.desc, "caps": c.caps}
                for c in map(COMMANDS.__getitem__, CHAT_COMMANDS)
            ],
            "levels": LEVELS,
            "contact_modes": CONTACT_MODES,
            "billing_modes": BILLING_MODES,
            "placeholders": PLACEHOLDERS,
            "profile_fields": PROFILE_FIELDS,
            "stats": self.stats.meta(),
            "settings": self._settings(),
        }

    async def groups(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, ops = self._scope(body)
        store = self.app.store
        live: list[dict[str, Any]] | None = None
        if ops is not None:
            try:
                live = await asyncio.wait_for(ops.groups(), PLATFORM_TIMEOUT)
            except (OpError, TimeoutError):
                live = None
            except Exception:
                logger.warning("[社交] 获取 %s 的群列表失败", pid, exc_info=True)
        rows: dict[str, dict[str, Any]] = {
            row["id"]: {**row, "joined": True} for row in live or []
        }
        known = store.groups(pid)
        counts = await self.stats.counts(pid)
        for gid in {*store.stored_group_ids(pid), *counts}:
            info = known.get(gid, {})
            row = rows.setdefault(
                gid,
                # 平台给不出群列表时无法判断是否还在群里，按在群里显示
                {"id": gid, "joined": live is None},
            )
            row["name"] = row.get("name") or info.get("name") or ""
            row["avatar"] = row.get("avatar") or info.get("avatar") or ""
        nothing = {"today": 0, "yesterday": 0, "total": 0, "reports": 0}
        curfews = {g for p, g, c in store.curfews() if p == pid and c["start"]}
        # 查到了群列表的账号。群所属的账号没查到时不能算作已退出；
        # 不知道属于哪个账号的，要全部账号都查到才算
        reached = {x for row in live or [] for x in row.get("self_ids") or []}
        mine = ops.own_ids() if ops is not None else []
        result = []
        for gid, row in rows.items():
            result.append(
                {
                    "id": gid,
                    "name": row.get("name") or "",
                    "avatar": row.get("avatar") or "",
                    "member_count": row.get("member_count"),
                    "joined": row["joined"],
                    "gone": bool(live)
                    and not row["joined"]
                    and (
                        not reached
                        or reached.issuperset(
                            known.get(gid, {}).get("self_ids") or mine
                        )
                    ),
                    "bots": row.get("self_ids") or [],
                    "own": sorted(store.own_sections(pid, gid)),
                    "curfew": gid in curfews,
                    "auto": self.stats.auto(pid, gid),
                    **counts.get(gid, nothing),
                }
            )
        result.sort(
            key=lambda r: (
                not r["joined"],
                -r["today"],
                not (r["own"] or r["curfew"]),
                r["name"] or r["id"],
            )
        )
        return {"groups": result, "listed": live is not None}

    async def group(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid, ops = self._scope(body)
        store = self.app.store
        own = store.own_sections(pid, gid)
        channels: list[dict[str, str]] = []
        if ops is not None and ops.has_channels and gid:
            try:
                channels = await asyncio.wait_for(ops.channels(gid), PLATFORM_TIMEOUT)
            except Exception as exc:
                logger.info("[社交] 获取 %s 的频道失败：%s", gid, exc)
        return {
            "platform_id": pid,
            "group_id": gid,
            "sections": {
                name: {
                    "own": name in own,
                    "config": store.section(pid, gid, name),
                    "default": store.section(pid, "", name) if gid else None,
                }
                for name in GROUP_SECTIONS
            },
            "blacklist": [
                {"id": uid, **info} for uid, info in store.blacklist(pid, gid).items()
            ],
            "wallet": self.billing.wallet((pid, gid)) if gid else None,
            "curfew": store.schedule(pid, gid) if gid else None,
            "channels": channels,
            "caps": self._caps(ops, gid),
            **self.stats.traits(ops),
        }

    async def save_section(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, scope, allowed = self._config_scope(body)
        section = str(body.get("section") or "")
        if section not in SECTIONS:
            raise ConfigError("未知的配置分区")
        if section not in allowed:
            raise ConfigError("这项设置不能在这里单独设置")
        config = body.get("config")
        if config is None:
            await self.app.store.drop_section(pid, scope, section)
        else:
            await self._check_images(config)
            await self.app.store.save_section(pid, scope, section, config)
        await self.app.images.collect_garbage()
        return {
            "own": config is not None,
            # 键名不能叫 data：页面 SDK 会把响应里的 data 字段直接拆出来
            "config": self.app.store.section(pid, scope, section),
        }

    async def _check_images(self, config: Any) -> None:
        for ref in section_images(config):
            if ref.startswith("local:") and self.app.images.path(ref) is None:
                raise ConfigError("有图片文件已经不存在，请移除后重新上传")

    async def reset(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, scope, allowed = self._config_scope(body)
        if not scope:
            raise ConfigError("请先选择一个群或私聊")
        for section in allowed:
            await self.app.store.drop_section(pid, scope, section)
        return {"ok": True}

    async def delete(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid, ops = self._scope(body)
        if not gid:
            raise ConfigError("请先选择一个群")
        await self._forget(pid, gid, ops)
        return {"ok": True}

    async def clean(self, body: dict[str, Any]) -> dict[str, Any]:
        """只删页面上列出来的、现在确认已经退出的群。"""
        pid, _, ops = self._scope(body)
        ids = body.get("ids")
        wanted = {str(x) for x in ids} if isinstance(ids, list) else set()
        rows = (await self.groups({"platform_id": pid}))["groups"]
        done = [x["id"] for x in rows if x["gone"] and x["id"] in wanted]
        for gid in done:
            await self._forget(pid, gid, ops)
        return {"deleted": done}

    async def _forget(self, pid: str, gid: str, ops: BaseOps | None) -> None:
        curfew = self.app.store.curfew(pid, gid)
        if curfew and curfew["active"] and ops is not None:
            try:
                await self.app.curfew.clear(pid, gid)
            except OpError as exc:
                # 机器人多半已经不在群里，解除不了也要允许删除
                logger.info("[社交] 删除群 %s 时解除宵禁失败：%s", gid, exc)
        await self.app.store.forget_group(pid, gid)
        await self.app.stats.store.forget_group(pid, gid)
        await self.app.cua.forget((pid, gid))

    async def reset_all(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, _ = self._scope(body)
        kind = body.get("kind")
        if kind not in ("group", "chat"):
            raise ConfigError("未知的配置范围")
        chats = kind == "chat"
        sections = CHAT_SECTIONS if chats else GROUP_SECTIONS
        await self.app.store.drop_all(pid, sections, chats)
        return {"ok": True}

    async def copy(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, _ = self._scope(body)
        source = str(body.get("source") or "")
        if source == pid or source not in {p["id"] for p in self._platforms()}:
            raise ConfigError("请选择另一个平台")
        await self.app.store.copy_defaults(source, pid)
        return {"ok": True}

    async def blacklist(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid, ops = self._scope(body)
        wanted = self._ids(body.get("users"))
        await self.app.join.replace_blacklist(
            ops, pid, gid, wanted, "页面添加", self._before(body)
        )
        return {
            "blacklist": [
                {"id": uid, **info}
                for uid, info in self.app.store.blacklist(pid, gid).items()
            ]
        }

    @staticmethod
    def _ids(value: Any) -> list[str]:
        ids = clean_words(value or [])
        if any(re.search(r"\s", x) or len(x) > 128 for x in ids):
            raise ConfigError("账号或群号格式错误")
        return ids

    @staticmethod
    def _before(body: dict[str, Any]) -> list[str] | None:
        """页面打开时看到的名单。"""
        rows = body.get("before")
        return [str(x) for x in rows] if isinstance(rows, list) else None

    # ---------- 私聊 ----------

    async def chats(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, ops = self._scope(body)
        store = self.app.store
        friends: list[dict[str, Any]] | None = None
        if ops is not None and "friends" in ops.caps:
            try:
                friends = await asyncio.wait_for(
                    ops.contacts(Ctx(pid, "", "", "")), PLATFORM_TIMEOUT
                )
            except (OpError, TimeoutError) as exc:
                logger.info("[社交] 获取 %s 的好友列表失败：%s", pid, exc)
            except Exception:
                logger.warning("[社交] 获取 %s 的好友列表失败", pid, exc_info=True)
        rows = {row["id"]: row for row in friends or []}
        known = store.chats(pid)
        counts = await self.stats.chat_counts(pid)
        nothing = {"today": 0, "yesterday": 0, "total": 0}
        result = []
        for uid in {**rows, **known}:
            row, info = rows.get(uid, {}), known.get(uid, {})
            name = row.get("name") or info.get("name") or ""
            device = ""
            if ops and (row["device"] if "device" in row else ops.is_device(uid, name)):
                device, name = ops.own_devices[uid]
            avatar = row.get("avatar") or (ops.avatar(uid) if ops else "")
            result.append(
                {
                    "id": uid,
                    "name": name,
                    # 设备的编号和别人的 QQ 号相同，不能用来取头像
                    "avatar": "" if device else avatar,
                    "device": device,
                    # 平台给不出好友列表时为空，表示不知道；设备不算好友
                    "friend": None if friends is None or device else uid in rows,
                    "bots": row.get("self_ids") or [],
                    "own": sorted(store.own_sections(pid, chat_scope(uid))),
                    "paused": store.paused_until(pid, uid),
                    "last_seen": info.get("last_seen", 0),
                    **counts.get(chat_scope(uid), nothing),
                }
            )
        result.sort(
            key=lambda r: (
                r["friend"] is False,
                bool(r["device"]),
                not (r["own"] or r["paused"]),
                -r["last_seen"],
                r["name"] or r["id"],
            )
        )
        return {
            "chats": result,
            "listed": friends is not None,
        }

    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        """chat_id 为空时返回平台默认。"""
        pid, _, ops = self._scope(body)
        store = self.app.store
        uid = self._chat_id(body) if body.get("chat_id") else ""
        scope = chat_scope(uid) if uid else ""
        own = store.own_sections(pid, scope)
        return {
            "platform_id": pid,
            "chat_id": uid,
            "sections": {
                name: {
                    "own": name in own,
                    "config": store.section(pid, scope, name),
                    "default": store.section(pid, "", name) if uid else None,
                }
                for name in CHAT_SECTIONS
            },
            "wallet": self.billing.wallet((pid, scope)) if uid else None,
            "exempt": bool(uid) and self.app.chat.exempt(pid, uid),
            "caps": self._caps(ops, ""),
        }

    async def resume_chat(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, _ = self._scope(body)
        await self.app.store.touch_chat(pid, self._chat_id(body), paused=0)
        return {"ok": True}

    async def delete_chat(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, _ = self._scope(body)
        uid = self._chat_id(body)
        await self.app.store.forget_chat(pid, uid)
        await self.app.stats.store.forget_group(pid, chat_scope(uid))
        await self.app.cua.forget((pid, chat_scope(uid)))
        return {"ok": True}

    # ---------- 机器人账号 ----------

    def _account_ops(self, body: dict[str, Any]) -> tuple[str, BaseOps]:
        pid, _, ops = self._scope(body)
        if ops is None:
            raise OpError("平台没有运行")
        return pid, ops

    def _blocked(self, pid: str) -> dict[str, dict[str, Any]]:
        store = self.app.store

        def rows(scope: str) -> list[dict[str, Any]]:
            return [{"id": x, **i} for x, i in store.blacklist(pid, scope).items()]

        return {
            kind: {
                "white": store.peek(pid, "", section)[key],
                "black_list": rows(scope),
                "white_list": rows(WHITE_SCOPES[scope]),
            }
            for kind, (section, key, scope) in ACCOUNT_LISTS.items()
        }

    async def _requests(self, pid: str) -> list[dict[str, Any]]:
        known = self.app.store.groups(pid)
        result = []
        for row in await self.app.store.pending_requests(pid):
            gid = str(row["group_id"])
            kind = "join"
            name = known.get(gid, {}).get("name") or row.get("group_name") or ""
            if gid == CONTACT_SCOPE:
                kind = row["kind"]
                gid, name = str(row.get("target") or ""), row.get("target_name") or ""
            result.append(
                {
                    "flag": row["flag"],
                    "kind": kind,
                    "user_id": str(row["user_id"]),
                    "nickname": row.get("nickname") or "",
                    "comment": row.get("comment") or "",
                    "group_id": gid,
                    "group_name": name,
                    "time": row["created_at"],
                    # 被平台判定为可疑或过滤掉的
                    "filtered": bool(row.get("filtered")),
                    "source": row.get("source") or "",
                    "note": row.get("note") or "",
                    "self_id": str(row.get("self_id") or ""),
                }
            )
        return result

    async def account(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, ops = self._scope(body)
        store = self.app.store
        own = store.own_sections(pid, "")
        return {
            "platform_id": pid,
            "group_id": "",
            "sections": {
                name: {
                    "own": name in own,
                    "config": store.section(pid, "", name),
                    "default": None,
                }
                for name in ACCOUNT_SECTIONS
                # 人格资料和说说在「bot管理」里设置，名单的切换随 blocked 返回
                if name not in ("persona", "qzone", "access", "usable")
            },
            "blocked": self._blocked(pid),
            "caps": self._caps(ops, ""),
        }

    async def account_blacklist(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, _ = self._scope(body)
        kind = str(body.get("kind") or "")
        if kind not in ACCOUNT_LISTS:
            raise ConfigError("未知的名单")
        section, field, scope = ACCOUNT_LISTS[kind]
        white = body.get("white", False)
        # 先把内容都检查一遍，免得只保存了一半
        access = clean_section(
            section, {**self.app.store.section(pid, "", section), field: white}
        )
        changes = []
        for key, target in (
            ("black_list", scope),
            ("white_list", WHITE_SCOPES[scope]),
        ):
            if key in body:
                seen = body.get("before")
                before = seen.get(key) if isinstance(seen, dict) else None
                before = self._before({"before": before})
                changes.append((target, self._ids(body[key]), before))
        for target, wanted, before in changes:
            # 只用来判断申请，没有平台侧的封禁需要解除，所以不传 ops
            await self.app.join.replace_blacklist(
                None, pid, target, wanted, "页面添加", before
            )
        await self.app.store.save_section(pid, "", section, access)
        return {"blocked": self._blocked(pid)}

    async def account_request(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, ops = self._scope(body)
        action = str(body.get("action") or "")
        if action not in ("approve", "refuse", "reject", "ignore"):
            raise ConfigError("未知的操作")
        flag = str(body.get("flag") or "")
        rows = await self.app.store.pending_requests(pid)
        request_row = next((r for r in rows if r["flag"] == flag), None)
        if request_row is None:
            message = "这条申请已处理"
        elif action == "ignore":
            message = await self.app.contact.ignore(pid, request_row)
        else:
            self._account_ops(body)
            message = await asyncio.wait_for(
                self.app.contact.handle(
                    ops,
                    request_row,
                    action == "approve",
                    str(body.get("text") or "").strip()[:100],
                    action == "reject",
                ),
                PLATFORM_TIMEOUT,
            )
        return {
            "message": message,
            "requests": await self._bot_requests(
                ops, pid, str(body.get("bot_id") or "")
            ),
        }

    async def delete_friend(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, ops = self._account_ops(body)
        uid = str(body.get("user_id") or "")
        if not uid:
            raise ConfigError("请选择一个好友")
        await asyncio.wait_for(
            ops.delete_friend(Ctx(pid, "", "", ""), uid), PLATFORM_TIMEOUT
        )
        self.app.chat.forget_friends(pid)
        return {"ok": True}

    async def leave(self, body: dict[str, Any]) -> dict[str, Any]:
        _, gid, ops = self._group_scope(body)
        if "leave" not in ops.caps:
            raise OpError("当前平台不支持让机器人退群")
        await asyncio.wait_for(ops.leave(ops.stored_context(gid)), PLATFORM_TIMEOUT)
        return {"ok": True}

    # ---------- bot管理 ----------

    async def _bot_requests(
        self, ops: BaseOps | None, pid: str, bot_id: str
    ) -> list[dict[str, Any]]:
        """某个机器人账号收到的申请；一个平台只有一个账号时全部算它的。"""
        rows = await self._requests(pid)
        if ops is not None and not ops.multi_account:
            return rows
        # 不知道是哪个账号收到的，每个账号下面都列出来
        return [r for r in rows if r["self_id"] in ("", bot_id)]

    async def bots(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, ops = self._scope(body)
        rows: list[dict[str, Any]] = []
        error: Exception | None = None
        if ops is not None:
            refresh = asyncio.create_task(self.app.contact.refresh(ops))
            try:
                if self._editable(ops):
                    rows = await asyncio.wait_for(ops.bots(), PLATFORM_TIMEOUT)
            except (OpError, TimeoutError) as exc:
                error = exc
            await refresh
        requests = await self._requests(pid)
        if ops is None or ops.multi_account:
            # 没连着的账号可能还有申请没处理
            ids = {r["self_id"] for r in requests} - {row["id"] for row in rows}
            if len(ids) > 1 or rows:
                ids.discard("")
        else:
            ids = {requests[0]["self_id"]} if requests and not rows else set()
        rows += [self._offline_bot(ops, uid or pid) for uid in sorted(ids)]
        if error and not rows:
            raise error
        for row in rows:
            row["requests"] = len(await self._bot_requests(ops, pid, row["id"]))
        return {"bots": [{**row, "own": []} for row in rows], "listed": True}

    @staticmethod
    def _offline_bot(ops: BaseOps | None, uid: str) -> dict[str, Any]:
        online = ops is not None and ops.is_connected(uid)
        return {
            "id": uid,
            "name": "",
            "avatar": ops.avatar(uid) if ops else "",
            "signature": "",
            "status": "" if online else "没有连接",
        }

    @staticmethod
    def _editable(ops: BaseOps) -> set[str]:
        return ops.caps & {"bot_name", "bot_avatar", "bot_signature", "bot_status"}

    def _bot_ctx(self, body: dict[str, Any]) -> tuple[str, BaseOps, Ctx]:
        pid, ops = self._account_ops(body)
        return pid, ops, Ctx(pid, "", "", self._bot_id(body))

    @staticmethod
    def _bot_id(body: dict[str, Any]) -> str:
        bot_id = str(body.get("bot_id") or "")
        if not bot_id or len(bot_id) > 128:
            raise ConfigError("请先选择一个机器人")
        return bot_id

    async def bot(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, _, ops = self._scope(body)
        bot_id = self._bot_id(body)
        store = self.app.store
        # 没连着的账号只能处理它收到的申请
        online = ops is not None and ops.is_connected(bot_id)
        info = self._offline_bot(ops, bot_id)
        if online and self._editable(ops):
            ctx = Ctx(pid, "", "", bot_id)
            info = await asyncio.wait_for(ops.bot_info(ctx), PLATFORM_TIMEOUT)
        caps = self._caps(ops, "")
        return {
            "platform_id": pid,
            "group_id": "",
            "bot_id": bot_id,
            "bot": info,
            "online": online,
            "statuses": ops.statuses if ops else [],
            "personas": [
                {"id": x["id"], "prompt": brief(x["prompt"], 80)}
                for x in self.app.bot.personas()
            ],
            "sections": {
                name: {
                    "own": name in store.own_sections(pid, ""),
                    "config": store.section(pid, "", name),
                    "default": None,
                }
                for name in ("persona", "qzone")
            },
            "requests": await self._bot_requests(ops, pid, bot_id),
            "caps": caps if online else [x for x in caps if x in REQUEST_CAPS],
        }

    async def save_bot(self, body: dict[str, Any]) -> dict[str, Any]:
        """changes 里只带改过的项；返回改好的资料和失败原因。"""
        _, ops, ctx = self._bot_ctx(body)
        changes = body.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ConfigError("没有要修改的内容")
        wanted = {k: str(v or "") for k, v in changes.items()}
        if avatar := wanted.get("avatar"):
            wanted["avatar"] = clean_image(avatar)
        done, errors = await asyncio.wait_for(
            self.app.bot.update(ops, ctx, wanted), UPLOAD_TIMEOUT
        )
        info = await asyncio.wait_for(ops.bot_info(ctx), PLATFORM_TIMEOUT)
        # 平台返回的资料可能要过一会儿才更新，以刚改成功的为准
        info.update({k: wanted[k].strip() for k in done if k != "avatar"})
        return {"bot": info, "done": done, "errors": errors}

    # ---------- 其他 ----------

    async def curfew(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid, ops = self._group_scope(body)
        if "whole_mute" not in ops.caps:
            raise OpError("当前平台不支持全体禁言")
        if body.get("enable"):
            await self.app.curfew.set(
                pid, gid, str(body.get("start") or ""), str(body.get("end") or "")
            )
        else:
            await self.app.curfew.clear(pid, gid)
        return {"curfew": self.app.store.schedule(pid, gid)}

    async def image(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"url": await self.app.images.preview(str(body.get("ref") or ""))}

    async def upload(self) -> Any:
        """接收一张图片；返回引用，保存配置后才算正式使用。"""
        temp = None
        try:
            upload = (await request.files()).get("file")
            if upload is None:
                return error_response("没有收到文件")
            temp = Path(get_astrbot_temp_path()) / f"social_manager_{uuid.uuid4().hex}"
            temp.parent.mkdir(parents=True, exist_ok=True)
            await upload.save(temp)
            ref = await self.app.images.save(await asyncio.to_thread(temp.read_bytes))
            return json_response(
                {"ref": ref, "url": await self.app.images.preview(ref)}
            )
        except OpError as exc:
            return error_response(str(exc))
        except Exception as exc:
            logger.exception("[社交] 上传图片出错")
            return error_response(f"上传失败（{type(exc).__name__}），详情见日志")
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    async def test(self, body: dict[str, Any]) -> dict[str, Any]:
        """按当前填写的内容（不要求先保存）往群里发一条示例。"""
        pid, gid, ops = self._group_scope(body)
        section = str(body.get("section") or "")
        if section not in GREET_SECTIONS:
            raise ConfigError("这个分区没有可以测试的消息")
        data = clean_section(section, body.get("config"))
        await self._check_images(data)
        ctx = ops.stored_context(gid)
        me = ops.bot_id(ctx)
        event = GroupEvent(
            "kick"
            if section == "kick"
            else "join"
            if section == "welcome"
            else "leave",
            Ctx(pid, gid, "" if ops.has_channels else gid, ctx.self_id),
            me or "10000",
            "测试用户",
            operator_id="10001" if section == "kick" else "",
            operator_name="测试管理员" if section == "kick" else "",
        )
        if not data["text"].strip() and not data["images"]:
            raise ConfigError("文案和图片都是空的，没有内容可以发送")
        await asyncio.wait_for(self.app.greet.send(ops, event, data), 60)
        return {"ok": True}

    async def settings(self, body: dict[str, Any]) -> dict[str, Any]:
        def number(key: str, low: float, high: float, label: str) -> float:
            try:
                value = float(body[key])
            except (KeyError, TypeError, ValueError):
                raise ConfigError(f"{label}应为数字") from None
            if not low <= value <= high:
                raise ConfigError(f"{label}应在 {low:g}～{high:g} 之间")
            return value

        count = int(number("spam_count", 2, 50, "刷屏消息条数"))
        interval = number("spam_interval", 0.1, 60, "刷屏消息间隔")
        now = self._settings()
        body.setdefault("broadcast_delay", now["broadcast_delay"])
        delay = number("broadcast_delay", 0, 60, "广播间隔")
        prompt = str(body.get("at_prompt") or "").replace("\r\n", "\n").strip()
        if len(prompt) > 5000:
            raise ConfigError("@ 说明不能超过 5000 个字符")
        admins = body.get("admins", now["admins"])
        if not isinstance(admins, list):
            raise ConfigError("管理员应为列表")
        await self.app.store.save_settings(
            {
                "admins": clean_words(admins),
                "llm_auth": bool(body.get("llm_auth")),
                "at_enabled": bool(body.get("at_enabled")),
                "at_all_auth": bool(body.get("at_all_auth")),
                # 清空就是改回默认
                "at_prompt": prompt or AT_PROMPT,
                "spam_count": count,
                "spam_interval": interval,
                "broadcast_delay": delay,
                **self.stats.settings(body),
                **clean_settings(body),
            }
        )
        await self.app.cua.refresh()
        return {"settings": self._settings()}
