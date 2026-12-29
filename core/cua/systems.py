"""沙盒里的几种系统：文件名和路径的规则、默认不保存的内容。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

# Windows 和 Android 的共享存储都不允许的字符
FORBIDDEN = frozenset('<>:"\\|?*') | {chr(x) for x in range(32)}
RESERVED = {"con", "prn", "aux", "nul"} | {
    f"{name}{i}" for name in ("com", "lpt") for i in range(1, 10)
}
CHROMIUM_CACHES = [
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "Service Worker/CacheStorage",
    "Service Worker/ScriptCache",
]
SHARED_CACHES = [
    "GrShaderCache",
    "ShaderCache",
    "GraphiteDawnCache",
    "component_crx_cache",
    "extensions_crx_cache",
]


def _chromium(folders: Iterable[str]) -> list[str]:
    """浏览器数据目录里的缓存。"""
    rules = []
    for folder in folders:
        rules += [f"/{folder}/*/{x}" for x in CHROMIUM_CACHES]
        rules += [f"/{folder}/{x}" for x in SHARED_CACHES]
    return rules


@dataclass(frozen=True)
class System:
    key: str
    label: str
    # 用户的文件在哪里，写在页面上
    home: str = "主目录"
    # 固定不保存的，写法和「保存排除项」相同
    excludes: list[str] = field(default_factory=list)
    # 目录 -> 里面只保存哪些；其余的是系统和程序自己的数据，每次启动都会变
    only: dict[str, list[str]] = field(default_factory=dict)
    # 自带 python3，AstrBot 往里面放技能时要用
    python: bool = True
    # 能不能放链接、可执行等权限、只有大小写不同的文件名、任意字符的文件名
    links: bool = True
    modes: bool = True
    cased: bool = True
    loose: bool = True

    def refused(self, rows: Iterable[Any]) -> set[str]:
        """放不进这种系统的文件；会话换过系统时才会有，保留以前存的那份。"""
        if self.links and self.cased and self.loose:
            return set()
        bad: set[str] = set()
        seen: dict[str, str] = {}
        for row in sorted(rows, key=lambda x: x.path):
            path, folder = row.path, row.path.rpartition("/")[0]
            if (
                folder in bad
                or (row.kind == "l" and not self.links)
                or (not self.loose and not all(map(_plain, path.split("/"))))
                or (not self.cased and seen.setdefault(path.casefold(), path) != path)
            ):
                bad.add(path)
        return bad


def _plain(name: str) -> bool:
    if FORBIDDEN & set(name) or name[-1] in ". ":
        return False
    return name.partition(".")[0].casefold() not in RESERVED


_MAC_BROWSERS = [
    "Application Support/Google/Chrome",
    "Application Support/Chromium",
    "Application Support/Microsoft Edge",
    "Application Support/BraveSoftware/Brave-Browser",
    "Application Support/Firefox",
]
_WINDOWS_BROWSERS = [
    "Google/Chrome/User Data",
    "Chromium/User Data",
    "Microsoft/Edge/User Data",
    "BraveSoftware/Brave-Browser/User Data",
]

LINUX = System("linux", "Linux")
MACOS = System(
    "macos",
    "macOS",
    excludes=[
        "/.Trash",
        "/.CFUserTextEncoding",
        ".DS_Store",
        *_chromium(f"Library/{x}" for x in _MAC_BROWSERS[:4]),
    ],
    # 钥匙串不保存：换到新的系统里打不开，还会一直弹窗要密码
    only={"Library": _MAC_BROWSERS},
    cased=False,
)
WINDOWS = System(
    "windows",
    "Windows",
    home="用户目录",
    excludes=[
        # .NET 程序运行时自己写的
        "/AppData/Local/Microsoft/CLR_*",
        # CUA 自己的
        "/.cua*",
        "/NTUSER.DAT*",
        "/ntuser.*",
        "/MicrosoftEdgeBackups",
        "desktop.ini",
        "Thumbs.db",
        "lockfile",
        *_chromium(f"AppData/Local/{x}" for x in _WINDOWS_BROWSERS),
    ],
    only={
        "AppData/Local": _WINDOWS_BROWSERS,
        "AppData/LocalLow": [],
        # 浏览器用 Protect 里的密钥加密登录状态
        "AppData/Roaming/Microsoft": ["Protect"],
    },
    links=False,
    python=False,
    modes=False,
    cased=False,
    loose=False,
)
ANDROID = System(
    "android",
    "Android",
    home="/sdcard",
    excludes=["/Android", ".thumbnails", ".trashed-*", ".pending-*"],
    links=False,
    python=False,
    modes=False,
    cased=False,
    loose=False,
)
SYSTEMS = {x.key: x for x in (LINUX, MACOS, WINDOWS, ANDROID)}


def system_of(name: str) -> System | None:
    """按 AstrBot 配置里的系统类型查找；不认识的为空。"""
    name = (name or "linux").strip().lower()
    return SYSTEMS.get({"darwin": "macos"}.get(name, name))
