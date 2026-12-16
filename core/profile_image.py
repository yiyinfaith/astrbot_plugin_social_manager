"""QQ 资料卡片：整理接口返回的资料，画成头像加文字的卡片。"""

from __future__ import annotations

import io
import random
import re
import textwrap
from collections.abc import Callable, Iterable
from datetime import date
from typing import Any

import emoji
from PIL import Image, ImageDraw, ImageFont

from . import clock
from .fonts import CARD_FONT, EMOJI_FONT, Fonts
from .platforms.base import to_int

FONT_SIZE = 35
LINE_HEIGHT = 40
PADDING = 10
BORDER = 10
RADIUS = 30
EMOJI_SHIFT = 10

_ROLES = {"owner": "群主", "admin": "管理员", "member": "成员"}
_BLOOD = {1: "A型", 2: "B型", 3: "O型", 4: "AB型", 5: "其他血型"}
_CAREERS = (
    "计算机/互联网/通信",
    "生产/工艺/制造",
    "医疗/护理/制药",
    "金融/银行/投资/保险",
    "商业/服务业/个体经营",
    "文化/广告/传媒",
    "娱乐/艺术/表演",
    "律师/法务",
    "教育/培训",
    "公务员/行政/事业单位",
    "模特",
    "空姐",
    "学生",
    "其他职业",
)
# (月日上限, 星座)
_STARS = (
    ((1, 19), "摩羯座"),
    ((2, 18), "水瓶座"),
    ((3, 20), "双鱼座"),
    ((4, 19), "白羊座"),
    ((5, 20), "金牛座"),
    ((6, 21), "双子座"),
    ((7, 22), "巨蟹座"),
    ((8, 22), "狮子座"),
    ((9, 22), "处女座"),
    ((10, 23), "天秤座"),
    ((11, 22), "天蝎座"),
    ((12, 21), "射手座"),
    ((12, 31), "摩羯座"),
)
_ANIMALS = "鼠🐀 牛🐂 虎🐅 兔🐇 龙🐉 蛇🐍 马🐎 羊🐏 猴🐒 鸡🐔 狗🐕 猪🐖".split()
_COUNTRIES = {"49": "中国", "250": "俄罗斯", "222": "特里尔", "217": "法国"}
_PROVINCES = {
    "98": "北京",
    "99": "天津/辽宁",
    "100": "冀/沪/吉",
    "101": "苏/豫/晋/黑/渝",
    "102": "浙/鄂/蒙/川",
    "103": "皖/湘/黔/陕",
    "104": "闽/粤/滇/甘/台",
    "105": "赣/桂/藏/青/港",
    "106": "鲁/琼/陕/宁/澳",
    "107": "新疆",
}


class _Info:
    """同一项资料在各协议端的字段名不同，按顺序取第一个有值的。"""

    def __init__(self, stranger: dict[str, Any], member: dict[str, Any]) -> None:
        self.stranger = stranger
        self.member = member

    def get(self, *keys: str) -> Any:
        for source in (self.stranger, self.member):
            for key in keys:
                if source.get(key) not in (None, ""):
                    return source[key]
        return None

    def text(self, *keys: str) -> str:
        value = self.get(*keys)
        return "" if value is None or value == "-" else str(value).strip()

    def number(self, *keys: str) -> int:
        return to_int(self.get(*keys))

    def group(self, key: str) -> Any:
        return self.member.get(key)

    def birthday(self) -> date | None:
        parts = [self.number(f"birthday_{x}") for x in ("year", "month", "day")]
        try:
            return date(*parts) if all(parts) else None
        except ValueError:
            return None


def _moment(value: Any, pattern: str) -> str:
    seconds = to_int(value)
    try:
        return clock.local(seconds).strftime(pattern) if seconds > 0 else ""
    except (OSError, OverflowError, ValueError):
        return ""


def _star(day: date | None) -> str:
    if day is None:
        return ""
    return next(name for end, name in _STARS if (day.month, day.day) <= end)


def _animal(day: date | None) -> str:
    """生肖以春节为界。"""
    if day is None:
        return ""
    year = day.year
    try:
        from zhdate import ZhDate

        if day < ZhDate(year, 1, 1).to_datetime().date():
            year -= 1
    except Exception:
        pass
    return _ANIMALS[(year - 2020) % 12]


def _level(info: _Info) -> str:
    if info.get("isHideQQLevel"):
        return "隐藏"
    level = rest = info.number("qqLevel", "qq_level") or to_int(
        info.stranger.get("level")
    )
    if level <= 0:
        return ""
    icons = ""
    for icon, unit in (("👑", 64), ("🌞", 16), ("🌙", 4), ("⭐", 1)):
        count, rest = divmod(rest, unit)
        icons += icon * min(count, 20)
    return f"{icons}({level})"


def _home(code: str) -> str:
    parts = code.split("-")
    if not code or code == "0-0-0":
        return ""
    if len(parts) < 2:
        return code
    country = _COUNTRIES.get(parts[0], f"外国{parts[0]}")
    if parts[0] != "49" or parts[1] == "0":
        return country
    return _PROVINCES.get(parts[1], f"{parts[1]}省")


def _address(info: _Info) -> str:
    country = info.text("country")
    places = [x for x in (info.text("province"), info.text("city")) if x]
    return "-".join(places) if places and country in ("", "中国") else country


def _career(number: int) -> str:
    if number <= 0:
        return ""
    return _CAREERS[number - 1] if number <= len(_CAREERS) else f"职业{number}"


def _labels(value: Any) -> str:
    items = value if isinstance(value, (list, tuple)) else [value]
    return "、".join(str(x) for x in items if x)


def _yes(*keys: str, text: str = "是") -> Callable[[_Info], str]:
    return lambda info: text if any(info.get(key) for key in keys) else ""


# 名称与 schema.PROFILE_FIELDS 一致；返回空字符串的不显示
_FIELDS: dict[str, Callable[[_Info], Any]] = {
    "QQ号": lambda x: x.text("user_id"),
    "UID": lambda x: x.text("uid"),
    "QID": lambda x: x.text("qid"),
    "昵称": lambda x: x.text("nickname", "nick"),
    "备注": lambda x: x.text("remark"),
    "群昵称": lambda x: x.group("card"),
    "群头衔": lambda x: x.group("title"),
    "群身份": lambda x: _ROLES.get(str(x.group("role")), x.group("role")),
    "性别": lambda x: {"male": "男", "female": "女"}.get(x.text("sex"), ""),
    "生日": lambda x: (day := x.birthday()) and f"{day:%Y-%m-%d}",
    "星座": lambda x: _star(x.birthday()),
    "生肖": lambda x: _animal(x.birthday()),
    "年龄": lambda x: (age := x.number("age")) > 0 and f"{age}岁",
    "血型": lambda x: _BLOOD.get(x.number("kBloodType"), ""),
    "电话": lambda x: x.text("phoneNum", "phone_num"),
    "邮箱": lambda x: x.text("eMail", "email"),
    "家乡": lambda x: _home(x.text("homeTown")),
    "现居": _address,
    "地区": lambda x: x.group("area"),
    "学校": lambda x: x.text("college"),
    "职位": lambda x: x.text("pos"),
    "职业": lambda x: _career(x.number("makeFriendCareer")),
    "个性标签": lambda x: _labels(x.get("labels")),
    "风险账号": _yes("unfriendly", text="有"),
    "机器人账号": _yes("is_robot"),
    "隐藏QQ等级": _yes("isHideQQLevel"),
    "特权图标": _yes("isHidePrivilegeIcon", text="隐藏"),
    "屏蔽用户": _yes("isBlock"),
    "免打扰": _yes("isMsgDisturb"),
    "特别关心": _yes("isSpecialCareOpen"),
    "空间特别关心": _yes("isSpecialCareZone"),
    "自定义状态": lambda x: x.text("customStatusDescInfo"),
    "企点企业": lambda x: x.text("qidian_enterprise_name"),
    "QQVIP": _yes("is_vip", "is_qq_vip", text="已开"),
    "年VIP": _yes("is_years_vip", text="已开"),
    "VIP等级": lambda x: x.number("vip_level") or "",
    "群等级": lambda x: (level := to_int(x.group("level"))) and f"{level}级",
    "QQ等级": _level,
    "加群时间": lambda x: _moment(x.group("join_time"), "%Y-%m-%d"),
    "最后发言": lambda x: _moment(x.group("last_sent_time"), "%Y-%m-%d %H:%M"),
    "注册时间": lambda x: _moment(x.get("reg_time"), "%Y年"),
    "登录天数": lambda x: (days := x.number("login_days")) > 0 and f"{days}天",
    "签名": lambda x: x.text("long_nick", "longNick"),
}


def profile_lines(
    stranger: dict[str, Any],
    member: dict[str, Any],
    items: Iterable[str],
    desensitize: bool = True,
) -> list[str]:
    info, lines = _Info(stranger, member), []
    for label in items:
        value = " ".join(str(_FIELDS[label](info) or "").split())
        if not value:
            continue
        if label == "电话" and desensitize:
            value = re.sub(r"(?<!\d)(\d{3})\d{4}(\d{4})(?!\d)", r"\1****\2", value)
        lines += textwrap.wrap(f"{label}：{value}", 15 if label == "签名" else 30)
    return lines


class ProfileImage:
    def __init__(self, fonts: Fonts) -> None:
        self.fonts = fonts

    def render(self, avatar: bytes, lines: list[str]) -> bytes:
        main = ImageFont.truetype(str(CARD_FONT), FONT_SIZE)
        symbols = ImageFont.truetype(str(EMOJI_FONT), FONT_SIZE)
        # 主字体缺的字（繁体、生僻字等）会画成空白，换思源黑体
        spare = self.fonts.load(FONT_SIZE)

        def pick(char: str) -> ImageFont.FreeTypeFont:
            if emoji.is_emoji(char):
                return symbols
            if char.isspace() or main.getmask(char).getbbox():
                return main
            return spare if spare.getmask(char).getbbox() else main

        glyphs = {char: pick(char) for char in set("".join(lines))}
        widths = {char: font.getlength(char) for char, font in glyphs.items()}
        text_width = int(max(sum(widths[c] for c in line) for line in lines)) + 2
        side = max(len(lines) * LINE_HEIGHT, 160)
        width, height = side + text_width + PADDING * 2, side + PADDING * 2

        image = Image.new("RGBA", (width, height), "white")
        try:
            with Image.open(io.BytesIO(avatar)) as source:
                picture = source.convert("RGBA").resize((side, side))
        except Exception:
            picture = Image.new("RGBA", (side, side), "white")
        mask = Image.new("L", (side, side), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, side, side), RADIUS, fill=255)
        image.paste(picture, (0, PADDING), mask)

        draw = ImageDraw.Draw(image)
        for index, line in enumerate(lines):
            color = tuple(random.randint(0, 128) for _ in range(3))
            x, y = float(side + PADDING), PADDING + index * LINE_HEIGHT
            for char in line:
                font = glyphs[char]
                shift = EMOJI_SHIFT if font is symbols else 0
                draw.text((int(x), y + shift), char, font=font, fill=color)
                x += widths[char]

        edge = tuple(random.randint(64, 255) for _ in range(3))
        card = Image.new("RGB", (width + BORDER * 2, height + BORDER * 2), edge)
        card.paste(image, (BORDER, BORDER), image)
        buffer = io.BytesIO()
        card.save(buffer, "PNG")
        return buffer.getvalue()
