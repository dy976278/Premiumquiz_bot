# -*- coding: utf-8 -*-
"""
100% Local 2-Column PyMuPDF (`fitz`) + Optional Local OCR (`pytesseract` / `rapidocr_onnxruntime`)
+ Anchor-Based State-Machine MCQ Parser (`pdf_parser.py`).

Features:
  1. Checks `char_count = len(raw_text.strip())` across all pages.
  2. If `char_count < 100` (Scanned / Image-Only PDF):
       - Renders each page at 150 DPI via `fitz` (`page.get_pixmap(dpi=150)`)
       - Attempts local offline OCR using `pytesseract` (`lang="hin+eng"`) or `rapidocr_onnxruntime`
       - If neither OCR library is installed in the container, reports
         `"Scanned image PDF detected — OCR library not installed"` in the diagnostic reason.
  3. 2-Column Spatial Extraction (`fitz` / OCR bounding boxes):
       - Separates Left Column (`x0 < width * 0.48`) and Right Column (`x0 >= width * 0.48`)
       - Sorts each column top-to-bottom (`y0`), strips noisy watermarks (`TG:`, `@...`,
         `click here`, `PdfXpert`, `G-11`, `B-13`, `CA-10`), and joins Left then Right text.
  4. Anchor-Based State-Machine MCQ Parser:
       - Detects `उत्तर` / `Ans` anchor lines, scans backwards for `\([a-eA-E]\)` options
         (including same-line pairs like `(a) ... (b) ...`), extracts the question stem above `(a)`,
         and collects everything after `उत्तर`/`Ans` up to the next question as `explanation`.
  5. Always returns exact diagnostic metrics `(Extracted {char_count} chars across {page_count} pages
     | Local blocks found: {block_count} | Error/Note: {exact_reason})` whenever 0 MCQs are found.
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


def _run_local_ocr_on_pdf_sync(pdf_path: str) -> Tuple[str, int, Optional[str]]:
    """
    Local offline OCR fallback for scanned image-only PDFs (`char_count < 100`).
    Renders each page at 150 DPI via `fitz` (`page.get_pixmap(dpi=150)`) and extracts text
    using `pytesseract` (`lang="hin+eng"`) or `rapidocr_onnxruntime` (whichever is installed).
    Splits OCR bounding boxes into Left Column (`x0 < width * 0.48`) and Right Column (`x0 >= width * 0.48`).
    Returns `(ocr_text, ocr_block_count, ocr_error_or_none)`.
    """
    tesseract_mod = None
    rapid_engine = None

    try:
        import pytesseract  # type: ignore

        # Verify tesseract binary is callable
        pytesseract.get_tesseract_version()
        tesseract_mod = pytesseract
    except Exception:
        tesseract_mod = None

    if tesseract_mod is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            rapid_engine = RapidOCR()
        except Exception:
            rapid_engine = None

    if tesseract_mod is None and rapid_engine is None:
        return "", 0, "Scanned image PDF detected — OCR library not installed"

    doc = fitz.open(pdf_path)
    all_ocr_pages: List[str] = []
    total_ocr_blocks = 0

    try:
        for p_idx in range(len(doc)):
            page = doc.load_page(p_idx)
            try:
                pix = page.get_pixmap(dpi=150, alpha=False)
                img_width = float(pix.width)
                split_x = img_width * 0.48
                png_bytes = pix.tobytes("png")
                del pix

                left_items: List[Tuple[float, float, str]] = []
                right_items: List[Tuple[float, float, str]] = []

                if tesseract_mod is not None:
                    pil_img = Image.open(io.BytesIO(png_bytes))
                    try:
                        # Try hin+eng first, fallback to eng if hin traineddata is missing
                        try:
                            data = tesseract_mod.image_to_data(
                                pil_img, lang="hin+eng", output_type=tesseract_mod.Output.DICT
                            )
                        except Exception:
                            data = tesseract_mod.image_to_data(
                                pil_img, lang="eng", output_type=tesseract_mod.Output.DICT
                            )

                        # Group recognized words by (block_num, par_num, line_num)
                        line_groups: Dict[Tuple[int, int, int], List[Tuple[float, float, str]]] = {}
                        n_items = len(data.get("text", []))
                        for i in range(n_items):
                            word = str(data["text"][i] or "").strip()
                            if not word:
                                continue
                            key = (
                                int(data["block_num"][i]),
                                int(data["par_num"][i]),
                                int(data["line_num"][i]),
                            )
                            x0 = float(data["left"][i])
                            y0 = float(data["top"][i])
                            line_groups.setdefault(key, []).append((x0, y0, word))

                        for words in line_groups.values():
                            words.sort(key=lambda w: w[0])
                            line_x0 = words[0][0]
                            line_y0 = words[0][1]
                            line_str = " ".join(w[2] for w in words)
                            total_ocr_blocks += 1
                            if line_x0 < split_x:
                                left_items.append((line_y0, line_x0, line_str))
                            else:
                                right_items.append((line_y0, line_x0, line_str))
                    finally:
                        pil_img.close()

                elif rapid_engine is not None:
                    result, _ = rapid_engine(png_bytes)
                    if result:
                        for box, txt, _score in result:
                            line_str = str(txt or "").strip()
                            if not line_str:
                                continue
                            line_x0 = float(box[0][0])
                            line_y0 = float(box[0][1])
                            total_ocr_blocks += 1
                            if line_x0 < split_x:
                                left_items.append((line_y0, line_x0, line_str))
                            else:
                                right_items.append((line_y0, line_x0, line_str))

                left_items.sort(key=lambda t: (round(t[0], 1), round(t[1], 1)))
                right_items.sort(key=lambda t: (round(t[0], 1), round(t[1], 1)))
                merged_lines = [t[2] for t in (left_items + right_items)]
                cleaned_page = _filter_noise_lines("\n".join(merged_lines))
                if cleaned_page:
                    all_ocr_pages.append(cleaned_page)
            finally:
                page = None
                gc.collect()
    finally:
        doc.close()
        gc.collect()

    return "\n\n".join(all_ocr_pages), total_ocr_blocks, None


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
    2. Checks `char_count = len(raw_text.strip())`:
       - If `char_count < 100` (Scanned Image PDF): renders each page at 150 DPI via `fitz`
         and runs local OCR (`pytesseract` `lang="hin+eng"` or `rapidocr_onnxruntime`).
    3. Splits Left Column (`x0 < width * 0.48`) and Right Column (`x0 >= width * 0.48`),
       strips watermarks, and parses MCQs via `parse_mcqs_state_machine`.
    4. When 0 MCQs are extracted, ALWAYS returns the exact diagnostic string:
       `(Reason: Extracted {char_count} chars across {page_count} pages | Local blocks found: {block_count} | Error/Note: {exact_reason})`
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
    exact_reason = "No valid MCQ pattern matched"

    # Branch A: Scanned / Image-Only PDF (`char_count < 100`) -> Local 150-DPI OCR
    if char_count < 100:
        if progress_msg is not None:
            try:
                await progress_msg.edit_text(
                    f"🖼️ स्कैन की गई इमेज PDF मिली ({char_count} chars) — लोकल 150-DPI OCR चलाया जा रहा है..."
                )
            except BadRequest:
                pass

        ocr_text, ocr_blocks, ocr_err = await asyncio.to_thread(_run_local_ocr_on_pdf_sync, pdf_path)
        if ocr_err:
            exact_reason = ocr_err
            diag_str = (
                f"(Reason: Extracted {char_count} chars across {page_count} pages | "
                f"Local blocks found: {block_count} | Error/Note: {exact_reason})"
            )
            logger.warning("PDF parse failed: %s", diag_str)
            return [], diag_str

        char_count = len(ocr_text.strip())
        block_count = ocr_blocks
        full_column_sorted_text = ocr_text
    else:
        full_column_sorted_text = "\n\n".join(page_texts)

    # Branch B: Parse column-sorted text using Anchor State-Machine parser
    local_questions, parse_note = parse_mcqs_state_machine(full_column_sorted_text)
    if len(local_questions) >= 1:
        logger.info(
            "✅ Local 2-column parser extracted %d MCQs (%d chars across %d pages, %d blocks).",
            len(local_questions),
            char_count,
            page_count,
            block_count,
        )
        return local_questions, None

    exact_reason = parse_note or exact_reason
    diag_str = (
        f"(Reason: Extracted {char_count} chars across {page_count} pages | "
        f"Local blocks found: {block_count} | Error/Note: {exact_reason})"
    )
    logger.warning("PDF parse yielded 0 MCQs: %s", diag_str)
    return [], diag_str
