# -*- coding: utf-8 -*-
"""
Bulletproof PDF MCQ Parser (`pdf_parser.py`).
Supports:
  1. Single-column clean MCQ sheets (`Q1. ... (a) ... (b) ... (c) ... (d) ... Ans: (a) व्याख्या: ...`)
  2. Two-column Indian competitive exam books (Ghatna Chakra Purvavlokan, Youth Competition Times)
     with column-aware block sorting (left column top-to-bottom, then right column top-to-bottom)
  3. Watermark & noise stripping (`TG: @...`, `click here`, `@freepdfhall`, page numbers)
  4. Multi-answer tags (`(c&d)`, `(a&b)`), 5-option BPSC questions (`(a)`-`(e)`), and cross-referenced
     explanations (`"उपर्युक्त प्रश्न की व्याख्या देखें"` resolved from the preceding question)
  5. Local deterministic Regex parser fallback (zero API calls needed on well-formatted text PDFs)
  6. Gemini 2.5 Flash with automatic fallback to Gemini 2.0 Flash in 5-page memory-safe batches
"""

import asyncio
import gc
import json
import logging
import re
import traceback
from typing import Any, Dict, List, Optional

import fitz  # PyMuPDF
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, ValidationError
from telegram.error import BadRequest

from config import config

logger = logging.getLogger("quiz_bot.pdf_parser")

PDF_BATCH_SIZE = 5
PRIMARY_GEMINI_MODEL = "gemini-2.5-flash"
FALLBACK_GEMINI_MODEL = "gemini-2.0-flash"

# Common Telegram / pirated PDF watermarks and headers/footers to strip cleanly
WATERMARK_PATTERNS = [
    re.compile(r"(?im)^\s*(?:TG|IG)\s*:?\s*@?[A-Za-z0-9_]*\s*$"),
    re.compile(r"(?im)^\s*@?[A-Za-z0-9_]{1,25}\s*$"),
    re.compile(r"(?im)^\s*click\s+here\s*[-–:]?\s*@?[A-Za-z0-9_]*\s*$"),
    re.compile(r"(?im)^\s*(?:PdfXpert|pert|Kert)\s*$"),
    re.compile(r"(?im)^\s*B-\d+\s*$"),
    re.compile(r"(?im)^\s*Page\s+\d+\s+of\s+\d+\s*$"),
    re.compile(r"(?im)^\s*(?:सामान्य\s+अध्ययन|भारतीय\s+इतिहास)\s*$"),
]


class ParsedMCQ(BaseModel):
    question: str = Field(..., min_length=2)
    options: List[str] = Field(..., min_length=4, max_length=5)
    correct_option_index: int = Field(..., ge=0, le=4)
    explanation: str = Field(default="")


class ParsedMCQBatch(BaseModel):
    questions: List[ParsedMCQ] = Field(default_factory=list)


def clean_extracted_text(raw_text: str) -> str:
    """Strip noisy Telegram watermarks, stray @handles, and redundant blank lines."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    for pat in WATERMARK_PATTERNS:
        text = pat.sub("", text)
    # Remove inline watermark tokens like `TG: @Po` or `click here - @freepdfhall`
    text = re.sub(r"(?i)\b(?:TG|IG)\s*:\s*@[A-Za-z0-9_]+\b", "", text)
    text = re.sub(r"(?i)click\s+here\s*[-–:]?\s*@[A-Za-z0-9_]+", "", text)
    # Collapse 3+ newlines into 2
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_column_aware_page_text(page: fitz.Page) -> str:
    """
    Extract text from a PyMuPDF page respecting 1-column vs 2-column layouts.
    For 2-column exam books (like Ghatna Chakra / Youth Competition), splits blocks
    around the horizontal page midpoint so the left column is read completely
    top-to-bottom before the right column.
    """
    blocks = page.get_text("blocks")  # (x0, y0, x1, y1, text, block_no, block_type)
    text_blocks = [
        b for b in blocks if len(b) >= 7 and b[6] == 0 and str(b[4]).strip()
    ]
    if not text_blocks:
        return clean_extracted_text(page.get_text("text"))

    page_width = float(page.rect.width or 595.0)
    mid_x = page_width * 0.48

    # Detect if page has substantial content on both left and right halves (2-column layout)
    left_blocks = [b for b in text_blocks if b[0] < mid_x and b[2] <= page_width * 0.62]
    right_blocks = [b for b in text_blocks if b[0] >= mid_x * 0.92]
    spanning_blocks = [b for b in text_blocks if b not in left_blocks and b not in right_blocks]

    is_two_column = len(left_blocks) >= 3 and len(right_blocks) >= 3

    if is_two_column:
        spanning_blocks.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
        left_blocks.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
        right_blocks.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
        ordered = spanning_blocks + left_blocks + right_blocks
    else:
        text_blocks.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
        ordered = text_blocks

    joined = "\n".join(str(b[4]).strip() for b in ordered)
    return clean_extracted_text(joined)


def normalize_mcq_dicts(raw_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Normalize extracted items into the canonical database format:
      `{"question": str, "options": list[str] (4 items), "correct_index": int (0..3), "explanation": str}`
    Also resolves `"उपर्युक्त प्रश्न की व्याख्या देखें"` from the previous question's explanation.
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
                    "correct_option_index",
                    item.get("correct_index", 0),
                )
            )

            # If a 5th BPSC option (e) exists and wasn't the answer, keep clean 4 options (a)-(d)
            if len(opts) > 4:
                if c_idx == 4:
                    opts = [opts[0], opts[1], opts[2], opts[4]]
                    c_idx = 3
                else:
                    opts = opts[:4]

            if c_idx < 0 or c_idx > 3:
                c_idx = 0

            exp = str(item.get("explanation", "") or "").strip()
            if exp and ("उपर्युक्त प्रश्न की व्याख्या देखें" in exp or "उपर्युक्त की व्याख्या देखें" in exp):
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
# Local Deterministic Regex Fallback Parser (Works Offline Without Gemini Quota)
# -----------------------------------------------------------------------------
_Q_START_RE = re.compile(
    r"(?m)^(?:Q\.?\s*|प्र\.?\s*|\()?(?P<num>\d{1,4})[\.\)]\s+(?P<body.+)$"
)


def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    """
    Deterministic regex parser for clean single-column or already column-sorted text:
      - Question numbers: `Q1.`, `1.`, `(1)`
      - Options: `(a)`..`(d)` or `A.`..`D.` (including `(e)` if present)
      - Answers: `Ans: (a)`, `Ans. (a)`, `उत्तर-(d)`, `उत्तर-(c&d)`, `Answer: B`
      - Explanations: `व्याख्या:` / `Explanation:` or text block after `उत्तर-(x)`
    """
    cleaned = clean_extracted_text(full_text)
    if not cleaned:
        return []

    # Split text into candidate question blocks at `Q1.` or `1.` at line start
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

        # Locate options (a) / (b) / (c) / (d) or A. / B. / C. / D.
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

        # Find Answer marker in tail (`Ans: (a)`, `उत्तर-(d)`, `उत्तर-(c&d)`, `Ans. (a) : ...`)
        ans_match = re.search(
            r"(?im)^(?:Ans(?:wer)?|उत्तर)\s*[\.\-:]+\s*[\(\[]?([a-eA-E])(?:\s*[&,]\s*[a-eA-E])?[\)\]]?\s*[:\-]?\s*",
            tail,
        )

        if ans_match:
            if opt_e and opt_e.start() < ans_match.start():
                val_d = tail[: opt_e.start()].strip()
                val_e = tail[opt_e.end() : ans_match.start()].strip()
                options = [val_a, val_b, val_c, val_d, val_e]
            else:
                val_d = tail[: ans_match.start()].strip()
                options = [val_a, val_b, val_c, val_d]

            ans_char = ans_match.group(1).lower()
            correct_idx = letter_to_idx.get(ans_char, 0)
            after_ans = tail[ans_match.end() :].strip()
            after_ans = re.sub(r"^(?:व्याख्या|Explanation)\s*[:\-–]\s*", "", after_ans, flags=re.IGNORECASE).strip()
        else:
            # No explicit answer tag found in block; skip regex match so Gemini can solve it
            continue

        if not q_stem or any(not o for o in options[:4]):
            continue

        raw_results.append(
            {
                "question": q_stem,
                "options": options,
                "correct_option_index": correct_idx,
                "explanation": after_ans,
            }
        )

    return normalize_mcq_dicts(raw_results)


# -----------------------------------------------------------------------------
# Gemini 2.5 Flash + Automatic Fallback to Gemini 2.0 Flash Batch Extractor
# -----------------------------------------------------------------------------
async def _call_gemini_with_fallback(
    contents: List[Any],
    system_instruction: str,
) -> List[Dict[str, Any]]:
    if not config.GEMINI_API_KEY:
        return []

    client = genai.Client(api_key=config.GEMINI_API_KEY)
    gen_config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        response_mime_type="application/json",
        response_schema=ParsedMCQBatch,
        temperature=0.1,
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
                return normalize_mcq_dicts(items)
        except Exception as exc:
            logger.warning(
                "Gemini model %s failed or returned empty; trying fallback. Error: %s\n%s",
                model_name,
                exc,
                traceback.format_exc(),
            )
            await asyncio.sleep(0.5)

    return []


async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """
    Master PDF MCQ extraction pipeline:
      1. Opens PDF via PyMuPDF (`fitz`) and extracts column-aware text per page.
      2. Sends 5-page batches (both column-sorted text + rendered JPEG page images for scanned/
         complex 2-column exam books) to `gemini-2.5-flash` (with `gemini-2.0-flash` fallback).
      3. If Gemini returns 0 items for a batch (e.g. API quota/rate limit), automatically runs
         the local deterministic Regex parser (`parse_mcqs_with_regex`) on that batch's text.
      4. Resolves `"उपर्युक्त प्रश्न की व्याख्या देखें"` across the full extracted question list.
    """
    system_prompt = (
        "You are an expert Indian competitive exam MCQ extractor (UPSC, BPSC, UPPSC, SSC, TGT/PGT). "
        "Extract EVERY multiple-choice question from the provided PDF pages into strict JSON.\n"
        "CRITICAL RULES:\n"
        "1. Read 2-column pages (like Ghatna Chakra Purvavlokan or Youth Competition) in exact reading "
        "order: left column top-to-bottom first, then right column top-to-bottom.\n"
        "2. Completely ignore watermarks like 'TG: @...', 'IG: @...', 'click here - @...', and page headers.\n"
        "3. Preserve exact Hindi (Devanagari) and English bilingual text.\n"
        "4. Each question must have `options` (4 or 5 strings for a, b, c, d, [e]).\n"
        "5. Set `correct_option_index` (0=a, 1=b, 2=c, 3=d, 4=e). For multi-answers like `उत्तर-(c&d)` "
        "or `उत्तर-(a&b)`, set `correct_option_index` to the first correct letter (e.g. 2 for c, 0 for a) "
        "and note both correct options in `explanation`.\n"
        "6. Extract the full explanation (`व्याख्या`) into `explanation`. If it says "
        "'उपर्युक्त प्रश्न की व्याख्या देखें', copy the explanation from the preceding question."
    )

    all_raw_items: List[Dict[str, Any]] = []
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

            batch_contents: List[Any] = [
                f"Extract all MCQs, options, answers, and explanations from pages {page_label} of {total_pages}:"
            ]
            batch_texts: List[str] = []

            for page_num in range(start_idx, end_idx):
                page = doc.load_page(page_num)
                try:
                    col_text = extract_column_aware_page_text(page)
                    if col_text:
                        batch_texts.append(f"=== Page {page_num + 1} ===\n{col_text}")

                    # Render page image so 2-column & scanned Devanagari pages parse reliably
                    pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)
                    img_bytes = pix.tobytes("jpeg", jpg_quality=82)
                    del pix
                    batch_contents.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))
                finally:
                    page = None

            combined_batch_text = "\n\n".join(batch_texts)
            if combined_batch_text:
                batch_contents.append(f"Column-Sorted Extracted Text:\n{combined_batch_text[:18000]}")

            batch_mcqs = await _call_gemini_with_fallback(batch_contents, system_prompt)

            # Fallback to local Regex parser if Gemini returned 0 questions (e.g. quota limit)
            if not batch_mcqs and combined_batch_text:
                logger.info("Using local Regex fallback parser for PDF pages %s", page_label)
                batch_mcqs = parse_mcqs_with_regex(combined_batch_text)

            all_raw_items.extend(batch_mcqs)

            batch_contents.clear()
            batch_texts.clear()
            gc.collect()
            await asyncio.sleep(0.2)

    except Exception as exc:
        logger.error("Fatal error during PDF parsing:\n%s", traceback.format_exc())
        raise exc
    finally:
        doc.close()
        gc.collect()

    return normalize_mcq_dicts(all_raw_items)
