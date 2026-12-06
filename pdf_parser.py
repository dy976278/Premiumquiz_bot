# -*- coding: utf-8 -*-
"""
100% Local 2-Column PyMuPDF (`fitz`) + Anchor-Based State-Machine MCQ Parser (`pdf_parser.py`).

Designed specifically for Ghatna Chakra Purvavlokan, Drishti NCERT, Youth Competition Times,
and single-column Hindi/English MCQ PDFs—with zero dependency on external AI APIs:
  1. 2-Column Spatial Extraction (`fitz`):
       - Extracts `page.get_text("blocks")`
       - Filters noisy watermark lines (`TG`, `TG: @Po`, `click here - @freepdfhall`,
         `@PdfTaskari`, `PdfXpert`, `G-11`, `B-13`, `CA-10`)
       - Splits blocks into Left Column (`x0 < page.rect.width * 0.48`) and Right Column
         (`x0 >= page.rect.width * 0.48`), sorts each column by `y0`, and joins Left then Right.
  2. Anchor-Based Line-by-Line State-Machine Parser:
       - Locates each `उत्तर` / `Ans` anchor line FIRST using
         `re.search(r'(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E\*])', line)`
       - Scans backwards from that anchor to extract options matching
         `\(([a-eA-E])\)\s*(.*?)(?=\s*\([a-eA-E]\)|$)`, cleanly splitting same-line pairs
         such as `(a) निचले पूर्वपाषाण काल में (b) मध्य पूर्वपाषाण काल में`
       - Extracts the question stem above `(a)` starting from the outer question header
         `^(?:Q\s*)?\d+[\.\)]\s+` (preserving inner `1.`, `2.`, `3.` statement lists)
       - Collects everything after the `उत्तर` line up to the next question number as `explanation`,
         copying the preceding question's explanation when `"उपर्युक्त प्रश्न की व्याख्या देखें"` appears
       - Handles `उत्तर-(*)` by setting `correct_index = 0` and adding `"विवादित प्रश्न (*)"`
         to the explanation instead of dropping the question.
  3. Silent Optional Fallback & Clean Retry Guidance:
       - Any optional Gemini fallback is wrapped in a silent `try/except` so location errors
         (`400 FAILED_PRECONDITION`) never log noisy tracebacks.
"""

import asyncio
import gc
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, ValidationError
from telegram.error import BadRequest

from config import config

logger = logging.getLogger("quiz_bot.pdf_parser")

PDF_BATCH_SIZE = 3
PRIMARY_GEMINI_MODEL = "gemini-4-hydrogen"
FALLBACK_GEMINI_MODEL = "gemini-3.8-flash"

# Line-level watermark & page-code filter matching Ghatna Chakra / Drishti PDFs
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

# Exam citation line pattern (e.g., `U.P.P.C.S. (Mains) 2006`, `66th B.P.S.C. Re-Exam 2020`)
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
        # Strip inline watermark tags without deleting valid text on the same line
        line = re.sub(r"(?i)\b(?:TG|IG)\s*:\s*@[A-Za-z0-9_]*", "", stripped)
        line = re.sub(r"(?i)click\s+here\s*[-–:]?\s*@?[A-Za-z0-9_]*", "", line)
        line = re.sub(r"(?i)@(?:freepdfhall|pdftaskari|pdfxpert)[A-Za-z0-9_]*", "", line)
        line = line.strip()
        if line and not NOISE_LINE_RE.search(line):
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def extract_column_aware_page_text(page: fitz.Page) -> str:
    """
    Step 1: 2-Column Spatial Extraction (`fitz`).
    Extracts `page.get_text("blocks")`, filters watermark lines, splits blocks into
    Left Column (`x0 < page.rect.width * 0.48`) and Right Column (`x0 >= page.rect.width * 0.48`),
    sorts each column top-to-bottom (`y0`), and combines Left then Right text.
    """
    blocks = page.get_text("blocks")
    text_blocks = [
        b for b in blocks if len(b) >= 7 and b[6] == 0 and str(b[4]).strip()
    ]
    if not text_blocks:
        return _filter_noise_lines(page.get_text("text"))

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
    return _filter_noise_lines(raw_joined)


def normalize_mcq_dicts(raw_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Normalize parsed MCQs into canonical 4-option schema:
      `{"question": str, "options": list[str] (4 items), "correct_index": int (0..3), "explanation": str}`
    Copies previous question's explanation whenever `"उपर्युक्त प्रश्न की व्याख्या देखें"` appears.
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
# Step 2: Line-by-Line Anchor-Based State-Machine MCQ Parser
# -----------------------------------------------------------------------------
def parse_mcqs_state_machine(full_text: str) -> List[Dict[str, Any]]:
    """
    Anchor-based state-machine parser tailored for Ghatna Chakra & Drishti NCERT:
      1. Finds every `उत्तर` / `Ans` anchor line matching
         `(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E\*])`
      2. Looks backwards from the anchor line (up to the previous question's explanation end)
         to extract options via `\(([a-eA-E])\)\s*(.*?)(?=\s*\([a-eA-E]\)|$)`
      3. Collects the question stem above `(a)` starting from `^(?:Q\s*)?\d+[\.\)]\s+`
         (keeping inner `1.`, `2.`, `3.` statement lists intact!)
      4. Collects everything after the `उत्तर` line up to the next question start as `explanation`
         (resolving `"उपर्युक्त प्रश्न की व्याख्या देखें"` and handling `उत्तर-(*)`).
    """
    cleaned = _filter_noise_lines(full_text)
    if not cleaned:
        return []

    lines = [ln.strip() for ln in cleaned.split("\n") if ln.strip()]
    if not lines:
        return []

    # Step A: Identify all `उत्तर` / `Ans` anchor line indices
    anchor_indices: List[Tuple[int, re.Match[str]]] = []
    for idx, line in enumerate(lines):
        m = ANSWER_ANCHOR_RE.search(line)
        if m:
            anchor_indices.append((idx, m))

    if not anchor_indices:
        return []

    letter_to_idx = {"a": 0, "b": 1, "c": 2, "d": 3, "e": 4, "*": 0}
    raw_questions: List[Dict[str, Any]] = []

    # Track where the previous question's explanation ended so we never bleed into prior questions
    prev_explanation_end_line = 0

    for a_pos, (ans_line_idx, ans_match) in enumerate(anchor_indices):
        next_ans_line_idx = (
            anchor_indices[a_pos + 1][0]
            if a_pos + 1 < len(anchor_indices)
            else len(lines)
        )

        # ---------------------------------------------------------------------
        # 1. Scan backwards from `ans_line_idx` to locate options & question stem
        # ---------------------------------------------------------------------
        # Find the first line at or after `prev_explanation_end_line` that starts an outer question
        q_start_line_idx: Optional[int] = None
        for scan_idx in range(prev_explanation_end_line, ans_line_idx):
            if QUESTION_START_RE.match(lines[scan_idx]):
                q_start_line_idx = scan_idx
                break

        if q_start_line_idx is None:
            q_start_line_idx = prev_explanation_end_line

        # Slice lines belonging to this question's stem + options
        pre_anchor_lines = lines[q_start_line_idx:ans_line_idx]

        # If the `उत्तर` line itself had trailing option text before `उत्तर`, include that prefix
        ans_line_prefix = lines[ans_line_idx][: ans_match.start()].strip()
        if ans_line_prefix:
            pre_anchor_lines = pre_anchor_lines + [ans_line_prefix]

        if not pre_anchor_lines:
            continue

        # Find the first line where option `(a)` appears
        first_opt_line_idx: Optional[int] = None
        for rel_i, ln in enumerate(pre_anchor_lines):
            if re.search(r"\([aA]\)\s*", ln):
                first_opt_line_idx = rel_i
                break

        if first_opt_line_idx is None:
            continue

        # Question stem = everything from `q_start_line_idx` up to `(a)`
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
        # Strip only the leading outer question number (`4.`, `13.`, `Q1.`)
        question_stem = QUESTION_START_RE.sub("", raw_stem, count=1).strip()

        # Parse options `(a)`..`(e)` across `opt_lines` (handles 2 options per line & wrapped lines)
        options_dict: Dict[str, str] = {}
        current_opt_key: Optional[str] = None

        for o_line in opt_lines:
            # Skip exam citation lines accidentally sitting above `उत्तर`
            if EXAM_TAG_RE.match(o_line) and len(options_dict) >= 4:
                continue

            matches = list(INLINE_OPTION_RE.finditer(o_line))
            if matches:
                # If text appeared before the first `(x)` on this line, append to previous option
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
                # Continuation line for the active option
                if current_opt_key and current_opt_key in options_dict:
                    options_dict[current_opt_key] = (
                        options_dict[current_opt_key] + " " + o_line
                    ).strip()

        ordered_keys = [k for k in ("a", "b", "c", "d", "e") if k in options_dict and options_dict[k]]
        if len(ordered_keys) < 4 or not question_stem:
            continue

        options_list = [options_dict[k] for k in ordered_keys]

        # ---------------------------------------------------------------------
        # 2. Determine Answer Index (handles `उत्तर-(d)`, `(c&d)`, `उत्तर-(*)`)
        # ---------------------------------------------------------------------
        primary_char = ans_match.group(1).lower()
        secondary_char = (ans_match.group(2) or "").lower()
        correct_idx = letter_to_idx.get(primary_char, 0)

        # ---------------------------------------------------------------------
        # 3. Collect Explanation after `उत्तर` line up to the next question start
        # ---------------------------------------------------------------------
        exp_lines: List[str] = []
        ans_line_suffix = lines[ans_line_idx][ans_match.end() :].strip()
        ans_line_suffix = re.sub(r"^[:\-–]+\s*", "", ans_line_suffix).strip()
        if ans_line_suffix and not EXAM_TAG_RE.match(ans_line_suffix):
            exp_lines.append(ans_line_suffix)

        exp_end_line = next_ans_line_idx
        for scan_idx in range(ans_line_idx + 1, next_ans_line_idx):
            cand = lines[scan_idx]
            # Stop explanation as soon as the next outer question starts
            if QUESTION_START_RE.match(cand):
                # Verify an option `(a)` appears before `next_ans_line_idx` so we don't stop on
                # a year/number inside an explanation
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

    return normalize_mcq_dicts(raw_questions)


# Backward-compatible alias for any callers importing `parse_mcqs_with_regex`
def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    return parse_mcqs_state_machine(full_text)


# -----------------------------------------------------------------------------
# Step 3: Silent Optional Gemini Fallback (Never Logs Raw Location Tracebacks)
# -----------------------------------------------------------------------------
def _silent_gemini_fallback_sync(pdf_path: str) -> List[Dict[str, Any]]:
    """
    Only invoked if local 2-column PyMuPDF + state-machine parser returns 0 MCQs.
    Silently catches `400 FAILED_PRECONDITION` (unsupported server IP location)
    and all API errors without printing tracebacks.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip() or (config.GEMINI_API_KEY or "")
    if not api_key:
        return []

    try:
        client = genai.Client(api_key=api_key)
        gen_config = types.GenerateContentConfig(
            system_instruction=(
                "Extract all MCQs from the provided PDF pages into JSON. "
                "Read left column top-to-bottom first, then right column top-to-bottom. "
                "Ignore watermarks. Keep internal (1)(2)(3) statements inside parent question."
            ),
            response_mime_type="application/json",
            response_schema=ParsedMCQBatch,
        )

        all_items: List[Dict[str, Any]] = []
        doc = fitz.open(pdf_path)
        try:
            total_pages = len(doc)
            for start_idx in range(0, total_pages, PDF_BATCH_SIZE):
                end_idx = min(start_idx + PDF_BATCH_SIZE, total_pages)
                mini_doc = fitz.open()
                try:
                    mini_doc.insert_pdf(doc, from_page=start_idx, to_page=end_idx - 1)
                    batch_bytes = mini_doc.tobytes(garbage=3, deflate=True)
                finally:
                    mini_doc.close()

                contents: List[Any] = [
                    f"Extract MCQs from pages {start_idx + 1}–{end_idx}:",
                    types.Part.from_bytes(data=batch_bytes, mime_type="application/pdf"),
                ]
                del batch_bytes

                for model_name in (PRIMARY_GEMINI_MODEL, FALLBACK_GEMINI_MODEL):
                    try:
                        response = client.models.generate_content(
                            model=model_name,
                            contents=contents,
                            config=gen_config,
                        )
                        raw_text = (response.text or "").strip()
                        if raw_text:
                            parsed = json.loads(raw_text)
                            items = parsed.get("questions", []) if isinstance(parsed, dict) else parsed
                            norm = normalize_mcq_dicts(items)
                            if norm:
                                all_items.extend(norm)
                                break
                    except Exception:
                        # Silently abort on location block or API error
                        return normalize_mcq_dicts(all_items)

                del contents
                gc.collect()
        finally:
            doc.close()
            gc.collect()

        return normalize_mcq_dicts(all_items)
    except Exception:
        return []


# -----------------------------------------------------------------------------
# Master Entry Point Called by `quiz_creator.py`
# -----------------------------------------------------------------------------
async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    1. Extracts 2-column spatially sorted text via PyMuPDF (`fitz`) across all pages.
    2. Parses MCQs locally using `parse_mcqs_state_machine` (zero external API calls).
    3. Only if local extraction yields 0 MCQs (e.g., scanned image PDF), runs silent
       optional Gemini fallback.
    4. If still 0 MCQs, returns `([], None)` so `quiz_creator.py` keeps the user in
       the PDF upload state and displays the exact retry prompt.
    """
    doc = fitz.open(pdf_path)
    total_pages = len(doc)
    page_texts: List[str] = []

    try:
        if progress_msg is not None:
            try:
                await progress_msg.edit_text(
                    f"⏳ PDF के {total_pages} पेजों से प्रश्न निकाले जा रहे हैं..."
                )
            except BadRequest:
                pass

        for p_num in range(total_pages):
            page = doc.load_page(p_num)
            try:
                col_text = extract_column_aware_page_text(page)
                if col_text:
                    page_texts.append(col_text)
            finally:
                page = None
    finally:
        doc.close()
        gc.collect()

    full_column_sorted_text = "\n\n".join(page_texts)

    # Run 100% local 2-column state-machine MCQ parser first
    local_questions = parse_mcqs_state_machine(full_column_sorted_text)
    if len(local_questions) >= 1:
        logger.info(
            "✅ Local 2-column state-machine parser extracted %d MCQs from %d pages.",
            len(local_questions),
            total_pages,
        )
        return local_questions, None

    # Silent fallback only if local text extraction yielded 0 MCQs (scanned image PDF)
    vision_questions = await asyncio.to_thread(_silent_gemini_fallback_sync, pdf_path)
    if len(vision_questions) >= 1:
        return vision_questions, None

    return [], None
