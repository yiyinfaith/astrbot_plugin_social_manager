"""沙盒的默认值和名称。"""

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
# 始终不保存的：CUA 和 Shipyard 在沙盒里的运行文件，每个沙盒都不同，恢复到新沙盒会出错；
# Shipyard Neo 的浏览器目录，属于 root，里面也没有登录状态；以及插件自己的临时文件
FIXED_EXCLUDES = [
    "/.cua",
    "/.bay_env.sh",
    "/.browser",
    "/.social-tmp",
    ".social-part-*",
]

# 收费项目
RUN, CREATE, STORE, UPLOAD, DOWNLOAD = "run", "create", "store", "upload", "download"
KINDS = {
    RUN: "运行时长",
    CREATE: "沙盒创建",
    STORE: "文件存储",
    UPLOAD: "文件上传",
    DOWNLOAD: "文件下载",
}
# 用量记录里的来源，和模型的提供商 ID 区分开
USAGE_PREFIX = "cua:"

# 沙盒状态
CREATING, RUNNING, PAUSED, LOST = "creating", "running", "paused", "lost"
# 里面的内容已经不需要，正在删
REMOVING = "removing"
STATES = {
    CREATING: "创建中",
    RUNNING: "运行中",
    PAUSED: "已停止",
    LOST: "已丢失",
    REMOVING: "删除中",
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
    "astrbot_execute_python",
    "astrbot_shell_session",
    "astrbot_cua_screenshot",
    "astrbot_cua_mouse_click",
    "astrbot_cua_keyboard_type",
    "astrbot_execute_browser",
    "astrbot_execute_browser_batch",
    "astrbot_run_browser_skill",
    "astrbot_get_execution_history",
    "astrbot_annotate_execution",
    "astrbot_create_skill_payload",
    "astrbot_get_skill_payload",
    "astrbot_create_skill_candidate",
    "astrbot_list_skill_candidates",
    "astrbot_evaluate_skill_candidate",
    "astrbot_promote_skill_candidate",
    "astrbot_list_skill_releases",
    "astrbot_rollback_skill_release",
    "astrbot_sync_skill_release",
)


class CuaError(Exception):
    """沙盒操作失败的原因，会显示在页面和对话里。"""


class CuaDenied(CuaError):
    """会话现在不能使用沙盒。"""


class Starting(CuaError):
    """要启动几分钟，已经放到后台。"""


class Gone(CuaError):
    """沙盒已经不在了，里面没保存的内容也没了。"""


class Elsewhere(CuaError):
    """沙盒在另一个服务里，按 AstrBot 现在的配置找不到它。"""


def size_text(size: float) -> str:
    """字节数写成好认的样子。"""
    for unit in ("B", "KiB", "MiB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} GiB"
