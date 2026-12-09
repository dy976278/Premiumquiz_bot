"""
utils/pdf_maker.py
Production-ready WeasyPrint PDF + Self-Contained HTML Notes Engine &
Interactive Customization Studio for the Telegram Quiz Bot.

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
from database import DEFAULT_PDF_COLORS, db

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
LOGO_STORAGE_DIR = settings.BASE_DIR / "assets" / "logos"
OPTION_LABELS: tuple[str, ...] = ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J")

HEX_COLOR_RE = re.compile(r"^#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
MAX_LOGO_FETCH_BYTES = 5 * 1024 * 1024  # 5 MB safety limit for remote logo URLs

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
# 1. ASSET & COLOR SANITIZATION HELPERS
# =============================================================================

def _h(value: Any) -> str:
    return html.escape(str(value or ""))


def _normalize_hex(value: str | None, fallback: str) -> str:
    if not value or not isinstance(value, str):
        return fallback
    raw = value.strip()
    if not HEX_COLOR_RE.match(raw):
        return fallback
    return (raw if raw.startswith("#") else f"#{raw}").upper()


def _merge_preset(quiz: dict[str, Any] | None, preset: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve effective branding fields and validated hex palette."""
    p = preset or {}
    raw_colors = p.get("colors") if isinstance(p.get("colors"), dict) else {}
    colors: dict[str, str] = {}
    for key, default_hex in DEFAULT_PDF_COLORS.items():
        # Also allow top-level override like preset["header_color"] if passed flat
        val = raw_colors.get(key) or p.get(key)
        colors[key] = _normalize_hex(val, default_hex)

    quiz_title = (quiz or {}).get("title") or ""
    custom_title = str(p.get("title") or "").strip()
    if not custom_title or custom_title.lower() == "use quiz title automatically":
        resolved_title = quiz_title or "Mock Test Explanation Notes"
    else:
        resolved_title = custom_title

    return {
        "name": str(p.get("name") or "Custom Brand Preset").strip(),
        "left_logo": str(p.get("left_logo") or "").strip() or None,
        "right_logo": str(p.get("right_logo") or "").strip() or None,
        "header": str(p.get("header") or "COMPETITIVE EXAM TEST SERIES").strip(),
        "title": resolved_title,
        "watermark_logo": str(p.get("watermark_logo") or "").strip() or None,
        "watermark_text": str(p.get("watermark_text") or "").strip(),
        "footer": str(p.get("footer") or "Generated via Telegram CBT Quiz Bot").strip(),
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

    # 1. Local filesystem path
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

    # 2. Remote HTTP(S) URL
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


# =============================================================================
# 2. PRO TEST-SERIES HTML BUILDER (SHARED BY .HTML AND WEASYPRINT .PDF)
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
    Build the complete Pro Test-Series HTML5 + Paged CSS document.
    Layout structure:
      - Top Header Bar: Colorful Left Logo | Centered Header Text + Title directly below | Colorful Right Logo
      - Center Page Watermark (repeats on EVERY page): Watermark Logo centered + Diagonal Watermark Text right below
      - Bottom Footer (repeats on EVERY page): Custom Footer text + automatic Page X of Y numbering
      - Strict Content Format per Question: Question -> Options -> Correct Answer -> Detailed Explanation
    """
    cfg = _merge_preset({"title": title}, preset)
    colors = cfg["colors"]

    left_logo_uri = _resolve_image_to_data_uri(cfg["left_logo"])
    right_logo_uri = _resolve_image_to_data_uri(cfg["right_logo"])
    wm_logo_uri = _resolve_image_to_data_uri(cfg["watermark_logo"])

    header_text = _h(cfg["header"])
    doc_title = _h(title if is_revision else cfg["title"])
    wm_text = _h(cfg["watermark_text"])
    footer_text = cfg["footer"]
    footer_css_escaped = _css_string_escape(footer_text)
    generated_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")

    # Left & Right logo slots (preserve balanced symmetry even if only one logo is set)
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

    # Repeating Center Page Watermark (Watermark Logo + Diagonal Tilted Watermark Text right below it)
    watermark_parts: list[str] = []
    if wm_logo_uri:
        watermark_parts.append(f'<img class="wm-logo" src="{wm_logo_uri}" alt="" />')
    if wm_text:
        watermark_parts.append(f'<div class="wm-text">{wm_text}</div>')
    watermark_layer_html = (
        f'<div class="watermark-layer">{"".join(watermark_parts)}</div>'
        if watermark_parts
        else ""
    )

    # Optional Personal Revision Summary Banner
    revision_banner_html = ""
    if is_revision and student_banner:
        stu_name = _h(student_banner.get("user_name", "Student"))
        total_rev = int(student_banner.get("count", len(questions)))
        score_str = _h(student_banner.get("score_line", ""))
        revision_banner_html = f"""
        <div class="revision-banner">
          <div class="rev-badge">PERSONAL REVISION SHEET • WRONG &amp; SKIPPED QUESTIONS ONLY</div>
          <div class="rev-grid">
            <div><strong>Student:</strong> {stu_name}</div>
            <div><strong>Questions to Revise:</strong> {total_rev}</div>
            {f'<div><strong>Performance:</strong> {score_str}</div>' if score_str else ''}
            <div><strong>Generated:</strong> {_h(generated_ist)}</div>
          </div>
        </div>
        """

    # Build strict Question -> Options -> Correct Answer -> Detailed Explanation blocks
    cards_html: list[str] = []
    for idx, q in enumerate(questions, start=1):
        q_text = _format_multiline_html(str(q.get("question") or q.get("q") or ""))
        options = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
        if not q_text or not options:
            continue

        try:
            correct_idx = int(q.get("correct_index", q.get("ans", 0)))
        except (TypeError, ValueError):
            correct_idx = 0
        if not (0 <= correct_idx < len(options)):
            correct_idx = 0

        selected_idx = q.get("selected_index")
        if selected_idx is not None:
            try:
                selected_idx = int(selected_idx)
            except (TypeError, ValueError):
                selected_idx = None

        status_raw = str(q.get("status") or "").lower().strip()
        status_pill_html = ""
        if is_revision:
            if status_raw == "wrong" or (selected_idx is not None and selected_idx != correct_idx):
                sel_lbl = (
                    OPTION_LABELS[selected_idx]
                    if (selected_idx is not None and 0 <= selected_idx < len(OPTION_LABELS))
                    else "?"
                )
                status_pill_html = f'<span class="status-pill status-wrong">Your Answer: ({sel_lbl}) • Wrong</span>'
            else:
                status_pill_html = '<span class="status-pill status-skip">Status: Skipped / Unattempted</span>'

        # 1. Options List
        opt_rows: list[str] = []
        for oi, opt_val in enumerate(options):
            lbl = OPTION_LABELS[oi] if oi < len(OPTION_LABELS) else str(oi + 1)
            cls = "opt-item"
            tag = ""
            if oi == correct_idx:
                cls += " opt-correct"
                tag = ' <span class="opt-tag tag-ok">✓ Correct</span>'
            elif is_revision and selected_idx is not None and oi == selected_idx:
                cls += " opt-wrong"
                tag = ' <span class="opt-tag tag-err">✗ Your Choice</span>'

            opt_rows.append(
                f'<div class="{cls}"><span class="opt-badge">({lbl})</span> '
                f'<span class="opt-text">{_format_multiline_html(opt_val)}</span>{tag}</div>'
            )

        # 2. Correct Answer Callout
        correct_lbl = OPTION_LABELS[correct_idx] if correct_idx < len(OPTION_LABELS) else str(correct_idx + 1)
        correct_val = _format_multiline_html(options[correct_idx])

        # 3. Detailed Explanation (supports Bilingual English + Hindi cleanly)
        exp_en = str(q.get("explanation_en") or "").strip()
        exp_hi = str(q.get("explanation_hi") or "").strip()
        exp_base = str(q.get("explanation") or q.get("exp") or "").strip()

        exp_sections: list[str] = []
        if exp_en:
            exp_sections.append(_format_multiline_html(exp_en))
        if exp_hi and exp_hi != exp_en:
            exp_sections.append(_format_multiline_html(exp_hi))
        if not exp_sections and exp_base:
            exp_sections.append(_format_multiline_html(exp_base))
        explanation_body = (
            "<div class='exp-divider'></div>".join(exp_sections)
            if exp_sections
            else "Review the core concept behind the correct option above."
        )

        # Strict Order: Question -> Options -> Correct Answer -> Detailed Explanation
        cards_html.append(
            f"""
            <article class="q-card">
              <div class="q-head">
                <div class="q-num">Q.{idx}</div>
                <div class="q-stem">{q_text}</div>
              </div>
              {f'<div class="q-status-row">{status_pill_html}</div>' if status_pill_html else ''}
              <div class="options-grid">
                {"".join(opt_rows)}
              </div>
              <div class="answer-bar">
                <span class="answer-label">Correct Answer:</span>
                <span class="answer-value">({correct_lbl}) {correct_val}</span>
              </div>
              <div class="explanation-box">
                <div class="exp-title">Detailed Explanation</div>
                <div class="exp-body">{explanation_body}</div>
              </div>
            </article>
            """
        )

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
    margin: 14mm 12mm 17mm 12mm;
    @bottom-left {{
      content: "{footer_css_escaped}";
      font-family: "Noto Sans Devanagari", "Lohit Devanagari", "Noto Sans", "Noto Sans UI", sans-serif;
      font-size: 8.5pt;
      font-weight: 600;
      color: {colors["footer_color"]};
      border-top: 1px solid #CBD5E1;
      padding-top: 4pt;
      width: 75%;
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
    font-family: "Noto Sans Devanagari", "Lohit Devanagari", "Noto Sans", "Noto Sans UI", system-ui, -apple-system, sans-serif;
    font-size: 10.2pt;
    line-height: 1.52;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}

  /* Repeating Center Page Watermark (Watermark Logo + Diagonal Tilted Watermark Text right below) */
  .watermark-layer {{
    position: fixed;
    top: 0;
    left: 0;
    right: 0;
    bottom: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    pointer-events: none;
    z-index: 0;
    overflow: hidden;
  }}

  .wm-logo {{
    max-width: 195px;
    max-height: 195px;
    object-fit: contain;
    opacity: 0.11;
    margin-bottom: 14px;
  }}

  .wm-text {{
    font-size: 32pt;
    font-weight: 800;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: {colors["watermark_color"]};
    opacity: 0.16;
    transform: rotate(-28deg);
    transform-origin: center center;
    text-align: center;
    max-width: 88%;
    line-height: 1.2;
    margin-top: 12px;
  }}

  /* Main foreground content container */
  .page-container {{
    position: relative;
    z-index: 2;
    max-width: 820px;
    margin: 0 auto;
    padding: 6px 2px 16px 2px;
  }}

  /* Pro Test-Series Top Header Bar: Left Logo | Centered Header + Title | Right Logo */
  .pro-header {{
    border: 2px solid {colors["accent_color"]};
    border-top: 6px solid {colors["header_color"]};
    border-radius: 10px;
    background: linear-gradient(180deg, #F8FAFC 0%, #FFFFFF 100%);
    padding: 12px 14px;
    margin-bottom: 14px;
  }}

  .header-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }}

  .logo-box {{
    flex: 0 0 74px;
    display: flex;
    align-items: center;
    justify-content: center;
  }}

  .brand-logo {{
    max-width: 72px;
    max-height: 72px;
    width: auto;
    height: auto;
    object-fit: contain;
    border-radius: 6px;
  }}

  .logo-spacer {{
    width: 72px;
    height: 1px;
  }}

  .header-center {{
    flex: 1 1 auto;
    text-align: center;
    padding: 0 6px;
  }}

  .header-banner {{
    font-size: 11.5pt;
    font-weight: 800;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: {colors["header_color"]};
    margin: 0 0 4px 0;
  }}

  .doc-title {{
    font-size: 16.5pt;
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
    font-size: 8.8pt;
    font-weight: 600;
    color: #475569;
  }}

  /* Revision Banner */
  .revision-banner {{
    border: 1.5px solid #F59E0B;
    background: #FFFBEB;
    border-radius: 8px;
    padding: 10px 14px;
    margin-bottom: 14px;
  }}

  .rev-badge {{
    display: inline-block;
    background: #D97706;
    color: #FFFFFF;
    font-size: 8pt;
    font-weight: 800;
    letter-spacing: 0.05em;
    padding: 2px 8px;
    border-radius: 4px;
    margin-bottom: 6px;
  }}

  .rev-grid {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px 18px;
    font-size: 9.2pt;
    color: #78350F;
  }}

  /* Question Cards (Question -> Options -> Correct Answer -> Detailed Explanation) */
  .q-card {{
    border: 1px solid #CBD5E1;
    border-left: 4px solid {colors["accent_color"]};
    border-radius: 8px;
    background: rgba(255, 255, 255, 0.92);
    padding: 11px 13px;
    margin-bottom: 12px;
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  .q-head {{
    display: flex;
    align-items: flex-start;
    gap: 8px;
    margin-bottom: 8px;
  }}

  .q-num {{
    flex: 0 0 auto;
    background: {colors["header_color"]};
    color: #FFFFFF;
    font-weight: 800;
    font-size: 9pt;
    padding: 2px 8px;
    border-radius: 5px;
    margin-top: 1px;
  }}

  .q-stem {{
    flex: 1 1 auto;
    font-size: 10.6pt;
    font-weight: 700;
    color: {colors["question_color"]};
    line-height: 1.48;
  }}

  .q-status-row {{
    margin: 0 0 8px 0;
  }}

  .status-pill {{
    display: inline-block;
    font-size: 8.2pt;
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

  .options-grid {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 9px;
  }}

  .opt-item {{
    flex: 1 1 46%;
    min-width: 220px;
    border: 1px solid #E2E8F0;
    background: #F8FAFC;
    color: {colors["option_color"]};
    border-radius: 6px;
    padding: 6px 9px;
    font-size: 9.6pt;
    line-height: 1.4;
  }}

  .opt-badge {{
    font-weight: 800;
    color: {colors["title_color"]};
  }}

  .opt-correct {{
    background: #DCFCE7;
    border-color: {colors["answer_color"]};
    color: {colors["answer_color"]};
    font-weight: 700;
  }}

  .opt-correct .opt-badge {{
    color: {colors["answer_color"]};
  }}

  .opt-wrong {{
    background: #FEE2E2;
    border-color: #DC2626;
    color: #991B1B;
  }}

  .opt-tag {{
    display: inline-block;
    font-size: 7.6pt;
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

  .answer-bar {{
    background: #ECFDF5;
    border: 1px solid {colors["answer_color"]};
    border-radius: 6px;
    padding: 6px 10px;
    margin-bottom: 8px;
    font-size: 9.6pt;
  }}

  .answer-label {{
    font-weight: 800;
    color: {colors["answer_color"]};
    margin-right: 4px;
  }}

  .answer-value {{
    font-weight: 700;
    color: #064E3B;
  }}

  .explanation-box {{
    background: #F1F5F9;
    border-left: 3.5px solid {colors["accent_color"]};
    border-radius: 0 6px 6px 0;
    padding: 7px 10px;
  }}

  .exp-title {{
    font-size: 8.6pt;
    font-weight: 800;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: {colors["accent_color"]};
    margin-bottom: 3px;
  }}

  .exp-body {{
    font-size: 9.4pt;
    color: #1E293B;
    line-height: 1.5;
  }}

  .exp-divider {{
    height: 1px;
    background: #CBD5E1;
    margin: 5px 0;
  }}

  /* Screen-only footer mirror (WeasyPrint uses @page @bottom-left / @bottom-right on every PDF page) */
  .screen-footer {{
    margin-top: 20px;
    padding-top: 10px;
    border-top: 1.5px solid #CBD5E1;
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 9pt;
    font-weight: 600;
    color: {colors["footer_color"]};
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
      <div class="header-row">
        <div class="logo-box">{left_logo_html}</div>
        <div class="header-center">
          <div class="header-banner">{header_text}</div>
          <h1 class="doc-title">{doc_title}</h1>
        </div>
        <div class="logo-box">{right_logo_html}</div>
      </div>
      {f'<div class="meta-bar">{meta_strip}</div>' if meta_strip else ''}
    </header>

    {revision_banner_html}

    <section class="questions-section">
      {"".join(cards_html)}
    </section>

    <footer class="screen-footer">
      <span>{_h(footer_text)}</span>
      <span>Generated: {_h(generated_ist)}</span>
    </footer>
  </main>
</body>
</html>"""


# =============================================================================
# 3. CORE FILE GENERATORS (HTML, PDF, BUNDLE & PERSONAL REVISION PDF)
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

    # Keep Owner's logos/colors/watermark/footer, while tailoring the title to Personal Revision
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
# 4. FULL CUSTOMIZATION UI (BUTTONS + TYPED TEXT + HEX COLOR PICKER)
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
    quiz_line = f"🆔 <b>Active Quiz:</b> <code>{_h(qid)}</code> — {_h(draft.get('quiz_title_orig', ''))}\n" if qid else (
        "🆔 <b>Mode:</b> Global Default PDF Branding Preset\n"
    )
    notice_block = f"✅ <i>{_h(notice)}</i>\n\n" if notice else ""

    text = (
        f"{notice_block}"
        "🎨 <b>Pro Test-Series PDF &amp; HTML Customizer</b>\n"
        f"{quiz_line}"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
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
    """Callback entrypoint: pdfm:open:<quiz_id>."""
    query = update.callback_query
    user = update.effective_user
    if query is None or not query.data or user is None:
        return ConversationHandler.END

    if not await _is_authorized(user.id):
        await query.answer("🔒 Restricted to authorized users.", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    parts = query.data.split(":", 2)
    qid = parts[2].strip().upper() if len(parts) == 3 and parts[2] != "none" else None
    draft = await _load_customizer_draft(user.id, qid)
    context.user_data["pdfm_draft"] = draft
    text, markup = _render_customizer_dashboard(draft)
    await _edit_or_reply(update, text, reply_markup=markup)
    return STATE_PDFM_DASHBOARD


async def cb_pdfm_select_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Show Quick-Pick Buttons (Hex Color Palette / Text Presets / Media Clear) + Typed Text Priority prompt."""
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

    if kind == "color":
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
    Apply either a button selection OR typed custom text / Hex color / uploaded logo image.
    Typed text / Hex color ALWAYS takes priority.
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

    # PRIORITY 1: Direct user message (Typed Text / Hex Code / Uploaded Image)
    if update.effective_message and not update.callback_query:
        msg = update.effective_message
        if kind == "media":
            if msg.photo or msg.document:
                LOGO_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
                file_id = msg.photo[-1].file_id if msg.photo else msg.document.file_id
                orig = msg.document.file_name if (msg.document and msg.document.file_name) else "logo.png"
                ext = Path(orig).suffix.lower() or ".png"
                saved_path = LOGO_STORAGE_DIR / f"{field_key}_{secrets.token_hex(4)}{ext}"
                tg_file = await context.bot.get_file(file_id)
                await tg_file.download_to_drive(custom_path=str(saved_path))
                draft[field_key] = str(saved_path)
            elif msg.text:
                val = msg.text.strip()
                if val.lower() in {"none", "clear", "remove", "-"}:
                    draft[field_key] = None
                elif val.startswith(("http://", "https://")):
                    draft[field_key] = val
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
            raw = (msg.text or "").strip()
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
            raw = (msg.text or "").strip()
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
            if kind == "color":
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
    """Handle Save Customize PDF (MongoDB default preset) and Custom Explanation Notes PDF export."""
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

    # Action 1: Save Customize PDF -> saves as Owner's default preset in MongoDB
    if action == "save_default":
        await query.answer("Saving default PDF preset to MongoDB...")
        target_owner = settings.OWNER_ID if db.is_owner(user.id) else user.id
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
            is_default=True,
        )
        text, markup = _render_customizer_dashboard(
            draft,
            notice=f"Saved as Default PDF Preset ({saved.get('preset_id')}) in MongoDB!",
        )
        await _edit_or_reply(update, text, reply_markup=markup)
        return STATE_PDFM_DASHBOARD

    # Action 2: Custom Explanation Notes PDF -> applies custom overrides immediately to current quiz (.pdf + .html)
    if action == "export_now":
        qid = draft.get("quiz_id")
        if not qid:
            await query.answer("Open a quiz first (e.g. /pdfstudio QUIZ_ID).", show_alert=True)
            return STATE_PDFM_DASHBOARD

        quiz = await db.get_quiz(qid)
        if not quiz:
            await query.answer("Quiz not found.", show_alert=True)
            return ConversationHandler.END

        await query.answer("Generating Pro PDF + HTML Notes...")
        status = await context.bot.send_message(
            chat_id=chat.id,
            text="🎨 Rendering Custom Pro Test-Series <b>PDF + HTML</b> notes with WeasyPrint...",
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
                    filename=f"{safe_stem}_{qid}_Custom_Notes.pdf",
                    caption=(
                        f"📄 <b>Custom Explanation Notes (PDF)</b>\n"
                        f"📝 {_h(draft.get('title') or quiz['title'])}\n"
                        f"🆔 Quiz ID: <code>{_h(qid)}</code> • {quiz.get('total_questions', 0)} Questions"
                    ),
                    parse_mode=ParseMode.HTML,
                    protect_content=protect,
                )

            with html_path.open("rb") as f_html:
                await context.bot.send_document(
                    chat_id=chat.id,
                    document=f_html,
                    filename=f"{safe_stem}_{qid}_Custom_Notes.html",
                    caption=(
                        f"🌐 <b>Custom Explanation Notes (HTML)</b>\n"
                        f"📝 {_h(draft.get('title') or quiz['title'])} — Open offline in any browser!"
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
            CallbackQueryHandler(cb_pdfm_open, pattern=r"^pdfm:open:.+$"),
        ],
        states={
            STATE_PDFM_DASHBOARD: [
                CallbackQueryHandler(cb_pdfm_select_field, pattern=r"^pdfm:field:.+$"),
                CallbackQueryHandler(cb_pdfm_action, pattern=r"^pdfm:act:(?:back|save_default|export_now|close)$"),
            ],
            STATE_PDFM_EDIT: [
                CallbackQueryHandler(cb_pdfm_action, pattern=r"^pdfm:act:(?:back|close)$"),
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
