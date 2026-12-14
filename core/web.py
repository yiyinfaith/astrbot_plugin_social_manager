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

from .commands import COMMANDS
from .platforms import CAPS, LABELS, capability_table
from .platforms.base import BaseOps, Ctx, GroupEvent, OpError
from .schema import (
    LEVELS,
    PERMS,
    PLACEHOLDERS,
    PLUGIN_NAME,
    SECTION_LABELS,
    SECTIONS,
    ConfigError,
    clean_section,
    clean_words,
    default_section,
)

if TYPE_CHECKING:
    from .app import App

PLATFORM_TIMEOUT = 15
GREET_SECTIONS = ("welcome", "leave", "kick")

Handler = Callable[[dict[str, Any]], Awaitable[Any]]


class WebApi:
    def __init__(self, app: App) -> None:
        self.app = app

    def register(self) -> None:
        routes: list[tuple[str, Handler, str, str]] = [
            ("bootstrap", self.bootstrap, "GET", "平台、字段说明与全局设置"),
            ("groups", self.groups, "POST", "某个平台的群列表"),
            ("group", self.group, "POST", "群配置详情"),
            ("group/section", self.save_section, "POST", "保存或重置一个分区"),
            ("group/reset", self.reset, "POST", "恢复跟随默认"),
            ("group/delete", self.delete, "POST", "删除群数据"),
            ("default/copy", self.copy, "POST", "从其他平台复制默认配置"),
            ("blacklist", self.blacklist, "POST", "保存黑名单"),
            ("curfew", self.curfew, "POST", "设置或取消宵禁"),
            ("image", self.image, "POST", "图片预览"),
            ("test", self.test, "POST", "发送测试消息"),
            ("settings", self.settings, "POST", "保存全局设置"),
        ]
        for path, handler, method, desc in routes:
            self.app.context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", self._wrap(handler, method), [method], desc
            )
        self.app.context.register_web_api(
            f"/{PLUGIN_NAME}/images/upload", self.upload, ["POST"], "上传图片"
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
            except (ConfigError, OpError) as exc:
                return error_response(str(exc))
            except TimeoutError:
                return error_response("平台响应超时，请稍后再试")
            except Exception as exc:
                logger.exception("[群管] 页面接口出错")
                return error_response(f"操作失败（{type(exc).__name__}），详情见日志")

        return view

    # ---------- 公共 ----------

    def _scope(self, body: dict[str, Any]) -> tuple[str, str, BaseOps | None]:
        pid = str(body.get("platform_id") or "")
        gid = str(body.get("group_id") or "")
        ops = self.app.ops.get(pid)
        if ops is None and pid not in self.app.store.known_platforms():
            raise ConfigError("平台不存在")
        if len(gid) > 128:
            raise ConfigError("群号无效")
        return pid, gid, ops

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
        option = self.app.option
        return {
            "llm_enable": bool(option("llm_tools", "enable", default=True)),
            "llm_autonomous": bool(option("llm_tools", "autonomous", default=True)),
            "spam_count": int(option("spam", "count", default=5)),
            "spam_interval": float(option("spam", "interval", default=0.5)),
            "welcome_delay": float(option("welcome_delay", default=1.5)),
        }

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
            "levels": LEVELS,
            "placeholders": PLACEHOLDERS,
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
                logger.warning("[群管] 获取 %s 的群列表失败", pid, exc_info=True)
        rows: dict[str, dict[str, Any]] = {
            row["id"]: {**row, "joined": True} for row in live or []
        }
        known = store.groups(pid)
        for gid in store.stored_group_ids(pid):
            info = known.get(gid, {})
            row = rows.setdefault(
                gid,
                # 平台给不出群列表时无法判断是否还在群里，按在群里显示
                {"id": gid, "joined": live is None},
            )
            row["name"] = row.get("name") or info.get("name") or ""
            row["avatar"] = row.get("avatar") or info.get("avatar") or ""
        curfews = {g for p, g, _ in store.curfews() if p == pid}
        result = []
        for gid, row in rows.items():
            result.append(
                {
                    "id": gid,
                    "name": row.get("name") or "",
                    "avatar": row.get("avatar") or "",
                    "member_count": row.get("member_count"),
                    "joined": row["joined"],
                    "bots": row.get("self_ids") or [],
                    "own": sorted(store.own_sections(pid, gid)),
                    "curfew": gid in curfews,
                }
            )
        result.sort(
            key=lambda r: (
                not r["joined"],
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
                logger.info("[群管] 获取 %s 的频道失败：%s", gid, exc)
        return {
            "platform_id": pid,
            "group_id": gid,
            "sections": {
                name: {
                    "own": name in own,
                    "config": store.section(pid, gid, name),
                    "default": store.section(pid, "", name) if gid else None,
                }
                for name in SECTIONS
            },
            "blacklist": [
                {"id": uid, **info} for uid, info in store.blacklist(pid, gid).items()
            ],
            "curfew": store.curfew(pid, gid) if gid else None,
            "channels": channels,
            "caps": self._caps(ops, gid),
        }

    async def save_section(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid, _ = self._scope(body)
        section = str(body.get("section") or "")
        if section not in SECTIONS:
            raise ConfigError("未知的配置分区")
        config = body.get("config")
        if config is None:
            await self.app.store.drop_section(pid, gid, section)
        else:
            await self._check_images(config)
            await self.app.store.save_section(pid, gid, section, config)
        await self.app.images.collect_garbage()
        return {
            "own": config is not None,
            # 键名不能叫 data：页面 SDK 会把响应里的 data 字段直接拆出来
            "config": self.app.store.section(pid, gid, section),
        }

    async def _check_images(self, config: Any) -> None:
        images = config.get("images") if isinstance(config, dict) else None
        for ref in images or []:
            if str(ref).startswith("local:") and self.app.images.path(str(ref)) is None:
                raise ConfigError("有图片文件已经不存在，请移除后重新上传")

    async def reset(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid, _ = self._scope(body)
        await self.app.store.drop_section(pid, gid, None)
        return {"ok": True}

    async def delete(self, body: dict[str, Any]) -> dict[str, Any]:
        pid, gid, ops = self._scope(body)
        if not gid:
            raise ConfigError("请先选择一个群")
        curfew = self.app.store.curfew(pid, gid)
        if curfew and curfew["active"] and ops is not None:
            try:
                await self.app.curfew.clear(pid, gid)
            except OpError as exc:
                # 机器人多半已经不在群里，解除不了也要允许删除
                logger.info("[群管] 删除群 %s 时解除宵禁失败：%s", gid, exc)
        await self.app.store.forget_group(pid, gid)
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
        wanted = clean_words(body.get("users") or [])
        if any(re.search(r"\s", x) or len(x) > 128 for x in wanted):
            raise ConfigError("用户 ID 格式错误")
        await self.app.join.replace_blacklist(ops, pid, gid, wanted, "页面添加")
        return {
            "blacklist": [
                {"id": uid, **info}
                for uid, info in self.app.store.blacklist(pid, gid).items()
            ]
        }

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
        return {"curfew": self.app.store.curfew(pid, gid)}

    async def image(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"url": await self.app.images.preview(str(body.get("ref") or ""))}

    async def upload(self) -> Any:
        """接收一张图片；返回引用，保存配置后才算正式使用。"""
        temp = None
        try:
            upload = (await request.files()).get("file")
            if upload is None:
                return error_response("没有收到文件")
            temp = Path(get_astrbot_temp_path()) / f"group_admin_{uuid.uuid4().hex}"
            temp.parent.mkdir(parents=True, exist_ok=True)
            await upload.save(temp)
            ref = await self.app.images.save(await asyncio.to_thread(temp.read_bytes))
            return json_response(
                {"ref": ref, "url": await self.app.images.preview(ref)}
            )
        except OpError as exc:
            return error_response(str(exc))
        except Exception as exc:
            logger.exception("[群管] 上传图片出错")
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
        config = self.app.config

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
        delay = number("welcome_delay", 0, 60, "欢迎延迟")
        config["llm_tools"] = {
            "enable": bool(body.get("llm_enable")),
            "autonomous": bool(body.get("llm_autonomous")),
        }
        config["spam"] = {"count": count, "interval": interval}
        config["welcome_delay"] = delay
        config.save_config()
        return {"settings": self._settings()}
