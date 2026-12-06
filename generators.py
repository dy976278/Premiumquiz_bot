# -*- coding: utf-8 -*-
"""
Visual Scorecard, Top-3 Winner Certificates, Granular Hex-Branded Custom PDF Generator,
and 3-Mode Self-Contained Interactive Offline HTML WebApp Generator (`generators.py`).

Features:
  - 3 Explanation PDF Layout Types:
      * Type 1 (`type_1`): Answer Highlight Only (compact revision sheet, no explanations)
      * Type 2 (`type_2`): Explanation Just Below Answer (Q + Options + Highlighted Answer + Exp)
      * Type 3 (`type_3`): Test Series / Mock Paper Style (Part 1: Questions only; Part 2: Answer Key + Exp)
  - Per-Element Color Customization (Preset Swatches OR Custom 6-digit Hex Codes):
      * Header Color (`header_hex`)
      * Title Color (`title_hex`)
      * Footer Color (`footer_hex`)
      * Watermark Opacity & Tint (`watermark_hex`, `watermark_opacity`)
      * Correct Answer Highlight Color (`highlight_hex`)
  - 3-Mode Offline Interactive HTML File (`localStorage` persisted):
      * Mode 1: CBT Exam Mode (Timer, Question Palette, Mark for Review, Negative Marking, Scorecard)
      * Mode 2: Practice Mode (Instant Green/Red option feedback + immediate explanation reveal)
      * Mode 3: Wrong-Only Retest Mode (Auto-filters & drills only wrong/skipped questions until mastered)
"""

import asyncio
import gc
import html
import io
import json
import logging
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import aiohttp
from fpdf import FPDF
from PIL import Image, ImageDraw, ImageFont
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from auth import operator_only
from database import db

logger = logging.getLogger("quiz_bot.generators")

IST = ZoneInfo("Asia/Kolkata")
FONTS_DIR = "./fonts"
LOGOS_DIR = "./logos"

FONT_SOURCES: Dict[str, List[str]] = {
    "NotoSansDevanagari-Regular.ttf": [
        "https://github.com/google/fonts/raw/main/ofl/notosansdevanagari/NotoSansDevanagari%5Bwdth%2Cwght%5D.ttf",
        "https://raw.githubusercontent.com/notofonts/devanagari/main/fonts/NotoSansDevanagari/full/ttf/NotoSansDevanagari-Regular.ttf",
    ],
    "NotoSans-Regular.ttf": [
        "https://github.com/google/fonts/raw/main/ofl/notosans/NotoSans%5Bwdth%2Cwght%5D.ttf",
        "https://raw.githubusercontent.com/notofonts/latin-greek-cyrillic/main/fonts/NotoSans/full/ttf/NotoSans-Regular.ttf",
    ],
    "NotoEmoji-Regular.ttf": [
        "https://github.com/google/fonts/raw/main/ofl/notoemoji/NotoEmoji%5Bwght%5D.ttf",
        "https://raw.githubusercontent.com/googlefonts/noto-emoji/main/fonts/NotoEmoji-Regular.ttf",
    ],
}

FONT_DEVANAGARI_PATH = os.path.join(FONTS_DIR, "NotoSansDevanagari-Regular.ttf")
FONT_LATIN_PATH = os.path.join(FONTS_DIR, "NotoSans-Regular.ttf")
FONT_EMOJI_PATH = os.path.join(FONTS_DIR, "NotoEmoji-Regular.ttf")

(
    PDF_STATE_MENU,
    PDF_STATE_EDIT_HEADER,
    PDF_STATE_EDIT_TITLE,
    PDF_STATE_EDIT_SUBTITLE,
    PDF_STATE_EDIT_WATERMARK,
    PDF_STATE_EDIT_FOOTER,
    PDF_STATE_EDIT_LOGO,
    PDF_STATE_EDIT_COLOR,
    PDF_STATE_EDIT_WM_OPACITY,
) = range(100, 109)

LAYOUT_LABELS: Dict[str, str] = {
    "type_1": "Type 1: Answer Highlight Only (Compact)",
    "type_2": "Type 2: Explanation Just Below Answer",
    "type_3": "Type 3: Test Series / Mock Paper Style",
    # Backward compatibility aliases
    "layout_1": "Type 3: Test Series / Mock Paper Style",
    "layout_2": "Type 1: Answer Highlight Only (Compact)",
    "layout_3": "Type 2: Explanation Just Below Answer",
}

COLOR_TARGET_LABELS: Dict[str, str] = {
    "header_hex": "Header Banner Color",
    "title_hex": "Quiz Title & Heading Color",
    "footer_hex": "Footer Bar & Text Color",
    "watermark_hex": "Watermark Tint Color",
    "highlight_hex": "Correct Answer Highlight Color",
}


def _normalize_layout_code(raw_mode: str) -> str:
    mapping = {
        "layout_1": "type_3",
        "layout_2": "type_1",
        "layout_3": "type_2",
        "type_1": "type_1",
        "type_2": "type_2",
        "type_3": "type_3",
    }
    return mapping.get(str(raw_mode or "").strip(), "type_2")


def _hydrate_branding_defaults(preset: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure all granular color & layout fields exist with sensible defaults."""
    hydrated = dict(preset or {})
    hydrated["layout_mode"] = _normalize_layout_code(hydrated.get("layout_mode", "type_2"))
    hydrated.setdefault("header_hex", "#1E3A8A")
    hydrated.setdefault("title_hex", "#0F172A")
    hydrated.setdefault("footer_hex", "#475569")
    hydrated.setdefault("watermark_hex", "#64748B")
    hydrated.setdefault("watermark_opacity", 0.10)
    hydrated.setdefault("highlight_hex", "#16A34A")
    return hydrated


async def ensure_fonts() -> Dict[str, str]:
    os.makedirs(FONTS_DIR, exist_ok=True)
    os.makedirs(LOGOS_DIR, exist_ok=True)

    timeout = aiohttp.ClientTimeout(total=120, sock_read=30)
    headers = {"User-Agent": "Mozilla/5.0 (QuizBotFontLoader/1.0)"}

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for filename, urls in FONT_SOURCES.items():
            dest_path = os.path.join(FONTS_DIR, filename)
            if os.path.exists(dest_path) and os.path.getsize(dest_path) > 20_000:
                continue

            for url in urls:
                try:
                    async with session.get(url, allow_redirects=True) as resp:
                        if resp.status == 200:
                            data = await resp.read()
                            if len(data) > 20_000:
                                with open(dest_path, "wb") as f:
                                    f.write(data)
                                break
                except Exception as exc:
                    logger.warning("Font download fallback %s: %s", filename, exc)

    return {
        "NotoSansDevanagari": FONT_DEVANAGARI_PATH,
        "NotoSans": FONT_LATIN_PATH,
        "NotoEmoji": FONT_EMOJI_PATH,
    }


def _load_pil_font(path: str, size: int) -> Any:
    try:
        if os.path.exists(path) and os.path.getsize(path) > 10_000:
            return ImageFont.truetype(path, size=size)
    except Exception:
        pass
    return ImageFont.load_default()


def _contains_devanagari(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097F" for ch in text)


def _pick_pil_font_for_text(text: str, latin_font: Any, deva_font: Any) -> Any:
    return deva_font if _contains_devanagari(text) else latin_font


def hex_to_rgb(hex_color: str, default: Tuple[int, int, int] = (30, 58, 138)) -> Tuple[int, int, int]:
    if not hex_color:
        return default
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) == 3 and re.match(r"^[0-9A-Fa-f]{3}$", cleaned):
        cleaned = "".join(ch * 2 for ch in cleaned)
    if not re.match(r"^[0-9A-Fa-f]{6}$", cleaned):
        return default
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _lighten_rgb(rgb: Tuple[int, int, int], factor: float = 0.86) -> Tuple[int, int, int]:
    r, g, b = rgb
    return (
        int(r + (255 - r) * factor),
        int(g + (255 - g) * factor),
        int(b + (255 - b) * factor),
    )


# -----------------------------------------------------------------------------
# 1. Visual Scorecard Generator (Pillow PNG)
# -----------------------------------------------------------------------------
def _render_scorecard_sync(quiz_data: Dict[str, Any], leaderboard: List[Dict[str, Any]]) -> bytes:
    rows = leaderboard[:12]
    row_height = 68
    header_height = 240
    footer_height = 75
    width = 1200
    height = max(560, header_height + (len(rows) * row_height) + footer_height + 40)

    img = Image.new("RGB", (width, height), color=(15, 23, 42))
    draw = ImageDraw.Draw(img)

    draw.rectangle([(0, 0), (width, 195)], fill=(30, 58, 138))
    draw.rectangle([(0, 190), (width, 198)], fill=(250, 204, 21))

    f_title_en = _load_pil_font(FONT_LATIN_PATH, 38)
    f_title_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 38)
    f_sub_en = _load_pil_font(FONT_LATIN_PATH, 22)
    f_sub_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 22)
    f_hdr = _load_pil_font(FONT_LATIN_PATH, 21)
    f_row_en = _load_pil_font(FONT_LATIN_PATH, 23)
    f_row_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 23)
    f_small = _load_pil_font(FONT_LATIN_PATH, 18)

    quiz_title = str(quiz_data.get("title", "Live Quiz Scorecard"))[:52]
    total_qs = quiz_data.get("total_questions", 0)
    subject = str(quiz_data.get("subject", "General"))
    topic = str(quiz_data.get("topic", "Mixed"))
    date_str = datetime.now(IST).strftime("%d %b %Y • %I:%M %p IST")

    draw.text((48, 28), "OFFICIAL QUIZ LEADERBOARD", fill=(250, 204, 21), font=f_sub_en)
    draw.text((48, 66), quiz_title, fill=(255, 255, 255), font=_pick_pil_font_for_text(quiz_title, f_title_en, f_title_hi))

    meta_line = f"{subject} | {topic}  •  Total Questions: {total_qs}  •  {date_str}"
    draw.text((48, 132), meta_line[:85], fill=(203, 213, 225), font=_pick_pil_font_for_text(meta_line, f_sub_en, f_sub_hi))

    table_top = 212
    draw.rounded_rectangle([(36, table_top), (width - 36, table_top + 48)], radius=10, fill=(30, 41, 59))
    draw.text((62, table_top + 12), "RANK", fill=(148, 163, 184), font=f_hdr)
    draw.text((175, table_top + 12), "PARTICIPANT", fill=(148, 163, 184), font=f_hdr)
    draw.text((640, table_top + 12), "SCORE", fill=(148, 163, 184), font=f_hdr)
    draw.text((820, table_top + 12), "ACCURACY", fill=(148, 163, 184), font=f_hdr)
    draw.text((1005, table_top + 12), "AVG TIME", fill=(148, 163, 184), font=f_hdr)

    y = table_top + 60
    rank_colors = {
        1: ((254, 240, 138), (113, 63, 18)),
        2: ((226, 232, 240), (30, 41, 59)),
        3: ((254, 215, 170), (124, 45, 18)),
    }

    for idx, row in enumerate(rows):
        rank = int(row.get("rank", idx + 1))
        name = str(row.get("user_name", "Participant"))[:26]
        score = row.get("score", 0)
        acc = row.get("accuracy", 0.0)
        avg_t = row.get("avg_time", 0.0)

        card_bg = (42, 48, 72) if rank == 1 else ((30, 41, 59) if idx % 2 == 0 else (23, 33, 50))
        draw.rounded_rectangle([(36, y), (width - 36, y + 58)], radius=10, fill=card_bg)

        badge_bg, badge_fg = rank_colors.get(rank, ((51, 65, 85), (241, 245, 249)))
        draw.rounded_rectangle([(54, y + 10), (132, y + 48)], radius=8, fill=badge_bg)
        draw.text((74 if rank < 10 else 66, y + 15), f"#{rank}", fill=badge_fg, font=f_row_en)

        draw.text((175, y + 15), name, fill=(248, 250, 252), font=_pick_pil_font_for_text(name, f_row_en, f_row_hi))
        draw.text((640, y + 15), f"{score} / {total_qs}", fill=(74, 222, 128), font=f_row_en)
        draw.text((825, y + 15), f"{acc:.1f}%", fill=(56, 189, 248), font=f_row_en)
        draw.text((1015, y + 15), f"{avg_t:.1f}s", fill=(251, 191, 36), font=f_row_en)
        y += row_height

    draw.text(
        (48, height - 45),
        f"Quiz ID: {quiz_data.get('quiz_id', 'N/A')}  •  Generated automatically by Quiz Bot",
        fill=(148, 163, 184),
        font=f_small,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    img.close()
    return buf.getvalue()


async def generate_visual_scorecard(quiz_data: Dict[str, Any], leaderboard: List[Dict[str, Any]]) -> bytes:
    await ensure_fonts()
    return await asyncio.to_thread(_render_scorecard_sync, quiz_data, leaderboard)


# -----------------------------------------------------------------------------
# 2. Top-3 Winner Certificates Generator (Golden, Silver, Bronze PNGs)
# -----------------------------------------------------------------------------
def _render_single_certificate_sync(quiz_data: Dict[str, Any], winner: Dict[str, Any], rank: int) -> bytes:
    width, height = 1400, 990
    palettes = {
        1: {"bg": (255, 251, 235), "outer": (180, 130, 20), "inner": (234, 179, 8), "accent": (146, 64, 14), "ribbon": (217, 119, 6), "title": "1ST PLACE — GOLD MEDALIST"},
        2: {"bg": (248, 250, 252), "outer": (71, 85, 105), "inner": (148, 163, 184), "accent": (30, 41, 59), "ribbon": (100, 116, 139), "title": "2ND PLACE — SILVER MEDALIST"},
        3: {"bg": (255, 247, 237), "outer": (154, 52, 18), "inner": (217, 119, 6), "accent": (124, 45, 18), "ribbon": (194, 65, 12), "title": "3RD PLACE — BRONZE MEDALIST"},
    }
    pal = palettes.get(rank, palettes[1])

    img = Image.new("RGB", (width, height), color=pal["bg"])
    draw = ImageDraw.Draw(img)

    draw.rectangle([(28, 28), (width - 28, height - 28)], outline=pal["outer"], width=12)
    draw.rectangle([(52, 52), (width - 52, height - 52)], outline=pal["inner"], width=4)

    f_heading = _load_pil_font(FONT_LATIN_PATH, 54)
    f_medal = _load_pil_font(FONT_LATIN_PATH, 28)
    f_body = _load_pil_font(FONT_LATIN_PATH, 28)
    f_name_en = _load_pil_font(FONT_LATIN_PATH, 62)
    f_name_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 62)
    f_quiz_en = _load_pil_font(FONT_LATIN_PATH, 36)
    f_quiz_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 36)
    f_footer = _load_pil_font(FONT_LATIN_PATH, 23)

    def _center(y_pos: int, text: str, font: Any, fill: Tuple[int, int, int]) -> None:
        bbox = draw.textbbox((0, 0), text, font=font)
        draw.text(((width - (bbox[2] - bbox[0])) // 2, y_pos), text, font=font, fill=fill)

    draw.rounded_rectangle([(380, 95), (width - 380, 152)], radius=26, fill=pal["ribbon"])
    _center(108, pal["title"], f_medal, (255, 255, 255))
    _center(195, "CERTIFICATE OF ACHIEVEMENT", f_heading, pal["accent"])
    _center(285, "This proud distinction is awarded to", f_body, (71, 85, 105))

    winner_name = str(winner.get("user_name", "Top Performer"))[:34]
    _center(355, winner_name, _pick_pil_font_for_text(winner_name, f_name_en, f_name_hi), (15, 23, 42))
    draw.line([(320, 445), (width - 320, 445)], fill=pal["outer"], width=4)

    _center(480, "for outstanding performance in", f_body, (71, 85, 105))
    quiz_title = str(quiz_data.get("title", "Competitive Quiz Challenge"))[:54]
    _center(535, f"“{quiz_title}”", _pick_pil_font_for_text(quiz_title, f_quiz_en, f_quiz_hi), pal["accent"])

    stats_line = (
        f"Score: {winner.get('score', 0)} / {quiz_data.get('total_questions', 0)}   •   "
        f"Accuracy: {winner.get('accuracy', 0.0):.1f}%   •   Avg Speed: {winner.get('avg_time', 0.0):.1f}s / Q"
    )
    _center(625, stats_line, f_body, (30, 41, 59))

    date_str = datetime.now(IST).strftime("%d %B %Y")
    draw.line([(160, 825), (460, 825)], fill=(100, 116, 139), width=2)
    draw.text((225, 840), f"Date: {date_str}", fill=(71, 85, 105), font=f_footer)
    draw.ellipse([(width // 2 - 62, 745), (width // 2 + 62, 869)], fill=pal["ribbon"], outline=pal["outer"], width=5)
    _center(790, f"RANK #{rank}", f_footer, (255, 255, 255))
    draw.line([(width - 460, 825), (width - 160, 825)], fill=(100, 116, 139), width=2)
    draw.text((width - 415, 840), "Quiz Examination Board", fill=(71, 85, 105), font=f_footer)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    img.close()
    return buf.getvalue()


async def generate_winner_certificates(
    quiz_data: Dict[str, Any], top_3_users: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    await ensure_fonts()
    results: List[Dict[str, Any]] = []
    for idx, user_row in enumerate(top_3_users[:3], start=1):
        rank = int(user_row.get("rank", idx))
        png_bytes = await asyncio.to_thread(_render_single_certificate_sync, quiz_data, user_row, rank)
        results.append({"user_name": user_row.get("user_name", f"Rank {rank}"), "rank": rank, "image_bytes": png_bytes})
    return results


# -----------------------------------------------------------------------------
# 3. Granular Color & 3-Layout Custom Printable PDF Builder (`fpdf2` + `uharfbuzz`)
# -----------------------------------------------------------------------------
class CustomQuizPDF(FPDF):
    def __init__(self, preset: Dict[str, Any], quiz_meta: Dict[str, Any]) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.preset = _hydrate_branding_defaults(preset)
        self.quiz_meta = quiz_meta

        self.header_rgb = hex_to_rgb(self.preset["header_hex"], (30, 58, 138))
        self.title_rgb = hex_to_rgb(self.preset["title_hex"], (15, 23, 42))
        self.footer_rgb = hex_to_rgb(self.preset["footer_hex"], (71, 85, 105))
        self.wm_rgb = hex_to_rgb(self.preset["watermark_hex"], (100, 116, 139))
        self.highlight_rgb = hex_to_rgb(self.preset["highlight_hex"], (22, 163, 74))

        try:
            op = float(self.preset.get("watermark_opacity", 0.10))
            self.wm_opacity = max(0.03, min(0.35, op))
        except (ValueError, TypeError):
            self.wm_opacity = 0.10

        self.set_auto_page_break(auto=True, margin=18)

        if os.path.exists(FONT_DEVANAGARI_PATH):
            self.add_font("NotoDeva", style="", fname=FONT_DEVANAGARI_PATH)
        if os.path.exists(FONT_LATIN_PATH):
            self.add_font("NotoSans", style="", fname=FONT_LATIN_PATH)
        if os.path.exists(FONT_EMOJI_PATH):
            self.add_font("NotoEmoji", style="", fname=FONT_EMOJI_PATH)

        self.set_text_shaping(True)
        fallbacks = [f for f, k in [("NotoSans", "notosans"), ("NotoEmoji", "notoemoji")] if k in self.fonts]
        if fallbacks:
            self.set_fallback_fonts(fallbacks)
        self.primary_font = "NotoDeva" if "notodeva" in self.fonts else "NotoSans"

    def header(self) -> None:
        # 1. Diagonal Watermark with custom opacity & tint
        if self.preset.get("watermark_enabled") and self.preset.get("watermark_text"):
            wm_text = str(self.preset["watermark_text"]).strip()[:48]
            if wm_text:
                with self.local_context(fill_opacity=self.wm_opacity):
                    self.set_font(self.primary_font, size=38)
                    self.set_text_color(*self.wm_rgb)
                    with self.rotation(angle=38, x=105, y=148):
                        self.text(x=32, y=155, text=wm_text)

        hr, hg, hb = self.header_rgb
        tr, tg, tb = self.title_rgb
        header_text = str(self.preset.get("header_text", "") or "").strip()
        logo_path = str(self.preset.get("logo_path", "") or "").strip()

        if self.page_no() == 1:
            # Top Header Banner in user's chosen `header_hex`
            banner_top = 8
            banner_height = 22 if (logo_path and os.path.exists(logo_path)) else 15
            self.set_fill_color(hr, hg, hb)
            self.rect(x=14, y=banner_top, w=182, h=banner_height, style="F")

            text_left = 18
            if logo_path and os.path.exists(logo_path):
                try:
                    self.image(logo_path, x=17, y=banner_top + 2, w=18, h=18)
                    text_left = 39
                except Exception:
                    pass

            if header_text:
                self.set_xy(text_left, banner_top + 4)
                self.set_font(self.primary_font, size=13)
                self.set_text_color(255, 255, 255)
                self.multi_cell(w=193 - text_left, h=6, text=header_
