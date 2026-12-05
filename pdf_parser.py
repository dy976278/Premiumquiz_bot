# -*- coding: utf-8 -*-
"""
Bulletproof PDF MCQ Parser (`pdf_parser.py`).
Fixes 2-column Indian exam PDFs (Ghatna Chakra Purvavlokan, Youth Competition Times)
and single-column MCQ sheets (`Q1. ... (a) ... Ans: (a) व्याख्या: ...`):
  - Step A: True 2-column spatial block separation (`x0 < page.rect.width * 0.48` vs `>= 0.48`),
            sorted top-to-bottom (`y0`), stripping watermarks (`TG:`, `@`, `click here`, `PdfXpert`).
  - Step B: 3-page batch extraction using `google-genai` (`gemini-2.5-flash` with fallback to
            `gemini-2.0-flash`) passing clean column-sorted text AND direct PDF slice bytes
            (`types.Part.from_bytes(data=pdf_slice_bytes, mime_type="application/pdf")`) so
            both text-layer and scanned/complex layouts parse reliably.
  - Step C: Deterministic local Python Regex fallback (`1. ... (a) ... उत्तर-(d)` and
            `Q1. ... (a) ... Ans: (a)`) if `GEMINI_API_KEY` is missing, rate-limited, or fails.
  - Resolves `"उपर्युक्त प्रश्न की व्याख्या देखें"` from the preceding question's explanation.
"""

import asyncio
import gc
import json
import logging
import os
import re
import traceback
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, ValidationError
from telegram.error import BadRequest

from config import config

logger = logging.getLogger("quiz_bot.pdf_parser")

PDF_BATCH_SIZE = 3
PRIMARY_GEMINI_MODEL = "gemini-2.5-flash"
FALLBACK_GEMINI_MODEL = "gemini-2.0-flash"

# Watermark & header/footer line filters
WATERMARK_LINE_PATTERNS = [
    re.compile(r"(?im)^\s*(?:TG|IG)\s*:?\s*@?[A-Za-z0-9_]*\s*$"),
    re.compile(r"(?im)^\s*@[A-Za-z0-9_]{1,30}\s*$"),
    re.compile(r"(?im)^\s*click\s+here\b.*$"),
    re.compile(r"(?im)^\s*(?:PdfXpert|pert|Kert)\s*$"),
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
    """Strip noisy watermarks (`TG:`, `@`, `click here`, `PdfXpert`) and normalize whitespace."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    for pat in WATERMARK_LINE_PATTERNS:
        text = pat.sub("", text)
    # Strip inline watermark fragments
    text = re.sub(r"(?i)\b(?:TG|IG)\s*:\s*@[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)click\s+here\s*[-–:]?\s*@?[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)\bPdfXpert\b", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_column_aware_page_text(page: fitz.Page) -> str:
    """
    Step A: Column-Aware Spatial Text Extraction using `page.get_text("blocks")`.
    Separates Left Column (`x0 < page.rect.width * 0.48`) and Right Column (`x0 >= page.rect.width * 0.48`),
    sorts each column top-to-bottom (`y0`), and merges Left Column followed by Right Column.
    """
    blocks = page.get_text("blocks")  # (x0, y0, x1, y1, text, block_no, block_type)
    text_blocks = [
        b for b in blocks if len(b) >= 7 and b[6] == 0 and str(b[4]).strip()
    ]
    if not text_blocks:
        return clean_extracted_text(page.get_text("text"))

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

    # Merge Left Column top-to-bottom, then Right Column top-to-bottom
    merged_blocks = left_col + right_col
    raw_joined = "\n".join(str(b[4]).strip() for b in merged_blocks)
    return clean_extracted_text(raw_joined)


def normalize_mcq_dicts(raw_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Normalize parsed MCQs into canonical 4-option DB schema:
      `{"question": str, "options": list[str] (4 items), "correct_index": int (0..3), "explanation": str}`
    Resolves `"उपर्युक्त प्रश्न की व्याख्या देखें"` from the previous question's explanation.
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

            # Handle 5-option BPSC questions `(a)-(e)` cleanly within 4-poll-option limit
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
# Step C: Local Deterministic Python Regex Fallback Parser
# -----------------------------------------------------------------------------
def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    """
    Robust local regex parser supporting both:
      - `1. ... (a) ... (b) ... (c) ... (d) ... उत्तर-(d) व्याख्या...`
      - `Q1. ... (a) ... (b) ... (c) ... (d) ... Ans: (a) व्याख्या: ...`
    """
    cleaned = clean_extracted_text(full_text)
    if not cleaned:
        return []

    # Split on question boundaries: `Q1.`, `1.`, `(1)`, `प्र. 1.` at start of line
    splits = list(re.finditer(r"(?m)^(?:Q\.?\s*|प्र\.?\s*|\()?\d{1,4}[\.\)]\s+", cleaned))
    if not splits:
        return []

    raw_results: List[Dict[str, Any]] = []
    letter_to_idx = {"a": 0, "b": 1, "c": 2, "d": 3, "e": 4}

    for idx, match in enumerate(splits):
        start = match.end()
        end = splits[idx + 1].start() if idx + 1 < len(splits) else len(cleaned)
        block = cleaned[start:end].strip()
        if not block:
            continue

        opt_a = re.search(r"(?:^|\s)[\(\[]?[aA][\)\]\.]\s+", block)
        opt_b = re.search(r"(?:^|\s)[\(\[]?[bB][\)\]\.]\s+", block)
        opt_c = re.search(r"(?:^|\s)[\(\[]?[cC][\)\]\.]\s+", block)
        opt_d = re.search(r"(?:^|\s)[\(\[]?[dD][\)\]\.]\s+", block)

        if not (opt_a and opt_b and opt_c and opt_d):
            continue
        if not (opt_a.start() < opt_b.start() < opt_c.start() < opt_d.start()):
            continue

        q_stem = block[: opt_a.start()].strip()
        val_a = block[opt_a.end() : opt_b.start()].strip()
        val_b = block[opt_b.end() : opt_c.start()].strip()
        val_c = block[opt_c.end() : opt_d.start()].strip()

        tail = block[opt_d.end() :].strip()
        opt_e = re.search(r"(?:^|\s)[\(\[]?[eE][\)\]\.]\s+", tail)

        # Match `Ans: (a)`, `Ans. (a)`, `उत्तर-(d)`, `उत्तर-(c&d)`, `उत्तर-`
        ans_match = re.search(
            r"(?im)(?:^|\n)\s*(?:Ans(?:wer)?|उत्तर)\s*[\.\-:]+\s*[\(\[]?([a-eA-E])(?:\s*[&,]\s*[a-eA-E])?[\)\]]?\s*[:\-]?\s*",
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

        # Clean trailing exam tags (e.g. `U.P.P.C.S. (Mains) 2006`) from val_d if present
        val_d_clean = re.split(
            r"(?m)^(?:U\.P\.|64th|66th|Uttarakhand|Chhattisgarh|TGT|UP\s+PGT|UPPSC|UK\s+PSC|NVS)",
            options[3],
        )[0].strip()
        if val_d_clean:
            options[3] = val_d_clean

        ans_char = ans_match.group(1).lower()
        correct_idx = letter_to_idx.get(ans_char, 0)

        after_ans = tail[ans_match.end() :].strip()
        # Strip leading exam name line before explanation paragraph if present
        after_ans = re.sub(
            r"^(?:U\.P\.|64th|66th|Uttarakhand|Chhattisgarh|TGT|UP\s+PGT|UPPSC|UK\s+PSC|NVS)[^\n]*\n?",
            "",
            after_ans,
        ).strip()
        after_ans = re.sub(
            r"^(?:व्याख्या|Explanation)\s*[:\-–]\s*",
            "",
            after_ans,
            flags=re.IGNORECASE,
        ).strip()

        if not q_stem or any(not o for o in options[:4]):
            continue

        raw_results.append(
            {
                "question": q_stem,
                "options": options,
                "correct_index": correct_idx,
                "explanation": after_ans,
            }
        )

    return normalize_mcq_dicts(raw_results)


# -----------------------------------------------------------------------------
# Step B: Direct Gemini PDF / Text Extraction (`google-genai`)
# -----------------------------------------------------------------------------
async def _extract_batch_with_gemini(
    pdf_slice_bytes: bytes,
    column_sorted_text: str,
    page_label: str,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Send a 3-page PDF slice directly via `types.Part.from_bytes(data=pdf_slice_bytes, mime_type="application/pdf")`
    alongside clean column-sorted text to `gemini-2.5-flash` (with `gemini-2.0-flash` fallback).
    Returns `(extracted_questions, last_error_hint)`.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip() or (config.GEMINI_API_KEY or "")
    if not api_key:
        return [], "GEMINI_API_KEY missing in environment"

    system_instruction = (
        "You are an expert Indian competitive exam MCQ parser (UPSC, BPSC, UPPSC, SSC, TGT/PGT). "
        "Extract EVERY multiple-choice question from the provided PDF pages into strict JSON.\n"
        "RULES:\n"
        "1. Read 2-column pages (like Ghatna Chakra Purvavlokan or Youth Competition) in exact reading "
        "order: Left Column top-to-bottom first, then Right Column top-to-bottom.\n"
        "2. Ignore watermarks (`TG: @...`, `@...`, `click here`, `PdfXpert`) and running headers.\n"
        "3. Preserve exact Hindi (Devanagari) and English bilingual text.\n"
        "4. Return `options` (4 or 5 strings for a, b, c, d, [e]), `correct_index` (0=a, 1=b, 2=c, 3=d, 4=e), "
        "and `explanation` (`व्याख्या`). For multi-answers like `उत्तर-(c&d)`, set `correct_index` to "
        "the first correct option (e.g. 2 for c) and note both in `explanation`. If explanation says "
        "'उपर्युक्त प्रश्न की व्याख्या देखें', copy the explanation from the preceding question."
    )

    contents: List[Any] = [
        f"Extract all MCQs from PDF pages {page_label}:",
        types.Part.from_bytes(data=pdf_slice_bytes, mime_type="application/pdf"),
    ]
    if column_sorted_text:
        contents.append(f"Column-Sorted Reference Text:\n{column_sorted_text[:18000]}")

    client = genai.Client(api_key=api_key)
    gen_config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        response_mime_type="application/json",
        response_schema=ParsedMCQBatch,
        temperature=0.1,
    )

    last_err: Optional[str] = None
    for model_name in (PRIMARY_GEMINI_MODEL, FALLBACK_GEMINI_MODEL):
        try:
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=gen_config,
            )
            raw_text = (response.text or "").strip()
            if not raw_text:
                last_err = f"{model_name} returned empty response"
                continue

            parsed = json.loads(raw_text)
            items = parsed.get("questions", []) if isinstance(parsed, dict) else parsed
            normalized = normalize_mcq_dicts(items)
            if normalized:
                return normalized, None
            last_err = f"{model_name} returned 0 valid MCQs"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
            logger.exception("Gemini extraction error on %s (pages %s):", model_name, page_label)
            await asyncio.sleep(0.5)

    return [], last_err


async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Master PDF MCQ parser combining Step A (2-Column Spatial Text), Step B (Direct PDF Bytes
    Gemini 2.5/2.0 Flash), and Step C (Local Regex Fallback).
    Returns `(questions_list, diagnostic_hint_if_empty)`.
    """
    all_raw_items: List[Dict[str, Any]] = []
    all_column_texts: List[str] = []
    last_api_error: Optional[str] = None

    doc = fitz.open(pdf_path)
    total_pages = len(doc)

    try:
        for start_idx in range(0, total_pages, PDF_BATCH_SIZE):
            end_idx = min(start_idx + PDF_BATCH_SIZE, total_pages)
            page_label = f"{start_idx + 1}–{end_idx}"

            if progress_msg is not None:
                try:
                    await progress_msg.edit_text(
                        f"⏳ PDF प्रोसेस हो रही है: पेज {page_label} / {total_pages}...\n"
                        f"📊 अब तक निकाले गए प्रश्न: {len(all_raw_items)}"
                    )
                except BadRequest:
                    pass

            # Step A: Extract 2-column-aware text for this batch
            batch_texts: List[str] = []
            for p_num in range(start_idx, end_idx):
                page = doc.load_page(p_num)
                try:
                    col_txt = extract_column_aware_page_text(page)
                    if col_txt:
                        batch_texts.append(col_txt)
                        all_column_texts.append(col_txt)
                finally:
                    page = None

            combined_batch_text = "\n\n".join(batch_texts)

            # Build a lightweight sub-PDF containing ONLY this 3-page batch (`application/pdf`)
            sub_doc = fitz.open()
            try:
                sub_doc.insert_pdf(doc, from_page=start_idx, to_page=end_idx - 1)
                pdf_slice_bytes = sub_doc.tobytes(garbage=3, deflate=True)
            finally:
                sub_doc.close()

            # Step B: Direct Gemini multimodal PDF + column-sorted text extraction
            batch_mcqs, err_hint = await _extract_batch_with_gemini(
                pdf_slice_bytes=pdf_slice_bytes,
                column_sorted_text=combined_batch_text,
                page_label=page_label,
            )
            del pdf_slice_bytes

            if err_hint:
                last_api_error = err_hint

            # Step C: Local Regex fallback for this batch if Gemini failed or returned 0
            if not batch_mcqs and combined_batch_text:
                logger.info("Running local Regex fallback parser on pages %s", page_label)
                batch_mcqs = parse_mcqs_with_regex(combined_batch_text)

            all_raw_items.extend(batch_mcqs)
            batch_texts.clear()
            gc.collect()
            await asyncio.sleep(0.2)

        # Full-document Regex safety pass if batched pass still yielded 0 items
        if not all_raw_items and all_column_texts:
            logger.info("Running full-document Regex fallback pass across %d pages", total_pages)
            all_raw_items = parse_mcqs_with_regex("\n\n".join(all_column_texts))

    except Exception as exc:
        logger.exception("Fatal exception inside parse_pdf_file:")
        last_api_error = f"{type(exc).__name__}: {str(exc)[:120]}"
    finally:
        doc.close()
        gc.collect()

    final_questions = normalize_mcq_dicts(all_raw_items)
    if not final_questions:
        diag = f"(Reason: {last_api_error} — check logs)" if last_api_error else None
        return [], diag

    return final_questions, None
