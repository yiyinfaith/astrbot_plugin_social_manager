"""把分析报告排成网页（交给文转图服务）或文字。"""

from __future__ import annotations

import html
import json
import re
from datetime import timedelta
from functools import lru_cache
from itertools import cycle
from pathlib import Path
from typing import Any

from jinja2 import ChoiceLoader, FileSystemLoader, select_autoescape
from jinja2.sandbox import SandboxedEnvironment
from markupsafe import Markup

from .. import clock
from .options import DEFAULT_THEME, MBTI, THEMES

ROOT = Path(__file__).parent
_DIR = ROOT / "templates" / "report"

# 主题缺少的组件用这个主题的
_FALLBACK = "scrapbook"

HIDDEN = "匿名群友"
# 锐评各个维度的颜色
_COLORS = ("#607d8b", "#2196f3", "#f44336", "#e91e63", "#ff9800", "#4caf50", "#009688")
_MENTION = re.compile(r"\[([\w.:@-]{1,128})\]")

# 主题用到的字体和装饰图片，国内外各有一套地址
_REPO = "SXP-Simon/astrbot_plugin_qq_group_daily_analysis@v6.2.2/assets"
_CDN = {False: "https://cdn.jsdmirror.com", True: "https://cdn.jsdelivr.net"}
_FONTS = {
    False: ("https://fonts.loli.net", "https://gstatic.loli.net"),
    True: ("https://fonts.googleapis.com", "https://fonts.gstatic.com"),
}

# 装饰图片加载失败时换另一个地址，还不行就不显示，免得留下破图的图标
_ON_ERROR = """<script>
document.addEventListener("error", function (event) {
  var img = event.target, hosts = HOSTS;
  if (img.tagName !== "IMG") return;
  var from = hosts.findIndex(function (x) { return img.src.indexOf(x) === 0; });
  if (from < 0 || img.dataset.again) { img.style.visibility = "hidden"; return; }
  img.dataset.again = "1";
  img.src = img.src.replace(hosts[from], hosts[1 - from]);
}, true);
</script>""".replace("HOSTS", json.dumps(list(_CDN.values())))


def _resources(overseas: bool) -> dict[str, Any]:
    cdn, (fonts, gstatic) = _CDN[overseas], _FONTS[overseas]
    assets = f"{cdn}/gh/{_REPO}"
    return {
        "report_language": None,
        "t2i_font_source": "Overseas" if overseas else "Mainland",
        "t2i_font_mode": "network",
        "t2i_google_fonts_mirror": fonts,
        "t2i_gstatic_mirror": gstatic,
        "t2i_npm_mirror": f"{cdn}/npm",
        "cdn_assets_base": assets,
        "t2i_atri_font_mirror": f"{assets}/ATRI",
        "t2i_miku_assets_mirror": f"{assets}/HatsuneMiku",
        "t2i_maria_assets_mirror": f"{assets}/maria",
        "avatar_reuse_registry": {},
        "avatar_reuse_aliases": {},
    }


def mirror_fonts(page: str, overseas: bool) -> str:
    """卡片模板里写的是谷歌字体的原地址，国内改用镜像。"""
    for old, new in zip(_FONTS[True], _FONTS[overseas], strict=True):
        page = page.replace(old, new)
    return page


@lru_cache(maxsize=16)
def _environment(theme: str) -> SandboxedEnvironment:
    return SandboxedEnvironment(
        loader=ChoiceLoader(
            [
                FileSystemLoader(str(_DIR / theme)),
                FileSystemLoader(str(_DIR / _FALLBACK)),
            ]
        ),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )


@lru_cache(maxsize=1)
def cards() -> SandboxedEnvironment:
    """发言榜和个人数据的卡片。"""
    return SandboxedEnvironment(
        loader=FileSystemLoader(str(ROOT / "templates" / "cards")),
        autoescape=True,
    )


@lru_cache(maxsize=1)
def _personality() -> dict[str, dict[str, list[str]]]:
    text = (ROOT / "personality.json").read_text(encoding="utf-8")
    return json.loads(text)


def people(report: dict[str, Any]) -> dict[str, str]:
    """报告里出现的人，出图前要准备好他们的头像。"""
    return dict(report.get("names") or {})


def _date(report: dict[str, Any]) -> str:
    end = clock.local(report["end_at"])
    text = f"{end.year}年{end.month:02d}月{end.day:02d}日"
    days = int(report.get("days") or 1)
    if days <= 1:
        return text
    start = end - timedelta(days - 1)
    head = f"{start.month:02d}月{start.day:02d}日"
    if start.year != end.year:
        head = f"{start.year}年{head}"
    return f"{head} - {text}"


class _Names:
    """把报告里的用户 ID 换成昵称或带头像的标签。"""

    def __init__(
        self, names: dict[str, str], avatars: dict[str, str], hide: bool
    ) -> None:
        self.names, self.avatars, self.hide = names, avatars, hide
        # 模型有时会漏写方括号；太短的数字可能只是普通数字，不处理
        ids = [re.escape(x) for x in names if len(x) >= 5]
        self._bare = (
            re.compile(rf"(?<![\w\[])({'|'.join(sorted(ids, key=len, reverse=True))})")
            if ids
            else None
        )

    def name(self, uid: str) -> str:
        return HIDDEN if self.hide else self.names.get(uid) or uid

    def _marked(self, text: str) -> str:
        if self._bare is None:
            return text
        return self._bare.sub(
            lambda m: m[0] if text[m.end() : m.end() + 1] == "]" else f"[{m[1]}]",
            text,
        )

    def plain(self, text: str) -> str:
        return _MENTION.sub(
            lambda m: self.name(m[1]) if m[1] in self.names else m[0],
            self._marked(text),
        )

    def capsule(self, uid: str) -> Markup:
        image = html.escape(self.avatars.get(uid, ""), quote=True)
        gap = "0" if self.hide else "4px"
        name = (
            ""
            if self.hide
            else '<span style="font-size:0.85em;color:inherit;font-weight:500;'
            f'line-height:1;">{html.escape(self.name(uid))}</span>'
        )
        return Markup(
            '<span class="user-capsule" style="display:inline-flex;align-items:center;'
            "background:rgba(0,0,0,0.05);padding:2px 6px 2px 2px;border-radius:12px;"
            "margin:0 2px;vertical-align:middle;border:1px solid rgba(0,0,0,0.1);"
            f'"><img src="{image}" style="width:18px;height:18px;border-radius:50%;'
            f'margin-right:{gap};display:block;">{name}</span>'
        )

    def rich(self, text: str) -> Markup:
        """已经转义好的 HTML。"""
        text = self._marked(str(text or ""))
        parts: list[str] = []
        last = 0
        for match in _MENTION.finditer(text):
            if match[1] in self.names:
                parts.append(html.escape(text[last : match.start()], quote=False))
                parts.append(self.capsule(match[1]))
                last = match.end()
        parts.append(html.escape(text[last:], quote=False))
        return Markup("".join(parts).replace("\n", "<br>"))


def _label(mbti: str, mode: str, overseas: bool) -> dict[str, Any]:
    display, image = _personality()[mode.lower()].get(mbti, ["", ""])
    return {
        "mbti": mbti,
        "profile_display": mbti if mode == MBTI else display,
        "profile_image": f"{_CDN[overseas]}/{image}" if image else "",
        "profile_image_opacity": 0.8,
        "profile_image_size_mode": "contain",
    }


def report_html(
    report: dict[str, Any],
    avatars: dict[str, str],
    theme: str,
    *,
    group_name: str,
    label: str = MBTI,
    hide_names: bool = False,
    overseas: bool = False,
) -> tuple[str, int]:
    """返回 (网页, 图片宽度)。"""
    if theme not in THEMES:
        theme = DEFAULT_THEME
    env = _environment(theme)
    shared = {**_resources(overseas), "hide_user_names": hide_names}
    who = _Names(people(report), avatars, hide_names)
    stats = report["stats"]

    def part(name: str, **values: Any) -> str:
        return env.get_template(f"{name}.html").render(**shared, **values)

    topics = [
        {
            "index": i,
            "topic": {"topic": t["topic"]},
            "contributors": Markup("").join(map(who.capsule, t["contributors"]))
            if hide_names
            else "、".join(map(who.name, t["contributors"])),
            "detail": who.rich(t["detail"]),
        }
        for i, t in enumerate(report["topics"], 1)
    ]
    titles = [
        {
            "name": who.name(t["user_id"]),
            "title": t["title"],
            "reason": who.rich(t["reason"]),
            "avatar_data": avatars.get(t["user_id"], ""),
            **_label(t["mbti"], label, overseas),
        }
        for t in report["titles"]
    ]
    quotes = [
        {
            "content": who.plain(q["content"]),
            "sender": who.name(q["sender"]),
            "reason": who.rich(q["reason"]),
            "avatar_url": avatars.get(q["sender"], ""),
        }
        for q in report["quotes"]
    ]
    most = max(stats["hours"]) or 1
    chart = [
        {"hour": hour, "count": count, "percentage": round(count * 100 / most, 1)}
        for hour, count in enumerate(stats["hours"])
    ]
    quality = ""
    if data := report["quality"]:
        quality = part(
            "chat_quality_item",
            title=data["title"],
            subtitle=data["subtitle"],
            dimensions=[
                {**d, "comment": who.rich(d["comment"]), "color": color}
                for d, color in zip(data["dimensions"], cycle(_COLORS), strict=False)
            ],
            summary=who.rich(data["summary"]),
        )
    tokens = report.get("tokens") or {}
    page = env.get_template("image_template.html").render(
        **shared,
        group_name=group_name,
        current_date=_date(report),
        current_datetime=clock.local(report["end_at"]).strftime("%Y-%m-%d %H:%M:%S"),
        message_count=stats["message_count"],
        participant_count=stats["participant_count"],
        total_characters=stats["total_characters"],
        emoji_count=stats["emoji_count"],
        most_active_period=stats["most_active_period"],
        topics_html=part("topic_item", topics=topics) if topics else "",
        titles_html=part("user_title_item", titles=titles) if titles else "",
        quotes_html=part("quote_item", quotes=quotes) if quotes else "",
        hourly_chart_html=part("activity_chart", chart_data=chart),
        chat_quality_html=quality,
        total_tokens=tokens.get("total", 0),
        prompt_tokens=tokens.get("input", 0),
        completion_tokens=tokens.get("output", 0),
    )
    return page.replace("<head>", f"<head>\n{_ON_ERROR}", 1), THEMES[theme][1]


def report_text(
    report: dict[str, Any],
    group_name: str,
    label: str = MBTI,
    hide_names: bool = False,
) -> str:
    who = _Names(people(report), {}, hide_names)
    stats = report["stats"]
    lines = [
        f"{group_name} · 群聊分析",
        _date(report),
        f"消息 {stats['message_count']} 条｜{stats['participant_count']} 人发言"
        f"｜{stats['total_characters']} 字｜表情 {stats['emoji_count']} 个",
        f"最活跃的时段：{stats['most_active_period']}",
    ]
    if report["topics"]:
        lines.append("\n【话题】")
        for i, topic in enumerate(report["topics"], 1):
            lines.append(f"{i}. {topic['topic']}")
            if topic["contributors"] and not hide_names:
                lines.append(f"参与：{'、'.join(map(who.name, topic['contributors']))}")
            lines.append(who.plain(topic["detail"]))
    if report["titles"]:
        lines.append("\n【群友称号】")
        for row in report["titles"]:
            kind = _label(row["mbti"], label, False)["profile_display"]
            tail = f"（{kind}）" if kind else ""
            lines.append(
                f"· {who.name(row['user_id'])}：{row['title']}{tail}\n"
                f"  {who.plain(row['reason'])}"
            )
    if report["quotes"]:
        lines.append("\n【金句】")
        for row in report["quotes"]:
            lines.append(
                f"· “{who.plain(row['content'])}” —— {who.name(row['sender'])}\n"
                f"  {who.plain(row['reason'])}"
            )
    if data := report["quality"]:
        lines.append(f"\n【{data['title']}】{data['subtitle']}")
        lines += [
            f"· {d['name']} {d['percentage']:g}%：{who.plain(d['comment'])}"
            for d in data["dimensions"]
        ]
        lines.append(who.plain(data["summary"]))
    return "\n".join(lines)
