"""指令表：注册、帮助、权限和平台能力判断都以它为准。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
    key: str
    name: str
    category: str
    usage: str = ""
    desc: str = ""
    aliases: tuple[str, ...] = ()
    # 需要的平台能力，空表示任何平台都能用；写多个时满足一个即可
    caps: tuple[str, ...] = ()
    # 权限表里的键；空表示不限制
    perm: str = ""
    # 机器人自己至少要有的身份：owner / admin / member
    bot: str = "admin"
    # 对 @ 目标的检查：none 不查；bot 机器人要管得动；both 发指令的人身份也不能比目标低
    check: str = "none"
    # 是否允许私聊使用（仅机器人管理员）
    private: bool = False
    # 参数中的「@群友」可以用引用消息代替
    quote: bool = False

    @property
    def takes_users(self) -> bool:
        """参数里是否有群友；其他指令里的 @ 只是普通文字，不需要去识别。"""
        return "@群友" in self.usage


_C = Command

COMMANDS: dict[str, Command] = {
    c.key: c
    for c in (
        _C("help", "群管帮助", "基础", "", "查看当前平台能用的指令", bot="member"),
        # 成员管理
        _C(
            "ban",
            "禁言",
            "成员管理",
            "[时长] @群友",
            "时长可写 60、10分钟、1小时；不写则随机",
            caps=("mute",),
            perm="set_group_ban",
            check="both",
            quote=True,
        ),
        _C(
            "unban",
            "解禁",
            "成员管理",
            "@群友",
            "解除禁言",
            caps=("mute",),
            perm="cancel_group_ban",
            check="both",
            quote=True,
        ),
        _C(
            "whole_ban",
            "全禁",
            "成员管理",
            "[开|关]",
            "全体禁言，不写参数等于开",
            ("全员禁言",),
            caps=("whole_mute",),
            perm="whole_ban",
        ),
        _C(
            "card",
            "改名",
            "成员管理",
            "<新昵称> @群友",
            "修改群昵称；不 @ 则改自己的，不写昵称则清除",
            caps=("card",),
            perm="set_group_card",
            check="both",
            quote=True,
        ),
        _C(
            "title",
            "改头衔",
            "成员管理",
            "<新头衔> @群友",
            "设置专属头衔，不写头衔则清除",
            ("头衔",),
            caps=("title",),
            perm="set_group_special_title",
            bot="owner",
            quote=True,
        ),
        _C(
            "title_me",
            "申请头衔",
            "成员管理",
            "<新头衔>",
            "给自己设置头衔",
            ("我要头衔",),
            caps=("title",),
            perm="set_group_special_title_me",
            bot="owner",
        ),
        _C(
            "kick",
            "踢了",
            "成员管理",
            "@群友",
            "移出群聊",
            caps=("kick",),
            perm="set_group_kick",
            check="both",
            quote=True,
        ),
        _C(
            "block",
            "群拉黑",
            "成员管理",
            "@群友",
            "移出群聊并加入进群黑名单",
            caps=("kick",),
            perm="set_group_block",
            check="both",
            quote=True,
        ),
        _C(
            "admin_on",
            "上管",
            "成员管理",
            "@群友",
            "设为管理员",
            ("设置管理员",),
            caps=("admin",),
            perm="admin",
            bot="owner",
            quote=True,
        ),
        _C(
            "admin_off",
            "下管",
            "成员管理",
            "@群友",
            "取消管理员",
            ("取消管理员",),
            caps=("admin",),
            perm="admin",
            bot="owner",
            quote=True,
        ),
        _C(
            "members",
            "群友信息",
            "成员管理",
            "",
            "查看成员列表",
            caps=("members",),
            perm="get_group_member_list",
            bot="member",
        ),
        _C(
            "clean",
            "清理群友",
            "成员管理",
            "[未发言天数] [群等级]",
            "列出不活跃成员，确认后移出；默认 30 天、10 级",
            caps=("clean",),
            perm="clear_group_member",
        ),
        # 消息与群资料
        _C(
            "recall",
            "撤回",
            "消息与群资料",
            "[@群友] [数量]",
            "撤回引用的消息，或某人最近几条；都没有则撤回机器人的",
            caps=("recall",),
            perm="delete_msg",
            bot="member",
        ),
        _C(
            "essence_on",
            "设精",
            "消息与群资料",
            "",
            "把引用的消息设为精华；其他平台为置顶",
            ("设为精华",),
            caps=("essence",),
            perm="essence",
        ),
        _C(
            "essence_off",
            "移精",
            "消息与群资料",
            "",
            "取消引用消息的精华或置顶",
            ("移除精华", "取精"),
            caps=("essence",),
            perm="essence",
        ),
        _C(
            "essence_list",
            "群精华",
            "消息与群资料",
            "",
            "查看精华或置顶消息",
            ("查看群精华",),
            caps=("essence",),
            perm="get_essence_msg_list",
            bot="member",
        ),
        _C(
            "notice_send",
            "发布群公告",
            "消息与群资料",
            "<内容>",
            "可附图或引用图片；没有公告功能的平台为发送并置顶",
            caps=("notice",),
            perm="send_group_notice",
        ),
        _C(
            "notice_list",
            "群公告",
            "消息与群资料",
            "",
            "查看公告",
            ("查看群公告",),
            caps=("notice",),
            perm="get_group_notice",
            bot="member",
        ),
        _C(
            "portrait",
            "设置群头像",
            "消息与群资料",
            "<图片>",
            "附上图片，或引用一张图片",
            caps=("portrait",),
            perm="set_group_portrait",
        ),
        _C(
            "group_name",
            "设置群名",
            "消息与群资料",
            "<新群名>",
            "修改群名",
            caps=("group_name",),
            perm="set_group_name",
        ),
        # 群文件
        _C(
            "file_upload",
            "上传群文件",
            "群文件",
            "[文件夹/]<文件名>",
            "引用文件、图片或视频，传到群文件",
            caps=("files",),
            perm="upload_group_file",
            bot="member",
        ),
        _C(
            "file_delete",
            "删除群文件",
            "群文件",
            "<名称或序号>",
            "删除文件或文件夹，文件夹里的写 文件夹/文件",
            caps=("files",),
            perm="delete_group_file",
        ),
        _C(
            "file_view",
            "查看群文件",
            "群文件",
            "[名称或序号]",
            "查看目录或文件详情",
            caps=("files",),
            perm="view_group_file",
            bot="member",
        ),
        # 宵禁
        _C(
            "curfew_on",
            "开启宵禁",
            "宵禁",
            "",
            "立即全体禁言；设了每日时段的到结束时间解除，否则直到关闭宵禁",
            caps=("whole_mute",),
            perm="curfew",
        ),
        _C(
            "curfew_off",
            "关闭宵禁",
            "宵禁",
            "",
            "立即解除全体禁言；在每日时段内时跳过本次",
            caps=("whole_mute",),
            perm="curfew",
        ),
        # 进群审核
        _C(
            "approve",
            "批准",
            "进群审核",
            "",
            "同意进群；引用申请通知，不引用则处理最近一条",
            ("同意进群",),
            caps=("join_request",),
            perm="approve",
            private=True,
        ),
        _C(
            "refuse",
            "驳回",
            "进群审核",
            "[理由]",
            "拒绝进群；引用申请通知，不引用则处理最近一条",
            ("拒绝进群", "不批准"),
            caps=("join_request",),
            perm="approve",
            private=True,
        ),
    )
}


def available(command: Command, caps: frozenset[str]) -> bool:
    """平台能力是否支持这条指令。"""
    return not command.caps or any(cap in caps for cap in command.caps)
