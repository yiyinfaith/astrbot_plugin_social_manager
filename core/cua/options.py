"""CUA 沙盒的默认值和名称。"""

from __future__ import annotations

GIB = 1024**3
MIB = 1024**2

# 固定分块大小；跨会话去重以块为单位
CHUNK = 4 * MIB

# 不保存的内容。以 / 开头的从主目录算起，可以用 * 匹配一级；其余的匹配任意一级的名称
EXCLUDES = [
    "/skills",
    "/.cache",
    "/.npm/_cacache",
    "/.local/share/Trash",
    "/.config/*/*/Cache",
    "/.config/*/*/Code Cache",
    "/.config/*/*/GPUCache",
    "/.config/*/*/DawnGraphiteCache",
    "/.config/*/*/DawnWebGPUCache",
    "/.config/*/*/Service Worker/CacheStorage",
    "/.config/*/*/Service Worker/ScriptCache",
    "/.config/*/GrShaderCache",
    "/.config/*/ShaderCache",
    "/.config/*/GraphiteDawnCache",
    "/.config/*/component_crx_cache",
    "/.config/*/extensions_crx_cache",
    "/.dbus",
    "/.ICEauthority",
    "/.Xauthority",
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
]
EXCLUDES_MAX = 200
# CUA 在沙盒里的运行文件，每个沙盒都不同，恢复到新沙盒会出错，始终不保存
FIXED_EXCLUDES = ["/.cua"]

# 收费项目
RUN, CREATE, STORE, UPLOAD, DOWNLOAD = "run", "create", "store", "upload", "download"
KINDS = {
    RUN: "运行时长",
    CREATE: "创建沙盒",
    STORE: "文件存储",
    UPLOAD: "上传文件",
    DOWNLOAD: "下载文件",
}
# 用量记录里的来源，和模型的提供商 ID 区分开
USAGE_PREFIX = "cua:"

# 沙盒状态
CREATING, RUNNING, PAUSED, LOST = "creating", "running", "paused", "lost"
STATES = {
    CREATING: "创建中",
    RUNNING: "运行中",
    PAUSED: "已停止",
    LOST: "已丢失",
}

# 关掉「允许使用」时，要从大模型那里移除的官方工具
TOOLS = (
    "astrbot_execute_shell",
    "astrbot_execute_ipython",
    "astrbot_upload_file",
    "astrbot_download_file",
    "astrbot_file_read_tool",
    "astrbot_file_write_tool",
    "astrbot_file_edit_tool",
    "astrbot_grep_tool",
    "astrbot_cua_screenshot",
    "astrbot_cua_mouse_click",
    "astrbot_cua_keyboard_type",
)


class CuaError(Exception):
    """沙盒操作失败的原因，会显示在页面和对话里。"""


class CuaDenied(CuaError):
    """会话现在不能使用沙盒。"""


def size_text(size: float) -> str:
    """字节数写成好认的样子。"""
    for unit in ("B", "KiB", "MiB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} GiB"
