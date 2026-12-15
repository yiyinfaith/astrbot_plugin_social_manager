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
from .core.platforms.base import OpError, is_ref
from .core.schema import PLUGIN_NAME
from .core.web import WebApi

# 违禁消息要在「判断是否接话」之类的监听器之前拦下
LISTENER_PRIORITY = 150

# 工具 -> 用到的指令；当前群一条都用不了时，不把这个工具给大模型
TOOL_COMMANDS: dict[str, tuple[str, ...]] = {
    "set_group_ban": ("ban", "unban", "whole_ban"),
    "set_member_info": ("card", "title"),
    "kick_group_member": ("kick", "block"),
    "manage_essence_message": ("essence_on", "essence_list"),
    "set_group_info": ("group_name", "portrait"),
    "manage_group_notice": ("notice_send", "notice_list"),
    "manage_group_file": ("file_view", "file_upload", "file_delete"),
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
    async def inspect_group_message(self, event: AstrMessageEvent):
        """进群退群事件、违禁词与刷屏检测，以及引用消息时的指令识别"""
        key = await self.app.on_message(event)
        if key:
            async for result in self._run(key, event):
                yield result

    @filter.on_llm_request()
    async def filter_unavailable_tools(self, event: AstrMessageEvent, req: Any) -> None:
        """移除当前会话用不了的群管工具"""
        tools = getattr(req, "func_tool", None)
        if tools is None:
            return
        ops = self.app.ops_for(event)
        caps: frozenset[str] = frozenset()
        if ops and event.get_group_id() and not event.is_private_chat():
            caps = ops.caps_for(ops.context(event))
        for name, keys in TOOL_COMMANDS.items():
            if not caps or not any(available(COMMANDS[k], caps) for k in keys):
                tools.remove_tool(name)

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
        """同意进群；引用申请通知，不引用则处理最近一条"""
        async for result in self._run("approve", event):
            yield result

    @command("refuse")
    async def cmd_refuse(self, event: AstrMessageEvent):
        """拒绝进群；引用申请通知，不引用则处理最近一条。用法：驳回 [理由]"""
        async for result in self._run("refuse", event):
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
            return await action(call) or "完成"
        except OpError as exc:
            return f"失败：{exc}"
        except Exception as exc:
            logger.exception("[群管] 工具执行出错")
            return f"失败：{type(exc).__name__}"

    @staticmethod
    def _action(value: Any, allowed: tuple[str, ...]) -> str:
        action = str(value or allowed[0]).strip().lower()
        if action not in allowed:
            raise OpError(f"action 只能是 {' / '.join(allowed)}")
        return action

    @filter.llm_tool(name="set_group_ban")
    async def set_group_ban(
        self,
        event: AstrMessageEvent,
        user_id: str = "",
        duration: int | None = None,
        enable: bool = True,
        need_auth: bool = True,
    ):
        """禁言或解除禁言群成员；不填 user_id 时开启或关闭全体禁言。

        Args:
            user_id(string): 要禁言的用户 ID（QQ 号或平台用户 ID），留空表示全体禁言
            duration(number): 禁言秒数，只对单个成员有效；不填则使用群配置的随机时长
            enable(boolean): True 为禁言，False 为解除禁言
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        on = flag(enable)
        if not str(user_id or "").strip():
            return await self._tool(
                "whole_ban",
                event,
                lambda call: self.app.moderation.whole_ban(call, on),
                auth=need_auth,
            )
        if on:
            try:
                length = seconds(duration)
            except OpError as exc:
                return f"失败：{exc}"
            return await self._tool(
                "ban",
                event,
                lambda call: self.app.moderation.ban(call, length),
                uid=user_id,
                auth=need_auth,
            )
        return await self._tool(
            "unban", event, self.app.moderation.unban, uid=user_id, auth=need_auth
        )

    @filter.llm_tool(name="set_member_info")
    async def set_member_info(
        self,
        event: AstrMessageEvent,
        user_id: str,
        card: str | None = None,
        title: str | None = None,
        need_auth: bool = True,
    ):
        """修改群成员的群昵称或专属头衔，可以同时改两项。

        Args:
            user_id(string): 要操作的用户 ID（QQ 号或平台用户 ID）
            card(string): 新的群昵称，空字符串表示清除；不改就不填
            title(string): 新的专属头衔，空字符串表示清除；不改就不填
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        if card is None and title is None:
            return "请至少填写 card 或 title"
        results = []
        if card is not None:
            results.append(
                await self._tool(
                    "card",
                    event,
                    lambda call: self.app.moderation.card(call, str(card)),
                    uid=user_id,
                    auth=need_auth,
                )
            )
        if title is not None:
            results.append(
                await self._tool(
                    "title",
                    event,
                    lambda call: self.app.moderation.title(call, str(title)),
                    uid=user_id,
                    auth=need_auth,
                )
            )
        return "\n".join(results)

    @filter.llm_tool(name="kick_group_member")
    async def kick_group_member(
        self,
        event: AstrMessageEvent,
        user_id: str,
        block: bool = False,
    ):
        """将用户移出当前群聊，可以同时拉黑（危险操作，始终检查当前用户的权限）。

        Args:
            user_id(string): 要操作的用户 ID（QQ 号或平台用户 ID）
            block(boolean): True 表示同时加入进群黑名单，之后申请进群会被自动驳回
        """
        if flag(block):
            return await self._tool(
                "block", event, self.app.moderation.block, uid=user_id
            )
        return await self._tool("kick", event, self.app.moderation.kick, uid=user_id)

    @filter.llm_tool(name="manage_essence_message")
    async def manage_essence_message(
        self,
        event: AstrMessageEvent,
        action: str = "list",
        message_id: str = "",
        need_auth: bool = True,
    ):
        """查看、设置或取消群精华消息（其他平台为置顶）。

        Args:
            action(string): list 查看精华列表，set 设为精华，unset 取消精华
            message_id(string): 要设置或取消的消息 ID，action 为 set 或 unset 时必填
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        try:
            action = self._action(action, ("list", "set", "unset"))
        except OpError as exc:
            return f"失败：{exc}"
        if action == "list":
            return await self._tool(
                "essence_list",
                event,
                self.app.moderation.cmd_essence_list,
                auth=need_auth,
            )
        message_id = str(message_id or "").strip()
        if not message_id:
            return "失败：请填写 message_id"
        if not is_ref(message_id):
            return "失败：消息 ID 格式不对"
        return await self._tool(
            "essence_on",
            event,
            lambda call: self.app.moderation.essence(call, message_id, action == "set"),
            auth=need_auth,
        )

    @filter.llm_tool(name="set_group_info")
    async def set_group_info(
        self,
        event: AstrMessageEvent,
        name: str = "",
        avatar_url: str = "",
        need_auth: bool = True,
    ):
        """修改当前群的群名或群头像，可以同时改两项。

        Args:
            name(string): 新的群名，不改就不填
            avatar_url(string): 新群头像图片的 http(s) 链接，不改就不填
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        name, avatar_url = str(name or "").strip(), str(avatar_url or "").strip()
        if not name and not avatar_url:
            return "请至少填写 name 或 avatar_url"
        results = []
        if name:
            results.append(
                await self._tool(
                    "group_name",
                    event,
                    lambda call: self.app.moderation.group_name(call, name),
                    auth=need_auth,
                )
            )
        if avatar_url:
            results.append(
                await self._tool(
                    "portrait",
                    event,
                    lambda call: self.app.moderation.tool_portrait(call, avatar_url),
                    auth=need_auth,
                )
            )
        return "\n".join(results)

    @filter.llm_tool(name="manage_group_notice")
    async def manage_group_notice(
        self,
        event: AstrMessageEvent,
        action: str = "list",
        content: str = "",
        image_url: str = "",
        need_auth: bool = True,
    ):
        """查看或发布群公告（没有公告功能的平台为发送并置顶）。

        Args:
            action(string): list 查看公告，send 发布公告
            content(string): 公告正文，action 为 send 时必填
            image_url(string): 可选，公告图片的 http(s) 链接
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        try:
            action = self._action(action, ("list", "send"))
        except OpError as exc:
            return f"失败：{exc}"
        if action == "list":
            return await self._tool(
                "notice_list",
                event,
                self.app.moderation.cmd_notice_list,
                auth=need_auth,
            )
        return await self._tool(
            "notice_send",
            event,
            lambda call: self.app.moderation.tool_notice(
                call, str(content or ""), str(image_url or "")
            ),
            auth=need_auth,
        )

    @filter.llm_tool(name="manage_group_file")
    async def manage_group_file(
        self,
        event: AstrMessageEvent,
        action: str = "view",
        path: str = "",
        url: str = "",
        need_auth: bool = True,
    ):
        """查看、上传或删除当前群的群文件。

        Args:
            action(string): view 查看目录或文件详情，upload 把网络文件上传到群文件，delete 删除文件或文件夹
            path(string): 文件名、文件夹名或 文件夹/文件名；view 时留空查看根目录，upload 时留空则用链接里的文件名
            url(string): 要上传的文件的 http(s) 下载链接，action 为 upload 时必填
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        try:
            action = self._action(action, ("view", "upload", "delete"))
        except OpError as exc:
            return f"失败：{exc}"
        path = str(path or "")
        if action == "view":
            return await self._tool(
                "file_view",
                event,
                lambda call: self.app.files.view(call, path),
                auth=need_auth,
            )
        if action == "delete":
            return await self._tool(
                "file_delete",
                event,
                lambda call: self.app.files.delete(call, path),
                auth=need_auth,
            )
        if not str(url or "").strip():
            return "失败：请填写 url"
        return await self._tool(
            "file_upload",
            event,
            lambda call: self.app.files.tool_upload(call, str(url).strip(), path),
            auth=need_auth,
        )
