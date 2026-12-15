"""社交帮助图片，与同系列插件的帮助图风格一致。"""

from __future__ import annotations

import math
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
FONT_PATH = PLUGIN_ROOT / "assets" / "fonts" / "DouyinSansBold.otf"
LOGO_PATH = PLUGIN_ROOT / "logo.png"

BG_TOP = (236, 246, 255)
BG_BOTTOM = (255, 255, 255)
PRIMARY = (42, 118, 186)
TITLE = (26, 78, 148)
MUTED = (108, 122, 137)
CMD = (32, 39, 48)
DESC = (102, 112, 126)
CARD = (255, 255, 255)
BORDER = (218, 228, 240)
SHADOW = (224, 232, 242)

WIDTH = 840
MARGIN = 28
COLS = 3
GAP = 12
CARD_H = 84
CARD_W = (WIDTH - MARGIN * 2 - GAP * (COLS - 1)) // COLS
TEXT_W = CARD_W - 20
LOGO = 104
HEADER_Y = 26
SECTION_TITLE_H = 38
SECTION_GAP = 22
FOOTER_H = 46

# 分组标题和其中的 (指令, 说明)；用元组以便缓存
Sections = tuple[tuple[str, tuple[tuple[str, str], ...]], ...]


def _font(size: int) -> ImageFont.FreeTypeFont:
    # 字体缺失时直接抛错，由调用方退回纯文本，避免发出一张全是方块的图
    return ImageFont.truetype(str(FONT_PATH), size)


def _background(height: int) -> Image.Image:
    column = Image.new("RGB", (1, height))
    span = max(1, height - 1)
    column.putdata(
        [
            tuple(
                int(a + (b - a) * y / span)
                for a, b in zip(BG_TOP, BG_BOTTOM, strict=True)
            )
            for y in range(height)
        ]
    )
    return column.resize((WIDTH, height), Image.Resampling.NEAREST)


def _fit(text: str, size: int, smallest: int) -> tuple[str, ImageFont.FreeTypeFont]:
    """指令太长时逐级缩小字号，仍放不下才截断。"""
    font = _font(size)
    while font.getlength(text) > TEXT_W and size > smallest:
        size -= 1
        font = _font(size)
    if font.getlength(text) > TEXT_W:
        while text and font.getlength(text + "…") > TEXT_W:
            text = text[:-1]
        text += "…"
    return text, font


def _wrap(text: str, font: ImageFont.FreeTypeFont) -> list[str]:
    """最多两行；先找分号，再找逗号断开，都不合适就从中间断开。"""
    total = font.getlength(text)
    if total <= TEXT_W:
        return [text]

    def balance(cut: int) -> float:
        return abs(font.getlength(text[:cut]) - total / 2)

    for marks in ("；。", "，"):
        cuts = [
            i + 1
            for i, char in enumerate(text[:-1])
            if char in marks
            and font.getlength(text[:i]) <= TEXT_W
            and font.getlength(text[i + 1 :].strip()) <= TEXT_W
        ]
        if cuts:
            cut = min(cuts, key=balance)
            return [text[: cut - 1], text[cut:].strip()]
    cut = min(range(1, len(text)), key=balance)
    lines = [text[:cut].strip(), text[cut:].strip()]
    for index, line in enumerate(lines):
        while font.getlength(line) > TEXT_W:
            line = line.rstrip("…")[:-1] + "…"
        lines[index] = line
    return lines


def _section_height(count: int) -> int:
    return SECTION_TITLE_H + math.ceil(count / COLS) * (CARD_H + GAP) + SECTION_GAP


def _render(sections: Sections, subtitle: str, footer: str) -> Image.Image:
    title_font, section_font, sub_font, desc_font = map(_font, (34, 22, 15, 14))
    line_y = HEADER_Y + LOGO + 14
    top = line_y + 20
    height = top + sum(_section_height(len(c)) for _, c in sections) + FOOTER_H

    img = _background(height)
    draw = ImageDraw.Draw(img)
    with Image.open(LOGO_PATH) as src:
        logo = src.convert("RGBA").resize((LOGO, LOGO), Image.Resampling.LANCZOS)
    img.paste(logo, (MARGIN, HEADER_Y), logo)

    x = MARGIN + LOGO + 22
    draw.text((x, HEADER_Y + 22), "社交管理 · 指令帮助", fill=TITLE, font=title_font)
    draw.text((x, HEADER_Y + 68), subtitle, fill=MUTED, font=sub_font)
    draw.line([(MARGIN, line_y), (WIDTH - MARGIN, line_y)], fill=BORDER, width=1)

    y = top
    for title, commands in sections:
        draw.rounded_rectangle(
            [MARGIN, y + 3, MARGIN + 6, y + 25], radius=3, fill=PRIMARY
        )
        draw.text((MARGIN + 16, y), title, fill=TITLE, font=section_font)
        for index, (name, desc) in enumerate(commands):
            x0 = MARGIN + index % COLS * (CARD_W + GAP)
            y0 = y + SECTION_TITLE_H + index // COLS * (CARD_H + GAP)
            x1, y1 = x0 + CARD_W, y0 + CARD_H
            draw.rounded_rectangle(
                [x0 + 2, y0 + 3, x1 + 2, y1 + 3], radius=14, fill=SHADOW
            )
            draw.rounded_rectangle(
                [x0, y0, x1, y1], radius=14, fill=CARD, outline=BORDER, width=1
            )
            center = (x0 + x1) // 2
            text, font = _fit(name, 17, 13)
            draw.text((center, y0 + 25), text, fill=CMD, font=font, anchor="mm")
            lines = _wrap(desc, desc_font)
            first = y0 + (50 if len(lines) > 1 else 56)
            for row, line in enumerate(lines):
                draw.text(
                    (center, first + row * 18),
                    line,
                    fill=DESC,
                    font=desc_font,
                    anchor="mm",
                )
        y += _section_height(len(commands))

    draw.text(
        (WIDTH // 2, height - 26), footer, fill=MUTED, font=desc_font, anchor="mm"
    )
    return img


@lru_cache(maxsize=16)
def help_image(sections: Sections, subtitle: str, footer: str) -> bytes:
    """同一平台的帮助内容基本不变，按内容缓存。"""
    buffer = BytesIO()
    _render(sections, subtitle, footer).save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
