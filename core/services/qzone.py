"""说说：查看、发表、点赞、评论和回复，以及定时发说说和自动评论。"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.message_components import Image, Plain

from .. import clock
from ..cron import due
from ..platforms.base import (
    BaseOps,
    Ctx,
    OpError,
    Unreachable,
    brief,
    is_id,
    read_image,
    read_media,
)
from ..qzone import Comment, Post
from ..qzone.action import ActionZone
from ..qzone.web import WebZone, ZoneError
from ..schema import NOTIFY_AUDITOR, NOTIFY_GROUP
from ..stats.options import FOLLOW_PERSONA
from ..stats.prompts import fill
from ..stats.render import RenderError, shrink
from ..stats.report_page import cards

if TYPE_CHECKING:
    from ..app import App, Call

# 看过的说说记这么久，期间可以按序号点赞、评论
LIST_SECONDS = 900
LISTS_MAX = 500
KNOWN_MAX = 1000
DONE_MAX = 300
VIEW_MAX = 20
IMAGES_MAX = 9
CARD_WIDTH = 560
CARD_COMMENTS = 20
CARD_IMAGE = 480
IMAGE_TIMEOUT = 15
# 写说说时最多挑几个群找聊天记录
GROUP_TRIES = 5
# 连续评论的间隔
PAUSE = (3, 10)

_MENTION = re.compile(r"@\[[\w.:@-]+\]\s*")

Bot = tuple[str, str]


def _tidy(text: str) -> str:
    """去掉大模型爱加的引号。"""
    text = text.strip()
    if found := re.search(r'"""(.+?)"""', text, re.S):
        text = found[1].strip()
    for left, right in (("“", "”"), ('"', '"'), ("「", "」")):
        if len(text) > 2 and text[0] == left and text[-1] == right:
            inner = text[1:-1]
            if left not in inner and right not in inner:
                text = inner.strip()
    return text


class QzoneService:
    def __init__(self, app: App) -> None:
        self.app = app
        # 账号 -> (所属的平台实例, 登录好的网页接口)
        self._zones: dict[Bot, tuple[BaseOps, WebZone]] = {}
        # (平台, 账号, 说说作者, 编号) -> 说说
        self._known: dict[tuple[str, str, str, str], Post] = {}
        # (平台, 账号, 会话, 发指令的人) -> (时间, 列出的说说)
        self._lists: dict[tuple[str, str, str, str], tuple[float, list[Post]]] = {}
        # 正在评论的说说，避免指令和自动评论撞在一起
        self._busy: set[tuple[str, str, str, str]] = set()
        # 正在进行的定时任务：(种类, 平台, 账号)
        self._running: set[tuple[str, str, str]] = set()
        self._checked: datetime | None = None

    def handlers(self) -> dict[str, Any]:
        return {
            "zone_view": self.cmd_view,
            "zone_like": self.cmd_like,
            "zone_comment": self.cmd_comment,
            "zone_reply": self.cmd_reply,
            "zone_publish": self.cmd_publish,
            "zone_delete": self.cmd_delete,
            "zone_visitors": self.cmd_visitors,
        }

    # ---------- 接口 ----------

    async def _zone(self, ops: BaseOps, ctx: Ctx) -> WebZone | ActionZone:
        key = (ops.platform_id, ops.bot_id(ctx))
        owner, web = self._zones.get(key, (None, None))
        # 平台重启后换了实例，旧实例已经取不到登录信息
        if web is not None and owner is ops:
            return web
        me = Ctx(ops.platform_id, "", "", ops.bot_id(ctx))
        web = WebZone(lambda: ops.zone_cookies(me))
        try:
            await web.login()
        except Unreachable:
            raise
        except (OpError, ZoneError) as exc:
            logger.info("[社交] 改用协议端的说说接口：%s", exc)
            # 不记下来，下次再试网页接口
            return ActionZone(lambda name, **kw: ops.zone_call(me, name, **kw))
        self._zones[key] = (ops, web)
        return web

    async def _do(self, ops: BaseOps, ctx: Ctx, method: str, *params: Any) -> Any:
        zone = await self._zone(ops, ctx)
        try:
            return await getattr(zone, method)(*params)
        except ZoneError as exc:
            raise OpError(str(exc)) from exc

    def _remember(self, ops: BaseOps, ctx: Ctx, posts: list[Post]) -> list[Post]:
        for post in posts:
            key = (ops.platform_id, ops.bot_id(ctx), *post.key)
            self._known.pop(key, None)
            self._known[key] = post
        for key in list(self._known)[: max(0, len(self._known) - KNOWN_MAX)]:
            del self._known[key]
        return posts

    async def read(
        self, ops: BaseOps, ctx: Ctx, uin: str, start: int, count: int
    ) -> list[Post]:
        """uin 为空时读好友动态。"""
        if uin:
            posts = await self._do(ops, ctx, "posts", uin, start, count)
        else:
            posts = await self._do(ops, ctx, "feeds", start, count)
        return self._remember(ops, ctx, posts)

    async def detail(self, ops: BaseOps, ctx: Ctx, uin: str, tid: str) -> Post:
        key = (ops.platform_id, ops.bot_id(ctx), uin, tid)
        post = self._known.get(key) or Post(uin, tid)
        found = await self._do(ops, ctx, "detail", post)
        return self._remember(ops, ctx, [found])[0]

    async def like(self, ops: BaseOps, ctx: Ctx, post: Post) -> None:
        await self._do(ops, ctx, "like", post)

    async def comment(
        self, ops: BaseOps, ctx: Ctx, post: Post, text: str = "", umo: str = ""
    ) -> str:
        """评论一条说说，不写内容时由大模型写；返回评论的内容。"""
        key = (ops.platform_id, ops.bot_id(ctx), *post.key)
        if key in self._busy:
            raise OpError("正在评论这条说说")
        self._busy.add(key)
        try:
            text = text.strip() or await self.write_comment(ops, post, umo)
            await self._do(ops, ctx, "comment", post, text)
        finally:
            self._busy.discard(key)
        if self.config(ops.platform_id)["like"]:
            try:
                await self.like(ops, ctx, post)
            except OpError as exc:
                logger.warning("[社交] 评论后点赞失败：%s", exc)
        return text

    async def reply(
        self,
        ops: BaseOps,
        ctx: Ctx,
        post: Post,
        comment: Comment,
        text: str = "",
        umo: str = "",
    ) -> str:
        if not comment.id:
            raise OpError("这条评论没有编号，不能回复")
        main = comment
        if comment.parent:
            main = next(
                (
                    x
                    for x in post.comments
                    if not x.parent
                    and x.id == comment.parent
                    and comment.parent_user in ("", x.user_id)
                ),
                None,
            )
            if main is None:
                raise OpError("找不到这条回复所在的评论")
        text = text.strip() or await self.write_reply(ops, post, comment, umo)
        await self._do(ops, ctx, "reply", post, main, comment, text)
        return text

    async def publish(
        self, ops: BaseOps, ctx: Ctx, text: str, images: list[bytes]
    ) -> Post:
        if not text and not images:
            raise OpError("请填写内容或添加图片")
        tid = await self._do(ops, ctx, "publish", text, images[:IMAGES_MAX])
        return Post(ops.bot_id(ctx), tid, text=text, at=int(time.time()))

    async def delete(self, ops: BaseOps, ctx: Ctx, post: Post) -> None:
        if post.user_id != ops.bot_id(ctx):
            raise OpError("只能删除机器人自己的说说")
        await self._do(ops, ctx, "delete", post.tid)
        for _, posts in self._lists.values():
            # 序号不变，其他说说还能用原来的序号
            for index, old in enumerate(posts):
                if old.key == post.key:
                    posts[index] = Post("", "")

    async def visitors(self, ops: BaseOps, ctx: Ctx) -> Any:
        return await self._do(ops, ctx, "visitors")

    # ---------- 大模型 ----------

    async def _ask(
        self,
        ops: BaseOps,
        kind: str,
        umo: str,
        images: list[str] | None = None,
        **values: Any,
    ) -> str:
        stats = self.app.stats
        # 没有会话时（定时、页面）用默认的模型和人格
        umo = umo or f"{ops.platform_id}:FriendMessage:qzone"
        custom = self.app.store.settings()[f"stats_prompt_{kind}"]
        prompt = fill(kind, custom, **values)
        system = await stats._persona(FOLLOW_PERSONA, umo, ops.inst.meta().name)
        ids = stats._providers(umo)
        if not ids:
            raise OpError("没有可用的模型，请先在 AstrBot 里添加")
        error: Exception | None = None
        # 不是所有模型都能看图，带图失败后只用文字再试
        for pictures in [images, None] if images else [None]:
            for provider in ids[:2]:
                try:
                    reply = await self.app.context.llm_generate(
                        chat_provider_id=provider,
                        prompt=prompt,
                        system_prompt=system or None,
                        **({"image_urls": pictures} if pictures else {}),
                    )
                except Exception as exc:
                    error = exc
                    logger.warning("[社交] 说说调用模型 %s 失败：%s", provider, exc)
                    continue
                if text := _tidy(str(reply.completion_text or "")):
                    return text
        raise OpError(f"大模型没有写出内容：{brief(str(error or '返回为空'), 100)}")

    async def write_comment(self, ops: BaseOps, post: Post, umo: str = "") -> str:
        text = await self._ask(
            ops,
            "feed_comment",
            umo,
            post.images[:IMAGES_MAX],
            post=post.content or "（没有文字）",
            author=post.name or post.user_id,
        )
        return re.sub(r"\s+", " ", text).rstrip("。")

    async def write_reply(
        self, ops: BaseOps, post: Post, comment: Comment, umo: str = ""
    ) -> str:
        text = await self._ask(
            ops,
            "feed_reply",
            umo,
            post=post.content or "（没有文字）",
            author=post.name or post.user_id,
            comment=f"{comment.name or comment.user_id}：{comment.text}",
        )
        return re.sub(r"\s+", " ", text).rstrip("。")

    async def write_post(self, ops: BaseOps, ctx: Ctx, umo: str = "") -> str:
        """挑一个最近有人聊天的群，根据聊天内容写一条说说。"""
        data = self.config(ops.platform_id)
        today = clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
        since = int((today - timedelta(days=data["post_days"] - 1)).timestamp())
        groups = [
            str(x["id"])
            for x in await ops.own_groups(ctx) or []
            if str(x["id"]) not in data["ignore_groups"]
        ]
        for gid in random.sample(groups, min(GROUP_TRIES, len(groups))):
            place = Ctx(ops.platform_id, gid, gid, ctx.self_id)
            try:
                rows = await ops.records(place, since, data["post_messages"])
            except OpError as exc:
                logger.info("[社交] 读取群 %s 的聊天记录失败：%s", gid, exc)
                continue
            lines = [
                f"{x.name or '群友'}：{_MENTION.sub('', x.text)}"
                for x in rows or []
                if x.text and x.user_id != ctx.self_id
            ]
            if lines:
                return await self._ask(ops, "feed_post", umo, messages="\n".join(lines))
        raise OpError("挑到的几个群最近都没有人聊天，没有可以写的内容")

    # ---------- 自动 ----------

    def config(self, pid: str) -> dict[str, Any]:
        return self.app.store.peek(pid, "", "qzone")

    def tick(self) -> None:
        now = clock.now()
        start, self._checked = self._checked or now, now
        for pid, ops in list(self.app.ops.items()):
            if "qzone" not in ops.caps:
                continue
            data = self.config(pid)
            for bot_id in ops.own_ids():
                ctx = Ctx(pid, "", "", bot_id)
                for kind, task in (
                    ("post", self.auto_publish),
                    ("comment", self.auto_comment),
                ):
                    key = (kind, pid, bot_id)
                    if (
                        data[f"{kind}_auto"]
                        and key not in self._running
                        and due(data[f"{kind}_times"], start, now)
                    ):
                        self._running.add(key)
                        ops.spawn(self._once(key, task(ops, ctx)), fresh=True)

    async def _once(self, key: tuple[str, str, str], task: Any) -> None:
        """时间写得很密时，上一轮没做完就不开始下一轮。"""
        try:
            await task
        finally:
            self._running.discard(key)

    async def _report(self, ops: BaseOps, ctx: Ctx, text: str) -> None:
        if self.config(ops.platform_id)["notify"]:
            await self.app.contact.notify(ops, ctx.self_id, text)

    async def auto_publish(self, ops: BaseOps, ctx: Ctx) -> None:
        try:
            post = await self.publish(ops, ctx, await self.write_post(ops, ctx), [])
        except Exception as exc:
            logger.warning("[社交] 定时发说说失败：%s", exc)
            await self._report(ops, ctx, f"定时发说说失败：{exc}")
            return
        await self._report(ops, ctx, f"已自动发表说说：\n{post.text}")

    def _wants(self, pid: str, bot_id: str, post: Post) -> bool:
        """自动评论只评论别人的、没有评论过的说说。"""
        return (
            post.user_id != bot_id
            and post.user_id not in self.config(pid)["ignore_users"]
            and (pid, bot_id, *post.key) not in self._busy
        )

    async def _comment_once(self, ops: BaseOps, ctx: Ctx, post: Post) -> str:
        """已经评论过时返回空。"""
        # 评论多的说说读不全，机器人自己的那条可能不在里面，所以另外记着
        key = f"zone:{ops.platform_id}:{ops.bot_id(ctx)}"
        mark = "/".join(post.key)
        store = self.app.stats.store
        if mark in json.loads(await store.meta(key) or "[]"):
            return ""
        full = await self.detail(ops, ctx, *post.key)
        text = ""
        if all(x.user_id != ops.bot_id(ctx) for x in full.comments):
            text = await self.comment(ops, ctx, full)
        done = json.loads(await store.meta(key) or "[]")
        await store.set_meta(key, json.dumps([*done, mark][-DONE_MAX:]))
        return text

    async def auto_comment(self, ops: BaseOps, ctx: Ctx) -> None:
        pid, bot_id = ops.platform_id, ops.bot_id(ctx)
        lines, failed = [], 0
        try:
            posts = await self.read(ops, ctx, "", 0, self.config(pid)["comment_max"])
        except OpError as exc:
            logger.warning("[社交] 定时评论说说失败：%s", exc)
            await self._report(ops, ctx, f"定时评论说说失败：{exc}")
            return
        for post in posts:
            if not self._wants(pid, bot_id, post):
                continue
            try:
                text = await self._comment_once(ops, ctx, post)
            except Exception as exc:
                failed += 1
                logger.warning("[社交] 自动评论 %s 的说说失败：%s", post.user_id, exc)
                continue
            if text:
                lines.append(f"{post.name or post.user_id}：{text}")
                await asyncio.sleep(random.uniform(*PAUSE))
        if lines or failed:
            head = f"已自动评论 {len(lines)} 条说说"
            head += f"，{failed} 条失败" if failed else ""
            await self._report(ops, ctx, "\n".join([head, *lines]))

    def observe(self, ops: BaseOps, ctx: Ctx, event: Any, command: bool) -> None:
        """有人在群里说话时，按概率去评论他最新的说说。"""
        if "qzone" not in ops.caps or command:
            return
        data, uid = self.config(ctx.platform_id), str(event.get_sender_id() or "")
        if not data["chance"] or random.random() * 100 >= data["chance"]:
            return
        if not is_id(uid) or uid in ops.own_ids() or uid in data["ignore_users"]:
            return
        place = Ctx(ctx.platform_id, ctx.group_id, ctx.target, ctx.self_id)
        ops.spawn(self._comment_speaker(ops, place, uid), fresh=True)

    async def _comment_speaker(self, ops: BaseOps, ctx: Ctx, uid: str) -> None:
        try:
            posts = await self.read(ops, ctx, uid, 0, 1)
            if not posts or not self._wants(ops.platform_id, ops.bot_id(ctx), posts[0]):
                return
            text = await self._comment_once(ops, ctx, posts[0])
        except Exception as exc:
            # 对方没有开放空间是常事
            logger.info("[社交] 没有评论 %s 的说说：%s", uid, exc)
            return
        if not text:
            return
        where = self.config(ops.platform_id)["chance_notify"]
        name = posts[0].name or await self.app.name_of(ops, ctx, uid)
        line = f"评论了{name}的说说「{brief(posts[0].text or '图片', 40)}」：{text}"
        try:
            if where == NOTIFY_GROUP:
                await ops.send(ctx, [Plain(line)])
            elif where == NOTIFY_AUDITOR:
                await self.app.contact.notify(ops, ctx.self_id, f"已{line}")
        except Exception as exc:
            logger.warning("[社交] 发送评论通知失败：%s", exc)

    # ---------- 卡片 ----------

    async def _picture(self, url: str, crop: bool) -> str:
        try:
            async with asyncio.timeout(IMAGE_TIMEOUT):
                data = await read_media(url, public=True)
            return await asyncio.to_thread(shrink, data, CARD_IMAGE, crop)
        except Exception as exc:
            logger.debug("[社交] 说说的图片读取失败：%s", exc)
            return ""

    async def card(self, ops: BaseOps, ctx: Ctx, posts: list[Post]) -> bytes:
        people = {x.user_id: x.name for x in posts}
        avatars = await self.app.stats.avatars.load(ops, ctx, people)
        rows = []
        for index, post in enumerate(posts, 1):
            images = await asyncio.gather(
                *(
                    self._picture(x, len(post.images) > 1)
                    for x in post.images[:IMAGES_MAX]
                )
            )
            rows.append(
                {
                    "index": index,
                    "avatar": avatars[post.user_id],
                    "name": post.name or post.user_id,
                    "time": _when(post.at),
                    "text": post.text,
                    "forward": post.forward,
                    "video": bool(post.videos),
                    "images": [x for x in images if x],
                    "comments": [
                        {
                            "index": i,
                            "name": x.name or x.user_id,
                            "text": x.text,
                            "sub": bool(x.parent),
                        }
                        for i, x in enumerate(post.comments[:CARD_COMMENTS], 1)
                    ],
                    "more": max(0, len(post.comments) - CARD_COMMENTS),
                }
            )
        page = cards().get_template("feed.html").render(posts=rows)
        return await self.app.stats.renderer.image(page, CARD_WIDTH, "high")

    @staticmethod
    def text(posts: list[Post]) -> str:
        parts = []
        for index, post in enumerate(posts, 1):
            lines = [
                f"{index}. {post.name or post.user_id}　{_when(post.at)}",
                post.content or "（没有文字）",
            ]
            lines += [
                f"{'　↳ ' if x.parent else ''}[{i}] {x.name or x.user_id}：{x.text}"
                for i, x in enumerate(post.comments[:CARD_COMMENTS], 1)
            ]
            parts.append("\n".join(lines))
        return "\n\n".join(parts)

    async def show(self, ops: BaseOps, ctx: Ctx, posts: list[Post]) -> list[Any]:
        """说说的图片；画不出来时改用文字。"""
        try:
            return [Image.fromBytes(await self.card(ops, ctx, posts))]
        except RenderError as exc:
            logger.warning("[社交] 说说图片生成失败，改发文字：%s", exc)
        return [Plain(self.text(posts))]

    # ---------- 选说说 ----------

    def _list_key(self, call: Call) -> tuple[str, str, str, str]:
        ctx = call.ctx
        place = ctx.target or f"*{call.sender}"
        return call.ops.platform_id, call.ops.bot_id(ctx), place, call.sender

    def _listed(self, call: Call) -> list[Post]:
        """这个人在这个会话里刚看过的说说。"""
        at, posts = self._lists.get(self._list_key(call), (0.0, []))
        return posts if time.monotonic() - at < LIST_SECONDS and at else []

    def _save_list(self, call: Call, posts: list[Post]) -> None:
        now = time.monotonic()
        self._lists = {
            k: v for k, v in self._lists.items() if now - v[0] < LIST_SECONDS
        }
        if len(self._lists) >= LISTS_MAX:
            del self._lists[next(iter(self._lists))]
        self._lists[self._list_key(call)] = (now, posts)

    @staticmethod
    def _range(text: str) -> tuple[int, int] | None:
        """`2` 或 `1~3` -> (从第几条开始, 几条)，从 0 算；没有写时返回 None。"""
        if not text:
            return None
        found = re.fullmatch(r"(\d{1,4})(?:\s*[~～\-]\s*(\d{1,4}))?", text)
        first = int(found[1]) if found else 0
        last = int(found[2] or first) if found else 0
        if not first or last < first:
            raise OpError("序号应为 2 或 1~3 这样的写法")
        if last - first >= VIEW_MAX:
            raise OpError(f"一次最多 {VIEW_MAX} 条")
        return first - 1, last - first + 1

    async def pick(self, call: Call, words: str = "", default: int = 1) -> list[Post]:
        """按「[@群友] [序号]」找说说。

        没有 @ 人时，序号指刚才「看说说」列出的那些；没有看过就是好友动态里的第几条。
        """
        words = words.strip()
        uin = call.targets[0].user_id if call.targets else ""
        found = re.match(r"(\d{5,12})(?:\s+|$)", words)
        if not uin and found:
            uin, words = found[1], words[found.end() :].strip()
        chosen = self._range(words)
        listed = [] if uin else self._listed(call)
        if listed:
            start, count = chosen or (0, 1)
            posts = [x for x in listed[start : start + count] if x.tid]
            if not posts:
                raise OpError(f"刚才只列出了 {len(listed)} 条说说")
            return posts
        start, count = chosen or (0, default)
        posts = await self.read(call.ops, call.ctx, uin, start, count)
        if not posts:
            raise OpError("没有看到说说，可能是对方没有发过，或者没有对机器人开放")
        return posts

    async def _full(self, call: Call, posts: list[Post]) -> list[Post]:
        """补上评论；个别读不到时用列表里的内容。"""

        async def one(post: Post) -> Post:
            try:
                return await self.detail(call.ops, call.ctx, *post.key)
            except OpError as exc:
                logger.info("[社交] 读取说说详情失败：%s", exc)
                return post

        return list(await asyncio.gather(*map(one, posts)))

    # ---------- 指令 ----------

    async def cmd_view(self, call: Call) -> list[Any]:
        # 看说说总是重新读，不看刚才的列表
        self._lists.pop(self._list_key(call), None)
        count = self.config(call.ops.platform_id)["count"]
        posts = await self._full(call, await self.pick(call, call.args, count))
        self._save_list(call, posts)
        return await self.show(call.ops, call.ctx, posts)

    async def cmd_like(self, call: Call) -> str:
        posts = await self.pick(call, call.args)
        for post in posts:
            await self.like(call.ops, call.ctx, post)
        return f"已给 {_names(posts)} 的说说点赞"

    async def cmd_comment(self, call: Call) -> str:
        lines = []
        for post in await self.pick(call, call.args):
            text = await self.comment(
                call.ops, call.ctx, post, umo=call.event.unified_msg_origin
            )
            lines.append(f"已评论{post.name or post.user_id}：{text}")
        return "\n".join(lines)

    async def cmd_reply(self, call: Call) -> str:
        words = call.args.split()
        if len(words) > 2 or not all(x.isdecimal() and len(x) < 5 for x in words):
            return "用法：回评 [说说序号] [评论序号]，先用「看说说」查看序号"
        listed = self._listed(call)
        if not listed:
            return "请先用「看说说」查看要回复的说说"
        if len(words) == 1 and len(listed) == 1:
            # 只列了一条时，写的就是评论的序号
            words = ["1", *words]
        number = int(words[0]) if words else 1
        if not 1 <= number <= len(listed) or not listed[number - 1].tid:
            return f"刚才只列出了 {len(listed)} 条说说"
        post = listed[number - 1]
        me = call.ops.bot_id(call.ctx)
        if len(words) == 2:
            index = int(words[1])
            if not 1 <= index <= len(post.comments):
                return f"这条说说只有 {len(post.comments)} 条评论"
            comment = post.comments[index - 1]
        else:
            others = [x for x in post.comments if x.user_id != me]
            if not others:
                return "这条说说还没有别人的评论"
            comment = others[-1]
        text = await self.reply(
            call.ops, call.ctx, post, comment, umo=call.event.unified_msg_origin
        )
        return f"已回复{comment.name or comment.user_id}：{text}"

    async def images_in(self, call: Call) -> list[bytes]:
        chain = list(call.event.get_messages())
        chain += call.quote.chain if call.quote else []
        urls = [
            str(x.url or x.file or x.path or "") for x in chain if isinstance(x, Image)
        ]
        return [await read_image(x) for x in urls[:IMAGES_MAX] if x]

    async def cmd_publish(self, call: Call) -> str:
        text, images = call.args.strip(), await self.images_in(call)
        if not text and not images:
            text = await self.write_post(
                call.ops, call.ctx, call.event.unified_msg_origin
            )
        post = await self.publish(call.ops, call.ctx, text, images)
        return f"已发表说说：\n{post.text}" if post.text else "已发表说说"

    async def cmd_delete(self, call: Call) -> str:
        me = call.ops.bot_id(call.ctx)
        listed = [x for x in self._listed(call) if x.tid]
        chosen = self._range(call.args.strip()) or (0, 1)
        if chosen[1] != 1:
            return "一次只能删除一条"
        if listed and all(x.user_id == me for x in listed):
            (post,) = await self.pick(call, call.args)
        else:
            posts = await self.read(call.ops, call.ctx, me, *chosen)
            if not posts:
                return "没有这一条说说"
            post = posts[0]
        await self.delete(call.ops, call.ctx, post)
        return f"已删除说说：{brief(post.text or '（图片）', 60)}"

    async def cmd_visitors(self, call: Call) -> str:
        rows, today, total = await self.visitors(call.ops, call.ctx)
        lines = [f"今日访客 {today} 人，最近 30 天 {total} 人"]
        for x in rows[:VIEW_MAX]:
            lines.append(
                " ".join(filter(None, (_when(x.at), x.name, x.source, x.note)))
            )
        return "\n".join(lines)

    # ---------- 大模型工具 ----------

    async def tool(
        self, call: Call, action: str, uin: str, index: str, text: str
    ) -> dict[str, Any] | str:
        ops, ctx, umo = call.ops, call.ctx, call.event.unified_msg_origin
        words = f"{uin} {index}".strip()
        if action == "view":
            self._lists.pop(self._list_key(call), None)
            count = self.config(ops.platform_id)["count"]
            posts = await self._full(call, await self.pick(call, words, count))
            self._save_list(call, posts)
            return {"posts": [_plain(i, x) for i, x in enumerate(posts, 1)]}
        if action == "visitors":
            return await self.cmd_visitors(call)
        if action == "publish":
            images = await self.images_in(call)
            text = text or ("" if images else await self.write_post(ops, ctx, umo))
            post = await self.publish(ops, ctx, text, images)
            return {"published": post.text, "images": len(images)}
        if action == "delete":
            call.args = index
            return await self.cmd_delete(call)
        if action == "reply":
            first, _, second = index.partition(".")
            listed = self._listed(call)
            if not second or not first.isdecimal() or not second.isdecimal():
                raise OpError("index 应写成「说说序号.评论序号」，如 1.2")
            if not 1 <= int(first) <= len(listed):
                raise OpError("请先用 view_feed 查看说说")
            post = listed[int(first) - 1]
            if not 1 <= int(second) <= len(post.comments):
                raise OpError("没有这条评论")
            comment = post.comments[int(second) - 1]
            done = await self.reply(ops, ctx, post, comment, text, umo)
            return {"replied_to": comment.name, "text": done}
        (post, *_) = await self.pick(call, words)
        if action == "like":
            await self.like(ops, ctx, post)
            return f"已给 {post.name or post.user_id} 的说说点赞"
        done = await self.comment(ops, ctx, post, text, umo)
        return {"commented_on": post.name or post.user_id, "text": done}


def _when(at: int) -> str:
    return clock.local(at).strftime("%Y-%m-%d %H:%M") if at else ""


def _names(posts: list[Post]) -> str:
    return "、".join(dict.fromkeys(x.name or x.user_id for x in posts))


def _plain(index: int, post: Post) -> dict[str, Any]:
    return {
        "index": index,
        "user_id": post.user_id,
        "name": post.name,
        "time": _when(post.at),
        "text": post.content,
        "comments": [
            f"{index}.{i} {x.name}（{x.user_id}）：{x.text}"
            for i, x in enumerate(post.comments[:CARD_COMMENTS], 1)
        ],
    }
