"""SQLite 存储：群和私聊配置、黑名单、宵禁、已知群和私聊、申请与用户名映射。

配置、黑名单和宵禁全部缓存在内存里，监听器每条消息都会读，不能每次查库。
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

import aiosqlite

from .cua.options import EXCLUDES
from .schema import ACCOUNT_SECTIONS, SECTIONS, clean_section, default_section
from .stats.prompts import PROMPTS

# 从其他平台复制默认配置时的分区；审批群、审批员等都是账号，换个平台就没有意义
COPIED = tuple(x for x in SECTIONS if x not in ACCOUNT_SECTIONS)
DEFAULT_SCOPE = ""
# 加好友、拉机器人进群用的黑名单，和各群的进群黑名单存在同一张表；群号不会以 * 开头
USER_SCOPE, GROUP_SCOPE = "*user", "*group"
# 对应的白名单。和黑名单分开存，切换时拉黑过的人不会变成放行的
WHITE_SCOPES = {USER_SCOPE: "*user_allow", GROUP_SCOPE: "*group_allow"}
# 谁能使用机器人，同样各有黑白两份
USE_USER, USE_GROUP = "*use_user", "*use_group"
WHITE_SCOPES |= {USE_USER: "*use_user_allow", USE_GROUP: "*use_group_allow"}
# 好友申请和群邀请不属于任何一个已加入的群
CONTACT_SCOPE = "*contact"
# 每个私聊的单独设置和群设置存在同一张表，用前缀区分
CHAT_PREFIX = "*chat:"
REQUEST_TTL = 30 * 86400
# 这么久没有私聊过的人不再列出；单独设置过的不受影响
CHAT_TTL = 90 * 86400
# 教大模型 @ 群友的默认说明，和 _conf_schema.json 里的一致
AT_PROMPT = (
    "【输出层@规范指令】\n"
    "1. 当你需要艾特（提及）某个群成员时，请在回复中插入格式为`[at:用户ID]`的标签。\n"
    "2. 用户ID必须是纯数字。在调用此功能前，请务必先使用`get_group_information`工具查询成员列表以获取正确的 Userid。\n"
    "3. 标签前后请勿添加空格，确保文本连贯性。\n"
    "4. 严禁捏造 Userid，必须以查询到的实际数据为准。\n"
    "5. 当你需要艾特全体成员时，`[at:all]`属于高风险标签，只有在确有必要通知全群时才可以使用；是否具备权限以系统额外告知为准。\n"
    "示例：你好[at:123456789]，关于你的问题...\n"
    "艾特全体示例：[at:all]请大家注意以下通知..."
)
# 对所有平台和群生效的设置，面板「全局设置」和插件配置页都能改
SETTING_DEFAULTS: dict[str, Any] = {
    # 机器人管理员；没填时用 AstrBot 自己的
    "admins": [],
    "llm_auth": False,
    "at_enabled": True,
    "at_all_auth": True,
    "at_prompt": AT_PROMPT,
    "spam_count": 5,
    "spam_interval": 0.5,
    "broadcast_delay": 1.1,
    "stats_provider": "",
    "stats_keep_days": 7,
    **{f"stats_prompt_{key}": item[1] for key, item in PROMPTS.items()},
    # 沙盒管理；关闭时完全不碰 AstrBot 自带的沙盒
    "cua_enabled": False,
    "cua_idle_minutes": 60,
    "cua_sync_minutes": 5,
    "cua_hold_hours": 24,
    "cua_cpu": 0,
    "cua_memory_mb": 0,
    "cua_budget_gib": 5.0,
    "cua_exclude": EXCLUDES,
    "cua_run_price": 0.0,
    "cua_run_step": 1,
    "cua_create_price": 0.0,
    "cua_store_price": 0.0,
    "cua_store_step": 1,
    "cua_store_physical": False,
    "cua_upload_price": 0.0,
    "cua_download_price": 0.0,
    "cua_traffic_step": 1,
}
# 设置项在插件配置（_conf_schema.json）里的位置
SETTING_PATHS: dict[str, tuple[str, str]] = {
    "admins": ("admin", "users"),
    "llm_auth": ("llm_tools", "llm_auth"),
    "at_enabled": ("at_tool", "enable"),
    "at_all_auth": ("at_tool", "permission_verification"),
    "at_prompt": ("at_tool", "llm_prompt"),
    "spam_count": ("spam", "count"),
    "spam_interval": ("spam", "interval"),
    "broadcast_delay": ("broadcast", "delay"),
    "stats_provider": ("stats", "provider"),
    "stats_keep_days": ("stats", "keep_days"),
    **{f"stats_prompt_{key}": ("stats", f"{key}_prompt") for key in PROMPTS},
    **{
        key: ("cua", key.removeprefix("cua_"))
        for key in SETTING_DEFAULTS
        if key.startswith("cua_")
    },
}
# (最小值, 最大值)；配置页可以随便填，读取时收回范围内
SETTING_RANGES: dict[str, tuple[float, float]] = {
    "spam_count": (2, 50),
    "spam_interval": (0.1, 60),
    "broadcast_delay": (0, 60),
    "stats_keep_days": (1, 30),
    "cua_idle_minutes": (5, 10080),
    "cua_sync_minutes": (1, 1440),
    "cua_hold_hours": (0, 720),
    "cua_cpu": (0, 256),
    "cua_memory_mb": (0, 1_048_576),
    "cua_budget_gib": (0.1, 100_000),
    "cua_run_price": (0, 1_000_000),
    "cua_run_step": (1, 1440),
    "cua_create_price": (0, 1_000_000),
    "cua_store_price": (0, 1_000_000),
    "cua_store_step": (1, 1024),
    "cua_upload_price": (0, 1_000_000),
    "cua_download_price": (0, 1_000_000),
    "cua_traffic_step": (1, 1024),
}


def chat_scope(uid: str) -> str:
    return f"{CHAT_PREFIX}{uid}"


def clean_settings(values: dict[str, Any]) -> dict[str, Any]:
    result = dict(SETTING_DEFAULTS)
    for key, default in SETTING_DEFAULTS.items():
        value = values.get(key, default)
        if isinstance(default, list):
            items = value if isinstance(value, list) else default
            texts = (str(x).strip() for x in items)
            result[key] = list(dict.fromkeys(x for x in texts if x))
            continue
        if isinstance(default, bool):
            result[key] = value if isinstance(value, bool) else default
            continue
        if isinstance(default, str):
            result[key] = value if isinstance(value, str) else default
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number != number:  # NaN
            continue
        low, high = SETTING_RANGES[key]
        number = min(max(number, low), high)
        result[key] = int(number) if isinstance(default, int) else number
    return result


_TABLES = """
CREATE TABLE IF NOT EXISTS sections (
    platform_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    section TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (platform_id, scope, section)
);
CREATE TABLE IF NOT EXISTS blacklist (
    platform_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    user_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (platform_id, scope, user_id)
);
CREATE TABLE IF NOT EXISTS curfews (
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 0,
    hold INTEGER,
    hold_until INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform_id, group_id)
);
CREATE TABLE IF NOT EXISTS groups (
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    data TEXT NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (platform_id, group_id)
);
CREATE TABLE IF NOT EXISTS chats (
    platform_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    paused_until INTEGER NOT NULL DEFAULT 0,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (platform_id, user_id)
);
CREATE TABLE IF NOT EXISTS requests (
    platform_id TEXT NOT NULL,
    flag TEXT NOT NULL,
    group_id TEXT NOT NULL,
    data TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (platform_id, flag)
);
CREATE TABLE IF NOT EXISTS broadcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usernames (
    platform_id TEXT NOT NULL,
    username TEXT NOT NULL,
    user_id TEXT NOT NULL,
    nickname TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform_id, username)
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._db: aiosqlite.Connection | None = None
        self._sections: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._blacklist: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self._curfews: dict[tuple[str, str], dict[str, Any]] = {}
        self._groups: dict[tuple[str, str], dict[str, Any]] = {}
        self._chats: dict[tuple[str, str], dict[str, Any]] = {}
        self._users: dict[tuple[str, str], tuple[str, str]] = {}
        self._settings: dict[str, Any] = dict(SETTING_DEFAULTS)
        # 插件配置（AstrBotConfig）；有它时全局设置以它为准
        self.config: Any = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("数据库尚未打开")
        return self._db

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 每条语句单独生效：任务在中途被取消时，不会留下没提交的事务锁住账本
        self._db = await aiosqlite.connect(self.path, isolation_level=None)
        await self.db.execute("PRAGMA journal_mode=WAL")
        await self.db.executescript(_TABLES)
        columns = {row[1] for row in await self._rows("PRAGMA table_info(curfews)")}
        if "hold" not in columns:
            await self.db.execute("ALTER TABLE curfews ADD COLUMN hold INTEGER")
            await self.db.execute(
                "ALTER TABLE curfews ADD COLUMN hold_until INTEGER NOT NULL DEFAULT 0"
            )
        await self.db.execute(
            # 忽略过的和被平台拦下的要一直记着，否则平台上还在的会重新出现、重复通知
            "DELETE FROM requests WHERE created_at < ? AND status != 'ignored'"
            " AND json_extract(data, '$.filtered') IS NULL",
            (int(time.time()) - REQUEST_TTL,),
        )
        await self.db.execute(
            "DELETE FROM chats WHERE last_seen < ?", (int(time.time()) - CHAT_TTL,)
        )
        await self._load()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def _rows(self, sql: str, args: tuple = ()) -> list[tuple]:
        async with self.db.execute(sql, args) as cursor:
            return [tuple(row) for row in await cursor.fetchall()]

    async def _load(self) -> None:
        for pid, scope, section, raw in await self._rows(
            "SELECT platform_id, scope, section, data FROM sections"
        ):
            if section in SECTIONS:
                self._sections[(pid, scope, section)] = clean_section(
                    section, json.loads(raw), strict=False
                )
        for pid, scope, uid, reason, created in await self._rows(
            "SELECT platform_id, scope, user_id, reason, created_at FROM blacklist"
        ):
            self._blacklist.setdefault((pid, scope), {})[uid] = {
                "reason": reason,
                "created_at": created,
            }
        for pid, gid, start, end, active, hold, until in await self._rows(
            "SELECT platform_id, group_id, start_time, end_time, active, hold,"
            " hold_until FROM curfews"
        ):
            self._curfews[(pid, gid)] = {
                "start": start,
                "end": end,
                "active": bool(active),
                "hold": None if hold is None else bool(hold),
                "until": until,
            }
        for pid, gid, raw, seen in await self._rows("SELECT * FROM groups"):
            self._groups[(pid, gid)] = {**json.loads(raw), "last_seen": seen}
        for pid, uid, name, paused, seen in await self._rows(
            "SELECT platform_id, user_id, name, paused_until, last_seen FROM chats"
        ):
            self._chats[(pid, uid)] = {
                "name": name,
                "paused": paused,
                "last_seen": seen,
            }
        for pid, name, uid, nick in await self._rows("SELECT * FROM usernames"):
            self._users[(pid, name)] = (uid, nick)
        for key, raw in await self._rows("SELECT key, value FROM settings"):
            if key in SETTING_DEFAULTS:
                self._settings[key] = json.loads(raw)

    # ---------- 全局设置 ----------

    def settings(self) -> dict[str, Any]:
        if self.config is None:
            return dict(self._settings)
        values = {}
        for key, (group, name) in SETTING_PATHS.items():
            section = self.config.get(group)
            if isinstance(section, dict) and name in section:
                values[key] = section[name]
        return clean_settings(values)

    async def save_settings(self, values: dict[str, Any]) -> None:
        values = {k: v for k, v in values.items() if k in SETTING_DEFAULTS}
        if self.config is not None:
            for key, value in values.items():
                group, name = SETTING_PATHS[key]
                section = self.config.get(group)
                if not isinstance(section, dict):
                    section = self.config[group] = {}
                section[name] = value
            self.config.save_config()
            return
        await self.db.executemany(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            [(k, json.dumps(v)) for k, v in values.items()],
        )
        self._settings.update(values)

    # ---------- 配置分区 ----------

    def section(self, pid: str, gid: str, section: str) -> dict[str, Any]:
        """返回某群或私聊生效的分区配置（副本）：自己 → 平台默认 → 内置默认。"""
        data = self._sections.get((pid, gid, section)) if gid else None
        if data is None:
            data = self._sections.get((pid, DEFAULT_SCOPE, section))
        return copy.deepcopy(data) if data is not None else default_section(section)

    def peek(self, pid: str, gid: str, section: str) -> dict[str, Any]:
        """同 section，但返回内部对象供高频只读使用，调用方不得修改。"""
        return (
            self._sections.get((pid, gid, section))
            or self._sections.get((pid, DEFAULT_SCOPE, section))
            or default_section(section)
        )

    def own_sections(self, pid: str, scope: str) -> set[str]:
        """返回该群、私聊（或平台默认）单独保存过的分区。"""
        return {s for p, g, s in self._sections if p == pid and g == scope}

    async def save_section(
        self, pid: str, scope: str, section: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        cleaned = clean_section(section, data)
        await self.db.execute(
            "INSERT OR REPLACE INTO sections VALUES (?,?,?,?,?)",
            (
                pid,
                scope,
                section,
                json.dumps(cleaned, ensure_ascii=False),
                int(time.time()),
            ),
        )
        self._sections[(pid, scope, section)] = cleaned
        return copy.deepcopy(cleaned)

    async def set_field(
        self, pid: str, gid: str, section: str, key: str, value: Any
    ) -> Any:
        """修改一个字段；群原本跟随默认时，会以当前生效值为底独立保存。"""
        data = self.section(pid, gid, section)
        data[key] = value
        return (await self.save_section(pid, gid, section, data))[key]

    async def drop_section(self, pid: str, scope: str, section: str | None) -> None:
        """删除单独配置，使其重新跟随上一级；section 为 None 时删除全部分区。"""
        if section is None:
            await self.db.execute(
                "DELETE FROM sections WHERE platform_id=? AND scope=?", (pid, scope)
            )
        else:
            await self.db.execute(
                "DELETE FROM sections WHERE platform_id=? AND scope=? AND section=?",
                (pid, scope, section),
            )
        for key in [
            k
            for k in self._sections
            if k[0] == pid and k[1] == scope and section in (None, k[2])
        ]:
            del self._sections[key]

    async def drop_all(
        self, pid: str, sections: Collection[str], chats: bool = False
    ) -> None:
        """让某个平台实例的所有群（或所有私聊）的这些分区恢复跟随平台默认。"""
        keys = [
            k
            for k in self._sections
            if k[0] == pid
            and k[1]
            and k[1].startswith(CHAT_PREFIX) == chats
            and k[2] in sections
        ]
        await self.db.executemany(
            "DELETE FROM sections WHERE platform_id=? AND scope=? AND section=?", keys
        )
        for key in keys:
            self._sections.pop(key, None)

    async def copy_defaults(self, source: str, target: str) -> None:
        for section in COPIED:
            data = self._sections.get((source, DEFAULT_SCOPE, section))
            if data is None:
                await self.drop_section(target, DEFAULT_SCOPE, section)
            else:
                # 频道 ID 只在原平台有意义
                data = copy.deepcopy(data)
                if "channel" in data:
                    data["channel"] = ""
                await self.save_section(target, DEFAULT_SCOPE, section, data)

    def iter_sections(self):
        for (pid, scope, section), data in self._sections.items():
            yield pid, scope, section, data

    # ---------- 黑名单 ----------

    def blacklist(self, pid: str, scope: str) -> dict[str, dict[str, Any]]:
        return copy.deepcopy(self._blacklist.get((pid, scope), {}))

    def is_blocked(self, pid: str, gid: str, uid: str) -> bool:
        return uid in self._blacklist.get((pid, gid), {}) or uid in self._blacklist.get(
            (pid, DEFAULT_SCOPE), {}
        )

    def listed(self, pid: str, scope: str, value: str) -> bool:
        return value in self._blacklist.get((pid, scope), {})

    async def ban(self, pid: str, scope: str, value: str, reason: str) -> None:
        """以后拒绝这个人或群：加进黑名单，并从白名单移除。"""
        await self.block(pid, scope, value, reason)
        await self.unblock(pid, WHITE_SCOPES[scope], value)

    async def block(self, pid: str, scope: str, uid: str, reason: str = "") -> bool:
        entries = self._blacklist.setdefault((pid, scope), {})
        if uid in entries:
            return False
        now = int(time.time())
        await self.db.execute(
            "INSERT OR REPLACE INTO blacklist VALUES (?,?,?,?,?)",
            (pid, scope, uid, reason, now),
        )
        entries[uid] = {"reason": reason, "created_at": now}
        return True

    async def unblock(self, pid: str, scope: str, uid: str) -> bool:
        entries = self._blacklist.get((pid, scope), {})
        if uid not in entries:
            return False
        await self.db.execute(
            "DELETE FROM blacklist WHERE platform_id=? AND scope=? AND user_id=?",
            (pid, scope, uid),
        )
        entries.pop(uid, None)
        return True

    # ---------- 宵禁 ----------

    # 一条记录包含每日时段（start/end，可以为空）和指令造成的临时状态：
    # hold 为 True 是「开启宵禁」，False 是「关闭宵禁」跳过本次，None 为没有；
    # until 是 hold 失效的时间戳，0 表示一直有效。

    def curfews(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [(p, g, dict(v)) for (p, g), v in self._curfews.items()]

    def curfew(self, pid: str, gid: str) -> dict[str, Any] | None:
        data = self._curfews.get((pid, gid))
        return dict(data) if data else None

    def schedule(self, pid: str, gid: str) -> dict[str, Any] | None:
        """只在设了每日时段时返回，供页面显示。"""
        data = self._curfews.get((pid, gid))
        return dict(data) if data and data["start"] else None

    async def save_curfew(
        self,
        pid: str,
        gid: str,
        start: str,
        end: str,
        active: bool,
        hold: bool | None = None,
        until: int = 0,
    ) -> None:
        await self.db.execute(
            "INSERT OR REPLACE INTO curfews (platform_id, group_id, start_time,"
            " end_time, active, hold, hold_until) VALUES (?,?,?,?,?,?,?)",
            (
                pid,
                gid,
                start,
                end,
                int(active),
                None if hold is None else int(hold),
                until,
            ),
        )
        self._curfews[(pid, gid)] = {
            "start": start,
            "end": end,
            "active": active,
            "hold": hold,
            "until": until,
        }

    async def delete_curfew(self, pid: str, gid: str) -> None:
        await self.db.execute(
            "DELETE FROM curfews WHERE platform_id=? AND group_id=?", (pid, gid)
        )
        self._curfews.pop((pid, gid), None)

    # ---------- 已知群 ----------

    def groups(self, pid: str) -> dict[str, dict[str, Any]]:
        return {
            g: copy.deepcopy(data) for (p, g), data in self._groups.items() if p == pid
        }

    def group(self, pid: str, gid: str) -> dict[str, Any]:
        return copy.deepcopy(self._groups.get((pid, gid), {}))

    async def touch_group(self, pid: str, gid: str, **info: Any) -> None:
        """合并更新已知群信息；内容没变且一小时内写过时不落库。"""
        now = int(time.time())
        old = self._groups.get((pid, gid), {})
        new = {k: v for k, v in old.items() if k != "last_seen"}
        new.update({k: v for k, v in info.items() if v not in (None, "")})
        if self_id := info.get("self_id"):
            known = old.get("self_ids", [])
            if self_id not in known:
                new["self_ids"] = [*known, self_id][-10:]
        # 当前机器人和频道会随消息来回变，只更新内存，跟着其他变化一起落库
        changed = any(
            new.get(k) != old.get(k)
            for k in new
            if k not in ("self_id", "channel_id") or k not in old
        )
        if not changed and now - old.get("last_seen", 0) < 3600:
            old.update(new)
            return
        self._groups[(pid, gid)] = {**new, "last_seen": now}
        await self.db.execute(
            "INSERT OR REPLACE INTO groups VALUES (?,?,?,?)",
            (pid, gid, json.dumps(new, ensure_ascii=False), now),
        )

    async def forget_group(self, pid: str, gid: str) -> None:
        """删除一个群的全部数据。"""
        await self.drop_section(pid, gid, None)
        await self.delete_curfew(pid, gid)
        await self.db.execute(
            "DELETE FROM blacklist WHERE platform_id=? AND scope=?", (pid, gid)
        )
        await self.db.execute(
            "DELETE FROM groups WHERE platform_id=? AND group_id=?", (pid, gid)
        )
        await self.db.execute(
            "DELETE FROM requests WHERE platform_id=? AND group_id=?", (pid, gid)
        )
        self._blacklist.pop((pid, gid), None)
        self._groups.pop((pid, gid), None)

    def stored_group_ids(self, pid: str) -> set[str]:
        """有任何已存数据的群，用来在机器人离线时仍能列出它们。"""
        ids = {
            g for p, g, _ in self._sections if p == pid and g and not g.startswith("*")
        }
        ids |= {
            g
            for (p, g), rows in self._blacklist.items()
            if p == pid and g and rows and not g.startswith("*")
        }
        ids |= {g for p, g in self._curfews if p == pid}
        ids |= {g for p, g in self._groups if p == pid}
        return ids

    def known_platforms(self) -> set[str]:
        return (
            {k[0] for k in self._sections}
            | {k[0] for k in self._groups}
            | {k[0] for k in self._chats}
            | {k[0] for k in self._curfews}
            | {k[0] for k, entries in self._blacklist.items() if entries}
        )

    # ---------- 已知私聊 ----------

    def chats(self, pid: str) -> dict[str, dict[str, Any]]:
        """私聊过机器人的人，以及单独设置过的人。"""
        result = {u: dict(data) for (p, u), data in self._chats.items() if p == pid}
        for p, scope, _ in self._sections:
            if p == pid and scope.startswith(CHAT_PREFIX):
                result.setdefault(scope.removeprefix(CHAT_PREFIX), {})
        return result

    def paused_until(self, pid: str, uid: str) -> int:
        """暂停回应到什么时候；没有暂停时为 0。"""
        until = self._chats.get((pid, uid), {}).get("paused", 0)
        return until if until > time.time() else 0

    async def touch_chat(
        self, pid: str, uid: str, name: str = "", paused: int | None = None
    ) -> None:
        """更新已知私聊；内容没变且一小时内写过时不落库。"""
        now = int(time.time())
        old = self._chats.get((pid, uid), {})
        new = {
            "name": name or old.get("name", ""),
            "paused": old.get("paused", 0) if paused is None else paused,
        }
        if (
            now - old.get("last_seen", 0) < 3600
            and new["name"] == old["name"]
            and new["paused"] == old["paused"]
        ):
            return
        # 在页面上恢复回应不算对方来过
        seen = old.get("last_seen", now) if paused == 0 else now
        self._chats[(pid, uid)] = {**new, "last_seen": seen}
        await self.db.execute(
            "INSERT OR REPLACE INTO chats (platform_id, user_id, name, paused_until,"
            " last_seen) VALUES (?,?,?,?,?)",
            (pid, uid, new["name"], new["paused"], seen),
        )

    async def forget_chat(self, pid: str, uid: str) -> None:
        await self.drop_section(pid, chat_scope(uid), None)
        await self.db.execute(
            "DELETE FROM chats WHERE platform_id=? AND user_id=?", (pid, uid)
        )
        self._chats.pop((pid, uid), None)

    # ---------- 申请 ----------

    async def save_request(
        self, pid: str, flag: str, gid: str, data: dict[str, Any]
    ) -> None:
        """保存一条待处理的申请；同一个人重新提交的，旧的那条就作废。"""
        keys = ("user_id",)
        if gid == CONTACT_SCOPE:
            keys = ("user_id", "kind", "target", "self_id")
        await self.settle_requests(pid, gid, **{k: data.get(k) for k in keys})
        await self.db.execute(
            "INSERT OR REPLACE INTO requests VALUES (?,?,?,?,?,?)",
            (
                pid,
                flag,
                gid,
                json.dumps(data, ensure_ascii=False),
                "",
                int(time.time()),
            ),
        )

    async def add_filtered(
        self, pid: str, flag: str, gid: str, data: dict[str, Any], created: int
    ) -> None:
        """记下一条被平台拦下的申请；见过的（包括处理过、忽略过的）不再添加。"""
        raw = json.dumps({**data, "filtered": True}, ensure_ascii=False)
        await self.db.execute(
            "INSERT OR IGNORE INTO requests VALUES (?,?,?,?,?,?)",
            (pid, flag, gid, raw, "", created),
        )

    async def forget_request(self, pid: str, flag: str) -> None:
        await self.db.execute(
            "DELETE FROM requests WHERE platform_id=? AND flag=?", (pid, flag)
        )

    async def mark_notified(self, pid: str, flag: str) -> None:
        await self.db.execute(
            "UPDATE requests SET data=json_set(data, '$.notified', 1)"
            " WHERE platform_id=? AND flag=?",
            (pid, flag),
        )

    async def pending_requests(
        self, pid: str, gid: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT flag, group_id, data, created_at FROM requests WHERE platform_id=? AND status=''"
        args: tuple = (pid,)
        if gid is not None:
            sql += " AND group_id=?"
            args = (pid, gid)
        rows = await self._rows(sql + " ORDER BY created_at DESC LIMIT 200", args)
        return [
            {**json.loads(raw), "flag": flag, "group_id": g, "created_at": created}
            for flag, g, raw, created in rows
        ]

    async def is_pending(self, pid: str, flag: str) -> bool:
        sql = "SELECT 1 FROM requests WHERE platform_id=? AND flag=? AND status=''"
        return bool(await self._rows(sql, (pid, flag)))

    async def settle_requests(self, pid: str, gid: str, **fields: Any) -> None:
        """关掉字段都相符的待处理申请：已经有了新的，或者在别处处理过了。"""
        for row in await self.pending_requests(pid, gid):
            if all(row.get(key) == value for key, value in fields.items()):
                await self.close_request(pid, row["flag"], "settled")

    async def close_request(self, pid: str, flag: str, status: str) -> None:
        await self.db.execute(
            "UPDATE requests SET status=? WHERE platform_id=? AND flag=?",
            (status, pid, flag),
        )

    # ---------- 广播 ----------

    async def add_broadcast(self, record: dict[str, Any], keep: int) -> int:
        """记一轮新的广播并返回编号，每个机器人账号只留最近 keep 轮。"""
        key = (record["platform_id"], record["bot_id"])
        cursor = await self.db.execute(
            "INSERT INTO broadcasts (platform_id, bot_id, data) VALUES (?,?,?)",
            (*key, json.dumps(record)),
        )
        await self.db.execute(
            "DELETE FROM broadcasts WHERE platform_id=? AND bot_id=? AND id NOT IN"
            " (SELECT id FROM broadcasts WHERE platform_id=? AND bot_id=?"
            " ORDER BY id DESC LIMIT ?)",
            (*key, *key, keep),
        )
        return int(cursor.lastrowid or 0)

    async def save_broadcast(self, record: dict[str, Any]) -> None:
        await self.db.execute(
            "UPDATE broadcasts SET data=? WHERE id=?",
            (json.dumps(record), record["id"]),
        )

    async def broadcasts(self, pid: str, bot_id: str = "") -> list[dict[str, Any]]:
        """保留的广播记录，新的在前；不写账号时是这个平台的全部。"""
        where, args = ("", (pid,)) if not bot_id else (" AND bot_id=?", (pid, bot_id))
        rows = await self._rows(
            "SELECT id, data FROM broadcasts WHERE platform_id=?"
            f"{where} ORDER BY id DESC",
            args,
        )
        return [{**json.loads(raw), "id": key} for key, raw in rows]

    # ---------- 用户名 ----------

    async def remember_user(
        self, pid: str, username: str, uid: str, nickname: str = ""
    ) -> None:
        key = (pid, username.lower())
        if not username or not uid or self._users.get(key) == (uid, nickname):
            return
        self._users[key] = (uid, nickname)
        await self.db.execute(
            "INSERT OR REPLACE INTO usernames VALUES (?,?,?,?)",
            (pid, username.lower(), uid, nickname),
        )

    def find_user(self, pid: str, username: str) -> tuple[str, str] | None:
        return self._users.get((pid, username.lstrip("@").lower()))
