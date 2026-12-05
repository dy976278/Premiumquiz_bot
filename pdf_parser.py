# -*- coding: utf-8 -*-
"""
Zero-API-Dependency Local 2-Column PyMuPDF + Hindi/English Regex PDF MCQ Parser (`pdf_parser.py`).

Execution Order:
  1. Local 2-Column Spatial PyMuPDF (`fitz`) + Comprehensive Hindi/English Regex Engine FIRST:
       - Separates Left Column (`x0 < page.rect.width * 0.48`) and Right Column (`x0 >= page.rect.width * 0.48`),
         sorts each column top-to-bottom (`y0`), and joins Left Column text followed by Right Column text.
       - Cleans noisy watermarks (`TG:`, `@...`, `click here`, `PdfXpert`, `search on TG`).
       - Splits ONLY on line-start question numbers `(?m)^(?:Q\s*)?\d+[\.\)]\s+` (never splitting
         internal `(1) (2) (3)` multi-statement lists).
       - Extracts 4 or 5 options `(a)`–`(e)` even when two options appear on the same line
         (e.g., `(a) निचले पूर्वपाषाण काल में (b) मध्य पूर्वपाषाण काल में`).
       - Matches Hindi and English answer lines `(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E])`
         (handling `उत्तर-(c)`, `उत्तर- (c)`, `उत्तरः (c)`, `उत्तर-(c&d)`, `उत्तर-(*)`, `Ans: (a)`).
       - Captures explanation text after the answer line up to the next question, and resolves
         `"उपर्युक्त प्रश्न की व्याख्या देखें"` by copying the previous question's explanation.
       - If >= 1 valid MCQ is extracted locally, returns IMMEDIATELY without calling Gemini API.
  2. Optional Gemini Multimodal Fallback (`gemini-4-hydrogen`) ONLY when local text extraction
     yields 0 MCQs (e.g., un-OCRed scanned image PDF), safely wrapped so `400 FAILED_PRECONDITION`
     (region block) or any API error never crashes the bot.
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

# Watermark & running header/footer line filters
WATERMARK_LINE_PATTERNS = [
    re.compile(r"(?im)^\s*(?:TG|IG)\s*:?\s*@?[A-Za-z0-9_]*\s*$"),
    re.compile(r"(?im)^\s*@[A-Za-z0-9_]{1,40}\s*$"),
    re.compile(r"(?im)^\s*(?:click\s+here|search\s+on\s+TG)\b.*$"),
    re.compile(r"(?im)^\s*(?:PdfXpert|PdfTaskari|pert|Kert)\s*$"),
    re.compile(r"(?im)^\s*B-\d+\s*$"),
    re.compile(r"(?im)^\s*Page\s+\d+\s+of\s+\d+\s*$"),
    re.compile(r"(?im)^\s*(?:सामान्य\s+अध्ययन|भारतीय\s+इतिहास|रतीय\s+इतिहास)\s*$"),
]


class ParsedMCQ(BaseModel):
    question: str = Field(..., min_length=2)
    options: List[str] = Field(..., min_length=4, max_length=5)
    correct_index: int = Field(..., ge=0, le=4)
    explanation: str = Field(default="")


class ParsedMCQBatch(BaseModel):
    questions: List[ParsedMCQ] = Field(default_factory=list)


def clean_extracted_text(raw_text: str) -> str:
    """Strip noisy Telegram watermarks (`TG:`, `@...`, `click here`, `PdfXpert`, `search on TG`) and normalize whitespace."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    for pat in WATERMARK_LINE_PATTERNS:
        text = pat.sub("", text)
    text = re.sub(r"(?i)\b(?:TG|IG)\s*:\s*@[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)@(?:PdfTaskari|freepdfhall)[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)(?:click\s+here|search\s+on\s+TG)\s*[-–:]?\s*@?[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)\bPdfXpert\b", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_column_aware_page_text(page: fitz.Page) -> Tuple[str, bool]:
    """
    Column-Aware Spatial Text Extraction using `page.get_text("blocks")`.
    Separates Left Column blocks (`x0 < page.rect.width * 0.48`) and Right Column blocks
    (`x0 >= page.rect.width * 0.48`), sorts each column top-to-bottom (`y0`), and merges
    Left Column text followed by Right Column text.
    """
    blocks = page.get_text("blocks")
    text_blocks = [
        b for b in blocks if len(b) >= 7 and b[6] == 0 and str(b[4]).strip()
    ]
    if not text_blocks:
        return clean_extracted_text(page.get_text("text")), False

    split_x = float(page.rect.width or 595.0) * 0.48

    left_col: List[Any] = []
    right_col: List[Any] = []

    for b in text_blocks:
        x0 = float(b[0])
        if x0 < split_x:
            left_col.append(b)
        else:
            right_col.append(b)

    is_two_column = len(left_col) >= 3 and len(right_col) >= 3

    left_col.sort(key=lambda b: (round(float(b[1]), 1), round(float(b[0]), 1)))
    right_col.sort(key=lambda b: (round(float(b[1]), 1), round(float(b[0]), 1)))

    merged_blocks = left_col + right_col
    raw_joined = "\n".join(str(b[4]).strip() for b in merged_blocks)
    return clean_extracted_text(raw_joined), is_two_column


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
# 1. Primary Local Hindi + English Regex MCQ Parser (Zero External API Needed)
# -----------------------------------------------------------------------------
def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    """
    Comprehensive local Hindi + English Regex engine:
      - Splits ONLY at line-start question numbers: `(?m)^(?:Q\s*)?\d+[\.\)]\s+`
        (never splits internal `(1) (2) (3)` statement lists).
      - Extracts 4 or 5 options labeled `(a)`, `(b)`, `(c)`, `(d)`, `(e)` even when two options
        appear on the same line (e.g., `(a) निचले पूर्वपाषाण काल में (b) मध्य पूर्वपाषाण काल में`).
      - Matches Hindi and English answer lines: `(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E\*])`
        (handling `उत्तर-(c)`, `उत्तर- (c)`, `उत्तरः (c)`, `(c&d)`, `(*)`, `Ans: (a)`).
      - Captures explanation text after the answer line up to the next question.
    """
    cleaned = clean_extracted_text(full_text)
    if not cleaned:
        return []

    splits = list(re.finditer(r"(?m)^(?:Q\s*)?\d{1,4}[\.\)]\s+", cleaned))
    if not splits:
        return []

    raw_results: List[Dict[str, Any]] = []
    letter_to_idx = {"a": 0, "b": 1, "c": 2, "d": 3, "e": 4, "*": 0}

    for idx, match in enumerate(splits):
        start = match.end()
        end = splits[idx + 1].start() if idx + 1 < len(splits) else len(cleaned)
        block = cleaned[start:end].strip()
        if not block:
            continue

        # Match options (a), (b), (c), (d) whether at line start OR inline on the same line
        opt_a = re.search(r"(?:^|\s)\([aA]\)\s+", block)
        opt_b = re.search(r"(?:^|\s)\([bB]\)\s+", block)
        opt_c = re.search(r"(?:^|\s)\([cC]\)\s+", block)
        opt_d = re.search(r"(?:^|\s)\([dD]\)\s+", block)

        if not (opt_a and opt_b and opt_c and opt_d):
            continue
        if not (opt_a.start() < opt_b.start() < opt_c.start() < opt_d.start()):
            continue

        q_stem = block[: opt_a.start()].strip()
        val_a = block[opt_a.end() : opt_b.start()].strip()
        val_b = block[opt_b.end() : opt_c.start()].strip()
        val_c = block[opt_c.end() : opt_d.start()].strip()

        tail = block[opt_d.end() :].strip()
        opt_e = re.search(r"(?:^|\s)\([eE]\)\s+", tail)

        # Match Hindi & English answer lines (`उत्तर-(c)`, `उत्तर- (c)`, `उत्तरः (c)`, `(c&d)`, `Ans: (a)`)
        ans_match = re.search(
            r"(?im)(?:^|\n|\s)(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E\*])(?:\s*[&,]\s*([a-eA-E]))?\)?\s*[:\-–]?\s*",
            tail,
        )
        if not ans_match:
            continue

        if opt_e and opt_e.start() < ans_match.start():
            val_d = tail[: opt_e.start()].strip()
            val_e = tail[opt_e.end() : ans_match.start()].strip()
            options = [val_a, val_b, val_c, val_d, val_e]
        else:
            val_d = tail[: ans_match.start()].strip()
            options = [val_a, val_b, val_c, val_d]

        # Strip trailing exam source line (e.g. `U.P.P.C.S. (Mains) 2006`) from option (d) if present
        val_d_clean = re.split(
            r"(?m)^(?:U\.P\.|64th|66th|Uttarakhand|Chhattisgarh|TGT|UP\s+PGT|UPPSC|UK\s+PSC|NVS|I\.A\.S\.|B\.P\.S\.C\.)",
            options[3],
        )[0].strip()
        if val_d_clean:
            options[3] = val_d_clean

        primary_char = ans_match.group(1).lower()
        secondary_char = (ans_match.group(2) or "").lower()
        correct_idx = letter_to_idx.get(primary_char, 0)

        after_ans = tail[ans_match.end() :].strip()
        # Strip exam source header line immediately after `उत्तर-(x)` if present
        after_ans = re.sub(
            r"^(?:U\.P\.|64th|66th|Uttarakhand|Chhattisgarh|TGT|UP\s+PGT|UPPSC|UK\s+PSC|NVS|I\.A\.S\.|B\.P\.S\.C\.)[^\n]*\n?",
            "",
            after_ans,
        ).strip()

        vyakhya_match = re.search(r"(?is)व्याख्या\s*[:ः\-–]\s*(.*)", after_ans)
        explanation_text = vyakhya_match.group(1).strip() if vyakhya_match else after_ans

        if primary_char == "*":
            explanation_text = f"[सही उत्तर: (*) विवादित/मूल्यांकन से बाहर] {explanation_text}".strip()
        elif secondary_char:
            explanation_text = f"[सही उत्तर: ({primary_char} & {secondary_char})] {explanation_text}".strip()

        if not q_stem or any(not o for o in options[:4]):
            continue

        raw_results.append(
            {
                "question": q_stem,
                "options": options,
                "correct_index": correct_idx,
                "explanation": explanation_text,
            }
        )

    return normalize_mcq_dicts(raw_results)


# -----------------------------------------------------------------------------
# 2. Optional Gemini Vision Fallback (Only When Local Text Yields 0 MCQs)
# -----------------------------------------------------------------------------
_GEMINI_SYSTEM_INSTRUCTION = (
    "You are an expert Indian competitive exam MCQ extractor. Extract EVERY numbered question "
    "(`1.`, `Q1.`) from the provided scanned PDF pages into strict JSON. Read left column "
    "top-to-bottom first, then right column top-to-bottom. Ignore watermarks (`TG:`, `@...`, "
    "`click here`, `PdfXpert`). Keep internal `(1) (2) (3)` statements inside their parent question. "
    "If explanation says 'उपर्युक्त प्रश्न की व्याख्या देखें', copy the previous question's explanation."
)


def _try_gemini_vision_fallback_sync(pdf_path: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Called ONLY if local 2-column PyMuPDF + Regex extracted 0 MCQs (e.g., scanned image PDF).
    Safely catches `400 FAILED_PRECONDITION` (unsupported IP location) and all API errors
    without crashing.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip() or (config.GEMINI_API_KEY or "")
    if not api_key:
        return [], "GEMINI_API_KEY not set"

    client = genai.Client(api_key=api_key)
    gen_config = types.GenerateContentConfig(
        system_instruction=_GEMINI_SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=ParsedMCQBatch,
    )

    all_items: List[Dict[str, Any]] = []
    last_err: Optional[str] = None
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
                f"Extract all MCQs from scanned PDF pages {start_idx + 1}–{end_idx}:",
                types.Part.from_bytes(data=batch_bytes, mime_type="application/pdf"),
            ]
            del batch_bytes

            batch_ok = False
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
                            batch_ok = True
                            break
                except Exception as exc:
                    err_str = str(exc)
                    last_err = f"{type(exc).__name__}: {err_str[:120]}"
                    logger.warning("Optional Gemini fallback skipped/failed on %s: %s", model_name, last_err)
                    # If server IP location is blocked (`FAILED_PRECONDITION`), stop retrying immediately
                    if "FAILED_PRECONDITION" in err_str or "location is not supported" in err_str:
                        return normalize_mcq_dicts(all_items), last_err

            del contents
            gc.collect()
            if not batch_ok and last_err and "FAILED_PRECONDITION" in last_err:
                break
    except Exception as exc:
        last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
        logger.warning("Gemini fallback error: %s", last_err)
    finally:
        doc.close()
        gc.collect()

    return normalize_mcq_dicts(all_items), last_err


# -----------------------------------------------------------------------------
# Master Entry Point Called by `quiz_creator.py`
# -----------------------------------------------------------------------------
async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    1. Runs Local 2-Column PyMuPDF (`fitz`) + Hindi/English Regex Parser FIRST across all pages.
       If >= 1 valid MCQ is extracted, returns IMMEDIATELY without calling Gemini API at all.
    2. Only if local extraction yields 0 MCQs (scanned image PDF), attempts optional Gemini fallback
       inside a safe try/except block.
    3. If still 0 MCQs, returns empty list so `quiz_creator.py` keeps the user in `WAITING_PDF`
       and displays the helpful retry prompt.
    """
    doc = fitz.open(pdf_path)
    total_pages = len(doc)
    page_texts: List[str] = []

    try:
        if progress_msg is not None:
            try:
                await progress_msg.edit_text(
                    f"⏳ PDF के {total_pages} पेजों से लोकल 2-कॉलम पार्सर द्वारा प्रश्न निकाले जा रहे हैं..."
                )
            except BadRequest:
                pass

        for p_num in range(total_pages):
            page = doc.load_page(p_num)
            try:
                col_text, _ = extract_column_aware_page_text(page)
                if col_text:
                    page_texts.append(col_text)
            finally:
                page = None
    finally:
        doc.close()
        gc.collect()

    full_column_sorted_text = "\n\n".join(page_texts)

    # Step 1: Run local 2-column Hindi + English Regex parser FIRST (zero external API call)
    local_questions = parse_mcqs_with_regex(full_column_sorted_text)
    if len(local_questions) >= 1:
        logger.info(
            "✅ Local 2-column parser extracted %d MCQs from %d pages (zero API calls).",
            len(local_questions),
            total_pages,
        )
        return local_questions, None

    # Step 2: Only if local text extraction yielded 0 MCQs (e.g., scanned image PDF), try optional Gemini fallback
    logger.info("Local text parser found 0 MCQs; trying optional Gemini Vision fallback...")
    if progress_msg is not None:
        try:
            await progress_msg.edit_text(
                "⏳ टेक्स्ट लेयर में प्रश्न नहीं मिले; स्कैन/इमेज मोड से जाँच की जा रही है..."
            )
        except BadRequest:
            pass

    vision_questions, api_err = await asyncio.to_thread(_try_gemini_vision_fallback_sync, pdf_path)
    if len(vision_questions) >= 1:
        return vision_questions, None

    # Step 3: Return helpful Hindi retry guidance while keeping user in WAITING_PDF state
    retry_note = (
        "(यदि यह स्कैन की गई इमेज PDF है, तो कृपया टेक्स्ट-आधारित PDF या Copy-Paste टेक्स्ट आज़माएँ)"
    )
    if api_err:
        logger.info("PDF yielded 0 MCQs after local + optional fallback (%s)", api_err)
    return [], retry_note
