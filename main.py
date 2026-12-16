"""社交管理：指令、监听器与大模型工具的注册入口，具体逻辑都在 core 里。"""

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

# 工具 -> 用到的指令；当前会话一条都用不了时，不把这个工具给大模型
TOOL_COMMANDS: dict[str, tuple[str, ...]] = {
    "set_group_ban": ("ban", "unban", "whole_ban"),
    "set_member_info": ("card", "title"),
    "kick_group_member": ("kick", "block"),
    "manage_essence_message": ("essence_on", "essence_list"),
    "set_group_info": ("group_name", "portrait"),
    "manage_group_notice": ("notice_send", "notice_list", "notice_delete"),
    "manage_group_file": ("file_view", "file_upload", "file_delete"),
    "get_group_information": ("members", "ban_list", "album_upload"),
    "get_contact_list": ("group_list", "friend_list"),
    "manage_contact": ("friend_add", "friend_delete", "leave", "share"),
    "check_chat_history": ("chat_log",),
    "get_qq_profile": ("profile",),
    "set_bot_profile": ("bot_name", "bot_signature", "bot_status", "bot_avatar"),
    "manage_persona": ("persona_list", "persona"),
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

    @filter.on_llm_request()
    async def filter_unavailable_tools(self, event: AstrMessageEvent, req: Any) -> None:
        """移除当前会话用不了的社交工具"""
        tools = getattr(req, "func_tool", None)
        if tools is None:
            return
        ops = self.app.ops_for(event)
        private = event.is_private_chat() or not event.get_group_id()
        caps: frozenset[str] | None = None
        if ops and not private:
            # 平台没有开放任何管理接口的群（如 QQ 官方机器人的群聊）不提供工具
            caps = ops.caps_for(ops.context(event)) or None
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
        """附上图片，或引用一张图片。用法：设置头像 <图片>"""
        async for result in self._run("bot_avatar", event):
            yield result

    @command("bot_name")
    async def cmd_bot_name(self, event: AstrMessageEvent):
        """不写则用当前人格的名字。用法：设置昵称 [昵称]"""
        async for result in self._run("bot_name", event):
            yield result

    @command("bot_signature")
    async def cmd_bot_signature(self, event: AstrMessageEvent):
        """修改机器人的签名；Telegram 为简介。用法：设置签名 <签名>"""
        async for result in self._run("bot_signature", event):
            yield result

    @command("bot_status")
    async def cmd_bot_status(self, event: AstrMessageEvent):
        """如 忙碌、听歌中；不写则列出能用的状态。用法：设置状态 [状态]"""
        async for result in self._run("bot_status", event):
            yield result

    @command("persona")
    async def cmd_persona(self, event: AstrMessageEvent):
        """切换当前会话的人格，可以同步机器人的昵称和头像。用法：切换人格 [人格名]"""
        async for result in self._run("persona", event):
            yield result

    @command("persona_list")
    async def cmd_persona_list(self, event: AstrMessageEvent):
        """查看全部人格；写人格名则看完整设定。用法：人格列表 [人格名]"""
        async for result in self._run("persona_list", event):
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
            logger.exception("[社交] 工具执行出错")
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
            block(boolean): True 表示同时加入进群黑名单，之后申请进群会被自动拒绝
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
        index: int = 0,
        need_auth: bool = True,
    ):
        """查看、发布或删除群公告（没有公告功能的平台为发送并置顶，不能删除）。

        Args:
            action(string): list 查看公告，send 发布公告，delete 删除公告（始终检查当前用户的权限）
            content(string): 公告正文，action 为 send 时必填
            image_url(string): 可选，公告图片的 http(s) 链接
            index(number): 要删除的公告在列表里的序号，action 为 delete 时必填，先用 list 查看
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        try:
            action = self._action(action, ("list", "send", "delete"))
        except OpError as exc:
            return f"失败：{exc}"
        if action == "list":
            return await self._tool(
                "notice_list",
                event,
                self.app.moderation.cmd_notice_list,
                auth=need_auth,
            )
        if action == "delete":
            return await self._tool(
                "notice_delete",
                event,
                lambda call: self.app.moderation.notice_delete(
                    call, [str(index).removesuffix(".0")]
                ),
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

    @filter.llm_tool(name="get_group_information")
    async def get_group_information(
        self,
        event: AstrMessageEvent,
        kind: str = "info",
        keyword: str = "",
        need_auth: bool = True,
    ):
        """查询当前群的信息：群资料、成员、正在禁言的人或群相册。需要 @ 某人或对某人操作时，先用它确认用户 ID。

        Args:
            kind(string): info 群资料（群名、人数、简介、群主、管理员、机器人的身份），members 成员（昵称、群名片、用户 ID、身份，人少时还有头衔、等级、进群和最后发言时间），muted 正在禁言的人，albums 群相册
            keyword(string): 只用于 members，匹配昵称、群名片、头衔或用户 ID，留空返回全部成员
            need_auth(boolean): 是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False
        """
        members, moderation = self.app.members, self.app.moderation
        try:
            kind = self._action(kind, ("info", "members", "muted", "albums"))
        except OpError:
            return "失败：kind 只能是 info / members / muted / albums"
        key, action = {
            "info": ("members", members.tool_group),
            "members": (
                "members",
                lambda call: members.tool_members(call, str(keyword or "")),
            ),
            "muted": ("ban_list", moderation.cmd_ban_list),
            "albums": ("album_upload", members.tool_albums),
        }[kind]
        return await self._tool(key, event, action, auth=need_auth)

    @filter.llm_tool(name="get_contact_list")
    async def get_contact_list(self, event: AstrMessageEvent, kind: str = "group"):
        """查看机器人加入的群或机器人的好友（始终检查当前用户的权限）。

        Args:
            kind(string): group 查看群列表，friend 查看好友列表
        """
        try:
            kind = self._action(kind, ("group", "friend"))
        except OpError:
            return "失败：kind 只能是 group / friend"
        return await self._tool(
            f"{kind}_list", event, lambda call: self.app.relation.listing(call, kind)
        )

    @filter.llm_tool(name="manage_contact")
    async def manage_contact(
        self,
        event: AstrMessageEvent,
        action: str,
        target_id: str = "",
        target_type: str = "user",
        message: str = "",
        remark: str = "",
        need_auth: bool = True,
    ):
        """管理机器人的好友和群：加好友、删好友、退群，或把好友、群的名片发到当前会话。

        Args:
            action(string): add_friend 申请加好友，delete_friend 删除好友，leave_group 退出群聊，share_card 发送名片
            target_id(string): 对方的 QQ 号或群号；leave_group 留空为当前群，share_card 留空为随机推荐
            target_type(string): 只用于 share_card，user 为个人名片，group 为群名片
            message(string): 只用于 add_friend，验证消息；对方设了问题时填答案
            remark(string): 只用于 add_friend，好友备注
            need_auth(boolean): 只用于 share_card，是否检查当前用户的权限。当前用户要求执行时填 True，机器人自行决定时填 False；其他操作始终检查
        """
        relation, target = self.app.relation, str(target_id or "").strip()
        if target and not is_ref(target):
            return "失败：target_id 格式不对"
        try:
            action = self._action(
                action, ("share_card", "add_friend", "delete_friend", "leave_group")
            )
            if action == "share_card":
                kind = self._action(target_type, ("user", "group"))
                return await self._tool(
                    "share",
                    event,
                    lambda call: relation.tool_share(call, kind, target),
                    auth=need_auth,
                )
        except OpError as exc:
            return f"失败：{exc}"
        if action == "leave_group":
            return await self._tool(
                "leave", event, lambda call: relation.tool_leave(call, target)
            )
        if not target:
            return "失败：请填写 target_id"
        if action == "add_friend":
            return await self._tool(
                "friend_add",
                event,
                lambda call: relation.add_friend(
                    call, target, str(message or "").strip(), str(remark or "").strip()
                ),
            )
        return await self._tool(
            "friend_delete", event, lambda call: relation.tool_delete(call, target)
        )

    @filter.llm_tool(name="check_chat_history")
    async def check_chat_history(
        self,
        event: AstrMessageEvent,
        target_id: str = "",
        target_type: str = "group",
        count: int | None = None,
    ):
        """把指定群或好友最近的聊天记录合并转发到当前会话（始终检查当前用户的权限）。

        Args:
            target_id(string): 群号或好友的 QQ 号，留空则随机抽一个群
            target_type(string): group 为群聊，user 为好友私聊
            count(number): 消息条数，不填则使用配置的条数
        """
        target = str(target_id or "").strip()
        if target and not is_ref(target):
            return "失败：target_id 格式不对"
        try:
            kind = self._action(target_type, ("group", "user"))
            limit = int(float(count or 0))
        except OpError:
            return "失败：target_type 只能是 group / user"
        except (TypeError, ValueError, OverflowError):
            return "失败：count 应为数字"
        return await self._tool(
            "chat_log",
            event,
            lambda call: self.app.relation.tool_chat_log(call, kind, target, limit),
        )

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

    @filter.llm_tool(name="manage_persona")
    async def manage_persona(
        self, event: AstrMessageEvent, action: str = "list", name: str = ""
    ):
        """查看全部人格，或切换当前会话的人格（始终检查当前用户的权限）。

        Args:
            action(string): list 查看人格列表，switch 切换人格
            name(string): 人格名；switch 时必填，list 时填写则返回这个人格的完整设定
        """
        name = str(name or "").strip()
        try:
            action = self._action(action, ("list", "switch"))
        except OpError as exc:
            return f"失败：{exc}"
        if action == "list":
            return await self._tool(
                "persona_list",
                event,
                lambda call: self.app.bot.list_personas(call, name),
            )
        if not name:
            return "失败：请填写 name"
        return await self._tool(
            "persona", event, lambda call: self.app.bot.switch(call, name)
        )
