"""QQ 空间的网页接口。登录凭据向协议端要，过期后重新获取。"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections.abc import Awaitable, Callable
from http.cookies import SimpleCookie
from typing import Any

import aiohttp
import json5
from astrbot.api import logger
from bs4 import BeautifulSoup, Tag

from . import Comment, Post, Visitor, clean

HOME = "https://user.qzone.qq.com"
_TAOTAO = f"{HOME}/proxy/domain/taotao.qzone.qq.com/cgi-bin"
_H5 = "https://h5.qzone.qq.com/proxy/domain"
LIST = f"{HOME}/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6"
DETAIL = f"{HOME}/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msgdetail_v6"
FEEDS = f"{HOME}/proxy/domain/ic2.qzone.qq.com/cgi-bin/feeds/feeds3_html_more"
PUBLISH = f"{_TAOTAO}/emotion_cgi_publish_v6"
COMMENT = f"{_TAOTAO}/emotion_cgi_re_feeds"
LIKE = f"{HOME}/proxy/domain/w.qzone.qq.com/cgi-bin/likes/internal_dolike_app"
REPLY = f"{_H5}/taotao.qzone.qq.com/cgi-bin/emotion_cgi_re_feeds"
DELETE = f"{_H5}/taotao.qzone.qq.com/cgi-bin/emotion_cgi_delete_v6"
VISITORS = f"{_H5}/g.qzone.qq.com/cgi-bin/friendshow/cgi_get_visitor_more"
UPLOAD = "https://up.qzone.qq.com/cgi-bin/upload/cgi_upload_image"

AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)
TIMEOUT = 20
UPLOAD_TIMEOUT = 60
COOKIE_SECONDS = 600
# 结果不明：没有返回、返回的内容读不懂，操作可能已经成功
UNKNOWN = -1
EXPIRED = -3000
IMAGE_EXPIRED = -100
SOURCES = {0: "访问空间", 13: "查看动态", 32: "手机 QQ", 41: "国际版 QQ"}


class ZoneError(Exception):
    """可以直接告诉用户的失败原因。"""


class Login:
    def __init__(self, cookies: str) -> None:
        values = {k: v.value for k, v in SimpleCookie(cookies).items()}
        self.uin = re.sub(r"^o0*", "", values.get("uin", ""), flags=re.I)
        if not self.uin.isdecimal():
            raise ZoneError("协议端没有返回 QQ 空间的登录凭据")
        self.skey = values.get("skey", "")
        self.p_skey = values.get("p_skey", "") or self.skey
        self.at = time.monotonic()

    @property
    def token(self) -> str:
        value = 5381
        for char in self.p_skey:
            value += (value << 5) + ord(char)
        return str(value & 0x7FFFFFFF)

    def cookies(self) -> dict[str, str]:
        return {"uin": f"o{self.uin}", "skey": self.skey, "p_skey": self.p_skey}


_TOKEN = re.compile(
    r'"[^"\\]*(?:\\.[^"\\]*)*"'
    r"|'[^'\\]*(?:\\.[^'\\]*)*'"
    r"|[A-Za-z_$][\w$]*(?:\s*:)?"
    r"|,(?=\s*[}\]])",
    re.S,
)
_ESCAPE = re.compile(r'\\x([0-9a-fA-F]{2})|\\(.)|"', re.S)


def _escape(match: re.Match[str]) -> str:
    if match[1]:
        return f"\\u00{match[1]}"
    if match[2] is None or match[2] == '"':
        return '\\"'
    if match[2] == "\n":
        return ""
    return match[0] if match[2] in "\\/bfnrtu" else match[2]


def _token(match: re.Match[str]) -> str:
    token = match[0]
    if token[0] in "\"'":
        return f'"{_ESCAPE.sub(_escape, token[1:-1])}"'
    if token == ",":
        return ""
    if token.endswith(":"):
        return f'"{token[:-1].rstrip()}":'
    return "null" if token in ("undefined", "NaN") else token


def _plain(text: str) -> Any:
    return json.loads(text, strict=False)


def _script(text: str) -> Any:
    """把 JS 对象的写法换成 JSON 再读。"""
    return json.loads(_TOKEN.sub(_token, text), strict=False)


def parse(text: str) -> dict[str, Any]:
    """返回值可能是 JSON、JSONP，也可能是键名不带引号的 JS 对象。"""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return {"code": UNKNOWN, "message": "QQ 空间没有返回内容"}
    if found := re.search(r"callback\s*\(\s*[^{]*(\{.*\})[^)]*\)", text, re.I | re.S):
        body = found[1]
    else:
        body = text[start : end + 1]
    # json5 很慢，几百 KB 的好友动态要十几秒，只在前两种都读不了时用
    for load in (_plain, _script, json5.loads):
        try:
            data = load(body)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return {"code": UNKNOWN, "message": "看不懂 QQ 空间返回的内容"}


def number(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _url(value: Any) -> str:
    """图片链接统一用 https，插件页面在 https 下显示不了 http 的图片。"""
    url = str(value or "")
    if url.startswith("//"):
        return f"https:{url}"
    return re.sub(
        r"^http://(?=[\w.-]*(?:qq\.com|qpic\.cn|qlogo\.cn)(?:[:/]|$))", "https://", url
    )


def _rows(value: Any) -> list[dict[str, Any]]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _comment(raw: dict[str, Any], parent: Comment | None = None) -> Comment:
    return Comment(
        str(raw.get("tid") or ""),
        str(raw.get("uin") or ""),
        clean(raw.get("name")),
        clean(raw.get("content")),
        number(raw.get("create_time")),
        parent.id if parent else "",
        parent.user_id if parent else "",
    )


def parse_post(raw: dict[str, Any]) -> Post:
    images = [
        next((_url(x[k]) for k in ("url2", "url3", "url1", "smallurl") if x.get(k)), "")
        for x in _rows(raw.get("pic"))
    ]
    videos = _rows(raw.get("video"))
    images += [_url(x.get("url1") or x.get("pic_url")) for x in videos]
    comments = []
    for row in _rows(raw.get("commentlist")):
        comments.append(main := _comment(row))
        comments += [_comment(x, main) for x in _rows(row.get("list_3"))]
    forward = raw.get("rt_con")
    return Post(
        str(raw.get("uin") or ""),
        str(raw.get("tid") or ""),
        clean(raw.get("name")),
        clean(raw.get("content")),
        clean(forward.get("content")) if isinstance(forward, dict) else "",
        [x for x in images if x],
        [_url(x["url3"]) for x in videos if x.get("url3")],
        number(raw.get("created_time")),
        comments,
    )


def _html_comment(item: Tag) -> Comment:
    content = item.select_one("div.comments-content")
    text = ""
    if content is not None:
        for button in content.select("div.comments-op"):
            button.decompose()
        text = content.get_text(" ", strip=True).split(":", 1)[-1]
    outer = item.find_parent("div", class_="mod-comments-sub")
    main = outer.find_parent("li", class_="comments-item") if outer else None
    return Comment(
        str(item.get("data-tid") or ""),
        str(item.get("data-uin") or ""),
        str(item.get("data-nick") or ""),
        clean(text),
        0,
        str(main.get("data-tid") or "") if main else "",
        str(main.get("data-uin") or "") if main else "",
    )


def parse_feed(raw: dict[str, Any]) -> Post | None:
    """好友动态里的一条，内容是网页片段；不是说说时返回 None。"""
    uin, tid, page = str(raw.get("uin") or ""), raw.get("key"), raw.get("html")
    if str(raw.get("appid")) != "311" or not (uin.isdecimal() and tid and page):
        return None
    soup = BeautifulSoup(page, "html.parser")
    text = soup.find("div", class_="f-info")
    quoted = soup.select_one("div.txt-box")
    forward = quoted.get_text(strip=True).split("：", 1)[-1] if quoted else ""
    images = [
        str(x.get("src") or "")
        for x in soup.select("div.img-box img, div.video-img img")
    ]
    video = soup.select_one("div.img-box.f-video-wrap.play")
    link = _url(video.get("url3")) if video else ""
    return Post(
        uin,
        str(tid),
        clean(raw.get("nickname")),
        clean(text.get_text(strip=True)) if text else "",
        clean(forward),
        # 地址里带 qzonestyle 的是表情和图标
        [_url(x) for x in dict.fromkeys(images) if x and "qzonestyle.gtimg" not in x],
        [link] if link else [],
        number(raw.get("abstime")),
        [_html_comment(x) for x in soup.select("li.comments-item.bor3")],
    )


class WebZone:
    """一个机器人账号的 QQ 空间。cookies 是取登录凭据的函数。"""

    def __init__(self, cookies: Callable[[], Awaitable[str]]) -> None:
        self._cookies = cookies
        self._login: Login | None = None
        self._lock = asyncio.Lock()

    async def login(self, old: Login | None = None) -> Login:
        """old 是刚发现已经失效的凭据，几个请求一起失效时只重新获取一次。"""
        async with self._lock:
            now = self._login
            if now is None or now is old or time.monotonic() - now.at > COOKIE_SECONDS:
                self._login = Login(await self._cookies())
            return self._login

    async def _request(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        timeout: int = TIMEOUT,
        build: Callable[[Login], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """build 用登录凭据算出要提交的内容；凭据失效时重新登录再试一次。"""
        login = await self.login()
        for last in (False, True):
            query = {"g_tk": login.token, **(params or {})}
            form = {**(data or {}), **(build(login) if build else {})}
            form = {key: str(value) for key, value in form.items()}
            try:
                async with (
                    aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=timeout)
                    ) as session,
                    session.request(
                        "POST" if form else "GET",
                        url,
                        params=query,
                        data=form or None,
                        cookies=login.cookies(),
                        headers={
                            "User-Agent": AGENT,
                            "Referer": f"{HOME}/{login.uin}",
                            "Origin": HOME,
                        },
                    ) as response,
                ):
                    status = response.status
                    text = await response.text(errors="replace")
            except (aiohttp.ClientError, TimeoutError) as exc:
                raise ZoneError(f"连不上 QQ 空间（{type(exc).__name__}）") from exc
            result = await asyncio.to_thread(parse, text)
            inner = result.get("data")
            inner_code = inner.get("ret") if isinstance(inner, dict) else None
            if (
                status != 401
                and result.get("code") != EXPIRED
                and inner_code != IMAGE_EXPIRED
            ):
                break
            if last:
                raise ZoneError("QQ 空间的登录凭据已失效，请稍后再试")
            login = await self.login(login)
        if "code" not in result and "ret" in result:
            result["code"] = number(result["ret"])
        if status == 403:
            result = {"code": 403, "message": "没有权限"}
        return result

    @staticmethod
    def _check(result: dict[str, Any], what: str) -> dict[str, Any]:
        code = result.get("code", UNKNOWN)
        if code == 0:
            return result
        reason = str(result.get("message") or result.get("msg") or f"错误码 {code}")
        logger.debug("[社交] QQ 空间返回失败：%s", str(result)[:500])
        raise ZoneError(f"{what}失败：{reason}")

    # ---------- 读取 ----------

    async def feeds(self, start: int, count: int) -> list[Post]:
        """好友动态里的说说，新的在前。"""
        login = await self.login()
        result = self._check(
            await self._request(
                FEEDS,
                {
                    "uin": login.uin,
                    "scope": 0,
                    "view": 1,
                    "filter": "all",
                    "flag": 1,
                    "applist": "all",
                    "pagenum": 1,
                    "aisortEndTime": 0,
                    "aisortOffset": 0,
                    "aisortBeginTime": 0,
                    "begintime": 0,
                    "format": "json",
                    "useutf8": 1,
                    "outputhtmlfeed": 1,
                },
            ),
            "读取好友动态",
        )
        data = result.get("data")
        rows = _rows(data.get("data")) if isinstance(data, dict) else []

        def read() -> list[Post]:
            return [x for x in map(parse_feed, rows) if x]

        return (await asyncio.to_thread(read))[start : start + count]

    async def posts(self, uin: str, start: int, count: int) -> list[Post]:
        """某个人的说说，新的在前。"""
        result = self._check(
            await self._request(
                LIST,
                {
                    "uin": uin,
                    "ftype": 0,
                    "sort": 0,
                    "pos": start,
                    "num": count,
                    "replynum": 100,
                    "callback": "_preloadCallback",
                    "code_version": 1,
                    "format": "json",
                    "need_comment": 1,
                    "need_private_comment": 1,
                },
            ),
            "读取说说",
        )
        found = [parse_post(x) for x in _rows(result.get("msglist"))]
        for post in found:
            post.user_id = post.user_id or uin
        return [x for x in found if x.tid]

    async def detail(self, post: Post) -> Post:
        """带上全部评论。"""
        params = {"uin": post.user_id, "tid": post.tid, "format": "jsonp"}
        raw = self._check(await self._request(DETAIL, params), "读取说说")
        found = parse_post(raw)
        if found.tid not in ("", post.tid):
            raise ZoneError("读取说说失败：返回的不是这一条")
        found.user_id, found.tid = post.key
        found.name = found.name or post.name
        found.at = found.at or post.at
        # 详情里的图片有时比列表少
        found.images = found.images or post.images
        return found

    async def visitors(self) -> tuple[list[Visitor], int, int]:
        """(最近的访客, 今天的人数, 最近 30 天的人数)"""
        login = await self.login()
        params = {"uin": login.uin, "mask": 7, "page": 1, "fupdate": 1, "clear": 1}
        raw = self._check(await self._request(VISITORS, params), "读取访客")
        data = raw.get("data")
        data = data if isinstance(data, dict) else {}
        found = []
        for row in _rows(data.get("items")):
            seen = _rows(row.get("shuoshuoes"))
            note = clean(seen[0].get("name")) if seen else ""
            source = SOURCES.get(number(row.get("src")), "其他")
            found.append(
                Visitor(
                    str(row.get("uin") or ""),
                    clean(row.get("name")) or "匿名",
                    number(row.get("time")),
                    f"{source}，隐身" if row.get("is_hide_visit") else source,
                    f"看了说说：{note}" if note else "",
                )
            )
        return found, number(data.get("todaycount")), number(data.get("totalcount"))

    # ---------- 操作 ----------

    async def _upload(self, image: bytes) -> tuple[str, str]:
        def build(login: Login) -> dict[str, Any]:
            return {
                "filename": "filename",
                "uploadtype": "1",
                "albumtype": "7",
                "skey": login.skey,
                "uin": login.uin,
                "p_skey": login.p_skey,
                "output_type": "json",
                "base64": "1",
                "picfile": base64.b64encode(image).decode(),
            }

        raw = await self._request(UPLOAD, timeout=UPLOAD_TIMEOUT, build=build)
        data = self._check(raw, "上传图片").get("data")
        try:
            picture = data["url"].split("&bo=", 1)[1]
            size = f"{data['height']},{data['width']}"
            value = (
                f",{data['albumid']},{data['lloc']},{data['sloc']},{data['type']},"
                f"{size},,{size}"
            )
        except (KeyError, IndexError, TypeError) as exc:
            raise ZoneError("上传图片失败：返回的内容不完整") from exc
        return picture, value

    async def publish(self, text: str, images: list[bytes]) -> str:
        login = await self.login()
        data = {
            "syn_tweet_verson": "1",
            "paramstr": "1",
            "who": "1",
            "con": text,
            "feedversion": "1",
            "ver": "1",
            "ugc_right": "1",
            "to_sign": "0",
            "hostuin": login.uin,
            "code_version": "1",
            "format": "json",
            "qzreferrer": f"{HOME}/{login.uin}",
        }
        if images:
            done = [await self._upload(x) for x in images]
            data |= {
                "pic_bo": ",".join(x for x, _ in done),
                "richtype": "1",
                "richval": "\t".join(x for _, x in done),
            }
        raw = await self._request(PUBLISH, {"uin": login.uin}, data)
        return str(self._check(raw, "发表说说").get("tid") or "")

    async def like(self, post: Post) -> None:
        login = await self.login()
        # 这里必须写 http，写成 https 时会返回成功但没有真的点赞
        target = f"http://user.qzone.qq.com/{post.user_id}/mood/{post.tid}"
        data = {
            "qzreferrer": f"{HOME}/{login.uin}",
            "opuin": login.uin,
            "unikey": target,
            "curkey": target,
            "appid": 311,
            "from": 1,
            "typeid": 0,
            "abstime": int(time.time()),
            "fid": post.tid,
            "active": 0,
            "format": "json",
            "fupdate": 1,
        }
        self._check(await self._request(LIKE, None, data), "点赞")

    async def comment(self, post: Post, text: str) -> str:
        login = await self.login()
        data = {
            "topicId": f"{post.user_id}_{post.tid}__1",
            "uin": login.uin,
            "hostUin": post.user_id,
            "feedsType": 100,
            "inCharset": "utf-8",
            "outCharset": "utf-8",
            "plat": "qzone",
            "source": "ic",
            "platformid": 52,
            "format": "fs",
            "ref": "feeds",
            "content": text,
        }
        raw = self._check(await self._request(COMMENT, None, data), "评论")
        return str(raw.get("tid") or "")

    async def reply(self, post: Post, main: Comment, to: Comment, text: str) -> None:
        """回复评论；main 是主评论，to 是要回复的那条，可以是楼中楼。"""
        login = await self.login()
        # 正文开头带上 @ 标记，对方才会收到提醒
        text = f"@{{uin:{to.user_id},nick:{to.name or to.user_id},auto:1}} {text}"
        topic = f"{post.user_id}_{post.tid}"
        data = {
            "hostUin": post.user_id,
            "topicId": topic,
            "content": text,
            "format": "json",
            "qzreferrer": f"{HOME}/{login.uin}/main",
            "commentId": main.id,
            "replyUin": to.user_id,
            "commentUin": main.user_id,
        }
        result = await self._request(COMMENT, None, data)
        if result.get("code", UNKNOWN) in (0, UNKNOWN):
            # 结果不明时不能换接口再发，否则可能回复两遍
            self._check(result, "回复")
            return
        data |= {
            "topicId": f"{topic}__1",
            "uin": login.uin,
            "feedsType": 100,
            "inCharset": "utf-8",
            "outCharset": "utf-8",
            "plat": "qzone",
            "source": "ic",
            "platformid": 50,
            "format": "fs",
            "ref": "feeds",
            "t1_uin": post.user_id,
            "t1_tid": post.tid,
            "t2_uin": to.user_id,
            "t2_tid": main.id,
            "richval": "",
            "richtype": "",
            "private": "0",
            "paramstr": "2",
        }
        self._check(await self._request(REPLY, None, data), "回复")

    async def delete(self, tid: str) -> None:
        login = await self.login()
        data = {
            "uin": login.uin,
            "topicId": f"{login.uin}_{tid}__1",
            "feedsType": 0,
            "feedsFlag": 0,
            "feedsKey": tid,
            "feedsAppid": 311,
            "feedsTime": int(time.time()),
            "fupdate": 1,
            "ref": "feeds",
            "qzreferrer": f"{HOME}/{login.uin}/main",
        }
        self._check(await self._request(DELETE, None, data), "删除说说")
