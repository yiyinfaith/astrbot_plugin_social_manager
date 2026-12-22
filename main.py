"""社交管理：指令、监听器与大模型工具的注册入口，具体逻辑都在 core 里。"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.api.util import get_astrbot_plugin_data_path

from .core.app import App
from .core.args import parse_duration, parse_switch
from .core.commands import COMMANDS, available
from .core.platforms.base import OpError, is_id, is_ref
from .core.schema import PLUGIN_NAME
from .core.services.billing import is_blocked
from .core.services.schedule import CRON_TOOL
from .core.web import WebApi

# 拉黑、欠费和违禁的消息要赶在所有插件之前拦下
LISTENER_PRIORITY = sys.maxsize

# 工具 -> 用到的指令；当前会话一条都用不了时，不把这个工具给大模型
TOOL_COMMANDS: dict[str, tuple[str, ...]] = {
    "get_group_information": (
        "members",
        "ban_list",
        "album_upload",
        "essence_list",
        "notice_list",
        "file_view",
    ),
    "manage_group_member": (
        "ban",
        "unban",
        "whole_ban",
        "card",
        "title",
        "kick",
        "block",
    ),
    "manage_group": (
        "group_name",
        "portrait",
        "notice_send",
        "notice_delete",
        "essence_on",
        "file_upload",
        "file_delete",
    ),
    "manage_contact": (
        "group_list",
        "friend_list",
        "share",
        "chat_log",
        "friend_add",
        "friend_delete",
        "leave",
    ),
    "get_qq_profile": ("profile",),
    "set_bot_profile": ("bot_name", "bot_signature", "bot_status", "bot_avatar"),
    "group_statistics": ("rank", "rank_me", "report", "comic"),
    "manage_social_feed": (
        "zone_view",
        "zone_like",
        "zone_comment",
        "zone_reply",
        "zone_publish",
        "zone_delete",
        "zone_visitors",
    ),
}


def command(key: str) -> Any:
    """按指令表注册；处理函数必须命名为 cmd_<key>。"""
    item = COMMANDS[key]
    return filter.command(item.name, alias=set(item.aliases))


def flag(value: Any, default: bool = True) -> bool:
    """模型给的布尔参数，可能写成字符串；留空或看不懂时按参数自己的默认值。"""
    if isinstance(value, str):
        parsed = parse_switch(value)
        return default if parsed is None else parsed
    return default if value is None else bool(value)


def seconds(value: Any) -> int | None:
    """模型给的时长，可能是数字、数字字符串或「10分钟」。"""
    if value is None or value == "":
        return None
    if isinstance(value, str) and (parsed := parse_duration(value)) is not None:
        return parsed
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise OpError("禁言时长应为秒数") from None


class SocialManagerPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.app = App(
            context,
            Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME,
            Path(__file__).parent,
            self.html_render,
            __name__,
            config,
        )
        WebApi(self.app).register()

    async def initialize(self) -> None:
        await self.app.start()

    async def terminate(self) -> None:
        await self.app.stop()

    @filter.on_platform_loaded()
    async def attach_platform_events(self) -> None:
        """平台就绪后挂接成员事件"""
        self.app.refresh_ops()

    async def _run(
        self, key: str, event: AstrMessageEvent
    ) -> AsyncGenerator[Any, None]:
        if not self.app.accepts(key, event):
            return
        reply = await self.app.run(key, event)
        if isinstance(reply, list):
            yield event.chain_result(reply)
        elif reply:
            yield event.plain_result(reply)
        # 指令已处理完，不再交给其他插件和大模型
        event.stop_event()

    # ---------- 监听 ----------

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE | filter.EventMessageType.PRIVATE_MESSAGE,
        priority=LISTENER_PRIORITY,
    )
    async def inspect_message(self, event: AstrMessageEvent):
        """进群退群与好友申请等事件、违禁词与刷屏检测、私聊回应规则，以及引用消息时的指令识别"""
        key = await self.app.on_message(event)
        if key:
            async for result in self._run(key, event):
                yield result

    @filter.on_waiting_llm_request(priority=LISTENER_PRIORITY)
    async def check_chat_allowed(self, event: AstrMessageEvent) -> None:
        """会话没余额、到期或不在使用范围内时不开始对话"""
        await self.app.billing.before_chat(event)

    @filter.on_llm_request(priority=LISTENER_PRIORITY)
    async def check_agent_allowed(self, event: AstrMessageEvent, _req: Any) -> None:
        """主对话由 Dify、Coze 等执行器回答时，在发出请求前检查会话能不能用"""
        await self.app.billing.before_agent(event)

    @filter.on_agent_done()
    async def charge_agent(
        self, event: AstrMessageEvent, _context: Any, response: Any
    ) -> None:
        """Dify、Coze 等执行器回答完后按次收费"""
        await self.app.billing.after_agent(event, response)

    @filter.on_plugin_error(priority=LISTENER_PRIORITY)
    async def hide_blocked_error(
        self, event: AstrMessageEvent, _plugin: str, _handler: str, error: Any, _tb: str
    ) -> None:
        """插件因为会话不能用模型而报错时，不再发一遍报错内容"""
        if is_blocked(error):
            event.stop_event()

    @filter.on_decorating_result(priority=LISTENER_PRIORITY)
    async def mute_blocked_result(self, event: AstrMessageEvent) -> None:
        """插件自己发起的调用被拦下时保持安静"""
        self.app.billing.mute(event)

    @filter.on_llm_request()
    async def filter_unavailable_tools(self, event: AstrMessageEvent, req: Any) -> None:
        """移除当前会话不可用的社交工具"""
        tools = getattr(req, "func_tool", None)
        if tools is None:
            return
        ops = self.app.ops_for(event)
        private = self.app.schedule.is_private(event)
        caps: frozenset[str] | None = None
        if ops and not private:
            # 平台没有开放任何管理接口的群（如 QQ 官方机器人的群聊）不提供工具
            caps = ops.caps_for(self.app.schedule.place(ops, event)) or None
        elif ops:
            caps = ops.caps or None
        for name, keys in TOOL_COMMANDS.items():
            usable = [
                COMMANDS[k]
                for k in keys
                if not private or (COMMANDS[k].private and self.app.accepts(k, event))
            ]
            if caps is None or not any(available(c, caps) for c in usable):
                tools.remove_tool(name)

    @filter.on_llm_request()
    async def inject_mention_rules(self, event: AstrMessageEvent, req: Any) -> None:
        """告诉大模型怎么在 QQ 群聊里 @ 群友"""
        await self.app.mention.inject(event, req)

    @filter.on_llm_tool_respond()
    async def remember_task_creator(
        self, _event: AstrMessageEvent, tool: Any, _args: Any, _result: Any
    ) -> None:
        """大模型新建定时任务后，记下是谁创建的"""
        if getattr(tool, "name", "") == CRON_TOOL:
            await self.app.schedule.sync()

    # 要排在把 <md> 块渲染成图片的插件前面
    @filter.on_decorating_result(priority=2)
    async def convert_mentions(self, event: AstrMessageEvent) -> None:
        """把回复里的 [at:QQ号] 转成真实的 @"""
        await self.app.mention.convert(event)

    # ---------- 指令 ----------

    @command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        """查看当前平台能用的指令"""
        async for result in self._run("help", event):
            yield result

    @command("ban")
    async def cmd_ban(self, event: AstrMessageEvent):
        """时长可写 60、10分钟、1小时；不写则随机。用法：禁言 [时长] @群友"""
        async for result in self._run("ban", event):
            yield result

    @command("unban")
    async def cmd_unban(self, event: AstrMessageEvent):
        """解除禁言。用法：解禁 @群友"""
        async for result in self._run("unban", event):
            yield result

    @command("whole_ban")
    async def cmd_whole_ban(self, event: AstrMessageEvent):
        """全体禁言，不写参数等于开。用法：全禁 [开|关]"""
        async for result in self._run("whole_ban", event):
            yield result

    @command("ban_list")
    async def cmd_ban_list(self, event: AstrMessageEvent):
        """查看谁在禁言、什么时候解除"""
        async for result in self._run("ban_list", event):
            yield result

    @command("card")
    async def cmd_card(self, event: AstrMessageEvent):
        """修改群昵称；不 @ 则改自己的，不写昵称则清除。用法：改名 <新昵称> @群友"""
        async for result in self._run("card", event):
            yield result

    @command("title")
    async def cmd_title(self, event: AstrMessageEvent):
        """设置专属头衔，不写头衔则清除。用法：改头衔 <新头衔> @群友"""
        async for result in self._run("title", event):
            yield result

    @command("title_me")
    async def cmd_title_me(self, event: AstrMessageEvent):
        """给自己设置头衔。用法：我要头衔 <新头衔>"""
        async for result in self._run("title_me", event):
            yield result

    @command("kick")
    async def cmd_kick(self, event: AstrMessageEvent):
        """移出群聊。用法：踢了 @群友"""
        async for result in self._run("kick", event):
            yield result

    @command("block")
    async def cmd_block(self, event: AstrMessageEvent):
        """移出群聊并加入进群黑名单。用法：群拉黑 @群友"""
        async for result in self._run("block", event):
            yield result

    @command("admin_on")
    async def cmd_admin_on(self, event: AstrMessageEvent):
        """设为管理员。用法：上管 @群友"""
        async for result in self._run("admin_on", event):
            yield result

    @command("admin_off")
    async def cmd_admin_off(self, event: AstrMessageEvent):
        """取消管理员。用法：下管 @群友"""
        async for result in self._run("admin_off", event):
            yield result

    @command("members")
    async def cmd_members(self, event: AstrMessageEvent):
        """查看成员列表"""
        async for result in self._run("members", event):
            yield result

    @command("clean")
    async def cmd_clean(self, event: AstrMessageEvent):
        """列出不活跃成员，确认后移出；默认 30 天、10 级。用法：清理群友 [未发言天数] [群等级]"""
        async for result in self._run("clean", event):
            yield result

    @command("recall")
    async def cmd_recall(self, event: AstrMessageEvent):
        """撤回引用的消息，或某人最近几条；都没有则撤回机器人的。用法：撤回 [@群友] [数量]"""
        async for result in self._run("recall", event):
            yield result

    @command("essence_on")
    async def cmd_essence_on(self, event: AstrMessageEvent):
        """把引用的消息设为精华；其他平台为置顶"""
        async for result in self._run("essence_on", event):
            yield result

    @command("essence_off")
    async def cmd_essence_off(self, event: AstrMessageEvent):
        """取消引用消息的精华或置顶"""
        async for result in self._run("essence_off", event):
            yield result

    @command("essence_list")
    async def cmd_essence_list(self, event: AstrMessageEvent):
        """查看精华或置顶消息"""
        async for result in self._run("essence_list", event):
            yield result

    @command("notice_send")
    async def cmd_notice_send(self, event: AstrMessageEvent):
        """可附图或引用图片；没有公告功能的平台为发送并置顶。用法：发布群公告 <内容>"""
        async for result in self._run("notice_send", event):
            yield result

    @command("notice_list")
    async def cmd_notice_list(self, event: AstrMessageEvent):
        """查看公告"""
        async for result in self._run("notice_list", event):
            yield result

    @command("notice_delete")
    async def cmd_notice_delete(self, event: AstrMessageEvent):
        """序号见「群公告」，可写多个。用法：删除群公告 <序号>"""
        async for result in self._run("notice_delete", event):
            yield result

    @command("portrait")
    async def cmd_portrait(self, event: AstrMessageEvent):
        """附上图片，或引用一张图片。用法：设置群头像 <图片>"""
        async for result in self._run("portrait", event):
            yield result

    @command("group_name")
    async def cmd_group_name(self, event: AstrMessageEvent):
        """修改群名。用法：设置群名 <新群名>"""
        async for result in self._run("group_name", event):
            yield result

    @command("file_upload")
    async def cmd_file_upload(self, event: AstrMessageEvent):
        """引用文件、图片或视频，传到群文件。用法：上传群文件 [文件夹/]<文件名>"""
        async for result in self._run("file_upload", event):
            yield result

    @command("file_delete")
    async def cmd_file_delete(self, event: AstrMessageEvent):
        """删除文件或文件夹，文件夹里的写 文件夹/文件。用法：删除群文件 <名称或序号>"""
        async for result in self._run("file_delete", event):
            yield result

    @command("file_view")
    async def cmd_file_view(self, event: AstrMessageEvent):
        """查看目录或文件详情。用法：查看群文件 [名称或序号]"""
        async for result in self._run("file_view", event):
            yield result

    @command("curfew_on")
    async def cmd_curfew_on(self, event: AstrMessageEvent):
        """立即全体禁言；设了每日时段的到结束时间解除，否则直到关闭宵禁"""
        async for result in self._run("curfew_on", event):
            yield result

    @command("curfew_off")
    async def cmd_curfew_off(self, event: AstrMessageEvent):
        """立即解除全体禁言；在每日时段内时跳过本次"""
        async for result in self._run("curfew_off", event):
            yield result

    @command("approve")
    async def cmd_approve(self, event: AstrMessageEvent):
        """同意进群、好友申请或群邀请；需要引用通知。用法：同意 [好友备注]"""
        async for result in self._run("approve", event):
            yield result

    @command("refuse")
    async def cmd_refuse(self, event: AstrMessageEvent):
        """拒绝申请；需要引用通知。用法：拒绝 [理由]"""
        async for result in self._run("refuse", event):
            yield result

    @command("ignore")
    async def cmd_ignore(self, event: AstrMessageEvent):
        """不同意也不拒绝，只从待处理里移除，对方不会收到结果；需要引用通知"""
        async for result in self._run("ignore", event):
            yield result

    @command("reject")
    async def cmd_reject(self, event: AstrMessageEvent):
        """拒绝并拉黑申请人，群邀请则拉黑那个群；需要引用通知。用法：拉黑 [理由]"""
        async for result in self._run("reject", event):
            yield result

    @command("group_list")
    async def cmd_group_list(self, event: AstrMessageEvent):
        """查看机器人加入的群"""
        async for result in self._run("group_list", event):
            yield result

    @command("leave")
    async def cmd_leave(self, event: AstrMessageEvent):
        """退出群聊，可写多个或区间，如 1 3-5。用法：退群 <序号|群号>"""
        async for result in self._run("leave", event):
            yield result

    @command("friend_list")
    async def cmd_friend_list(self, event: AstrMessageEvent):
        """查看机器人的好友"""
        async for result in self._run("friend_list", event):
            yield result

    @command("friend_add")
    async def cmd_friend_add(self, event: AstrMessageEvent):
        """发送好友申请；对方设了问题时，验证消息写答案。用法：加好友 <QQ号|@群友> [验证消息] [备注]"""
        async for result in self._run("friend_add", event):
            yield result

    @command("friend_delete")
    async def cmd_friend_delete(self, event: AstrMessageEvent):
        """删除好友，可写多个或区间。用法：删好友 <序号|QQ号|@群友>"""
        async for result in self._run("friend_delete", event):
            yield result

    @command("share")
    async def cmd_share(self, event: AstrMessageEvent):
        """发送名片；不写则随机推荐一个好友或群。用法：推荐 [群号|QQ号|@群友]"""
        async for result in self._run("share", event):
            yield result

    @command("chat_log")
    async def cmd_chat_log(self, event: AstrMessageEvent):
        """转发最近的聊天记录；不写则随机抽一个群。用法：抽查 [群号|QQ号|@群友] [数量]"""
        async for result in self._run("chat_log", event):
            yield result

    @command("profile")
    async def cmd_profile(self, event: AstrMessageEvent):
        """查看 QQ 资料卡片；不写则查自己。用法：盒 [QQ号|@群友]"""
        async for result in self._run("profile", event):
            yield result

    @command("album_upload")
    async def cmd_album_upload(self, event: AstrMessageEvent):
        """引用图片或文字上传；写条数则把引用的和前面的消息拼成截图。用法：上传群相册 [相册名] [条数]"""
        async for result in self._run("album_upload", event):
            yield result

    @command("bot_avatar")
    async def cmd_bot_avatar(self, event: AstrMessageEvent):
        """附上图片，或引用一张图片。用法：设置bot头像 <图片>"""
        async for result in self._run("bot_avatar", event):
            yield result

    @command("bot_name")
    async def cmd_bot_name(self, event: AstrMessageEvent):
        """不写则用当前人格的名字。用法：设置bot昵称 [昵称]"""
        async for result in self._run("bot_name", event):
            yield result

    @command("bot_signature")
    async def cmd_bot_signature(self, event: AstrMessageEvent):
        """修改机器人的签名；Telegram 为简介。用法：设置bot签名 <签名>"""
        async for result in self._run("bot_signature", event):
            yield result

    @command("bot_status")
    async def cmd_bot_status(self, event: AstrMessageEvent):
        """如 忙碌、听歌中；不写则列出能用的状态。用法：设置bot状态 [状态]"""
        async for result in self._run("bot_status", event):
            yield result

    @command("zone_view")
    async def cmd_zone_view(self, event: AstrMessageEvent):
        """查看好友动态或某个人的说说。用法：看说说 [@群友|QQ号] [序号|1~3]"""
        async for result in self._run("zone_view", event):
            yield result

    @command("zone_like")
    async def cmd_zone_like(self, event: AstrMessageEvent):
        """给说说点赞，序号指刚才看过的。用法：赞说说 [@群友|QQ号] [序号|1~3]"""
        async for result in self._run("zone_like", event):
            yield result

    @command("zone_comment")
    async def cmd_zone_comment(self, event: AstrMessageEvent):
        """用大模型评论说说，序号指刚才看过的。用法：评说说 [@群友|QQ号] [序号|1~3]"""
        async for result in self._run("zone_comment", event):
            yield result

    @command("zone_reply")
    async def cmd_zone_reply(self, event: AstrMessageEvent):
        """用大模型回复看过的说说里的一条评论。用法：回评 [说说序号] [评论序号]"""
        async for result in self._run("zone_reply", event):
            yield result

    @command("zone_publish")
    async def cmd_zone_publish(self, event: AstrMessageEvent):
        """发表说说；不写内容则根据最近的群聊写一条。用法：发说说 [内容] [图片]"""
        async for result in self._run("zone_publish", event):
            yield result

    @command("zone_delete")
    async def cmd_zone_delete(self, event: AstrMessageEvent):
        """删除机器人自己的说说，不写则删除最新的一条。用法：删说说 [序号]"""
        async for result in self._run("zone_delete", event):
            yield result

    @command("zone_visitors")
    async def cmd_zone_visitors(self, event: AstrMessageEvent):
        """查看最近谁访问过机器人的空间"""
        async for result in self._run("zone_visitors", event):
            yield result

    @command("broadcast")
    async def cmd_broadcast(self, event: AstrMessageEvent):
        """引用一条消息发到所有群或好友。用法：广播 [群聊|私聊|全部] [强制]"""
        async for result in self._run("broadcast", event):
            yield result

    @command("broadcast_append")
    async def cmd_broadcast_append(self, event: AstrMessageEvent):
        """引用一条消息，发给上一次广播的收件人"""
        async for result in self._run("broadcast_append", event):
            yield result

    @command("broadcast_recall")
    async def cmd_broadcast_recall(self, event: AstrMessageEvent):
        """引用广播的原消息，把发到各处的都撤回"""
        async for result in self._run("broadcast_recall", event):
            yield result

    @command("broadcast_cancel")
    async def cmd_broadcast_cancel(self, event: AstrMessageEvent):
        """停止正在进行的广播"""
        async for result in self._run("broadcast_cancel", event):
            yield result

    @command("rank")
    async def cmd_rank(self, event: AstrMessageEvent):
        """看一段时间里谁发言最多，时间可写今日、本周、近7天或具体日期。用法：发言榜 [时间] [人数]"""
        async for result in self._run("rank", event):
            yield result

    @command("rank_me")
    async def cmd_rank_me(self, event: AstrMessageEvent):
        """查看发言数、排名和里程碑，不写群友就是自己。用法：查看发言 [@群友]"""
        async for result in self._run("rank_me", event):
            yield result

    @command("report")
    async def cmd_report(self, event: AstrMessageEvent):
        """用大模型总结最近的群聊，天数 1～7。用法：群分析 [天数]"""
        async for result in self._run("report", event):
            yield result

    @command("comic")
    async def cmd_comic(self, event: AstrMessageEvent):
        """把最近的话题画成漫画，需要安装 AIGen 插件。用法：群漫画 [画风]"""
        async for result in self._run("comic", event):
            yield result

    @command("recharge")
    async def cmd_recharge(self, event: AstrMessageEvent):
        """在群里给这个群充值；私聊给自己充值，写了群号就给那个群充值。用法：bot充值 <卡密> [群号]"""
        async for result in self._run("recharge", event):
            yield result

    @command("balance")
    async def cmd_balance(self, event: AstrMessageEvent):
        """查看当前会话的余额和剩余天数"""
        async for result in self._run("balance", event):
            yield result

    @command("bill")
    async def cmd_bill(self, event: AstrMessageEvent):
        """查看当前会话最近的消费和充值"""
        async for result in self._run("bill", event):
            yield result

    # ---------- 大模型工具 ----------

    async def _tool(
        self,
        key: str,
        event: AstrMessageEvent,
        action: Any,
        uid: Any = "",
        auth: Any = True,
    ) -> str:
        try:
            call, error = await self.app.run_tool(
                key, event, str(uid or "").strip(), flag(auth)
            )
            if call is None:
                return error
            result = await action(call)
            if isinstance(result, dict):
                return json.dumps(result, ensure_ascii=False)
            return result or "完成"
        except OpError as exc:
            return f"失败：{exc}"
        except Exception as exc:
            logger.exception("[社交] 工具执行出错")
            return f"失败：{type(exc).__name__}"

    @staticmethod
    def _choice(value: Any, default: str, allowed: Any, name: str = "action") -> str:
        choice = str(value or "").strip().lower() or default
        if choice not in allowed:
            raise OpError(f"{name} 只能是 {' / '.join(allowed)}")
        return choice

    @filter.llm_tool(name="get_group_information")
    async def get_group_information(
        self,
        event: AstrMessageEvent,
        kind: str = "info",
        keyword: str = "",
        path: str = "",
        need_auth: bool = True,
    ):
        """查询当前群的信息：群资料、成员、正在禁言的人、群相册、精华消息、群公告或群文件。需要 @ 某人或对某人操作时，先用它确认用户 ID。

        Args:
            kind(string): info 群资料（群名、人数、简介、群主、管理员、机器人的身份），members 成员（昵称、群名片、用户 ID、身份，人少时还有头衔、等级、进群和最后发言时间），muted 正在禁言的人，albums 群相册，essence 精华消息，notices 群公告（带序号），files 群文件
            keyword(string): 只用于 members，匹配昵称、群名片、头衔或用户 ID，留空返回全部成员
            path(string): 只用于 files，文件名、文件夹名或 文件夹/文件名，留空查看根目录
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        members, moderation = self.app.members, self.app.moderation
        kinds: dict[str, tuple[str, Any]] = {
            "info": ("members", members.tool_group),
            "members": (
                "members",
                lambda call: members.tool_members(call, str(keyword or "")),
            ),
            "muted": ("ban_list", moderation.cmd_ban_list),
            "albums": ("album_upload", members.tool_albums),
            "essence": ("essence_list", moderation.cmd_essence_list),
            "notices": ("notice_list", moderation.cmd_notice_list),
            "files": (
                "file_view",
                lambda call: self.app.files.view(call, str(path or "")),
            ),
        }
        try:
            kind = self._choice(kind, "info", kinds, "kind")
        except OpError as exc:
            return f"失败：{exc}"
        key, action = kinds[kind]
        return await self._tool(key, event, action, auth=need_auth)

    @filter.llm_tool(name="manage_group_member")
    async def manage_group_member(
        self,
        event: AstrMessageEvent,
        action: str,
        user_id: str = "",
        duration: int | None = None,
        card: str | None = None,
        title: str | None = None,
        need_auth: bool = True,
    ):
        """管理当前群的成员：禁言、解除禁言、全体禁言、改群昵称或头衔、移出群聊、拉黑。

        Args:
            action(string): ban 禁言，unban 解除禁言，ban_all 开启全体禁言，unban_all 关闭全体禁言，edit 修改群昵称或专属头衔，kick 移出群聊，block 移出群聊并加入进群黑名单（之后申请进群会被自动拒绝）
            user_id(string): 要操作的用户 ID（QQ 号或平台用户 ID），除 ban_all 和 unban_all 外必填
            duration(number): 只用于 ban，禁言秒数；不填则使用群配置的随机时长
            card(string): 只用于 edit，新的群昵称，空字符串表示清除；不改就不填
            title(string): 只用于 edit，新的专属头衔，空字符串表示清除；不改就不填
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False；kick 和 block 始终检查
        """
        moderation, uid = self.app.moderation, str(user_id or "").strip()
        try:
            action = self._choice(
                action,
                "",
                ("ban", "unban", "ban_all", "unban_all", "edit", "kick", "block"),
            )
            length = seconds(duration) if action == "ban" else None
        except OpError as exc:
            return f"失败：{exc}"
        if action in ("ban_all", "unban_all"):
            # 给了具体的人就不是全体禁言，别把整个群都禁了
            if uid:
                return f"失败：{action} 针对全体成员，对单个成员请用 ban 或 unban"
            return await self._tool(
                "whole_ban",
                event,
                lambda call: moderation.whole_ban(call, action == "ban_all"),
                auth=need_auth,
            )
        if not uid:
            return "失败：请填写 user_id"
        if action == "edit":
            edits: list[tuple[str, Any]] = []
            if card is not None:
                edits.append(("card", lambda call: moderation.card(call, str(card))))
            if title is not None:
                edits.append(("title", lambda call: moderation.title(call, str(title))))
            if not edits:
                return "失败：请至少填写 card 或 title"
            return "\n".join(
                [
                    await self._tool(key, event, edit, uid=uid, auth=need_auth)
                    for key, edit in edits
                ]
            )
        if action in ("kick", "block"):
            return await self._tool(action, event, getattr(moderation, action), uid=uid)
        return await self._tool(
            action,
            event,
            moderation.unban
            if action == "unban"
            else lambda call: moderation.ban(call, length),
            uid=uid,
            auth=need_auth,
        )

    @filter.llm_tool(name="manage_group")
    async def manage_group(
        self,
        event: AstrMessageEvent,
        action: str,
        name: str = "",
        content: str = "",
        url: str = "",
        path: str = "",
        index: int = 0,
        message_id: str = "",
        need_auth: bool = True,
    ):
        """管理当前群：改群名或群头像，发布或删除群公告，设置或取消精华消息（其他平台为置顶），上传或删除群文件。

        Args:
            action(string): edit 修改群名或群头像，send_notice 发布公告，delete_notice 删除公告，set_essence 设为精华，unset_essence 取消精华，upload_file 上传群文件，delete_file 删除群文件或文件夹
            name(string): 只用于 edit，新的群名，不改就不填
            content(string): 公告正文，send_notice 必填
            url(string): http(s) 链接：edit 时为新的群头像图片（不改就不填），send_notice 时为公告图片（可不填），upload_file 时为要上传的文件（必填）
            path(string): 文件名、文件夹名或 文件夹/文件名；delete_file 必填，upload_file 留空则用链接里的文件名
            index(number): 公告序号，delete_notice 必填，先用 get_group_information 的 notices 查看
            message_id(string): 消息 ID，set_essence 和 unset_essence 必填
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False；delete_notice 始终检查
        """
        moderation, files = self.app.moderation, self.app.files
        name, content, url, path, message_id = (
            str(x or "").strip() for x in (name, content, url, path, message_id)
        )
        auth = need_auth
        tasks: list[tuple[str, Any]] = []
        try:
            action = self._choice(
                action,
                "",
                (
                    "edit",
                    "send_notice",
                    "delete_notice",
                    "set_essence",
                    "unset_essence",
                    "upload_file",
                    "delete_file",
                ),
            )
        except OpError as exc:
            return f"失败：{exc}"
        if action == "edit":
            if name:
                tasks.append(
                    ("group_name", lambda call: moderation.group_name(call, name))
                )
            if url:
                tasks.append(
                    ("portrait", lambda call: moderation.tool_portrait(call, url))
                )
            if not tasks:
                return "失败：请至少填写 name 或 url"
        elif action == "send_notice":
            tasks.append(
                ("notice_send", lambda call: moderation.tool_notice(call, content, url))
            )
        elif action == "delete_notice":
            auth, number = True, str(index).removesuffix(".0")
            tasks.append(
                ("notice_delete", lambda call: moderation.notice_delete(call, [number]))
            )
        elif action == "upload_file":
            if not url:
                return "失败：请填写 url"
            tasks.append(
                ("file_upload", lambda call: files.tool_upload(call, url, path))
            )
        elif action == "delete_file":
            tasks.append(("file_delete", lambda call: files.delete(call, path)))
        else:
            if not message_id:
                return "失败：请填写 message_id"
            if not is_ref(message_id):
                return "失败：消息 ID 格式错误"
            on = action == "set_essence"
            tasks.append(
                ("essence_on", lambda call: moderation.essence(call, message_id, on))
            )
        return "\n".join(
            [await self._tool(key, event, task, auth=auth) for key, task in tasks]
        )

    @filter.llm_tool(name="manage_contact")
    async def manage_contact(
        self,
        event: AstrMessageEvent,
        action: str,
        target_id: str = "",
        target_type: str = "",
        message: str = "",
        remark: str = "",
        count: int | None = None,
        need_auth: bool = True,
    ):
        """管理机器人的好友和群：查看列表、加好友、删好友、退群，把好友或群的名片发到当前会话，或把最近的聊天记录合并转发到当前会话。除 share_card 外始终检查当前用户的权限。

        Args:
            action(string): list_groups 查看机器人加入的群，list_friends 查看机器人的好友，share_card 发送名片，chat_history 转发指定群或好友最近的聊天记录，add_friend 申请加好友，delete_friend 删除好友，leave_group 退出群聊
            target_id(string): 对方的 QQ 号或群号；leave_group 留空为当前群，share_card 留空为随机推荐，chat_history 留空为随机抽一个群
            target_type(string): user 为好友，group 为群聊；share_card 默认 user，chat_history 默认 group，其他操作不用填
            message(string): 只用于 add_friend，验证消息；对方设了问题时填答案
            remark(string): 只用于 add_friend，好友备注
            count(number): 只用于 chat_history，消息条数，不填则使用配置的条数
            need_auth(boolean): 只用于 share_card，是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        relation, target = self.app.relation, str(target_id or "").strip()
        if target and not is_ref(target):
            return "失败：target_id 格式错误"
        auth: Any = True
        limit = 0
        try:
            action = self._choice(
                action,
                "",
                (
                    "list_groups",
                    "list_friends",
                    "share_card",
                    "chat_history",
                    "add_friend",
                    "delete_friend",
                    "leave_group",
                ),
            )
            kind = self._choice(
                target_type if action in ("share_card", "chat_history") else "",
                "group" if action == "chat_history" else "user",
                ("user", "group"),
                "target_type",
            )
            if action == "chat_history":
                limit = int(float(count or 0))
        except OpError as exc:
            return f"失败：{exc}"
        except (TypeError, ValueError, OverflowError):
            return "失败：count 应为数字"
        if action in ("add_friend", "delete_friend") and not target:
            return "失败：请填写 target_id"
        if action == "share_card":
            auth = need_auth
        key, task = {
            "list_groups": ("group_list", lambda call: relation.listing(call, "group")),
            "list_friends": (
                "friend_list",
                lambda call: relation.listing(call, "friend"),
            ),
            "share_card": (
                "share",
                lambda call: relation.tool_share(call, kind, target),
            ),
            "chat_history": (
                "chat_log",
                lambda call: relation.tool_chat_log(call, kind, target, limit),
            ),
            "add_friend": (
                "friend_add",
                lambda call: relation.tool_add(
                    call, target, str(message or "").strip(), str(remark or "").strip()
                ),
            ),
            "delete_friend": (
                "friend_delete",
                lambda call: relation.tool_delete(call, target),
            ),
            "leave_group": ("leave", lambda call: relation.tool_leave(call, target)),
        }[action]
        return await self._tool(key, event, task, auth=auth)

    @filter.llm_tool(name="get_qq_profile")
    async def get_qq_profile(
        self, event: AstrMessageEvent, user_id: str = "", send_image: bool = True
    ):
        """查询 QQ 用户的公开资料（昵称、群名片、等级、生日、加群时间、签名等）。

        Args:
            user_id(string): 对方的 QQ 号，留空则查当前用户
            send_image(boolean): True 把资料卡片图片发到当前会话，False 只把文字资料返回给你
        """
        uid = str(user_id or "").strip()
        return await self._tool(
            "profile",
            event,
            lambda call: self.app.profile.tool(call, uid, flag(send_image)),
        )

    @filter.llm_tool(name="set_bot_profile")
    async def set_bot_profile(
        self,
        event: AstrMessageEvent,
        nickname: str = "",
        signature: str = "",
        status: str = "",
        avatar: str = "",
    ):
        """修改机器人自己的昵称、签名、在线状态或头像，可以同时改几项（始终检查当前用户的权限）。

        Args:
            nickname(string): 新昵称，不改就不填
            signature(string): 新签名，不改就不填
            status(string): 在线状态，不改就不填。只能是：在线、Q我吧、离开、忙碌、请勿打扰、隐身、听歌中、春日限定、一起元梦、求星搭子、被掏空、今日天气、我crush了、爱你、恋爱中、好运锦鲤、水逆退散、嗨到飞起、元气满满、宝宝认证、一言难尽、难得糊涂、emo中、我太难了、我想开了、我没事、想静静、悠哉哉、去旅行、信号弱、出去浪、肝作业、学习中、搬砖中、摸鱼中、无聊中、timi中、睡觉中、熬夜中、追剧中、有亿点冷、一月你好、我的电量
            avatar(string): 新头像图片的 http(s) 链接，填 message 则用当前消息里附带或引用的图片；不改就不填
        """
        bot = self.app.bot
        nickname, signature, status, avatar = (
            str(x or "").strip() for x in (nickname, signature, status, avatar)
        )
        tasks: list[tuple[str, Any]] = []
        if nickname:
            tasks.append(
                ("bot_name", lambda call: bot.set_name(call.ops, call.ctx, nickname))
            )
        if signature:
            tasks.append(
                (
                    "bot_signature",
                    lambda call: bot.set_signature(call.ops, call.ctx, signature),
                )
            )
        if status:
            tasks.append(
                ("bot_status", lambda call: bot.set_status(call.ops, call.ctx, status))
            )
        if avatar:
            tasks.append(("bot_avatar", lambda call: bot.tool_avatar(call, avatar)))
        if not tasks:
            return "请至少填写 nickname、signature、status 或 avatar"
        return "\n".join([await self._tool(key, event, task) for key, task in tasks])

    @filter.llm_tool(name="group_statistics")
    async def group_statistics(
        self,
        event: AstrMessageEvent,
        action: str = "ranking",
        period: str = "",
        user_id: str = "",
        days: int = 0,
        style: str = "",
        send_image: bool = False,
    ):
        """查询当前群的发言统计，或总结最近的群聊、画成漫画（始终检查当前用户的权限）。

        Args:
            action(string): ranking 发言榜，member 某个人的发言数和排名，report 最近一份群聊分析报告（没有时会分析一次），analyze 重新分析最近的群聊（需要几分钟），comic 把最近的话题画成漫画并发出（需要几分钟）
            period(string): 只用于 ranking：今日、昨日、本周、上周、本月、上月、本年、去年、近7天，或 2026-06-01 至 2026-06-07；留空为全部时间
            user_id(string): 只用于 member，对方的用户 ID，留空则查当前用户
            days(number): 只用于 analyze，分析最近几天，1～7，不填则使用群里的设置
            style(string): 只用于 comic，画风名称，留空则使用群里的设置
            send_image(boolean): 只用于 ranking、report 和 analyze，True 把图片发到当前会话，False 只把内容返回给你
        """
        ranking, report = self.app.stats.ranking, self.app.stats.report
        uid, send = str(user_id or "").strip(), flag(send_image, False)
        if uid and not is_ref(uid):
            return "失败：用户 ID 格式错误"
        try:
            action = self._choice(
                action,
                "ranking",
                ("ranking", "member", "report", "analyze", "comic"),
            )
            length = int(float(days or 0))
        except OpError as exc:
            return f"失败：{exc}"
        except (TypeError, ValueError, OverflowError):
            return "失败：days 应为数字"
        key, task = {
            "ranking": (
                "rank",
                lambda call: ranking.tool_board(call, str(period or "").strip(), send),
            ),
            "member": ("rank_me", lambda call: ranking.tool_member(call, uid)),
            "report": ("report", lambda call: report.tool_report(call, 0, False, send)),
            "analyze": (
                "report",
                lambda call: report.tool_report(call, length, True, send),
            ),
            "comic": (
                "comic",
                lambda call: report.tool_comic(call, str(style or "").strip()),
            ),
        }[action]
        return await self._tool(key, event, task)

    @filter.llm_tool(name="manage_social_feed")
    async def manage_social_feed(
        self,
        event: AstrMessageEvent,
        action: str = "view",
        user_id: str = "",
        index: str = "",
        text: str = "",
    ):
        """查看好友在 QQ 空间发的说说，或用机器人的账号发说说、点赞、评论和回复（始终检查当前用户的权限）。

        Args:
            action(string): view 查看说说和评论，like 点赞，comment 评论，reply 回复一条评论，publish 发表说说（当前消息里附带或引用的图片会一起发），delete 删除机器人自己的说说，visitors 查看空间的访客
            user_id(string): 只用于 view、like 和 comment，对方的 QQ 号，留空为全部好友的动态
            index(string): 说说的序号，如 2；view 还可以写范围，如 1~3。like、comment 和 delete 不填则为第一条。reply 必填，写成「说说序号.评论序号」，如 1.2，序号以最近一次 view 的结果为准
            text(string): comment 和 reply 要发的内容，publish 的正文；留空则自动生成
        """
        uid = str(user_id or "").strip()
        number, words = str(index or "").strip(), str(text or "").strip()
        if uid and not is_id(uid):
            return "失败：user_id 应为 QQ 号"
        keys = {
            "view": "zone_view",
            "like": "zone_like",
            "comment": "zone_comment",
            "reply": "zone_reply",
            "publish": "zone_publish",
            "delete": "zone_delete",
            "visitors": "zone_visitors",
        }
        try:
            action = self._choice(action, "view", keys)
        except OpError as exc:
            return f"失败：{exc}"
        return await self._tool(
            keys[action],
            event,
            lambda call: self.app.qzone.tool(call, action, uid, number, words),
        )
