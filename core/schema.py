"""群和私聊配置的分区、字段、默认值与清洗规则。

每个群、每个私聊的配置由若干「分区」组成，每个分区独立决定是跟随平台默认还是使用
自己的一份。
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any

from .commands import COMMANDS

PLUGIN_NAME = "astrbot_plugin_social_manager"

LEVELS = ("超管", "群主", "管理员", "高等级成员", "成员")

BAN_TIME_MAX = 30 * 86400

# 收到好友申请、群邀请时怎么办
MANUAL, AUTO_AGREE, AUTO_REJECT, IGNORE = "人工审核", "自动同意", "自动拒绝", "不处理"
CONTACT_MODES = (MANUAL, AUTO_AGREE, AUTO_REJECT, IGNORE)

# 会话的收费方式
FREE, BY_USAGE, BY_DAY = "免费", "按用量", "按天"
BILLING_MODES = (FREE, BY_USAGE, BY_DAY)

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
        "switch": _b(False, "进群审核"),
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
    "perms": {
        "level_threshold": _i(50, 0, 1000, "高等级成员阈值"),
        "items": Field("perms", {}, "指令权限"),
    },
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
        "ban_time": _i(0, 0, BAN_TIME_MAX, "被禁言多久就退群"),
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
)
CHAT_SECTIONS = ("chat", "chat_guard", "chat_perms", "chat_billing")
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
    "perms": "指令权限",
    "billing": "价格",
    "chat": "私聊回应",
    "chat_guard": "违禁与刷屏",
    "chat_perms": "指令权限",
    "chat_billing": "价格",
    "audit": "申请审批",
    "alert": "机器人动态",
    "inspect": "抽查聊天记录",
    "access": "申请名单",
    "usable": "使用名单",
    "refuse": "不可使用时的提示",
    "persona": "人格资料",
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
            raise ConfigError(f"{field.label}的选项不对")
        return value
    if kind == "clock":
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value).strip(), re.A)
        if not match or int(match[1]) > 23 or int(match[2]) > 59:
            raise ConfigError(f"{field.label}应为 24 小时制，如 23:00")
        return f"{int(match[1]):02d}:{match[2]}"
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
    return result


def render(template: str, values: dict[str, Any]) -> str:
    """替换占位符，未知的花括号内容原样保留。"""

    def repl(match: re.Match[str]) -> str:
        key = _PLACEHOLDER_ALIASES.get(match.group(1), match.group(1))
        if key in values and key in PLACEHOLDERS:
            return str(values[key])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(repl, template)
