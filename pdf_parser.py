# -*- coding: utf-8 -*-
"""
Unified Low-RAM 3-Tier PDF MCQ Parser (`pdf_parser.py`).

Solves all Indian competitive exam PDF formats in one crash-proof pipeline:
  - Tier 1 (Local 2-Column `fitz` + Flexible State-Machine Parser):
      * Extracts 2-column spatial blocks (`x0 < width * 0.48` vs `>= width * 0.48`),
        normalizes Unicode dashes (`re.sub(r'[\u2010-\u2015\u2212]', '-', text)`),
        strips noisy watermarks (`TG:`, `@...`, `click here`, `PdfXpert`, `G-11`, `B-13`),
        and matches flexible Hindi/English answer anchors (`(?:उत्तर|उतर|Ans\.?)\s*[-:ः]?\s*\(?([a-eA-E\*])`).
      * Never aborts local parsing when `len(text.strip()) >= 100`. If >= 1 valid MCQ is found,
        returns immediately with zero API calls.
  - Tier 2 (Scanned / Image-Only PDF Cloud OCR via OCR.space — Zero Local RAM Spike):
      * Triggered when `fitz` extracts `< 100` characters across the PDF.
      * Renders each page at `130 DPI` Grayscale JPEG (`quality=75`, downscaled to max width
        `1100 px`), sends via `httpx` to `https://api.ocr.space/parse/image`
        (`os.getenv("OCR_SPACE_API_KEY", "helloworld")`, `language="hin"`, `OCREngine=2`),
        cleans memory with `gc.collect()` after every page, and passes the clean Unicode text
        through Tier 1's State-Machine parser (and Tier 3 if needed).
  - Tier 3 (Groq Active Text-Model Repair & Extraction):
      * Triggered when extracted/OCR text has `>= 100` chars (e.g. legacy KrutiDev/Chanakya fonts
        or irregular spacing) but local regex found `0` MCQs.
      * Sends the text in safe chunks to Groq (`os.getenv("GROQ_API_KEY")`) using active text
        models (`qwen/qwen3.8-27b`, fallback `openai/gpt-oss-120b` or first active chat model
        from `client.models.list()`) with `response_format={"type": "json_object"}`.
  - Exact Diagnostic Output on Failure:
      * Keeps user in `WAITING_PDF` state and returns:
        `(Reason: Pages={page_count} | ExtractedChars={char_count} | Error={exact_reason} | Sample={clean_text[:120]})`
"""

import asyncio
import gc
import io
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
import httpx
from groq import AsyncGroq
from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from telegram.error import BadRequest

logger = logging.getLogger("quiz_bot.pdf_parser")

# Keep exported constants for compatibility with quiz_creator.py imports
PRIMARY_GEMINI_MODEL = "gemini-4-hydrogen"
FALLBACK_GEMINI_MODEL = "gemini-3.8-flash"

OCR_SPACE_ENDPOINT = "https://api.ocr.space/parse/image"
OCR_RENDER_DPI = 130
OCR_JPEG_QUALITY = 75
OCR_MAX_WIDTH = 1100

PREFERRED_GROQ_TEXT_MODELS = (
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
)

# Line-level watermark & running header/footer filters
NOISE_LINE_RE = re.compile(
    r"(?i)(click\s+here|@freepdf|@pdftaskari|@pdfxpert|@po|ig:@|search\s+on\s+tg"
    r"|^tg:?$|^pdfxpert$|^pert$|^kert$|^b-\d+$|^g-\d+$|^ca-\d+$"
    r"|^सामान्य\s+अध्ययन$|^भारतीय\s+इतिहास$|^रतीय\s+इतिहास$)"
)

# Flexible Hindi/English answer anchor (`उत्तर-(d)`, `उतर- (c)`, `उत्तरः (c)`, `Ans. (a)`, `(c&d)`, `(*)`)
ANSWER_ANCHOR_RE = re.compile(
    r"(?:उत्तर|उतर|Ans\.?)\s*[-:ः]?\s*\(?([a-eA-E\*])(?:\s*[&,]\s*([a-eA-E]))?\)?"
)

# Inline/multi-option splitter on a single line: `(a) ... (b) ...`
INLINE_OPTION_RE = re.compile(r"\(([a-eA-E])\)\s*(.*?)(?=\s*\([a-eA-E]\)|$)")

# Outer question start pattern at line start
QUESTION_START_RE = re.compile(r"^(?:Q\s*)?\d{1,4}[\.\)]\s+")

# Exam citation line pattern
EXAM_TAG_RE = re.compile(
    r"^(?:U\.P\.|6\dth|Uttarakhand|Chhattisgarh|TGT|UP\s+PGT|UPPSC|UK\s+PSC|NVS|I\.A\.S\.|B\.P\.S\.C\.|M\.P\.|R\.A\.S\.)"
)


class ParsedMCQ(BaseModel):
    question: str = Field(..., min_length=2)
    options: List[str] = Field(..., min_length=4, max_length=5)
    correct_index: int = Field(..., ge=0, le=4)
    explanation: str = Field(default="")


class ParsedMCQBatch(BaseModel):
    questions: List[ParsedMCQ] = Field(default_factory=list)


def _normalize_dashes(text: str) -> str:
    """Normalize all Unicode hyphens/en-dashes/em-dashes/minus signs to ASCII `-`."""
    return re.sub(r"[\u2010-\u2015\u2212]", "-", text)


def _sanitize_sample(text: str, max_len: int = 120) -> str:
    """Return a single-line safe sample up to `max_len` chars for Telegram diagnostic replies."""
    compact = re.sub(r"\s+", " ", (text or "")).strip()
    if not compact:
        return "EMPTY"
    return compact[:max_len]


def _filter_noise_lines(raw_text: str) -> str:
    """Normalize dashes and strip watermark lines/handles while keeping question content intact."""
    if not raw_text:
        return ""
    text = _normalize_dashes(raw_text.replace("\r\n", "\n").replace("\r", "\n"))
    cleaned_lines: List[str] = []
    for raw_line in text.split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if NOISE_LINE_RE.search(stripped):
            continue
        line = re.sub(r"(?i)\b(?:TG|IG)\s*:\s*@[A-Za-z0-9_]*", "", stripped)
        line = re.sub(r"(?i)click\s+here\s*[-:]?\s*@?[A-Za-z0-9_]*", "", line)
        line = re.sub(r"(?i)@(?:freepdfhall|pdftaskari|pdfxpert)[A-Za-z0-9_]*", "", line)
        line = line.strip()
        if line and not NOISE_LINE_RE.search(line):
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def extract_column_aware_page_text(page: fitz.Page) -> Tuple[str, int]:
    """
    2-Column Spatial Extraction (`fitz`).
    Extracts `page.get_text("blocks")`, separates Left Column (`x0 < width * 0.48`)
    and Right Column (`x0 >= width * 0.48`), sorts each column top-to-bottom (`y0`),
    normalizes dashes, strips watermarks, and returns `(cleaned_text, block_count)`.
    """
    blocks = page.get_text("blocks")
    text_blocks = [
        b for b in blocks if len(b) >= 7 and b[6] == 0 and str(b[4]).strip()
    ]
    block_count = len(text_blocks)
    if not text_blocks:
        return _filter_noise_lines(page.get_text("text")), 0

    split_x = float(page.rect.width or 595.0) * 0.48

    left_col: List[Any] = []
    right_col: List[Any] = []

    for b in text_blocks:
        x0 = float(b[0])
        if x0 < split_x:
            left_col.append(b)
        else:
            right_col.append(b)

    left_col.sort(key=lambda b: (round(float(b[1]), 1), round(float(b[0]), 1)))
    right_col.sort(key=lambda b: (round(float(b[1]), 1), round(float(b[0]), 1)))

    merged_blocks = left_col + right_col
    raw_joined = "\n".join(str(b[4]).strip() for b in merged_blocks)
    return _filter_noise_lines(raw_joined), block_count


def normalize_mcq_dicts(raw_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Normalize parsed MCQs into canonical 4-option schema:
      `{"question": str, "options": list[str] (4 items), "correct_index": int (0..3), "explanation": str}`
    Resolves `"उपर्युक्त प्रश्न की व्याख्या देखें"` from the immediately preceding question's explanation.
    """
    normalized: List[Dict[str, Any]] = []
    last_valid_explanation = ""
    letter_map = {"a": 0, "b": 1, "c": 2, "d": 3, "e": 4}

    for item in raw_items:
        try:
            q_text = str(item.get("question", "")).strip()
            if len(q_text) < 2:
                continue

            raw_opts = item.get("options", [])
            if isinstance(raw_opts, dict):
                opts = [
                    str(raw_opts.get(k, "")).strip()
                    for k in ("a", "b", "c", "d", "e", "A", "B", "C", "D", "E")
                    if str(raw_opts.get(k, "")).strip()
                ]
            else:
                opts = [str(o).strip() for o in raw_opts if str(o).strip()]

            if len(opts) < 4:
                continue

            raw_ans = item.get("correct_index", item.get("correct_option_index", 0))
            if isinstance(raw_ans, str) and raw_ans.strip().lower() in letter_map:
                c_idx = letter_map[raw_ans.strip().lower()]
            else:
                c_idx = int(raw_ans)

            # Handle 5-option BPSC/Ghatna Chakra questions `(a)-(e)` cleanly within 4-option limit
            if len(opts) >= 5:
                if c_idx == 4:
                    opts = [opts[0], opts[1], opts[2], opts[4]]
                    c_idx = 3
                else:
                    opts = opts[:4]

            if c_idx < 0 or c_idx > 3:
                c_idx = 0

            exp = str(item.get("explanation", "") or "").strip()
            if exp and (
                "उपर्युक्त प्रश्न की व्याख्या देखें" in exp
                or "उपर्युक्त की व्याख्या देखें" in exp
            ):
                if last_valid_explanation:
                    exp = last_valid_explanation
            elif exp:
                last_valid_explanation = exp

            normalized.append(
                {
                    "question": q_text,
                    "options": opts[:4],
                    "correct_index": c_idx,
                    "explanation": exp,
                }
            )
        except (ValueError, TypeError, ValidationError):
            continue

    return normalized


# -----------------------------------------------------------------------------
# Tier 1: Local Anchor-Based State-Machine MCQ Parser
# -----------------------------------------------------------------------------
def parse_mcqs_state_machine(full_text: str) -> Tuple[List[Dict[str, Any]], str]:
    """
    Anchor-based state-machine parser tailored for Ghatna Chakra, Drishti NCERT,
    and single-column Hindi/English MCQ sheets.
    Returns `(normalized_questions, diagnostic_note)`.
    """
    cleaned = _filter_noise_lines(full_text)
    if not cleaned:
        return [], "No readable text left after cleaning watermarks"

    lines = [ln.strip() for ln in cleaned.split("\n") if ln.strip()]
    if not lines:
        return [], "Text contained 0 non-empty lines"

    anchor_indices: List[Tuple[int, re.Match[str]]] = []
    for idx, line in enumerate(lines):
        m = ANSWER_ANCHOR_RE.search(line)
        if m:
            anchor_indices.append((idx, m))

    if not anchor_indices:
        return [], "No 'उत्तर-' or 'Ans:' answer lines matched"

    letter_to_idx = {"a": 0, "b": 1, "c": 2, "d": 3, "e": 4, "*": 0}
    raw_questions: List[Dict[str, Any]] = []
    prev_explanation_end_line = 0

    for a_pos, (ans_line_idx, ans_match) in enumerate(anchor_indices):
        next_ans_line_idx = (
            anchor_indices[a_pos + 1][0]
            if a_pos + 1 < len(anchor_indices)
            else len(lines)
        )

        q_start_line_idx: Optional[int] = None
        for scan_idx in range(prev_explanation_end_line, ans_line_idx):
            if QUESTION_START_RE.match(lines[scan_idx]):
                q_start_line_idx = scan_idx
                break

        if q_start_line_idx is None:
            q_start_line_idx = prev_explanation_end_line

        pre_anchor_lines = lines[q_start_line_idx:ans_line_idx]
        ans_line_prefix = lines[ans_line_idx][: ans_match.start()].strip()
        if ans_line_prefix:
            pre_anchor_lines = pre_anchor_lines + [ans_line_prefix]

        if not pre_anchor_lines:
            continue

        first_opt_line_idx: Optional[int] = None
        for rel_i, ln in enumerate(pre_anchor_lines):
            if re.search(r"\([aA]\)\s*", ln):
                first_opt_line_idx = rel_i
                break

        if first_opt_line_idx is None:
            continue

        stem_lines = list(pre_anchor_lines[:first_opt_line_idx])
        first_opt_line = pre_anchor_lines[first_opt_line_idx]
        opt_a_pos = re.search(r"\([aA]\)\s*", first_opt_line)
        if opt_a_pos and opt_a_pos.start() > 0:
            prefix_stem = first_opt_line[: opt_a_pos.start()].strip()
            if prefix_stem:
                stem_lines.append(prefix_stem)
            opt_lines = [first_opt_line[opt_a_pos.start() :]] + pre_anchor_lines[first_opt_line_idx + 1 :]
        else:
            opt_lines = pre_anchor_lines[first_opt_line_idx:]

        raw_stem = "\n".join(stem_lines).strip()
        question_stem = QUESTION_START_RE.sub("", raw_stem, count=1).strip()

        options_dict: Dict[str, str] = {}
        current_opt_key: Optional[str] = None

        for o_line in opt_lines:
            if EXAM_TAG_RE.match(o_line) and len(options_dict) >= 4:
                continue

            matches = list(INLINE_OPTION_RE.finditer(o_line))
            if matches:
                leading_text = o_line[: matches[0].start()].strip()
                if leading_text and current_opt_key and current_opt_key in options_dict:
                    options_dict[current_opt_key] = (
                        options_dict[current_opt_key] + " " + leading_text
                    ).strip()

                for m in matches:
                    key = m.group(1).lower()
                    val = m.group(2).strip()
                    options_dict[key] = val
                    current_opt_key = key
            else:
                if current_opt_key and current_opt_key in options_dict:
                    options_dict[current_opt_key] = (
                        options_dict[current_opt_key] + " " + o_line
                    ).strip()

        ordered_keys = [k for k in ("a", "b", "c", "d", "e") if k in options_dict and options_dict[k]]
        if len(ordered_keys) < 4 or not question_stem:
            continue

        options_list = [options_dict[k] for k in ordered_keys]

        primary_char = ans_match.group(1).lower()
        secondary_char = (ans_match.group(2) or "").lower()
        correct_idx = letter_to_idx.get(primary_char, 0)

        exp_lines: List[str] = []
        ans_line_suffix = lines[ans_line_idx][ans_match.end() :].strip()
        ans_line_suffix = re.sub(r"^[:\-]+\s*", "", ans_line_suffix).strip()
        if ans_line_suffix and not EXAM_TAG_RE.match(ans_line_suffix):
            exp_lines.append(ans_line_suffix)

        exp_end_line = next_ans_line_idx
        for scan_idx in range(ans_line_idx + 1, next_ans_line_idx):
            cand = lines[scan_idx]
            if QUESTION_START_RE.match(cand):
                has_upcoming_opt_a = any(
                    re.search(r"\([aA]\)\s*", lines[k])
                    for k in range(scan_idx, min(scan_idx + 15, next_ans_line_idx + 1))
                )
                if has_upcoming_opt_a:
                    exp_end_line = scan_idx
                    break

            if EXAM_TAG_RE.match(cand):
                continue
            exp_lines.append(cand)

        prev_explanation_end_line = exp_end_line

        raw_exp = " ".join(exp_lines).strip()
        raw_exp = re.sub(r"^(?:व्याख्या|Explanation)\s*[:ः\-]\s*", "", raw_exp, flags=re.IGNORECASE).strip()

        if primary_char == "*":
            raw_exp = f"विवादित प्रश्न (*) — {raw_exp}".strip(" —")
        elif secondary_char:
            raw_exp = f"[सही उत्तर: ({primary_char} & {secondary_char})] {raw_exp}".strip()

        raw_questions.append(
            {
                "question": question_stem,
                "options": options_list,
                "correct_index": correct_idx,
                "explanation": raw_exp,
            }
        )

    normalized = normalize_mcq_dicts(raw_questions)
    if not normalized:
        return [], f"Matched {len(anchor_indices)} answer tags but could not align 4 (a)-(d) options"
    return normalized, "OK"


def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    """Backward-compatible wrapper returning only the parsed MCQ list."""
    qs, _ = parse_mcqs_state_machine(full_text)
    return qs


# -----------------------------------------------------------------------------
# Tier 2: Scanned / Image-Only PDF Cloud OCR via OCR.space (Zero Local RAM Spike)
# -----------------------------------------------------------------------------
def _render_page_grayscale_jpeg_sync(pdf_path: str, page_index: int) -> bytes:
    """
    Render a single page at `130 DPI` Grayscale JPEG (`quality=75`, max width `1100 px`)
    and immediately release intermediate PyMuPDF / PIL buffers.
    """
    doc = fitz.open(pdf_path)
    try:
        page = doc.load_page(page_index)
        try:
            pix = page.get_pixmap(dpi=OCR_RENDER_DPI, colorspace=fitz.csGRAY, alpha=False)
            w, h = pix.width, pix.height
            gray_img = Image.frombytes("L", (w, h), pix.samples)
            del pix
        finally:
            page = None
    finally:
        doc.close()

    try:
        if w > OCR_MAX_WIDTH:
            scale = OCR_MAX_WIDTH / float(w)
            new_w = OCR_MAX_WIDTH
            new_h = max(1, int(round(h * scale)))
            resized = gray_img.resize((new_w, new_h), Image.Resampling.BILINEAR)
            gray_img.close()
            gray_img = resized

        buf = io.BytesIO()
        gray_img.save(buf, format="JPEG", quality=OCR_JPEG_QUALITY, optimize=True)
        return buf.getvalue()
    finally:
        gray_img.close()
        gc.collect()


def _reconstruct_ocrspace_columns(parsed_result: Dict[str, Any]) -> str:
    """
    Use OCR.space word/line bounding boxes (`TextOverlay.Lines`) to sort Left Column
    (`MinLeft < page_mid_x`) top-to-bottom first, then Right Column top-to-bottom.
    Falls back to `ParsedText` if overlay coordinates are absent.
    """
    overlay = parsed_result.get("TextOverlay") or {}
    lines_data = overlay.get("Lines") or []
    if not lines_data:
        return _filter_noise_lines(str(parsed_result.get("ParsedText", "")))

    extracted_lines: List[Tuple[float, float, str]] = []
    max_right = 0.0

    for ln in lines_data:
        line_text = str(ln.get("LineText", "")).strip()
        if not line_text:
            continue
        min_top = float(ln.get("MinTop", 0.0))
        words = ln.get("Words") or []
        if words:
            min_left = min(float(w.get("Left", 0.0)) for w in words)
            line_right = max(float(w.get("Left", 0.0)) + float(w.get("Width", 0.0)) for w in words)
        else:
            min_left = 0.0
            line_right = 0.0
        if line_right > max_right:
            max_right = line_right
        extracted_lines.append((min_top, min_left, line_text))

    if not extracted_lines:
        return _filter_noise_lines(str(parsed_result.get("ParsedText", "")))

    split_x = (max_right * 0.48) if max_right > 100 else 500.0
    left_col = [item for item in extracted_lines if item[1] < split_x]
    right_col = [item for item in extracted_lines if item[1] >= split_x]

    left_col.sort(key=lambda t: (round(t[0], 1), round(t[1], 1)))
    right_col.sort(key=lambda t: (round(t[0], 1), round(t[1], 1)))

    merged = "\n".join(t[2] for t in (left_col + right_col))
    return _filter_noise_lines(merged)


async def _ocr_pdf_via_ocrspace(
    pdf_path: str,
    page_count: int,
    progress_msg: Optional[Any] = None,
) -> Tuple[str, Optional[str]]:
    """
    Send each page's 130-DPI grayscale JPEG to OCR.space Cloud OCR API
    (`https://api.ocr.space/parse/image`, `language="hin"`, `OCREngine=2`) via `httpx`.
    Calls `gc.collect()` after every page.
    """
    ocr_api_key = os.getenv("OCR_SPACE_API_KEY", "").strip() or "helloworld"
    all_page_texts: List[str] = []
    last_err: Optional[str] = None

    timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
    async with httpx.AsyncClient(timeout=timeout) as http_client:
        for p_idx in range(page_count):
            if progress_msg is not None:
                try:
                    await progress_msg.edit_text(
                        f"☁️ Cloud OCR (OCR.space): पेज {p_idx + 1}/{page_count} पढ़ा जा रहा है..."
                    )
                except BadRequest:
                    pass

            jpeg_bytes = await asyncio.to_thread(_render_page_grayscale_jpeg_sync, pdf_path, p_idx)
            try:
                files = {"file": (f"page_{p_idx + 1}.jpg", jpeg_bytes, "image/jpeg")}
                data = {
                    "apikey": ocr_api_key,
                    "language": "hin",
                    "OCREngine": "2",
                    "isOverlayRequired": "true",
                    "scale": "true",
                }
                resp = await http_client.post(OCR_SPACE_ENDPOINT, data=data, files=files)
                if resp.status_code != 200:
                    last_err = f"OCR.space HTTP {resp.status_code} on page {p_idx + 1}"
                    continue

                payload = resp.json()
                if payload.get("IsErroredOnProcessing"):
                    err_msgs = payload.get("ErrorMessage") or payload.get("ErrorDetails") or "Processing error"
                    last_err = f"OCR.space error on page {p_idx + 1}: {str(err_msgs)[:110]}"
                    continue

                parsed_results = payload.get("ParsedResults") or []
                if not parsed_results:
                    last_err = f"OCR.space returned empty ParsedResults on page {p_idx + 1}"
                    continue

                page_text = _reconstruct_ocrspace_columns(parsed_results[0])
                if page_text:
                    all_page_texts.append(page_text)
            except Exception as exc:
                last_err = f"OCR.space {type(exc).__name__} on page {p_idx + 1}: {str(exc)[:110]}"
                logger.warning("OCR.space request failed on page %d: %s", p_idx + 1, last_err)
            finally:
                del jpeg_bytes
                gc.collect()

    combined = "\n\n".join(all_page_texts)
    if not combined.strip():
        return "", last_err or "OCR.space extracted 0 characters"
    return combined, None


# -----------------------------------------------------------------------------
# Tier 3: Groq Active Text-Model Repair/Extraction (When Text >= 100 Chars but 0 Regex MCQs)
# -----------------------------------------------------------------------------
_GROQ_TEXT_REPAIR_PROMPT = (
    "You are an expert Indian competitive exam MCQ extractor and legacy-font repair specialist "
    "(Ghatna Chakra Purvavlokan, Drishti NCERT, UPSC, BPSC, UPPSC, SSC, TGT/PGT). "
    "The user will provide raw text extracted from an exam PDF (which may have irregular line breaks, "
    "2-column remnants, or legacy Hindi font artifacts). Extract EVERY numbered MCQ into a valid JSON "
    'object with a single top-level key `"questions"` containing a list of objects.\n'
    "Each object in `questions` MUST have:\n"
    '  - "question": string (clean Unicode Hindi/English question stem; keep internal (1)(2)(3) statements inside it)\n'
    '  - "options": array of 4 or 5 strings for options (a), (b), (c), (d), and optional (e)\n'
    '  - "correct_index": integer (0=a, 1=b, 2=c, 3=d, 4=e)\n'
    '  - "explanation": string (full explanation / व्याख्या)\n'
    "RULES:\n"
    "1. Ignore watermarks (`TG:`, `@...`, `click here`, `PdfXpert`, `G-11`, `B-13`).\n"
    "2. For multi-answer keys like `(c&d)`, set `correct_index` to the first valid letter (`c`->2) and "
    "note `(c & d)` at the start of `explanation`.\n"
    "3. If an explanation says 'उपर्युक्त प्रश्न की व्याख्या देखें', copy the explanation from the preceding question."
)


async def _discover_groq_text_models(client: AsyncGroq) -> Tuple[List[str], Optional[str]]:
    """
    Query `client.models.list()` at runtime and select active chat/text models:
    prefers `qwen/qwen3.8-27b`, then `openai/gpt-oss-120b`, then any active text chat model.
    """
    try:
        models_resp = await client.models.list()
        available_ids = [
            str(m.id).strip()
            for m in (getattr(models_resp, "data", None) or [])
            if getattr(m, "id", None)
        ]
    except Exception as exc:
        return [], f"Groq models.list() failed: {type(exc).__name__}: {str(exc)[:110]}"

    if not available_ids:
        return [], "Groq models.list() returned 0 models"

    available_set = set(available_ids)
    selected: List[str] = []

    for pref in PREFERRED_GROQ_TEXT_MODELS:
        if pref in available_set:
            selected.append(pref)

    for mid in available_ids:
        low = mid.lower()
        if mid in selected:
            continue
        if any(skip in low for skip in ("whisper", "tts", "guard", "embed", "safeguard")):
            continue
        selected.append(mid)

    if not selected:
        return [], "No active Groq text chat models available on key"

    return selected[:3], None


async def _extract_mcqs_via_groq_text(
    clean_text: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Tier 3 fallback: pass extracted/OCR text (`>= 100` chars) to Groq's active text model
    (`qwen/qwen3.8-27b`, fallback `openai/gpt-oss-120b` or first active chat model)
    with `response_format={"type": "json_object"}`.
    """
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return [], "GROQ_API_KEY not set"

    client = AsyncGroq(api_key=api_key)
    candidate_models, disc_err = await _discover_groq_text_models(client)
    if not candidate_models:
        return [], disc_err or "No active Groq text models found"

    if progress_msg is not None:
        try:
            await progress_msg.edit_text(
                f"🤖 AI Text Repair ({candidate_models[0]}): प्रश्न व्यवस्थित किए जा रहे हैं..."
            )
        except BadRequest:
            pass

    chunk_size = 11000
    all_raw_items: List[Dict[str, Any]] = []
    last_err: Optional[str] = None

    for start in range(0, len(clean_text), chunk_size):
        chunk = clean_text[start : start + chunk_size]
        chunk_ok = False

        for model_name in candidate_models:
            try:
                completion = await client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": _GROQ_TEXT_REPAIR_PROMPT},
                        {
                            "role": "user",
                            "content": f"Extract all numbered Hindi/English MCQs from this text as JSON:\n\n{chunk}",
                        },
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.1,
                    max_tokens=4096,
                )
                content_str = (completion.choices[0].message.content or "").strip()
                if not content_str:
                    last_err = f"{model_name} returned empty JSON"
                    continue

                parsed = json.loads(content_str)
                items = parsed.get("questions", []) if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
                if items:
                    all_raw_items.extend(items)
                    chunk_ok = True
                    break
                last_err = f"{model_name} extracted 0 MCQs from text"
            except Exception as exc:
                last_err = f"{model_name} {type(exc).__name__}: {str(exc)[:110]}"
                logger.warning("Groq text repair error on %s: %s", model_name, last_err)
                await asyncio.sleep(0.3)

        if not chunk_ok and last_err:
            logger.info("Groq text chunk failed (%s)", last_err)

    normalized = normalize_mcq_dicts(all_raw_items)
    if not normalized:
        return [], last_err or "Groq text model returned 0 valid MCQs"
    return normalized, None


# -----------------------------------------------------------------------------
# Master Entry Point Called by `quiz_creator.py`
# -----------------------------------------------------------------------------
async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Unified 3-Tier Low-RAM PDF MCQ Parser:
      - Tier 1: Local 2-column `fitz` + flexible State-Machine parser (`>= 100` chars).
      - Tier 2: Cloud OCR via OCR.space (`< 100` chars scanned image PDFs, zero local OCR RAM).
      - Tier 3: Groq active text-model repair/extraction (`>= 100` chars when local regex found 0 MCQs).
    Returns `(questions, None)` on success, or `([], exact_diagnostic_reason)` on failure.
    """
    doc = fitz.open(pdf_path)
    page_count = len(doc)
    page_texts: List[str] = []
    raw_text_chunks: List[str] = []

    try:
        if progress_msg is not None:
            try:
                await progress_msg.edit_text(
                    f"⏳ PDF के {page_count} पेजों से प्रश्न निकाले जा रहे हैं..."
                )
            except BadRequest:
                pass

        for p_num in range(page_count):
            page = doc.load_page(p_num)
            try:
                raw_page_txt = page.get_text("text") or ""
                raw_text_chunks.append(raw_page_txt)

                col_text, _ = extract_column_aware_page_text(page)
                if col_text:
                    page_texts.append(col_text)
            finally:
                page = None
    finally:
        doc.close()
        gc.collect()

    raw_combined = "\n".join(raw_text_chunks)
    char_count = len(raw_combined.strip())
    working_text = "\n\n".join(page_texts)
    exact_reason = "No valid MCQs found"

    # -------------------------------------------------------------------------
    # TIER 1: Clean Local 2-Column `fitz` + Flexible State-Machine Parser
    # -------------------------------------------------------------------------
    if char_count >= 100:
        tier1_questions, tier1_note = parse_mcqs_state_machine(working_text)
        if len(tier1_questions) >= 1:
            logger.info(
                "✅ Tier 1 (Local 2-Column Parser) extracted %d MCQs (%d chars across %d pages).",
                len(tier1_questions),
                char_count,
                page_count,
            )
            return tier1_questions, None
        exact_reason = f"Tier1: {tier1_note}"

    # -------------------------------------------------------------------------
    # TIER 2: Scanned / Image-Only PDF Cloud OCR (`ExtractedChars < 100`)
    # -------------------------------------------------------------------------
    else:
        logger.info("ExtractedChars=%d (< 100); running Tier 2 OCR.space Cloud OCR...", char_count)
        ocr_text, ocr_err = await _ocr_pdf_via_ocrspace(
            pdf_path=pdf_path,
            page_count=page_count,
            progress_msg=progress_msg,
        )
        if ocr_err:
            exact_reason = f"Tier2 OCR.space: {ocr_err}"
            sample_120 = _sanitize_sample(working_text or raw_combined, max_len=120)
            diag_str = (
                f"(Reason: Pages={page_count} | ExtractedChars={char_count} | "
                f"Error={exact_reason} | Sample={sample_120})"
            )
            logger.warning("PDF parse failed at Tier 2: %s", diag_str)
            return [], diag_str

        working_text = ocr_text
        char_count = len(working_text.strip())

        # Run Tier 1 State-Machine parser on the clean OCR.space Unicode text
        ocr_local_qs, ocr_note = parse_mcqs_state_machine(working_text)
        if len(ocr_local_qs) >= 1:
            logger.info(
                "✅ Tier 2 (OCR.space + Local Parser) extracted %d MCQs (%d OCR chars across %d pages).",
                len(ocr_local_qs),
                char_count,
                page_count,
            )
            return ocr_local_qs, None
        exact_reason = f"Tier2+Local: {ocr_note}"

    # -------------------------------------------------------------------------
    # TIER 3: Groq Active Text-Model Repair/Extraction (`>= 100` Chars, 0 Regex MCQs)
    # -------------------------------------------------------------------------
    if char_count >= 100 and working_text.strip():
        logger.info("Running Tier 3 Groq Active Text-Model extraction (%s)...", exact_reason)
        tier3_questions, groq_err = await _extract_mcqs_via_groq_text(
            clean_text=working_text,
            progress_msg=progress_msg,
        )
        if len(tier3_questions) >= 1:
            logger.info(
                "✅ Tier 3 (Groq Text Repair) extracted %d MCQs across %d pages.",
                len(tier3_questions),
                page_count,
            )
            return tier3_questions, None
        if groq_err:
            exact_reason = f"{exact_reason} -> Tier3 Groq: {groq_err}"

    sample_120 = _sanitize_sample(working_text or raw_combined, max_len=120)
    diag_str = (
        f"(Reason: Pages={page_count} | ExtractedChars={char_count} | "
        f"Error={exact_reason} | Sample={sample_120})"
    )
    logger.warning("PDF parse yielded 0 MCQs: %s", diag_str)
    return [], diag_str
