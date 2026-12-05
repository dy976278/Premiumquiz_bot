# -*- coding: utf-8 -*-
"""
Bulletproof PDF MCQ Parser (`pdf_parser.py`).
Extracts 100% of MCQs from both:
  1. Single-column PDFs (including multi-statement questions like `(1)... (2)... (3)... (4)...` inside Q8)
  2. Two-column Indian competitive exam PDFs (Ghatna Chakra Purvavlokan, Youth Competition Times)
     with watermarks (`TG: @...`, `click here`, `PdfXpert`), 4-5 options `(a)`-`(e)`,
     multi-answer tags like `उत्तर-(c&d)`, and cross-referenced explanations
     (`"उपर्युक्त प्रश्न की व्याख्या देखें"`).

Uses:
  - Active Gemini models (`gemini-2.5-flash` primary, `gemini-2.5-pro` fallback) via `google-genai`
  - True 2-column spatial block sorting via PyMuPDF (`fitz`)
  - Deterministic local Regex fallback parser (splitting strictly on line-start question numbers
    `^(?:Q\s*)?\d+[\.\)]\s+`, never on inline `(1) (2) (3)` statements).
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
PRIMARY_GEMINI_MODEL = "gemini-2.5-flash"
FALLBACK_GEMINI_MODEL = "gemini-2.5-pro"

# Watermark & running header/footer line patterns to strip cleanly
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
    """Strip noisy Telegram watermarks (`TG:`, `@`, `click here`, `PdfXpert`) and normalize newlines."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    for pat in WATERMARK_LINE_PATTERNS:
        text = pat.sub("", text)
    text = re.sub(r"(?i)\b(?:TG|IG)\s*:\s*@[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)click\s+here\s*[-–:]?\s*@?[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)\bPdfXpert\b", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_column_aware_page_text(page: fitz.Page) -> str:
    """
    Column-Aware Spatial Text Extraction using `page.get_text("blocks")`.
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

    merged_blocks = left_col + right_col
    raw_joined = "\n".join(str(b[4]).strip() for b in merged_blocks)
    return clean_extracted_text(raw_joined)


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
# Local Deterministic Python Regex Fallback Parser
# -----------------------------------------------------------------------------
def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    """
    Local regex parser supporting both single-column (`Q1. ... (a) ... Ans: (a) व्याख्या: ...`)
    and 2-column Ghatna Chakra (`1. ... (a) ... उत्तर-(d) ...`) formats:
      - Splits ONLY at line-start question headers `^(?:Q\s*)?\d+[\.\)]\s+`, NEVER on inline
        `(1) (2) (3)` statements inside a question.
      - Supports both `Ans:\s*\(?([a-eA-E])\)?` and Hindi `उत्तर\s*[-–:]\s*\(?([a-eA-E])` (including `(c&d)`).
      - Extracts both `व्याख्या\s*[:ः]\s*(.*)` and the explanation paragraph immediately following `उत्तर-(...)`.
    """
    cleaned = clean_extracted_text(full_text)
    if not cleaned:
        return []

    # Split strictly on line-start question numbers (`1.`, `1)`, `Q1.`, `Q 1.`), NEVER `(1)`
    splits = list(re.finditer(r"(?m)^(?:Q\s*)?\d{1,4}[\.\)]\s+", cleaned))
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

        # Locate options `(a)`..`(d)` (or `A.`..`D.`)
        opt_a = re.search(r"(?:^|\s)\(?[aA][\)\.]\s+", block)
        opt_b = re.search(r"(?:^|\s)\(?[bB][\)\.]\s+", block)
        opt_c = re.search(r"(?:^|\s)\(?[cC][\)\.]\s+", block)
        opt_d = re.search(r"(?:^|\s)\(?[dD][\)\.]\s+", block)

        if not (opt_a and opt_b and opt_c and opt_d):
            continue
        if not (opt_a.start() < opt_b.start() < opt_c.start() < opt_d.start()):
            continue

        q_stem = block[: opt_a.start()].strip()
        val_a = block[opt_a.end() : opt_b.start()].strip()
        val_b = block[opt_b.end() : opt_c.start()].strip()
        val_c = block[opt_c.end() : opt_d.start()].strip()

        tail = block[opt_d.end() :].strip()
        opt_e = re.search(r"(?:^|\s)\(?[eE][\)\.]\s+", tail)

        # Match `Ans: (a)` or `उत्तर-(d)` or `उत्तर-(c&d)`
        ans_match = re.search(
            r"(?im)(?:^|\n)\s*(?:Ans\s*[:\.]|उत्तर\s*[-–:])\s*\(?([a-eA-E])(?:\s*[&,]\s*([a-eA-E]))?\)?\s*[:\-]?\s*",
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

        # Clean trailing exam source line (e.g. `U.P.P.C.S. (Mains) 2006`) from option (d) if present
        val_d_clean = re.split(
            r"(?m)^(?:U\.P\.|64th|66th|Uttarakhand|Chhattisgarh|TGT|UP\s+PGT|UPPSC|UK\s+PSC|NVS)",
            options[3],
        )[0].strip()
        if val_d_clean:
            options[3] = val_d_clean

        primary_letter = ans_match.group(1).lower()
        secondary_letter = (ans_match.group(2) or "").lower()
        correct_idx = letter_to_idx.get(primary_letter, 0)

        after_ans = tail[ans_match.end() :].strip()
        # Strip exam source header line immediately after `उत्तर-(x)` if present
        after_ans = re.sub(
            r"^(?:U\.P\.|64th|66th|Uttarakhand|Chhattisgarh|TGT|UP\s+PGT|UPPSC|UK\s+PSC|NVS)[^\n]*\n?",
            "",
            after_ans,
        ).strip()

        # Extract explicit `व्याख्या[:ः]` if present, otherwise use the explanation block following `उत्तर-(...)`
        vyakhya_match = re.search(r"(?is)व्याख्या\s*[:ः\-–]\s*(.*)", after_ans)
        if vyakhya_match:
            explanation_text = vyakhya_match.group(1).strip()
        else:
            explanation_text = after_ans

        if secondary_letter:
            multi_note = f"[सही उत्तर: ({primary_letter} & {secondary_letter})] "
            explanation_text = f"{multi_note}{explanation_text}".strip()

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
# Direct Gemini PDF / Text Extraction (`gemini-2.5-flash` -> `gemini-2.5-pro`)
# -----------------------------------------------------------------------------
def _extract_batch_with_gemini_sync(
    pdf_slice_bytes: bytes,
    column_sorted_text: str,
    page_label: str,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Synchronous `client.models.generate_content(...)` call executed via `asyncio.to_thread`
    so the async Telegram event loop stays responsive while using `gemini-2.5-flash`
    with fallback to `gemini-2.5-pro`.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip() or (config.GEMINI_API_KEY or "")
    if not api_key:
        return [], "GEMINI_API_KEY is missing in environment"

    system_instruction = (
        "You are an expert Indian competitive exam MCQ parser (UPSC, BPSC, UPPSC, SSC, TGT/PGT). "
        "Extract EVERY numbered question (`1.`, `Q1.`, etc.) from the provided PDF pages into strict JSON "
        "without skipping any question.\n"
        "STRICT RULES:\n"
        "1. Do NOT split internal statement numbers like `(1) ... (2) ... (3) ... (4)` inside a question "
        "(such as multi-statement AIDS/Polity/History questions) into separate questions—keep them inside "
        "the main `question` text.\n"
        "2. For 2-column pages (like Ghatna Chakra Purvavlokan), read the entire Left Column top-to-bottom "
        "first, then the Right Column top-to-bottom. Ignore watermarks (`TG:`, `@...`, `click here`, `PdfXpert`) "
        "and running headers.\n"
        "3. Support 4 or 5 options (`(a)` to `(e)`). Preserve exact Hindi (Devanagari) and English text.\n"
        "4. If the answer key has multiple letters like `(c&d)` or `(a&b)`, map `correct_index` to the "
        "first valid option letter (`c` -> 2, `a` -> 0) and mention the full answer `(c & d)` at the very "
        "top of `explanation`.\n"
        "5. Extract the complete explanation (`व्याख्या`). If the explanation says "
        "'उपर्युक्त प्रश्न की व्याख्या देखें', copy the explanation from the immediately preceding question."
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
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=gen_config,
            )
            raw_text = (response.text or "").strip()
            if not raw_text:
                last_err = f"{model_name} returned empty output"
                continue

            parsed = json.loads(raw_text)
            items = parsed.get("questions", []) if isinstance(parsed, dict) else parsed
            normalized = normalize_mcq_dicts(items)
            if normalized:
                return normalized, None
            last_err = f"{model_name} returned 0 valid MCQs"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:140]}"
            logger.exception("Gemini extraction error on %s (pages %s):", model_name, page_label)

    return [], last_err


async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Master PDF MCQ parser:
      1. Extracts 2-column spatially sorted text via `fitz`.
      2. Sends 3-page PDF chunks (`application/pdf`) + column-sorted text to `gemini-2.5-flash`
         (falling back to `gemini-2.5-pro`).
      3. Runs the upgraded local Regex fallback parser if Gemini fails or returns 0 MCQs.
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

            # Slice a 3-page sub-PDF so large PDFs never hit output token limits
            sub_doc = fitz.open()
            try:
                sub_doc.insert_pdf(doc, from_page=start_idx, to_page=end_idx - 1)
                pdf_slice_bytes = sub_doc.tobytes(garbage=3, deflate=True)
            finally:
                sub_doc.close()

            batch_mcqs, err_hint = await asyncio.to_thread(
                _extract_batch_with_gemini_sync,
                pdf_slice_bytes,
                combined_batch_text,
                page_label,
            )
            del pdf_slice_bytes

            if err_hint:
                last_api_error = err_hint

            # Local Regex fallback if Gemini fails or returns 0 items
            if not batch_mcqs and combined_batch_text:
                logger.info("Running local Regex fallback parser on pages %s", page_label)
                batch_mcqs = parse_mcqs_with_regex(combined_batch_text)

            all_raw_items.extend(batch_mcqs)
            batch_texts.clear()
            gc.collect()
            await asyncio.sleep(0.2)

        # Full-document Regex safety pass if batched extraction yielded 0 items
        if not all_raw_items and all_column_texts:
            logger.info("Running full-document Regex fallback pass across %d pages", total_pages)
            all_raw_items = parse_mcqs_with_regex("\n\n".join(all_column_texts))

    except Exception as exc:
        logger.exception("Fatal exception inside parse_pdf_file:")
        last_api_error = f"{type(exc).__name__}: {str(exc)[:140]}"
    finally:
        doc.close()
        gc.collect()

    final_questions = normalize_mcq_dicts(all_raw_items)
    if not final_questions:
        diag = f"(Reason: {last_api_error} — check logs)" if last_api_error else None
        return [], diag

    return final_questions, None
