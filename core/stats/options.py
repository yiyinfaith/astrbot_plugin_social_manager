"""数据统计的可选项：主题、模块、画风等。面板、配置校验和出图都用这一份。"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .periods import PUSH_RANGES

__all__ = ["PUSH_RANGES"]

ROOT = Path(__file__).parent

# ---------- 发言榜 ----------

BY_TIME = "昼夜切换"
CARD_THEMES = ("简洁", "卡通浅色", "卡通深色", BY_TIME)
MILESTONES = [666, 1000, 2333, 5000, 6666, 10000, 23333]
DAILY, WEEKLY, MONTHLY = "每天", "每周", "每月"
REPEATS = (DAILY, WEEKLY, MONTHLY)

# ---------- 群分析 ----------

TOPICS, TITLES, QUOTES, QUALITY = "话题", "群友称号", "金句", "聊天锐评"
MODULES = (TOPICS, TITLES, QUOTES, QUALITY)

# 主题 -> (名称, 图片宽度)
THEMES: dict[str, tuple[str, int]] = {
    "scrapbook": ("手账", 1000),
    "HatsuneMiku": ("初音未来", 1000),
    "ATRI": ("亚托莉", 1080),
    "BlueArchive": ("碧蓝档案", 1080),
    "maria": ("莉莉安女学园", 1060),
    "art_nouveau": ("新艺术画报", 1060),
    "retro_futurism": ("复古未来", 1200),
    "spring_festival": ("春节", 1100),
    "hack": ("终端", 1200),
    "format": ("信息图", 1000),
    "simple": ("简洁", 900),
}
DEFAULT_THEME = "scrapbook"
IMAGE, TEXT = "图片", "文字"
OUTPUTS = (IMAGE, TEXT)
# 群友性格标签的叫法
MBTI, SBTI, ACGTI = "MBTI", "SBTI", "ACGTI"
LABELS = (MBTI, SBTI, ACGTI)
# 图片另外存到哪里
KEEP_NONE, KEEP_ALBUM, KEEP_FILE = "不保存", "群相册", "群文件"
KEEPS = (KEEP_NONE, KEEP_ALBUM, KEEP_FILE)

# 用哪个人格的口吻：跟随会话、不用人格，其他值是人格 ID
FOLLOW_PERSONA, NO_PERSONA = "", "*none"

# ---------- 群漫画 ----------

RANDOM, IN_ORDER, BY_DAY = "随机", "依次", "每天一种"
STYLE_ORDERS = (RANDOM, IN_ORDER, BY_DAY)
AUTO = "自动"
RATIOS = (AUTO, "1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9")
RESOLUTIONS = (AUTO, "1K", "2K", "4K")


@lru_cache(maxsize=1)
def comic_styles() -> dict[str, dict[str, str]]:
    """画风 -> {name, description, prompt}。"""
    return json.loads((ROOT / "comic_styles.json").read_text(encoding="utf-8"))
