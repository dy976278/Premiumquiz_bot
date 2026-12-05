# -*- coding: utf-8 -*-
"""
Visual Scorecard, Top-3 Winner Certificates, and Custom Hindi/English/Emoji PDF Generator.
Uses:
  - Pillow (PIL) for high-resolution PNG leaderboards and Golden/Silver/Bronze certificates
  - fpdf2 (v2.8.1) + uharfbuzz (`pdf.set_text_shaping(True)`) for proper Devanagari conjuncts,
    English typography, and monochrome/vector NotoEmoji fallback without tofu boxes.
  - MongoDB `pdf_presets` persistence + interactive Telegram customization menu (`/pdf_settings`
    and `/export_pdf <quiz_id>`).
"""

import asyncio
import gc
import io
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
from telegram.error import BadRequest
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

# Official Google Fonts / Noto raw TTF URLs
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

# Conversation states for interactive PDF Settings & Export Flow
(
    PDF_STATE_MENU,
    PDF_STATE_EDIT_HEADER,
    PDF_STATE_EDIT_TITLE,
    PDF_STATE_EDIT_SUBTITLE,
    PDF_STATE_EDIT_WATERMARK,
    PDF_STATE_EDIT_LOGO,
    PDF_STATE_EDIT_COLOR,
) = range(100, 107)

LAYOUT_LABELS: Dict[str, str] = {
    "layout_1": "Layout 1: Test Series Mode (Q First + Answer Key at End)",
    "layout_2": "Layout 2: Highlighted Option Mode (Colored Option + Exp)",
    "layout_3": "Layout 3: Q → Answer Box → Explanation Mode",
}


# -----------------------------------------------------------------------------
# Font Management (Startup Download & Verification)
# -----------------------------------------------------------------------------
async def ensure_fonts() -> Dict[str, str]:
    """
    Ensure ./fonts/ and ./logos/ exist and download NotoSansDevanagari-Regular.ttf,
    NotoSans-Regular.ttf, and NotoEmoji-Regular.ttf if missing or corrupted.
    Returns a dictionary of font family names to local file paths.
    """
    os.makedirs(FONTS_DIR, exist_ok=True)
    os.makedirs(LOGOS_DIR, exist_ok=True)

    timeout = aiohttp.ClientTimeout(total=120, sock_read=30)
    headers = {"User-Agent": "Mozilla/5.0 (QuizBotFontLoader/1.0)"}

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for filename, urls in FONT_SOURCES.items():
            dest_path = os.path.join(FONTS_DIR, filename)
            if os.path.exists(dest_path) and os.path.getsize(dest_path) > 20_000:
                continue

            downloaded = False
            for url in urls:
                try:
                    logger.info("⬇️ Downloading font %s from %s ...", filename, url)
                    async with session.get(url, allow_redirects=True) as resp:
                        if resp.status == 200:
                            data = await resp.read()
                            if len(data) > 20_000:
                                with open(dest_path, "wb") as f:
                                    f.write(data)
                                logger.info("✅ Saved font %s (%d KB)", filename, len(data) // 1024)
                                downloaded = True
                                break
                except Exception as exc:
                    logger.warning("⚠️ Failed downloading %s from %s: %s", filename, url, exc)

            if not downloaded:
                logger.error("❌ Could not download required font: %s", filename)

    return {
        "NotoSansDevanagari": FONT_DEVANAGARI_PATH,
        "NotoSans": FONT_LATIN_PATH,
        "NotoEmoji": FONT_EMOJI_PATH,
    }


def _load_pil_font(path: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Safely load a TrueType font for Pillow with default fallback."""
    try:
        if os.path.exists(path) and os.path.getsize(path) > 10_000:
            return ImageFont.truetype(path, size=size)
    except Exception as exc:
        logger.warning("PIL font load fallback for %s: %s", path, exc)
    return ImageFont.load_default()


def _contains_devanagari(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097F" for ch in text)


def _pick_pil_font_for_text(
    text: str,
    size: int,
    latin_font: Any,
    deva_font: Any,
) -> Any:
    return deva_font if _contains_devanagari(text) else latin_font


# -----------------------------------------------------------------------------
# Color Parsing Utilities (Hex <-> RGB)
# -----------------------------------------------------------------------------
def hex_to_rgb(hex_color: str, default: Tuple[int, int, int] = (30, 136, 229)) -> Tuple[int, int, int]:
    """Safely parse a 3-digit or 6-digit hex color string into an (R, G, B) tuple."""
    if not hex_color:
        return default
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) == 3 and re.match(r"^[0-9A-Fa-f]{3}$", cleaned):
        cleaned = "".join(ch * 2 for ch in cleaned)
    if not re.match(r"^[0-9A-Fa-f]{6}$", cleaned):
        return default
    return (
        int(cleaned[0:2], 16),
        int(cleaned[2:4], 16),
        int(cleaned[4:6], 16),
    )


def _lighten_rgb(rgb: Tuple[int, int, int], factor: float = 0.85) -> Tuple[int, int, int]:
    """Blend an RGB color toward white to create a soft highlight fill."""
    r, g, b = rgb
    return (
        int(r + (255 - r) * factor),
        int(g + (255 - g) * factor),
        int(b + (255 - b) * factor),
    )


# -----------------------------------------------------------------------------
# 1. Visual Scorecard Generator (Pillow PNG)
# -----------------------------------------------------------------------------
def _render_scorecard_sync(
    quiz_data: Dict[str, Any],
    leaderboard: List[Dict[str, Any]],
) -> bytes:
    """Synchronous CPU-bound Pillow rendering for high-res PNG scorecard."""
    rows = leaderboard[:12]
    row_height = 68
    header_height = 240
    footer_height = 75
    width = 1200
    height = max(560, header_height + (len(rows) * row_height) + footer_height + 40)

    img = Image.new("RGB", (width, height), color=(15, 23, 42))  # Deep Slate Navy
    draw = ImageDraw.Draw(img)

    # Top Gradient-style Banner
    draw.rectangle([(0, 0), (width, 195)], fill=(30, 58, 138))
    draw.rectangle([(0, 190), (width, 198)], fill=(250, 204, 21))  # Gold accent bar

    f_title_en = _load_pil_font(FONT_LATIN_PATH, 38)
    f_title_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 38)
    f_sub_en = _load_pil_font(FONT_LATIN_PATH, 22)
    f_sub_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 22)
    f_hdr = _load_pil_font(FONT_LATIN_PATH, 21)
    f_row_en = _load_pil_font(FONT_LATIN_PATH, 23)
    f_row_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 23)
    f_small = _load_pil_font(FONT_LATIN_PATH, 18)

    # Title & Meta
    quiz_title = str(quiz_data.get("title", "Live Quiz Scorecard"))[:52]
    total_qs = quiz_data.get("total_questions", 0)
    subject = str(quiz_data.get("subject", "General"))
    topic = str(quiz_data.get("topic", "Mixed"))
    date_str = datetime.now(IST).strftime("%d %b %Y • %I:%M %p IST")

    draw.text((48, 28), "OFFICIAL QUIZ LEADERBOARD", fill=(250, 204, 21), font=f_sub_en)
    title_font = _pick_pil_font_for_text(quiz_title, 38, f_title_en, f_title_hi)
    draw.text((48, 66), quiz_title, fill=(255, 255, 255), font=title_font)

    meta_line = f"{subject} | {topic}  •  Total Questions: {total_qs}  •  {date_str}"
    meta_font = _pick_pil_font_for_text(meta_line, 22, f_sub_en, f_sub_hi)
    draw.text((48, 132), meta_line[:85], fill=(203, 213, 225), font=meta_font)

    # Table Column Headers
    table_top = 212
    draw.rounded_rectangle([(36, table_top), (width - 36, table_top + 48)], radius=10, fill=(30, 41, 59))
    draw.text((62, table_top + 12), "RANK", fill=(148, 163, 184), font=f_hdr)
    draw.text((175, table_top + 12), "PARTICIPANT", fill=(148, 163, 184), font=f_hdr)
    draw.text((640, table_top + 12), "SCORE", fill=(148, 163, 184), font=f_hdr)
    draw.text((820, table_top + 12), "ACCURACY", fill=(148, 163, 184), font=f_hdr)
    draw.text((1005, table_top + 12), "AVG TIME", fill=(148, 163, 184), font=f_hdr)

    # Participant Rows
    y = table_top + 60
    rank_colors = {
        1: ((254, 240, 138), (113, 63, 18)),   # Gold badge
        2: ((226, 232, 240), (30, 41, 59)),    # Silver badge
        3: ((254, 215, 170), (124, 45, 18)),   # Bronze badge
    }

    for idx, row in enumerate(rows):
        rank = int(row.get("rank", idx + 1))
        name = str(row.get("user_name", "Participant"))[:26]
        score = row.get("score", 0)
        acc = row.get("accuracy", 0.0)
        avg_t = row.get("avg_time", 0.0)

        card_bg = (30, 41, 59) if idx % 2 == 0 else (23, 33, 50)
        if rank == 1:
            card_bg = (42, 48, 72)
        draw.rounded_rectangle([(36, y), (width - 36, y + 58)], radius=10, fill=card_bg)

        # Rank Pill
        badge_bg, badge_fg = rank_colors.get(rank, ((51, 65, 85), (241, 245, 249)))
        draw.rounded_rectangle([(54, y + 10), (132, y + 48)], radius=8, fill=badge_bg)
        rank_label = f"#{rank}"
        draw.text((74 if rank < 10 else 66, y + 15), rank_label, fill=badge_fg, font=f_row_en)

        # Name
        name_font = _pick_pil_font_for_text(name, 23, f_row_en, f_row_hi)
        draw.text((175, y + 15), name, fill=(248, 250, 252), font=name_font)

        # Score
        draw.text((640, y + 15), f"{score} / {total_qs}", fill=(74, 222, 128), font=f_row_en)

        # Accuracy
        draw.text((825, y + 15), f"{acc:.1f}%", fill=(56, 189, 248), font=f_row_en)

        # Avg Time
        draw.text((1015, y + 15), f"{avg_t:.1f}s", fill=(251, 191, 36), font=f_row_en)

        y += row_height

    # Footer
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


async def generate_visual_scorecard(
    quiz_data: Dict[str, Any],
    leaderboard: List[Dict[str, Any]],
) -> bytes:
    """Async wrapper generating a high-res PNG scorecard image."""
    await ensure_fonts()
    return await asyncio.to_thread(_render_scorecard_sync, quiz_data, leaderboard)


# -----------------------------------------------------------------------------
# 2. Top-3 Winner Certificates Generator (Golden, Silver, Bronze PNGs)
# -----------------------------------------------------------------------------
def _render_single_certificate_sync(
    quiz_data: Dict[str, Any],
    winner: Dict[str, Any],
    rank: int,
) -> bytes:
    """Render an ornate Golden (1st), Silver (2nd), or Bronze (3rd) certificate PNG."""
    width, height = 1400, 990

    palettes = {
        1: {
            "bg": (255, 251, 235),
            "outer_border": (180, 130, 20),
            "inner_border": (234, 179, 8),
            "accent": (146, 64, 14),
            "ribbon": (217, 119, 6),
            "medal_title": "1ST PLACE — GOLD MEDALIST",
        },
        2: {
            "bg": (248, 250, 252),
            "outer_border": (71, 85, 105),
            "inner_border": (148, 163, 184),
            "accent": (30, 41, 59),
            "ribbon": (100, 116, 139),
            "medal_title": "2ND PLACE — SILVER MEDALIST",
        },
        3: {
            "bg": (255, 247, 237),
            "outer_border": (154, 52, 18),
            "inner_border": (217, 119, 6),
            "accent": (124, 45, 18),
            "ribbon": (194, 65, 12),
            "medal_title": "3RD PLACE — BRONZE MEDALIST",
        },
    }
    pal = palettes.get(rank, palettes[1])

    img = Image.new("RGB", (width, height), color=pal["bg"])
    draw = ImageDraw.Draw(img)

    # Ornate Double Border
    draw.rectangle([(28, 28), (width - 28, height - 28)], outline=pal["outer_border"], width=12)
    draw.rectangle([(52, 52), (width - 52, height - 52)], outline=pal["inner_border"], width=4)

    # Corner Ornaments
    for cx, cy in [(52, 52), (width - 52, 52), (52, height - 52), (width - 52, height - 52)]:
        draw.ellipse([(cx - 18, cy - 18), (cx + 18, cy + 18)], fill=pal["outer_border"])

    f_heading = _load_pil_font(FONT_LATIN_PATH, 54)
    f_medal = _load_pil_font(FONT_LATIN_PATH, 28)
    f_body_en = _load_pil_font(FONT_LATIN_PATH, 28)
    f_body_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 28)
    f_name_en = _load_pil_font(FONT_LATIN_PATH, 62)
    f_name_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 62)
    f_quiz_en = _load_pil_font(FONT_LATIN_PATH, 36)
    f_quiz_hi = _load_pil_font(FONT_DEVANAGARI_PATH, 36)
    f_footer = _load_pil_font(FONT_LATIN_PATH, 23)

    def _draw_centered(y_pos: int, text: str, font: Any, fill: Tuple[int, int, int]) -> None:
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((width - tw) // 2, y_pos), text, font=font, fill=fill)

    # Top Ribbon Banner
    draw.rounded_rectangle([(380, 95), (width - 380, 152)], radius=26, fill=pal["ribbon"])
    _draw_centered(108, pal["medal_title"], f_medal, (255, 255, 255))

    # Certificate Header
    _draw_centered(195, "CERTIFICATE OF ACHIEVEMENT", f_heading, pal["accent"])
    _draw_centered(285, "This proud distinction is awarded to", f_body_en, (71, 85, 105))

    # Winner Name + Underline
    winner_name = str(winner.get("user_name", "Top Performer"))[:34]
    name_font = _pick_pil_font_for_text(winner_name, 62, f_name_en, f_name_hi)
    _draw_centered(355, winner_name, name_font, (15, 23, 42))
    draw.line([(320, 445), (width - 320, 445)], fill=pal["outer_border"], width=4)

    # Quiz Title & Performance Stats
    _draw_centered(480, "for outstanding performance in", f_body_en, (71, 85, 105))
    quiz_title = str(quiz_data.get("title", "Competitive Quiz Challenge"))[:54]
    q_font = _pick_pil_font_for_text(quiz_title, 36, f_quiz_en, f_quiz_hi)
    _draw_centered(535, f"“{quiz_title}”", q_font, pal["accent"])

    score = winner.get("score", 0)
    total_q = quiz_data.get("total_questions", 0)
    acc = winner.get("accuracy", 0.0)
    avg_t = winner.get("avg_time", 0.0)

    stats_line = f"Score: {score} / {total_q}   •   Accuracy: {acc:.1f}%   •   Avg Speed: {avg_t:.1f}s / Q"
    _draw_centered(625, stats_line, f_body_en, (30, 41, 59))

    # Footer Signatures / Seal
    date_str = datetime.now(IST).strftime("%d %B %Y")
    draw.line([(160, 825), (460, 825)], fill=(100, 116, 139), width=2)
    draw.text((225, 840), f"Date: {date_str}", fill=(71, 85, 105), font=f_footer)

    # Central Medal Seal
    draw.ellipse([(width // 2 - 62, 745), (width // 2 + 62, 869)], fill=pal["ribbon"], outline=pal["outer_border"], width=5)
    _draw_centered(790, f"RANK #{rank}", f_footer, (255, 255, 255))

    draw.line([(width - 460, 825), (width - 160, 825)], fill=(100, 116, 139), width=2)
    draw.text((width - 415, 840), "Quiz Examination Board", fill=(71, 85, 105), font=f_footer)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    img.close()
    return buf.getvalue()


async def generate_winner_certificates(
    quiz_data: Dict[str, Any],
    top_3_users: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Generate Golden (1st), Silver (2nd), and Bronze (3rd) PNG certificates.
    Returns a list of dicts: [{"user_name": ..., "rank": ..., "image_bytes": ...}, ...].
    """
    await ensure_fonts()
    results: List[Dict[str, Any]] = []
    for idx, user_row in enumerate(top_3_users[:3], start=1):
        rank = int(user_row.get("rank", idx))
        png_bytes = await asyncio.to_thread(
            _render_single_certificate_sync, quiz_data, user_row, rank
        )
        results.append(
            {
                "user_name": user_row.get("user_name", f"Rank {rank}"),
                "rank": rank,
                "image_bytes": png_bytes,
            }
        )
    return results


# -----------------------------------------------------------------------------
# 3. Custom Printable PDF Builder (fpdf2 + uharfbuzz Devanagari/English/Emoji)
# -----------------------------------------------------------------------------
class CustomQuizPDF(FPDF):
    """
    Custom FPDF subclass with:
      - Automatic per-page translucent diagonal watermark
      - Custom Institute/Library Header + optional Logo image
      - Page X of Y footer
      - uharfbuzz text shaping enabled for Devanagari conjuncts & NotoEmoji fallback
    """

    def __init__(self, preset: Dict[str, Any], quiz_meta: Dict[str, Any]) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.preset = preset
        self.quiz_meta = quiz_meta
        self.highlight_rgb = hex_to_rgb(preset.get("highlight_hex", "#1E88E5"))
        self.set_auto_page_break(auto=True, margin=18)

        # Register NotoSansDevanagari (Primary), NotoSans (English), and NotoEmoji
        if os.path.exists(FONT_DEVANAGARI_PATH):
            self.add_font("NotoDeva", style="", fname=FONT_DEVANAGARI_PATH)
        if os.path.exists(FONT_LATIN_PATH):
            self.add_font("NotoSans", style="", fname=FONT_LATIN_PATH)
        if os.path.exists(FONT_EMOJI_PATH):
            self.add_font("NotoEmoji", style="", fname=FONT_EMOJI_PATH)

        # Enable HarfBuzz text shaping and fallback chain
        self.set_text_shaping(True)
        available_fallbacks = []
        if "notosans" in self.fonts:
            available_fallbacks.append("NotoSans")
        if "notoemoji" in self.fonts:
            available_fallbacks.append("NotoEmoji")
        if available_fallbacks:
            self.set_fallback_fonts(available_fallbacks)

        self.primary_font = "NotoDeva" if "notodeva" in self.fonts else "NotoSans"

    def header(self) -> None:
        # 1. Translucent Diagonal Watermark across every page
        if self.preset.get("watermark_enabled") and self.preset.get("watermark_text"):
            wm_text = str(self.preset["watermark_text"]).strip()[:48]
            if wm_text:
                with self.local_context(fill_opacity=0.09):
                    self.set_font(self.primary_font, size=38)
                    self.set_text_color(100, 116, 139)
                    with self.rotation(angle=38, x=105, y=148):
                        self.text(x=32, y=155, text=wm_text)

        # 2. Top Header Banner (Full on Page 1, compact on Page 2+)
        r, g, b = self.highlight_rgb
        header_text = str(self.preset.get("header_text", "") or "").strip()
        logo_path = str(self.preset.get("logo_path", "") or "").strip()

        if self.page_no() == 1:
            start_y = 10
            text_left_margin = 14
            if logo_path and os.path.exists(logo_path):
                try:
                    self.image(logo_path, x=14, y=10, w=20, h=20)
                    text_left_margin = 38
                except Exception as exc:
                    logger.warning("Could not render PDF logo %s: %s", logo_path, exc)

            if header_text:
                self.set_xy(text_left_margin, start_y)
                self.set_font(self.primary_font, size=14)
                self.set_text_color(r, g, b)
                self.multi_cell(w=196 - text_left_margin, h=6.5, text=header_text, align="L")

            # Title & Subtitle Box
            box_y = max(self.get_y() + 2, 33 if (logo_path and os.path.exists(logo_path)) else self.get_y() + 2)
            soft_bg = _lighten_rgb(self.highlight_rgb, 0.90)
            self.set_fill_color(*soft_bg)
            self.set_draw_color(r, g, b)
            self.set_line_width(0.4)

            title_text = str(
                self.preset.get("title_text") or self.quiz_meta.get("title") or "Practice Question Paper"
            ).strip()
            subtitle_text = str(
                self.preset.get("subtitle_text")
                or f"Subject: {self.quiz_meta.get('subject', 'General')}  |  Topic: {self.quiz_meta.get('topic', 'Mixed')}  |  Quiz ID: {self.quiz_meta.get('quiz_id', '')}"
            ).strip()

            self.set_xy(14, box_y)
            self.set_font(self.primary_font, size=13)
            self.set_text_color(15, 23, 42)
            self.multi_cell(w=182, h=7.5, text=title_text, border="LTR", align="C", fill=True)

            self.set_x(14)
            self.set_font(self.primary_font, size=9.5)
            self.set_text_color(71, 85, 105)
            self.multi_cell(w=182, h=6, text=subtitle_text, border="LBR", align="C", fill=True)
            self.ln(4)
        else:
            # Compact running header on subsequent pages
            self.set_xy(14, 9)
            self.set_font(self.primary_font, size=8.5)
            self.set_text_color(100, 116, 139)
            running_title = header_text or str(self.quiz_meta.get("title", "Quiz Paper"))
            self.cell(w=182, h=5, text=running_title[:90], align="R")
            self.set_draw_color(203, 213, 225)
            self.line(14, 15, 196, 15)
            self.set_y(18)

    def footer(self) -> None:
        self.set_y(-13)
        self.set_draw_color(203, 213, 225)
        self.line(14, self.get_y(), 196, self.get_y())
        self.set_font(self.primary_font, size=8.5)
        self.set_text_color(100, 116, 139)
        date_str = datetime.now(IST).strftime("%d %b %Y")
        self.cell(w=91, h=6, text=f"Generated on {date_str}", align="L")
        self.cell(w=91, h=6, text=f"Page {self.page_no()} of {{nb}}", align="R")


def _build_pdf_bytes_sync(
    quiz_doc: Dict[str, Any],
    questions: List[Dict[str, Any]],
    preset: Dict[str, Any],
) -> bytes:
    """Render the complete A4 PDF document synchronously using CustomQuizPDF."""
    pdf = CustomQuizPDF(preset=preset, quiz_meta=quiz_doc)
    pdf.alias_nb_pages()
    pdf.add_page()

    layout_mode = preset.get("layout_mode", "layout_1")
    r, g, b = hex_to_rgb(preset.get("highlight_hex", "#1E88E5"))
    soft_highlight = _lighten_rgb((r, g, b), 0.86)
    opt_letters = ["A", "B", "C", "D"]

    for idx, q in enumerate(questions, start=1):
        q_text = str(q.get("question", "")).strip()
        options = list(q.get("options", []))[:4]
        c_idx = int(q.get("correct_index", 0))
        if c_idx < 0 or c_idx >= len(options):
            c_idx = 0
        explanation = str(q.get("explanation", "") or "").strip()

        # Prevent orphan question header near bottom of page
        if pdf.get_y() > 245:
            pdf.add_page()

        # Question Stem
        pdf.set_x(14)
        pdf.set_font(pdf.primary_font, size=11)
        pdf.set_text_color(15, 23, 42)
        pdf.multi_cell(w=182, h=6.2, text=f"Q{idx}. {q_text}")
        pdf.ln(1)

        if layout_mode == "layout_1":
            # Layout 1: Test Series Mode (Clean options only; answer key at end)
            for o_i, opt_text in enumerate(options):
                pdf.set_x(18)
                pdf.set_font(pdf.primary_font, size=10.2)
                pdf.set_text_color(51, 65, 85)
                pdf.multi_cell(w=178, h=5.8, text=f"({opt_letters[o_i]}) {opt_text}")
            pdf.ln(3)

        elif layout_mode == "layout_2":
            # Layout 2: Highlighted Option Mode (Correct option highlighted with custom Hex color)
            for o_i, opt_text in enumerate(options):
                pdf.set_x(18)
                pdf.set_font(pdf.primary_font, size=10.2)
                if o_i == c_idx:
                    pdf.set_fill_color(*soft_highlight)
                    pdf.set_draw_color(r, g, b)
                    pdf.set_text_color(r, g, b)
                    pdf.multi_cell(
                        w=178,
                        h=6.2,
                        text=f"✓ ({opt_letters[o_i]}) {opt_text}",
                        border=1,
                        fill=True,
                    )
                else:
                    pdf.set_text_color(51, 65, 85)
                    pdf.multi_cell(w=178, h=5.8, text=f"   ({opt_letters[o_i]}) {opt_text}")

            if explanation:
                pdf.ln(1)
                pdf.set_x(18)
                pdf.set_font(pdf.primary_font, size=9.5)
                pdf.set_text_color(71, 85, 105)
                pdf.multi_cell(w=178, h=5.4, text=f"Explanation: {explanation}")
            pdf.ln(3.5)

        else:
            # Layout 3: Q -> Colored Answer Box -> Detailed Explanation Mode
            for o_i, opt_text in enumerate(options):
                pdf.set_x(18)
                pdf.set_font(pdf.primary_font, size=10.2)
                pdf.set_text_color(51, 65, 85)
                pdf.multi_cell(w=178, h=5.8, text=f"({opt_letters[o_i]}) {opt_text}")

            pdf.ln(1.2)
            pdf.set_x(18)
            pdf.set_fill_color(*soft_highlight)
            pdf.set_draw_color(r, g, b)
            pdf.set_text_color(r, g, b)
            pdf.set_font(pdf.primary_font, size=10)
            ans_line = f"Correct Answer: ({opt_letters[c_idx]}) {options[c_idx]}"
            pdf.multi_cell(w=178, h=6.4, text=ans_line, border=1, fill=True)

            if explanation:
                pdf.set_x(18)
                pdf.set_font(pdf.primary_font, size=9.5)
                pdf.set_text_color(51, 65, 85)
                pdf.multi_cell(w=178, h=5.4, text=f"Explanation: {explanation}")
            pdf.ln(3.5)

    # Append Answer Key & Detailed Explanations at the end for Layout 1 (Test Series Mode)
    if layout_mode == "layout_1":
        pdf.add_page()
        pdf.set_x(14)
        pdf.set_fill_color(r, g, b)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font(pdf.primary_font, size=12)
        pdf.cell(w=182, h=8.5, text="  ANSWER KEY & DETAILED EXPLANATIONS", fill=True, ln=True)
        pdf.ln(3)

        for idx, q in enumerate(questions, start=1):
            options = list(q.get("options", []))[:4]
            c_idx = int(q.get("correct_index", 0))
            if c_idx < 0 or c_idx >= len(options):
                c_idx = 0
            explanation = str(q.get("explanation", "") or "").strip()

            if pdf.get_y() > 260:
                pdf.add_page()

            pdf.set_x(14)
            pdf.set_font(pdf.primary_font, size=10)
            pdf.set_text_color(r, g, b)
            pdf.multi_cell(
                w=182,
                h=5.8,
                text=f"Q{idx}. Answer: ({opt_letters[c_idx]}) {options[c_idx]}",
            )
            if explanation:
                pdf.set_x(18)
                pdf.set_font(pdf.primary_font, size=9.3)
                pdf.set_text_color(71, 85, 105)
                pdf.multi_cell(w=178, h=5.2, text=f"Explanation: {explanation}")
            pdf.ln(1.5)

    output_bytes = bytes(pdf.output())
    gc.collect()
    return output_bytes


async def generate_custom_pdf(
    quiz_id: str,
    operator_id: int,
    override_preset: Optional[Dict[str, Any]] = None,
    user_wrong_only: bool = False,
    user_id: Optional[int] = None,
) -> Tuple[bytes, str, int]:
    """
    Generate a customized printable PDF for `quiz_id`.
    - Loads `operator_id`'s branding defaults from MongoDB `pdf_presets` (merged with `override_preset`).
    - If `user_wrong_only=True` and `user_id` is given, fetches `wrong_indices` from
      MongoDB `user_wrong_questions` and includes ONLY those questions in the PDF.
    Returns `(pdf_bytes, suggested_filename, included_question_count)`.
    """
    await ensure_fonts()

    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        raise ValueError(f"Quiz '{quiz_id}' not found in database.")

    all_questions = quiz_doc.get("questions", [])
    if not all_questions:
        raise ValueError(f"Quiz '{quiz_id}' has no questions.")

    base_preset = await db.get_pdf_preset(operator_id)
    if override_preset:
        base_preset.update(override_preset)

    selected_questions = all_questions
    filename_suffix = "Paper"

    if user_wrong_only and user_id is not None:
        wrong_indices = await db.get_wrong_questions(user_id=user_id, quiz_id=quiz_id)
        if not wrong_indices:
            raise ValueError("इस क्विज़ में आपका कोई भी गलत या छूटा हुआ प्रश्न नहीं है! 🎉")
        selected_questions = [
            all_questions[i] for i in wrong_indices if 0 <= i < len(all_questions)
        ]
        if not selected_questions:
            raise ValueError("No matching revision questions found.")
        base_preset = dict(base_preset)
        base_preset["title_text"] = f"Personal Revision Notes — {quiz_doc.get('title', quiz_id)}"
        filename_suffix = f"Revision_{user_id}"

    pdf_bytes = await asyncio.to_thread(
        _build_pdf_bytes_sync, quiz_doc, selected_questions, base_preset
    )
    safe_qid = re.sub(r"[^A-Za-z0-9_-]", "_", quiz_id)
    filename = f"{safe_qid}_{filename_suffix}.pdf"
    return pdf_bytes, filename, len(selected_questions)


# -----------------------------------------------------------------------------
# Interactive Telegram PDF Customization Menu (`/pdf_settings` & `/export_pdf`)
# -----------------------------------------------------------------------------
def _format_preset_dashboard(preset: Dict[str, Any], target_quiz_id: Optional[str] = None) -> str:
    wm_status = "ON ✅" if preset.get("watermark_enabled") else "OFF ❌"
    wm_text = preset.get("watermark_text") or "(Not Set)"
    logo_status = "Uploaded ✅" if (preset.get("logo_path") and os.path.exists(preset["logo_path"])) else "None"
    layout_name = LAYOUT_LABELS.get(preset.get("layout_mode", "layout_1"), "Layout 1")

    lines = [
        "🖨️ *CUSTOM PDF BRANDING & LAYOUT STUDIO*",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    if target_quiz_id:
        lines.append(f"🎯 *Target Quiz ID:* `{target_quiz_id}`")
    lines.extend(
        [
            f"🏛️ *Header Text:* {preset.get('header_text') or '(None)'}",
            f"📌 *PDF Title:* {preset.get('title_text') or '(Auto Quiz Title)'}",
            f"📝 *Subtitle:* {preset.get('subtitle_text') or '(Auto Subject/Topic)'}",
            f"💧 *Watermark:* {wm_status} — `{wm_text}`",
            f"🖼️ *Logo Image:* {logo_status}",
            f"🎨 *Highlight Hex Color:* `{preset.get('highlight_hex', '#1E88E5')}`",
            f"📐 *Selected Layout:* {layout_name}",
            "━━━━━━━━━━━━━━━━━━━━━━",
            "नीचे दिए गए बटनों से किसी भी सेटिंग को तुरंत बदलें और PDF जनरेट करें:",
        ]
    )
    return "\n".join(lines)


def _pdf_studio_keyboard(preset: Dict[str, Any], has_target_quiz: bool) -> InlineKeyboardMarkup:
    wm_toggle_label = "💧 Watermark: ON ✅" if preset.get("watermark_enabled") else "💧 Watermark: OFF ❌"
    current_layout = preset.get("layout_mode", "layout_1")

    rows = [
        [
            InlineKeyboardButton("🏛️ Edit Header", callback_data="pdfui:edit_header"),
            InlineKeyboardButton("📌 Edit Title", callback_data="pdfui:edit_title"),
        ],
        [
            InlineKeyboardButton("📝 Edit Subtitle", callback_data="pdfui:edit_subtitle"),
            InlineKeyboardButton("🖼️ Upload Logo", callback_data="pdfui:edit_logo"),
        ],
        [
            InlineKeyboardButton(wm_toggle_label, callback_data="pdfui:toggle_wm"),
            InlineKeyboardButton("✏️ Watermark Text", callback_data="pdfui:edit_wm_text"),
        ],
        [
            InlineKeyboardButton("🎨 Pick Hex Color", callback_data="pdfui:color_menu"),
        ],
        [
            InlineKeyboardButton(
                f"{'🔘' if current_layout == 'layout_1' else '⚪'} Layout 1: Test Series",
                callback_data="pdfui:layout:layout_1",
            )
        ],
        [
            InlineKeyboardButton(
                f"{'🔘' if current_layout == 'layout_2' else '⚪'} Layout 2: Highlighted Option",
                callback_data="pdfui:layout:layout_2",
            )
        ],
        [
            InlineKeyboardButton(
                f"{'🔘' if current_layout == 'layout_3' else '⚪'} Layout 3: Q → Answer → Exp",
                callback_data="pdfui:layout:layout_3",
            )
        ],
    ]

    if has_target_quiz:
        rows.append([InlineKeyboardButton("📥 GENERATE & DOWNLOAD PDF NOW", callback_data="pdfui:generate_now")])
    rows.append([InlineKeyboardButton("✅ Save & Close", callback_data="pdfui:close")])
    return InlineKeyboardMarkup(rows)


def _color_picker_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔵 Royal Blue (#2563EB)", callback_data="pdfui:sethex:#2563EB"),
                InlineKeyboardButton("🟢 Emerald (#16A34A)", callback_data="pdfui:sethex:#16A34A"),
            ],
            [
                InlineKeyboardButton("🔴 Crimson (#DC2626)", callback_data="pdfui:sethex:#DC2626"),
                InlineKeyboardButton("🟣 Purple (#7C3AED)", callback_data="pdfui:sethex:#7C3AED"),
            ],
            [
                InlineKeyboardButton("🟠 Saffron (#EA580C)", callback_data="pdfui:sethex:#EA580C"),
                InlineKeyboardButton("⬛ Slate (#0F172A)", callback_data="pdfui:sethex:#0F172A"),
            ],
            [InlineKeyboardButton("🔙 Back to PDF Menu", callback_data="pdfui:back_menu")],
        ]
    )


@operator_only
async def pdf_settings_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Entry point for `/pdf_settings` OR `/export_pdf <quiz_id>`.
    Opens the interactive PDF branding & layout customization dashboard.
    """
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return ConversationHandler.END

    target_quiz_id: Optional[str] = None
    if context.args and len(context.args) >= 1:
        candidate = context.args[0].strip()
        quiz_doc = await db.get_quiz(candidate)
        if not quiz_doc:
            await message.reply_text(f"❌ Quiz ID `{candidate}` नहीं मिला।", parse_mode="Markdown")
            return ConversationHandler.END
        target_quiz_id = candidate

    preset = await db.get_pdf_preset(user.id)
    context.user_data["pdf_preset_draft"] = preset
    context.user_data["pdf_target_quiz_id"] = target_quiz_id

    await message.reply_text(
        _format_preset_dashboard(preset, target_quiz_id),
        parse_mode="Markdown",
        reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
    )
    return PDF_STATE_MENU


async def handle_pdf_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END

    data = query.data or ""
    preset = context.user_data.get("pdf_preset_draft") or await db.get_pdf_preset(user.id)
    target_quiz_id = context.user_data.get("pdf_target_quiz_id")

    if data == "pdfui:close":
        await db.save_pdf_preset(user.id, preset)
        await query.answer("✅ PDF Settings Saved!")
        await query.edit_message_text("✅ आपकी PDF ब्रांडिंग सेटिंग्स सुरक्षित कर ली गई हैं।")
        return ConversationHandler.END

    if data == "pdfui:toggle_wm":
        preset["watermark_enabled"] = not bool(preset.get("watermark_enabled", False))
        await db.save_pdf_preset(user.id, preset)
        await query.answer(f"Watermark {'ON' if preset['watermark_enabled'] else 'OFF'}")
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return PDF_STATE_MENU

    if data.startswith("pdfui:layout:"):
        new_layout = data.split(":")[-1]
        preset["layout_mode"] = new_layout
        await db.save_pdf_preset(user.id, preset)
        await query.answer("📐 Layout updated!")
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return PDF_STATE_MENU

    if data == "pdfui:color_menu":
        await query.answer()
        await query.edit_message_text(
            "🎨 *Custom Highlight Hex Color*\n\n"
            "नीचे दिए गए प्रीसेट रंग चुनें या चैट में कोई भी 6-अंकों का Hex कोड टाइप करें (जैसे `#16A34A` या `#2563EB`):",
            parse_mode="Markdown",
            reply_markup=_color_picker_keyboard(),
        )
        return PDF_STATE_EDIT_COLOR

    if data.startswith("pdfui:sethex:"):
        hex_code = data.split(":")[-1]
        preset["highlight_hex"] = hex_code
        await db.save_pdf_preset(user.id, preset)
        await query.answer(f"🎨 Color set to {hex_code}")
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return PDF_STATE_MENU

    if data == "pdfui:back_menu":
        await query.answer()
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return PDF_STATE_MENU

    if data == "pdfui:edit_header":
        await query.answer()
        await query.edit_message_text(
            "🏛️ *Enter Header Text*\n"
            "अपने संस्थान/लाइब्रेरी का नाम, पता या संपर्क विवरण लिखें (हटाने के लिए `clear` लिखें):",
            parse_mode="Markdown",
        )
        return PDF_STATE_EDIT_HEADER

    if data == "pdfui:edit_title":
        await query.answer()
        await query.edit_message_text(
            "📌 *Enter PDF Title*\n"
            "PDF का मुख्य शीर्षक दर्ज करें (क्विज़ का डिफ़ॉल्ट नाम रखने के लिए `auto` लिखें):",
            parse_mode="Markdown",
        )
        return PDF_STATE_EDIT_TITLE

    if data == "pdfui:edit_subtitle":
        await query.answer()
        await query.edit_message_text(
            "📝 *Enter PDF Subtitle*\n"
            "सबटाइटल दर्ज करें (डिफ़ॉल्ट Subject/Topic रखने के लिए `auto` लिखें):",
            parse_mode="Markdown",
        )
        return PDF_STATE_EDIT_SUBTITLE

    if data == "pdfui:edit_wm_text":
        await query.answer()
        await query.edit_message_text(
            "💧 *Enter Diagonal Watermark Text*\n"
            "हर पेज पर तिरछा दिखने वाला वॉटरमार्क टेक्स्ट लिखें (जैसे `@MyCoachingAcademy`):",
            parse_mode="Markdown",
        )
        return PDF_STATE_EDIT_WATERMARK

    if data == "pdfui:edit_logo":
        await query.answer()
        await query.edit_message_text(
            "🖼️ *Upload Institute / Brand Logo*\n"
            "कृपया PNG या JPG लोगो इमेज भेजें (या लोगो हटाने के लिए `clear` लिखें):",
            parse_mode="Markdown",
        )
        return PDF_STATE_EDIT_LOGO

    if data == "pdfui:generate_now":
        if not target_quiz_id:
            await query.answer("⚠️ कोई Target Quiz ID नहीं चुनी गई है।", show_alert=True)
            return PDF_STATE_MENU

        await query.answer("⏳ Generating PDF...")
        await db.save_pdf_preset(user.id, preset)
        await query.edit_message_text(f"⏳ Building customized PDF for `{target_quiz_id}`...", parse_mode="Markdown")

        try:
            pdf_bytes, filename, count = await generate_custom_pdf(
                quiz_id=target_quiz_id,
                operator_id=user.id,
                override_preset=preset,
            )
            await query.message.reply_document(
                document=io.BytesIO(pdf_bytes),
                filename=filename,
                caption=(
                    f"📄 *{filename}*\n"
                    f"❓ Total Questions: {count} | 📐 {LAYOUT_LABELS.get(preset.get('layout_mode', 'layout_1'))}"
                ),
                parse_mode="Markdown",
            )
        except Exception as exc:
            logger.exception("PDF export failed: %s", exc)
            await query.message.reply_text(f"❌ PDF generation error: {exc}")

        return ConversationHandler.END

    return PDF_STATE_MENU


async def _return_to_pdf_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    preset = context.user_data["pdf_preset_draft"]
    target_quiz_id = context.user_data.get("pdf_target_quiz_id")
    await db.save_pdf_preset(user.id, preset)

    await update.effective_message.reply_text(
        _format_preset_dashboard(preset, target_quiz_id),
        parse_mode="Markdown",
        reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
    )
    return PDF_STATE_MENU


async def handle_pdf_edit_header(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    val = (update.effective_message.text or "").strip()
    context.user_data["pdf_preset_draft"]["header_text"] = "" if val.lower() == "clear" else val
    return await _return_to_pdf_menu(update, context)


async def handle_pdf_edit_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    val = (update.effective_message.text or "").strip()
    context.user_data["pdf_preset_draft"]["title_text"] = "" if val.lower() == "auto" else val
    return await _return_to_pdf_menu(update, context)


async def handle_pdf_edit_subtitle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    val = (update.effective_message.text or "").strip()
    context.user_data["pdf_preset_draft"]["subtitle_text"] = "" if val.lower() == "auto" else val
    return await _return_to_pdf_menu(update, context)


async def handle_pdf_edit_watermark(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    val = (update.effective_message.text or "").strip()
    if val.lower() == "clear":
        context.user_data["pdf_preset_draft"]["watermark_text"] = ""
        context.user_data["pdf_preset_draft"]["watermark_enabled"] = False
    else:
        context.user_data["pdf_preset_draft"]["watermark_text"] = val
        context.user_data["pdf_preset_draft"]["watermark_enabled"] = True
    return await _return_to_pdf_menu(update, context)


async def handle_pdf_edit_color_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.effective_message.text or "").strip()
    cleaned = raw if raw.startswith("#") else f"#{raw}"
    if not re.match(r"^#[0-9A-Fa-f]{6}$", cleaned):
        await update.effective_message.reply_text(
            "⚠️ कृपया सही 6-अंकों का Hex Color कोड लिखें (जैसे `#16A34A` या `#2563EB`)।"
        )
        return PDF_STATE_EDIT_COLOR
    context.user_data["pdf_preset_draft"]["highlight_hex"] = cleaned.upper()
    return await _return_to_pdf_menu(update, context)


async def handle_pdf_edit_logo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return PDF_STATE_EDIT_LOGO

    if message.text and message.text.strip().lower() == "clear":
        context.user_data["pdf_preset_draft"]["logo_path"] = ""
        return await _return_to_pdf_menu(update, context)

    os.makedirs(LOGOS_DIR, exist_ok=True)
    logo_dest = os.path.join(LOGOS_DIR, f"logo_{user.id}.png")

    try:
        if message.photo:
            tg_file = await message.photo[-1].get_file()
        elif message.document and (message.document.mime_type or "").startswith("image/"):
            tg_file = await message.document.get_file()
        else:
            await message.reply_text("⚠️ कृपया PNG/JPG इमेज भेजें या `clear` लिखें।", parse_mode="Markdown")
            return PDF_STATE_EDIT_LOGO

        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        buf.seek(0)
        pil_img = Image.open(buf).convert("RGBA")
        pil_img.thumbnail((300, 300))
        pil_img.save(logo_dest, format="PNG")
        pil_img.close()
        buf.close()

        context.user_data["pdf_preset_draft"]["logo_path"] = logo_dest
        return await _return_to_pdf_menu(update, context)
    except Exception as exc:
        logger.exception("Logo upload failed: %s", exc)
        await message.reply_text(f"❌ Logo upload error: {exc}")
        return PDF_STATE_EDIT_LOGO


async def cancel_pdf_studio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_message:
        await update.effective_message.reply_text("❌ PDF customization cancelled.")
    return ConversationHandler.END


def build_pdf_studio_handler() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("pdf_settings", pdf_settings_entry),
            CommandHandler("export_pdf", pdf_settings_entry),
        ],
        states={
            PDF_STATE_MENU: [
                CallbackQueryHandler(handle_pdf_menu_callback, pattern=r"^pdfui:"),
            ],
            PDF_STATE_EDIT_HEADER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_header),
            ],
            PDF_STATE_EDIT_TITLE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_title),
            ],
            PDF_STATE_EDIT_SUBTITLE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_subtitle),
            ],
            PDF_STATE_EDIT_WATERMARK: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_watermark),
            ],
            PDF_STATE_EDIT_COLOR: [
                CallbackQueryHandler(handle_pdf_menu_callback, pattern=r"^pdfui:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_color_text),
            ],
            PDF_STATE_EDIT_LOGO: [
                MessageHandler(
                    filters.PHOTO | filters.Document.IMAGE | (filters.TEXT & ~filters.COMMAND),
                    handle_pdf_edit_logo,
                ),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_pdf_studio)],
        name="pdf_branding_studio",
        persistent=False,
        allow_reentry=True,
    )


def register_generator_handlers(application: Application) -> None:
    """Register `/pdf_settings` and `/export_pdf` handlers onto PTB Application."""
    application.add_handler(build_pdf_studio_handler())
