"""把群聊文字画成仿 QQ 的聊天截图：头像、等级与头衔、气泡，多条上下拼在一起。"""

from __future__ import annotations

import io
import re
import time
from dataclasses import dataclass
from urllib.parse import quote

from astrbot.api import logger
from PIL import Image, ImageDraw, ImageFont

from .fonts import ASSETS, Fonts

try:
    import emoji
    from emoji import unicode_codes

    # pilmoji 用的是 emoji 1.x 的接口，2.x 里已经没有了
    if not hasattr(unicode_codes, "get_emoji_unicode_dict"):
        unicode_codes.get_emoji_unicode_dict = lambda lang: {
            data[lang]: char for char, data in emoji.EMOJI_DATA.items() if lang in data
        }
    if not hasattr(unicode_codes, "EMOJI_UNICODE"):
        unicode_codes.EMOJI_UNICODE = {"en": unicode_codes.get_emoji_unicode_dict("en")}
    if not hasattr(emoji, "get_emoji_regexp"):
        _PATTERN = re.compile(
            "|".join(map(re.escape, sorted(emoji.EMOJI_DATA, key=len, reverse=True)))
        )
        emoji.get_emoji_regexp = lambda: _PATTERN

    from pilmoji import Pilmoji
    from pilmoji.source import TwitterEmojiSource
except Exception:  # pragma: no cover - 缺少依赖时表情按普通文字画
    emoji = Pilmoji = None
    TwitterEmojiSource = object

# 单条消息最多画多少行，避免超长图片撑爆内存
MAX_LINES = 200
MAX_HEIGHT = 60000
TEXT_WIDTH = 900
AVATAR = 135
BACKGROUND = "#eaedf4"
ROLE_COLORS = {"owner": "#fdd93f", "admin": "#3fe3d8"}
ROLE_TITLES = {"owner": "群主", "admin": "管理员"}
# 没有头衔的普通成员按群等级显示的称号：(等级上限, 称号)
LEVEL_TITLES = (
    (10, "青铜"),
    (20, "白银"),
    (40, "黄金"),
    (60, "铂金"),
    (80, "钻石"),
)


class EmojiSource(TwitterEmojiSource):
    """表情图来自外部 CDN，取不到时按普通文字画，不能让整张图失败。"""

    REQUEST_KWARGS = {"headers": {"User-Agent": "Mozilla/5.0"}, "timeout": 5}
    offline_until = 0.0

    def get_emoji(self, char: str, /) -> io.BytesIO | None:
        if time.monotonic() < EmojiSource.offline_until:
            return None
        url = f"{self.BASE_EMOJI_CDN_URL}{quote(char)}?style={self.STYLE}"
        try:
            data = self.request(url)
        except Exception as exc:
            # 网络不通时一分钟内不再尝试，免得每个表情都等到超时
            EmojiSource.offline_until = time.monotonic() + 60
            logger.warning("[社交] 获取表情图片失败，按文字画：%s", exc)
            return None
        try:
            Image.open(io.BytesIO(data)).verify()
        except Exception:
            return None
        return io.BytesIO(data)

    def get_discord_emoji(self, _id: int, /) -> io.BytesIO | None:
        return None


@dataclass
class Bubble:
    """一条消息。"""

    name: str
    text: str
    avatar: bytes = b""
    role: str = "member"
    title: str = ""
    level: int = 0


def _box(font: ImageFont.FreeTypeFont, text: str) -> tuple[int, int, int, int]:
    """文字的 (左, 上, 宽, 高)，宽高至少为 1。"""
    left, top, right, bottom = font.getbbox(text or " ")
    return int(left), int(top), max(1, int(right - left)), max(1, int(bottom - top))


def _write(
    image: Image.Image,
    lines: list[tuple[tuple[int, int], str]],
    font: ImageFont.FreeTypeFont,
    fill: str,
    shift: float,
) -> None:
    if Pilmoji is None:
        draw = ImageDraw.Draw(image)
        for position, line in lines:
            draw.text(position, line, font=font, fill=fill)
        return
    offset = (0, max(1, int(font.getmetrics()[1] * shift)))
    with Pilmoji(image, source=EmojiSource, emoji_position_offset=offset) as draw:
        for position, line in lines:
            draw.text(position, line, font=font, fill=fill)


def _spread(text: str) -> str:
    """表情两边留空，免得和文字叠在一起。"""
    if emoji is None:
        return text
    return emoji.replace_emoji(text, replace=lambda chars, _: f" {chars} ")


def wrap(text: str, font: ImageFont.FreeTypeFont, width: int = TEXT_WIDTH) -> list[str]:
    lines: list[str] = []
    for paragraph in text.replace("\r\n", "\n").split("\n"):
        current = ""
        used = 0.0
        for char in paragraph:
            size = font.getlength(char)
            if current and used + size > width:
                lines.append(current)
                current, used = "", 0.0
                if len(lines) >= MAX_LINES:
                    return [*lines[: MAX_LINES - 1], "……"]
            current += char
            used += size
        lines.append(current)
    return lines if len(lines) <= MAX_LINES else [*lines[: MAX_LINES - 1], "……"]


class ChatImage:
    def __init__(self, fonts: Fonts) -> None:
        self.fonts = fonts

    def _bubble(self, text: str) -> Image.Image:
        font = self.fonts.load(55)
        lines = wrap(_spread(text), font)
        step = sum(font.getmetrics()) + 4
        text_height = len(lines) * step - 4
        width = int(max(_box(font, line)[2] for line in lines)) + 130
        height = max(text_height + 103, 150)
        image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        spots = ((0, 0), (0, height - 75), (width - 70, 0), (width - 70, height - 75))
        for index, spot in enumerate(spots, 1):
            with Image.open(ASSETS / "album" / f"corner{index}.png") as corner:
                image.paste(corner.convert("RGBA"), spot)
        draw = ImageDraw.Draw(image)
        draw.rectangle((65, 20, width - 65, height - 20), fill="white")
        draw.rectangle((26, 75, width - 26, height - 75), fill="white")
        top = 17 + (height - 40 - text_height) // 2
        rows = [((65, top + i * step), line) for i, line in enumerate(lines)]
        _write(image, rows, font, "black", 0.9)
        return image

    @staticmethod
    def _title(item: Bubble) -> str:
        if item.title or item.role in ROLE_TITLES:
            return item.title or ROLE_TITLES[item.role]
        if item.level <= 0:
            return ""
        return next((name for top, name in LEVEL_TITLES if item.level <= top), "王者")

    @staticmethod
    def _crop(image: Image.Image) -> Image.Image:
        return image.crop(image.getbbox() or (0, 0, 1, 1))

    def _badge(self, item: Bubble) -> Image.Image:
        color = ROLE_COLORS.get(item.role, "#d38ffe" if item.title else "#9db2e0")
        prefix_font, number_font = self.fonts.load(28, True), self.fonts.load(32, True)
        number = str(item.level)
        px, py, pw, ph = _box(prefix_font, "LV")
        nx, ny, nw, nh = _box(number_font, number)
        level = Image.new("RGBA", (pw + nw + 44, max(ph, nh) + 40), (0, 0, 0, 0))
        draw = ImageDraw.Draw(level)
        base = 20 + max(ph, nh)
        draw.text((20 - px, base - ph - py), "LV", font=prefix_font, fill="white")
        draw.text(
            (24 + pw - nx, base - nh - ny), number, font=number_font, fill="white"
        )
        slant = (1, 0.1, 0, 0, 1, 0)
        size = (level.width + level.height // 10, level.height)
        parts = [
            self._crop(
                level.transform(
                    size,
                    Image.Transform.AFFINE,
                    slant,
                    resample=Image.Resampling.BICUBIC,
                )
            )
        ]
        font = self.fonts.load(32)
        if title := self._title(item):
            tx, ty, tw, th = _box(font, title)
            label = Image.new("RGBA", (tw + 20, th + 20), (0, 0, 0, 0))
            _write(label, [((10 - tx, 10 - ty), title)], font, "white", 0.6)
            parts.append(self._crop(label))
        gap = int(font.getlength(" ") * 1.5)
        width = sum(p.width for p in parts) + gap * (len(parts) - 1) + 28
        height = max(p.height for p in parts) + 20
        badge = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(badge).rounded_rectangle(
            (0, 0, width, height), radius=12, fill=color
        )
        x = 14
        for part in parts:
            badge.paste(part, (x, (height - part.height) // 2), mask=part)
            x += part.width + gap
        return badge

    @staticmethod
    def _avatar(data: bytes) -> Image.Image:
        try:
            with Image.open(io.BytesIO(data)) as source:
                avatar = source.convert("RGBA").resize((AVATAR, AVATAR))
        except Exception:
            avatar = Image.new("RGBA", (AVATAR, AVATAR), "gray")
        mask = Image.new("L", (AVATAR * 4, AVATAR * 4), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, AVATAR * 4, AVATAR * 4), fill=255)
        avatar.putalpha(mask.resize((AVATAR, AVATAR), Image.Resampling.LANCZOS))
        return avatar

    def _message(self, item: Bubble, show_title: bool) -> Image.Image:
        font = self.fonts.load(35)
        _, _, name_width, name_height = _box(font, item.name)
        badge = self._badge(item) if show_title else None
        bubble = self._bubble(item.text)
        name_x = 195 + (badge.width + 10 if badge else 0)
        width = max(name_x + name_width, 165 + bubble.width) + 50
        image = Image.new("RGB", (width, bubble.height + 110), BACKGROUND)
        avatar = self._avatar(item.avatar)
        image.paste(avatar, (20, 20), mask=avatar)
        image.paste(bubble, (165, 82), mask=bubble)
        if badge:
            image.paste(badge, (195, 25), mask=badge)
        name_y = 20 + (35 - name_height) // 2
        _write(image, [((name_x, name_y), item.name)], font, "#868894", 0.6)
        return image

    def render(self, items: list[Bubble], show_title: bool = True) -> bytes:
        images: list[Image.Image] = []
        height = 0
        for item in items:
            image = self._message(item, show_title)
            height += image.height
            if height > MAX_HEIGHT:
                raise ValueError("拼出来的图片太长")
            images.append(image)
        canvas = Image.new("RGB", (max(x.width for x in images), height), BACKGROUND)
        y = 0
        for image in images:
            canvas.paste(image, (0, y))
            y += image.height
        buffer = io.BytesIO()
        canvas.save(buffer, "PNG")
        return buffer.getvalue()
