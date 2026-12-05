# -*- coding: utf-8 -*-
"""
Bulletproof PDF MCQ Parser (`pdf_parser.py`).
Supports:
  1. Multimodal 3-Page Mini-PDF & 150-DPI Vision Extraction via active Gemini models:
       - Primary:  `gemini-2.5-flash`
       - Fallback: `gemini-flash-latest` (with `gemini-2.5-flash-lite` backup)
     (Completely removes retired `gemini-2.5-pro` and `gemini-2.0-flash`.)
  2. Two-Column Indian Competitive Exam Books (Ghatna Chakra Purvavlokan, Drishti NCERT,
     Youth Competition Times) with spatial column sorting (`x0 < page.rect.width * 0.48` vs `>= 0.48`),
     stripping watermarks (`TG:`, `@PdfTaskari`, `@freepdfhall`, `click here`, `PdfXpert`),
     handling `(a)`-`(e)` options, multi-answers `(c&d)` / `(*)`, and resolving
     `"उपर्युक्त प्रश्न की व्याख्या देखें"` from the preceding question's explanation.
  3. Upgraded Local Regex Fallback for Hindi & Bilingual Books (`^(?:Q\s*)?\d+[\.\)]\s+`,
     `\([a-eA-E]\)`, `(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E])`).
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
FALLBACK_GEMINI_MODEL = "gemini-flash-latest"
TERTIARY_GEMINI_MODEL = "gemini-2.5-flash-lite"

# Watermark & running header/footer line patterns to strip cleanly
WATERMARK_LINE_PATTERNS = [
    re.compile(r"(?im)^\s*(?:TG|IG)\s*:?\s*@?[A-Za-z0-9_]*\s*$"),
    re.compile(r"(?im)^\s*@[A-Za-z0-9_]{1,35}\s*$"),
    re.compile(r"(?im)^\s*click\s+here\b.*$"),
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
    """Strip noisy Telegram watermarks (`TG:`, `@PdfTaskari`, `@freepdfhall`, `click here`) and normalize newlines."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    for pat in WATERMARK_LINE_PATTERNS:
        text = pat.sub("", text)
    text = re.sub(r"(?i)\b(?:TG|IG)\s*:\s*@[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)@(?:PdfTaskari|freepdfhall)[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)click\s+here\s*[-–:]?\s*@?[A-Za-z0-9_]*", "", text)
    text = re.sub(r"(?i)\bPdfXpert\b", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_column_aware_page_text(page: fitz.Page) -> Tuple[str, bool]:
    """
    Column-Aware Spatial Text Extraction using `page.get_text("blocks")`.
    Separates Left Column (`x0 < page.rect.width * 0.48`) and Right Column (`x0 >= page.rect.width * 0.48`),
    sorts each column top-to-bottom (`y0`), and merges Left Column followed by Right Column.
    Returns `(cleaned_text, is_two_column)`.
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


def _is_garbled_or_scanned(text: str) -> bool:
    """Detect if extracted text is empty/minimal (< 100 chars) or garbled legacy font encoding."""
    stripped = (text or "").strip()
    if len(stripped) < 100:
        return True
    replacement_chars = stripped.count("\ufffd") + stripped.count("□")
    if replacement_chars > max(5, len(stripped) * 0.08):
        return True
    return False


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
# Upgraded Local Regex Fallback for Hindi Books (Ghatna Chakra & Drishti NCERT)
# -----------------------------------------------------------------------------
def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    """
    Deterministic local Regex fallback supporting Ghatna Chakra, Drishti NCERT, and single-column PDFs:
      - Question headers: `^(?:Q\s*)?\d+[\.\)]\s+` (never splits on inline `(1) (2) (3)` statements)
      - Options: `\([a-eA-E]\)`
      - Hindi Answer keys: `(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E\*])`
        (supports `उत्तर-(c)`, `उत्तर- (c)`, `उत्तरः (c)`, `उत्तर-(c&d)`, `उत्तर-(*)`, `Ans. (a)`)
      - Explanations: everything after the answer line up to the next question.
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

        # Match `उत्तर-(c)`, `उत्तर- (c)`, `उत्तरः (c)`, `उत्तर-(c&d)`, `उत्तर-(*)`, `Ans. (a)`
        ans_match = re.search(
            r"(?im)(?:^|\n)\s*(?:उत्तर|Ans\.?)\s*[-–:ः]?\s*\(?([a-eA-E\*])(?:\s*[&,]\s*([a-eA-E]))?\)?\s*[:\-–]?\s*",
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
# Multimodal Gemini Extraction (`gemini-2.5-flash` -> `gemini-flash-latest`)
# -----------------------------------------------------------------------------
_GEMINI_SYSTEM_INSTRUCTION = (
    "You are an expert Indian competitive exam MCQ extractor (Ghatna Chakra Purvavlokan, Drishti NCERT, "
    "UPSC, BPSC, UPPSC, SSC, TGT/PGT). Extract EVERY numbered question (`1.`, `Q1.`, etc.) from the "
    "provided PDF pages or page images into strict JSON without skipping any question.\n"
    "STRICT EXTRACTION RULES:\n"
    "1. 2-Column Reading Order & Watermarks: Read 2-column pages in exact reading order: Left Column "
    "top-to-bottom first, then Right Column top-to-bottom. Completely ignore watermarks (`TG:`, "
    "`@PdfTaskari`, `@freepdfhall`, `@...`, `click here`, `PdfXpert`) and running headers.\n"
    "2. Multi-Statement Questions: Keep internal numbered statements like `(1) ... (2) ... (3) ... (4)` "
    "inside the single parent `question` text—NEVER split them into separate questions.\n"
    "3. Options & Multi-Letter / Star Answers: Support 4 or 5 options (`(a)`–`(e)`). Preserve exact "
    "Hindi (Devanagari) and English text. For multi-letter answers like `(c&d)` or `(a&b)`, set "
    "`correct_index` to the first valid option index (`c` -> 2, `a` -> 0) and write `(c & d)` at the "
    "top of `explanation`. For `(*)`, set `correct_index` to 0 and note `(*)` in `explanation`.\n"
    "4. Explanations: Extract the full explanation (`व्याख्या` or paragraph after `उत्तर-`). If an "
    "explanation states 'उपर्युक्त प्रश्न की व्याख्या देखें', copy the explanation from the immediately "
    "preceding question."
)


def _call_gemini_multimodal_sync(
    contents: List[Any],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Call active Gemini models (`gemini-2.5-flash` primary, `gemini-flash-latest` fallback,
    `gemini-2.5-flash-lite` backup) inside a `try/except` loop.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip() or (config.GEMINI_API_KEY or "")
    if not api_key:
        return [], "GEMINI_API_KEY is missing in environment"

    client = genai.Client(api_key=api_key)
    gen_config = types.GenerateContentConfig(
        system_instruction=_GEMINI_SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=ParsedMCQBatch,
        temperature=0.1,
    )

    last_err: Optional[str] = None
    for model_name in (PRIMARY_GEMINI_MODEL, FALLBACK_GEMINI_MODEL, TERTIARY_GEMINI_MODEL):
        try:
            response = client.models.generate_content(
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
            last_err = f"{type(exc).__name__}: {str(exc)[:140]}"
            logger.exception("Gemini extraction failed on %s:", model_name)

    return [], last_err


def _process_single_batch_sync(
    doc: fitz.Document,
    start_idx: int,
    end_idx: int,
    combined_batch_text: str,
    use_vision_png: bool,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Process a 3-page batch synchronously inside a worker thread:
      1. Passes the 3-page mini-PDF bytes directly via
         `types.Part.from_bytes(data=batch_bytes, mime_type="application/pdf")` along with
         column-sorted text (if available).
      2. If scanned/image-only or if mini-PDF extraction returned 0 items, renders each page at
         150 DPI PNG (`page.get_pixmap(dpi=150).tobytes("png")`) and sends directly to Gemini Vision.
    """
    page_label = f"{start_idx + 1}–{end_idx}"

    mini_doc = fitz.open()
    try:
        mini_doc.insert_pdf(doc, from_page=start_idx, to_page=end_idx - 1)
        batch_bytes = mini_doc.tobytes(garbage=3, deflate=True)
    finally:
        mini_doc.close()

    pdf_contents: List[Any] = [
        f"Extract all MCQs from PDF pages {page_label}:",
        types.Part.from_bytes(data=batch_bytes, mime_type="application/pdf"),
    ]
    if combined_batch_text and not _is_garbled_or_scanned(combined_batch_text):
        pdf_contents.append(f"Column-Sorted Reference Text:\n{combined_batch_text[:18000]}")

    mcqs, err_hint = _call_gemini_multimodal_sync(pdf_contents)
    del batch_bytes, pdf_contents

    if mcqs:
        return mcqs, None

    if use_vision_png or not mcqs:
        logger.info("Rendering 150-DPI PNG images for Vision OCR on pages %s", page_label)
        png_contents: List[Any] = [
            f"Read these scanned/book page images (pages {page_label}) and extract all MCQs:"
        ]
        for p_num in range(start_idx, end_idx):
            page = doc.load_page(p_num)
            try:
                pix = page.get_pixmap(dpi=150, alpha=False)
                png_bytes = pix.tobytes("png")
                del pix
                png_contents.append(types.Part.from_bytes(data=png_bytes, mime_type="image/png"))
            finally:
                page = None

        vision_mcqs, vision_err = _call_gemini_multimodal_sync(png_contents)
        del png_contents
        if vision_mcqs:
            return vision_mcqs, None
        if vision_err:
            err_hint = vision_err

    return [], err_hint


async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Master PDF MCQ parser supporting Scanned/Image PDFs, 2-Column Hindi Exam Books
    (Ghatna Chakra, Drishti NCERT), and Clean Single-Column PDFs.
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
            has_two_col = False
            for p_num in range(start_idx, end_idx):
                page = doc.load_page(p_num)
                try:
                    col_txt, is_2col = extract_column_aware_page_text(page)
                    if is_2col:
                        has_two_col = True
                    if col_txt:
                        batch_texts.append(col_txt)
                        all_column_texts.append(col_txt)
                finally:
                    page = None

            combined_batch_text = "\n\n".join(batch_texts)
            use_vision_png = _is_garbled_or_scanned(combined_batch_text) or has_two_col

            batch_mcqs, err_hint = await asyncio.to_thread(
                _process_single_batch_sync,
                doc,
                start_idx,
                end_idx,
                combined_batch_text,
                use_vision_png,
            )

            if err_hint:
                last_api_error = err_hint

            # Local Regex fallback when text layer exists and Gemini quota/error occurred
            if not batch_mcqs and combined_batch_text and not _is_garbled_or_scanned(combined_batch_text):
                logger.info("Running local Regex fallback parser on pages %s", page_label)
                batch_mcqs = parse_mcqs_with_regex(combined_batch_text)

            all_raw_items.extend(batch_mcqs)
            batch_texts.clear()
            gc.collect()
            await asyncio.sleep(0.2)

        # Full-document Regex safety pass if batched extraction yielded 0 items
        if not all_raw_items and all_column_texts:
            merged_full_text = "\n\n".join(all_column_texts)
            if not _is_garbled_or_scanned(merged_full_text):
                logger.info("Running full-document Regex fallback pass across %d pages", total_pages)
                all_raw_items = parse_mcqs_with_regex(merged_full_text)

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
