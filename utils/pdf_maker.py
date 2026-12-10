"""
utils/pdf_maker.py
Production-ready WeasyPrint PDF + Self-Contained HTML Notes Engine &
Interactive Customization Studio for the Telegram Quiz Bot.

Supports 4 Pro PDF Layout Types (with WeasyPrint-safe block/table page-break CSS
and full Hindi Devanagari + English Noto font support):
  1. test_series      - Part 1: Clean Exam Paper (Q + Options only);
                        Part 2 (page break): Answer Key Table + Numbered Detailed Explanations
  2. highlight_only   - Quick-revision: Q + Options with ONLY correct option highlighted (green + bold + ✓)
  3. inline_full      - Q -> Options -> Correct Answer -> Detailed Explanation directly below
  4. two_column_split - 2-Column side-by-side table per question (Left ~52% Q+Opts | Right ~48% Ans+Exp)

Exports:
  - generate_quiz_notes_html(quiz, preset=None, output_path=None) -> Path
  - generate_quiz_notes_pdf(quiz, preset=None, output_path=None) -> Path
  - generate_quiz_notes_bundle(quiz, preset=None) -> tuple[Path, Path]  # (pdf_path, html_path)
  - generate_personal_revision_pdf(user_name, quiz_title, wrong_questions_list, preset=None, attempt=None, output_path=None) -> Path
  - generate_revision_notes_pdf(quiz, wrong_or_skipped, user_name, attempt=None, preset=None) -> Path
  - get_pdf_customizer_handlers() -> list[BaseHandler]
"""

from __future__ import annotations

import asyncio
import base64
import html
import logging
import mimetypes
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from weasyprint import HTML as WeasyHTML

from config import settings
from database import DEFAULT_PDF_COLORS, DEFAULT_PDF_LAYOUT_TYPE, VALID_PDF_LAYOUT_TYPES, db

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
LOGO_STORAGE_DIR = settings.BASE_DIR / "assets" / "logos"
OPTION_LABELS: tuple[str, ...] = ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J")

HEX_COLOR_RE = re.compile(r"^#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
MAX_LOGO_FETCH_BYTES = 5 * 1024 * 1024  # 5 MB safety limit for remote logo URLs

PDF_LAYOUT_META: dict[str, dict[str, str]] = {
    "test_series": {
        "short": "1. Test Series Mode",
        "title": "Type 1 — Test Series Mode (Exam Paper + Answer Key & Explanations at End)",
        "desc": "Part 1: Printable Q & Options only. Part 2 (new page): Answer Key Table + Detailed Explanations.",
    },
    "highlight_only": {
        "short": "2. Highlighted Option Only",
        "title": "Type 2 — Only Highlighted Option (Quick Revision)",
        "desc": "Q + Options with ONLY the correct option highlighted in soft green + ✓ badge (no explanation).",
    },
    "inline_full": {
        "short": "3. Answer & Exp Below Q",
        "title": "Type 3 — Answer & Explanation Below Question (Standard)",
        "desc": "Strict order: Question -> Options -> Correct Answer -> Detailed Explanation directly below.",
    },
    "two_column_split": {
        "short": "4. 2-Col Q | Ans & Exp",
        "title": "Type 4 — 2-Column Side-by-Side (Question | Answer & Explanation)",
        "desc": "Left column (~52%): Question + Options. Right column (~48%): Correct Answer + Detailed Explanation.",
    },
}

# Curated quick-pick hex palettes for the interactive Hex Color Picker UI
COLOR_PALETTE_CHOICES: dict[str, list[tuple[str, str]]] = {
    "header_color": [
        ("Royal Blue #1E3A8A", "#1E3A8A"),
        ("Crimson #991B1B", "#991B1B"),
        ("Emerald #065F46", "#065F46"),
        ("Deep Purple #5B21B6", "#5B21B6"),
        ("Saffron #C2410C", "#C2410C"),
        ("Slate Dark #0F172A", "#0F172A"),
    ],
    "title_color": [
        ("Midnight #0F172A", "#0F172A"),
        ("Navy #1E40AF", "#1E40AF"),
        ("Maroon #7F1D1D", "#7F1D1D"),
        ("Teal Dark #115E59", "#115E59"),
        ("Indigo #3730A3", "#3730A3"),
        ("Charcoal #1F2937", "#1F2937"),
    ],
    "watermark_color": [
        ("Cool Silver #94A3B8", "#94A3B8"),
        ("Soft Blue #60A5FA", "#60A5FA"),
        ("Soft Red #F87171", "#F87171"),
        ("Soft Amber #F59E0B", "#F59E0B"),
        ("Soft Purple #A78BFA", "#A78BFA"),
        ("Light Slate #CBD5E1", "#CBD5E1"),
    ],
    "footer_color": [
        ("Slate #475569", "#475569"),
        ("Navy #1E3A8A", "#1E3A8A"),
        ("Dark Gray #334155", "#334155"),
        ("Burgundy #881337", "#881337"),
        ("Forest #14532D", "#14532D"),
        ("Bronze #78350F", "#78350F"),
    ],
    "accent_color": [
        ("Electric Blue #2563EB", "#2563EB"),
        ("Vibrant Teal #0D9488", "#0D9488"),
        ("Royal Violet #7C3AED", "#7C3AED"),
        ("Orange #EA580C", "#EA580C"),
        ("Rose #E11D48", "#E11D48"),
        ("Gold #CA8A04", "#CA8A04"),
    ],
    "answer_color": [
        ("Exam Green #15803D", "#15803D"),
        ("Deep Teal #0F766E", "#0F766E"),
        ("Cobalt #1D4ED8", "#1D4ED8"),
        ("Forest #166534", "#166534"),
    ],
}

TEXT_QUICK_PRESETS: dict[str, list[str]] = {
    "header": [
        "ALL INDIA TEST SERIES • OFFICIAL NOTES",
        "COMPETITIVE EXAM PRACTICE SET",
        "BPSC / UPSC / STATE PCS TEST SERIES",
        "DAILY LIVE QUIZ • EXPLANATION NOTES",
    ],
    "title": [
        "Use Quiz Title Automatically",
        "Complete Mock Test & Detailed Solutions",
        "High-Yield Revision Booklet",
    ],
    "watermark_text": [
        "CONFIDENTIAL • TEST SERIES",
        "OFFICIAL STUDY MATERIAL",
        "DO NOT DISTRIBUTE • PREMIUM NOTES",
        "PRACTICE & REVISION SERIES",
    ],
    "footer": [
        "Prepared for Exam Success • Keep Revising Daily",
        "Official Telegram CBT Quiz Series • All Rights Reserved",
        "Self-Study & Personal Revision Edition",
    ],
}

PDFM_FIELDS_META: dict[str, tuple[str, str]] = {
    "pdf_layout_type": ("PDF Layout Type (Type 1–4)", "layout"),
    "left_logo": ("Left Logo (Upload Photo/Image, paste Image URL, or clear)", "media"),
    "right_logo": ("Right Logo (Upload Photo/Image, paste Image URL, or clear)", "media"),
    "watermark_logo": ("Watermark Logo (Upload Photo/Image, paste Image URL, or clear)", "media"),
    "header": ("Top Header Banner Text", "text"),
    "title": ("Document Title (directly below header)", "text"),
    "watermark_text": ("Diagonal Watermark Text (below watermark logo)", "text"),
    "footer": ("Bottom Footer Text (shown on every page)", "text"),
    "color_header_color": ("Header Color (Hex Code)", "color"),
    "color_title_color": ("Title Color (Hex Code)", "color"),
    "color_watermark_color": ("Watermark Text Color (Hex Code)", "color"),
    "color_footer_color": ("Footer Text Color (Hex Code)", "color"),
    "color_accent_color": ("Accent / Border Color (Hex Code)", "color"),
    "color_answer_color": ("Correct Answer Highlight Color (Hex Code)", "color"),
}

# Conversation states for PDF Maker Customizer
(
    STATE_PDFM_DASHBOARD,
    STATE_PDFM_EDIT,
) = range(2)


# =============================================================================
# 1. ASSET, LAYOUT & COLOR SANITIZATION HELPERS
# =============================================================================

def _h(value: Any) -> str:
    return html.escape(str(value or ""))


def _typed_text(update: Update) -> str | None:
    """Return user-typed text ONLY for genuine Message updates (never CallbackQuery prompts)."""
    if update.callback_query is not None:
        return None
    if update.effective_message and update.effective_message.text:
        return update.effective_message.text.strip()
    return None


def _normalize_hex(value: str | None, fallback: str) -> str:
    if not value or not isinstance(value, str):
        return fallback
    raw = value.strip()
    if not HEX_COLOR_RE.match(raw):
        return fallback
    return (raw if raw.startswith("#") else f"#{raw}").upper()


def parse_layout_type_input(raw: str | None) -> str | None:
    """
    Parse button value or user-typed text into one of the 4 valid layout keys:
      'test_series' | 'highlight_only' | 'inline_full' | 'two_column_split'
    """
    if not raw or not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[\s\-]+", "_", raw.strip().lower())
    if cleaned in VALID_PDF_LAYOUT_TYPES:
        return cleaned

    aliases: dict[str, str] = {
        "1": "test_series",
        "type_1": "test_series",
        "type1": "test_series",
        "test": "test_series",
        "test_series_mode": "test_series",
        "exam": "test_series",
        "exam_paper": "test_series",
        "paper": "test_series",
        "2": "highlight_only",
        "type_2": "highlight_only",
        "type2": "highlight_only",
        "highlight": "highlight_only",
        "highlighted": "highlight_only",
        "only_highlighted": "highlight_only",
        "only_highlighted_option": "highlight_only",
        "quick": "highlight_only",
        "quick_revision": "highlight_only",
        "3": "inline_full",
        "type_3": "inline_full",
        "type3": "inline_full",
        "inline": "inline_full",
        "below": "inline_full",
        "standard": "inline_full",
        "default": "inline_full",
        "full": "inline_full",
        "4": "two_column_split",
        "type_4": "two_column_split",
        "type4": "two_column_split",
        "two_column": "two_column_split",
        "2_column": "two_column_split",
        "2column": "two_column_split",
        "2_col": "two_column_split",
        "2col": "two_column_split",
        "split": "two_column_split",
        "side_by_side": "two_column_split",
    }
    if cleaned in aliases:
        return aliases[cleaned]

    if "test" in cleaned or "paper" in cleaned:
        return "test_series"
    if "highlight" in cleaned or "quick" in cleaned:
        return "highlight_only"
    if "column" in cleaned or "split" in cleaned or "2col" in cleaned or "side" in cleaned:
        return "two_column_split"
    if "inline" in cleaned or "below" in cleaned or "full" in cleaned:
        return "inline_full"

    return None


def _normalize_layout_type(value: str | None) -> str:
    parsed = parse_layout_type_input(value)
    return parsed if parsed in VALID_PDF_LAYOUT_TYPES else DEFAULT_PDF_LAYOUT_TYPE


def _merge_preset(quiz: dict[str, Any] | None, preset: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve effective branding fields, layout type, and validated hex palette safely."""
    p = preset or {}
    raw_colors = p.get("colors") if isinstance(p.get("colors"), dict) else {}
    colors: dict[str, str] = {}
    for key, default_hex in DEFAULT_PDF_COLORS.items():
        val = raw_colors.get(key) or p.get(key)
        colors[key] = _normalize_hex(val, default_hex)

    quiz_title = (quiz or {}).get("title") or ""
    custom_title = str(p.get("title") or "").strip()
    if not custom_title or custom_title.lower() == "use quiz title automatically":
        resolved_title = quiz_title or "Mock Test Explanation Notes"
    else:
        resolved_title = custom_title

    layout_type = _normalize_layout_type(p.get("pdf_layout_type", DEFAULT_PDF_LAYOUT_TYPE))

    return {
        "name": str(p.get("name") or "Custom Brand Preset").strip(),
        "left_logo": str(p.get("left_logo") or "").strip() or None,
        "right_logo": str(p.get("right_logo") or "").strip() or None,
        "header": str(p.get("header") or "COMPETITIVE EXAM TEST SERIES").strip(),
        "title": resolved_title,
        "watermark_logo": str(p.get("watermark_logo") or "").strip() or None,
        "watermark_text": str(p.get("watermark_text") or "").strip(),
        "footer": str(p.get("footer") or "Generated via Telegram CBT Quiz Bot").strip(),
        "pdf_layout_type": layout_type,
        "colors": colors,
    }


def _resolve_image_to_data_uri(source: str | None) -> str | None:
    """
    Convert a local file path, existing data URI, or HTTP(S) image URL into an
    embedded base64 data URI so BOTH standalone `.html` files and WeasyPrint `.pdf`
    render colorful logos reliably offline without broken links.
    """
    if not source or not isinstance(source, str):
        return None
    src = source.strip()
    if not src:
        return None
    if src.startswith("data:image/"):
        return src

    local_path = Path(src)
    if local_path.is_file():
        try:
            data = local_path.read_bytes()
            if not data or len(data) > MAX_LOGO_FETCH_BYTES:
                return None
            mime, _ = mimetypes.guess_type(local_path.name)
            mime = mime if (mime and mime.startswith("image/")) else "image/png"
            b64 = base64.b64encode(data).decode("ascii")
            return f"data:{mime};base64,{b64}"
        except OSError as exc:
            logger.warning("Could not read local logo '%s': %s", src, exc)
            return None

    if src.startswith(("http://", "https://")):
        try:
            with httpx.Client(follow_redirects=True, timeout=15.0) as client:
                resp = client.get(src)
                resp.raise_for_status()
                data = resp.content
                if not data or len(data) > MAX_LOGO_FETCH_BYTES:
                    logger.warning("Remote logo '%s' empty or exceeds 5MB limit.", src)
                    return None
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if not ctype.startswith("image/"):
                    guessed, _ = mimetypes.guess_type(src.split("?")[0])
                    ctype = guessed if (guessed and guessed.startswith("image/")) else "image/png"
                b64 = base64.b64encode(data).decode("ascii")
                return f"data:{ctype};base64,{b64}"
        except Exception as exc:
            logger.warning("Could not fetch remote logo URL '%s': %s", src, exc)
            return None

    return None


def _css_string_escape(text: str) -> str:
    """Escape text safely for CSS `content: "..."` rules."""
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", " ")
        .replace("\r", " ")
    )


def _format_multiline_html(text: str) -> str:
    """Escape HTML and preserve intentional exam line breaks (Statements, Assertion-Reason, Match)."""
    escaped = _h(text).strip()
    return escaped.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _normalize_render_questions(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize raw question dictionaries uniformly before rendering any of the 4 layouts."""
    items: list[dict[str, Any]] = []
    for raw in questions:
        if not isinstance(raw, dict):
            continue
        q_text_raw = str(raw.get("question") or raw.get("q") or "").strip()
        options = [str(o).strip() for o in (raw.get("options") or []) if str(o).strip()]
        if not q_text_raw or not options:
            continue

        try:
            correct_idx = int(raw.get("correct_index", raw.get("ans", 0)))
        except (TypeError, ValueError):
            correct_idx = 0
        if not (0 <= correct_idx < len(options)):
            correct_idx = 0

        selected_idx = raw.get("selected_index")
        if selected_idx is not None:
            try:
                selected_idx = int(selected_idx)
            except (TypeError, ValueError):
                selected_idx = None

        exp_en = str(raw.get("explanation_en") or "").strip()
        exp_hi = str(raw.get("explanation_hi") or "").strip()
        exp_base = str(raw.get("explanation") or raw.get("exp") or "").strip()

        exp_sections: list[str] = []
        if exp_en:
            exp_sections.append(_format_multiline_html(exp_en))
        if exp_hi and exp_hi != exp_en:
            exp_sections.append(_format_multiline_html(exp_hi))
        if not exp_sections and exp_base:
            exp_sections.append(_format_multiline_html(exp_base))

        explanation_html = (
            "<div class='exp-divider'></div>".join(exp_sections)
            if exp_sections
            else "Review the core concept behind the correct option above."
        )

        correct_lbl = OPTION_LABELS[correct_idx] if correct_idx < len(OPTION_LABELS) else str(correct_idx + 1)
        items.append(
            {
                "num": len(items) + 1,
                "q_html": _format_multiline_html(q_text_raw),
                "options": options,
                "correct_idx": correct_idx,
                "correct_lbl": correct_lbl,
                "correct_opt_html": _format_multiline_html(options[correct_idx]),
                "selected_idx": selected_idx,
                "status": str(raw.get("status") or "").lower().strip(),
                "explanation_html": explanation_html,
            }
        )
    return items


# =============================================================================
# 2. LAYOUT BLOCK BUILDERS (WEASYPRINT-SAFE TABLE/BLOCK ARCHITECTURE)
# =============================================================================

def _render_revision_status_pill(item: dict[str, Any], is_revision: bool) -> str:
    if not is_revision:
        return ""
    sel = item["selected_idx"]
    if item["status"] == "wrong" or (sel is not None and sel != item["correct_idx"]):
        sel_lbl = OPTION_LABELS[sel] if (sel is not None and 0 <= sel < len(OPTION_LABELS)) else "?"
        return f'<div class="q-status-row"><span class="status-pill status-wrong">Your Answer: ({sel_lbl}) • Wrong</span></div>'
    return '<div class="q-status-row"><span class="status-pill status-skip">Status: Skipped / Unattempted</span></div>'


def _render_question_head_table(num: int, q_html: str) -> str:
    """WeasyPrint-safe 2-cell header table so options can NEVER jump above the Q number."""
    return (
        '<table class="q-head-table"><tbody><tr>'
        f'<td class="q-num-cell"><span class="q-num">Q.{num}</span></td>'
        f'<td class="q-stem-cell"><div class="q-stem">{q_html}</div></td>'
        "</tr></tbody></table>"
    )


def _render_options_block(
    item: dict[str, Any],
    *,
    highlight_correct: bool,
    show_revision_choice: bool,
    single_column: bool = False,
) -> str:
    """
    Render options using clean WeasyPrint-safe table/block rows (no brittle flex-wrap).
    - Uses 2-column table when options are short and `single_column=False`, or clean stacked
      full-width blocks when options are long or inside narrow left columns.
    """
    options: list[str] = item["options"]
    correct_idx: int = item["correct_idx"]
    selected_idx: int | None = item["selected_idx"]

    use_stacked = single_column or any(len(opt) > 48 or "\n" in opt for opt in options) or len(options) % 2 != 0

    rendered_cells: list[str] = []
    for oi, opt_val in enumerate(options):
        lbl = OPTION_LABELS[oi] if oi < len(OPTION_LABELS) else str(oi + 1)
        cls = "opt-item"
        tag = ""
        if highlight_correct and oi == correct_idx:
            cls += " opt-correct"
            tag = ' <span class="opt-tag tag-ok">&#10003;</span>'
        elif show_revision_choice and selected_idx is not None and oi == selected_idx and oi != correct_idx:
            cls += " opt-wrong"
            tag = ' <span class="opt-tag tag-err">&#10007; Your Choice</span>'

        rendered_cells.append(
            f'<div class="{cls}"><span class="opt-badge">({lbl})</span> '
            f'<span class="opt-text">{_format_multiline_html(opt_val)}</span>{tag}</div>'
        )

    if use_stacked:
        return '<div class="options-stack">' + "".join(rendered_cells) + "</div>"

    rows_html: list[str] = []
    for i in range(0, len(rendered_cells), 2):
        left_cell = rendered_cells[i]
        right_cell = rendered_cells[i + 1] if i + 1 < len(rendered_cells) else ""
        rows_html.append(
            f'<tr><td class="opt-col">{left_cell}</td><td class="opt-col">{right_cell}</td></tr>'
        )
    return '<table class="options-table"><tbody>' + "".join(rows_html) + "</tbody></table>"


def _render_layout_test_series(items: list[dict[str, Any]]) -> str:
    """
    Type 1 (`test_series` — Test Series Mode):
      Part 1: Clean printable Exam Paper with ONLY Questions & Options (NO answers/explanations inline)
      Part 2 (page-break-before: always): Answer Key Table + Numbered Detailed Explanations
    """
    paper_cards: list[str] = []
    for item in items:
        paper_cards.append(
            '<article class="q-card">'
            + _render_question_head_table(item["num"], item["q_html"])
            + _render_options_block(item, highlight_correct=False, show_revision_choice=False)
            + "</article>"
        )

    key_cols = 5
    key_rows: list[str] = []
    for start in range(0, len(items), key_cols):
        chunk = items[start : start + key_cols]
        cells: list[str] = []
        for it in chunk:
            cells.append(
                f'<td class="ak-cell"><span class="ak-q">Q.{it["num"]}</span>'
                f'<span class="ak-a">({it["correct_lbl"]})</span></td>'
            )
        while len(cells) < key_cols:
            cells.append('<td class="ak-cell ak-empty"></td>')
        key_rows.append("<tr>" + "".join(cells) + "</tr>")

    answer_key_html = (
        '<div class="section-heading">Answer Key</div>'
        '<table class="ans-key-table"><tbody>'
        + "".join(key_rows)
        + "</tbody></table>"
    )

    exp_cards: list[str] = []
    for item in items:
        exp_cards.append(
            '<article class="exp-card">'
            f'<div class="exp-card-head">'
            f'<span class="q-num">Q.{item["num"]}</span> '
            f'<span class="answer-label">Correct Answer:</span> '
            f'<span class="answer-value">({item["correct_lbl"]}) {item["correct_opt_html"]}</span>'
            f"</div>"
            f'<div class="explanation-box">'
            f'<div class="exp-title">Detailed Explanation</div>'
            f'<div class="exp-body">{item["explanation_html"]}</div>'
            f"</div>"
            "</article>"
        )

    return (
        '<section class="questions-section">'
        + "".join(paper_cards)
        + "</section>"
        + '<section class="solutions-section page-break-section">'
        + answer_key_html
        + '<div class="section-heading" style="margin-top: 14px;">Detailed Explanations</div>'
        + "".join(exp_cards)
        + "</section>"
    )


def _render_layout_highlight_only(items: list[dict[str, Any]]) -> str:
    """
    Type 2 (`highlight_only` — Only Highlighted Option):
      Quick-revision mode: Question + Options where ONLY the correct option is highlighted
      (soft green background + bold + ✓ badge). NO separate Correct Answer line and NO explanation box.
    """
    cards: list[str] = []
    for item in items:
        cards.append(
            '<article class="q-card q-card-compact">'
            + _render_question_head_table(item["num"], item["q_html"])
            + _render_options_block(item, highlight_correct=True, show_revision_choice=False)
            + "</article>"
        )
    return '<section class="questions-section">' + "".join(cards) + "</section>"


def _render_layout_inline_full(items: list[dict[str, Any]], *, is_revision: bool) -> str:
    """
    Type 3 (`inline_full` — Answer & Explanation Below Question):
      Strict order: Question -> Options -> Correct Answer: (X) -> Detailed Explanation box.
    """
    cards: list[str] = []
    for item in items:
        cards.append(
            '<article class="q-card">'
            + _render_question_head_table(item["num"], item["q_html"])
            + _render_revision_status_pill(item, is_revision)
            + _render_options_block(item, highlight_correct=True, show_revision_choice=is_revision)
            + f'<div class="answer-bar">'
            f'<span class="answer-label">Correct Answer:</span> '
            f'<span class="answer-value">({item["correct_lbl"]}) {item["correct_opt_html"]}</span>'
            f"</div>"
            + f'<div class="explanation-box">'
            f'<div class="exp-title">Detailed Explanation</div>'
            f'<div class="exp-body">{item["explanation_html"]}</div>'
            f"</div>"
            + "</article>"
        )
    return '<section class="questions-section">' + "".join(cards) + "</section>"


def _render_layout_two_column_split(items: list[dict[str, Any]], *, is_revision: bool) -> str:
    """
    Type 4 (`two_column_split` — 2-Column Question | Answer & Explanation):
      Side-by-side 2-column table layout per question:
        - Left Column (~52%): Question + Options (A, B, C, D)
        - Right Column (~48%): Highlighted Correct Answer + full Detailed Explanation
    """
    rows: list[str] = []
    for item in items:
        left_content = (
            _render_question_head_table(item["num"], item["q_html"])
            + _render_revision_status_pill(item, is_revision)
            + _render_options_block(
                item,
                highlight_correct=True,
                show_revision_choice=is_revision,
                single_column=True,
            )
        )
        right_content = (
            f'<div class="answer-bar">'
            f'<span class="answer-label">Correct Answer:</span> '
            f'<span class="answer-value">({item["correct_lbl"]}) {item["correct_opt_html"]}</span>'
            f"</div>"
            f'<div class="explanation-box">'
            f'<div class="exp-title">Detailed Explanation</div>'
            f'<div class="exp-body">{item["explanation_html"]}</div>'
            f"</div>"
        )
        rows.append(
            '<article class="split-card">'
            '<table class="split-q-table"><tbody><tr>'
            f'<td class="split-left">{left_content}</td>'
            f'<td class="split-right">{right_content}</td>'
            "</tr></tbody></table>"
            "</article>"
        )

    col_header = (
        '<table class="split-header-table"><tbody><tr>'
        '<td class="split-hdr-left">Question &amp; Options</td>'
        '<td class="split-hdr-right">Correct Answer &amp; Detailed Explanation</td>'
        "</tr></tbody></table>"
    )
    return '<section class="questions-section">' + col_header + "".join(rows) + "</section>"


# =============================================================================
# 3. PRO TEST-SERIES HTML BUILDER (SHARED BY .HTML AND WEASYPRINT .PDF)
# =============================================================================

def _build_pro_document_html(
    *,
    title: str,
    subtitle_meta: list[str],
    questions: list[dict[str, Any]],
    preset: dict[str, Any] | None = None,
    is_revision: bool = False,
    student_banner: dict[str, Any] | None = None,
) -> str:
    """
    Build the complete Pro Test-Series HTML5 + Paged CSS document across all 4 Layout Types.
    Layout features:
      - Top Header Bar (table-aligned): Colorful Left Logo | Centered Header + Title | Colorful Right Logo
      - Center Page Watermark (repeating on every page): Watermark Logo + Diagonal Tilted Watermark Text
      - Bottom Footer (repeating on every page): Custom Footer text + Page X of Y numbering
      - WeasyPrint-safe block/table question cards with `break-inside: avoid; page-break-inside: avoid;`
    """
    cfg = _merge_preset({"title": title}, preset)
    colors = cfg["colors"]
    layout_type = cfg["pdf_layout_type"]

    # Personal Revision PDF MUST always display answers & explanations clearly
    if is_revision and layout_type in {"test_series", "highlight_only"}:
        layout_type = "inline_full"

    left_logo_uri = _resolve_image_to_data_uri(cfg["left_logo"])
    right_logo_uri = _resolve_image_to_data_uri(cfg["right_logo"])
    wm_logo_uri = _resolve_image_to_data_uri(cfg["watermark_logo"])

    header_text = _h(cfg["header"])
    doc_title = _h(title if is_revision else cfg["title"])
    wm_text = _h(cfg["watermark_text"])
    footer_text = cfg["footer"]
    footer_css_escaped = _css_string_escape(footer_text)
    generated_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")

    left_logo_html = (
        f'<img class="brand-logo" src="{left_logo_uri}" alt="Left Logo" />'
        if left_logo_uri
        else '<div class="logo-spacer"></div>'
    )
    right_logo_html = (
        f'<img class="brand-logo" src="{right_logo_uri}" alt="Right Logo" />'
        if right_logo_uri
        else '<div class="logo-spacer"></div>'
    )

    watermark_parts: list[str] = []
    if wm_logo_uri:
        watermark_parts.append(f'<div class="wm-logo-wrap"><img class="wm-logo" src="{wm_logo_uri}" alt="" /></div>')
    if wm_text:
        watermark_parts.append(f'<div class="wm-text">{wm_text}</div>')
    watermark_layer_html = (
        f'<div class="watermark-layer"><div class="watermark-inner">{"".join(watermark_parts)}</div></div>'
        if watermark_parts
        else ""
    )

    revision_banner_html = ""
    if is_revision and student_banner:
        stu_name = _h(student_banner.get("user_name", "Student"))
        total_rev = int(student_banner.get("count", len(questions)))
        score_str = _h(student_banner.get("score_line", ""))
        revision_banner_html = f"""
        <div class="revision-banner">
          <div class="rev-badge">PERSONAL REVISION SHEET &bull; WRONG &amp; SKIPPED QUESTIONS ONLY</div>
          <table class="rev-table"><tbody><tr>
            <td><strong>Student:</strong> {stu_name}</td>
            <td><strong>Questions to Revise:</strong> {total_rev}</td>
            {f'<td><strong>Performance:</strong> {score_str}</td>' if score_str else ''}
            <td><strong>Generated:</strong> {_h(generated_ist)}</td>
          </tr></tbody></table>
        </div>
        """

    normalized_items = _normalize_render_questions(questions)
    if layout_type == "test_series":
        content_html = _render_layout_test_series(normalized_items)
    elif layout_type == "highlight_only":
        content_html = _render_layout_highlight_only(normalized_items)
    elif layout_type == "two_column_split":
        content_html = _render_layout_two_column_split(normalized_items, is_revision=is_revision)
    else:
        content_html = _render_layout_inline_full(normalized_items, is_revision=is_revision)

    meta_strip = " &nbsp;&bull;&nbsp; ".join(_h(m) for m in subtitle_meta if m)

    return f"""<!DOCTYPE html>
<html lang="hi">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{doc_title}</title>
<style>
  @page {{
    size: A4 portrait;
    margin: 13mm 11mm 16mm 11mm;
    @bottom-left {{
      content: "{footer_css_escaped}";
      font-family: "Noto Sans Devanagari", "Lohit Devanagari", "Noto Sans", sans-serif;
      font-size: 8.5pt;
      font-weight: 600;
      color: {colors["footer_color"]};
      border-top: 1px solid #CBD5E1;
      padding-top: 4pt;
      width: 76%;
    }}
    @bottom-right {{
      content: "Page " counter(page) " of " counter(pages);
      font-family: "Noto Sans", "Noto Sans Devanagari", sans-serif;
      font-size: 8.5pt;
      font-weight: 700;
      color: {colors["footer_color"]};
      border-top: 1px solid #CBD5E1;
      padding-top: 4pt;
    }}
  }}

  * {{
    box-sizing: border-box;
  }}

  html, body {{
    margin: 0;
    padding: 0;
    background: {colors["page_bg_color"]};
    color: {colors["question_color"]};
    font-family: "Noto Sans Devanagari", "Lohit Devanagari", "Noto Sans", system-ui, -apple-system, sans-serif;
    font-size: 10pt;
    line-height: 1.5;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}

  /* Repeating Center Page Watermark (Logo + Diagonal Tilted Text right below) */
  .watermark-layer {{
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    display: table;
    pointer-events: none;
    z-index: 0;
  }}

  .watermark-inner {{
    display: table-cell;
    vertical-align: middle;
    text-align: center;
  }}

  .wm-logo-wrap {{
    margin-bottom: 14px;
  }}

  .wm-logo {{
    max-width: 190px;
    max-height: 190px;
    opacity: 0.11;
  }}

  .wm-text {{
    display: inline-block;
    font-size: 31pt;
    font-weight: 800;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: {colors["watermark_color"]};
    opacity: 0.16;
    transform: rotate(-28deg);
    transform-origin: center center;
    max-width: 88%;
    line-height: 1.2;
    margin-top: 8px;
  }}

  /* Foreground content container */
  .page-container {{
    position: relative;
    z-index: 2;
    max-width: 840px;
    margin: 0 auto;
    padding: 4px 2px 14px 2px;
  }}

  /* Pro Test-Series Top Header Bar (WeasyPrint-safe 3-cell table) */
  .pro-header {{
    border: 2px solid {colors["accent_color"]};
    border-top: 6px solid {colors["header_color"]};
    border-radius: 10px;
    background: #F8FAFC;
    padding: 11px 13px;
    margin-bottom: 13px;
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  .header-table {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
  }}

  .logo-cell {{
    width: 78px;
    text-align: center;
    vertical-align: middle;
  }}

  .brand-logo {{
    max-width: 70px;
    max-height: 70px;
    width: auto;
    height: auto;
    border-radius: 6px;
  }}

  .logo-spacer {{
    width: 70px;
    height: 1px;
  }}

  .header-center-cell {{
    text-align: center;
    vertical-align: middle;
    padding: 0 8px;
  }}

  .header-banner {{
    font-size: 11.2pt;
    font-weight: 800;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: {colors["header_color"]};
    margin: 0 0 4px 0;
  }}

  .doc-title {{
    font-size: 16pt;
    font-weight: 800;
    color: {colors["title_color"]};
    margin: 0;
    line-height: 1.28;
  }}

  .meta-bar {{
    margin-top: 9px;
    padding-top: 7px;
    border-top: 1px dashed #CBD5E1;
    text-align: center;
    font-size: 8.6pt;
    font-weight: 600;
    color: #475569;
  }}

  /* Personal Revision Summary Banner */
  .revision-banner {{
    border: 1.5px solid #F59E0B;
    background: #FFFBEB;
    border-radius: 8px;
    padding: 9px 12px;
    margin-bottom: 12px;
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  .rev-badge {{
    display: inline-block;
    background: #D97706;
    color: #FFFFFF;
    font-size: 7.8pt;
    font-weight: 800;
    letter-spacing: 0.05em;
    padding: 2px 8px;
    border-radius: 4px;
    margin-bottom: 6px;
  }}

  .rev-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 9pt;
    color: #78350F;
  }}

  .rev-table td {{
    padding: 2px 8px 2px 0;
    vertical-align: top;
  }}

  /* Question Cards & WeasyPrint Strict Page-Break Protection */
  .q-card, .exp-card, .split-card {{
    display: block;
    border: 1px solid #CBD5E1;
    border-left: 4px solid {colors["accent_color"]};
    border-radius: 8px;
    background: rgba(255, 255, 255, 0.94);
    padding: 10px 12px;
    margin-bottom: 11px;
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  .q-card-compact {{
    padding: 9px 11px;
    margin-bottom: 9px;
  }}

  .q-head-table {{
    width: 100%;
    border-collapse: collapse;
    margin-bottom: 7px;
  }}

  .q-num-cell {{
    width: 44px;
    vertical-align: top;
    padding-right: 7px;
    padding-top: 1px;
  }}

  .q-stem-cell {{
    vertical-align: top;
  }}

  .q-num {{
    display: inline-block;
    background: {colors["header_color"]};
    color: #FFFFFF;
    font-weight: 800;
    font-size: 8.8pt;
    padding: 2px 7px;
    border-radius: 5px;
    white-space: nowrap;
  }}

  .q-stem {{
    font-size: 10.4pt;
    font-weight: 700;
    color: {colors["question_color"]};
    line-height: 1.48;
  }}

  .q-status-row {{
    margin: 0 0 7px 0;
  }}

  .status-pill {{
    display: inline-block;
    font-size: 8pt;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 999px;
  }}

  .status-wrong {{
    background: #FEE2E2;
    color: #991B1B;
    border: 1px solid #FCA5A5;
  }}

  .status-skip {{
    background: #FEF3C7;
    color: #92400E;
    border: 1px solid #FCD34D;
  }}

  /* Options: Table 2-column & Stacked Block Variants (Zero WeasyPrint Flex Glitches) */
  .options-table {{
    width: 100%;
    border-collapse: separate;
    border-spacing: 6px 5px;
    margin: 0 -6px 7px -6px;
    table-layout: fixed;
  }}

  .opt-col {{
    width: 50%;
    vertical-align: top;
    padding: 0;
  }}

  .options-stack {{
    display: block;
    margin-bottom: 7px;
  }}

  .options-stack .opt-item {{
    margin-bottom: 5px;
  }}

  .options-stack .opt-item:last-child {{
    margin-bottom: 0;
  }}

  .opt-item {{
    display: block;
    border: 1px solid #E2E8F0;
    background: #F8FAFC;
    color: {colors["option_color"]};
    border-radius: 6px;
    padding: 5px 8px;
    font-size: 9.4pt;
    line-height: 1.42;
  }}

  .opt-badge {{
    font-weight: 800;
    color: {colors["title_color"]};
  }}

  .opt-correct {{
    background: #DCFCE7;
    border: 1.5px solid {colors["answer_color"]};
    color: {colors["answer_color"]};
    font-weight: 700;
  }}

  .opt-correct .opt-badge {{
    color: {colors["answer_color"]};
  }}

  .opt-wrong {{
    background: #FEE2E2;
    border: 1.5px solid #DC2626;
    color: #991B1B;
  }}

  .opt-tag {{
    display: inline-block;
    font-size: 7.5pt;
    font-weight: 800;
    padding: 1px 5px;
    border-radius: 4px;
    margin-left: 4px;
    vertical-align: middle;
  }}

  .tag-ok {{
    background: {colors["answer_color"]};
    color: #FFFFFF;
  }}

  .tag-err {{
    background: #DC2626;
    color: #FFFFFF;
  }}

  /* Answer Bar & Detailed Explanation Box */
  .answer-bar {{
    display: block;
    background: #ECFDF5;
    border: 1px solid {colors["answer_color"]};
    border-radius: 6px;
    padding: 5px 9px;
    margin-bottom: 7px;
    font-size: 9.4pt;
  }}

  .answer-label {{
    font-weight: 800;
    color: {colors["answer_color"]};
  }}

  .answer-value {{
    font-weight: 700;
    color: #064E3B;
  }}

  .explanation-box {{
    display: block;
    background: #F1F5F9;
    border-left: 3.5px solid {colors["accent_color"]};
    border-radius: 0 6px 6px 0;
    padding: 6px 9px;
  }}

  .exp-title {{
    font-size: 8.3pt;
    font-weight: 800;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: {colors["accent_color"]};
    margin-bottom: 3px;
  }}

  .exp-body {{
    font-size: 9.2pt;
    color: #1E293B;
    line-height: 1.48;
  }}

  .exp-divider {{
    height: 1px;
    background: #CBD5E1;
    margin: 5px 0;
  }}

  /* Type 1: Test Series Mode Part 2 (Answer Key Table + Explanations) */
  .page-break-section {{
    page-break-before: always;
    break-before: page;
  }}

  .section-heading {{
    font-size: 12pt;
    font-weight: 800;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: {colors["header_color"]};
    border-bottom: 2px solid {colors["accent_color"]};
    padding-bottom: 4px;
    margin-bottom: 10px;
    break-after: avoid;
    page-break-after: avoid;
  }}

  .ans-key-table {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    margin-bottom: 14px;
    background: rgba(255, 255, 255, 0.94);
  }}

  .ak-cell {{
    border: 1px solid #CBD5E1;
    padding: 5px 6px;
    text-align: center;
    font-size: 9.2pt;
  }}

  .ak-q {{
    font-weight: 700;
    color: {colors["title_color"]};
    margin-right: 4px;
  }}

  .ak-a {{
    font-weight: 800;
    color: {colors["answer_color"]};
  }}

  .ak-empty {{
    background: #F8FAFC;
  }}

  .exp-card-head {{
    margin-bottom: 6px;
    font-size: 9.6pt;
    line-height: 1.45;
  }}

  /* Type 4: 2-Column Side-by-Side Layout (Left ~52% Q+Opts | Right ~48% Ans+Exp) */
  .split-header-table {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    margin-bottom: 8px;
    border-radius: 6px;
    overflow: hidden;
  }}

  .split-hdr-left, .split-hdr-right {{
    background: {colors["header_color"]};
    color: #FFFFFF;
    font-size: 8.8pt;
    font-weight: 800;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    padding: 6px 10px;
  }}

  .split-hdr-left {{
    width: 52%;
    border-right: 1px solid rgba(255, 255, 255, 0.3);
  }}

  .split-hdr-right {{
    width: 48%;
  }}

  .split-card {{
    padding: 0;
    overflow: hidden;
  }}

  .split-q-table {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  .split-q-table tr {{
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  .split-left {{
    width: 52%;
    vertical-align: top;
    padding: 9px 10px;
    border-right: 1.5px solid #CBD5E1;
  }}

  .split-right {{
    width: 48%;
    vertical-align: top;
    padding: 9px 10px;
    background: #FAFBFD;
  }}

  /* Screen-only footer mirror (WeasyPrint renders @page bottom margin boxes on every PDF page) */
  .screen-footer {{
    margin-top: 20px;
    padding-top: 10px;
    border-top: 1.5px solid #CBD5E1;
    font-size: 9pt;
    font-weight: 600;
    color: {colors["footer_color"]};
  }}

  .screen-footer table {{
    width: 100%;
    border-collapse: collapse;
  }}

  @media print {{
    .screen-footer {{
      display: none;
    }}
    .page-container {{
      max-width: 100%;
      padding: 0;
    }}
  }}
</style>
</head>
<body>
  {watermark_layer_html}
  <main class="page-container">
    <header class="pro-header">
      <table class="header-table">
        <tbody>
          <tr>
            <td class="logo-cell">{left_logo_html}</td>
            <td class="header-center-cell">
              <div class="header-banner">{header_text}</div>
              <h1 class="doc-title">{doc_title}</h1>
            </td>
            <td class="logo-cell">{right_logo_html}</td>
          </tr>
        </tbody>
      </table>
      {f'<div class="meta-bar">{meta_strip}</div>' if meta_strip else ''}
    </header>

    {revision_banner_html}

    {content_html}

    <footer class="screen-footer">
      <table><tbody><tr>
        <td>{_h(footer_text)}</td>
        <td style="text-align:right;">Generated: {_h(generated_ist)}</td>
      </tr></tbody></table>
    </footer>
  </main>
</body>
</html>"""


# =============================================================================
# 4. CORE FILE GENERATORS (HTML, PDF, BUNDLE & PERSONAL REVISION PDF)
# =============================================================================

def _make_safe_output_path(prefix: str, ext: str, output_path: Path | str | None = None) -> Path:
    if output_path is not None:
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    settings.TMP_DIR.mkdir(parents=True, exist_ok=True)
    safe_prefix = re.sub(r"[^A-Za-z0-9_\-]+", "_", prefix).strip("_")[:48] or "quiz_notes"
    return settings.TMP_DIR / f"{safe_prefix}_{secrets.token_hex(4)}.{ext.lstrip('.')}"


def _build_quiz_meta_strip(quiz: dict[str, Any]) -> list[str]:
    qid = str(quiz.get("quiz_id") or "").strip()
    subject = str(quiz.get("subject") or "General").strip()
    topic = str(quiz.get("topic") or "Mixed").strip()
    total_q = len(quiz.get("questions") or [])
    neg = float(quiz.get("negative_marking", 0.0))
    meta = [
        f"Quiz ID: {qid}" if qid else "",
        f"Subject: {subject}",
        f"Topic: {topic}",
        f"Total Questions: {total_q}",
        f"Negative Marking: -{neg:g}" if neg > 0 else "No Negative Marking",
    ]
    return [m for m in meta if m]


def generate_quiz_notes_html(
    quiz: dict[str, Any],
    preset: dict[str, Any] | None = None,
    output_path: Path | str | None = None,
) -> Path:
    """Generate a self-contained Pro Test-Series `.html` notes file (offline ready)."""
    questions = list(quiz.get("questions") or [])
    if not questions:
        raise ValueError("Cannot generate HTML notes for a quiz with zero questions.")

    html_content = _build_pro_document_html(
        title=str(quiz.get("title") or "Quiz Explanation Notes"),
        subtitle_meta=_build_quiz_meta_strip(quiz),
        questions=questions,
        preset=preset,
        is_revision=False,
    )
    out = _make_safe_output_path(f"notes_{quiz.get('quiz_id', 'quiz')}", "html", output_path)
    out.write_text(html_content, encoding="utf-8")
    return out


def generate_quiz_notes_pdf(
    quiz: dict[str, Any],
    preset: dict[str, Any] | None = None,
    output_path: Path | str | None = None,
) -> Path:
    """Render a Pro Test-Series `.pdf` notes file via WeasyPrint with Hindi/English shaping."""
    questions = list(quiz.get("questions") or [])
    if not questions:
        raise ValueError("Cannot generate PDF notes for a quiz with zero questions.")

    html_content = _build_pro_document_html(
        title=str(quiz.get("title") or "Quiz Explanation Notes"),
        subtitle_meta=_build_quiz_meta_strip(quiz),
        questions=questions,
        preset=preset,
        is_revision=False,
    )
    out = _make_safe_output_path(f"notes_{quiz.get('quiz_id', 'quiz')}", "pdf", output_path)
    WeasyHTML(string=html_content, base_url=str(settings.BASE_DIR)).write_pdf(str(out))
    return out


def generate_quiz_notes_bundle(
    quiz: dict[str, Any],
    preset: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Generate BOTH `.pdf` and `.html` from the exact same rendered Pro HTML template."""
    questions = list(quiz.get("questions") or [])
    if not questions:
        raise ValueError("Cannot generate notes bundle for a quiz with zero questions.")

    html_content = _build_pro_document_html(
        title=str(quiz.get("title") or "Quiz Explanation Notes"),
        subtitle_meta=_build_quiz_meta_strip(quiz),
        questions=questions,
        preset=preset,
        is_revision=False,
    )
    qid = str(quiz.get("quiz_id") or "quiz")
    html_out = _make_safe_output_path(f"notes_{qid}", "html")
    pdf_out = _make_safe_output_path(f"notes_{qid}", "pdf")

    html_out.write_text(html_content, encoding="utf-8")
    WeasyHTML(string=html_content, base_url=str(settings.BASE_DIR)).write_pdf(str(pdf_out))
    return pdf_out, html_out


def generate_personal_revision_pdf(
    user_name: str,
    quiz_title: str,
    wrong_questions_list: list[dict[str, Any]],
    preset: dict[str, Any] | None = None,
    *,
    attempt: dict[str, Any] | None = None,
    output_path: Path | str | None = None,
) -> Path:
    """
    Generate a clean Personal Revision Notes PDF file (NOT plain text) containing ONLY
    the questions the user answered wrong or skipped, with their choice, correct answer,
    and detailed explanation.
    """
    if not wrong_questions_list:
        raise ValueError("No wrong or skipped questions provided for Personal Revision PDF.")

    score_line = ""
    if attempt:
        f_score = attempt.get("final_score", 0)
        m_score = attempt.get("max_score", attempt.get("total_questions", 0))
        acc = attempt.get("accuracy", 0.0)
        wrong_c = attempt.get("wrong_count", 0)
        skip_c = attempt.get("skipped_count", 0)
        score_line = f"Score: {f_score}/{m_score} | Accuracy: {acc:.1f}% | Wrong: {wrong_c}, Skipped: {skip_c}"

    rev_preset = dict(preset or {})
    rev_preset["title"] = f"Personal Revision Notes — {quiz_title}"

    meta_items = [
        f"Student: {user_name}",
        f"Wrong & Skipped Questions: {len(wrong_questions_list)}",
    ]
    if attempt and attempt.get("quiz_id"):
        meta_items.insert(0, f"Quiz ID: {attempt['quiz_id']}")

    html_content = _build_pro_document_html(
        title=f"Personal Revision Notes — {quiz_title}",
        subtitle_meta=meta_items,
        questions=wrong_questions_list,
        preset=rev_preset,
        is_revision=True,
        student_banner={
            "user_name": user_name,
            "count": len(wrong_questions_list),
            "score_line": score_line,
        },
    )

    out = _make_safe_output_path(f"revision_{user_name}", "pdf", output_path)
    WeasyHTML(string=html_content, base_url=str(settings.BASE_DIR)).write_pdf(str(out))
    return out


def generate_revision_notes_pdf(
    *,
    quiz: dict[str, Any],
    wrong_or_skipped: list[dict[str, Any]],
    user_name: str,
    attempt: dict[str, Any] | None = None,
    preset: dict[str, Any] | None = None,
) -> Path:
    """Compatibility wrapper invoked by handlers/live_quiz.py."""
    return generate_personal_revision_pdf(
        user_name=user_name,
        quiz_title=str(quiz.get("title") or quiz.get("quiz_id") or "Quiz"),
        wrong_questions_list=wrong_or_skipped,
        preset=preset,
        attempt=attempt,
    )


# =============================================================================
# 5. FULL CUSTOMIZATION UI (BUTTONS + TYPED TEXT + HEX COLOR + 4 LAYOUT TYPES)
#    Typed text / Hex color codes ALWAYS take priority over quick-pick buttons.
# =============================================================================

async def _is_authorized(user_id: int) -> bool:
    if int(user_id) == settings.OWNER_ID:
        return True
    return await db.is_user_authorized(int(user_id))


async def _load_customizer_draft(user_id: int, quiz_id: str | None) -> dict[str, Any]:
    preset = await db.get_default_pdf_preset(user_id)
    if preset is None and user_id != settings.OWNER_ID:
        preset = await db.get_default_pdf_preset(settings.OWNER_ID)

    quiz = await db.get_quiz(quiz_id) if quiz_id else None
    merged = _merge_preset(quiz, preset)
    merged["quiz_id"] = quiz["quiz_id"] if quiz else None
    merged["quiz_title_orig"] = quiz["title"] if quiz else ""
    return merged


def _render_customizer_dashboard(draft: dict[str, Any], notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
    colors = draft["colors"]
    qid = draft.get("quiz_id")
    layout_key = _normalize_layout_type(draft.get("pdf_layout_type", DEFAULT_PDF_LAYOUT_TYPE))
    layout_label = PDF_LAYOUT_META[layout_key]["short"]

    quiz_line = (
        f"🆔 <b>Active Quiz:</b> <code>{_h(qid)}</code> — {_h(draft.get('quiz_title_orig', ''))}\n"
        if qid
        else "🆔 <b>Mode:</b> Global Default PDF Branding Preset\n"
    )
    notice_block = f"✅ <i>{_h(notice)}</i>\n\n" if notice else ""

    text = (
        f"{notice_block}"
        "🎨 <b>Pro Test-Series PDF &amp; HTML Customizer</b>\n"
        f"{quiz_line}"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📐 <b>PDF Layout Type:</b> <code>{_h(layout_label)}</code>\n"
        f"🖼 <b>Left Logo:</b> {'✅ Set' if draft.get('left_logo') else '❌ None'} | "
        f"<b>Right Logo:</b> {'✅ Set' if draft.get('right_logo') else '❌ None'}\n"
        f"💧 <b>Watermark Logo:</b> {'✅ Set' if draft.get('watermark_logo') else '❌ None'}\n"
        f"🏷 <b>Header:</b> {_h(draft.get('header') or '—')}\n"
        f"📝 <b>Title:</b> {_h(draft.get('title') or '—')}\n"
        f"↗️ <b>Diagonal Watermark Text:</b> {_h(draft.get('watermark_text') or '—')}\n"
        f"📌 <b>Footer:</b> {_h(draft.get('footer') or '—')}\n\n"
        "<b>Hex Colors:</b>\n"
        f"• Header: <code>{_h(colors['header_color'])}</code> | Title: <code>{_h(colors['title_color'])}</code>\n"
        f"• Watermark: <code>{_h(colors['watermark_color'])}</code> | Footer: <code>{_h(colors['footer_color'])}</code>\n"
        f"• Accent: <code>{_h(colors['accent_color'])}</code> | Answer: <code>{_h(colors['answer_color'])}</code>\n\n"
        "<i>Tap any button below to customize via quick presets OR typed custom text / Hex codes:</i>"
    )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(f"📐 PDF Layout Type ({layout_label})", callback_data="pdfm:field:pdf_layout_type"),
        ],
        [
            InlineKeyboardButton("🖼 Left Logo", callback_data="pdfm:field:left_logo"),
            InlineKeyboardButton("🖼 Right Logo", callback_data="pdfm:field:right_logo"),
            InlineKeyboardButton("💧 WM Logo", callback_data="pdfm:field:watermark_logo"),
        ],
        [
            InlineKeyboardButton("🏷 Header Text", callback_data="pdfm:field:header"),
            InlineKeyboardButton("📝 Title Text", callback_data="pdfm:field:title"),
        ],
        [
            InlineKeyboardButton("↗️ Watermark Text", callback_data="pdfm:field:watermark_text"),
            InlineKeyboardButton("📌 Footer Text", callback_data="pdfm:field:footer"),
        ],
        [
            InlineKeyboardButton("🎨 Header Color", callback_data="pdfm:field:color_header_color"),
            InlineKeyboardButton("🎨 Title Color", callback_data="pdfm:field:color_title_color"),
        ],
        [
            InlineKeyboardButton("🎨 Watermark Color", callback_data="pdfm:field:color_watermark_color"),
            InlineKeyboardButton("🎨 Footer Color", callback_data="pdfm:field:color_footer_color"),
        ],
        [
            InlineKeyboardButton("🎨 Accent Color", callback_data="pdfm:field:color_accent_color"),
            InlineKeyboardButton("🎨 Answer Color", callback_data="pdfm:field:color_answer_color"),
        ],
        [
            InlineKeyboardButton("💾 Save Customize PDF", callback_data="pdfm:act:save_default"),
        ],
    ]

    if qid:
        rows.append(
            [InlineKeyboardButton("🎨 Custom Explanation Notes PDF", callback_data="pdfm:act:export_now")]
        )
        rows.append(
            [InlineKeyboardButton("⬅️ Back to Quiz Dashboard", callback_data="pdfm:act:back_dash")]
        )
    else:
        rows.append([InlineKeyboardButton("❌ Close Customizer", callback_data="pdfm:act:close")])

    return text, InlineKeyboardMarkup(rows)


async def _edit_or_reply(update: Update, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    if update.effective_message:
        await update.effective_message.reply_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


async def cmd_pdf_customizer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Command entrypoint: /pdfstudio [QUIZ_ID] or /pdfpreset [QUIZ_ID]."""
    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None:
        return ConversationHandler.END

    if not await _is_authorized(user.id):
        if update.effective_chat and update.effective_chat.type == ChatType.PRIVATE:
            await msg.reply_text("🔒 Access restricted to authorized users.")
        return ConversationHandler.END

    qid = context.args[0].strip().upper() if context.args else None
    if qid and await db.get_quiz(qid) is None:
        await msg.reply_text(f"❌ Quiz <code>{_h(qid)}</code> not found.", parse_mode=ParseMode.HTML)
        return ConversationHandler.END

    draft = await _load_customizer_draft(user.id, qid)
    context.user_data["pdfm_draft"] = draft
    text, markup = _render_customizer_dashboard(draft)
    await msg.reply_text(text=text, reply_markup=markup, parse_mode=ParseMode.HTML)
    return STATE_PDFM_DASHBOARD


async def cb_pdfm_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Callback entrypoint supporting BOTH:
      - `pdfm:open:<quiz_id>` (from Post-Creation Dashboard, /start, or direct customizer link)
      - `pdfm:save_preset:<quiz_id>` (from Post-Creation Dashboard Save Customize PDF Preset button)
    """
    query = update.callback_query
    user = update.effective_user
    if query is None or not query.data or user is None:
        return ConversationHandler.END

    if not await _is_authorized(user.id):
        await query.answer("🔒 Restricted to authorized users.", show_alert=True)
        return ConversationHandler.END

    parts = query.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else "open"
    raw_qid = parts[2].strip() if len(parts) == 3 else ""
    qid = raw_qid.upper() if raw_qid and raw_qid.lower() != "none" else None

    draft = await _load_customizer_draft(user.id, qid)
    context.user_data["pdfm_draft"] = draft

    if action == "save_preset":
        await query.answer("Loaded preset editor (includes PDF Layout Type)!")
        text, markup = _render_customizer_dashboard(
            draft,
            notice="Adjust Layout Type, Logos, Text, or Hex Colors below, then tap 💾 Save Customize PDF!",
        )
    else:
        await query.answer()
        text, markup = _render_customizer_dashboard(draft)

    await _edit_or_reply(update, text, reply_markup=markup)
    return STATE_PDFM_DASHBOARD


async def cb_pdfm_select_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Show Quick-Pick Buttons (4 PDF Layout Types / Hex Color Palette / Text Presets / Media Clear) + Typed Text Priority prompt."""
    query = update.callback_query
    if query is None or not query.data:
        return STATE_PDFM_DASHBOARD
    await query.answer()

    draft = context.user_data.get("pdfm_draft")
    if not draft:
        await _edit_or_reply(update, "⚠️ PDF customizer session expired. Run /pdfstudio again.")
        return ConversationHandler.END

    field_key = query.data.split(":", 2)[2]
    if field_key not in PDFM_FIELDS_META:
        return STATE_PDFM_DASHBOARD

    draft["editing_field"] = field_key
    label, kind = PDFM_FIELDS_META[field_key]
    rows: list[list[InlineKeyboardButton]] = []

    if kind == "layout":
        current_layout = _normalize_layout_type(draft.get("pdf_layout_type", DEFAULT_PDF_LAYOUT_TYPE))
        for lkey in VALID_PDF_LAYOUT_TYPES:
            meta = PDF_LAYOUT_META[lkey]
            mark = "✅ " if lkey == current_layout else ""
            rows.append([InlineKeyboardButton(f"{mark}{meta['short']}", callback_data=f"pdfm:val:{lkey}")])
        prompt = (
            "📐 <b>Select PDF Layout Type</b>\n\n"
            f"1️⃣ <b>Test Series Mode</b> (<code>test_series</code>)\n"
            f"   <i>{PDF_LAYOUT_META['test_series']['desc']}</i>\n\n"
            f"2️⃣ <b>Only Highlighted Option</b> (<code>highlight_only</code>)\n"
            f"   <i>{PDF_LAYOUT_META['highlight_only']['desc']}</i>\n\n"
            f"3️⃣ <b>Answer &amp; Explanation Below Question</b> (<code>inline_full</code>)\n"
            f"   <i>{PDF_LAYOUT_META['inline_full']['desc']}</i>\n\n"
            f"4️⃣ <b>2-Column Question | Answer &amp; Explanation</b> (<code>two_column_split</code>)\n"
            f"   <i>{PDF_LAYOUT_META['two_column_split']['desc']}</i>\n\n"
            "Tap a button below <b>OR type 1, 2, 3, 4 / layout name</b>:\n"
            "<i>⚡ Typed text always takes priority over buttons!</i>"
        )
    elif kind == "color":
        color_key = field_key.removeprefix("color_")
        palette = COLOR_PALETTE_CHOICES.get(color_key, COLOR_PALETTE_CHOICES["accent_color"])
        for i in range(0, len(palette), 2):
            rows.append(
                [
                    InlineKeyboardButton(name, callback_data=f"pdfm:val:{hex_code}")
                    for name, hex_code in palette[i : i + 2]
                ]
            )
        prompt = (
            f"🎨 <b>Select {_h(label)}</b>\n\n"
            "Tap a color button below <b>OR type any custom Hex Color Code</b> (e.g., <code>#1E3A8A</code>).\n"
            "<i>⚡ Typed Hex code always takes priority!</i>"
        )
    elif kind == "media":
        rows.append([InlineKeyboardButton("🗑 Remove / Clear Logo", callback_data="pdfm:val:__clear__")])
        prompt = (
            f"🖼 <b>Set {_h(label)}</b>\n\n"
            "• <b>Upload a Photo / PNG / JPG image</b> directly here, <b>OR</b>\n"
            "• <b>Paste a direct HTTPS Image URL</b>, <b>OR</b>\n"
            "• Type <code>none</code> / tap Clear to remove."
        )
    else:
        presets = TEXT_QUICK_PRESETS.get(field_key, [])
        for idx, preset_val in enumerate(presets):
            rows.append([InlineKeyboardButton(preset_val[:42], callback_data=f"pdfm:preset:{idx}")])
        rows.append([InlineKeyboardButton("🗑 Clear Text", callback_data="pdfm:val:__clear__")])
        prompt = (
            f"✏️ <b>Edit {_h(label)}</b>\n\n"
            "Tap a quick preset button below <b>OR type your own custom text</b> (Hindi or English).\n"
            "<i>⚡ Typed text always takes priority over buttons!</i>"
        )

    rows.append([InlineKeyboardButton("⬅️ Back to Customizer", callback_data="pdfm:act:back")])
    await _edit_or_reply(update, prompt, reply_markup=InlineKeyboardMarkup(rows))
    return STATE_PDFM_EDIT


async def handle_pdfm_apply_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Apply either a button selection OR typed custom text / layout name / Hex color / uploaded logo image.
    Typed text ALWAYS takes priority.
    """
    draft = context.user_data.get("pdfm_draft")
    if not draft:
        await _edit_or_reply(update, "⚠️ Session expired. Run /pdfstudio again.")
        return ConversationHandler.END

    field_key = draft.get("editing_field")
    if not field_key or field_key not in PDFM_FIELDS_META:
        return STATE_PDFM_DASHBOARD

    label, kind = PDFM_FIELDS_META[field_key]
    notice = f"Updated {label}"

    # PRIORITY 1: Genuine user message (Typed Text / Layout Choice / Hex Code / Uploaded Image)
    if update.callback_query is None and update.effective_message is not None:
        msg = update.effective_message
        typed_raw = _typed_text(update)

        if kind == "layout":
            parsed_layout = parse_layout_type_input(typed_raw)
            if parsed_layout is None:
                await msg.reply_text(
                    "⚠️ Invalid layout type. Type <code>1</code> (test_series), <code>2</code> (highlight_only), "
                    "<code>3</code> (inline_full), or <code>4</code> (two_column_split), or tap a button.",
                    parse_mode=ParseMode.HTML,
                )
                return STATE_PDFM_EDIT
            draft["pdf_layout_type"] = parsed_layout
            notice = f"Layout set to {PDF_LAYOUT_META[parsed_layout]['short']}"

        elif kind == "media":
            if msg.photo or msg.document:
                LOGO_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
                file_id = msg.photo[-1].file_id if msg.photo else msg.document.file_id
                orig = msg.document.file_name if (msg.document and msg.document.file_name) else "logo.png"
                ext = Path(orig).suffix.lower() or ".png"
                saved_path = LOGO_STORAGE_DIR / f"{field_key}_{secrets.token_hex(4)}{ext}"
                tg_file = await context.bot.get_file(file_id)
                await tg_file.download_to_drive(custom_path=str(saved_path))
                draft[field_key] = str(saved_path)
            elif typed_raw is not None:
                if typed_raw.lower() in {"none", "clear", "remove", "-"}:
                    draft[field_key] = None
                elif typed_raw.startswith(("http://", "https://")):
                    draft[field_key] = typed_raw
                else:
                    await msg.reply_text(
                        "⚠️ Send an image file/photo, a valid <code>https://...</code> image URL, or <code>none</code>.",
                        parse_mode=ParseMode.HTML,
                    )
                    return STATE_PDFM_EDIT
            else:
                await msg.reply_text("⚠️ Please send a photo, image URL, or type <code>none</code>.", parse_mode=ParseMode.HTML)
                return STATE_PDFM_EDIT

        elif kind == "color":
            raw = typed_raw or ""
            if not HEX_COLOR_RE.match(raw):
                await msg.reply_text(
                    "⚠️ Invalid Hex Color Code. Example: <code>#1E3A8A</code> or <code>#065F46</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return STATE_PDFM_EDIT
            hex_val = (raw if raw.startswith("#") else f"#{raw}").upper()
            color_key = field_key.removeprefix("color_")
            draft["colors"][color_key] = hex_val
            notice = f"Set {color_key} to {hex_val}"

        else:
            raw = typed_raw or ""
            draft[field_key] = "" if raw.lower() in {"none", "clear", "-"} else raw

    # PRIORITY 2: Quick-pick button callback
    elif update.callback_query and update.callback_query.data:
        query = update.callback_query
        await query.answer()
        data = query.data

        if data.startswith("pdfm:preset:"):
            idx_str = data.split(":", 2)[2]
            presets = TEXT_QUICK_PRESETS.get(field_key, [])
            if idx_str.isdigit() and 0 <= int(idx_str) < len(presets):
                chosen = presets[int(idx_str)]
                if field_key == "title" and chosen == "Use Quiz Title Automatically":
                    draft["title"] = draft.get("quiz_title_orig") or ""
                else:
                    draft[field_key] = chosen
        elif data.startswith("pdfm:val:"):
            val = data.split(":", 2)[2]
            if kind == "layout":
                parsed_layout = _normalize_layout_type(val)
                draft["pdf_layout_type"] = parsed_layout
                notice = f"Layout set to {PDF_LAYOUT_META[parsed_layout]['short']}"
            elif kind == "color":
                color_key = field_key.removeprefix("color_")
                draft["colors"][color_key] = _normalize_hex(val, DEFAULT_PDF_COLORS[color_key])
                notice = f"Set {color_key} to {draft['colors'][color_key]}"
            elif kind == "media":
                draft[field_key] = None if val == "__clear__" else val
            else:
                draft[field_key] = "" if val == "__clear__" else val

    draft.pop("editing_field", None)
    text, markup = _render_customizer_dashboard(draft, notice=notice)
    await _edit_or_reply(update, text, reply_markup=markup)
    return STATE_PDFM_DASHBOARD


async def cb_pdfm_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle Save Customize PDF, Custom Explanation Notes PDF export, and Back to Dashboard."""
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    if query is None or not query.data or user is None or chat is None:
        return ConversationHandler.END

    action = query.data.split(":", 2)[2]
    draft = context.user_data.get("pdfm_draft")

    if action == "close":
        await query.answer("Closed")
        context.user_data.pop("pdfm_draft", None)
        await _edit_or_reply(update, "✅ PDF Customizer closed.")
        return ConversationHandler.END

    if not draft:
        await query.answer("Session expired.", show_alert=True)
        return ConversationHandler.END

    if action == "back":
        await query.answer()
        draft.pop("editing_field", None)
        text, markup = _render_customizer_dashboard(draft)
        await _edit_or_reply(update, text, reply_markup=markup)
        return STATE_PDFM_DASHBOARD

    if action == "back_dash":
        await query.answer()
        qid = draft.get("quiz_id")
        context.user_data.pop("pdfm_draft", None)
        if qid:
            quiz = await db.get_quiz(qid)
            if quiz:
                from handlers.quiz_creator import send_post_creation_dashboard

                await send_post_creation_dashboard(update, context, quiz, edit_existing=True)
                return ConversationHandler.END
        await _edit_or_reply(update, "✅ Returned from PDF Customizer.")
        return ConversationHandler.END

    # Action 1: Save Customize PDF -> saves layout type + branding as default preset in MongoDB
    if action == "save_default":
        await query.answer("Saving default PDF preset to MongoDB...")
        target_owner = settings.OWNER_ID if db.is_owner(user.id) else user.id
        layout_key = _normalize_layout_type(draft.get("pdf_layout_type", DEFAULT_PDF_LAYOUT_TYPE))
        saved = await db.save_pdf_preset(
            owner_id=target_owner,
            name=draft.get("name") or "Owner Pro Test-Series Theme",
            left_logo=draft.get("left_logo"),
            right_logo=draft.get("right_logo"),
            header=draft.get("header", ""),
            title=draft.get("title", ""),
            watermark_logo=draft.get("watermark_logo"),
            watermark_text=draft.get("watermark_text", ""),
            footer=draft.get("footer", ""),
            colors=draft.get("colors"),
            pdf_layout_type=layout_key,
            is_default=True,
        )
        text, markup = _render_customizer_dashboard(
            draft,
            notice=f"Saved Default Preset ({saved.get('preset_id')} • {PDF_LAYOUT_META[layout_key]['short']}) in MongoDB!",
        )
        await _edit_or_reply(update, text, reply_markup=markup)
        return STATE_PDFM_DASHBOARD

    # Action 2: Custom Explanation Notes PDF -> applies layout + custom overrides immediately to current quiz (.pdf + .html)
    if action == "export_now":
        qid = draft.get("quiz_id")
        if not qid:
            await query.answer("Open a quiz first (e.g. /pdfstudio QUIZ_ID).", show_alert=True)
            return STATE_PDFM_DASHBOARD

        quiz = await db.get_quiz(qid)
        if not quiz:
            await query.answer("Quiz not found.", show_alert=True)
            return ConversationHandler.END

        layout_key = _normalize_layout_type(draft.get("pdf_layout_type", DEFAULT_PDF_LAYOUT_TYPE))
        layout_short = PDF_LAYOUT_META[layout_key]["short"]

        await query.answer(f"Generating {layout_short} PDF + HTML...")
        status = await context.bot.send_message(
            chat_id=chat.id,
            text=f"🎨 Rendering Custom Pro <b>PDF + HTML</b> notes ({_h(layout_short)}) with WeasyPrint...",
            parse_mode=ParseMode.HTML,
        )

        pdf_path: Path | None = None
        html_path: Path | None = None
        try:
            pdf_path, html_path = await asyncio.to_thread(
                generate_quiz_notes_bundle,
                quiz=quiz,
                preset=draft,
            )
            protect = await db.get_protect_content()
            safe_stem = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(quiz.get("title", "Quiz")))[:45] or qid

            with pdf_path.open("rb") as f_pdf:
                await context.bot.send_document(
                    chat_id=chat.id,
                    document=f_pdf,
                    filename=f"{safe_stem}_{qid}_{layout_key}.pdf",
                    caption=(
                        f"📄 <b>Custom Explanation Notes (PDF)</b>\n"
                        f"📝 {_h(draft.get('title') or quiz['title'])}\n"
                        f"📐 <b>Layout:</b> {_h(layout_short)}\n"
                        f"🆔 Quiz ID: <code>{_h(qid)}</code> • {quiz.get('total_questions', 0)} Questions"
                    ),
                    parse_mode=ParseMode.HTML,
                    protect_content=protect,
                )

            with html_path.open("rb") as f_html:
                await context.bot.send_document(
                    chat_id=chat.id,
                    document=f_html,
                    filename=f"{safe_stem}_{qid}_{layout_key}.html",
                    caption=(
                        f"🌐 <b>Custom Explanation Notes (HTML)</b>\n"
                        f"📝 {_h(draft.get('title') or quiz['title'])} — {_h(layout_short)} (Offline Browser Ready)"
                    ),
                    parse_mode=ParseMode.HTML,
                    protect_content=protect,
                )

            await status.delete()
        except Exception as exc:
            logger.exception("Custom PDF/HTML generation failed for quiz %s", qid)
            await status.edit_text(f"❌ Export failed: {_h(exc)}", parse_mode=ParseMode.HTML)
        finally:
            for p in (pdf_path, html_path):
                if p is not None:
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
        return STATE_PDFM_DASHBOARD

    return STATE_PDFM_DASHBOARD


async def _cmd_cancel_pdfm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("pdfm_draft", None)
    await _edit_or_reply(update, "❌ PDF Customizer cancelled.")
    return ConversationHandler.END


def get_pdf_customizer_handlers() -> list[BaseHandler[Any, Any]]:
    """Return the Pro PDF Customizer ConversationHandler for main.py registration."""
    conv = ConversationHandler(
        entry_points=[
            CommandHandler(["pdfstudio", "pdfpreset", "custompdf"], cmd_pdf_customizer),
            CallbackQueryHandler(cb_pdfm_open, pattern=r"^pdfm:(?:open|save_preset):.+$"),
        ],
        states={
            STATE_PDFM_DASHBOARD: [
                CallbackQueryHandler(cb_pdfm_select_field, pattern=r"^pdfm:field:.+$"),
                CallbackQueryHandler(
                    cb_pdfm_action,
                    pattern=r"^pdfm:act:(?:back|back_dash|save_default|export_now|close)$",
                ),
            ],
            STATE_PDFM_EDIT: [
                CallbackQueryHandler(cb_pdfm_action, pattern=r"^pdfm:act:(?:back|back_dash|close)$"),
                CallbackQueryHandler(handle_pdfm_apply_input, pattern=r"^pdfm:(?:preset|val):.+$"),
                MessageHandler(
                    (filters.TEXT & ~filters.COMMAND) | filters.PHOTO | filters.Document.IMAGE,
                    handle_pdfm_apply_input,
                ),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", _cmd_cancel_pdfm),
            CallbackQueryHandler(cb_pdfm_action, pattern=r"^pdfm:act:close$"),
        ],
        per_message=False,
        per_chat=True,
        per_user=True,
        allow_reentry=True,
        name="pdf_maker_customizer_conv",
    )
    return [conv]
