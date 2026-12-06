# -*- coding: utf-8 -*-
"""
Visual Scorecard, Top-3 Winner Certificates, Granular Hex-Branded Custom PDF Generator
(with Crash-Proof WeasyPrint HTML-to-PDF + Automatic FPDF Fallback),
Interactive `/branding` Studio (`brand_*` callbacks + `/color-picker` WebApp data),
and 3-Mode Self-Contained Offline HTML WebApp Generator (`generators.py`).
"""

import asyncio
import base64
import gc
import html
import io
import json
import logging
import os
import re
import unicodedata
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import aiohttp
from fpdf import FPDF
from PIL import Image, ImageDraw, ImageFont
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from auth import is_authorized, operator_only
from config import config
from database import db

logger = logging.getLogger("quiz_bot.generators")

# Crash-proof optional WeasyPrint import (never crashes startup if system Pango/Cairo libs are absent)
try:
    import weasyprint  # type: ignore

    WEASYPRINT_AVAILABLE = True
except Exception as _wp_import_err:
    weasyprint = None  # type: ignore
    WEASYPRINT_AVAILABLE = False
    logger.warning("WeasyPrint unavailable at startup; using FPDF fallback: %s", _wp_import_err)

IST = ZoneInfo("Asia/Kolkata")
FONTS_DIR = "./fonts"
LOGOS_DIR = "./logos"

FONT_SOURCES: Dict[str, List[str]] = {
    "NotoSansDevanagari-Regular.ttf": [
        "https://github.com/google/fonts/raw/main/ofl/notosansdevanagari/NotoSansDevanagari%5Bwdth%2Cwght%5D.ttf",
        "https://raw.githubusercontent.com/notofonts/devanagari/main/fonts/NotoSansDevanagari/full/ttf/NotoSansDevanagari-Regular.ttf",
    ],
    "NotoSansDevanagari-Bold.ttf": [
        "https://github.com/google/fonts/raw/main/ofl/notosansdevanagari/NotoSansDevanagari%5Bwdth%2Cwght%5D.ttf",
        "https://raw.githubusercontent.com/notofonts/devanagari/main/fonts/NotoSansDevanagari/full/ttf/NotoSansDevanagari-Bold.ttf",
    ],
    "NotoSans-Regular.ttf": [
        "https://github.com/google/fonts/raw/main/ofl/notosans/NotoSans%5Bwdth%2Cwght%5D.ttf",
        "https://raw.githubusercontent.com/notofonts/latin-greek-cyrillic/main/fonts/NotoSans/full/ttf/NotoSans-Regular.ttf",
    ],
    "NotoSans-Bold.ttf": [
        "https://github.com/google/fonts/raw/main/ofl/notosans/NotoSans%5Bwdth%2Cwght%5D.ttf",
        "https://raw.githubusercontent.com/notofonts/latin-greek-cyrillic/main/fonts/NotoSans/full/ttf/NotoSans-Bold.ttf",
    ],
    "NotoEmoji-Regular.ttf": [
        "https://github.com/google/fonts/raw/main/ofl/notoemoji/NotoEmoji%5Bwght%5D.ttf",
        "https://raw.githubusercontent.com/notofonts/noto-emoji/main/fonts/NotoEmoji-Regular.ttf",
    ],
}

FONT_DEVANAGARI_PATH = os.path.join(FONTS_DIR, "NotoSansDevanagari-Regular.ttf")
FONT_DEVANAGARI_BOLD_PATH = os.path.join(FONTS_DIR, "NotoSansDevanagari-Bold.ttf")
FONT_LATIN_PATH = os.path.join(FONTS_DIR, "NotoSans-Regular.ttf")
FONT_LATIN_BOLD_PATH = os.path.join(FONTS_DIR, "NotoSans-Bold.ttf")
FONT_EMOJI_PATH = os.path.join(FONTS_DIR, "NotoEmoji-Regular.ttf")

(
    BRAND_STATE_MENU,
    BRAND_STATE_EDIT_HEADER,
    BRAND_STATE_EDIT_TITLE,
    BRAND_STATE_EDIT_SUBTITLE,
    BRAND_STATE_EDIT_WATERMARK,
    BRAND_STATE_EDIT_FOOTER,
    BRAND_STATE_EDIT_LOGO,
    BRAND_STATE_EDIT_COLOR,
) = range(100, 108)

LAYOUT_LABELS: Dict[str, str] = {
    "type_1": "Type 1: Answer Highlight Only (Compact)",
    "type_2": "Type 2: Explanation Just Below Answer",
    "type_3": "Type 3: Test Series / Mock Paper Style",
    "layout_1": "Type 3: Test Series / Mock Paper Style",
    "layout_2": "Type 1: Answer Highlight Only (Compact)",
    "layout_3": "Type 2: Explanation Just Below Answer",
}

COLOR_TARGET_LABELS: Dict[str, str] = {
    "header_color": "Header Banner Color",
    "title_color": "Quiz Title & Heading Color",
    "footer_color": "Footer Bar & Text Color",
    "wm_color": "Watermark Tint Color",
    "highlight_color": "Correct Answer Highlight Color",
}

# Known garbled / legacy-font junk tokens & KrutiDev fragments
_KNOWN_JUNK_TOKENS_RE = re.compile(
    r"(?:Aो|002ो|NWी|1C22|फं-|चहडे|भ्हBइश्व|रगिंभ|9हचइस्त्प्रेश|X\s*इहान|NWत्महीं|Dğह|"
    r"शधउच|तिषभुज्|RNइ|इस्त्|षीभा|त्लई|LXZ|B13हि|रउिम्र|हृष|शंL|षC3|GgJ|PdfXpert|PdfTaskari)",
    re.IGNORECASE,
)
_STRAY_JUNK_SYMBOLS_RE = re.compile(r"[¤¢½Ðü¦§¨©«»¬®¯°±²³´¶·¸¹º»¼½¾¿]")
_DEVANAGARI_COMBINING_MARKS_RE = re.compile(
    r"[\u0900-\u0903\u093A-\u094F\u0951-\u0957\u0962-\u0963]"
)
_GARBLED_META_EXACT = {"ha", "ka", "ha db", "ggj", "na", "n/a", "none", "null", "unknown"}


def _nfc(text: str) -> str:
    """Normalize text to Unicode NFC so Devanagari matras and conjuncts render cleanly."""
    return unicodedata.normalize("NFC", text) if text else ""


def _is_garbled_segment(segment: str) -> bool:
    """Detect whether a line or trailing sentence segment contains corrupted KrutiDev/legacy font junk."""
    seg = segment.strip()
    if not seg:
        return True
    if _KNOWN_JUNK_TOKENS_RE.search(seg) or _STRAY_JUNK_SYMBOLS_RE.search(seg):
        return True

    tokens = seg.split()
    if not tokens:
        return True

    corrupt_tokens = 0
    for tok in tokens:
        has_ascii_alpha = bool(re.search(r"[A-Za-z]", tok))
        has_deva = bool(re.search(r"[\u0900-\u097F]", tok))
        has_digit = bool(re.search(r"\d", tok))
        if (has_ascii_alpha and has_deva) or (has_digit and has_deva and len(tok) >= 2):
            corrupt_tokens += 1
            continue
        if re.fullmatch(r"[A-Za-z]*\d+[A-Za-z0-9]*", tok) and len(tok) >= 3 and not has_deva:
            corrupt_tokens += 1
            continue
        if re.fullmatch(r"[A-Z]{2,5}", tok) and any(re.search(r"[\u0900-\u097F]", t) for t in tokens):
            corrupt_tokens += 1
            continue
        if "/" in tok and has_deva and len(tok) <= 10:
            corrupt_tokens += 1
            continue
        if _DEVANAGARI_COMBINING_MARKS_RE.fullmatch(tok):
            corrupt_tokens += 1

    if len(tokens) >= 2 and (corrupt_tokens / float(len(tokens))) >= 0.25:
        return True
    if len(tokens) == 1 and corrupt_tokens == 1:
        return True
    return False


def sanitize_explanation(raw_explanation: Any) -> str:
    """
    Clean corrupted or garbled lines/trailing segments in `explanation` after opening lines
    while keeping clean Hindi and English explanation text intact (Unicode NFC normalized).
    """
    if not raw_explanation:
        return ""

    text = _nfc(str(raw_explanation)).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd]", "", text)
    text = _STRAY_JUNK_SYMBOLS_RE.sub("", text).strip()
    if not text:
        return ""

    kept_lines: List[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue

        if _is_garbled_segment(line):
            break

        segments = re.split(r"(?<=[।\.])\s+", line)
        valid_segments: List[str] = []
        hit_corruption = False
        for seg in segments:
            if _is_garbled_segment(seg):
                hit_corruption = True
                break
            valid_segments.append(seg.strip())

        cleaned_line = re.sub(r"\s{2,}", " ", " ".join(valid_segments)).strip()
        if cleaned_line and not _is_garbled_segment(cleaned_line):
            kept_lines.append(cleaned_line)

        if hit_corruption:
            break

    return _nfc("\n".join(kept_lines).strip())


def sanitize_pdf_text(raw_text: Any, fallback: str = "") -> str:
    """
    Sanitize `question`, `options`, `explanation`, `subject`, or `topic` before PDF rendering:
      - Normalizes to Unicode NFC
      - Removes control characters and stray legacy font symbols
      - Strips out any line or trailing segment containing garbled KrutiDev/legacy font junk
    """
    if raw_text is None:
        return _nfc(fallback)
    text = _nfc(str(raw_text)).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd]", "", text)
    text = _STRAY_JUNK_SYMBOLS_RE.sub("", text).strip()
    if not text:
        return _nfc(fallback)

    cleaned_lines: List[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if _is_garbled_segment(line):
            continue

        parts = re.split(r"(?<=[।\.])\s+", line)
        kept_parts: List[str] = []
        for part in parts:
            if _is_garbled_segment(part):
                break
            kept_parts.append(part.strip())

        rejoined = re.sub(r"\s{2,}", " ", " ".join(kept_parts)).strip()
        if rejoined and not _is_garbled_segment(rejoined):
            cleaned_lines.append(rejoined)

    result = _nfc("\n".join(cleaned_lines).strip())
    if not result:
        return _nfc(fallback)
    return result


def _sanitize_meta_field(raw_val: Any, fallback_label: str) -> str:
    """
    If `subject` or `topic` is garbled/short legacy junk (like "Ha", "Ka", "Ha db", "GgJ"),
    replace it cleanly with `"General Studies"` / `"Practice Set"`.
    """
    val = _nfc(re.sub(r"\s+", " ", str(raw_val or "")).strip())
    if not val:
        return fallback_label
    if val.lower() in _GARBLED_META_EXACT:
        return fallback_label
    if _is_garbled_segment(val):
        return fallback_label
    if re.fullmatch(r"[A-Za-z]{1,2}(?:\s+[A-Za-z]{1,3})?", val):
        return fallback_label
    meaningful = re.findall(r"[A-Za-z\u0900-\u097F]", val)
    if len(meaningful) < 3:
        return fallback_label
    return val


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
    """Normalize both legacy (`*_hex`) and unified (`*_color`, `wm_opacity`) schema keys."""
    p = dict(preset or {})
    p["layout_mode"] = _normalize_layout_code(p.get("layout_mode", "type_2"))

    p["header_color"] = p.get("header_color") or p.get("header_hex") or "#1E3A8A"
    p["title_color"] = p.get("title_color") or p.get("title_hex") or "#0F172A"
    p["footer_color"] = p.get("footer_color") or p.get("footer_hex") or "#475569"
    p["wm_color"] = p.get("wm_color") or p.get("watermark_hex") or "#64748B"
    p["highlight_color"] = p.get("highlight_color") or p.get("highlight_hex") or "#16A34A"

    p["header_hex"] = p["header_color"]
    p["title_hex"] = p["title_color"]
    p["footer_hex"] = p["footer_color"]
    p["watermark_hex"] = p["wm_color"]
    p["highlight_hex"] = p["highlight_color"]

    raw_op = p.get("wm_opacity", p.get("watermark_opacity", 0.16))
    try:
        op = float(raw_op)
        if op > 1.0:
            op = op / 100.0
        op = max(0.12, min(0.40, op))
    except (ValueError, TypeError):
        op = 0.16
    p["wm_opacity"] = op
    p["watermark_opacity"] = op
    return p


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


def _lighten_rgb(rgb: Tuple[int, int, int], factor: float = 0.87) -> Tuple[int, int, int]:
    r, g, b = rgb
    return (
        int(r + (255 - r) * factor),
        int(g + (255 - g) * factor),
        int(b + (255 - b) * factor),
    )


def _rgb_to_hex(rgb: Tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"


def _get_logo_aspect_dimensions(logo_path: str, target_width_mm: float = 82.0) -> Tuple[float, float]:
    """Compute proportional (width_mm, height_mm) for the centered logo watermark (~235px wide)."""
    try:
        with Image.open(logo_path) as img:
            w_px, h_px = img.size
            if w_px > 0 and h_px > 0:
                aspect = h_px / float(w_px)
                calc_h = target_width_mm * aspect
                if calc_h > 95.0:
                    calc_h = 95.0
                    target_width_mm = calc_h / aspect
                return target_width_mm, calc_h
    except Exception:
        pass
    return target_width_mm, target_width_mm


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

    quiz_title = sanitize_pdf_text(quiz_data.get("title", "Live Quiz Scorecard"), "Live Quiz Scorecard")[:52]
    total_qs = quiz_data.get("total_questions", 0)
    subject = _sanitize_meta_field(quiz_data.get("subject"), "General Studies")
    topic = _sanitize_meta_field(quiz_data.get("topic"), "Practice Set")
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
        name = sanitize_pdf_text(row.get("user_name", "Participant"), "Participant")[:26]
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

    winner_name = sanitize_pdf_text(winner.get("user_name", "Top Performer"), "Top Performer")[:34]
    _center(355, winner_name, _pick_pil_font_for_text(winner_name, f_name_en, f_name_hi), (15, 23, 42))
    draw.line([(320, 445), (width - 320, 445)], fill=pal["outer"], width=4)

    _center(480, "for outstanding performance in", f_body, (71, 85, 105))
    quiz_title = sanitize_pdf_text(quiz_data.get("title", "Competitive Quiz Challenge"), "Competitive Quiz Challenge")[:54]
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
# 3A. WeasyPrint HTML-to-PDF Engine (HarfBuzz/Pango Native Devanagari Shaping)
# -----------------------------------------------------------------------------
def _logo_to_data_uri(logo_path: str) -> str:
    """Convert local logo file into base64 data URI for WeasyPrint offline rendering."""
    if not logo_path or not os.path.exists(logo_path):
        return ""
    try:
        ext = os.path.splitext(logo_path)[1].lower().lstrip(".")
        mime = "image/jpeg" if ext in ("jpg", "jpeg") else "image/png"
        with open(logo_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception:
        return ""


def _build_weasyprint_pdf_bytes_sync(
    quiz_doc: Dict[str, Any],
    questions: List[Dict[str, Any]],
    preset: Dict[str, Any],
) -> bytes:
    """
    Render Explanation Notes PDF via WeasyPrint with Unicode NFC normalization,
    explicit `"Noto Sans Devanagari", "DejaVu Sans", sans-serif` font stacks,
    boxed centered header, bold footer, center logo & diagonal watermarks,
    and all 3 layout types (`type_1`, `type_2`, `type_3`).
    """
    if not WEASYPRINT_AVAILABLE or weasyprint is None:
        raise RuntimeError("WeasyPrint is not available in this runtime environment.")

    hydrated = _hydrate_branding_defaults(preset)
    layout_type = hydrated["layout_mode"]

    header_color = hydrated["header_color"]
    title_color = hydrated["title_color"]
    footer_color = hydrated["footer_color"]
    wm_color = hydrated["wm_color"]
    highlight_color = hydrated["highlight_color"]
    wm_opacity = float(hydrated["wm_opacity"])

    soft_header_bg = _rgb_to_hex(_lighten_rgb(hex_to_rgb(header_color, (30, 58, 138)), 0.90))
    soft_title_bg = _rgb_to_hex(_lighten_rgb(hex_to_rgb(title_color, (15, 23, 42)), 0.93))
    soft_highlight_bg = _rgb_to_hex(_lighten_rgb(hex_to_rgb(highlight_color, (22, 163, 74)), 0.88))

    raw_quiz_title = sanitize_pdf_text(quiz_doc.get("title", "Practice Quiz"), "Practice Quiz")
    header_text = sanitize_pdf_text(hydrated.get("header_text", ""), "") or raw_quiz_title
    title_text = sanitize_pdf_text(hydrated.get("title_text") or raw_quiz_title, raw_quiz_title)

    clean_subj = _sanitize_meta_field(quiz_doc.get("subject"), "General Studies")
    clean_topic = _sanitize_meta_field(quiz_doc.get("topic"), "Practice Set")
    default_sub = f"Subject: {clean_subj}  |  Topic: {clean_topic}  |  Quiz ID: {quiz_doc.get('quiz_id', '')}"
    subtitle_text = sanitize_pdf_text(hydrated.get("subtitle_text"), default_sub)

    date_str = datetime.now(IST).strftime("%d %b %Y")
    custom_footer = sanitize_pdf_text(hydrated.get("footer_text", ""), "")
    left_footer = custom_footer[:72] if custom_footer else f"Generated on {date_str}"

    logo_path = str(hydrated.get("logo_path", "") or "").strip()
    logo_uri = _logo_to_data_uri(logo_path)
    wm_enabled = bool(hydrated.get("watermark_enabled"))
    wm_text = sanitize_pdf_text(hydrated.get("watermark_text", ""), "")[:48]

    font_face_css = ""
    if os.path.exists(FONT_DEVANAGARI_PATH):
        font_face_css += f"""
        @font-face {{
          font-family: 'Noto Sans Devanagari';
          src: url('file://{os.path.abspath(FONT_DEVANAGARI_PATH)}');
          font-weight: 400;
        }}
        """
    if os.path.exists(FONT_DEVANAGARI_BOLD_PATH):
        font_face_css += f"""
        @font-face {{
          font-family: 'Noto Sans Devanagari';
          src: url('file://{os.path.abspath(FONT_DEVANAGARI_BOLD_PATH)}');
          font-weight: 700;
        }}
        """
    if os.path.exists(FONT_LATIN_PATH):
        font_face_css += f"""
        @font-face {{
          font-family: 'Noto Sans';
          src: url('file://{os.path.abspath(FONT_LATIN_PATH)}');
          font-weight: 400;
        }}
        """

    # Fixed running page background watermarks (Logo + Diagonal Text)
    wm_html_parts: List[str] = []
    if logo_uri:
        logo_op = max(0.12, min(0.18, wm_opacity))
        top_offset = "36%" if (wm_enabled and wm_text) else "44%"
        wm_html_parts.append(
            f'<img src="{logo_uri}" style="position:fixed;left:50%;top:{top_offset};'
            f'transform:translate(-50%,-50%);width:240px;opacity:{logo_op:.2f};z-index:-2;" />'
        )
    if wm_enabled and wm_text:
        txt_op = max(0.15, min(0.24, wm_opacity + 0.04))
        top_txt = "56%" if logo_uri else "50%"
        wm_html_parts.append(
            f'<div style="position:fixed;left:50%;top:{top_txt};'
            f'transform:translate(-50%,-50%) rotate(-42deg);font-size:48pt;font-weight:700;'
            f'color:{wm_color};opacity:{txt_op:.2f};white-space:nowrap;z-index:-1;">'
            f'{html.escape(_nfc(wm_text))}</div>'
        )
    watermark_layer_html = "\n".join(wm_html_parts)

    logo_badge_html = (
        f'<img src="{logo_uri}" style="height:36px;width:36px;object-fit:contain;border-radius:6px;margin-right:10px;vertical-align:middle;" />'
        if logo_uri
        else ""
    )

    opt_letters = ["A", "B", "C", "D"]
    question_blocks_html: List[str] = []
    answer_key_blocks_html: List[str] = []

    for idx, q in enumerate(questions, start=1):
        q_text = sanitize_pdf_text(q.get("question", ""), "")
        if not q_text:
            continue
        options = [sanitize_pdf_text(o, "") for o in list(q.get("options", []))[:4]]
        if len(options) < 4 or any(not o for o in options):
            continue
        c_idx = int(q.get("correct_index", 0))
        if c_idx < 0 or c_idx >= len(options):
            c_idx = 0
        clean_exp = sanitize_explanation(q.get("explanation", ""))

        q_esc = html.escape(_nfc(q_text))
        opts_html_list: List[str] = []

        for o_i, opt_text in enumerate(options):
            opt_esc = html.escape(_nfc(opt_text))
            if layout_type in ("type_1", "type_2") and o_i == c_idx:
                opts_html_list.append(
                    f'<div class="opt opt-correct">✓ ({opt_letters[o_i]}) {opt_esc}</div>'
                )
            else:
                opts_html_list.append(
                    f'<div class="opt">({opt_letters[o_i]}) {opt_esc}</div>'
                )

        exp_html = ""
        if layout_type == "type_2" and clean_exp:
            exp_html = (
                f'<div class="exp-box"><strong>💡 व्याख्या / Explanation:</strong> '
                f'{html.escape(_nfc(clean_exp))}</div>'
            )

        question_blocks_html.append(
            f'<div class="q-block">'
            f'<div class="q-stem">Q{idx}. {q_esc}</div>'
            f'{"".join(opts_html_list)}'
            f'{exp_html}'
            f'</div>'
        )

        if layout_type == "type_3":
            ans_esc = html.escape(_nfc(options[c_idx]))
            part2_exp = (
                f'<div class="exp-box"><strong>💡 व्याख्या / Explanation:</strong> '
                f'{html.escape(_nfc(clean_exp))}</div>'
                if clean_exp
                else ""
            )
            answer_key_blocks_html.append(
                f'<div class="q-block">'
                f'<div class="opt opt-correct">Q{idx}. Correct Answer: ({opt_letters[c_idx]}) {ans_esc}</div>'
                f'{part2_exp}'
                f'</div>'
            )

    part2_section_html = ""
    if layout_type == "type_3" and answer_key_blocks_html:
        part2_section_html = (
            '<div style="page-break-before: always;"></div>'
            f'<div class="part2-banner">PART 2 — ANSWER KEY &amp; DETAILED EXPLANATIONS</div>'
            f'{"".join(answer_key_blocks_html)}'
        )

    safe_header_css_str = _nfc(header_text).replace('"', '\\"')
    safe_footer_css_str = _nfc(left_footer).replace('"', '\\"')

    full_html = f"""<!DOCTYPE html>
<html lang="hi">
<head>
  <meta charset="UTF-8" />
  <style>
    {font_face_css}
    @page {{
      size: A4 portrait;
      margin: 26mm 13mm 20mm 13mm;
      @top-center {{
        content: "{safe_header_css_str}";
        font-family: "Noto Sans Devanagari", "Noto Sans", "DejaVu Sans", sans-serif;
        font-size: 15pt;
        font-weight: 700;
        color: {header_color};
        background-color: {soft_header_bg};
        border: 1.5px solid {header_color};
        border-top: 4px solid {header_color};
        border-radius: 6px;
        padding: 5px 14px;
        width: 100%;
        text-align: center;
      }}
      @bottom-left {{
        content: "{safe_footer_css_str}";
        font-family: "Noto Sans Devanagari", "Noto Sans", "DejaVu Sans", sans-serif;
        font-size: 11pt;
        font-weight: 700;
        color: {footer_color};
        border-top: 1px solid {footer_color};
        padding-top: 4px;
      }}
      @bottom-right {{
        content: "Page " counter(page) " of " counter(pages);
        font-family: "Noto Sans Devanagari", "Noto Sans", "DejaVu Sans", sans-serif;
        font-size: 11pt;
        font-weight: 700;
        color: {footer_color};
        border-top: 1px solid {footer_color};
        padding-top: 4px;
      }}
    }}
    body {{
      font-family: "Noto Sans Devanagari", "Noto Sans", "DejaVu Sans", sans-serif;
      font-size: 10.5pt;
      line-height: 1.58;
      color: #0f172a;
      margin: 0;
      padding: 0;
    }}
    .title-card {{
      background: {soft_title_bg};
      border: 1px solid {title_color};
      border-radius: 7px;
      padding: 9px 12px;
      text-align: center;
      margin-bottom: 14px;
    }}
    .title-main {{
      font-size: 13.5pt;
      font-weight: 700;
      color: {title_color};
      margin-bottom: 3px;
    }}
    .title-sub {{
      font-size: 9.8pt;
      color: #475569;
    }}
    .q-block {{
      margin-bottom: 12px;
      page-break-inside: avoid;
    }}
    .q-stem {{
      font-weight: 700;
      font-size: 10.8pt;
      line-height: 1.58;
      margin-bottom: 5px;
      white-space: pre-line;
    }}
    .opt {{
      margin-left: 12px;
      padding: 3px 8px;
      font-size: 10.2pt;
      line-height: 1.5;
      color: #334155;
    }}
    .opt-correct {{
      background: {soft_highlight_bg};
      border: 1px solid {highlight_color};
      color: {highlight_color};
      font-weight: 700;
      border-radius: 5px;
      margin-top: 2px;
      margin-bottom: 2px;
    }}
    .exp-box {{
      margin-left: 12px;
      margin-top: 5px;
      padding: 6px 10px;
      background: #f8fafc;
      border-left: 3px solid {highlight_color};
      font-size: 9.8pt;
      line-height: 1.56;
      color: #334155;
      white-space: pre-line;
    }}
    .part2-banner {{
      background: {title_color};
      color: #ffffff;
      font-weight: 700;
      font-size: 12pt;
      padding: 7px 12px;
      border-radius: 5px;
      margin-bottom: 12px;
    }}
  </style>
</head>
<body>
  {watermark_layer_html}
  <div class="title-card">
    <div class="title-main">{logo_badge_html}{html.escape(_nfc(title_text))}</div>
    <div class="title-sub">{html.escape(_nfc(subtitle_text))}</div>
  </div>
  {"".join(question_blocks_html)}
  {part2_section_html}
</body>
</html>"""

    pdf_bytes = weasyprint.HTML(string=full_html).write_pdf()
    gc.collect()
    return bytes(pdf_bytes)


# -----------------------------------------------------------------------------
# 3B. FPDF Fallback Printable PDF Builder (`fpdf2` + `uharfbuzz`)
# -----------------------------------------------------------------------------
class CustomQuizPDF(FPDF):
    def __init__(self, preset: Dict[str, Any], quiz_meta: Dict[str, Any]) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.preset = _hydrate_branding_defaults(preset)
        self.quiz_meta = quiz_meta

        self.header_rgb = hex_to_rgb(self.preset["header_color"], (30, 58, 138))
        self.title_rgb = hex_to_rgb(self.preset["title_color"], (15, 23, 42))
        self.footer_rgb = hex_to_rgb(self.preset["footer_color"], (71, 85, 105))
        self.wm_rgb = hex_to_rgb(self.preset["wm_color"], (100, 116, 139))
        self.highlight_rgb = hex_to_rgb(self.preset["highlight_color"], (22, 163, 74))
        self.wm_opacity = float(self.preset["wm_opacity"])

        self.set_auto_page_break(auto=True, margin=20)

        if os.path.exists(FONT_DEVANAGARI_PATH):
            self.add_font("NotoDeva", style="", fname=FONT_DEVANAGARI_PATH)
            bold_deva = (
                FONT_DEVANAGARI_BOLD_PATH
                if os.path.exists(FONT_DEVANAGARI_BOLD_PATH)
                else FONT_DEVANAGARI_PATH
            )
            self.add_font("NotoDeva", style="B", fname=bold_deva)
            try:
                self.set_text_shaping(True)
            except Exception:
                pass

        if os.path.exists(FONT_LATIN_PATH):
            self.add_font("NotoSans", style="", fname=FONT_LATIN_PATH)
            bold_latin = (
                FONT_LATIN_BOLD_PATH
                if os.path.exists(FONT_LATIN_BOLD_PATH)
                else FONT_LATIN_PATH
            )
            self.add_font("NotoSans", style="B", fname=bold_latin)

        if os.path.exists(FONT_EMOJI_PATH):
            self.add_font("NotoEmoji", style="", fname=FONT_EMOJI_PATH)

        try:
            self.set_text_shaping(True)
        except Exception:
            pass

        fallbacks = [
            f for f, k in [("NotoSans", "notosans"), ("NotoEmoji", "notoemoji")] if k in self.fonts
        ]
        if fallbacks:
            self.set_fallback_fonts(fallbacks)
        self.primary_font = "NotoDeva" if "notodeva" in self.fonts else "NotoSans"

    def _render_center_watermarks(self) -> None:
        logo_path = str(self.preset.get("logo_path", "") or "").strip()
        has_logo = bool(logo_path and os.path.exists(logo_path))

        wm_enabled = bool(self.preset.get("watermark_enabled"))
        wm_text = sanitize_pdf_text(self.preset.get("watermark_text", ""), "")[:48]
        has_text_wm = bool(wm_enabled and wm_text)

        if not has_logo and not has_text_wm:
            return

        page_center_x = 105.0
        page_center_y = 152.0

        if has_logo:
            logo_opacity = max(0.12, min(0.18, self.wm_opacity))
            wm_w, wm_h = _get_logo_aspect_dimensions(logo_path, target_width_mm=82.0)
            logo_x = page_center_x - (wm_w / 2.0)
            logo_y = (page_center_y - (wm_h / 2.0) - 18.0) if has_text_wm else (page_center_y - (wm_h / 2.0))
            try:
                with self.local_context(fill_opacity=logo_opacity, stroke_opacity=logo_opacity):
                    self.image(logo_path, x=logo_x, y=logo_y, w=wm_w, h=wm_h)
            except Exception as logo_err:
                logger.warning("Could not render center logo watermark: %s", logo_err)

        if has_text_wm:
            text_opacity = max(0.15, min(0.24, self.wm_opacity + 0.04))
            self.set_font(self.primary_font, style="B", size=54)
            self.set_text_color(*self.wm_rgb)
            txt_width = self.get_string_width(wm_text)
            text_y_anchor = page_center_y + 24.0 if has_logo else page_center_y + 8.0
            with self.local_context(fill_opacity=text_opacity):
                with self.rotation(angle=45, x=page_center_x, y=text_y_anchor):
                    self.text(x=page_center_x - (txt_width / 2.0), y=text_y_anchor, text=wm_text)

    def header(self) -> None:
        self._render_center_watermarks()

        hr, hg, hb = self.header_rgb
        tr, tg, tb = self.title_rgb
        header_text = sanitize_pdf_text(self.preset.get("header_text", ""), "")
        logo_path = str(self.preset.get("logo_path", "") or "").strip()
        has_logo = bool(logo_path and os.path.exists(logo_path))

        banner_x = 12.0
        banner_w = 186.0
        banner_top = 8.0

        raw_fallback_title = sanitize_pdf_text(
            self.quiz_meta.get("title", "Smart Quiz & Study Notes"), "Smart Quiz & Study Notes"
        )
        display_header = header_text or raw_fallback_title
        soft_header_fill = _lighten_rgb(self.header_rgb, 0.90)

        self.set_font(self.primary_font, style="B", size=19)
        line_h = 8.5
        text_inner_w = banner_w - 28.0 if has_logo else banner_w - 10.0
        est_lines = max(
            1,
            len(self.multi_cell(w=text_inner_w, h=line_h, text=display_header, dry_run=True, output="LINES")),
        )
        box_h = max(16.0, (est_lines * line_h) + 6.0)

        self.set_fill_color(*soft_header_fill)
        self.set_draw_color(hr, hg, hb)
        self.set_line_width(0.65)
        self.rect(x=banner_x, y=banner_top, w=banner_w, h=box_h, style="DF", round_corners=True, corner_radius=3.5)

        self.set_fill_color(hr, hg, hb)
        self.rect(x=banner_x, y=banner_top, w=banner_w, h=1.8, style="F")

        if has_logo:
            try:
                badge_size = min(13.0, box_h - 4.0)
                self.image(
                    logo_path,
                    x=banner_x + 3.5,
                    y=banner_top + ((box_h - badge_size) / 2.0),
                    w=badge_size,
                    h=badge_size,
                )
            except Exception:
                pass

        text_y = banner_top + ((box_h - (est_lines * line_h)) / 2.0) + 0.5
        self.set_xy(banner_x, text_y)
        self.set_font(self.primary_font, style="B", size=19)
        self.set_text_color(hr, hg, hb)
        self.multi_cell(w=banner_w, h=line_h, text=display_header, align="C")

        cursor_y = banner_top + box_h + 3.0

        if self.page_no() == 1:
            title_text = sanitize_pdf_text(
                self.preset.get("title_text") or self.quiz_meta.get("title") or "Practice Question Paper",
                "Practice Question Paper",
            )
            clean_subj = _sanitize_meta_field(self.quiz_meta.get("subject"), "General Studies")
            clean_topic = _sanitize_meta_field(self.quiz_meta.get("topic"), "Practice Set")
            default_sub = (
                f"Subject: {clean_subj}  |  Topic: {clean_topic}  |  Quiz ID: {self.quiz_meta.get('quiz_id', '')}"
            )
            subtitle_text = sanitize_pdf_text(self.preset.get("subtitle_text"), default_sub)

            soft_title_bg = _lighten_rgb(self.title_rgb, 0.93)
            self.set_fill_color(*soft_title_bg)
            self.set_draw_color(tr, tg, tb)
            self.set_line_width(0.4)

            self.set_xy(banner_x, cursor_y)
            self.set_font(self.primary_font, style="B", size=13.5)
            self.set_text_color(tr, tg, tb)
            self.multi_cell(w=banner_w, h=7.5, text=title_text, border="LTR", align="C", fill=True)

            self.set_x(banner_x)
            self.set_font(self.primary_font, style="", size=10)
            self.set_text_color(71, 85, 105)
            self.multi_cell(w=banner_w, h=6.0, text=subtitle_text, border="LBR", align="C", fill=True)
            self.ln(4)
        else:
            self.set_y(cursor_y + 1.5)

    def footer(self) -> None:
        fr, fg, fb = self.footer_rgb
        self.set_y(-15.5)
        self.set_draw_color(fr, fg, fb)
        self.set_line_width(0.45)
        self.line(12.0, self.get_y(), 198.0, self.get_y())
        self.ln(1.5)

        self.set_font(self.primary_font, style="B", size=11.5)
        self.set_text_color(fr, fg, fb)

        date_str = datetime.now(IST).strftime("%d %b %Y")
        custom_footer = sanitize_pdf_text(self.preset.get("footer_text", ""), "")
        left_footer = custom_footer[:68] if custom_footer else f"Generated on {date_str}"

        self.set_x(12.0)
        self.cell(w=134.0, h=7.0, text=left_footer, align="L")
        self.cell(w=52.0, h=7.0, text=f"Page {self.page_no()} of {{nb}}", align="R")


def _build_fpdf_bytes_sync(
    quiz_doc: Dict[str, Any],
    questions: List[Dict[str, Any]],
    preset: Dict[str, Any],
) -> bytes:
    hydrated = _hydrate_branding_defaults(preset)
    sanitized_meta = dict(quiz_doc)
    sanitized_meta["title"] = sanitize_pdf_text(quiz_doc.get("title", "Practice Quiz"), "Practice Quiz")
    sanitized_meta["subject"] = _sanitize_meta_field(quiz_doc.get("subject"), "General Studies")
    sanitized_meta["topic"] = _sanitize_meta_field(quiz_doc.get("topic"), "Practice Set")

    pdf = CustomQuizPDF(preset=hydrated, quiz_meta=sanitized_meta)
    try:
        pdf.set_text_shaping(True)
    except Exception:
        pass

    pdf.alias_nb_pages()
    pdf.add_page()

    layout_type = hydrated["layout_mode"]
    r, g, b = hex_to_rgb(hydrated["highlight_color"], (22, 163, 74))
    tr, tg, tb = hex_to_rgb(hydrated["title_color"], (15, 23, 42))
    soft_highlight = _lighten_rgb((r, g, b), 0.87)
    opt_letters = ["A", "B", "C", "D"]

    for idx, q in enumerate(questions, start=1):
        q_text = sanitize_pdf_text(q.get("question", ""), "")
        if not q_text:
            continue
        options = [sanitize_pdf_text(o, "") for o in list(q.get("options", []))[:4]]
        if len(options) < 4 or any(not o for o in options):
            continue
        c_idx = int(q.get("correct_index", 0))
        if c_idx < 0 or c_idx >= len(options):
            c_idx = 0
        clean_exp = sanitize_explanation(q.get("explanation", ""))

        if pdf.get_y() > 240:
            pdf.add_page()

        pdf.set_x(12.0)
        pdf.set_font(pdf.primary_font, style="B", size=11)
        pdf.set_text_color(15, 23, 42)
        pdf.multi_cell(w=186.0, h=6.3, text=f"Q{idx}. {q_text}")
        pdf.ln(1.2)

        if layout_type == "type_1":
            for o_i, opt_text in enumerate(options):
                pdf.set_x(16.0)
                if o_i == c_idx:
                    pdf.set_font(pdf.primary_font, style="B", size=10.3)
                    pdf.set_fill_color(*soft_highlight)
                    pdf.set_draw_color(r, g, b)
                    pdf.set_text_color(r, g, b)
                    pdf.multi_cell(w=182.0, h=6.4, text=f"✓ ({opt_letters[o_i]}) {opt_text}", border=1, fill=True)
                else:
                    pdf.set_font(pdf.primary_font, style="", size=10.2)
                    pdf.set_text_color(51, 65, 85)
                    pdf.multi_cell(w=182.0, h=6.0, text=f"   ({opt_letters[o_i]}) {opt_text}")
            pdf.ln(3.2)

        elif layout_type == "type_3":
            for o_i, opt_text in enumerate(options):
                pdf.set_x(16.0)
                pdf.set_font(pdf.primary_font, style="", size=10.2)
                pdf.set_text_color(51, 65, 85)
                pdf.multi_cell(w=182.0, h=6.0, text=f"({opt_letters[o_i]}) {opt_text}")
            pdf.ln(3.2)

        else:
            for o_i, opt_text in enumerate(options):
                pdf.set_x(16.0)
                if o_i == c_idx:
                    pdf.set_font(pdf.primary_font, style="B", size=10.3)
                    pdf.set_fill_color(*soft_highlight)
                    pdf.set_draw_color(r, g, b)
                    pdf.set_text_color(r, g, b)
                    pdf.multi_cell(w=182.0, h=6.4, text=f"✓ ({opt_letters[o_i]}) {opt_text}", border=1, fill=True)
                else:
                    pdf.set_font(pdf.primary_font, style="", size=10.2)
                    pdf.set_text_color(51, 65, 85)
                    pdf.multi_cell(w=182.0, h=6.0, text=f"   ({opt_letters[o_i]}) {opt_text}")

            if clean_exp:
                try:
                    pdf.set_text_shaping(True)
                except Exception:
                    pass
                pdf.ln(1.2)
                pdf.set_x(16.0)
                pdf.set_font(pdf.primary_font, style="", size=9.6)
                pdf.set_text_color(51, 65, 85)
                pdf.multi_cell(w=182.0, h=5.6, text=f"💡 व्याख्या / Explanation: {clean_exp}")
            pdf.ln(3.8)

    if layout_type == "type_3":
        pdf.add_page()
        pdf.set_x(12.0)
        pdf.set_fill_color(tr, tg, tb)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font(pdf.primary_font, style="B", size=12.5)
        pdf.cell(w=186.0, h=9.0, text="  PART 2 — ANSWER KEY & DETAILED EXPLANATIONS", fill=True, ln=True)
        pdf.ln(3)

        for idx, q in enumerate(questions, start=1):
            options = [sanitize_pdf_text(o, "") for o in list(q.get("options", []))[:4]]
            if len(options) < 4 or any(not o for o in options):
                continue
            c_idx = int(q.get("correct_index", 0))
            if c_idx < 0 or c_idx >= len(options):
                c_idx = 0
            clean_exp = sanitize_explanation(q.get("explanation", ""))

            if pdf.get_y() > 248:
                pdf.add_page()

            pdf.set_x(12.0)
            pdf.set_fill_color(*soft_highlight)
            pdf.set_draw_color(r, g, b)
            pdf.set_text_color(r, g, b)
            pdf.set_font(pdf.primary_font, style="B", size=10.2)
            pdf.multi_cell(
                w=186.0,
                h=6.2,
                text=f"Q{idx}. Correct Answer: ({opt_letters[c_idx]}) {options[c_idx]}",
                border=1,
                fill=True,
            )
            if clean_exp:
                try:
                    pdf.set_text_shaping(True)
                except Exception:
                    pass
                pdf.set_x(16.0)
                pdf.set_font(pdf.primary_font, style="", size=9.5)
                pdf.set_text_color(71, 85, 105)
                pdf.multi_cell(w=182.0, h=5.5, text=f"💡 व्याख्या / Explanation: {clean_exp}")
            pdf.ln(2.2)

    output_bytes = bytes(pdf.output())
    gc.collect()
    return output_bytes


def _build_pdf_bytes_sync(
    quiz_doc: Dict[str, Any],
    questions: List[Dict[str, Any]],
    preset: Dict[str, Any],
) -> bytes:
    """
    Crash-proof Explanation Notes PDF builder:
      1. Attempts WeasyPrint HTML-to-PDF rendering first when `WEASYPRINT_AVAILABLE` is True.
      2. If WeasyPrint is missing, fails system library loading, or raises any runtime/memory
         exception, logs the error cleanly and immediately falls back to `_build_fpdf_bytes_sync`.
    """
    if WEASYPRINT_AVAILABLE:
        try:
            return _build_weasyprint_pdf_bytes_sync(quiz_doc, questions, preset)
        except Exception as wp_err:
            logger.exception("WeasyPrint PDF rendering failed; falling back to FPDF: %s", wp_err)

    return _build_fpdf_bytes_sync(quiz_doc, questions, preset)


async def generate_custom_pdf(
    quiz_id: str,
    operator_id: int,
    override_preset: Optional[Dict[str, Any]] = None,
    user_wrong_only: bool = False,
    user_id: Optional[int] = None,
) -> Tuple[bytes, str, int]:
    await ensure_fonts()

    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        raise ValueError(f"Quiz '{quiz_id}' not found in database.")

    all_questions = quiz_doc.get("questions", [])
    if not all_questions:
        raise ValueError(f"Quiz '{quiz_id}' has no questions.")

    base_preset = _hydrate_branding_defaults(await db.get_pdf_preset(operator_id))
    if quiz_doc.get("pdf_branding"):
        base_preset.update(quiz_doc["pdf_branding"])
    if override_preset:
        base_preset.update(override_preset)
    base_preset = _hydrate_branding_defaults(base_preset)

    selected_questions = all_questions
    safe_title = re.sub(
        r"[^A-Za-z0-9\u0900-\u097F_-]",
        "_",
        sanitize_pdf_text(quiz_doc.get("title") or quiz_id, quiz_id),
    )[:40]
    filename_suffix = "Explanation_Notes"

    if user_wrong_only and user_id is not None:
        wrong_indices = await db.get_wrong_questions(user_id=user_id, quiz_id=quiz_id)
        if not wrong_indices:
            raise ValueError("इस क्विज़ में आपका कोई भी गलत या छूटा हुआ प्रश्न नहीं है! 🎉")
        selected_questions = [all_questions[i] for i in wrong_indices if 0 <= i < len(all_questions)]
        if not selected_questions:
            raise ValueError("No matching revision questions found.")
        base_preset = dict(base_preset)
        base_preset["title_text"] = (
            f"Personal Wrong-Only Revision — {sanitize_pdf_text(quiz_doc.get('title', quiz_id), quiz_id)}"
        )
        base_preset["layout_mode"] = "type_2"
        filename_suffix = f"Wrong_Only_Revision_{user_id}"

    pdf_bytes = await asyncio.to_thread(_build_pdf_bytes_sync, quiz_doc, selected_questions, base_preset)
    filename = f"{safe_title}_{filename_suffix}.pdf"
    return pdf_bytes, filename, len(selected_questions)


# -----------------------------------------------------------------------------
# 4. 3-Mode Interactive Offline HTML WebApp Generator (`CBT`, `Practice`, `Wrong-Only Retest`)
# -----------------------------------------------------------------------------
async def generate_interactive_html(
    quiz_id: str,
    operator_id: int,
    override_preset: Optional[Dict[str, Any]] = None,
) -> Tuple[bytes, str]:
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        raise ValueError(f"Quiz '{quiz_id}' not found.")

    preset = _hydrate_branding_defaults(await db.get_pdf_preset(operator_id))
    if quiz_doc.get("pdf_branding"):
        preset.update(quiz_doc["pdf_branding"])
    if override_preset:
        preset.update(override_preset)
    preset = _hydrate_branding_defaults(preset)

    header_hex = preset["header_color"]
    highlight_hex = preset["highlight_color"]
    footer_hex = preset["footer_color"]
    header_text = html.escape(
        sanitize_pdf_text(preset.get("header_text") or "Smart Quiz & CBT Studio", "Smart Quiz & CBT Studio")
    )
    raw_title = sanitize_pdf_text(preset.get("title_text") or quiz_doc.get("title") or quiz_id, quiz_id)
    title_text = html.escape(raw_title)
    subject = html.escape(_sanitize_meta_field(quiz_doc.get("subject"), "General Studies"))
    topic = html.escape(_sanitize_meta_field(quiz_doc.get("topic"), "Practice Set"))
    footer_text = html.escape(
        sanitize_pdf_text(
            preset.get("footer_text") or "Offline 3-Mode CBT & Practice App",
            "Offline 3-Mode CBT & Practice App",
        )
    )
    timer_per_q = int(quiz_doc.get("timer", 30))
    neg_mark = float(quiz_doc.get("negative_marking", 0.0))

    raw_questions = quiz_doc.get("questions", [])
    clean_q_payload: List[Dict[str, Any]] = []
    for idx, q in enumerate(raw_questions):
        opts = [sanitize_pdf_text(o, "") for o in list(q.get("options", []))[:4]]
        if len(opts) < 4 or any(not o for o in opts):
            continue
        c_idx = int(q.get("correct_index", 0))
        c_idx = c_idx if 0 <= c_idx < 4 else 0
        q_clean = sanitize_pdf_text(q.get("question", ""), "")
        if not q_clean:
            continue
        exp_clean = sanitize_explanation(q.get("explanation", "")) or "No explanation provided."
        clean_q_payload.append(
            {
                "id": idx,
                "q": q_clean,
                "opts": opts,
                "ans": c_idx,
                "exp": exp_clean,
            }
        )

    safe_json_questions = json.dumps(clean_q_payload, ensure_ascii=False).replace("</", "<\\/")
    storage_key = re.sub(r"[^A-Za-z0-9_-]", "_", f"quiz_offline_wrong_{quiz_id}")

    full_html = f"""<!DOCTYPE html>
<html lang="hi">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title_text} — Offline 3-Mode CBT &amp; Revision App</title>
  <style>
    :root {{
      --header-bg: {header_hex};
      --accent: {highlight_hex};
      --footer-bg: {footer_hex};
    }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: 'Noto Sans Devanagari', 'Segoe UI', system-ui, sans-serif;
      background: #f1f5f9; color: #0f172a; margin: 0; padding: 12px; padding-bottom: 64px;
    }}
    .wrap {{ max-width: 960px; margin: 0 auto; }}
    .banner {{
      background: var(--header-bg); color: #fff; padding: 18px 20px;
      border-radius: 14px; margin-bottom: 12px; box-shadow: 0 4px 14px rgba(0,0,0,0.12);
    }}
    .banner .inst {{ font-size: 12px; opacity: 0.9; font-weight: 700; text-transform: uppercase; }}
    .banner h1 {{ margin: 5px 0; font-size: 20px; }}
    .banner .meta {{ font-size: 12.5px; opacity: 0.92; }}

    .mode-bar {{
      display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 14px;
    }}
    .mode-btn {{
      padding: 11px 8px; border: 2px solid #cbd5e1; border-radius: 12px; background: #fff;
      font-weight: 800; font-size: 13px; cursor: pointer; color: #1e293b; transition: 0.15s;
    }}
    .mode-btn.active {{
      background: #0f172a; color: #facc15; border-color: #0f172a;
      box-shadow: 0 3px 10px rgba(15, 23, 42, 0.2);
    }}
    .badge-wrong {{
      display: inline-block; background: #dc2626; color: #fff; border-radius: 999px;
      padding: 1px 7px; font-size: 11px; margin-left: 4px;
    }}

    .cbt-grid {{ display: grid; grid-template-columns: 1fr 270px; gap: 14px; }}
    @media (max-width: 760px) {{ .cbt-grid {{ grid-template-columns: 1fr; }} }}
    .card {{
      background: #fff; border-radius: 14px; padding: 18px; border: 1px solid #e2e8f0;
      box-shadow: 0 1px 4px rgba(0,0,0,0.04); margin-bottom: 12px;
    }}
    .cbt-topbar {{
      display: flex; justify-content: space-between; align-items: center;
      background: #0f172a; color: #fff; padding: 10px 14px; border-radius: 10px; margin-bottom: 12px;
      font-weight: 700; font-size: 13px;
    }}
    .timer-pill {{ background: #dc2626; padding: 4px 10px; border-radius: 8px; font-family: monospace; font-size: 14px; }}
    .q-title {{ font-size: 12px; font-weight: 800; color: var(--header-bg); margin-bottom: 6px; }}
    .q-text {{ font-size: 16px; font-weight: 700; line-height: 1.55; margin-bottom: 14px; white-space: pre-line; }}
    .opt-list {{ display: flex; flex-direction: column; gap: 8px; }}
    .opt-item {{
      text-align: left; padding: 11px 14px; border-radius: 10px; border: 1.5px solid #cbd5e1;
      background: #f8fafc; font-size: 14px; font-weight: 600; cursor: pointer; transition: 0.12s;
    }}
    .opt-item.selected {{ background: #dbeafe; border-color: #2563eb; color: #1e3a8a; }}
    .opt-item.correct {{ background: #dcfce7; border-color: #16a34a; color: #14532d; }}
    .opt-item.wrong {{ background: #fee2e2; border-color: #dc2626; color: #7f1d1d; }}

    .cbt-controls {{
      display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; justify-content: space-between;
    }}
    .btn {{
      padding: 9px 13px; border: none; border-radius: 9px; font-weight: 700; font-size: 12.5px;
      cursor: pointer; background: #334155; color: #fff;
    }}
    .btn-primary {{ background: #2563eb; }}
    .btn-warn {{ background: #d97706; }}
    .btn-danger {{ background: #dc2626; }}
    .btn-success {{ background: #16a34a; }}

    .palette-grid {{
      display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; margin-top: 10px;
    }}
    .pal-btn {{
      padding: 8px 0; border-radius: 8px; border: 1px solid #cbd5e1; font-weight: 800;
      font-size: 12px; cursor: pointer; background: #f1f5f9; color: #334155;
    }}
    .pal-btn.answered {{ background: #16a34a; color: #fff; border-color: #15803d; }}
    .pal-btn.review {{ background: #7c3aed; color: #fff; border-color: #6d28d9; }}
    .pal-btn.current {{ outline: 2.5px solid #0f172a; }}
    .legend {{ font-size: 11px; color: #475569; margin-top: 10px; line-height: 1.6; }}

    .exp-box {{
      display: none; margin-top: 12px; padding: 12px; border-radius: 10px;
      background: #eff6ff; border-left: 4px solid var(--accent); font-size: 14px;
    }}
    .exp-box.show {{ display: block; }}
    .exp-ans {{ font-weight: 800; color: #15803d; margin-bottom: 4px; }}
    .exp-body {{ color: #1e293b; line-height: 1.5; white-space: pre-line; }}

    .score-summary {{
      background: #0f172a; color: #fff; padding: 18px; border-radius: 14px; margin-bottom: 14px;
    }}
    .score-grid {{
      display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-top: 12px;
    }}
    @media (max-width: 600px) {{ .score-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
    .stat-box {{
      background: #1e293b; padding: 10px; border-radius: 10px; text-align: center;
    }}
    .stat-val {{ font-size: 18px; font-weight: 800; color: #facc15; }}
    .stat-lbl {{ font-size: 11px; color: #cbd5e1; }}

    .footer {{
      text-align: center; font-size: 12px; color: var(--footer-bg); margin-top: 24px; font-weight: 600;
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="banner">
      <div class="inst">{header_text}</div>
      <h1>{title_text}</h1>
      <div class="meta">Subject: {subject} | Topic: {topic} | Total Questions: {len(clean_q_payload)} | Neg: -{neg_mark}</div>
    </div>

    <div class="mode-bar">
      <button type="button" class="mode-btn active" id="tabCbt" onclick="switchMode('cbt')">🖥️ Mode 1: CBT Exam</button>
      <button type="button" class="mode-btn" id="tabPractice" onclick="switchMode('practice')">📖 Mode 2: Practice</button>
      <button type="button" class="mode-btn" id="tabWrong" onclick="switchMode('wrong')">🔄 Mode 3: Wrong-Only <span class="badge-wrong" id="wrongBadge">0</span></button>
    </div>

    <div id="appRoot"></div>

    <div class="footer">{footer_text}</div>
  </div>

  <script>
    const ALL_QUESTIONS = {safe_json_questions};
    const TIMER_PER_Q = {timer_per_q};
    const NEG_MARK = {neg_mark};
    const STORAGE_KEY = "{storage_key}";
    const LETTERS = ["A", "B", "C", "D"];

    let currentMode = "cbt";
    let cbtTimerInterval = null;
    let cbtSecondsLeft = ALL_QUESTIONS.length * TIMER_PER_Q;
    let cbtIdx = 0;
    let cbtAnswers = {{}};
    let cbtReview = {{}};
    let cbtSubmitted = false;

    function getWrongIds() {{
      try {{
        const raw = localStorage.getItem(STORAGE_KEY);
        const arr = raw ? JSON.parse(raw) : [];
        return Array.isArray(arr) ? arr : [];
      }} catch (e) {{
        return [];
      }}
    }}

    function saveWrongIds(idsSet) {{
      try {{
        localStorage.setItem(STORAGE_KEY, JSON.stringify(Array.from(idsSet)));
      }} catch (e) {{}}
      updateWrongBadge();
    }}

    function recordWrong(qId) {{
      const s = new Set(getWrongIds());
      s.add(qId);
      saveWrongIds(s);
    }}

    function removeMastered(qId) {{
      const s = new Set(getWrongIds());
      if (s.delete(qId)) saveWrongIds(s);
    }}

    function updateWrongBadge() {{
      document.getElementById("wrongBadge").textContent = String(getWrongIds().length);
    }}

    function switchMode(mode) {{
      currentMode = mode;
      document.getElementById("tabCbt").classList.toggle("active", mode === "cbt");
      document.getElementById("tabPractice").classList.toggle("active", mode === "practice");
      document.getElementById("tabWrong").classList.toggle("active", mode === "wrong");

      if (cbtTimerInterval) {{
        clearInterval(cbtTimerInterval);
        cbtTimerInterval = null;
      }}

      if (mode === "cbt") {{
        renderCbtView();
        startCbtTimer();
      }} else if (mode === "practice") {{
        renderPracticeList(ALL_QUESTIONS, "Practice Mode — Instant Feedback & Explanations");
      }} else if (mode === "wrong") {{
        const wrongSet = new Set(getWrongIds());
        const weakQs = ALL_QUESTIONS.filter(q => wrongSet.has(q.id));
        renderWrongRetestView(weakQs);
      }}
    }}

    function startCbtTimer() {{
      if (cbtSubmitted) return;
      cbtTimerInterval = setInterval(() => {{
        if (cbtSubmitted) {{
          clearInterval(cbtTimerInterval);
          return;
        }}
        cbtSecondsLeft--;
        const el = document.getElementById("cbtTimerVal");
        if (el) el.textContent = formatTime(Math.max(0, cbtSecondsLeft));
        if (cbtSecondsLeft <= 0) {{
          clearInterval(cbtTimerInterval);
          submitCbtExam();
        }}
      }}, 1000);
    }}

    function formatTime(sec) {{
      const m = String(Math.floor(sec / 60)).padStart(2, "0");
      const s = String(sec % 60).padStart(2, "0");
      return `${{m}}:${{s}}`;
    }}

    function renderCbtView() {{
      const root = document.getElementById("appRoot");
      if (!ALL_QUESTIONS.length) {{
        root.innerHTML = `<div class="card">No questions available.</div>`;
        return;
      }}

      if (cbtSubmitted) {{
        renderCbtScorecard();
        return;
      }}

      const q = ALL_QUESTIONS[cbtIdx];
      const chosen = cbtAnswers[q.id];

      const optsHtml = q.opts.map((opt, idx) => `
        <button type="button" class="opt-item ${{chosen === idx ? 'selected' : ''}}"
          onclick="selectCbtOption(${{q.id}}, ${{idx}})">(${{LETTERS[idx]}}) ${{escapeHtml(opt)}}</button>
      `).join("");

      const palHtml = ALL_QUESTIONS.map((item, i) => {{
        let cls = "pal-btn";
        if (cbtReview[item.id]) cls += " review";
        else if (cbtAnswers[item.id] !== undefined) cls += " answered";
        if (i === cbtIdx) cls += " current";
        return `<button type="button" class="${{cls}}" onclick="jumpCbt(${{i}})">${{i + 1}}</button>`;
      }}).join("");

      root.innerHTML = `
        <div class="cbt-topbar">
          <div>📝 Question ${{cbtIdx + 1}} of ${{ALL_QUESTIONS.length}}</div>
          <div class="timer-pill">⏳ <span id="cbtTimerVal">${{formatTime(cbtSecondsLeft)}}</span></div>
        </div>
        <div class="cbt-grid">
          <div class="card">
            <div class="q-title">CBT EXAM MODE (Negative: -${{NEG_MARK}})</div>
            <div class="q-text">${{escapeHtml(q.q)}}</div>
            <div class="opt-list">${{optsHtml}}</div>
            <div class="cbt-controls">
              <div>
                <button type="button" class="btn" onclick="prevCbt()">⬅️ Prev</button>
                <button type="button" class="btn btn-primary" onclick="nextCbt()">Next ➡️</button>
              </div>
              <div>
                <button type="button" class="btn btn-warn" onclick="toggleReview(${{q.id}})">🔖 ${{cbtReview[q.id] ? 'Unmark' : 'Mark Review'}}</button>
                <button type="button" class="btn" onclick="clearCbtResponse(${{q.id}})">🧹 Clear</button>
                <button type="button" class="btn btn-success" onclick="submitCbtExam()">✅ Submit Test</button>
              </div>
            </div>
          </div>
          <div class="card">
            <div style="font-weight:800;font-size:13px;">Question Palette</div>
            <div class="palette-grid">${{palHtml}}</div>
            <div class="legend">
              🟩 Answered &nbsp; 🟪 Marked for Review &nbsp; ⬜ Not Answered
            </div>
          </div>
        </div>
      `;
    }}

    function selectCbtOption(qId, optIdx) {{ cbtAnswers[qId] = optIdx; renderCbtView(); }}
    function clearCbtResponse(qId) {{ delete cbtAnswers[qId]; renderCbtView(); }}
    function toggleReview(qId) {{ cbtReview[qId] = !cbtReview[qId]; renderCbtView(); }}
    function jumpCbt(i) {{ cbtIdx = i; renderCbtView(); }}
    function prevCbt() {{ if (cbtIdx > 0) {{ cbtIdx--; renderCbtView(); }} }}
    function nextCbt() {{ if (cbtIdx < ALL_QUESTIONS.length - 1) {{ cbtIdx++; renderCbtView(); }} }}

    function submitCbtExam() {{
      cbtSubmitted = true;
      if (cbtTimerInterval) clearInterval(cbtTimerInterval);

      const wrongSet = new Set(getWrongIds());
      ALL_QUESTIONS.forEach(q => {{
        const chosen = cbtAnswers[q.id];
        if (chosen === undefined || chosen !== q.ans) {{
          wrongSet.add(q.id);
        }} else {{
          wrongSet.delete(q.id);
        }}
      }});
      saveWrongIds(wrongSet);
      renderCbtScorecard();
    }}

    function renderCbtScorecard() {{
      let right = 0, wrong = 0, skipped = 0;
      ALL_QUESTIONS.forEach(q => {{
        const chosen = cbtAnswers[q.id];
        if (chosen === undefined) skipped++;
        else if (chosen === q.ans) right++;
        else wrong++;
      }});
      const score = Math.round((right - (wrong * NEG_MARK)) * 100) / 100;

      const reviewCards = ALL_QUESTIONS.map((q, idx) => {{
        const chosen = cbtAnswers[q.id];
        const statusTag = chosen === undefined ? "⏭️ Skipped" : (chosen === q.ans ? "✅ Correct" : "❌ Wrong");
        const optsHtml = q.opts.map((opt, oIdx) => {{
          let cls = "opt-item";
          if (oIdx === q.ans) cls += " correct";
          else if (chosen === oIdx && chosen !== q.ans) cls += " wrong";
          return `<div class="${{cls}}">(${{LETTERS[oIdx]}}) ${{escapeHtml(opt)}}</div>`;
        }}).join("");
        return `
          <div class="card">
            <div class="q-title">Q${{idx + 1}} • ${{statusTag}}</div>
            <div class="q-text">${{escapeHtml(q.q)}}</div>
            <div class="opt-list">${{optsHtml}}</div>
            <div class="exp-box show">
              <div class="exp-ans">✅ Correct: (${{LETTERS[q.ans]}}) ${{escapeHtml(q.opts[q.ans])}}</div>
              <div class="exp-body">💡 ${{escapeHtml(q.exp)}}</div>
            </div>
          </div>
        `;
      }}).join("");

      document.getElementById("appRoot").innerHTML = `
        <div class="score-summary">
          <div style="font-size:16px;font-weight:800;">🏆 CBT Exam Scorecard</div>
          <div class="score-grid">
            <div class="stat-box"><div class="stat-val">${{score}}</div><div class="stat-lbl">Final Score</div></div>
            <div class="stat-box"><div class="stat-val" style="color:#4ade80;">${{right}}</div><div class="stat-lbl">Correct</div></div>
            <div class="stat-box"><div class="stat-val" style="color:#f87171;">${{wrong}}</div><div class="stat-lbl">Wrong</div></div>
            <div class="stat-box"><div class="stat-val" style="color:#94a3b8;">${{skipped}}</div><div class="stat-lbl">Skipped</div></div>
          </div>
          <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap;">
            <button type="button" class="btn btn-primary" onclick="restartCbt()">🔄 Re-attempt Full CBT</button>
            <button type="button" class="btn btn-danger" onclick="switchMode('wrong')">🎯 Practice Wrong-Only Questions</button>
          </div>
        </div>
        ${{reviewCards}}
      `;
    }}

    function restartCbt() {{
      cbtSubmitted = false;
      cbtIdx = 0;
      cbtAnswers = {{}};
      cbtReview = {{}};
      cbtSecondsLeft = ALL_QUESTIONS.length * TIMER_PER_Q;
      renderCbtView();
      startCbtTimer();
    }}

    function renderPracticeList(qList, headingText) {{
      const root = document.getElementById("appRoot");
      const cards = qList.map((q, i) => `
        <div class="card" id="pcard_${{q.id}}" data-done="false">
          <div class="q-title">Question ${{i + 1}} (Original #${{q.id + 1}})</div>
          <div class="q-text">${{escapeHtml(q.q)}}</div>
          <div class="opt-list">
            ${{q.opts.map((opt, oIdx) => `
              <button type="button" class="opt-item" onclick="handlePracticeClick(${{q.id}}, ${{oIdx}}, false)">
                (${{LETTERS[oIdx]}}) ${{escapeHtml(opt)}}
              </button>
            `).join("")}}
          </div>
          <div class="exp-box" id="pexp_${{q.id}}">
            <div class="exp-ans">✅ सही उत्तर: (${{LETTERS[q.ans]}}) ${{escapeHtml(q.opts[q.ans])}}</div>
            <div class="exp-body">💡 <strong>व्याख्या:</strong> ${{escapeHtml(q.exp)}}</div>
          </div>
        </div>
      `).join("");

      root.innerHTML = `
        <div class="card" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <strong>📖 ${{headingText}}</strong>
          <button type="button" class="btn btn-primary" onclick="revealAllPractice()">👁️ Show All Explanations</button>
        </div>
        ${{cards}}
      `;
    }}

    function handlePracticeClick(qId, chosenIdx, isWrongRetestMode) {{
      const card = document.getElementById(`pcard_${{qId}}`);
      if (!card || card.dataset.done === "true") return;
      card.dataset.done = "true";

      const qObj = ALL_QUESTIONS.find(x => x.id === qId);
      if (!qObj) return;

      const btns = card.querySelectorAll(".opt-item");
      btns.forEach((b, idx) => {{
        if (idx === qObj.ans) b.classList.add("correct");
        else if (idx === chosenIdx) b.classList.add("wrong");
      }});

      if (chosenIdx === qObj.ans) {{
        if (isWrongRetestMode) removeMastered(qId);
      }} else {{
        recordWrong(qId);
      }}

      const expBox = document.getElementById(`pexp_${{qId}}`);
      if (expBox) expBox.classList.add("show");
    }}

    function revealAllPractice() {{
      ALL_QUESTIONS.forEach(q => {{
        const card = document.getElementById(`pcard_${{q.id}}`);
        if (!card) return;
        card.querySelectorAll(".opt-item").forEach((b, idx) => {{
          if (idx === q.ans) b.classList.add("correct");
        }});
        const expBox = document.getElementById(`pexp_${{q.id}}`);
        if (expBox) expBox.classList.add("show");
      }});
    }}

    function renderWrongRetestView(weakQs) {{
      const root = document.getElementById("appRoot");
      if (!weakQs.length) {{
        root.innerHTML = `
          <div class="card" style="text-align:center;padding:32px;">
            <div style="font-size:28px;">🎉</div>
            <h3>कोई भी गलत या छूटा हुआ प्रश्न शेष नहीं है!</h3>
            <p style="color:#475569;font-size:14px;">आपने सभी प्रश्नों को सफलतापूर्वक मास्टर कर लिया है। पहले CBT Exam या Practice Mode में प्रश्न हल करें।</p>
            <button type="button" class="btn btn-primary" onclick="switchMode('cbt')">🖥️ Start CBT Exam</button>
          </div>
        `;
        return;
      }}

      const cards = weakQs.map((q, i) => `
        <div class="card" id="pcard_${{q.id}}" data-done="false">
          <div class="q-title" style="color:#dc2626;">Weak Question ${{i + 1}} of ${{weakQs.length}} (Original #${{q.id + 1}})</div>
          <div class="q-text">${{escapeHtml(q.q)}}</div>
          <div class="opt-list">
            ${{q.opts.map((opt, oIdx) => `
              <button type="button" class="opt-item" onclick="handlePracticeClick(${{q.id}}, ${{oIdx}}, true)">
                (${{LETTERS[oIdx]}}) ${{escapeHtml(opt)}}
              </button>
            `).join("")}}
          </div>
          <div class="exp-box" id="pexp_${{q.id}}">
            <div class="exp-ans">✅ सही उत्तर: (${{LETTERS[q.ans]}}) ${{escapeHtml(q.opts[q.ans])}}</div>
            <div class="exp-body">💡 <strong>व्याख्या:</strong> ${{escapeHtml(q.exp)}}</div>
          </div>
        </div>
      `).join("");

      root.innerHTML = `
        <div class="card" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <div>
            <strong>🔄 Wrong-Only Retest Mode (${{weakQs.length}} Weak Questions)</strong>
            <div style="font-size:12px;color:#475569;">सही उत्तर देते ही प्रश्न Mastered सूची में चला जाएगा।</div>
          </div>
          <button type="button" class="btn btn-success" onclick="switchMode('wrong')">🔁 Refresh Remaining Weak Qs</button>
        </div>
        ${{cards}}
      `;
    }}

    function escapeHtml(str) {{
      return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }}

    updateWrongBadge();
    switchMode("cbt");
  </script>
</body>
</html>"""

    safe_title = re.sub(r"[^A-Za-z0-9\u0900-\u097F_-]", "_", raw_title)[:45]
    return full_html.encode("utf-8"), f"{safe_title}_Revision.html"


# -----------------------------------------------------------------------------
# 5. Interactive `/branding` Studio (`brand_*` Unified Callback Prefix + Visual Color Picker)
# -----------------------------------------------------------------------------
def _format_preset_dashboard(preset: Dict[str, Any], target_quiz_id: Optional[str] = None) -> str:
    p = _hydrate_branding_defaults(preset)
    wm_status = f"ON ✅ (Opacity: {int(float(p['wm_opacity']) * 100)}%)" if p.get("watermark_enabled") else "OFF ❌"
    wm_text = p.get("watermark_text") or "(Not Set)"
    logo_status = "Uploaded ✅" if (p.get("logo_path") and os.path.exists(p["logo_path"])) else "None"
    layout_name = LAYOUT_LABELS.get(p["layout_mode"], "Type 2: Explanation Just Below Answer")

    lines = [
        "🖨️ *CUSTOM PDF BRANDING & LAYOUT STUDIO*",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    if target_quiz_id:
        lines.append(f"🎯 *Target Quiz ID:* `{target_quiz_id}`")
    lines.extend(
        [
            f"🏛️ *Header Text:* {p.get('header_text') or '(None)'} (`{p['header_color']}`)",
            f"📌 *PDF Title:* {p.get('title_text') or '(Auto Quiz Title)'} (`{p['title_color']}`)",
            f"📝 *Subtitle:* {p.get('subtitle_text') or '(Auto Subject/Topic)'}",
            f"📞 *Footer Text:* {p.get('footer_text') or '(Auto Date)'} (`{p['footer_color']}`)",
            f"💧 *Watermark:* {wm_status} — `{wm_text}` (`{p['wm_color']}`)",
            f"✅ *Right Answer Highlight:* `{p['highlight_color']}`",
            f"🖼️ *Logo Image:* {logo_status}",
            f"📐 *PDF Layout Type:* {layout_name}",
            "━━━━━━━━━━━━━━━━━━━━━━",
            "नीचे दिए गए बटनों से लेआउट टाइप या किसी भी हिस्से का रंग (Visual Picker / Hex / Swatch) चुनें:",
        ]
    )
    return "\n".join(lines)


def _pdf_studio_keyboard(preset: Dict[str, Any], has_target_quiz: bool) -> InlineKeyboardMarkup:
    p = _hydrate_branding_defaults(preset)
    wm_toggle_label = "💧 Watermark: ON ✅" if p.get("watermark_enabled") else "💧 Watermark: OFF ❌"
    cur_layout = p["layout_mode"]

    rows = [
        [
            InlineKeyboardButton("🏛️ Header Text", callback_data="brand_edit_header"),
            InlineKeyboardButton("🎨 Header Color", callback_data="brand_pickcolor:header_color"),
        ],
        [
            InlineKeyboardButton("📌 Title Text", callback_data="brand_edit_title"),
            InlineKeyboardButton("🎨 Title Color", callback_data="brand_pickcolor:title_color"),
        ],
        [
            InlineKeyboardButton("📞 Footer Text", callback_data="brand_edit_footer"),
            InlineKeyboardButton("🎨 Footer Color", callback_data="brand_pickcolor:footer_color"),
        ],
        [
            InlineKeyboardButton("💧 Watermark Text", callback_data="brand_edit_wm_text"),
            InlineKeyboardButton("🎨 WM Tint & Opacity", callback_data="brand_pickcolor:wm_color"),
        ],
        [
            InlineKeyboardButton(wm_toggle_label, callback_data="brand_toggle_wm"),
            InlineKeyboardButton("🖼️ Upload Logo", callback_data="brand_edit_logo"),
        ],
        [
            InlineKeyboardButton("✅ Answer Highlight Color", callback_data="brand_pickcolor:highlight_color"),
        ],
        [
            InlineKeyboardButton(
                f"{'🔘' if cur_layout == 'type_1' else '⚪'} Type 1: Answer Highlight Only",
                callback_data="brand_layout:type_1",
            )
        ],
        [
            InlineKeyboardButton(
                f"{'🔘' if cur_layout == 'type_2' else '⚪'} Type 2: Explanation Below Answer",
                callback_data="brand_layout:type_2",
            )
        ],
        [
            InlineKeyboardButton(
                f"{'🔘' if cur_layout == 'type_3' else '⚪'} Type 3: Test Series (Key at End)",
                callback_data="brand_layout:type_3",
            )
        ],
    ]

    if has_target_quiz:
        rows.append([InlineKeyboardButton("📥 GENERATE & DOWNLOAD PDF NOW", callback_data="brand_generate_now")])
    rows.append([InlineKeyboardButton("✅ Save & Close", callback_data="brand_close")])
    return InlineKeyboardMarkup(rows)


def _color_picker_keyboard(target_key: str) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("🔵 Royal Blue (#1E3A8A)", callback_data=f"brand_sethex:{target_key}:#1E3A8A"),
            InlineKeyboardButton("🟢 Emerald (#16A34A)", callback_data=f"brand_sethex:{target_key}:#16A34A"),
        ],
        [
            InlineKeyboardButton("🟠 Amber (#D97706)", callback_data=f"brand_sethex:{target_key}:#D97706"),
            InlineKeyboardButton("🔴 Crimson (#DC2626)", callback_data=f"brand_sethex:{target_key}:#DC2626"),
        ],
        [
            InlineKeyboardButton("🟣 Purple (#7C3AED)", callback_data=f"brand_sethex:{target_key}:#7C3AED"),
            InlineKeyboardButton("⬛ Slate (#0F172A)", callback_data=f"brand_sethex:{target_key}:#0F172A"),
        ],
    ]
    if target_key == "wm_color":
        rows.append(
            [
                InlineKeyboardButton("Opacity 12%", callback_data="brand_wmop:0.12"),
                InlineKeyboardButton("Opacity 18%", callback_data="brand_wmop:0.18"),
                InlineKeyboardButton("Opacity 25%", callback_data="brand_wmop:0.25"),
            ]
        )
    rows.append([InlineKeyboardButton("🔙 Back to Branding Studio", callback_data="brand_back_menu")])
    return InlineKeyboardMarkup(rows)


@operator_only
async def pdf_settings_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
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

    preset = _hydrate_branding_defaults(await db.get_pdf_preset(user.id))
    context.user_data["pdf_preset_draft"] = preset
    context.user_data["pdf_target_quiz_id"] = target_quiz_id

    await message.reply_text(
        _format_preset_dashboard(preset, target_quiz_id),
        parse_mode="Markdown",
        reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
    )
    return BRAND_STATE_MENU


async def branding_from_dashboard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END

    if not await is_authorized(user.id):
        await query.answer("⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""
    target_quiz_id: Optional[str] = None
    if data.startswith("dash:pdf:"):
        target_quiz_id = data.split(":", 2)[2].strip()

    preset = _hydrate_branding_defaults(await db.get_pdf_preset(user.id))
    if target_quiz_id:
        quiz_doc = await db.get_quiz(target_quiz_id)
        if quiz_doc and quiz_doc.get("pdf_branding"):
            preset.update(quiz_doc["pdf_branding"])
            preset = _hydrate_branding_defaults(preset)

    context.user_data["pdf_preset_draft"] = preset
    context.user_data["pdf_target_quiz_id"] = target_quiz_id

    if query.message:
        await query.message.reply_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
    return BRAND_STATE_MENU


async def handle_pdf_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END

    await query.answer()

    data = query.data or ""
    preset = _hydrate_branding_defaults(
        context.user_data.get("pdf_preset_draft") or await db.get_pdf_preset(user.id)
    )
    context.user_data["pdf_preset_draft"] = preset
    target_quiz_id = context.user_data.get("pdf_target_quiz_id")

    if data == "brand_close":
        await db.save_pdf_preset(user.id, preset)
        await query.edit_message_text("✅ Branding & PDF Layout settings saved!", reply_markup=None)
        if query.message:
            await query.message.reply_text(
                "सभी सेटिंग्स सुरक्षित कर ली गई हैं।",
                reply_markup=ReplyKeyboardRemove(),
            )
        return ConversationHandler.END

    if data == "brand_toggle_wm":
        preset["watermark_enabled"] = not bool(preset.get("watermark_enabled", False))
        await db.save_pdf_preset(user.id, preset)
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return BRAND_STATE_MENU

    if data.startswith("brand_layout:"):
        preset["layout_mode"] = data.split(":", 1)[1]
        await db.save_pdf_preset(user.id, preset)
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return BRAND_STATE_MENU

    if data.startswith("brand_pickcolor:"):
        target_key = data.split(":", 1)[1]
        context.user_data["pdf_color_target"] = target_key
        label = COLOR_TARGET_LABELS.get(target_key, target_key)
        cur_hex = preset.get(target_key, "#1E3A8A")
        cur_op = int(float(preset.get("wm_opacity", 0.16)) * 100)

        await query.edit_message_text(
            f"🎨 *{label}*\n"
            f"वर्तमान रंग: `{cur_hex}`\n\n"
            "1️⃣ नीचे दिए गए प्रीसेट रंग चुनें,\n"
            "2️⃣ या चैट में कोई भी Hex कोड लिखें (जैसे `#1E3A8A`, `#FF5722`, या `0F172A`),\n"
            "3️⃣ या नीचे **Open Visual Color Picker** बटन दबाकर लाइव कलर व्हील खोलें:",
            parse_mode="Markdown",
            reply_markup=_color_picker_keyboard(target_key),
        )

        if config.WEBAPP_URL and update.effective_chat and update.effective_chat.type == "private":
            picker_url = (
                f"{config.WEBAPP_URL}/color-picker?field={target_key}"
                f"&color={cur_hex.lstrip('#')}&opacity={cur_op}"
            )
            wa_kb = ReplyKeyboardMarkup(
                [[KeyboardButton("🎨 Open Visual Color Picker", web_app=WebAppInfo(url=picker_url))]],
                resize_keyboard=True,
                one_time_keyboard=True,
            )
            if query.message:
                await query.message.reply_text(
                    "👇 लाइव HTML5 कलर पिकर खोलने के लिए नीचे बटन दबाएँ:",
                    reply_markup=wa_kb,
                )

        return BRAND_STATE_EDIT_COLOR

    if data.startswith("brand_sethex:"):
        parts = data.split(":")
        if len(parts) == 3:
            _, target_key, hex_code = parts
            preset[target_key] = hex_code
            preset = _hydrate_branding_defaults(preset)
            context.user_data["pdf_preset_draft"] = preset
            await db.save_pdf_preset(user.id, preset)
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return BRAND_STATE_MENU

    if data.startswith("brand_wmop:"):
        op_val = float(data.split(":", 1)[1])
        preset["wm_opacity"] = op_val
        preset["watermark_opacity"] = op_val
        await db.save_pdf_preset(user.id, preset)
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return BRAND_STATE_MENU

    if data == "brand_back_menu":
        await query.edit_message_text(
            _format_preset_dashboard(preset, target_quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
        )
        return BRAND_STATE_MENU

    if data == "brand_edit_header":
        await query.edit_message_text(
            "🏛️ *Enter Header Text*\nअपने संस्थान/कोचिंग/लाइब्रेरी का नाम लिखें (हटाने के लिए `clear` लिखें):",
            parse_mode="Markdown",
        )
        return BRAND_STATE_EDIT_HEADER

    if data == "brand_edit_title":
        await query.edit_message_text(
            "📌 *Enter PDF Title*\nPDF का मुख्य शीर्षक लिखें (डिफ़ॉल्ट के लिए `auto` लिखें):",
            parse_mode="Markdown",
        )
        return BRAND_STATE_EDIT_TITLE

    if data == "brand_edit_subtitle":
        await query.edit_message_text(
            "📝 *Enter PDF Subtitle*\nसबटाइटल लिखें (डिफ़ॉल्ट के लिए `auto` लिखें):",
            parse_mode="Markdown",
        )
        return BRAND_STATE_EDIT_SUBTITLE

    if data == "brand_edit_footer":
        await query.edit_message_text(
            "📞 *Enter Footer / Contact Info*\nसंपर्क नंबर/पता/लिंक लिखें (डिफ़ॉल्ट के लिए `clear` लिखें):",
            parse_mode="Markdown",
        )
        return BRAND_STATE_EDIT_FOOTER

    if data == "brand_edit_wm_text":
        await query.edit_message_text(
            "💧 *Enter Diagonal Watermark Text*\nवॉटरमार्क टेक्स्ट लिखें (हटाने के लिए `clear` लिखें):",
            parse_mode="Markdown",
        )
        return BRAND_STATE_EDIT_WATERMARK

    if data == "brand_edit_logo":
        await query.edit_message_text(
            "🖼️ *Upload Institute / Brand Logo*\nPNG या JPG लोगो इमेज भेजें (हटाने के लिए `clear` लिखें):",
            parse_mode="Markdown",
        )
        return BRAND_STATE_EDIT_LOGO

    if data == "brand_generate_now":
        if not target_quiz_id:
            return BRAND_STATE_MENU

        await db.save_pdf_preset(user.id, preset)
        await query.edit_message_text(f"⏳ Building customized PDF for `{target_quiz_id}`...", parse_mode="Markdown")

        try:
            pdf_bytes, filename, count = await generate_custom_pdf(
                quiz_id=target_quiz_id,
                operator_id=user.id,
                override_preset=preset,
            )
            if query.message:
                await query.message.reply_document(
                    document=io.BytesIO(pdf_bytes),
                    filename=filename,
                    caption=f"📄 *{filename}* | ❓ Questions: {count}",
                    parse_mode="Markdown",
                )
        except Exception as exc:
            if query.message:
                await query.message.reply_text(f"❌ PDF generation error: {exc}")

        return ConversationHandler.END

    return BRAND_STATE_MENU


async def _return_to_pdf_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, remove_rk: bool = False) -> int:
    user = update.effective_user
    preset = _hydrate_branding_defaults(context.user_data["pdf_preset_draft"])
    context.user_data["pdf_preset_draft"] = preset
    target_quiz_id = context.user_data.get("pdf_target_quiz_id")
    await db.save_pdf_preset(user.id, preset)

    if remove_rk and update.effective_message:
        await update.effective_message.reply_text("✅ Color updated!", reply_markup=ReplyKeyboardRemove())

    await update.effective_message.reply_text(
        _format_preset_dashboard(preset, target_quiz_id),
        parse_mode="Markdown",
        reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=bool(target_quiz_id)),
    )
    return BRAND_STATE_MENU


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


async def handle_pdf_edit_footer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    val = (update.effective_message.text or "").strip()
    context.user_data["pdf_preset_draft"]["footer_text"] = "" if val.lower() == "clear" else val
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
            "⚠️ कृपया सही 6-अंकों का Hex Color कोड लिखें (जैसे `#1E3A8A`, `#FF5722`, या `0F172A`)।"
        )
        return BRAND_STATE_EDIT_COLOR
    target_key = context.user_data.get("pdf_color_target", "highlight_color")
    context.user_data["pdf_preset_draft"][target_key] = cleaned.upper()
    return await _return_to_pdf_menu(update, context, remove_rk=True)


async def handle_pdf_edit_color_webapp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message or not message.web_app_data:
        return BRAND_STATE_EDIT_COLOR

    try:
        payload = json.loads(message.web_app_data.data)
        target_key = str(payload.get("field") or context.user_data.get("pdf_color_target") or "highlight_color")
        raw_hex = str(payload.get("color") or "").strip()
        cleaned = raw_hex if raw_hex.startswith("#") else f"#{raw_hex}"
        if re.match(r"^#[0-9A-Fa-f]{6}$", cleaned):
            context.user_data["pdf_preset_draft"][target_key] = cleaned.upper()

        if "opacity" in payload:
            op_pct = float(payload["opacity"])
            op_val = max(0.12, min(0.40, op_pct / 100.0))
            context.user_data["pdf_preset_draft"]["wm_opacity"] = op_val
            context.user_data["pdf_preset_draft"]["watermark_opacity"] = op_val
    except Exception as exc:
        logger.warning("Failed parsing color-picker web_app_data: %s", exc)

    return await _return_to_pdf_menu(update, context, remove_rk=True)


async def handle_pdf_edit_logo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return BRAND_STATE_EDIT_LOGO

    if message.text and message.text.strip().lower() == "clear":
        context.user_data["pdf_preset_draft"]["logo_path"] = ""
        context.user_data["pdf_preset_draft"]["logo_file_id"] = ""
        return await _return_to_pdf_menu(update, context)

    try:
        from admin_panel import save_persistent_logo_for_user

        if message.photo:
            photo_obj = message.photo[-1]
            tg_file = await photo_obj.get_file()
            file_id = photo_obj.file_id
        elif message.document and (message.document.mime_type or "").startswith("image/"):
            tg_file = await message.document.get_file()
            file_id = message.document.file_id
        else:
            await message.reply_text("⚠️ कृपया PNG/JPG इमेज भेजें या `clear` लिखें।", parse_mode="Markdown")
            return BRAND_STATE_EDIT_LOGO

        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        saved_path = await save_persistent_logo_for_user(user.id, buf.getvalue())
        buf.close()

        context.user_data["pdf_preset_draft"]["logo_path"] = saved_path
        context.user_data["pdf_preset_draft"]["logo_file_id"] = file_id
        return await _return_to_pdf_menu(update, context)
    except Exception as exc:
        await message.reply_text(f"❌ Logo upload error: {exc}")
        return BRAND_STATE_EDIT_LOGO


async def cancel_pdf_studio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_message:
        await update.effective_message.reply_text("❌ PDF customization cancelled.", reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END


def build_pdf_studio_handler() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("branding", pdf_settings_entry),
            CommandHandler("pdf_settings", pdf_settings_entry),
            CommandHandler("export_pdf", pdf_settings_entry),
            CallbackQueryHandler(branding_from_dashboard_callback, pattern=r"^dash:(?:pdf_settings|pdf:.+)$"),
        ],
        states={
            BRAND_STATE_MENU: [
                CallbackQueryHandler(handle_pdf_menu_callback, pattern=r"^brand_"),
            ],
            BRAND_STATE_EDIT_HEADER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_header),
            ],
            BRAND_STATE_EDIT_TITLE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_title),
            ],
            BRAND_STATE_EDIT_SUBTITLE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_subtitle),
            ],
            BRAND_STATE_EDIT_WATERMARK: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_watermark),
            ],
            BRAND_STATE_EDIT_FOOTER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_footer),
            ],
            BRAND_STATE_EDIT_COLOR: [
                CallbackQueryHandler(handle_pdf_menu_callback, pattern=r"^brand_"),
                MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_pdf_edit_color_webapp),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_edit_color_text),
            ],
            BRAND_STATE_EDIT_LOGO: [
                MessageHandler(
                    filters.PHOTO | filters.Document.IMAGE | (filters.TEXT & ~filters.COMMAND),
                    handle_pdf_edit_logo,
                ),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_pdf_studio),
            CallbackQueryHandler(handle_pdf_menu_callback, pattern=r"^brand_close$"),
        ],
        name="pdf_branding_studio",
        persistent=False,
        allow_reentry=True,
    )


def register_generator_handlers(application: Application) -> None:
    application.add_handler(build_pdf_studio_handler(), group=0)
