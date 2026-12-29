"""群和私聊配置的分区、字段、默认值与清洗规则。

每个群、每个私聊的配置由若干「分区」组成，每个分区独立决定是跟随平台默认还是使用
自己的一份。
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any

from . import cron
from .commands import COMMANDS
from .stats.options import (
    AUTO,
    CARD_THEMES,
    DAILY,
    DEFAULT_THEME,
    IMAGE,
    KEEP_NONE,
    KEEPS,
    LABELS,
    MBTI,
    MILESTONES,
    MODULES,
    OUTPUTS,
    PUSH_RANGES,
    RANDOM,
    RATIOS,
    REPEATS,
    RESOLUTIONS,
    STYLE_ORDERS,
    THEMES,
    WEEKLY,
    comic_styles,
)

PLUGIN_NAME = "astrbot_plugin_social_manager"

LEVELS = ("超管", "群主", "管理员", "高等级成员", "成员")

BAN_TIME_MAX = 30 * 86400

# 收到好友申请、群邀请时的处理方式
MANUAL, AUTO_AGREE, AUTO_REJECT, IGNORE = "人工审核", "自动同意", "自动拒绝", "不处理"
CONTACT_MODES = (MANUAL, AUTO_AGREE, AUTO_REJECT, IGNORE)

# 会话的收费方式
FREE, BY_USAGE, BY_DAY = "免费", "按用量", "按天"
BILLING_MODES = (FREE, BY_USAGE, BY_DAY)

# 随机评论说说后在哪里说一声
NOTIFY_GROUP, NOTIFY_AUDITOR, NOTIFY_NONE = "当前群", "审批员", "不通知"
ZONE_NOTICES = (NOTIFY_GROUP, NOTIFY_AUDITOR, NOTIFY_NONE)

# 可以按私聊放行的指令；申请审批看的是审批员，不在这里
CHAT_COMMANDS = tuple(
    key for key, c in COMMANDS.items() if c.private and c.category == "好友与群"
)
# 普通用户默认就能在私聊里用的，只涉及查资料，不会动到机器人账号
CHAT_DEFAULT = ("profile",)

# 资料卡片能显示的内容，按这个顺序排列
PROFILE_FIELDS = (
    "QQ号",
    "UID",
    "QID",
    "昵称",
    "备注",
    "群昵称",
    "群头衔",
    "群身份",
    "性别",
    "生日",
    "星座",
    "生肖",
    "年龄",
    "血型",
    "电话",
    "邮箱",
    "家乡",
    "现居",
    "地区",
    "学校",
    "职位",
    "职业",
    "个性标签",
    "风险账号",
    "机器人账号",
    "隐藏QQ等级",
    "特权图标",
    "屏蔽用户",
    "免打扰",
    "特别关心",
    "空间特别关心",
    "自定义状态",
    "企点企业",
    "QQVIP",
    "年VIP",
    "VIP等级",
    "群等级",
    "QQ等级",
    "加群时间",
    "最后发言",
    "注册时间",
    "登录天数",
    "签名",
)
PROFILE_DEFAULT = [x for x in PROFILE_FIELDS if x not in ("UID", "地区")]


@dataclass(frozen=True)
class Field:
    kind: str
    default: Any
    label: str = ""
    low: int = 0
    high: int = 0
    limit: int = 2000
    options: tuple[str, ...] = ()


def _b(default: bool, label: str) -> Field:
    return Field("bool", default, label)


def _i(default: int, low: int, high: int, label: str) -> Field:
    return Field("int", default, label, low, high)


def _f(default: float, low: int, high: int, label: str) -> Field:
    return Field("float", default, label, low, high)


def _t(default: str, label: str, limit: int = 2000) -> Field:
    return Field("text", default, label, limit=limit)


def _w(label: str) -> Field:
    return Field("words", [], label)


# 群和私聊各有一份默认，字段相同
_BILLING = {
    "mode": Field("choice", FREE, "收费方式", options=BILLING_MODES),
    "rate": _f(1, 0, 1000, "倍率"),
    "day_price": _f(0, 0, 1_000_000, "每天的价格"),
    "stop_all": _b(False, "停用全部功能"),
    "notice": _b(True, "提示余额不足或到期"),
    "empty_text": _t(
        "余额不足，充值后才能继续使用。充值请发送：{command} 卡密",
        "余额不足的提示",
        500,
    ),
    "expired_text": _t(
        "已到期，充值后才能继续使用。充值请发送：{command} 卡密", "到期的提示", 500
    ),
}

# 沙盒的权限和容量，群和私聊各有一份默认
_CUA = {
    "enabled": _b(True, "允许使用沙盒"),
    "quota": _f(1, 0, 10_000, "文件容量"),
    "keep_days": _i(7, 1, 3650, "文件保留天数"),
    "forever": _b(False, "永久保留"),
}

SECTIONS: dict[str, dict[str, Field]] = {
    "welcome": {
        "enabled": _b(False, "进群欢迎"),
        "at": _b(True, "欢迎时@新成员"),
        "text": _t("欢迎 {nickname} 加入 {group_name}～", "进群欢迎词"),
        "images": Field("images", [], "欢迎图片"),
        "channel": _t("", "欢迎发送频道", 64),
        "delay": _f(1.5, 0, 60, "欢迎延迟"),
        "mute_time": _i(0, 0, BAN_TIME_MAX, "进群禁言时长"),
    },
    "leave": {
        "enabled": _b(False, "主动退群通知"),
        "text": _t("{nickname}（{user_id}）离开了群聊", "主动退群通知词"),
        "images": Field("images", [], "主动退群图片"),
        "channel": _t("", "主动退群发送频道", 64),
        "block": _b(False, "主动退群拉黑"),
    },
    "kick": {
        "enabled": _b(False, "被踢通知"),
        "text": _t(
            "{nickname}（{user_id}）被 {operator_name} 移出了群聊", "被踢通知词"
        ),
        "images": Field("images", [], "被踢图片"),
        "channel": _t("", "被踢发送频道", 64),
    },
    "join": {
        "min_level": _i(0, 0, 1000, "进群等级门槛"),
        "max_time": _i(3, 0, 100, "进群最大尝试次数"),
        "accept_words": _w("进群白词"),
        "reject_words": _w("进群黑词"),
        "no_match_reject": _b(False, "未命中白词自动拒绝"),
        "reject_word_block": _b(False, "命中黑词自动拉黑"),
        "admin_audit": _b(False, "仅通知bot管理员"),
    },
    "guard": {
        "builtin_ban": _b(False, "启用内置禁词"),
        "custom_ban_words": _w("自定义违禁词"),
        "word_ban_time": _i(360, 0, BAN_TIME_MAX, "禁词禁言时长"),
        "spamming_ban_time": _i(0, 0, BAN_TIME_MAX, "刷屏禁言时长"),
    },
    # 分区名沿用 vote，已保存的随机禁言范围不用迁移
    "vote": {
        "random_ban_time": Field("range", "30~300", "随机禁言范围"),
    },
    "profile": {
        "enter": _b(False, "展示新成员"),
        "leave": _b(False, "展示主动退群的成员"),
        "recall_time": _i(10, 0, 110, "资料卡片撤回时间"),
        "desensitize": _b(True, "手机号打码"),
        "items": Field("picks", PROFILE_DEFAULT, "显示内容", options=PROFILE_FIELDS),
        "protect": _w("保护名单"),
    },
    "album": {
        "name": _t("", "默认相册", 60),
        "show_title": _b(True, "显示等级和头衔"),
    },
    "stats": {
        "enabled": _b(True, "统计发言"),
        "theme": Field("choice", CARD_THEMES[0], "图片样式", options=CARD_THEMES),
        "limit": _i(20, 1, 100, "显示人数"),
        "trend": _b(True, "显示变化"),
        "trend_days": _i(7, 2, 30, "总榜趋势的天数"),
        "titles": _b(False, "AI 头衔"),
        "milestone": _b(False, "发言里程碑"),
        "milestones": Field("numbers", MILESTONES, "里程碑", 1, 10**8, limit=50),
        "reactions": _b(False, "表情回应计入发言"),
        "ignore": _w("不统计的人"),
        "pushes": Field("pushes", [], "定时推送", limit=20),
    },
    "report": {
        "enabled": _b(True, "群分析"),
        "days": _i(1, 1, 7, "分析天数"),
        "min_messages": _i(100, 1, 5000, "最少消息数"),
        "max_messages": _i(1000, 50, 5000, "最多分析的消息数"),
        "modules": Field("picks", list(MODULES), "报告内容", options=MODULES),
        "topics": _i(5, 1, 15, "话题数量"),
        "titles": _i(8, 1, 20, "称号数量"),
        "quotes": _i(5, 1, 15, "金句数量"),
        "auto": _b(False, "定时发送"),
        "times": Field("clocks", ["23:00"], "发送时间", limit=12),
        "incremental": _b(False, "分批分析"),
        "batch": _i(300, 50, 2000, "每批消息数"),
        "output": Field("choice", IMAGE, "报告形式", options=OUTPUTS),
        "theme": Field("choice", DEFAULT_THEME, "图片主题", options=tuple(THEMES)),
        "label": Field("choice", MBTI, "性格标签", options=LABELS),
        "hide_names": _b(False, "隐藏昵称"),
        "persona": _t("", "分析人格", 200),
        "caption": _t("", "附带文字", 500),
        "keep": Field("choice", KEEP_NONE, "另存图片", options=KEEPS),
        "keep_name": _t("", "相册或文件夹", 60),
    },
    "comic": {
        "auto": _b(False, "定时报告后画漫画"),
        "styles": Field("picks", ["classic"], "画风", options=tuple(comic_styles())),
        "order": Field("choice", RANDOM, "多种画风时", options=STYLE_ORDERS),
        "model": _t("", "AIGen 模型", 200),
        "ratio": Field("choice", AUTO, "画面比例", options=RATIOS),
        "resolution": Field("choice", AUTO, "清晰度", options=RESOLUTIONS),
        "persona": _t("", "主角人格", 200),
        "images": Field("images", [], "主角参考图"),
        "keep": Field("choice", KEEP_NONE, "另存图片", options=KEEPS),
        "keep_name": _t("", "相册或文件夹", 60),
    },
    "broadcast": {
        "enabled": _b(True, "接收广播"),
    },
    "perms": {
        "level_threshold": _i(50, 0, 1000, "高等级成员阈值"),
        "items": Field("perms", {}, "指令权限"),
    },
    "cua": _CUA,
    "billing": _BILLING,
    # 以下分区用于私聊
    "chat": {
        "enabled": _b(True, "回应私聊"),
        "friend_only": _b(False, "只回应好友"),
        "quiet": _b(False, "勿扰时段"),
        "start": Field("clock", "23:00", "勿扰开始时间"),
        "end": Field("clock", "07:00", "勿扰结束时间"),
        "text": _t("", "不回应时的提示", 500),
    },
    "chat_guard": {
        "builtin_ban": _b(False, "启用内置禁词"),
        "custom_ban_words": _w("自定义违禁词"),
        "word_ban_time": _i(360, 0, BAN_TIME_MAX, "违禁词暂停时长"),
        "spamming_ban_time": _i(0, 0, BAN_TIME_MAX, "刷屏暂停时长"),
        "notice": _b(True, "告诉对方原因"),
    },
    "chat_perms": {
        "allow": Field(
            "picks", list(CHAT_DEFAULT), "允许使用的指令", options=CHAT_COMMANDS
        ),
    },
    "chat_stats": {
        "enabled": _b(True, "统计发言"),
    },
    "chat_broadcast": {
        "enabled": _b(True, "接收广播"),
    },
    "chat_cua": _CUA,
    "chat_billing": _BILLING,
    # 以下分区属于机器人账号，只在平台一级保存
    "audit": {
        "friend": Field("choice", MANUAL, "好友申请", options=CONTACT_MODES),
        "invite": Field("choice", MANUAL, "群邀请", options=CONTACT_MODES),
        "group": _t("", "审批群", 64),
        "users": _w("审批员"),
        "greet": _t("", "加好友后发送的消息"),
    },
    "alert": {
        "enabled": _b(True, "通知审批员"),
        "reply": _b(True, "在群里回应"),
        "min_size": _i(0, 0, 100000, "最少群人数"),
        "max_size": _i(0, 0, 100000, "最多群人数"),
        "max_groups": _i(0, 0, 100000, "最多加入的群数"),
        "ban_time": _i(0, 0, BAN_TIME_MAX, "禁言退群时长"),
        "mutual": _w("互斥成员"),
        "block_group": _b(True, "被踢后拉黑群"),
        "block_user": _b(True, "被踢后拉黑操作者"),
    },
    "inspect": {
        "count": _i(20, 1, 200, "抽查条数"),
        "batch": _i(40, 1, 100, "每批转发条数"),
        "new_group": _b(False, "自动抽查新群"),
        "delay": _i(30, 0, 3600, "新群抽查延迟"),
    },
    # 加好友、拉机器人进群按哪种名单判断，关着是黑名单
    "access": {
        "users": _b(False, "用户白名单"),
        "groups": _b(False, "群白名单"),
    },
    # 谁能使用机器人，开着是白名单
    "usable": {
        "users": _b(False, "用户白名单"),
        "groups": _b(False, "群白名单"),
    },
    "refuse": {
        "notice": _b(False, "提示不可使用"),
        "text": _t("当前会话不可使用机器人", "不可使用的提示", 500),
    },
    "persona": {
        "sync": _b(False, "切换人格时同步资料"),
        "looks": Field("looks", {}, "人格的昵称和头像"),
    },
    "qzone": {
        "count": _i(3, 1, 20, "看说说的条数"),
        "like": _b(True, "评论时点赞"),
        "post_auto": _b(False, "定时发说说"),
        "post_times": Field("crons", ["30 23 * * *"], "发说说的时间", limit=12),
        "post_days": _i(1, 1, 7, "聊天记录的天数"),
        "post_messages": _i(500, 50, 2000, "聊天记录的条数"),
        "ignore_groups": _w("不取材的群"),
        "comment_auto": _b(False, "定时评论好友的说说"),
        "comment_times": Field("crons", ["0 8 * * *"], "评论的时间", limit=12),
        "comment_max": _i(20, 1, 50, "每次最多查看的说说"),
        "chance": _f(0, 0, 100, "随机评论的概率"),
        "chance_notify": Field(
            "choice", NOTIFY_GROUP, "随机评论后通知", options=ZONE_NOTICES
        ),
        "ignore_users": _w("不自动评论的人"),
        "notify": _b(True, "把定时任务的结果发给审批员"),
    },
}

# 只在平台一级保存的分区
ACCOUNT_SECTIONS = (
    "audit",
    "alert",
    "inspect",
    "access",
    "usable",
    "refuse",
    "persona",
    "qzone",
)
CHAT_SECTIONS = (
    "chat",
    "chat_guard",
    "chat_stats",
    "chat_broadcast",
    "chat_perms",
    "chat_cua",
    "chat_billing",
)
GROUP_SECTIONS = tuple(
    name for name in SECTIONS if name not in ACCOUNT_SECTIONS + CHAT_SECTIONS
)

SECTION_LABELS = {
    "welcome": "入群欢迎",
    "leave": "主动退群",
    "kick": "被踢出群",
    "join": "进群审核",
    "guard": "违禁与刷屏",
    "vote": "禁言",
    "profile": "资料卡片",
    "album": "群相册",
    "stats": "发言统计",
    "report": "群分析",
    "comic": "群漫画",
    "broadcast": "接收广播",
    "perms": "指令权限",
    "cua": "沙盒",
    "billing": "收费",
    "chat": "私聊回应",
    "chat_guard": "违禁与刷屏",
    "chat_stats": "发言统计",
    "chat_broadcast": "接收广播",
    "chat_perms": "指令权限",
    "chat_cua": "沙盒",
    "chat_billing": "收费",
    "audit": "申请审批",
    "alert": "机器人动态",
    "inspect": "抽查聊天记录",
    "access": "申请名单",
    "usable": "使用名单",
    "refuse": "不可使用时的提示",
    "persona": "人格资料",
    "qzone": "自动发说说和评论",
}

# 权限键 -> (名称, 默认等级)。默认等级与原插件一致，只有「撤回」收紧为管理员。
PERMS: dict[str, tuple[str, str]] = {
    "set_group_ban": ("禁言", "管理员"),
    "cancel_group_ban": ("解禁", "管理员"),
    "whole_ban": ("全禁", "管理员"),
    "get_group_shut_list": ("禁言列表", "成员"),
    "set_group_card": ("改名", "管理员"),
    "set_group_special_title": ("改头衔", "管理员"),
    "set_group_special_title_me": ("我要头衔", "成员"),
    "set_group_kick": ("踢了", "管理员"),
    "set_group_block": ("群拉黑 / 拉黑", "管理员"),
    "admin": ("上管 / 下管", "群主"),
    "essence": ("设精 / 移精", "成员"),
    "get_essence_msg_list": ("群精华", "成员"),
    "delete_msg": ("撤回", "管理员"),
    "send_group_notice": ("发布群公告", "管理员"),
    "get_group_notice": ("群公告", "成员"),
    "del_group_notice": ("删除群公告", "管理员"),
    "set_group_portrait": ("设置群头像", "管理员"),
    "set_group_name": ("设置群名", "管理员"),
    "curfew": ("开启宵禁 / 关闭宵禁", "管理员"),
    "approve": ("同意 / 拒绝 / 忽略", "高等级成员"),
    "get_group_member_list": ("群友信息", "成员"),
    "clear_group_member": ("清理群友", "管理员"),
    "upload_group_file": ("上传群文件", "成员"),
    "delete_group_file": ("删除群文件", "管理员"),
    "view_group_file": ("查看群文件", "成员"),
    "upload_group_album": ("上传群相册", "成员"),
    "get_qq_profile": ("盒", "成员"),
    "get_group_list": ("群列表", "超管"),
    "set_group_leave": ("退群", "超管"),
    "get_friend_list": ("好友列表", "超管"),
    "add_friend": ("加好友", "超管"),
    "delete_friend": ("删好友", "超管"),
    "send_contact": ("推荐", "管理员"),
    "get_msg_history": ("抽查", "超管"),
    "set_bot_profile": ("设置bot头像 / 昵称 / 签名 / 状态", "超管"),
    "broadcast": ("广播 / 追加广播 / 撤回广播 / 取消广播", "超管"),
    "zone_view": ("看说说", "成员"),
    "zone_interact": ("赞说说 / 评说说 / 回评", "成员"),
    "zone_manage": ("发说说 / 删说说 / 查看访客", "超管"),
    "speech_rank": ("发言榜 / 查看发言", "成员"),
    "group_report": ("群分析", "管理员"),
    "group_comic": ("群漫画", "管理员"),
}

PLACEHOLDERS = (
    "nickname",
    "user_id",
    "group_name",
    "group_id",
    "member_count",
    "operator_name",
    "operator_id",
    "time",
)
_PLACEHOLDER_ALIASES = {"username": "nickname", "userid": "user_id"}
_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


class ConfigError(ValueError):
    """配置值不合法，消息可以直接展示给用户。"""


def default_section(section: str) -> dict[str, Any]:
    """返回分区的内置默认值副本。"""
    data = {k: copy.deepcopy(f.default) for k, f in SECTIONS[section].items()}
    if section == "perms":
        data["items"] = {k: v[1] for k, v in PERMS.items()}
    return data


def parse_range(value: Any) -> tuple[int, int]:
    """解析 `30~300` 这样的随机禁言范围。"""
    m = re.fullmatch(r"\s*(\d{1,9})\s*(?:[~～\-]\s*(\d{1,9})\s*)?", str(value))
    if not m:
        raise ConfigError("随机禁言范围格式应为 30~300")
    low = int(m.group(1))
    high = int(m.group(2) or low)
    low, high = sorted((low, high))
    if low < 1 or high > BAN_TIME_MAX:
        raise ConfigError("随机禁言范围应在 1 秒到 30 天之间")
    return low, high


def clean_words(value: Any) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[\s,，]+", value)
    if not isinstance(value, (list, tuple, set)):
        raise ConfigError("关键词应为列表")
    result: list[str] = []
    for item in value:
        word = str(item).strip()
        if word and word not in result:
            result.append(word[:100])
    return result[:2000]


def clean_image(value: Any) -> str:
    """图片引用：上传的文件或链接。"""
    ref = str(value or "").strip()
    if ref and not (
        re.match(r"https?://", ref, re.I) or re.fullmatch(r"local:[\w-]+\.\w{2,5}", ref)
    ):
        raise ConfigError("图片只支持上传的文件或 http(s) 链接")
    return ref


def section_images(data: Any) -> list[str]:
    """一个分区里引用的所有图片。"""
    if not isinstance(data, dict):
        return []
    images = data.get("images")
    looks = data.get("looks")
    return [
        *(str(x) for x in (images if isinstance(images, list) else [])),
        *(
            str(look["avatar"])
            for look in (looks.values() if isinstance(looks, dict) else [])
            if isinstance(look, dict) and look.get("avatar")
        ),
    ]


def clean_value(field: Field, value: Any) -> Any:
    """把外部输入转成字段要求的类型，不合法时抛 ConfigError。"""
    kind = field.kind
    if kind == "bool":
        if isinstance(value, bool):
            return value
        raise ConfigError(f"{field.label}应为开或关")
    if kind == "int":
        if isinstance(value, bool):
            raise ConfigError(f"{field.label}应为整数")
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            raise ConfigError(f"{field.label}应为整数") from None
        if not field.low <= number <= field.high:
            raise ConfigError(f"{field.label}应在 {field.low}～{field.high} 之间")
        return number
    if kind == "float":
        try:
            number = float("nan") if isinstance(value, bool) else float(value)
        except (TypeError, ValueError, OverflowError):
            raise ConfigError(f"{field.label}应为数字") from None
        # NaN 和任何数比较都不成立，也会在这里拦下
        if not field.low <= number <= field.high:
            raise ConfigError(f"{field.label}应在 {field.low}～{field.high} 之间")
        return number
    if kind == "text":
        text = str(value or "").replace("\r\n", "\n")
        if len(text) > field.limit:
            raise ConfigError(f"{field.label}不能超过 {field.limit} 个字符")
        return text
    if kind == "choice":
        if value not in field.options:
            raise ConfigError(f"{field.label}的选项无效")
        return value
    if kind == "clock":
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value).strip(), re.A)
        if not match or int(match[1]) > 23 or int(match[2]) > 59:
            raise ConfigError(f"{field.label}应为 24 小时制，如 23:00")
        return f"{int(match[1]):02d}:{match[2]}"
    if kind == "clocks":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{field.label}应为列表")
        one = Field("clock", "", field.label)
        times = sorted({clean_value(one, x) for x in value})
        if len(times) > field.limit:
            raise ConfigError(f"{field.label}最多 {field.limit} 个")
        return times
    if kind == "crons":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{field.label}应为列表")
        try:
            rules = [cron.parse(str(x)).text for x in value if str(x).strip()]
        except cron.CronError as exc:
            raise ConfigError(f"{field.label}：{exc}") from None
        if len(rules) > field.limit:
            raise ConfigError(f"{field.label}最多 {field.limit} 个")
        return list(dict.fromkeys(rules))
    if kind == "numbers":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{field.label}应为列表")
        one = Field("int", 0, field.label, field.low, field.high)
        numbers = sorted({clean_value(one, x) for x in value})
        if len(numbers) > field.limit:
            raise ConfigError(f"{field.label}最多 {field.limit} 个")
        return numbers
    if kind == "pushes":
        return _clean_pushes(field, value)
    if kind == "picks":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{field.label}应为列表")
        # 指令增减后，已保存的旧名称直接忽略
        return [x for x in field.options if x in value]
    if kind == "words":
        return clean_words(value)
    if kind == "range":
        low, high = parse_range(value)
        return f"{low}~{high}"
    if kind == "images":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{field.label}应为列表")
        images: list[str] = []
        for item in value:
            ref = clean_image(item)
            if not ref or ref in images:
                continue
            images.append(ref)
        if len(images) > 20:
            raise ConfigError("每项最多 20 张图片")
        return images
    if kind == "looks":
        if not isinstance(value, dict):
            raise ConfigError(f"{field.label}格式错误")
        looks: dict[str, dict[str, str]] = {}
        for persona, look in list(value.items())[:500]:
            if not isinstance(look, dict):
                raise ConfigError(f"{field.label}格式错误")
            name = " ".join(str(look.get("name") or "").split())
            if len(name) > 60:
                raise ConfigError("机器人昵称不能超过 60 个字符")
            avatar = clean_image(look.get("avatar"))
            if name or avatar:
                looks[str(persona)[:200]] = {"name": name, "avatar": avatar}
        return looks
    if kind == "perms":
        if not isinstance(value, dict):
            raise ConfigError("指令权限格式错误")
        result = {k: v[1] for k, v in PERMS.items()}
        for key, level in value.items():
            if key not in PERMS:
                continue
            if level not in LEVELS:
                raise ConfigError(f"未知的权限等级：{level}")
            result[key] = level
        return result
    raise ConfigError("未知的字段类型")


def _clean_pushes(field: Field, value: Any) -> list[dict[str, Any]]:
    """定时推送的发言榜：[{"time", "every", "day", "range"}]。"""
    if not isinstance(value, (list, tuple)):
        raise ConfigError(f"{field.label}应为列表")
    clock = Field("clock", "", "推送时间")
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ConfigError(f"{field.label}格式错误")
        every = item.get("every", DAILY)
        if every not in REPEATS:
            raise ConfigError("推送周期的选项无效")
        if item.get("range") not in PUSH_RANGES:
            raise ConfigError("推送的时间段无效")
        high = {DAILY: 1, WEEKLY: 7}.get(every, 31)
        day = item.get("day", 1) if every != DAILY else 1
        row = {
            "time": clean_value(clock, item.get("time")),
            "every": every,
            "day": clean_value(Field("int", 1, "推送日期", 1, high), day),
            "range": item["range"],
        }
        if row not in result:
            result.append(row)
    if len(result) > field.limit:
        raise ConfigError(f"{field.label}最多 {field.limit} 条")
    return result


def clean_section(section: str, data: Any, strict: bool = True) -> dict[str, Any]:
    """清洗一个分区；缺少的字段补默认值。

    strict=False 用于读取已存数据：遇到不合法的值退回默认值，而不是让整个群不可用。
    """
    if section not in SECTIONS:
        raise ConfigError(f"未知的配置分区：{section}")
    if not isinstance(data, dict):
        if strict:
            raise ConfigError("配置格式错误")
        data = {}
    result = default_section(section)
    for key, field in SECTIONS[section].items():
        if key not in data:
            continue
        try:
            result[key] = clean_value(field, data[key])
        except ConfigError:
            if strict:
                raise
    if strict and result.get("quiet") and result["start"] == result["end"]:
        raise ConfigError("勿扰时段的开始时间和结束时间不能相同")
    if strict and section == "report":
        if result["auto"] and not result["times"]:
            raise ConfigError("请至少填写一个发送时间")
        if not result["modules"]:
            raise ConfigError("报告内容至少选一项")
        if result["min_messages"] > result["max_messages"]:
            raise ConfigError("最少消息数不能大于最多分析的消息数")
    if strict and "quota" in result and result["quota"] < 0.01:
        raise ConfigError("文件容量不能小于 0.01 GiB")
    if strict and section == "comic" and not result["styles"]:
        raise ConfigError("画风至少选一种")
    if strict and section == "qzone":
        if result["post_auto"] and not result["post_times"]:
            raise ConfigError("请至少填写一个发说说的时间")
        if result["comment_auto"] and not result["comment_times"]:
            raise ConfigError("请至少填写一个评论的时间")
    return result


def render(template: str, values: dict[str, Any]) -> str:
    """替换占位符，未知的花括号内容原样保留。"""

    def repl(match: re.Match[str]) -> str:
        key = _PLACEHOLDER_ALIASES.get(match.group(1), match.group(1))
        if key in values and key in PLACEHOLDERS:
            return str(values[key])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(repl, template)
