"""群管助手：指令、监听器与大模型工具的注册入口，具体逻辑都在 core 里。"""

from __future__ import annotations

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
from .core.platforms.base import OpError
from .core.schema import PLUGIN_NAME
from .core.web import WebApi

# 违禁消息要在「判断是否接话」之类的监听器之前拦下
LISTENER_PRIORITY = 150

TOOL_COMMANDS = {
    "llm_set_group_ban": "ban",
    "llm_set_group_card": "card",
    "llm_set_group_special_title": "title",
    "llm_set_group_whole_ban": "whole_ban",
    "llm_set_group_kick": "kick",
    "llm_set_group_block": "block",
    "llm_set_essence_msg": "essence_on",
    "llm_get_essence_msg_list": "essence_list",
    "llm_set_group_name": "group_name",
    "llm_set_group_portrait": "portrait",
    "llm_send_group_notice": "notice_send",
    "llm_get_group_notice": "notice_list",
    "llm_upload_group_file": "file_upload",
    "llm_delete_group_file": "file_delete",
    "llm_view_group_file": "file_view",
}


def command(key: str) -> Any:
    """按指令表注册；处理函数必须命名为 cmd_<key>。"""
    item = COMMANDS[key]
    return filter.command(item.name, alias=set(item.aliases))


def flag(value: Any) -> bool:
    """有的模型会把布尔参数写成字符串，"false" 不能当成真。"""
    if isinstance(value, str):
        return parse_switch(value) is not False
    return bool(value)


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


class GroupAdminPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.app = App(
            context,
            config,
            Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME,
            Path(__file__).parent,
            self.html_render,
            __name__,
        )
        WebApi(self.app).register()

    async def initialize(self) -> None:
        await self.app.start()

    async def terminate(self) -> None:
        await self.app.stop()

    @filter.on_platform_loaded()
    async def on_platform_loaded(self) -> None:
        """平台就绪后挂接成员事件"""
        self.app.refresh_ops()

    async def _run(
        self, key: str, event: AstrMessageEvent
    ) -> AsyncGenerator[Any, None]:
        reply = await self.app.run(key, event)
        if isinstance(reply, list):
            yield event.chain_result(reply)
        elif reply:
            yield event.plain_result(reply)
        # 指令已处理完，不再交给其他插件和大模型
        event.stop_event()

    # ---------- 监听 ----------

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE, priority=LISTENER_PRIORITY
    )
    async def on_group_message(self, event: AstrMessageEvent):
        """进群退群事件、违禁词与刷屏检测，以及引用消息时的指令识别"""
        key = await self.app.on_message(event)
        if key:
            async for result in self._run(key, event):
                yield result

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: Any) -> None:
        """移除当前会话用不了的群管工具"""
        tools = getattr(req, "func_tool", None)
        if tools is None:
            return
        ops = self.app.ops_for(event)
        caps: frozenset[str] = frozenset()
        if ops and event.get_group_id() and not event.is_private_chat():
            caps = ops.caps_for(ops.context(event))
        enabled = self.app.option("llm_tools", "enable", default=True)
        for name, key in TOOL_COMMANDS.items():
            if not enabled or not caps or not available(COMMANDS[key], caps):
                tools.remove_tool(name)

    # ---------- 指令 ----------

    @command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        """查看当前平台能用的指令"""
        async for result in self._run("help", event):
            yield result

    @command("config")
    async def cmd_config(self, event: AstrMessageEvent):
        """查看本群配置，或按导出的格式修改。用法：群管配置 [群号] [配置]"""
        async for result in self._run("config", event):
            yield result

    @command("reset")
    async def cmd_reset(self, event: AstrMessageEvent):
        """让本群恢复跟随默认配置；指定其他群仅限机器人管理员。用法：群管重置 [群号|all]"""
        async for result in self._run("reset", event):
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
        """给自己设置头衔。用法：申请头衔 <新头衔>"""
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

    @command("ban_words")
    async def cmd_ban_words(self, event: AstrMessageEvent):
        """带 +/- 为增删，不带为覆盖，不写为查看。用法：设置禁词 [词1 词2 | +词 -词]"""
        async for result in self._run("ban_words", event):
            yield result

    @command("builtin_words")
    async def cmd_builtin_words(self, event: AstrMessageEvent):
        """使用内置敏感词库。用法：内置禁词 [开|关]"""
        async for result in self._run("builtin_words", event):
            yield result

    @command("word_ban_time")
    async def cmd_word_ban_time(self, event: AstrMessageEvent):
        """命中违禁词的禁言时长，0 为只撤回。用法：禁词禁言 [时长]"""
        async for result in self._run("word_ban_time", event):
            yield result

    @command("spam_ban_time")
    async def cmd_spam_ban_time(self, event: AstrMessageEvent):
        """刷屏的禁言时长，0 为关闭检测。用法：刷屏禁言 [时长]"""
        async for result in self._run("spam_ban_time", event):
            yield result

    @command("vote_start")
    async def cmd_vote_start(self, event: AstrMessageEvent):
        """发起投票。用法：投票禁言 [时长] @群友"""
        async for result in self._run("vote_start", event):
            yield result

    @command("vote_agree")
    async def cmd_vote_agree(self, event: AstrMessageEvent):
        """投赞同票"""
        async for result in self._run("vote_agree", event):
            yield result

    @command("vote_against")
    async def cmd_vote_against(self, event: AstrMessageEvent):
        """投反对票"""
        async for result in self._run("vote_against", event):
            yield result

    @command("curfew_on")
    async def cmd_curfew_on(self, event: AstrMessageEvent):
        """每天在这段时间全体禁言，可以跨天。用法：开启宵禁 HH:MM HH:MM"""
        async for result in self._run("curfew_on", event):
            yield result

    @command("curfew_off")
    async def cmd_curfew_off(self, event: AstrMessageEvent):
        """取消宵禁，正在宵禁时立即解除"""
        async for result in self._run("curfew_off", event):
            yield result

    @command("join_switch")
    async def cmd_join_switch(self, event: AstrMessageEvent):
        """自动审核的总开关。用法：进群审核 [开|关]"""
        async for result in self._run("join_switch", event):
            yield result

    @command("join_accept")
    async def cmd_join_accept(self, event: AstrMessageEvent):
        """申请里包含就自动通过。用法：进群白词 [词1 词2 | +词 -词]"""
        async for result in self._run("join_accept", event):
            yield result

    @command("join_reject")
    async def cmd_join_reject(self, event: AstrMessageEvent):
        """申请里包含就自动驳回。用法：进群黑词 [词1 词2 | +词 -词]"""
        async for result in self._run("join_reject", event):
            yield result

    @command("join_no_match")
    async def cmd_join_no_match(self, event: AstrMessageEvent):
        """没命中白词就驳回。用法：未命中驳回 [开|关]"""
        async for result in self._run("join_no_match", event):
            yield result

    @command("join_level")
    async def cmd_join_level(self, event: AstrMessageEvent):
        """QQ 等级门槛，0 为不限制。用法：进群等级 [等级]"""
        async for result in self._run("join_level", event):
            yield result

    @command("join_times")
    async def cmd_join_times(self, event: AstrMessageEvent):
        """没命中白词的申请达到次数后拉黑，0 为不限制。用法：进群次数 [次数]"""
        async for result in self._run("join_times", event):
            yield result

    @command("join_block")
    async def cmd_join_block(self, event: AstrMessageEvent):
        """带 +/- 为增删，不带为覆盖，不写为查看。用法：进群黑名单 [ID | +ID -ID]"""
        async for result in self._run("join_block", event):
            yield result

    @command("approve")
    async def cmd_approve(self, event: AstrMessageEvent):
        """同意进群；引用申请通知，不引用则处理最近一条"""
        async for result in self._run("approve", event):
            yield result

    @command("refuse")
    async def cmd_refuse(self, event: AstrMessageEvent):
        """拒绝进群；引用申请通知，不引用则处理最近一条。用法：驳回 [理由]"""
        async for result in self._run("refuse", event):
            yield result

    @command("join_mute")
    async def cmd_join_mute(self, event: AstrMessageEvent):
        """新成员进群后先禁言，0 为关闭。用法：进群禁言 [时长]"""
        async for result in self._run("join_mute", event):
            yield result

    @command("welcome")
    async def cmd_welcome(self, event: AstrMessageEvent):
        """欢迎词和图片在插件页面设置。用法：进群欢迎 [开|关]"""
        async for result in self._run("welcome", event):
            yield result

    @command("leave_notify")
    async def cmd_leave_notify(self, event: AstrMessageEvent):
        """主动退群和被踢的通知，内容在插件页面设置。用法：退群通知 [开|关]"""
        async for result in self._run("leave_notify", event):
            yield result

    @command("leave_block")
    async def cmd_leave_block(self, event: AstrMessageEvent):
        """主动退群的人加入进群黑名单。用法：退群拉黑 [开|关]"""
        async for result in self._run("leave_block", event):
            yield result

    # ---------- 大模型工具 ----------

    async def _tool(
        self,
        key: str,
        event: AstrMessageEvent,
        action: Any,
        uid: str = "",
        auth: bool = True,
    ) -> str:
        try:
            call, error = await self.app.run_tool(key, event, str(uid).strip(), auth)
            if call is None:
                return error
            return await action(call) or "完成"
        except OpError as exc:
            return f"失败：{exc}"
        except Exception as exc:
            logger.exception("[群管] 工具执行出错")
            return f"失败：{type(exc).__name__}"

    @filter.llm_tool()
    async def llm_set_group_ban(
        self,
        event: AstrMessageEvent,
        user_id: str,
        duration: int | None = None,
        need_auth: bool = True,
    ):
        """在群聊中禁言某用户，禁言期间该用户无法发送消息。

        Args:
            user_id(string): 要操作的用户 ID（QQ 号或平台用户 ID）
            duration(number): 禁言秒数，不填则使用群配置的随机时长，0 表示解除禁言
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "ban",
            event,
            lambda call: self.app.moderation.ban(call, seconds(duration)),
            uid=user_id,
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_set_group_card(
        self,
        event: AstrMessageEvent,
        target_id: str,
        target_card: str,
        need_auth: bool = True,
    ):
        """给群聊中某用户设置群昵称。

        Args:
            target_id(string): 要操作的用户 ID（QQ 号或平台用户 ID）
            target_card(string): 新的群昵称，空字符串表示清除
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "card",
            event,
            lambda call: self.app.moderation.card(call, str(target_card)),
            uid=target_id,
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_set_group_special_title(
        self,
        event: AstrMessageEvent,
        target_id: str,
        special_title: str,
        need_auth: bool = True,
    ):
        """给群聊中某用户设置专属头衔。

        Args:
            target_id(string): 要操作的用户 ID（QQ 号或平台用户 ID）
            special_title(string): 新头衔，空字符串表示清除
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "title",
            event,
            lambda call: self.app.moderation.title(call, str(special_title)),
            uid=target_id,
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_set_group_whole_ban(
        self,
        event: AstrMessageEvent,
        enable: bool = True,
        need_auth: bool = True,
    ):
        """开启或关闭全体禁言。

        Args:
            enable(boolean): True 为开启，False 为关闭
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "whole_ban",
            event,
            lambda call: self.app.moderation.whole_ban(call, flag(enable)),
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_set_group_kick(
        self,
        event: AstrMessageEvent,
        target_id: str,
    ):
        """将指定用户移出当前群聊（危险操作，始终检查当前用户的权限）。

        Args:
            target_id(string): 要操作的用户 ID（QQ 号或平台用户 ID）
        """
        return await self._tool(
            "kick",
            event,
            self.app.moderation.kick,
            uid=target_id,
        )

    @filter.llm_tool()
    async def llm_set_group_block(
        self,
        event: AstrMessageEvent,
        target_id: str,
    ):
        """将指定用户移出当前群聊并加入黑名单（危险操作，始终检查当前用户的权限）。

        Args:
            target_id(string): 要操作的用户 ID（QQ 号或平台用户 ID）
        """
        return await self._tool(
            "block",
            event,
            self.app.moderation.block,
            uid=target_id,
        )

    @filter.llm_tool()
    async def llm_set_essence_msg(
        self,
        event: AstrMessageEvent,
        message_id: str,
        enable: bool = True,
        need_auth: bool = True,
    ):
        """设置或取消指定消息的群精华（其他平台为置顶）。

        Args:
            message_id(string): 要操作的消息 ID
            enable(boolean): True 为设置，False 为取消
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "essence_on",
            event,
            lambda call: self.app.moderation.essence(
                call, str(message_id), flag(enable)
            ),
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_get_essence_msg_list(
        self,
        event: AstrMessageEvent,
        need_auth: bool = True,
    ):
        """查看当前群的精华（置顶）消息列表。

        Args:
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "essence_list",
            event,
            self.app.moderation.cmd_essence_list,
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_set_group_name(
        self,
        event: AstrMessageEvent,
        group_name: str,
        need_auth: bool = True,
    ):
        """设置当前群的群名称。

        Args:
            group_name(string): 新的群名称
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "group_name",
            event,
            lambda call: self.app.moderation.group_name(call, str(group_name)),
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_set_group_portrait(
        self,
        event: AstrMessageEvent,
        image_url: str,
        need_auth: bool = True,
    ):
        """设置当前群的群头像。

        Args:
            image_url(string): 图片的 http(s) 链接
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "portrait",
            event,
            lambda call: self.app.moderation.tool_portrait(call, str(image_url)),
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_send_group_notice(
        self,
        event: AstrMessageEvent,
        content: str,
        image_url: str = "",
        need_auth: bool = True,
    ):
        """发布一条群公告。

        Args:
            content(string): 公告正文
            image_url(string): 可选，公告图片的 http(s) 链接
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "notice_send",
            event,
            lambda call: self.app.moderation.tool_notice(
                call, str(content), str(image_url or "")
            ),
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_get_group_notice(
        self,
        event: AstrMessageEvent,
        need_auth: bool = True,
    ):
        """查看当前群的群公告。

        Args:
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "notice_list",
            event,
            self.app.moderation.cmd_notice_list,
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_upload_group_file(
        self,
        event: AstrMessageEvent,
        url: str,
        path: str = "",
        need_auth: bool = True,
    ):
        """把网络文件上传到当前群的群文件。

        Args:
            url(string): 文件的 http(s) 下载链接
            path(string): 保存位置，写 文件名 或 文件夹/文件名，留空则用链接里的文件名
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "file_upload",
            event,
            lambda call: self.app.files.tool_upload(call, str(url), str(path or "")),
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_delete_group_file(
        self,
        event: AstrMessageEvent,
        path: str,
        need_auth: bool = True,
    ):
        """删除当前群的群文件或文件夹。

        Args:
            path(string): 文件名、文件夹名或 文件夹/文件名
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "file_delete",
            event,
            lambda call: self.app.files.delete(call, str(path)),
            auth=need_auth,
        )

    @filter.llm_tool()
    async def llm_view_group_file(
        self,
        event: AstrMessageEvent,
        path: str = "",
        need_auth: bool = True,
    ):
        """查看当前群的群文件目录或文件详情。

        Args:
            path(string): 文件名、文件夹名或 文件夹/文件名，留空查看根目录
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        return await self._tool(
            "file_view",
            event,
            lambda call: self.app.files.view(call, str(path or "")),
            auth=need_auth,
        )
