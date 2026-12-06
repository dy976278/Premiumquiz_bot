# -*- coding: utf-8 -*-
"""
Multi-source Quiz Creation & Customization Engine (`quiz_creator.py`).
Supports:
  1. Bulk Copy-Paste Raw Text (1 to 100+ MCQs)
  2. CSV (.csv) & Excel (.xlsx)
  3. PDF File (<20MB direct upload) & Google Drive Public Link (20MB–200MB+)
     - 2-column spatial block extraction (`fitz`) + watermark stripping (`Pdf Taskari`, `TG:`, `@...`)
     - Memory-safe Cloud OCR (`https://api.ocr.space/parse/image`, never invokes local
       `RapidOCR` or `onnxruntime` on PDF pages)
     - Verbatim Groq JSON structuring (`qwen/qwen3.8-27b`, fallback `openai/gpt-oss-120b`)
       with zero raw `fitz` text appended onto `q["explanation"]`
     - Pre-save sanitization stripping garbled KrutiDev/legacy font junk from every
       `q["explanation"]` and replacing garbled `subject`/`topic` (`Ha`, `Ka`, `Ha db`, `GgJ`)
       with `"General Studies"` / `"Practice Set"`
  4. Photo / Screenshot OCR
  5. AI Topic / Exam Generator
  6. Final Branding Step (`✅ Use Saved Branding` vs `🎨 Customize for This Quiz`)
"""

import asyncio
import csv
import gc
import io
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import aiohttp
import fitz  # PyMuPDF
import httpx
import openpyxl
from google import genai
from google.genai import types
from groq import AsyncGroq
from PIL import Image
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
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
from generators import LAYOUT_LABELS, _hydrate_branding_defaults
from pdf_parser import (
    FALLBACK_GEMINI_MODEL,
    PRIMARY_GEMINI_MODEL,
    ParsedMCQBatch,
    extract_column_aware_page_text,
    normalize_mcq_dicts,
    parse_mcqs_state_machine,
    parse_mcqs_with_regex,
)

logger = logging.getLogger("quiz_bot.creator")

TEMP_PDF_PATH = "/tmp/temp_quiz.pdf"
MAX_DIRECT_FILE_BYTES = 20 * 1024 * 1024  # 20 MB Telegram Bot API limit

# Groq Text/Structuring Model Priority & Strict Blocklist
_GROQ_PREFERRED_MODELS = (
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
)
_GROQ_BLOCKED_MODEL_SUBSTRINGS = (
    "orpheus",
    "whisper",
    "guard",
    "safeguard",
    "tts",
    "embed",
)

# Broken KrutiDev / Chanakya legacy Hindi font markers
_LEGACY_HINDI_FONT_MARKERS = (
    "उ¤र",
    "क½",
    "Ð",
    "ü",
    "efvecv",
    "JeeÙejme",
    "ceW",
    "nw?",
)

# Specific garbled KrutiDev/legacy explanation & metadata fragments to strip
_GARBLED_EXPLANATION_FRAGMENTS_RE = re.compile(
    r"(?:फं-|चहडे|भ्हBइश्व|रगिंभ|9हचइस्त्प्रेश|X\s*इहान|NWत्महीं|Dğह|"
    r"शधउच|तिषभुज्|RNइ|इस्त्|षीभा|त्लई|LXZ|B13हि|रउिम्र|हृष|शंL|षC3|GgJ)"
)
_GARBLED_META_EXACT = {"ha", "ka", "ha db", "ggj", "na", "n/a", "none", "null", "unknown"}

# Lightweight Cloud OCR configuration (`130 DPI`, compressed JPEG < 900KB)
_OCR_SPACE_URL = "https://api.ocr.space/parse/image"
_OCR_RENDER_DPI = 130
_OCR_MAX_JPEG_BYTES = 900 * 1024
_OCR_MAX_WIDTH = 1200

(
    STATE_SOURCE_SELECT,
    STATE_AWAIT_RAW_TEXT,
    STATE_AWAIT_SPREADSHEET,
    WAITING_PDF,
    STATE_AWAIT_IMAGE,
    STATE_AI_EXAM_NAME,
    STATE_AI_SUBJECT,
    STATE_AI_TOPIC,
    STATE_AI_DIFFICULTY,
    STATE_AI_LANGUAGE,
    STATE_AI_COUNT,
    STATE_CUSTOM_QUIZ_ID,
    STATE_CUSTOM_TITLE,
    STATE_CUSTOM_SUBJECT,
    STATE_CUSTOM_TOPIC,
    STATE_CUSTOM_TIMER,
    STATE_CUSTOM_NEGATIVE,
    STATE_CUSTOM_SHUFFLE_Q,
    STATE_CUSTOM_SHUFFLE_OPT,
    STATE_CUSTOM_PDF_CHOICE,
    STATE_CUSTOM_PDF_LAYOUT,
    STATE_CUSTOM_PDF_HEADER,
    STATE_CUSTOM_PDF_WATERMARK,
    STATE_CUSTOM_PDF_FOOTER,
    STATE_CUSTOM_PDF_COLORS,
) = range(25)

STATE_AWAIT_PDF_OR_LINK = WAITING_PDF


# -----------------------------------------------------------------------------
# Explanation & Metadata Garbled-Glyph Sanitization Helpers
# -----------------------------------------------------------------------------
def _is_garbled_segment(segment: str) -> bool:
    """Detect whether a line or trailing sentence segment contains corrupted KrutiDev/legacy font junk."""
    seg = segment.strip()
    if not seg:
        return True
    if _GARBLED_EXPLANATION_FRAGMENTS_RE.search(seg):
        return True

    tokens = seg.split()
    if not tokens:
        return True

    corrupt_tokens = 0
    for tok in tokens:
        has_ascii_alpha = bool(re.search(r"[A-Za-z]", tok))
        has_deva = bool(re.search(r"[\u0900-\u097F]", tok))
        has_digit = bool(re.search(r"\d", tok))
        # Mixed Latin+Devanagari or Digit+Devanagari inside a single word (e.g., "भ्हBइश्व", "9हचइस्त्प्रेश")
        if (has_ascii_alpha and has_deva) or (has_digit and has_deva and len(tok) >= 3):
            corrupt_tokens += 1
            continue
        # Stray uppercase code tokens inside Hindi prose (e.g., "NW", "RN", "OF", "LXZ")
        if re.fullmatch(r"[A-Z]{2,5}", tok) and any(re.search(r"[\u0900-\u097F]", t) for t in tokens):
            corrupt_tokens += 1
            continue
        # Slash-broken glyph fragments (e.g., "प्र/मस्", "श/उम")
        if "/" in tok and has_deva and len(tok) <= 10:
            corrupt_tokens += 1

    if len(tokens) >= 2 and (corrupt_tokens / float(len(tokens))) >= 0.30:
        return True
    if len(tokens) == 1 and corrupt_tokens == 1:
        return True
    return False


def sanitize_explanation_text(raw_exp: Any) -> str:
    """
    Split `explanation` by newline/sentence and strip out any line or trailing segment
    containing garbled KrutiDev/legacy font junk before saving or returning questions.
    """
    if not raw_exp:
        return ""
    text = str(raw_exp).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd¤¢½Ðü]", "", text).strip()
    if not text:
        return ""

    clean_lines: List[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if _is_garbled_segment(line):
            continue

        # Also split by Hindi danda (`।`) or period (`.`) to drop corrupted trailing segments
        parts = re.split(r"(?<=[।\.])\s+", line)
        kept_parts: List[str] = []
        for part in parts:
            if _is_garbled_segment(part):
                break  # Drop corrupted trailing segment and anything broken after it
            kept_parts.append(part.strip())

        rejoined = re.sub(r"\s{2,}", " ", " ".join(kept_parts)).strip()
        if rejoined and not _is_garbled_segment(rejoined):
            clean_lines.append(rejoined)

    return "\n".join(clean_lines).strip()


def sanitize_subject_or_topic(raw_val: Any, fallback: str) -> str:
    """
    If `subject` or `topic` is garbled/short legacy junk (like "Ha", "Ka", "Ha db", "GgJ"),
    replace it with `"General Studies"` or `"Practice Set"`.
    """
    val = re.sub(r"\s+", " ", str(raw_val or "")).strip()
    if not val:
        return fallback
    if val.lower() in _GARBLED_META_EXACT:
        return fallback
    if _is_garbled_segment(val):
        return fallback
    # Reject short 1–2 letter Latin fragments ("Ha", "Ka") or short two-word junk ("Ha db")
    if re.fullmatch(r"[A-Za-z]{1,2}(?:\s+[A-Za-z]{1,3})?", val):
        return fallback
    meaningful_chars = re.findall(r"[A-Za-z\u0900-\u097F]", val)
    if len(meaningful_chars) < 3:
        return fallback
    return val


def _sanitize_questions_list(questions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sanitize `explanation` on every parsed question without altering clean question/option text."""
    sanitized: List[Dict[str, Any]] = []
    for q in questions:
        q_copy = dict(q)
        q_copy["explanation"] = sanitize_explanation_text(q_copy.get("explanation", ""))
        sanitized.append(q_copy)
    return sanitized


async def _extract_mcqs_ai(contents: List[Any], system_instruction: str) -> List[Dict[str, Any]]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip() or (config.GEMINI_API_KEY or "")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    client = genai.Client(api_key=api_key)
    gen_config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        response_mime_type="application/json",
        response_schema=ParsedMCQBatch,
    )

    for model_name in (PRIMARY_GEMINI_MODEL, FALLBACK_GEMINI_MODEL):
        try:
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=gen_config,
            )
            raw_text = (response.text or "").strip()
            if not raw_text:
                continue
            parsed = json.loads(raw_text)
            items = parsed.get("questions", []) if isinstance(parsed, dict) else parsed
            if items:
                return _sanitize_questions_list(normalize_mcq_dicts(items))
        except Exception:
            logger.exception("Gemini model %s error:", model_name)
            await asyncio.sleep(0.4)

    return []


# -----------------------------------------------------------------------------
# Google Drive Large-File Chunked Streamer (20MB–200MB+)
# -----------------------------------------------------------------------------
def _extract_gdrive_file_id(url: str) -> Optional[str]:
    patterns = [r"/file/d/([a-zA-Z0-9_-]+)", r"[?&]id=([a-zA-Z0-9_-]+)", r"/d/([a-zA-Z0-9_-]+)"]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    return qs["id"][0] if ("id" in qs and qs["id"]) else None


async def _download_gdrive_pdf_streamed(gdrive_url: str, dest_path: str = TEMP_PDF_PATH) -> int:
    file_id = _extract_gdrive_file_id(gdrive_url)
    if not file_id:
        raise ValueError("Invalid Google Drive link. Could not extract File ID.")

    primary_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    fallback_url = f"https://drive.google.com/uc?export=download&confirm=t&id={file_id}"

    if os.path.exists(dest_path):
        os.remove(dest_path)

    timeout = aiohttp.ClientTimeout(total=600, sock_read=60)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for candidate_url in (primary_url, fallback_url):
            async with session.get(candidate_url, allow_redirects=True) as resp:
                if resp.status != 200:
                    continue
                content_type = resp.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    html_snippet = await resp.text(encoding="utf-8", errors="ignore")
                    confirm_match = re.search(r'name="confirm"\s+value="([^"]+)"', html_snippet)
                    uuid_match = re.search(r'name="uuid"\s+value="([^"]+)"', html_snippet)
                    if confirm_match:
                        extra = f"&uuid={uuid_match.group(1)}" if uuid_match else ""
                        confirmed_url = (
                            f"https://drive.usercontent.google.com/download"
                            f"?id={file_id}&export=download&confirm={confirm_match.group(1)}{extra}"
                        )
                        async with session.get(confirmed_url, allow_redirects=True) as resp2:
                            if resp2.status == 200 and "text/html" not in resp2.headers.get("Content-Type", "").lower():
                                return await _stream_response_to_disk(resp2, dest_path)
                    continue
                return await _stream_response_to_disk(resp, dest_path)

    raise RuntimeError("Google Drive download failed (check 'Anyone with the link' permission).")


async def _stream_response_to_disk(resp: aiohttp.ClientResponse, dest_path: str) -> int:
    total_bytes = 0
    with open(dest_path, "wb") as f:
        async for chunk in resp.content.iter_chunked(65536):
            if chunk:
                f.write(chunk)
                total_bytes += len(chunk)

    with open(dest_path, "rb") as f:
        if f.read(5) != b"%PDF-":
            os.remove(dest_path)
            raise ValueError("Downloaded file is not a valid PDF.")
    return total_bytes


# -----------------------------------------------------------------------------
# CSV & Excel (.xlsx) Deterministic Parser
# -----------------------------------------------------------------------------
def _parse_answer_to_index(raw_ans: Any, options: List[str]) -> int:
    val = str(raw_ans or "").strip()
    if not val:
        return 0
    upper = val.upper()
    letter_map = {"A": 0, "B": 1, "C": 2, "D": 3, "(A)": 0, "(B)": 1, "(C)": 2, "(D)": 3}
    if upper in letter_map:
        return letter_map[upper]
    if upper in {"1", "2", "3", "4"}:
        return int(upper) - 1
    if upper in {"0", "1", "2", "3"}:
        return int(upper)
    for idx, opt in enumerate(options):
        if val.lower() == opt.strip().lower():
            return idx
    return 0


def _parse_spreadsheet_rows(rows: List[List[Any]]) -> List[Dict[str, Any]]:
    if not rows:
        return []
    first_row_lower = [str(cell or "").strip().lower() for cell in rows[0]]
    has_header = any(
        kw in " ".join(first_row_lower)
        for kw in ("question", "option", "answer", "correct", "प्रश्न", "विकल्प", "उत्तर")
    )
    col_map = {"q": 0, "a": 1, "b": 2, "c": 3, "d": 4, "ans": 5, "exp": 6}
    start_row = 1 if has_header else 0

    if has_header:
        for idx, col_name in enumerate(first_row_lower):
            if "question" in col_name or "प्रश्न" in col_name:
                col_map["q"] = idx
            elif col_name in {"a", "option a", "option_a", "opt a", "option1", "option 1"}:
                col_map["a"] = idx
            elif col_name in {"b", "option b", "option_b", "opt b", "option2", "option 2"}:
                col_map["b"] = idx
            elif col_name in {"c", "option c", "option_c", "opt c", "option3", "option 3"}:
                col_map["c"] = idx
            elif col_name in {"d", "option d", "option_d", "opt d", "option4", "option 4"}:
                col_map["d"] = idx
            elif "ans" in col_name or "correct" in col_name or "उत्तर" in col_name:
                col_map["ans"] = idx
            elif "exp" in col_name or "sol" in col_name or "व्याख्या" in col_name:
                col_map["exp"] = idx

    extracted: List[Dict[str, Any]] = []
    for row in rows[start_row:]:
        if len(row) < 6:
            continue

        def _cell(key: str) -> str:
            c_idx = col_map[key]
            return str(row[c_idx] if c_idx < len(row) and row[c_idx] is not None else "").strip()

        q_text = _cell("q")
        options = [_cell("a"), _cell("b"), _cell("c"), _cell("d")]
        if not q_text or any(not opt for opt in options):
            continue

        extracted.append(
            {
                "question": q_text,
                "options": options,
                "correct_index": _parse_answer_to_index(_cell("ans"), options),
                "explanation": _cell("exp"),
            }
        )
    return _sanitize_questions_list(normalize_mcq_dicts(extracted))


def _parse_csv_bytes(data: bytes) -> List[Dict[str, Any]]:
    text = data.decode("utf-8-sig", errors="replace")
    return _parse_spreadsheet_rows(list(csv.reader(io.StringIO(text))))


def _parse_xlsx_bytes(data: bytes) -> List[Dict[str, Any]]:
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet = wb.active
        return _parse_spreadsheet_rows([list(row) for row in sheet.iter_rows(values_only=True)])
    finally:
        wb.close()


# -----------------------------------------------------------------------------
# Memory-Safe Cloud OCR (`OCR.space`) + Verbatim Groq JSON Structuring
# (Zero Raw `fitz` Text Appended to `q["explanation"]` & Zero Local RapidOCR on PDF)
# -----------------------------------------------------------------------------
def _clean_pdf_watermarks(text: str) -> str:
    """Strip noisy Telegram/pirated PDF watermarks (`Pdf Taskari`, `TG:`, `@...`, `click here`)."""
    if not text:
        return ""
    cleaned = re.sub(r"(?i)\bPdf\s*Taskari\b", "", text)
    cleaned = re.sub(r"(?i)\b(?:TG|IG)\s*:?\s*@[A-Za-z0-9_]*", "", cleaned)
    cleaned = re.sub(r"(?i)click\s+here\s*[-–:]?\s*@?[A-Za-z0-9_]*", "", cleaned)
    cleaned = re.sub(r"(?im)^\s*@[A-Za-z0-9_]{1,40}\s*$", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _has_broken_legacy_hindi_font(text: str) -> Tuple[bool, List[str]]:
    """
    Detect broken KrutiDev / Chanakya legacy Hindi font glyphs (`उ¤र`, `क½`, `Ð`, `ü`,
    `efvecv`, `JeeÙejme`, `ceW`, `nw?`).
    """
    if not text:
        return False, []
    matched = [marker for marker in _LEGACY_HINDI_FONT_MARKERS if marker in text]
    return len(matched) > 0, matched


async def _get_safe_groq_text_models(client: AsyncGroq) -> Tuple[List[str], Optional[str]]:
    """
    Prioritize `qwen/qwen3.8-27b` first, fallback `openai/gpt-oss-120b`, and strictly
    blacklist any Groq model ID containing `orpheus`, `whisper`, `guard`, `safeguard`, `tts`, or `embed`.
    """
    selected: List[str] = list(_GROQ_PREFERRED_MODELS)
    try:
        models_resp = await client.models.list()
        available_ids = [
            str(m.id).strip()
            for m in (getattr(models_resp, "data", None) or [])
            if getattr(m, "id", None)
        ]
        if available_ids:
            avail_set = set(available_ids)
            ordered = [m for m in _GROQ_PREFERRED_MODELS if m in avail_set]
            for mid in available_ids:
                low = mid.lower()
                if mid in ordered:
                    continue
                if any(bad in low for bad in _GROQ_BLOCKED_MODEL_SUBSTRINGS):
                    continue
                ordered.append(mid)
            if ordered:
                selected = ordered[:4]
    except Exception as exc:
        logger.warning("Groq models.list() lookup fallback to defaults: %s", exc)

    safe_models = [
        m for m in selected
        if not any(bad in m.lower() for bad in _GROQ_BLOCKED_MODEL_SUBSTRINGS)
    ]
    if not safe_models:
        return [], "No non-audio/non-guard Groq text models available"
    return safe_models, None


_GROQ_JSON_STRUCTURE_SYSTEM_PROMPT = (
    "You are a strict, verbatim Indian competitive exam MCQ JSON formatter "
    "(Ghatna Chakra Purvavlokan, Drishti NCERT, UPSC, BPSC, UPPSC, SSC, TGT/PGT). "
    "The user will provide clean OCR text read from an exam PDF page.\n"
    "STRICT VERBATIM RULES:\n"
    "1. DO NOT invent, paraphrase, translate, or alter ANY Hindi or English words, names, places, "
    "years, or numbers from the OCR text. Format the exact printed OCR text into JSON verbatim.\n"
    "2. Never include any garbled/corrupted symbol lines in `explanation`.\n"
    "3. Preserve exact 2-column reading order (left column top-to-bottom first, then right column) "
    "and strip watermarks ('Pdf Taskari', 'TG:', '@...', 'click here').\n"
    "4. Keep internal numbered statements like '(1) ... (2) ... (3) ... (4)' inside their parent question.\n"
    "5. Return a valid JSON object with a single top-level key `questions` containing a list of objects, "
    "each with:\n"
    '   - "question": string (exact verbatim question text)\n'
    '   - "options": array of 4 or 5 strings for (a), (b), (c), (d), [and optional (e)]\n'
    '   - "correct_index": integer (0=a, 1=b, 2=c, 3=d, 4=e)\n'
    '   - "explanation": string (exact clean explanation ONLY; never append raw unparsed text; '
    'if it says "उपर्युक्त प्रश्न की व्याख्या देखें", copy the clean explanation from the preceding question).'
)


async def _structure_clean_ocr_text_via_groq(
    clean_ocr_text: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Pass clean OCR text to `qwen/qwen3.8-27b` (fallback `openai/gpt-oss-120b`)
    with `response_format={"type": "json_object"}` ONLY to format the exact OCR text
    into JSON MCQs without changing words/numbers and without appending raw `fitz` text.
    """
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return [], "GROQ_API_KEY is not set in environment"

    client = AsyncGroq(api_key=api_key)
    candidate_models, disc_err = await _get_safe_groq_text_models(client)
    if not candidate_models:
        return [], disc_err or "No safe Groq text model available"

    if progress_msg is not None:
        try:
            await progress_msg.edit_text(
                f"🧩 `{candidate_models[0]}` से OCR टेक्स्ट को प्रश्नों (JSON) में व्यवस्थित किया जा रहा है...",
                parse_mode="Markdown",
            )
        except BadRequest:
            pass

    cleaned_input = _clean_pdf_watermarks(clean_ocr_text)
    chunk_size = 10500
    all_raw_items: List[Dict[str, Any]] = []
    last_err: Optional[str] = None

    for start in range(0, len(cleaned_input), chunk_size):
        chunk = cleaned_input[start : start + chunk_size]
        chunk_ok = False

        for model_name in candidate_models:
            try:
                completion = await client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": _GROQ_JSON_STRUCTURE_SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": (
                                "Format all numbered Hindi/English MCQs from this clean OCR text into JSON "
                                "verbatim without changing any words or numbers:\n\n" + chunk
                            ),
                        },
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.0,
                    max_tokens=4096,
                )
                content_str = (completion.choices[0].message.content or "").strip()
                if not content_str:
                    last_err = f"{model_name} returned empty response"
                    continue

                parsed = json.loads(content_str)
                if isinstance(parsed, dict):
                    items = parsed.get("questions", [])
                elif isinstance(parsed, list):
                    items = parsed
                else:
                    items = []

                if items:
                    all_raw_items.extend(items)
                    chunk_ok = True
                    break
                last_err = f"{model_name} extracted 0 MCQs"
            except Exception as exc:
                last_err = f"{model_name} {type(exc).__name__}: {str(exc)[:120]}"
                logger.warning("Groq JSON structuring failed on %s: %s", model_name, last_err)
                await asyncio.sleep(0.4)

        if not chunk_ok and last_err:
            logger.info("Groq structuring chunk failed: %s", last_err)

    normalized = _sanitize_questions_list(normalize_mcq_dicts(all_raw_items))
    if not normalized:
        return [], last_err or "Groq JSON structurer returned 0 valid MCQs"
    return normalized, None


def _render_page_130dpi_under_900kb_sync(pdf_path: str, page_index: int) -> bytes:
    """
    Render a single PDF page at lightweight `130 DPI` Grayscale JPEG compressed strictly
    under `900 KB` (`_OCR_MAX_JPEG_BYTES`) and immediately free PyMuPDF/PIL memory.
    """
    doc = fitz.open(pdf_path)
    try:
        page = doc.load_page(page_index)
        try:
            pix = page.get_pixmap(dpi=_OCR_RENDER_DPI, colorspace=fitz.csGRAY, alpha=False)
            w, h = pix.width, pix.height
            gray_img = Image.frombytes("L", (w, h), pix.samples)
            del pix
        finally:
            page = None
    finally:
        doc.close()

    try:
        if w > _OCR_MAX_WIDTH:
            scale = _OCR_MAX_WIDTH / float(w)
            new_w = _OCR_MAX_WIDTH
            new_h = max(1, int(round(h * scale)))
            resized = gray_img.resize((new_w, new_h), Image.Resampling.BILINEAR)
            gray_img.close()
            gray_img = resized

        for quality in (80, 70, 60, 50):
            buf = io.BytesIO()
            gray_img.save(buf, format="JPEG", quality=quality, optimize=True)
            jpeg_bytes = buf.getvalue()
            buf.close()
            if len(jpeg_bytes) < _OCR_MAX_JPEG_BYTES:
                return jpeg_bytes

        w2, h2 = gray_img.size
        smaller = gray_img.resize((max(1, int(w2 * 0.75)), max(1, int(h2 * 0.75))), Image.Resampling.BILINEAR)
        gray_img.close()
        gray_img = smaller
        buf = io.BytesIO()
        gray_img.save(buf, format="JPEG", quality=55, optimize=True)
        return buf.getvalue()
    finally:
        gray_img.close()
        gc.collect()


def _reconstruct_ocrspace_2col_text(parsed_result: Dict[str, Any]) -> str:
    """Sort OCR.space TextOverlay lines into Left Column then Right Column top-to-bottom."""
    overlay = parsed_result.get("TextOverlay") or {}
    lines_data = overlay.get("Lines") or []
    if not lines_data:
        return _clean_pdf_watermarks(str(parsed_result.get("ParsedText", "")))

    extracted: List[Tuple[float, float, str]] = []
    max_right = 0.0
    for ln in lines_data:
        txt = str(ln.get("LineText", "")).strip()
        if not txt:
            continue
        top = float(ln.get("MinTop", 0.0))
        words = ln.get("Words") or []
        if words:
            left = min(float(w.get("Left", 0.0)) for w in words)
            right = max(float(w.get("Left", 0.0)) + float(w.get("Width", 0.0)) for w in words)
        else:
            left = 0.0
            right = 0.0
        if right > max_right:
            max_right = right
        extracted.append((top, left, txt))

    if not extracted:
        return _clean_pdf_watermarks(str(parsed_result.get("ParsedText", "")))

    split_x = (max_right * 0.48) if max_right > 100 else 500.0
    left_col = [t for t in extracted if t[1] < split_x]
    right_col = [t for t in extracted if t[1] >= split_x]
    left_col.sort(key=lambda t: (round(t[0], 1), round(t[1], 1)))
    right_col.sort(key=lambda t: (round(t[0], 1), round(t[1], 1)))
    return _clean_pdf_watermarks("\n".join(t[2] for t in (left_col + right_col)))


async def _ocr_pdf_via_ocrspace_only(
    pdf_path: str,
    page_count: int,
    progress_msg: Optional[Any] = None,
) -> Tuple[str, Optional[str]]:
    """
    Cloud-only OCR via `https://api.ocr.space/parse/image` (never calls local `RapidOCR`
    or `onnxruntime` on PDF pages so Render 512MB RAM cannot OOM).
    """
    api_key = os.getenv("OCR_SPACE_API_KEY", "helloworld").strip() or "helloworld"
    all_pages_text: List[str] = []
    last_err: Optional[str] = None

    attempts_plan = (
        ("2", "auto"),
        ("1", "hin"),
    )

    timeout = httpx.Timeout(connect=15.0, read=50.0, write=30.0, pool=15.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        for p_idx in range(page_count):
            if p_idx > 0:
                await asyncio.sleep(1.5)

            if progress_msg is not None:
                try:
                    await progress_msg.edit_text(
                        f"☁️ Cloud OCR (OCR.space 130 DPI): पेज {p_idx + 1}/{page_count} पढ़ा जा रहा है..."
                    )
                except BadRequest:
                    pass

            jpeg_bytes = await asyncio.to_thread(_render_page_130dpi_under_900kb_sync, pdf_path, p_idx)
            page_text_extracted = ""

            try:
                for engine_num, lang_code in attempts_plan:
                    try:
                        files = {"file": (f"page_{p_idx + 1}.jpg", jpeg_bytes, "image/jpeg")}
                        data = {
                            "apikey": api_key,
                            "language": lang_code,
                            "OCREngine": engine_num,
                            "isOverlayRequired": "true",
                            "scale": "true",
                        }
                        resp = await client.post(_OCR_SPACE_URL, data=data, files=files)

                        if resp.status_code == 429:
                            last_err = (
                                f"OCR.space HTTP 429 rate-limit on Engine {engine_num} "
                                f"(lang={lang_code}, page {p_idx + 1})"
                            )
                            logger.warning("%s — falling back to OCREngine=1 + language=hin", last_err)
                            await asyncio.sleep(1.5)
                            continue

                        if resp.status_code != 200:
                            last_err = f"OCR.space HTTP {resp.status_code} on Engine {engine_num} (page {p_idx + 1})"
                            continue

                        payload = resp.json()
                        if payload.get("IsErroredOnProcessing"):
                            err_detail = payload.get("ErrorMessage") or payload.get("ErrorDetails") or "Processing error"
                            last_err = f"OCR.space Engine {engine_num} error: {str(err_detail)[:110]}"
                            continue

                        parsed_results = payload.get("ParsedResults") or []
                        if parsed_results:
                            cleaned_ocr = _reconstruct_ocrspace_2col_text(parsed_results[0])
                            if cleaned_ocr:
                                page_text_extracted = cleaned_ocr
                                break
                    except (httpx.TimeoutException, httpx.TransportError) as net_exc:
                        last_err = f"OCR.space Engine {engine_num} timeout/network error: {type(net_exc).__name__}"
                        logger.warning("%s on page %d — falling back to OCREngine=1 + language=hin", last_err, p_idx + 1)
                        await asyncio.sleep(1.5)
                        continue
            finally:
                del jpeg_bytes
                gc.collect()

            if page_text_extracted:
                all_pages_text.append(page_text_extracted)

    combined = "\n\n".join(all_pages_text).strip()
    if not combined:
        return "", last_err or "OCR.space returned 0 characters across all pages"
    return combined, None


async def _run_upgraded_pdf_pipeline(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Memory-safe PDF MCQ pipeline:
      - Never appends raw `fitz` extracted text onto `q["explanation"]`.
      - Sanitizes every `q["explanation"]` before returning so zero garbled KrutiDev/legacy
        glyphs ever get saved to MongoDB or printed in Explanation Notes PDF.
    """
    doc = fitz.open(pdf_path)
    page_count = len(doc)
    page_texts: List[str] = []
    raw_chunks: List[str] = []

    try:
        for p_num in range(page_count):
            page = doc.load_page(p_num)
            try:
                raw_txt = page.get_text("text") or ""
                raw_chunks.append(raw_txt)
                col_txt, _ = extract_column_aware_page_text(page)
                col_txt = _clean_pdf_watermarks(col_txt)
                if col_txt:
                    page_texts.append(col_txt)
            finally:
                page = None
    finally:
        doc.close()
        gc.collect()

    raw_combined = "\n".join(raw_chunks)
    char_count = len(raw_combined.strip())
    column_sorted_text = _clean_pdf_watermarks("\n\n".join(page_texts))
    diag_notes: List[str] = []

    has_legacy_hindi, found_markers = _has_broken_legacy_hindi_font(column_sorted_text or raw_combined)

    # Case A: Legacy KrutiDev/Chanakya Hindi glyphs OR Scanned PDF (`ExtractedChars < 100`)
    if char_count < 100 or has_legacy_hindi:
        trigger_label = (
            f"LegacyHindiFont({','.join(found_markers)})"
            if has_legacy_hindi
            else f"ScannedPDF({char_count} chars)"
        )
        logger.info("%s detected — sending 130 DPI JPEG pages to OCR.space...", trigger_label)

        ocr_text, ocr_err = await _ocr_pdf_via_ocrspace_only(
            pdf_path=pdf_path,
            page_count=page_count,
            progress_msg=progress_msg,
        )
        if ocr_text:
            ocr_qs, ocr_note = parse_mcqs_state_machine(ocr_text)
            if ocr_qs:
                return _sanitize_questions_list(ocr_qs), None

            structured_qs, groq_err = await _structure_clean_ocr_text_via_groq(
                clean_ocr_text=ocr_text,
                progress_msg=progress_msg,
            )
            if structured_qs:
                return _sanitize_questions_list(structured_qs), None

            diag_notes.append(f"{trigger_label}->OCR.space->Parse: {ocr_note} | {groq_err or ''}".strip(" |"))
            column_sorted_text = ocr_text
        elif ocr_err:
            diag_notes.append(f"{trigger_label}->OCR.space: {ocr_err}")

    # Case B: Clean Unicode Text Layer (`>= 100` chars, no legacy font corruption)
    else:
        local_qs, local_note = parse_mcqs_state_machine(column_sorted_text)
        if local_qs:
            return _sanitize_questions_list(local_qs), None
        diag_notes.append(f"LocalParser: {local_note}")

        repaired_qs, groq_err = await _structure_clean_ocr_text_via_groq(
            clean_ocr_text=column_sorted_text,
            progress_msg=progress_msg,
        )
        if repaired_qs:
            return _sanitize_questions_list(repaired_qs), None
        if groq_err:
            diag_notes.append(f"GroqStructurer: {groq_err}")

    sample_120 = re.sub(r"\s+", " ", (column_sorted_text or raw_combined)).strip()[:120] or "EMPTY"
    combined_reason = " -> ".join(diag_notes) if diag_notes else "No valid MCQs found"
    return [], (
        f"(Reason: Pages={page_count} | ExtractedChars={char_count} | "
        f"Error={combined_reason} | Sample={sample_120})"
    )


# -----------------------------------------------------------------------------
# Conversation Entry & Source Selection
# -----------------------------------------------------------------------------
def _source_selection_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 1. Copy-Paste Raw Text", callback_data="src_raw_text")],
            [InlineKeyboardButton("📊 2. CSV / Excel (.xlsx)", callback_data="src_spreadsheet")],
            [InlineKeyboardButton("📄 3. PDF File / Google Drive Link", callback_data="src_pdf")],
            [InlineKeyboardButton("🖼️ 4. Photo / Screenshot (OCR)", callback_data="src_image")],
            [InlineKeyboardButton("🤖 5. AI Topic / Exam Generator", callback_data="src_ai_gen")],
            [InlineKeyboardButton("❌ Cancel", callback_data="quiz_create_cancel")],
        ]
    )


@operator_only
async def create_quiz_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["quiz_draft"] = {}
    message = update.effective_message
    if not message:
        return ConversationHandler.END

    await message.reply_text(
        "🛠️ *Create New Quiz — Step 1: Choose Input Source*\n\n"
        "आप किस माध्यम से प्रश्न (MCQs) जोड़ना चाहते हैं? नीचे से एक विकल्प चुनें:\n"
        "_(रद्द करने के लिए /cancel भेजें)_",
        parse_mode="Markdown",
        reply_markup=_source_selection_keyboard(),
    )
    return STATE_SOURCE_SELECT


async def create_quiz_from_dashboard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END

    if not await is_authorized(user.id):
        await query.answer("⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    context.user_data["quiz_draft"] = {}

    if query.message:
        await query.message.reply_text(
            "🛠️ *Create New Quiz — Step 1: Choose Input Source*\n\n"
            "आप किस माध्यम से प्रश्न (MCQs) जोड़ना चाहते हैं? नीचे से एक विकल्प चुनें:\n"
            "_(रद्द करने के लिए /cancel भेजें)_",
            parse_mode="Markdown",
            reply_markup=_source_selection_keyboard(),
        )
    return STATE_SOURCE_SELECT


async def handle_source_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    await query.answer()
    choice = (query.data or "").strip()

    if choice == "quiz_create_cancel":
        context.user_data.pop("quiz_draft", None)
        context.user_data.pop("ai_params", None)
        await query.edit_message_text("❌ Quiz creation cancelled.")
        return ConversationHandler.END

    if choice == "src_raw_text":
        await query.edit_message_text(
            "📝 *Paste Raw Questions Text*\n\n"
            "एक साथ 1 से 100+ प्रश्न पेस्ट करें (Hindi, English या Bilingual)।\n"
            "👇 अब टेक्स्ट भेजें:",
            parse_mode="Markdown",
        )
        return STATE_AWAIT_RAW_TEXT

    if choice == "src_spreadsheet":
        await query.edit_message_text(
            "📊 *Upload CSV or Excel (.xlsx) File*\n\n"
            "कॉलम: `Question | Option A | Option B | Option C | Option D | Answer | Explanation`\n"
            "👇 अपनी `.csv` या `.xlsx` फ़ाइल अपलोड करें:",
            parse_mode="Markdown",
        )
        return STATE_AWAIT_SPREADSHEET

    if choice == "src_pdf":
        await query.edit_message_text(
            "📄 *Upload PDF or Send Google Drive Link*\n\n"
            "• **20MB से छोटी PDF:** सीधे यहाँ Document के रूप में अपलोड करें।\n"
            "• **20MB से 200MB+ PDF:** Google Drive का Public Share Link पेस्ट करें।\n\n"
            "👇 PDF फ़ाइल या Google Drive लिंक भेजें:",
            parse_mode="Markdown",
        )
        return WAITING_PDF

    if choice == "src_image":
        await query.edit_message_text(
            "🖼️ *Send Question Photo or Screenshot*\n\n"
            "किताब, नोट्स या स्क्रीनशॉट की साफ़ फोटो भेजें:\n"
            "👇 फोटो भेजें:",
            parse_mode="Markdown",
        )
        return STATE_AWAIT_IMAGE

    if choice == "src_ai_gen":
        await query.edit_message_text(
            "🤖 *AI Exam Pattern Quiz Generator — Step 1/6*\n\n"
            "किस परीक्षा (Exam Name) के पैटर्न पर प्रश्न बनाने हैं?\n"
            "उदाहरण: `UPSC Prelims`, `SSC CGL`, `BPSC`, `UP Police`, `NEET`",
            parse_mode="Markdown",
        )
        return STATE_AI_EXAM_NAME

    return STATE_SOURCE_SELECT


# -----------------------------------------------------------------------------
# Source 1: Raw Text Handler
# -----------------------------------------------------------------------------
async def handle_raw_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message or not message.text:
        return STATE_AWAIT_RAW_TEXT

    raw_text = message.text.strip()
    status_msg = await message.reply_text("⏳ प्रश्नों को पार्स किया जा रहा है...")

    all_mcqs = _sanitize_questions_list(parse_mcqs_with_regex(raw_text))

    if not all_mcqs:
        system_prompt = (
            "Extract ALL multiple-choice questions from the user's raw text into strict JSON. "
            "Preserve Hindi (Devanagari), English, Bilingual text, and emojis accurately. "
            "Each question must have 4 options and `correct_index` (0-3)."
        )
        try:
            chunk_size = 12000
            for i in range(0, len(raw_text), chunk_size):
                segment = raw_text[i : i + chunk_size]
                mcqs = await _extract_mcqs_ai([segment], system_prompt)
                all_mcqs.extend(mcqs)
        except Exception as exc:
            logger.exception("Raw text AI fallback failed:")
            await status_msg.edit_text(f"⚠️ टेक्स्ट पार्सिंग त्रुटि: {exc}\nकृपया दोबारा भेजें।")
            return STATE_AWAIT_RAW_TEXT

    if not all_mcqs:
        await status_msg.edit_text(
            "⚠️ इस टेक्स्ट से कोई वैध MCQ नहीं निकाला जा सका। कृपया स्पष्ट टेक्स्ट दोबारा भेजें।"
        )
        return STATE_AWAIT_RAW_TEXT

    context.user_data.setdefault("quiz_draft", {})["questions"] = _sanitize_questions_list(all_mcqs)
    await status_msg.edit_text(f"✅ सफलतापूर्वक *{len(all_mcqs)}* प्रश्न निकाल लिए गए हैं!", parse_mode="Markdown")
    return await _prompt_quiz_id(message)


# -----------------------------------------------------------------------------
# Source 2: CSV / Excel Handler
# -----------------------------------------------------------------------------
async def handle_spreadsheet_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message or not message.document:
        await message.reply_text("⚠️ कृपया एक वैध `.csv` या `.xlsx` फ़ाइल अपलोड करें।")
        return STATE_AWAIT_SPREADSHEET

    doc = message.document
    file_name = (doc.file_name or "").lower()
    if not (file_name.endswith(".csv") or file_name.endswith(".xlsx")):
        await message.reply_text("⚠️ केवल `.csv` या `.xlsx` फ़ाइलें ही समर्थित हैं। कृपया दूसरी फ़ाइल अपलोड करें।")
        return STATE_AWAIT_SPREADSHEET

    status_msg = await message.reply_text("⏳ स्प्रेडशीट पढ़ी जा रही है...")
    try:
        tg_file = await doc.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        raw_bytes = buf.getvalue()
        buf.close()

        questions = _parse_csv_bytes(raw_bytes) if file_name.endswith(".csv") else _parse_xlsx_bytes(raw_bytes)
        del raw_bytes
        gc.collect()

        if not questions:
            await status_msg.edit_text("⚠️ स्प्रेडशीट में कोई वैध प्रश्न नहीं मिला। कृपया दूसरी फ़ाइल आज़माएँ।")
            return STATE_AWAIT_SPREADSHEET

        context.user_data.setdefault("quiz_draft", {})["questions"] = _sanitize_questions_list(questions)
        await status_msg.edit_text(f"✅ स्प्रेडशीट से *{len(questions)}* प्रश्न लोड हो गए हैं!", parse_mode="Markdown")
        return await _prompt_quiz_id(message)
    except Exception as exc:
        logger.exception("Spreadsheet parse error:")
        await status_msg.edit_text(f"⚠️ Spreadsheet error: {exc}\nकृपया दूसरी फ़ाइल अपलोड करें।")
        return STATE_AWAIT_SPREADSHEET


# -----------------------------------------------------------------------------
# Source 3: PDF Handler (Cloud-Only OCR.space + Verbatim Groq JSON Structuring)
# -----------------------------------------------------------------------------
async def handle_pdf_or_link_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message:
        return WAITING_PDF

    status_msg = await message.reply_text("⏳ PDF पाइपलाइन शुरू हो रही है...")

    try:
        if os.path.exists(TEMP_PDF_PATH):
            os.remove(TEMP_PDF_PATH)

        if message.document:
            doc = message.document
            mime = (doc.mime_type or "").lower()
            fname = (doc.file_name or "").lower()
            if "pdf" not in mime and not fname.endswith(".pdf"):
                await status_msg.edit_text(
                    "⚠️ इस PDF से कोई वैध MCQ नहीं निकाला जा सका। कृपया दूसरी फ़ाइल आज़माएँ।\n"
                    "(Reason: Pages=0 | ExtractedChars=0 | Error=Uploaded file is not a PDF | Sample=EMPTY)"
                )
                return WAITING_PDF

            if doc.file_size and doc.file_size > MAX_DIRECT_FILE_BYTES:
                await status_msg.edit_text(
                    "⚠️ इस PDF से कोई वैध MCQ नहीं निकाला जा सका। कृपया दूसरी फ़ाइल आज़माएँ।\n"
                    "(Reason: Pages=0 | ExtractedChars=0 | Error=File >20MB — upload to Google Drive and share public link | Sample=EMPTY)"
                )
                return WAITING_PDF

            await status_msg.edit_text("📥 PDF डाउनलोड हो रही है...")
            tg_file = await doc.get_file()
            await tg_file.download_to_drive(custom_path=TEMP_PDF_PATH)

        elif message.text and ("drive.google.com" in message.text or "docs.google.com" in message.text):
            gdrive_url = message.text.strip()
            await status_msg.edit_text("🌐 Google Drive से बड़ी PDF स्ट्रीम हो रही है...")
            bytes_downloaded = await _download_gdrive_pdf_streamed(gdrive_url, TEMP_PDF_PATH)
            await status_msg.edit_text(
                f"✅ {bytes_downloaded / (1024 * 1024):.1f} MB PDF डाउनलोड पूर्ण। प्रश्न निकाले जा रहे हैं..."
            )
        else:
            await status_msg.edit_text(
                "⚠️ इस PDF से कोई वैध MCQ नहीं निकाला जा सका। कृपया दूसरी फ़ाइल आज़माएँ।\n"
                "(Reason: Pages=0 | ExtractedChars=0 | Error=Please send a PDF document or Google Drive link | Sample=EMPTY)"
            )
            return WAITING_PDF

        questions, diag_reason = await _run_upgraded_pdf_pipeline(
            TEMP_PDF_PATH, progress_msg=status_msg
        )

        if not questions:
            base_msg = "⚠️ इस PDF से कोई वैध MCQ नहीं निकाला जा सका। कृपया दूसरी फ़ाइल आज़माएँ।"
            full_msg = f"{base_msg}\n{diag_reason}" if diag_reason else base_msg
            await status_msg.edit_text(full_msg)
            return WAITING_PDF

        context.user_data.setdefault("quiz_draft", {})["questions"] = _sanitize_questions_list(questions)
        await status_msg.edit_text(
            f"✅ PDF प्रोसेसिंग पूर्ण! कुल *{len(questions)}* प्रश्न निकाले गए।",
            parse_mode="Markdown",
        )
        return await _prompt_quiz_id(message)

    except Exception as exc:
        logger.exception("PDF extraction exception in handle_pdf_or_link_input:")
        diag = (
            f"(Reason: Pages=0 | ExtractedChars=0 | Error={type(exc).__name__}: {str(exc)[:110]} | Sample=EMPTY)"
        )
        await status_msg.edit_text(
            f"⚠️ इस PDF से कोई वैध MCQ नहीं निकाला जा सका। कृपया दूसरी फ़ाइल आज़माएँ।\n{diag}"
        )
        return WAITING_PDF

    finally:
        if os.path.exists(TEMP_PDF_PATH):
            try:
                os.remove(TEMP_PDF_PATH)
            except OSError:
                pass
        gc.collect()


# -----------------------------------------------------------------------------
# Source 4: Photo / Screenshot OCR Handler
# -----------------------------------------------------------------------------
async def handle_image_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message:
        return STATE_AWAIT_IMAGE

    status_msg = await message.reply_text("⏳ इमेज से प्रश्न निकाले जा रहे हैं...")
    try:
        if message.photo:
            tg_file = await message.photo[-1].get_file()
            mime_type = "image/jpeg"
        elif message.document and (message.document.mime_type or "").startswith("image/"):
            tg_file = await message.document.get_file()
            mime_type = message.document.mime_type or "image/jpeg"
        else:
            await status_msg.edit_text("⚠️ कृपया एक वैध फोटो या इमेज फ़ाइल भेजें।")
            return STATE_AWAIT_IMAGE

        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        img_bytes = buf.getvalue()
        buf.close()

        system_prompt = (
            "Extract all multiple-choice questions visible in this image. "
            "Preserve Hindi (Devanagari), English, or Bilingual text accurately. "
            "Each question must have 4 options and `correct_index` (0-3)."
        )
        part = types.Part.from_bytes(data=img_bytes, mime_type=mime_type)
        questions = await _extract_mcqs_ai([part], system_prompt)
        del img_bytes, part
        gc.collect()

        if not questions:
            await status_msg.edit_text("⚠️ इमेज से कोई स्पष्ट MCQ नहीं मिल सका। कृपया साफ़ फोटो दोबारा भेजें।")
            return STATE_AWAIT_IMAGE

        context.user_data.setdefault("quiz_draft", {})["questions"] = _sanitize_questions_list(questions)
        await status_msg.edit_text(f"✅ इमेज से *{len(questions)}* प्रश्न निकाले गए!", parse_mode="Markdown")
        return await _prompt_quiz_id(message)
    except Exception:
        logger.exception("Image OCR error:")
        await status_msg.edit_text("⚠️ इमेज प्रोसेस करने में त्रुटि हुई। कृपया दूसरी साफ़ फोटो भेजें।")
        return STATE_AWAIT_IMAGE


# -----------------------------------------------------------------------------
# Source 5: AI Topic / Exam Generator
# -----------------------------------------------------------------------------
async def handle_ai_exam_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_AI_EXAM_NAME
    context.user_data["ai_params"] = {"exam_name": text}
    await update.effective_message.reply_text("📚 *Step 2/6:* विषय (Subject) दर्ज करें:", parse_mode="Markdown")
    return STATE_AI_SUBJECT


async def handle_ai_subject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_AI_SUBJECT
    clean_subj = sanitize_subject_or_topic(text, "General Studies")
    context.user_data["ai_params"]["subject"] = clean_subj
    context.user_data.setdefault("quiz_draft", {})["subject"] = clean_subj
    await update.effective_message.reply_text("🎯 *Step 3/6:* टॉपिक (Topic) दर्ज करें:", parse_mode="Markdown")
    return STATE_AI_TOPIC


async def handle_ai_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_AI_TOPIC
    clean_topic = sanitize_subject_or_topic(text, "Practice Set")
    context.user_data["ai_params"]["topic"] = clean_topic
    context.user_data.setdefault("quiz_draft", {})["topic"] = clean_topic

    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("🟢 Easy", callback_data="diff_Easy"),
            InlineKeyboardButton("🟡 Moderate", callback_data="diff_Moderate"),
            InlineKeyboardButton("🔴 Hard", callback_data="diff_Hard"),
        ]]
    )
    await update.effective_message.reply_text("⚡ *Step 4/6:* कठिनाई स्तर चुनें:", parse_mode="Markdown", reply_markup=kb)
    return STATE_AI_DIFFICULTY


async def handle_ai_difficulty(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_AI_DIFFICULTY
    await query.answer()
    diff = (query.data or "").replace("diff_", "")
    context.user_data["ai_params"]["difficulty"] = diff

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🇮🇳 Hindi", callback_data="lang_Hindi"), InlineKeyboardButton("🇬🇧 English", callback_data="lang_English")],
            [InlineKeyboardButton("🌐 Bilingual (Hindi + English)", callback_data="lang_Bilingual")],
        ]
    )
    await query.edit_message_text(f"✅ Difficulty: *{diff}*\n\n🗣️ *Step 5/6:* भाषा चुनें:", parse_mode="Markdown", reply_markup=kb)
    return STATE_AI_LANGUAGE


async def handle_ai_language(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_AI_LANGUAGE
    await query.answer()
    lang = (query.data or "").replace("lang_", "")
    context.user_data["ai_params"]["language"] = lang

    await query.edit_message_text(
        f"✅ Language: *{lang}*\n\n🔢 *Step 6/6:* कितने प्रश्न जनरेट करने हैं? (1 से 50):",
        parse_mode="Markdown",
    )
    return STATE_AI_COUNT


async def handle_ai_count_and_generate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        count = int((message.text or "").strip())
        if count < 1 or count > 50:
            raise ValueError
    except ValueError:
        await message.reply_text("⚠️ कृपया 1 से 50 के बीच एक वैध संख्या दर्ज करें।")
        return STATE_AI_COUNT

    params = context.user_data["ai_params"]
    status_msg = await message.reply_text(f"🤖 *{count}* परीक्षा-स्तरीय प्रश्न तैयार किए जा रहे हैं...", parse_mode="Markdown")

    system_prompt = (
        "You are a senior competitive exam question setter. Generate original, factually accurate MCQs "
        "matching the requested exam pattern, difficulty, and language with 4 options, `correct_index` (0-3), "
        "and a detailed explanation."
    )
    user_prompt = (
        f"Generate {count} MCQs | Exam: {params['exam_name']} | Subject: {params['subject']} | "
        f"Topic: {params['topic']} | Difficulty: {params['difficulty']} | Language: {params['language']}"
    )

    try:
        questions = await _extract_mcqs_ai([user_prompt], system_prompt)
        if not questions:
            await status_msg.edit_text("❌ AI प्रश्न जनरेट करने में विफल रहा। कृपया `/create` से पुनः प्रयास करें।", parse_mode="Markdown")
            return ConversationHandler.END

        draft = context.user_data.setdefault("quiz_draft", {})
        draft["questions"] = _sanitize_questions_list(questions)
        draft.setdefault("title", f"{params['exam_name']} - {params['topic']}")
        await status_msg.edit_text(f"✅ AI द्वारा *{len(questions)}* प्रश्न तैयार किए गए हैं!", parse_mode="Markdown")
        return await _prompt_quiz_id(message)
    except Exception:
        logger.exception("AI generation error:")
        await status_msg.edit_text("❌ AI generation failed. Please try again.")
        return ConversationHandler.END


# -----------------------------------------------------------------------------
# Step-by-Step Quiz Customization + Final Saved Branding vs Per-Quiz Override
# -----------------------------------------------------------------------------
async def _prompt_quiz_id(message: Any) -> int:
    suggested_id = f"QZ_{uuid.uuid4().hex[:6].upper()}"
    await message.reply_text(
        "🆔 *Quiz Customization — Step 1/9: Unique Quiz ID*\n\n"
        f"यूनिक `quiz_id` दर्ज करें (Auto-ID के लिए `auto` लिखें): `{suggested_id}`",
        parse_mode="Markdown",
    )
    return STATE_CUSTOM_QUIZ_ID


async def handle_custom_quiz_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    raw_id = (message.text or "").strip()

    if raw_id.lower() == "auto":
        quiz_id = f"QZ_{uuid.uuid4().hex[:6].upper()}"
    else:
        if not re.match(r"^[A-Za-z0-9_-]{3,32}$", raw_id):
            await message.reply_text("⚠️ Invalid Quiz ID! केवल 3–32 अक्षरों के A-Z, 0-9, `_` या `-` का उपयोग करें।")
            return STATE_CUSTOM_QUIZ_ID
        quiz_id = raw_id

    if await db.get_quiz(quiz_id) is not None:
        await message.reply_text(f"🚫 `{quiz_id}` पहले से मौजूद है! दूसरा ID दर्ज करें:", parse_mode="Markdown")
        return STATE_CUSTOM_QUIZ_ID

    context.user_data.setdefault("quiz_draft", {})["quiz_id"] = quiz_id
    await message.reply_text(
        f"✅ Quiz ID: `{quiz_id}`\n\n🏷️ *Step 2/9: Quiz Name / Title*\nक्विज़ का शीर्षक दर्ज करें:",
        parse_mode="Markdown",
    )
    return STATE_CUSTOM_TITLE


async def handle_custom_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    title = (update.effective_message.text or "").strip()
    if not title:
        return STATE_CUSTOM_TITLE
    draft = context.user_data.setdefault("quiz_draft", {})
    draft["title"] = title
    pre_subject = draft.get("subject", "")
    hint = f" (या `skip` लिखें `{pre_subject}` रखने के लिए)" if pre_subject else ""
    await update.effective_message.reply_text(f"📘 *Step 3/9: Subject*{hint}\nविषय दर्ज करें:", parse_mode="Markdown")
    return STATE_CUSTOM_SUBJECT


async def handle_custom_subject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_CUSTOM_SUBJECT
    draft = context.user_data.setdefault("quiz_draft", {})
    if text.lower() != "skip" or not draft.get("subject"):
        draft["subject"] = sanitize_subject_or_topic(text, "General Studies")
    else:
        draft["subject"] = sanitize_subject_or_topic(draft.get("subject"), "General Studies")
    pre_topic = draft.get("topic", "")
    hint = f" (या `skip` लिखें `{pre_topic}` रखने के लिए)" if pre_topic else ""
    await update.effective_message.reply_text(f"🔖 *Step 4/9: Topic*{hint}\nटॉपिक दर्ज करें:", parse_mode="Markdown")
    return STATE_CUSTOM_TOPIC


async def handle_custom_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_CUSTOM_TOPIC
    draft = context.user_data.setdefault("quiz_draft", {})
    if text.lower() != "skip" or not draft.get("topic"):
        draft["topic"] = sanitize_subject_or_topic(text, "Practice Set")
    else:
        draft["topic"] = sanitize_subject_or_topic(draft.get("topic"), "Practice Set")

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("10s", callback_data="tmr_10"), InlineKeyboardButton("15s", callback_data="tmr_15"), InlineKeyboardButton("30s", callback_data="tmr_30")],
            [InlineKeyboardButton("45s", callback_data="tmr_45"), InlineKeyboardButton("60s", callback_data="tmr_60")],
        ]
    )
    await update.effective_message.reply_text(
        "⏱️ *Step 5/9: Timer Per Question*\nबटन चुनें या सेकंड टाइप करें:",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return STATE_CUSTOM_TIMER


async def handle_custom_timer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_TIMER
    await query.answer()
    seconds = int((query.data or "tmr_30").replace("tmr_", ""))
    context.user_data.setdefault("quiz_draft", {})["timer"] = seconds
    return await _prompt_negative_marking(query.message, edit=True, timer_val=seconds)


async def handle_custom_timer_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        seconds = int((update.effective_message.text or "").strip())
        if seconds < 5 or seconds > 600:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("⚠️ कृपया 5 से 600 सेकंड के बीच संख्या लिखें।")
        return STATE_CUSTOM_TIMER
    context.user_data.setdefault("quiz_draft", {})["timer"] = seconds
    return await _prompt_negative_marking(update.effective_message, edit=False, timer_val=seconds)


async def _prompt_negative_marking(message: Any, edit: bool, timer_val: int) -> int:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("0 (None)", callback_data="neg_0"), InlineKeyboardButton("0.25", callback_data="neg_0.25"), InlineKeyboardButton("0.33", callback_data="neg_0.33")],
            [InlineKeyboardButton("0.50", callback_data="neg_0.50"), InlineKeyboardButton("1.0", callback_data="neg_1.0")],
        ]
    )
    text = f"✅ Timer: *{timer_val}s*\n\n➖ *Step 6/9: Negative Marking*\nचुनें या संख्या टाइप करें:"
    if edit:
        await message.edit_text(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await message.reply_text(text, parse_mode="Markdown", reply_markup=kb)
    return STATE_CUSTOM_NEGATIVE


async def handle_custom_negative_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_NEGATIVE
    await query.answer()
    neg_val = float((query.data or "neg_0").replace("neg_", ""))
    context.user_data.setdefault("quiz_draft", {})["negative_marking"] = neg_val
    return await _prompt_shuffle_questions(query.message, edit=True, neg_val=neg_val)


async def handle_custom_negative_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        neg_val = round(float((update.effective_message.text or "").strip()), 4)
        if neg_val < 0 or neg_val > 10:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("⚠️ कृपया 0 से 10 के बीच संख्या लिखें।")
        return STATE_CUSTOM_NEGATIVE
    context.user_data.setdefault("quiz_draft", {})["negative_marking"] = neg_val
    return await _prompt_shuffle_questions(update.effective_message, edit=False, neg_val=neg_val)


async def _prompt_shuffle_questions(message: Any, edit: bool, neg_val: float) -> int:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes", callback_data="shufq_yes"), InlineKeyboardButton("❌ No", callback_data="shufq_no")]])
    text = f"✅ Negative Marking: *-{neg_val}*\n\n🔀 *Step 7/9: Shuffle Questions?*"
    if edit:
        await message.edit_text(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await message.reply_text(text, parse_mode="Markdown", reply_markup=kb)
    return STATE_CUSTOM_SHUFFLE_Q


async def handle_custom_shuffle_q(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_SHUFFLE_Q
    await query.answer()
    shuffle_q = query.data == "shufq_yes"
    context.user_data.setdefault("quiz_draft", {})["shuffle_questions"] = shuffle_q

    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes", callback_data="shufopt_yes"), InlineKeyboardButton("❌ No", callback_data="shufopt_no")]])
    await query.edit_message_text(
        f"✅ Shuffle Questions: *{'Yes' if shuffle_q else 'No'}*\n\n🔀 *Step 8/9: Shuffle Options?*",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return STATE_CUSTOM_SHUFFLE_OPT


# Step 9/9: Final Branding Choice — Saved Branding Defaults vs Per-Quiz Customization
async def handle_custom_shuffle_opt_prompt_branding(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_SHUFFLE_OPT
    await query.answer()
    shuffle_opt = query.data == "shufopt_yes"
    context.user_data.setdefault("quiz_draft", {})["shuffle_options"] = shuffle_opt

    user_id = update.effective_user.id if update.effective_user else 0
    saved_preset = _hydrate_branding_defaults(await db.get_pdf_preset(user_id))
    saved_layout = LAYOUT_LABELS.get(saved_preset["layout_mode"], "Type 2: Explanation Just Below Answer")

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Use Saved Branding (Apply /branding defaults)", callback_data="pdfb_default")],
            [InlineKeyboardButton("🎨 Customize for This Quiz", callback_data="pdfb_custom")],
        ]
    )
    await query.edit_message_text(
        f"✅ Shuffle Options: *{'Yes' if shuffle_opt else 'No'}*\n\n"
        "🎨 *Step 9/9: Post-Quiz Explanation PDF Branding & Layout*\n"
        f"• *Saved Header:* `{saved_preset.get('header_text') or 'Practice Test Series'}` (`{saved_preset['header_color']}`)\n"
        f"• *Saved Layout:* `{saved_layout}`\n"
        f"• *Highlight Color:* `{saved_preset['highlight_color']}` | *Watermark:* `{saved_preset.get('watermark_text') or 'None'}`\n\n"
        "नीचे से एक विकल्प चुनें:",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return STATE_CUSTOM_PDF_CHOICE


async def handle_custom_pdf_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_PDF_CHOICE
    await query.answer()

    if query.data == "pdfb_default":
        user_id = update.effective_user.id if update.effective_user else 0
        saved_preset = _hydrate_branding_defaults(await db.get_pdf_preset(user_id))
        context.user_data.setdefault("quiz_draft", {})["pdf_branding"] = saved_preset
        return await _finalize_and_save_quiz(query.message, context, user=update.effective_user, edit=True)

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("1️⃣ Type 1 — Answer Highlight Only", callback_data="pdflay:type_1")],
            [InlineKeyboardButton("2️⃣ Type 2 — Explanation Just Below Answer", callback_data="pdflay:type_2")],
            [InlineKeyboardButton("3️⃣ Type 3 — Test Series (Answer Key at End)", callback_data="pdflay:type_3")],
        ]
    )
    await query.edit_message_text(
        "📐 *Customize for This Quiz (1/5): Choose PDF Layout Type*\n\n"
        "• **Type 1:** केवल सही विकल्प हाइलाइट होगा (बिना व्याख्या)\n"
        "• **Type 2:** हर प्रश्न के ठीक नीचे सही उत्तर और व्याख्या\n"
        "• **Type 3:** पहले भाग में केवल प्रश्न-विकल्प और अंत में Answer Key + व्याख्या",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return STATE_CUSTOM_PDF_LAYOUT


async def handle_custom_pdf_layout_select(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_PDF_LAYOUT
    await query.answer()

    layout_code = (query.data or "pdflay:type_2").split(":", 1)[1]
    pdf_cfg = context.user_data.setdefault("quiz_draft", {}).setdefault("pdf_branding", {})
    pdf_cfg["layout_mode"] = layout_code

    await query.edit_message_text(
        f"✅ Layout selected: *{LAYOUT_LABELS.get(layout_code, layout_code)}*\n\n"
        "🏛️ *Customize for This Quiz (2/5): Institute / Header Title*\n"
        "PDF के सबसे ऊपर दिखने वाला संस्थान/लाइब्रेरी का नाम दर्ज करें (या `skip` लिखें):",
        parse_mode="Markdown",
    )
    return STATE_CUSTOM_PDF_HEADER


async def handle_custom_pdf_header(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    val = (update.effective_message.text or "").strip()
    pdf_cfg = context.user_data.setdefault("quiz_draft", {}).setdefault("pdf_branding", {})
    if val.lower() != "skip":
        pdf_cfg["header_text"] = val

    await update.effective_message.reply_text(
        "💧 *Customize for This Quiz (3/5): Diagonal Watermark Text*\n"
        "हर पेज पर तिरछा दिखने वाला वॉटरमार्क टेक्स्ट लिखें (नहीं चाहिए तो `skip` लिखें):",
        parse_mode="Markdown",
    )
    return STATE_CUSTOM_PDF_WATERMARK


async def handle_custom_pdf_watermark(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    val = (update.effective_message.text or "").strip()
    pdf_cfg = context.user_data.setdefault("quiz_draft", {}).setdefault("pdf_branding", {})
    if val.lower() != "skip":
        pdf_cfg["watermark_text"] = val
        pdf_cfg["watermark_enabled"] = True

    await update.effective_message.reply_text(
        "📞 *Customize for This Quiz (4/5): Footer / Contact Info*\n"
        "हर पेज के नीचे दिखने वाला संपर्क नंबर / पता / Telegram लिंक लिखें (या `skip` लिखें):",
        parse_mode="Markdown",
    )
    return STATE_CUSTOM_PDF_FOOTER


async def handle_custom_pdf_footer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    val = (update.effective_message.text or "").strip()
    pdf_cfg = context.user_data.setdefault("quiz_draft", {}).setdefault("pdf_branding", {})
    if val.lower() != "skip":
        pdf_cfg["footer_text"] = val

    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔵 Royal Blue + Emerald", callback_data="pdfcol:#1E3A8A:#16A34A"),
                InlineKeyboardButton("🟠 Saffron + Crimson", callback_data="pdfcol:#D97706:#DC2626"),
            ],
            [
                InlineKeyboardButton("🟣 Indigo + Purple", callback_data="pdfcol:#312E81:#7C3AED"),
                InlineKeyboardButton("⬛ Classic Slate + Green", callback_data="pdfcol:#0F172A:#16A34A"),
            ],
            [InlineKeyboardButton("⏭️ Keep My Saved Colors", callback_data="pdfcol:skip")],
        ]
    )
    await update.effective_message.reply_text(
        "🎨 *Customize for This Quiz (5/5): Color Theme (Header & Answer Highlight)*\n"
        "नीचे से कलर थीम चुनें या 2 Hex कोड लिखें (जैसे `#1E3A8A #16A34A`):",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return STATE_CUSTOM_PDF_COLORS


async def handle_custom_pdf_colors_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_PDF_COLORS
    await query.answer()

    data = query.data or ""
    if data != "pdfcol:skip":
        parts = data.split(":")
        if len(parts) == 3:
            pdf_cfg = context.user_data.setdefault("quiz_draft", {}).setdefault("pdf_branding", {})
            pdf_cfg["header_color"] = parts[1]
            pdf_cfg["header_hex"] = parts[1]
            pdf_cfg["highlight_color"] = parts[2]
            pdf_cfg["highlight_hex"] = parts[2]

    return await _finalize_and_save_quiz(query.message, context, user=update.effective_user, edit=True)


async def handle_custom_pdf_colors_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.effective_message.text or "").strip()
    hex_codes = re.findall(r"#?[0-9A-Fa-f]{6}", raw)
    if not hex_codes:
        await update.effective_message.reply_text(
            "⚠️ कृपया कम से कम एक सही 6-अंकों का Hex कोड लिखें (जैसे `#1E3A8A` या `#1E3A8A #16A34A`)।"
        )
        return STATE_CUSTOM_PDF_COLORS

    pdf_cfg = context.user_data.setdefault("quiz_draft", {}).setdefault("pdf_branding", {})
    first_hex = (hex_codes[0] if hex_codes[0].startswith("#") else f"#{hex_codes[0]}").upper()
    pdf_cfg["header_color"] = first_hex
    pdf_cfg["header_hex"] = first_hex
    if len(hex_codes) >= 2:
        second_hex = (hex_codes[1] if hex_codes[1].startswith("#") else f"#{hex_codes[1]}").upper()
        pdf_cfg["highlight_color"] = second_hex
        pdf_cfg["highlight_hex"] = second_hex

    return await _finalize_and_save_quiz(update.effective_message, context, user=update.effective_user, edit=False)


async def _finalize_and_save_quiz(
    message: Any,
    context: ContextTypes.DEFAULT_TYPE,
    user: Any,
    edit: bool,
) -> int:
    draft = context.user_data.get("quiz_draft", {})
    user_id = user.id if user else 0
    pdf_branding = draft.get("pdf_branding", {})

    clean_subject = sanitize_subject_or_topic(draft.get("subject"), "General Studies")
    clean_topic = sanitize_subject_or_topic(draft.get("topic"), "Practice Set")
    clean_questions = _sanitize_questions_list(draft.get("questions", []))

    quiz_doc: Dict[str, Any] = {
        "quiz_id": draft["quiz_id"],
        "title": draft["title"],
        "subject": clean_subject,
        "topic": clean_topic,
        "timer": draft["timer"],
        "negative_marking": draft["negative_marking"],
        "shuffle_questions": draft["shuffle_questions"],
        "shuffle_options": draft["shuffle_options"],
        "pdf_branding": pdf_branding,
        "questions": clean_questions,
        "created_by": user_id,
        "created_at": datetime.now(timezone.utc),
    }

    try:
        saved_id = await db.save_quiz(quiz_doc)
        q_count = len(quiz_doc["questions"])
        layout_label = LAYOUT_LABELS.get(pdf_branding.get("layout_mode", "type_2"), "Type 2")

        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("▶️ Start Live Quiz Now", callback_data=f"dash:start:{saved_id}")],
                [InlineKeyboardButton("📄 Preview Custom PDF Now", callback_data=f"dash:pdf:{saved_id}")],
            ]
        )

        summary = (
            "🎉 *Quiz Successfully Created & Saved!*\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 *Quiz ID:* `{saved_id}`\n"
            f"🏷️ *Title:* {quiz_doc['title']}\n"
            f"📘 *Subject:* {quiz_doc['subject']} | *Topic:* {quiz_doc['topic']}\n"
            f"❓ *Questions:* {q_count} | ⏱️ *Timer:* {quiz_doc['timer']}s | ➖ *Neg:* -{quiz_doc['negative_marking']}\n"
            f"📐 *PDF Layout:* {layout_label}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✅ क्विज़ समाप्त होते ही ग्रुप में यह कस्टमाइज़्ड Explanation PDF + 3-Mode Offline HTML फ़ाइल और हर मेंबर को पर्सनल Wrong-Only नोट्स अपने आप मिल जाएँगे!"
        )
        if edit:
            await message.edit_text(summary, parse_mode="Markdown", reply_markup=kb)
        else:
            await message.reply_text(summary, parse_mode="Markdown", reply_markup=kb)
    except Exception as exc:
        err_txt = f"❌ Database error while saving quiz: {exc}"
        if edit:
            await message.edit_text(err_txt)
        else:
            await message.reply_text(err_txt)
    finally:
        context.user_data.pop("quiz_draft", None)
        context.user_data.pop("ai_params", None)
        gc.collect()

    return ConversationHandler.END


async def cancel_quiz_creation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    context.user_data.pop("quiz_draft", None)
    context.user_data.pop("ai_params", None)
    if os.path.exists(TEMP_PDF_PATH):
        try:
            os.remove(TEMP_PDF_PATH)
        except OSError:
            pass
    gc.collect()
    if update.effective_message:
        await update.effective_message.reply_text("❌ Quiz creation aborted.")
    return ConversationHandler.END


def build_quiz_creator_handler() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("create", create_quiz_start),
            CommandHandler("create_quiz", create_quiz_start),
            CallbackQueryHandler(create_quiz_from_dashboard_callback, pattern=r"^dash:create_quiz$"),
        ],
        states={
            STATE_SOURCE_SELECT: [
                CallbackQueryHandler(
                    handle_source_selection,
                    pattern=r"^(src_raw_text|src_spreadsheet|src_pdf|src_image|src_ai_gen|quiz_create_cancel)$",
                ),
            ],
            STATE_AWAIT_RAW_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_raw_text_input)],
            STATE_AWAIT_SPREADSHEET: [MessageHandler(filters.Document.ALL, handle_spreadsheet_input)],
            WAITING_PDF: [MessageHandler(filters.Document.PDF | (filters.TEXT & ~filters.COMMAND), handle_pdf_or_link_input)],
            STATE_AWAIT_IMAGE: [MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_image_input)],
            STATE_AI_EXAM_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_exam_name)],
            STATE_AI_SUBJECT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_subject)],
            STATE_AI_TOPIC: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_topic)],
            STATE_AI_DIFFICULTY: [CallbackQueryHandler(handle_ai_difficulty, pattern=r"^diff_")],
            STATE_AI_LANGUAGE: [CallbackQueryHandler(handle_ai_language, pattern=r"^lang_")],
            STATE_AI_COUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_count_and_generate)],
            STATE_CUSTOM_QUIZ_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_quiz_id)],
            STATE_CUSTOM_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_title)],
            STATE_CUSTOM_SUBJECT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_subject)],
            STATE_CUSTOM_TOPIC: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_topic)],
            STATE_CUSTOM_TIMER: [
                CallbackQueryHandler(handle_custom_timer_callback, pattern=r"^tmr_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_timer_text),
            ],
            STATE_CUSTOM_NEGATIVE: [
                CallbackQueryHandler(handle_custom_negative_callback, pattern=r"^neg_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_negative_text),
            ],
            STATE_CUSTOM_SHUFFLE_Q: [CallbackQueryHandler(handle_custom_shuffle_q, pattern=r"^shufq_")],
            STATE_CUSTOM_SHUFFLE_OPT: [CallbackQueryHandler(handle_custom_shuffle_opt_prompt_branding, pattern=r"^shufopt_")],
            STATE_CUSTOM_PDF_CHOICE: [CallbackQueryHandler(handle_custom_pdf_choice, pattern=r"^pdfb_")],
            STATE_CUSTOM_PDF_LAYOUT: [CallbackQueryHandler(handle_custom_pdf_layout_select, pattern=r"^pdflay:")],
            STATE_CUSTOM_PDF_HEADER: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_pdf_header)],
            STATE_CUSTOM_PDF_WATERMARK: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_pdf_watermark)],
            STATE_CUSTOM_PDF_FOOTER: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_pdf_footer)],
            STATE_CUSTOM_PDF_COLORS: [
                CallbackQueryHandler(handle_custom_pdf_colors_callback, pattern=r"^pdfcol:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_pdf_colors_text),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_quiz_creation),
            CallbackQueryHandler(handle_source_selection, pattern=r"^quiz_create_cancel$"),
        ],
        name="quiz_creator_conversation",
        persistent=False,
        allow_reentry=True,
    )


def register_quiz_creator_handlers(application: Any, group: int = 0) -> None:
    application.add_handler(build_quiz_creator_handler(), group=group)
