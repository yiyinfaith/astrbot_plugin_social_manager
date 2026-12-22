"""用大模型分析聊天记录：话题、群友称号、金句和锐评。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger

from .. import clock
from ..platforms.base import OpError, brief
from .options import QUALITY, QUOTES, TITLES, TOPICS
from .prompts import fill, substitute
from .store import Message

_KINDS = {TOPICS: "topics", TITLES: "titles", QUOTES: "quotes", QUALITY: "quality"}

# 交给大模型的聊天记录最多这么长，超过时去掉较早的
LOG_CHARS = 120_000
CALL_SECONDS = 600
# 表情、标点之类的单条太短的消息，对分析没有帮助
_WORD = re.compile(r"\w")
_MENTIONED = re.compile(r"\[([\w.:@-]{1,128})\]")
_CALLED = re.compile(r"@\[([\w.:@-]{1,128})\]")


class AnalysisError(OpError):
    """分析没有完成，消息可以直接展示给用户。"""


@dataclass
class Tokens:
    input: int = 0
    output: int = 0

    def add(self, usage: Any) -> None:
        self.input += int(getattr(usage, "input", 0) or 0)
        self.output += int(getattr(usage, "output", 0) or 0)

    def data(self) -> dict[str, int]:
        return {
            "input": self.input,
            "output": self.output,
            "total": self.input + self.output,
        }


@dataclass
class Models:
    """这次分析用的模型、提示词和人格。"""

    # (用途, 提示词) -> 回复；出错时抛异常
    ask: Callable[[str, str], Any]
    prompts: dict[str, str]
    # 遇到这种错误不用再试
    fatal: Callable[[BaseException], bool]
    tokens: Tokens = field(default_factory=Tokens)

    async def json(self, kind: str, prompt: str, check: Callable[[Any], Any]) -> Any:
        """问一次并解析成 JSON；内容不能用时再问一次。"""
        problem = "没有返回内容"
        for attempt in range(2):
            try:
                async with asyncio.timeout(CALL_SECONDS):
                    reply = await self.ask(kind, prompt)
            except Exception as exc:
                if self.fatal(exc):
                    raise
                problem = brief(str(exc) or type(exc).__name__, 120)
                logger.warning("[社交] 群分析调用模型失败：%s", problem)
                continue
            self.tokens.add(getattr(reply, "usage", None))
            text = str(getattr(reply, "completion_text", "") or "")
            try:
                return check(parse_json(text))
            except ValueError as exc:
                problem = str(exc)
                logger.warning(
                    "[社交] 群分析第 %s 次的结果用不了（%s）：%s",
                    attempt + 1,
                    problem,
                    brief(text, 200),
                )
        raise AnalysisError(problem)


# ---------- 解析模型的回复 ----------


def _repair(text: str) -> str:
    """修常见的小毛病：中文标点当成语法符号、多余的逗号、说到一半断掉。"""
    out: list[str] = []
    stack: list[str] = []
    inside = escaped = False
    marks = {"：": ":", "，": ",", "【": "[", "】": "]", "“": '"', "”": '"'}
    for index, char in enumerate(text):
        if inside:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                # 字符串里没转义的引号：后面不是语法符号，就当成内容
                rest = text[index + 1 :].lstrip()
                if rest and rest[0] not in ",:]}，：】":
                    out.append('\\"')
                    continue
                inside = False
            elif char in "\n\r\t":
                char = "\\n"
            out.append(char)
            continue
        char = marks.get(char, char)
        if char == '"':
            inside = True
        elif char in "[{":
            stack.append("]" if char == "[" else "}")
        elif char in "]}":
            if not stack:
                break
            stack.pop()
            while out and (out[-1].isspace() or out[-1] == ","):
                out.pop()
        out.append(char)
    if inside or stack:
        # 断在中间：退回到最后一个完整的对象，再把括号补齐
        joined = "".join(out)
        end = joined.rfind("}")
        if end < 0:
            return joined
        return _close(joined[: end + 1])
    return "".join(out)


def _close(text: str) -> str:
    stack: list[str] = []
    inside = escaped = False
    for char in text:
        if escaped:
            escaped = False
        elif inside and char == "\\":
            escaped = True
        elif char == '"':
            inside = not inside
        elif not inside and char in "[{":
            stack.append("]" if char == "[" else "}")
        elif not inside and char in "]}" and stack:
            stack.pop()
    return text + "".join(reversed(stack))


def parse_json(text: str) -> Any:
    """从回复里取出 JSON；取不出来抛 ValueError。"""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"```(?:json)?", "", text, flags=re.I).strip()
    if not re.search(r"[\[{]", text):
        raise ValueError("模型没有返回 JSON")
    decoder = json.JSONDecoder(strict=False)
    nothing = False
    # 正文前面可能有带括号的说明，逐个位置试
    for match in list(re.finditer(r"[\[{]", text))[:20]:
        rest = text[match.start() :]
        try:
            value, _ = decoder.raw_decode(rest)
        except ValueError:
            if not re.match(r"\[\s*\{|\{\s*[\"“]", rest):
                continue
            # 从最外层修起，不能只取到里面的一项
            try:
                value = json.loads(_repair(rest), strict=False)
            except ValueError:
                continue
        if value and (isinstance(value, dict) or isinstance(value[0], dict)):
            return value
        nothing = nothing or value == []
    if nothing:
        return []
    raise ValueError("模型返回的 JSON 不完整")


def _rows(data: Any) -> list[dict[str, Any]]:
    """要的是数组，但模型可能多包了一层。"""
    if isinstance(data, dict):
        inner = next((v for v in data.values() if isinstance(v, list)), None)
        data = inner if inner is not None else [data]
    if not isinstance(data, list):
        raise ValueError("模型返回的格式不对")
    return [x for x in data if isinstance(x, dict)]


def _text(row: dict[str, Any], key: str, limit: int) -> str:
    return str(row.get(key) or "").strip()[:limit]


def _uid(value: Any) -> str:
    return str(value or "").strip().strip("[]@ ")


def _percent(value: Any) -> float:
    try:
        number = float(str(value).strip().rstrip("%％"))
    except ValueError:
        return 0.0
    return min(max(number, 0.0), 100.0) if number == number else 0.0


def clean_topics(data: Any, people: dict[str, str], limit: int) -> list[dict]:
    result = []
    for row in _rows(data):
        topic, detail = _text(row, "topic", 60), _text(row, "detail", 2000)
        if not topic or not detail:
            continue
        who = row.get("contributors")
        ids = [_uid(x) for x in (who if isinstance(who, list) else [])]
        ids = [x for x in dict.fromkeys(ids) if x in people][:5]
        result.append({"topic": topic, "contributors": ids, "detail": detail})
    if data and not result:
        raise ValueError("模型没有给出可用的话题")
    return result[:limit]


def clean_titles(data: Any, people: dict[str, str], limit: int) -> list[dict]:
    result: dict[str, dict] = {}
    for row in _rows(data):
        uid, title = _uid(row.get("user_id")), _text(row, "title", 30)
        if uid not in people or not title:
            continue
        mbti = re.sub(r"[^A-Z]", "", _text(row, "mbti", 20).upper())[:4]
        result[uid] = {
            "user_id": uid,
            "title": title,
            "mbti": mbti if re.fullmatch(r"[EI][NS][FT][JP]", mbti) else "",
            "reason": _text(row, "reason", 500),
        }
    if not result:
        raise ValueError("模型没有给出可用的称号")
    return list(result.values())[:limit]


def clean_quotes(data: Any, people: dict[str, str], limit: int) -> list[dict]:
    result = []
    for row in _rows(data):
        content, sender = _text(row, "content", 500), _uid(row.get("sender"))
        if content and sender in people:
            reason = _text(row, "reason", 500)
            result.append({"content": content, "sender": sender, "reason": reason})
    if data and not result:
        raise ValueError("模型没有给出可用的金句")
    return result[:limit]


def clean_quality(data: Any) -> dict[str, Any]:
    if isinstance(data, list):
        data = next((x for x in data if isinstance(x, dict)), None)
    if not isinstance(data, dict):
        raise ValueError("模型返回的格式不对")
    raw = data.get("dimensions")
    rows = []
    for row in raw if isinstance(raw, list) else []:
        if isinstance(row, dict) and (name := _text(row, "name", 20)):
            rows.append(
                {
                    "name": name,
                    "percentage": _percent(row.get("percentage")),
                    "comment": _text(row, "comment", 500),
                }
            )
    rows = rows[:8]
    if not rows:
        raise ValueError("模型没有给出可用的点评")
    total = sum(x["percentage"] for x in rows)
    if total > 100:
        for row in rows:
            row["percentage"] = round(row["percentage"] * 100 / total, 1)
    return {
        "title": _text(data, "title", 60) or "聊天锐评",
        "subtitle": _text(data, "subtitle", 100),
        "dimensions": rows,
        "summary": _text(data, "summary", 1000),
    }


# ---------- 统计 ----------


def log_text(messages: list[Message], limit: int = 0) -> str:
    """交给大模型的聊天记录，旧的在前。"""
    lines: list[str] = []
    size = 0
    useful = [m for m in messages if _WORD.search(m.text)]
    for message in reversed(useful[-limit:] if limit else useful):
        text = re.sub(r"\s+", " ", message.text).strip()
        when = clock.local(message.at).strftime("%H:%M")
        line = f"[{when}] [{message.user_id}]: {text}"
        size += len(line) + 1
        if size > LOG_CHARS and lines:
            break
        lines.append(line)
    return "\n".join(reversed(lines))


def useful_count(messages: list[Message]) -> int:
    return sum(bool(_WORD.search(m.text)) for m in messages)


def names_of(messages: list[Message]) -> dict[str, str]:
    """用户 -> 最近用的昵称。"""
    result: dict[str, str] = {}
    for message in messages:
        result[message.user_id] = message.name or result.get(message.user_id, "")
    return {uid: name or uid for uid, name in result.items()}


def metrics(messages: list[Message]) -> dict[str, Any]:
    hours = [0] * 24
    for message in messages:
        hours[clock.local(message.at).hour] += 1
    top = max(range(24), key=lambda h: hours[h])
    return {
        "message_count": len(messages),
        "participant_count": len({m.user_id for m in messages}),
        "total_characters": sum(len(m.text) for m in messages),
        "emoji_count": sum(m.emoji for m in messages),
        "most_active_period": f"{top:02d}:00-{(top + 1) % 24:02d}:00"
        if messages
        else "",
        "hours": hours,
    }


def speakers_text(messages: list[Message], names: dict[str, str], limit: int) -> str:
    """发言较多的群友各自的特点。"""
    rows: dict[str, list[Message]] = {}
    for message in messages:
        rows.setdefault(message.user_id, []).append(message)
    ranked = sorted(rows.items(), key=lambda x: -len(x[1]))
    lines = []
    for uid, items in ranked[:limit]:
        texts = [m.text for m in items if m.text]
        night = sum(clock.local(m.at).hour < 6 for m in items)
        length = sum(map(len, texts)) / len(texts) if texts else 0
        lines.append(
            f"- [{uid}] 昵称 {brief(names.get(uid, uid), 30)}：发言 {len(items)} 条，"
            f"平均每条 {length:.0f} 字，表情 {sum(m.emoji for m in items)} 个，"
            f"0 点到 6 点发言 {night} 条，回复别人 {sum(bool(m.reply) for m in items)} 次"
        )
    return "\n".join(lines)


# ---------- 分析 ----------


@dataclass
class Limits:
    topics: int = 5
    titles: int = 8
    quotes: int = 5
    messages: int = 1000


async def _gather(tasks: dict[str, Any], errors: dict[str, str]) -> dict[str, Any]:
    """同时跑几个模块，一个失败不影响其他的。"""
    done = await asyncio.gather(*tasks.values(), return_exceptions=True)
    result: dict[str, Any] = {}
    for name, value in zip(tasks, done, strict=True):
        if isinstance(value, AnalysisError):
            errors[name] = str(value)
        elif isinstance(value, BaseException):
            # 没余额、被取消之类的，整个分析都不用继续
            raise value
        else:
            result[name] = value
    return result


def _jobs(
    models: Models,
    messages: list[Message],
    names: dict[str, str],
    modules: tuple[str, ...],
    limits: Limits,
) -> dict[str, Any]:
    """每个模块的调用；还没有开始执行。"""
    log = log_text(messages, limits.messages)

    def prompt(kind: str, **values: Any) -> str:
        return fill(kind, models.prompts.get(kind, ""), **values)

    jobs: dict[str, Any] = {}
    if TOPICS in modules:
        jobs[TOPICS] = models.json(
            "topics",
            prompt("topics", messages=log, count=limits.topics),
            lambda x: clean_topics(x, names, limits.topics),
        )
    if QUOTES in modules:
        jobs[QUOTES] = models.json(
            "quotes",
            prompt("quotes", messages=log, count=limits.quotes),
            lambda x: clean_quotes(x, names, limits.quotes),
        )
    if QUALITY in modules:
        jobs[QUALITY] = models.json(
            "quality", prompt("quality", messages=log), clean_quality
        )
    return jobs


def _titles_job(
    models: Models, messages: list[Message], names: dict[str, str], limit: int
) -> Any:
    users = speakers_text(messages, names, limit)
    return models.json(
        "titles",
        fill("titles", models.prompts.get("titles", ""), users=users),
        lambda x: clean_titles(x, names, limit),
    )


async def analyze_batch(
    models: Models,
    messages: list[Message],
    modules: tuple[str, ...],
    limits: Limits,
) -> dict[str, Any]:
    """先分析一部分聊天记录，出报告时再合并；称号要看全部时间，不在这里做。"""
    errors: dict[str, str] = {}
    names = names_of(messages)
    found = await _gather(_jobs(models, messages, names, modules, limits), errors)
    if errors and not found:
        raise AnalysisError(next(iter(errors.values())))
    return {
        "count": len(messages),
        "tokens": models.tokens.data(),
        **{_KINDS[name]: value for name, value in found.items()},
    }


def merge_topics(batches: list[dict[str, Any]], limit: int) -> list[dict]:
    """各批的话题合在一起：同名的合并，太多时留参与的人多、写得详细的，仍按时间排。"""
    merged: dict[str, dict] = {}
    for batch in batches:
        for topic in batch.get("topics") or []:
            key = re.sub(r"\W", "", topic["topic"]).lower()
            if old := merged.get(key):
                ids = [*old["contributors"], *topic["contributors"]]
                old["contributors"] = list(dict.fromkeys(ids))[:5]
                old["detail"] = f"{old['detail']}\n{topic['detail']}"[:2000]
            else:
                merged[key] = dict(topic)
    rows = list(merged.values())
    keep = sorted(
        range(len(rows)),
        key=lambda i: (-len(rows[i]["contributors"]), -len(rows[i]["detail"])),
    )[:limit]
    return [rows[i] for i in sorted(keep)]


def merge_quotes(batches: list[dict[str, Any]], limit: int) -> list[dict]:
    """每批轮流取一句，不会都来自同一段时间。"""
    lists = [list(b.get("quotes") or []) for b in batches]
    result: list[dict] = []
    seen: set[str] = set()
    while len(result) < limit and any(lists):
        for rows in lists:
            if rows and len(result) < limit:
                quote = rows.pop(0)
                if quote["content"] not in seen:
                    seen.add(quote["content"])
                    result.append(quote)
    return result


async def _merge_quality(
    models: Models, batches: list[dict[str, Any]]
) -> dict[str, Any] | None:
    reviews = [b for b in batches if b.get("quality")]
    if len(reviews) < 2:
        return reviews[0]["quality"] if reviews else None
    text = "\n\n".join(
        f"时段 {i}（{b['count']} 条消息）：\n"
        + json.dumps(b["quality"], ensure_ascii=False)
        for i, b in enumerate(reviews, 1)
    )
    try:
        return await models.json(
            "quality",
            fill("summary", models.prompts.get("summary", ""), reviews=text),
            clean_quality,
        )
    except AnalysisError as exc:
        # 合并不了就用消息最多的那一段
        logger.warning("[社交] 汇总锐评失败，改用消息最多的一段：%s", exc)
        return max(reviews, key=lambda b: b["count"])["quality"]


async def analyze(
    models: Models,
    messages: list[Message],
    modules: tuple[str, ...],
    limits: Limits,
    batches: list[dict[str, Any]] | None = None,
    rest: list[Message] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """分析一段时间的聊天，返回 (报告内容, 剩余部分的结果)。

    batches 是之前分批分析好的，rest 是还没分析的部分；没有分批时直接看全部。
    """
    names, errors = names_of(messages), {}
    part = messages if batches is None else (rest or [])
    jobs: dict[str, Any] = {}
    if part:
        jobs = _jobs(models, part, names, modules, limits)
    if TITLES in modules:
        jobs[TITLES] = _titles_job(models, messages, names, limits.titles)
    found = await _gather(jobs, errors)
    if errors and not found and not batches:
        raise AnalysisError(next(iter(errors.values())))
    result: dict[str, Any] = {
        "topics": found.get(TOPICS) or [],
        "titles": found.get(TITLES) or [],
        "quotes": found.get(QUOTES) or [],
        "quality": found.get(QUALITY),
    }
    fresh = None
    if batches is not None:
        fresh = {
            "count": len(part),
            "tokens": models.tokens.data(),
            **{_KINDS[k]: v for k, v in found.items() if k != TITLES},
        }
        everything = [*batches, fresh]
        result["topics"] = merge_topics(everything, limits.topics)
        result["quotes"] = merge_quotes(everything, limits.quotes)
        if QUALITY in modules:
            result["quality"] = await _merge_quality(models, everything)
        for batch in batches:
            used = batch.get("tokens") or {}
            models.tokens.input += int(used.get("input") or 0)
            models.tokens.output += int(used.get("output") or 0)
        if not part or errors.keys() & {TOPICS, QUOTES, QUALITY}:
            # 没分析成的部分留着，下次还能再试
            fresh = None
    shown = {
        *(x for t in result["topics"] for x in t["contributors"]),
        *(x["user_id"] for x in result["titles"]),
        *(x["sender"] for x in result["quotes"]),
    }
    texts = [t["detail"] for t in result["topics"]]
    texts += [x["reason"] for x in [*result["titles"], *result["quotes"]]]
    texts += [x["content"] for x in result["quotes"]]
    if quality := result["quality"]:
        texts += [quality["summary"], *(d["comment"] for d in quality["dimensions"])]
    shown |= {uid for text in texts for uid in _MENTIONED.findall(text)}
    result["names"] = {uid: names[uid] for uid in shown if uid in names}
    # 被 @ 过但自己没发言的人，和只在之前那几批里发言的人，昵称要另外查
    called = {uid for m in messages for uid in _CALLED.findall(m.text)}
    called |= {x for t in result["topics"] for x in t["contributors"]}
    called |= {x["sender"] for x in result["quotes"]}
    result["unnamed"] = sorted(shown & called - names.keys())
    result["stats"] = metrics(messages)
    result["tokens"] = models.tokens.data()
    result["errors"] = errors
    return result, fresh


# ---------- 漫画分镜 ----------


def _chunks(value: Any, depth: int = 0) -> list[str]:
    if depth > 8:
        return []
    if isinstance(value, str):
        return [value.strip()] if len(value.strip()) >= 3 else []
    items = value.values() if isinstance(value, dict) else value
    if not isinstance(value, (dict, list)):
        return []
    return [text for item in items for text in _chunks(item, depth + 1)]


def clean_scene(data: Any) -> str:
    """分镜提示词。约定放在 scene 里，模型把分格拆到别的字段时一起拼上。"""
    scene = str(data.get("scene") or "").strip() if isinstance(data, dict) else ""
    rest = {k: v for k, v in data.items() if k != "scene"} if scene else data
    parts = [scene] if scene else []
    for chunk in _chunks(rest):
        if not any(chunk in old for old in parts):
            parts.append(chunk)
    if not parts:
        raise ValueError("模型没有给出分镜")
    return "\n\n".join(parts)


async def storyboard(models: Models, template: str, topics: list[dict]) -> str:
    """把话题改编成一张连环画的绘图提示词。"""
    content = "\n".join(
        f"{i}. 话题: {t['topic']}\n   详情: {t['detail']}"
        for i, t in enumerate(topics, 1)
    )
    prompt = substitute(
        template, "chat_content", {"chat_content": content, "topic_count": len(topics)}
    )
    return await models.json("comic", prompt, clean_scene)
