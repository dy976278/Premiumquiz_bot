# -*- coding: utf-8 -*-
"""
2-Column PyMuPDF (`fitz`) + Anchor-Based State-Machine + Dynamic Groq Vision MCQ Parser (`pdf_parser.py`).

Execution Pipeline:
  1. Primary Local 2-Column Text Extraction (`fitz`) FIRST:
       - Whenever `fitz` extracts `>= 100` characters across the PDF, ALWAYS runs the local
         2-column spatial block sorter + State-Machine MCQ parser FIRST (so valid Unicode PDFs
         like `Biology_VOLUME_II_BOTANY` parse locally without calling any external API).
       - Never skips local parsing due to stray glyph symbols in valid Unicode text.
  2. Dynamic Groq Vision API Auto-Discovery (Only When Local MCQ Parsing Returns 0 Questions):
       - Queries `await client.models.list()` at runtime on `os.getenv("GROQ_API_KEY")` to discover
         active multimodal/vision models available on the API key—preferring
         `meta-llama/llama-4-scout-17b-16e-instruct` or `meta-llama/llama-4-maverick-17b-128e-instruct`
         if present, or any active model ID containing `llama-4` or `vision`.
       - Renders each page at `130 DPI` Grayscale JPEG (`quality=80`), sends to the discovered Groq
         vision model with `response_format={"type": "json_object"}`, extracts all numbered MCQs in
         strict 2-column reading order (ignoring `TG:` / `@...` watermarks), and calls `gc.collect()`
         after every page.
  3. Exact Diagnostic Reason on Failure:
       - Keeps user in `WAITING_PDF` state when 0 MCQs are extracted and reports the exact
         `Pages`, `ExtractedChars`, `SelectedVisionModel`, and `Error` details.
"""

import asyncio
import base64
import gc
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
from groq import AsyncGroq
from pydantic import BaseModel, Field, ValidationError
from telegram.error import BadRequest

logger = logging.getLogger("quiz_bot.pdf_parser")

# Exported constants for compatibility with quiz_creator.py imports
PRIMARY_GEMINI_MODEL = "gemini-4-hydrogen"
FALLBACK_GEMINI_MODEL = "gemini-3.8-flash"

VISION_RENDER_DPI = 130
VISION_JPEG_QUALITY = 80

# Preferred active vision models (checked dynamically against `client.models.list()`)
PREFERRED_GROQ_VISION_MODELS = (
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
)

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
# Primary Local Anchor-Based State-Machine MCQ Parser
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
        return [], f"Matched {len(anchor_indices)} answer tags but could not align 4 (a)-(d) options"
    return normalized, "OK"


def parse_mcqs_with_regex(full_text: str) -> List[Dict[str, Any]]:
    """Backward-compatible wrapper returning only the parsed MCQ list."""
    qs, _ = parse_mcqs_state_machine(full_text)
    return qs


# -----------------------------------------------------------------------------
# Dynamic Groq Vision Model Discovery & Extractor (Only When Local Returns 0 MCQs)
# -----------------------------------------------------------------------------
_GROQ_VISION_SYSTEM_PROMPT = (
    "You are an expert Indian competitive exam MCQ extractor (Ghatna Chakra Purvavlokan, Drishti NCERT, "
    "UPSC, BPSC, UPPSC, SSC, TGT/PGT). Extract EVERY numbered Hindi/English MCQ from the provided "
    "page image into a valid JSON object with a single top-level key `questions` containing a list of objects.\n"
    "Each object in `questions` MUST have:\n"
    '  - "question": string (full question text in exact Hindi/English)\n'
    '  - "options": array of 4 or 5 strings for options (a), (b), (c), (d), and optional (e)\n'
    '  - "correct_index": integer (0 for a, 1 for b, 2 for c, 3 for d, 4 for e)\n'
    '  - "explanation": string (full explanation / व्याख्या)\n'
    "STRICT EXTRACTION RULES:\n"
    "1. Exact 2-Column Reading Order: Read the entire Left Column top-to-bottom first, then the Right "
    "Column top-to-bottom. Ignore watermarks (`TG:`, `@...`, `click here`, `PdfXpert`, `G-11`, `B-13`).\n"
    "2. Multi-Statement Questions: Keep internal numbered statements like `(1) ... (2) ... (3) ... (4)` "
    "inside the parent `question` string—never split them into separate questions.\n"
    "3. Multi-Answer & Star Keys: For answers like `(c&d)` or `(a&b)`, set `correct_index` to the "
    "first valid option index (`c` -> 2, `a` -> 0) and write `(c & d)` at the start of `explanation`. "
    "For `(*)`, set `correct_index` to 0 and note `विवादित प्रश्न (*)` in `explanation`.\n"
    "4. Cross-Referenced Explanations: If an explanation says 'उपर्युक्त प्रश्न की व्याख्या देखें', copy "
    "the explanation from the immediately preceding question."
)


async def _discover_groq_vision_models(client: AsyncGroq) -> Tuple[List[str], Optional[str]]:
    """
    Query `client.models.list()` at runtime to discover active multimodal/vision models
    available on the user's Groq API key—never hardcoding retired models.
    Returns `(ordered_vision_model_ids, error_if_none)`.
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
        return [], "Groq models.list() returned 0 models for this API key"

    available_set = set(available_ids)
    selected: List[str] = []

    # 1. Prefer explicitly recommended Llama-4 multimodal models if active on key
    for pref in PREFERRED_GROQ_VISION_MODELS:
        if pref in available_set:
            selected.append(pref)

    # 2. Add any other active model containing `llama-4` or `vision` (excluding guard/whisper/tts models)
    for mid in available_ids:
        low = mid.lower()
        if mid in selected:
            continue
        if any(skip in low for skip in ("guard", "whisper", "tts", "embed")):
            continue
        if "llama-4" in low or "vision" in low:
            selected.append(mid)

    if not selected:
        sample_avail = ", ".join(available_ids[:6])
        return [], f"No vision/multimodal models enabled on Groq key (Available: {sample_avail})"

    return selected, None


async def _extract_pdf_via_groq_vision(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], str, Optional[str]]:
    """
    Dynamically discovers active Groq Vision model(s) via `client.models.list()`,
    renders each PDF page at `130 DPI` Grayscale JPEG (`quality=80`), extracts all numbered
    MCQs in strict 2-column reading order, and calls `gc.collect()` after every page.
    Returns `(questions, selected_model_label, error_or_none)`.
    """
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return [], "NONE", "GROQ_API_KEY is not set in environment variables"

    client = AsyncGroq(api_key=api_key)
    candidate_models, discover_err = await _discover_groq_vision_models(client)
    if not candidate_models:
        return [], "NONE", discover_err or "No active Groq vision model found"

    active_model_used = candidate_models[0]
    all_raw_items: List[Dict[str, Any]] = []
    last_err: Optional[str] = None

    doc = fitz.open(pdf_path)
    total_pages = len(doc)

    try:
        for p_idx in range(total_pages):
            if progress_msg is not None:
                try:
                    await progress_msg.edit_text(
                        f"🔍 Groq Vision ({active_model_used}): पेज {p_idx + 1}/{total_pages} पढ़ा जा रहा है...\n"
                        f"📊 अब तक निकाले गए प्रश्न: {len(all_raw_items)}"
                    )
                except BadRequest:
                    pass

            page = doc.load_page(p_idx)
            pix = None
            jpeg_bytes = None
            b64_str = None
            try:
                pix = page.get_pixmap(dpi=VISION_RENDER_DPI, colorspace=fitz.csGRAY, alpha=False)
                jpeg_bytes = pix.tobytes("jpeg", jpg_quality=VISION_JPEG_QUALITY)
                del pix
                pix = None

                b64_str = base64.b64encode(jpeg_bytes).decode("ascii")
                del jpeg_bytes
                jpeg_bytes = None

                data_url = f"data:image/jpeg;base64,{b64_str}"
                del b64_str
                b64_str = None

                page_extracted = False
                for model_name in candidate_models:
                    try:
                        completion = await client.chat.completions.create(
                            model=model_name,
                            messages=[
                                {"role": "system", "content": _GROQ_VISION_SYSTEM_PROMPT},
                                {
                                    "role": "user",
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": (
                                                f"Extract all numbered Hindi/English MCQs from page {p_idx + 1} "
                                                "in strict 2-column reading order (left column top-to-bottom, "
                                                "then right column top-to-bottom) as JSON."
                                            ),
                                        },
                                        {
                                            "type": "image_url",
                                            "image_url": {"url": data_url},
                                        },
                                    ],
                                },
                            ],
                            response_format={"type": "json_object"},
                            temperature=0.1,
                            max_tokens=4096,
                        )

                        active_model_used = model_name
                        content_str = (completion.choices[0].message.content or "").strip()
                        if not content_str:
                            last_err = f"{model_name} returned empty content on page {p_idx + 1}"
                            continue

                        parsed_obj = json.loads(content_str)
                        if isinstance(parsed_obj, dict):
                            items = parsed_obj.get("questions", [])
                        elif isinstance(parsed_obj, list):
                            items = parsed_obj
                        else:
                            items = []

                        if items:
                            all_raw_items.extend(items)
                            page_extracted = True
                            break
                        last_err = f"{model_name} returned 0 items on page {p_idx + 1}"
                    except Exception as model_exc:
                        active_model_used = model_name
                        last_err = f"{model_name} {type(model_exc).__name__}: {str(model_exc)[:120]}"
                        logger.warning("Groq Vision error on %s (page %d): %s", model_name, p_idx + 1, last_err)
                        await asyncio.sleep(0.4)

                del data_url
                if not page_extracted and last_err:
                    logger.info("Page %d yielded no items via Groq Vision (%s)", p_idx + 1, last_err)

            finally:
                if pix is not None:
                    del pix
                if jpeg_bytes is not None:
                    del jpeg_bytes
                if b64_str is not None:
                    del b64_str
                page = None
                gc.collect()

            await asyncio.sleep(0.2)

    except Exception as outer_exc:
        last_err = f"{type(outer_exc).__name__}: {str(outer_exc)[:140]}"
        logger.exception("Groq Vision pipeline error:")
    finally:
        doc.close()
        gc.collect()

    normalized = normalize_mcq_dicts(all_raw_items)
    if not normalized:
        return [], active_model_used, last_err or "Groq Vision returned 0 valid MCQs"
    return normalized, active_model_used, None


# -----------------------------------------------------------------------------
# Master Entry Point Called by `quiz_creator.py`
# -----------------------------------------------------------------------------
async def parse_pdf_file(
    pdf_path: str,
    progress_msg: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    1. Extracts 2-column text per page via `fitz`.
    2. Whenever `char_count >= 100`, ALWAYS runs the local 2-column State-Machine MCQ parser FIRST
       (never skipping local parsing due to stray glyph symbols in valid Unicode PDFs).
    3. Only triggers Dynamic Groq Vision fallback if `char_count < 100` OR if local MCQ parsing
       returns `0` questions (genuinely scanned image PDF or broken legacy Hindi font).
    4. On failure or 0 MCQs, returns the exact diagnostic string including the selected Groq model ID:
       `(Reason: Pages={page_count} | ExtractedChars={char_count} | SelectedVisionModel={selected_model} | Error={exact_reason})`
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
    full_column_sorted_text = "\n\n".join(page_texts)

    # Step 1: Whenever fitz extracts >= 100 chars, ALWAYS run local 2-column parser FIRST
    local_note = f"Scanned/image PDF ({char_count} chars < 100)"
    if char_count >= 100:
        direct_questions, parse_note = parse_mcqs_state_machine(full_column_sorted_text)
        if len(direct_questions) >= 1:
            logger.info(
                "✅ Local 2-column parser extracted %d MCQs (%d chars across %d pages) with zero API calls.",
                len(direct_questions),
                char_count,
                page_count,
            )
            return direct_questions, None
        local_note = parse_note

    # Step 2: Local parser returned 0 questions -> trigger Dynamic Groq Vision API fallback
    logger.info("Local parser returned 0 MCQs (%s); querying Groq Vision models...", local_note)
    vision_questions, selected_model, groq_err = await _extract_pdf_via_groq_vision(
        pdf_path=pdf_path,
        progress_msg=progress_msg,
    )
    if len(vision_questions) >= 1:
        logger.info(
            "✅ Groq Vision (%s) extracted %d MCQs across %d pages.",
            selected_model,
            len(vision_questions),
            page_count,
        )
        return vision_questions, None

    exact_reason = f"{local_note} -> {groq_err}" if groq_err else local_note
    diag_str = (
        f"(Reason: Pages={page_count} | ExtractedChars={char_count} | "
        f"SelectedVisionModel={selected_model} | Error={exact_reason})"
    )
    logger.warning("PDF parse yielded 0 MCQs: %s", diag_str)
    return [], diag_str
