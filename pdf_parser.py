# -*- coding: utf-8 -*-
"""
100% Local 2-Column PyMuPDF (`fitz`) + Offline RapidOCR (`rapidocr_onnxruntime`)
+ Anchor-Based State-Machine MCQ Parser (`pdf_parser.py`).

Handles:
  1. Direct Unicode Text PDFs (single-column & 2-column Ghatna Chakra / Drishti NCERT)
  2. Scanned Image-Only PDFs (`char_count < 100`)
  3. Legacy / Corrupted Hindi Font Encoding PDFs (e.g., KrutiDev/Chanakya glyphs like
     `उ¤र–`, `क½`, `Ðितरोधकता`, `¤`, `¢`, `½`, `Ð`, `ü`, or zero `उत्तर`/`Ans` matches)
     by automatically switching to Local Offline `RapidOCR` at 180 DPI, splitting each page
     vertically into Left Column (`0` to `width // 2`) and Right Column (`width // 2` to `width`),
     and parsing clean Unicode output via our State-Machine MCQ parser.
"""

import asyncio
import gc
import io
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from telegram.error import BadRequest

logger = logging.getLogger("quiz_bot.pdf_parser")

PRIMARY_GEMINI_MODEL = "gemini-4-hydrogen"
FALLBACK_GEMINI_MODEL = "gemini-3.8-flash"

# Corrupted legacy Hindi font glyph markers (e.g. KrutiDev / Chanakya mapped into Latin-1)
CORRUPTED_GLYPH_MARKERS = ("¤", "¢", "½", "Ð", "ü", "उ¤र")

# Line-level watermark & running header/footer filters
NOISE_LINE_RE = re.compile(
    r"(?i)(click\s+here|@freepdf|@pdftaskari|@pdfxpert|@po|ig:@|search\s+on\s+tg"
    r"|^tg:?$|^pdfxpert$|^pert$|^kert$|^b-\d+$|^g-\d+$|^ca-\d+$"
    r"|^सामान्य\s+अध्ययन$|^भारतीय\s+इतिहास$|^रतीय\s+इतिहास$)"
)

# Anchor pattern for Hindi & English answer lines
ANSWER_ANCHOR_RE = re.compile(
    r"(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E\*])(?:\s*[&,]\s*([a-eA-E]))?\)?"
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


def _filter_noise_lines(raw_text: str) -> str:
    """Remove watermark lines and stray handles line-by-line while preserving question text."""
    if not raw_text:
        return ""
    cleaned_lines: List[str] = []
    for raw_line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if NOISE_LINE_RE.search(stripped):
            continue
        line = re.sub(r"(?i)\b(?:TG|IG)\s*:\s*@[A-Za-z0-9_]*", "", stripped)
        line = re.sub(r"(?i)click\s+here\s*[-–:]?\s*@?[A-Za-z0-9_]*", "", line)
        line = re.sub(r"(?i)@(?:freepdfhall|pdftaskari|pdfxpert)[A-Za-z0-9_]*", "", line)
        line = line.strip()
        if line and not NOISE_LINE_RE.search(line):
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _needs_ocr_fallback(text: str) -> Tuple[bool, str]:
    """
    Determine if direct PyMuPDF extracted text requires Local Offline RapidOCR:
      1. Empty / scanned image PDF (`len(text.strip()) < 100`)
      2. Contains corrupted legacy Hindi font glyphs (`¤`, `¢`, `½`, `Ð`, `ü`, `उ¤र`)
      3. Has zero matches for `उत्तर` or `Ans`
    Returns `(should_run_ocr, trigger_reason)`.
    """
    stripped = (text or "").strip()
    if len(stripped) < 100:
        return True, f"Scanned/image PDF ({len(stripped)} chars < 100)"

    found_markers = [ch for ch in CORRUPTED_GLYPH_MARKERS if ch in stripped]
    if found_markers:
        return True, f"Corrupted legacy Hindi font glyphs detected ({', '.join(found_markers)})"

    if not ANSWER_ANCHOR_RE.search(stripped):
        return True, "Zero 'उत्तर' or 'Ans' matches in direct text layer"

    return False, ""


def extract_column_aware_page_text(page: fitz.Page) -> Tuple[str, int]:
    """
    2-Column Spatial Extraction (`fitz`).
    Extracts `page.get_text("blocks")`, separates Left Column (`x0 < width * 0.48`)
    and Right Column (`x0 >= width * 0.48`), sorts each column top-to-bottom (`y0`),
    strips watermarks, and returns `(cleaned_text, raw_text_block_count)`.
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


def _extract_column_lines_with_rapidocr(
    ocr_engine: Any,
    col_pil_img: Image.Image,
    np_module: Optional[Any] = None,
) -> Tuple[List[str], int]:
    """
    Run `RapidOCR` on a single vertical half-page crop (Left or Right column),
    sort recognized boxes top-to-bottom (`y0`), and return `(lines, block_count)`.
    """
    if np_module is not None:
        img_input: Any = np_module.array(col_pil_img)
    else:
        buf = io.BytesIO()
        col_pil_img.save(buf, format="PNG")
        img_input = buf.getvalue()

    result, _ = ocr_engine(img_input)
    if not result:
        return [], 0

    items: List[Tuple[float, float, str]] = []
    for entry in result:
        if not entry or len(entry) < 2:
            continue
        box, txt = entry[0], entry[1]
        line_str = str(txt or "").strip()
        if not line_str:
            continue
        y0 = float(box[0][1]) if box and len(box) > 0 else 0.0
        x0 = float(box[0][0]) if box and len(box) > 0 else 0.0
        items.append((y0, x0, line_str))

    items.sort(key=lambda t: (round(t[0], 1), round(t[1], 1)))
    return [t[2] for t in items], len(items)


def _run_rapidocr_on_pdf_sync(pdf_path: str) -> Tuple[str, int, Optional[str]]:
    """
    Local Offline RapidOCR pipeline (`rapidocr_onnxruntime`):
      - Initializes `RapidOCR` inside `try/except`.
      - Renders each page at `180 DPI` (`pix = page.get_pixmap(dpi=180)`), converts to RGB PIL/numpy,
        and crops vertically into Left Column (`0` to `width // 2`) and Right Column (`width // 2` to `width`).
      - Runs `RapidOCR` on Left Column first, then Right Column, strips watermarks, and merges text.
    Returns `(cleaned_ocr_text, ocr_block_count, error_or_none)`.
    """
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
    except Exception as imp_err:
        return "", 0, f"rapidocr-onnxruntime not installed ({imp_err})"

    try:
        import numpy as np  # type: ignore
    except Exception:
        np = None

    try:
        ocr_engine = RapidOCR()
    except Exception as init_err:
        logger.exception("Failed to initialize RapidOCR engine:")
        return "", 0, f"RapidOCR initialization failed: {init_err}"

    doc = fitz.open(pdf_path)
    all_page_texts: List[str] = []
    total_blocks = 0

    try:
        for p_idx in range(len(doc)):
            page = doc.load_page(p_idx)
            try:
                pix = page.get_pixmap(dpi=180, alpha=False)
                width, height = pix.width, pix.height
                rgb_img = Image.frombytes("RGB", (width, height), pix.samples)
                del pix

                mid_x = width // 2
                left_crop = rgb_img.crop((0, 0, mid_x, height))
                right_crop = rgb_img.crop((mid_x, 0, width, height))
                rgb_img.close()

                try:
                    left_lines, left_cnt = _extract_column_lines_with_rapidocr(
                        ocr_engine, left_crop, np_module=np
                    )
                    right_lines, right_cnt = _extract_column_lines_with_rapidocr(
                        ocr_engine, right_crop, np_module=np
                    )
                finally:
                    left_crop.close()
                    right_crop.close()

                total_blocks += left_cnt + right_cnt
                combined_page = "\n".join(left_lines + right_lines)
                cleaned_page = _filter_noise_lines(combined_page)
                if cleaned_page:
                    all_page_texts.append(cleaned_page)
            finally:
                page = None
                gc.collect()
    except Exception as run_err:
        logger.exception("RapidOCR execution error:")
        return "", total_blocks, f"RapidOCR runtime error: {run_err}"
    finally:
        doc.close()
        gc.collect()

    return "\n\n".join(all_page_texts), total_blocks, None


def normalize_mcq_dicts(raw_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Normalize parsed MCQs into canonical 4-option schema:
      `{"question": str, "options": list[str] (4 items), "correct_index": int (0..3), "explanation": str}`
    Resolves `"उपर्युक्त प्रश्न की व्याख्या देखें"` from the immediately preceding question's explanation.
    """
    normalized: List[Dict[str, Any]] = []
    last_valid_explanation = ""

    for item in raw_items:
        try:
            q_text = str(item.get("question", "")).strip()
            if len(q_text) < 2:
                continue

            raw_opts = item.get("options", [])
            opts = [str(o).strip() for o in raw_opts if str(o).strip()]
            if len(opts) < 4:
                continue

            c_idx = int(
                item.get(
                    "correct_index",
                    item.get("correct_option_index", 0),
                )
            )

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
# Anchor-Based Line-by-Line State-Machine MCQ Parser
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
        sample_preview = " | ".join(lines[:3])[:110]
        return [], f"No 'उत्तर-' or 'Ans:' answer lines matched (Sample: {sample_preview})"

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
        ans_line_suffix = re.sub(r"^[:\-–]+\s*", "", ans_line_suffix).strip()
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
        raw_exp = re.sub(r"^(?:व्याख्या|Explanation)\s*[:ः\-–]\s*", "", raw_exp, flags=re.IGNORECASE).strip()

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
        return [], f"Found {len(anchor_indices)} answer tags but could not align 4 valid (a)-(d) options"
    return normalized, "OK"


def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    """Backward-compatible wrapper returning only the parsed MCQ list."""
    qs, _ = parse_mcqs_state_machine(full_text)
    return qs


# -----------------------------------------------------------------------------
# Master Entry Point Called by `quiz_creator.py`
# -----------------------------------------------------------------------------
async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    1. Extracts column-sorted text via PyMuPDF (`fitz`) across all pages.
    2. Checks if text is empty (< 100 chars), contains corrupted legacy Hindi font glyphs
       (`¤`, `¢`, `½`, `Ð`, `ü`, `उ¤र`), or has zero `उत्तर`/`Ans` matches.
    3. If so, automatically switches to Local Offline `RapidOCR` at 180 DPI (splitting Left
       and Right columns vertically) to obtain clean Unicode Devanagari/English text.
    4. Runs the State-Machine MCQ parser on the resulting clean Unicode text.
    5. Returns `(questions, None)` on success, or `([], diagnostic_reason)` if 0 MCQs found.
    """
    doc = fitz.open(pdf_path)
    page_count = len(doc)
    page_texts: List[str] = []
    raw_text_chunks: List[str] = []
    block_count = 0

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

                col_text, page_blocks = extract_column_aware_page_text(page)
                block_count += page_blocks
                if col_text:
                    page_texts.append(col_text)
            finally:
                page = None
    finally:
        doc.close()
        gc.collect()

    raw_combined = "\n".join(raw_text_chunks)
    char_count = len(raw_combined.strip())
    full_column_sorted_text = "\n\n".join(page_texts)

    # Check if direct text is empty, corrupted legacy font (`उ¤र–`, `क½`, `Ðितरोधकता`), or missing answer markers
    trigger_ocr, ocr_trigger_reason = _needs_ocr_fallback(full_column_sorted_text or raw_combined)

    if not trigger_ocr:
        direct_questions, parse_note = parse_mcqs_state_machine(full_column_sorted_text)
        if len(direct_questions) >= 1:
            logger.info(
                "✅ Direct 2-column parser extracted %d MCQs (%d chars across %d pages, %d blocks).",
                len(direct_questions),
                char_count,
                page_count,
                block_count,
            )
            return direct_questions, None
        # Direct text had anchor markers but couldn't align options cleanly; try RapidOCR as backup
        ocr_trigger_reason = parse_note

    # Automatic Switch to Local Offline RapidOCR (180 DPI Left/Right Column Crop)
    logger.info("Switching to Local Offline RapidOCR (%s)...", ocr_trigger_reason)
    if progress_msg is not None:
        try:
            await progress_msg.edit_text(
                f"🔍 लेगेसी फ़ॉन्ट / स्कैन PDF पहचानी गई — लोकल Offline RapidOCR (180 DPI) से प्रश्न पढ़े जा रहे हैं..."
            )
        except BadRequest:
            pass

    ocr_text, ocr_blocks, ocr_err = await asyncio.to_thread(_run_rapidocr_on_pdf_sync, pdf_path)
    if ocr_err:
        diag_str = (
            f"(Reason: Extracted {char_count} chars across {page_count} pages | "
            f"Local blocks found: {block_count} | Error/Note: {ocr_trigger_reason} -> {ocr_err})"
        )
        logger.warning("PDF parse failed: %s", diag_str)
        return [], diag_str

    ocr_char_count = len(ocr_text.strip())
    ocr_questions, ocr_parse_note = parse_mcqs_state_machine(ocr_text)
    if len(ocr_questions) >= 1:
        logger.info(
            "✅ Local Offline RapidOCR extracted %d MCQs (%d OCR chars across %d pages, %d OCR blocks).",
            len(ocr_questions),
            ocr_char_count,
            page_count,
            ocr_blocks,
        )
        return ocr_questions, None

    diag_str = (
        f"(Reason: Extracted {ocr_char_count} OCR chars (raw {char_count}) across {page_count} pages | "
        f"Local blocks found: {ocr_blocks} | Error/Note: {ocr_parse_note})"
    )
    logger.warning("PDF parse yielded 0 MCQs after RapidOCR: %s", diag_str)
    return [], diag_str
