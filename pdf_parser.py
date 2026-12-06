# -*- coding: utf-8 -*-
"""
Crash-Proof Local 2-Column PyMuPDF (`fitz`) + Isolated Subprocess RapidOCR
+ Anchor-Based State-Machine MCQ Parser (`pdf_parser.py`).

Key Render Free Tier (512 MB RAM) Memory & Crash Protections:
  1. Direct PyMuPDF 2-column block extraction runs first (zero OCR overhead for clean Unicode PDFs).
  2. When legacy Hindi font glyphs (`¤`, `¢`, `½`, `Ð`, `ü`, `उ¤र`), scanned pages (`< 100` chars),
     or missing `उत्तर`/`Ans` tags are detected:
       - Runs RapidOCR inside an isolated child subprocess (`asyncio.create_subprocess_exec` with
         `sys.executable -m pdf_parser ...`) with a 90-second timeout per page/job.
       - If the child process hits an OOM kill (`returncode == -9` / `!= 0`) or times out, the main
         Telegram bot container NEVER crashes and immediately captures the exit code/stderr as `Error`.
       - Renders each page at `120 DPI` in **Grayscale** (`colorspace=fitz.csGRAY`), downscales any
         page wider than `1000 px` to `<= 1000 px`, crops Left Column (`0..w//2`) and Right Column
         (`w//2..w`), runs RapidOCR sequentially, deletes pixmaps/images, and calls `gc.collect()`.
       - Updates the Telegram status message live as each page completes (`⏳ पेज 1/2 पढ़ा जा रहा है...`).
  3. Always formats the exact diagnostic reason on 0 MCQs or failure:
     `(Reason: Pages={page_count} | ExtractedChars={char_count} | OCR_Text_Sample={sample_80_chars} | Error={exact_reason})`
"""

import asyncio
import gc
import io
import json
import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from telegram.error import BadRequest

logger = logging.getLogger("quiz_bot.pdf_parser")

PRIMARY_GEMINI_MODEL = "gemini-4-hydrogen"
FALLBACK_GEMINI_MODEL = "gemini-3.8-flash"

OCR_SUBPROCESS_TIMEOUT_SEC = 90
MAX_OCR_PAGE_WIDTH = 1000
OCR_RENDER_DPI = 120

# Corrupted legacy Hindi font glyph markers (KrutiDev / Chanakya mapped into Latin-1)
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


def _sanitize_sample(text: str, max_len: int = 80) -> str:
    """Produce a compact single-line 80-char sample safe for Telegram replies."""
    compact = re.sub(r"\s+", " ", (text or "")).strip()
    if not compact:
        return "EMPTY"
    return compact[:max_len]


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
    Check if direct PyMuPDF extracted text needs Local Offline RapidOCR:
      1. Empty / scanned image PDF (`len(text.strip()) < 100`)
      2. Contains corrupted legacy Hindi font glyphs (`¤`, `¢`, `½`, `Ð`, `ü`, `उ¤र`)
      3. Has zero matches for `उत्तर` or `Ans`
    """
    stripped = (text or "").strip()
    if len(stripped) < 100:
        return True, f"Scanned/image PDF ({len(stripped)} chars < 100)"

    found_markers = [ch for ch in CORRUPTED_GLYPH_MARKERS if ch in stripped]
    if found_markers:
        return True, f"Legacy font glyphs detected ({', '.join(found_markers)})"

    if not ANSWER_ANCHOR_RE.search(stripped):
        return True, "No 'उत्तर' or 'Ans' matches in direct text layer"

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
# Isolated Single-Page OCR Subprocess Worker (Crash-Proof Against Render 512MB OOM)
# -----------------------------------------------------------------------------
def _ocr_single_page_worker(pdf_path: str, page_index: int) -> Dict[str, Any]:
    """
    Executed inside an isolated child OS process via `python -m pdf_parser <pdf_path> <page_index>`:
      1. Renders `page_index` at `120 DPI` in **Grayscale** (`colorspace=fitz.csGRAY`).
      2. Downscales cleanly if width > `1000 px` so width <= `1000 px`.
      3. Crops Left Column (`0` to `w // 2`) and Right Column (`w // 2` to `w`).
      4. Runs `RapidOCR` sequentially on Left Column then Right Column, freeing memory after each.
      5. Prints a single JSON payload to stdout.
    """
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
    except Exception as imp_err:
        return {"ok": False, "text": "", "error": f"rapidocr-onnxruntime missing: {imp_err}"}

    try:
        import numpy as np  # type: ignore
    except Exception:
        np = None

    doc = None
    try:
        ocr_engine = RapidOCR()
        doc = fitz.open(pdf_path)
        if page_index < 0 or page_index >= len(doc):
            return {"ok": False, "text": "", "error": f"Invalid page_index={page_index}"}

        page = doc.load_page(page_index)
        try:
            # Render at 120 DPI in Grayscale to minimize RAM footprint
            pix = page.get_pixmap(dpi=OCR_RENDER_DPI, colorspace=fitz.csGRAY, alpha=False)
            w, h = pix.width, pix.height
            gray_img = Image.frombytes("L", (w, h), pix.samples)
            del pix
            gc.collect()
        finally:
            page = None

        doc.close()
        doc = None
        gc.collect()

        # Downscale cleanly if rendered width exceeds 1000 px
        if w > MAX_OCR_PAGE_WIDTH:
            scale = MAX_OCR_PAGE_WIDTH / float(w)
            new_w = MAX_OCR_PAGE_WIDTH
            new_h = max(1, int(round(h * scale)))
            resized = gray_img.resize((new_w, new_h), Image.Resampling.BILINEAR)
            gray_img.close()
            gray_img = resized
            w, h = new_w, new_h
            gc.collect()

        mid_x = w // 2
        col_texts: List[str] = []

        for crop_box in ((0, 0, mid_x, h), (mid_x, 0, w, h)):
            col_crop = gray_img.crop(crop_box)
            try:
                if np is not None:
                    img_input: Any = np.array(col_crop)
                else:
                    buf = io.BytesIO()
                    col_crop.save(buf, format="PNG")
                    img_input = buf.getvalue()

                result, _ = ocr_engine(img_input)
                del img_input
                if result:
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
                    col_texts.extend(t[2] for t in items)
            finally:
                col_crop.close()
                gc.collect()

        gray_img.close()
        gc.collect()

        cleaned = _filter_noise_lines("\n".join(col_texts))
        return {"ok": True, "text": cleaned, "error": ""}

    except Exception as exc:
        return {"ok": False, "text": "", "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        gc.collect()


async def _run_isolated_ocr_across_pages(
    pdf_path: str,
    page_count: int,
    progress_msg: Optional[Any] = None,
) -> Tuple[str, Optional[str]]:
    """
    Runs each page's OCR inside a separate subprocess with a 90-second timeout
    and live Telegram progress updates (`⏳ पेज 1/2 पढ़ा जा रहा है...`).
    If any page child process is killed by OOM (`returncode == -9`) or times out,
    the main Telegram bot survives intact and returns the exact exit code / stderr.
    """
    page_outputs: List[str] = []
    module_path = os.path.abspath(__file__)

    for p_idx in range(page_count):
        if progress_msg is not None:
            try:
                await progress_msg.edit_text(
                    f"⏳ पेज {p_idx + 1}/{page_count} पढ़ा जा रहा है... (Offline OCR)"
                )
            except BadRequest:
                pass

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            module_path,
            pdf_path,
            str(p_idx),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=OCR_SUBPROCESS_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return (
                "\n\n".join(page_outputs),
                f"OCR subprocess timed out after {OCR_SUBPROCESS_TIMEOUT_SEC}s on page {p_idx + 1}/{page_count}",
            )

        if proc.returncode != 0:
            stderr_tail = stderr_bytes.decode("utf-8", errors="replace").strip().splitlines()
            last_stderr = stderr_tail[-1][:140] if stderr_tail else "No stderr"
            oom_hint = " (OOM killed by container RAM limit)" if proc.returncode in (-9, 137) else ""
            return (
                "\n\n".join(page_outputs),
                f"OCR subprocess exited with code {proc.returncode}{oom_hint} on page {p_idx + 1}/{page_count}: {last_stderr}",
            )

        raw_stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
        try:
            # Parse the last JSON line from stdout
            json_line = raw_stdout.splitlines()[-1] if raw_stdout else "{}"
            payload = json.loads(json_line)
        except Exception as json_err:
            return (
                "\n\n".join(page_outputs),
                f"Invalid OCR worker JSON output on page {p_idx + 1}: {json_err}",
            )

        if not payload.get("ok"):
            return (
                "\n\n".join(page_outputs),
                payload.get("error") or f"OCR worker failed on page {p_idx + 1}",
            )

        page_txt = str(payload.get("text", "")).strip()
        if page_txt:
            page_outputs.append(page_txt)

    return "\n\n".join(page_outputs), None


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
    3. If so, runs crash-proof isolated subprocess RapidOCR (120 DPI Grayscale, <=1000px width,
       Left/Right column split) with live Telegram progress updates.
    4. Runs the State-Machine MCQ parser on the resulting clean Unicode text.
    5. Always returns the exact diagnostic string on failure or 0 MCQs:
       `(Reason: Pages={page_count} | ExtractedChars={char_count} | OCR_Text_Sample={sample_80_chars} | Error={exact_reason})`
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

    trigger_ocr, ocr_trigger_reason = _needs_ocr_fallback(full_column_sorted_text or raw_combined)

    if not trigger_ocr:
        direct_questions, parse_note = parse_mcqs_state_machine(full_column_sorted_text)
        if len(direct_questions) >= 1:
            logger.info(
                "✅ Direct 2-column parser extracted %d MCQs (%d chars across %d pages).",
                len(direct_questions),
                char_count,
                page_count,
            )
            return direct_questions, None
        ocr_trigger_reason = parse_note

    # Run crash-proof isolated OCR subprocess page-by-page
    logger.info("Launching isolated OCR subprocess (%s)...", ocr_trigger_reason)
    ocr_text, subproc_err = await _run_isolated_ocr_across_pages(
        pdf_path=pdf_path,
        page_count=page_count,
        progress_msg=progress_msg,
    )

    ocr_char_count = len(ocr_text.strip())
    sample_80 = _sanitize_sample(ocr_text or raw_combined, max_len=80)

    if subproc_err:
        diag_str = (
            f"(Reason: Pages={page_count} | ExtractedChars={ocr_char_count} | "
            f"OCR_Text_Sample={sample_80} | Error={ocr_trigger_reason} -> {subproc_err})"
        )
        logger.warning("PDF OCR subprocess failed: %s", diag_str)
        return [], diag_str

    ocr_questions, ocr_parse_note = parse_mcqs_state_machine(ocr_text)
    if len(ocr_questions) >= 1:
        logger.info(
            "✅ Isolated RapidOCR extracted %d MCQs (%d OCR chars across %d pages).",
            len(ocr_questions),
            ocr_char_count,
            page_count,
        )
        return ocr_questions, None

    diag_str = (
        f"(Reason: Pages={page_count} | ExtractedChars={ocr_char_count} | "
        f"OCR_Text_Sample={sample_80} | Error={ocr_parse_note})"
    )
    logger.warning("PDF parse yielded 0 MCQs after OCR: %s", diag_str)
    return [], diag_str


# -----------------------------------------------------------------------------
# Subprocess Entry Point (`python /path/to/pdf_parser.py <pdf_path> <page_index>`)
# -----------------------------------------------------------------------------
if __name__ == "__main__":
    if len(sys.argv) >= 3:
        target_pdf = sys.argv[1]
        target_page = int(sys.argv[2])
        res_payload = _ocr_single_page_worker(target_pdf, target_page)
        sys.stdout.write(json.dumps(res_payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
