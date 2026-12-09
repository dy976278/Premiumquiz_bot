"""
file_parser.py
Universal, memory-safe MCQ document & media parser for:
  1. Raw bulk copy-pasted text (100+ questions at once)
  2. CSV & Excel (.xlsx / .xls) spreadsheets
  3. Text PDFs (automatic 1-column & 2-column book reading-order sorting via PyMuPDF)
  4. Scanned PDFs & Photos/Screenshots (150 DPI render -> Gemini Vision -> OCR_API_KEY -> Tesseract)
  5. Direct Telegram files (<= 20 MB) & Google Drive links (> 20 MB) with batched processing
     and strict immediate cleanup of temporary files.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import fitz  # PyMuPDF
import gdown
import httpx
import pandas as pd
import pytesseract
from PIL import Image

from ai_engine import (
    ANSWER_LETTER_MAP,
    ai_engine,
    normalize_extracted_questions,
    to_db_questions,
)
from config import MAX_TELEGRAM_FILE_BYTES, MAX_TELEGRAM_FILE_MB, settings

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str], Awaitable[None]]

SUPPORTED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SUPPORTED_EXCEL_EXTS = {".xlsx", ".xls", ".xlsm"}
SUPPORTED_CSV_EXTS = {".csv", ".tsv"}
SUPPORTED_TEXT_EXTS = {".txt", ".md"}

# Maximum download cap for Google Drive files on free-tier disk (150 MB safety valve)
MAX_GDRIVE_FILE_BYTES = 150 * 1024 * 1024
SCAN_DPI = 150
MIN_PAGE_TEXT_CHARS = 65
PDF_PAGE_BATCH_SIZE = 12

OCR_SPACE_ENDPOINT = os.getenv("OCR_API_URL", "[https://api.ocr.space/parse/image](https://api.ocr.space/parse/image)").strip()

GDRIVE_URL_PATTERNS = (
    re.compile(r"drive\.google\.com/file/d/([a-zA-Z0-9_-]{10,})"),
    re.compile(r"drive\.google\.com/open\?.*?id=([a-zA-Z0-9_-]{10,})"),
    re.compile(r"drive\.google\.com/uc\?.*?id=([a-zA-Z0-9_-]{10,})"),
    re.compile(r"drive\.usercontent\.google\.com/download\?.*?id=([a-zA-Z0-9_-]{10,})"),
    re.compile(r"docs\.google\.com/(?:document|spreadsheets|presentation)/d/([a-zA-Z0-9_-]{10,})"),
)


class FileTooLargeError(ValueError):
    """Raised when a direct Telegram upload exceeds MAX_TELEGRAM_FILE_MB (20 MB)."""


class FileParseError(RuntimeError):
    """Raised when a file or URL cannot be downloaded or parsed."""


@dataclass(slots=True)
class ParseResult:
    """Unified output returned by every parser entrypoint."""

    questions: list[dict[str, Any]]
    source_type: str
    pages_processed: int = 0
    ocr_pages_count: int = 0
    raw_text_length: int = 0
    ai_provider_used: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_db_questions(self, *, subject: str = "", topic: str = "") -> list[dict[str, Any]]:
        return to_db_questions(self.questions, subject=subject, topic=topic)


# =============================================================================
# 1. GOOGLE DRIVE & TELEGRAM FILE SIZE UTILITIES
# =============================================================================

def validate_telegram_file_size(file_size_bytes: int | None) -> None:
    """Enforce strict 20 MB limit for direct Telegram uploads."""
    if file_size_bytes is not None and file_size_bytes > MAX_TELEGRAM_FILE_BYTES:
        mb = file_size_bytes / (1024 * 1024)
        raise FileTooLargeError(
            f"File is {mb:.1f} MB, which exceeds Telegram's direct upload limit of {MAX_TELEGRAM_FILE_MB} MB. "
            "Please upload it to Google Drive (Anyone with link -> Viewer) and send the Google Drive link instead."
        )


def extract_gdrive_file_id(url: str) -> str | None:
    """Extract Google Drive file ID from any standard share or direct download URL."""
    if not url:
        return None
    for pattern in GDRIVE_URL_PATTERNS:
        m = pattern.search(url.strip())
        if m:
            return m.group(1)
    return None


def is_gdrive_url(url: str) -> bool:
    return extract_gdrive_file_id(url) is not None


def _detect_file_extension_from_magic(file_path: Path) -> str:
    """Detect file extension from magic bytes when Drive downloads omit an extension."""
    try:
        with file_path.open("rb") as f:
            head = f.read(16)
    except OSError:
        return ".bin"

    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"RIFF") and head == b"WEBP":
        return ".webp"
    if head.startswith(b"PK\x03\x04"):
        return ".xlsx"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return ".xls"
    return ".txt"


async def download_gdrive_file(
    url: str,
    dest_dir: Path,
    progress_cb: ProgressCallback | None = None,
) -> Path:
    """
    Download a public Google Drive file safely into `dest_dir`.
    Uses gdown in a worker thread first (handles virus-scan confirmation cookies cleanly),
    with a chunked httpx streaming fallback.
    """
    file_id = extract_gdrive_file_id(url)
    if not file_id:
        raise FileParseError("Invalid Google Drive link. Please share a valid public Google Drive file URL.")

    if progress_cb:
        await progress_cb("Downloading file from Google Drive...")

    dest_dir.mkdir(parents=True, exist_ok=True)
    direct_url = f"[https://drive.google.com/uc?id=](https://drive.google.com/uc?id=){file_id}"

    # Attempt 1: gdown in background thread
    def _run_gdown() -> str | None:
        out_prefix = str(dest_dir / "")
        return gdown.download(id=file_id, output=out_prefix, quiet=True, fuzzy=True)

    downloaded_path: Path | None = None
    try:
        result_path = await asyncio.to_thread(_run_gdown)
        if result_path and Path(result_path).is_file() and Path(result_path).stat().st_size > 0:
            downloaded_path = Path(result_path)
    except Exception as exc:
        logger.warning("gdown download failed for %s, switching to httpx chunked stream: %s", file_id, exc)

    # Attempt 2: chunked httpx streaming fallback
    if downloaded_path is None:
        fallback_target = dest_dir / f"gdrive_{file_id}"
        total_bytes = 0
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=20.0),
        ) as client:
            async with client.stream("GET", direct_url) as resp:
                if resp.status_code >= 400:
                    raise FileParseError(
                        f"Google Drive download failed (HTTP {resp.status_code}). "
                        "Make sure link sharing is set to 'Anyone with the link'."
                    )
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/html" in ctype:
                    raise FileParseError(
                        "Google Drive returned an HTML page instead of the file. "
                        "Ensure the file is publicly shared ('Anyone with the link -> Viewer')."
                    )

                # Extract filename from Content-Disposition if available
                cd = resp.headers.get("content-disposition", "")
                fn_match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd)
                if fn_match:
                    safe_name = Path(fn_match.group(1)).name
                    fallback_target = dest_dir / safe_name

                with fallback_target.open("wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                        total_bytes += len(chunk)
                        if total_bytes > MAX_GDRIVE_FILE_BYTES:
                            raise FileParseError(
                                f"Google Drive file exceeds safe processing limit ({MAX_GDRIVE_FILE_BYTES // (1024 * 1024)} MB)."
                            )
                        f.write(chunk)

        if not fallback_target.is_file() or fallback_target.stat().st_size == 0:
            raise FileParseError("Downloaded Google Drive file is empty.")
        downloaded_path = fallback_target

    # Enforce safety disk size limit
    if downloaded_path.stat().st_size > MAX_GDRIVE_FILE_BYTES:
        downloaded_path.unlink(missing_ok=True)
        raise FileParseError(
            f"Google Drive file is larger than the {MAX_GDRIVE_FILE_BYTES // (1024 * 1024)} MB limit."
        )

    # Ensure file has a valid extension using magic bytes if absent
    if not downloaded_path.suffix:
        ext = _detect_file_extension_from_magic(downloaded_path)
        renamed = downloaded_path.with_suffix(ext)
        downloaded_path.rename(renamed)
        downloaded_path = renamed

    return downloaded_path


# =============================================================================
# 2. DETERMINISTIC BULK TEXT PARSER (100+ COPY-PASTED MCQs)
# =============================================================================

_Q_START_RE = re.compile(
    r"(?m)^(?:\s*(?:Q(?:uestion)?\.?\s*\d+|प्रश्न\s*(?:सं\.|संख्या)?\s*\d+|\d{1,4}\s*[\.\)\:\-])\s+)"
)
_OPT_LINE_RE = re.compile(
    r"(?m)^\s*(?:\(?([A-Ea-eक-ङ])\)?[\.\)\:\-]|\(([A-Ea-eक-ङ])\))\s+(.+)$"
)
_INLINE_OPTS_RE = re.compile(
    r"(?:^|\s)(?:\(?([A-Da-d])\)[\.\:\-]?|([A-Da-d])[\.\)])\s+"
)
_ANS_LINE_RE = re.compile(
    r"(?im)^\s*(?:ans(?:wer)?|correct(?:\s+answer)?|key|उत्तर|सही\s*उत्तर)\s*[\:\-\.=]?\s*(.+)$"
)
_EXP_LINE_RE = re.compile(
    r"(?im)^\s*(?:exp(?:lanation)?|sol(?:ution)?|note|व्याख्या|स्पष्टीकरण|हल)\s*[\:\-\.=]?\s*(.+)$"
)


def parse_bulk_text_deterministic(raw_text: str) -> list[dict[str, Any]]:
    """
    Fast, zero-API-cost deterministic parser for cleanly formatted bulk copy-pasted
    MCQs (supports 100-500+ questions instantaneously).
    Returns items in strict schema: [{"q", "options", "ans", "exp"}].
    """
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []

    starts = [m.start() for m in _Q_START_RE.finditer(text)]
    if not starts:
        return []

    blocks: list[str] = []
    for i, start_pos in enumerate(starts):
        end_pos = starts[i + 1] if i + 1 < len(starts) else len(text)
        block = text[start_pos:end_pos].strip()
        if block:
            blocks.append(block)

    parsed: list[dict[str, Any]] = []
    for block in blocks:
        # Remove leading question number marker
        body = _Q_START_RE.sub("", block, count=1).strip()
        if not body:
            continue

        # Extract Explanation block if present
        exp_text = ""
        exp_match = _EXP_LINE_RE.search(body)
        if exp_match:
            exp_text = body[exp_match.start() :].strip()
            exp_text = _EXP_LINE_RE.sub(r"\1", exp_text, count=1).strip()
            exp_text = re.sub(r"\s+", " ", exp_text)
            body = body[: exp_match.start()].strip()

        # Extract Answer line if present
        ans_raw: str | None = None
        ans_match = _ANS_LINE_RE.search(body)
        if ans_match:
            ans_raw = ans_match.group(1).strip()
            body = (body[: ans_match.start()] + "\n" + body[ans_match.end() :]).strip()

        # Extract line-based options
        opt_matches = list(_OPT_LINE_RE.finditer(body))
        q_text = ""
        options: list[str] = []

        if len(opt_matches) >= 2:
            q_text = body[: opt_matches[0].start()].strip()
            for idx, m in enumerate(opt_matches):
                seg_start = m.start(3)
                seg_end = opt_matches[idx + 1].start() if idx + 1 < len(opt_matches) else len(body)
                opt_val = re.sub(r"\s+", " ", body[seg_start:seg_end].strip())
                if opt_val:
                    options.append(opt_val)
        else:
            # Handle single-line inline options: "(A) X  (B) Y  (C) Z  (D) W"
            inline_matches = list(_INLINE_OPTS_RE.finditer(body))
            if len(inline_matches) >= 4:
                q_text = body[: inline_matches[0].start()].strip()
                for idx, m in enumerate(inline_matches):
                    seg_start = m.end()
                    seg_end = inline_matches[idx + 1].start() if idx + 1 < len(inline_matches) else len(body)
                    opt_val = re.sub(r"\s+", " ", body[seg_start:seg_end].strip())
                    if opt_val:
                        options.append(opt_val)

        if not q_text or len(options) < 2:
            continue

        # Require an explicit answer in deterministic mode; if missing, skip so AI handles it accurately
        if ans_raw is None:
            continue

        ans_token = re.sub(r"[^a-eA-E0-9क-ङ]", "", ans_raw.split()[0] if ans_raw.split() else "").lower()
        ans_idx: int | None = None
        if ans_token in ANSWER_LETTER_MAP:
            ans_idx = ANSWER_LETTER_MAP[ans_token]
        elif ans_token.isdigit():
            n = int(ans_token)
            if 1 <= n <= len(options):
                ans_idx = n - 1
            elif 0 <= n < len(options):
                ans_idx = n
        else:
            for oi, opt in enumerate(options):
                if opt.lower() == ans_raw.lower():
                    ans_idx = oi
                    break

        if ans_idx is None or not (0 <= ans_idx < len(options)):
            continue

        parsed.append(
            {
                "q": q_text,
                "options": options[:10],
                "ans": ans_idx,
                "exp": exp_text,
            }
        )

    return normalize_extracted_questions(parsed)


async def parse_raw_text(
    raw_text: str,
    *,
    use_ai: str = "auto",
    language_hint: str = "preserve_original",
    generate_missing_exp: bool = True,
    progress_cb: ProgressCallback | None = None,
) -> ParseResult:
    """
    Parse 100+ bulk copy-pasted questions.
    `use_ai`:
      - "auto"   : Fast deterministic parser first; falls back to AI if complex/incomplete
      - "always" : Always route through AI chunked extractor
      - "never"  : Deterministic regex parser only
    """
    cleaned = (raw_text or "").strip()
    if not cleaned:
        raise FileParseError("Input text is empty.")

    warnings: list[str] = []
    mode = (use_ai or "auto").lower()

    if mode in {"auto", "never"}:
        det_questions = parse_bulk_text_deterministic(cleaned)
        estimated_q_markers = len(_Q_START_RE.findall(cleaned))

        # Accept deterministic output if it captured >= 80% of visible numbered questions
        if det_questions and (
            mode == "never"
            or estimated_q_markers == 0
            or (len(det_questions) / max(1, estimated_q_markers)) >= 0.80
        ):
            if generate_missing_exp and (settings.GEMINI_API_KEY or settings.GROQ_API_KEY):
                det_questions = await ai_engine.enrich_missing_explanations(
                    det_questions, language_hint=language_hint
                )
            return ParseResult(
                questions=det_questions,
                source_type="bulk_text_deterministic",
                raw_text_length=len(cleaned),
                ai_provider_used=ai_engine.last_provider_used if generate_missing_exp else "deterministic",
                warnings=warnings,
            )

        if mode == "never":
            raise FileParseError(
                "Could not parse questions in strict deterministic mode. "
                "Ensure each question has numbered text, options (A-D), and an 'Ans:' line."
            )

    if progress_cb:
        await progress_cb("Extracting questions with AI engine...")

    ai_questions = await ai_engine.extract_questions_from_text(
        cleaned,
        language_hint=language_hint,
        generate_missing_exp=generate_missing_exp,
        progress_cb=progress_cb,
    )
    if not ai_questions:
        raise FileParseError("No valid multiple-choice questions could be extracted from the text.")

    return ParseResult(
        questions=ai_questions,
        source_type="bulk_text_ai",
        raw_text_length=len(cleaned),
        ai_provider_used=ai_engine.last_provider_used,
        warnings=warnings,
    )


# =============================================================================
# 3. CSV & EXCEL (.XLSX / .XLS) PARSER
# =============================================================================

def _find_column(columns_map: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for cand in candidates:
        if cand in columns_map:
            return columns_map[cand]
    for norm_col, orig_col in columns_map.items():
        for cand in candidates:
            if cand in norm_col:
                return orig_col
    return None


def _read_tabular_sync(file_path: Path) -> list[dict[str, Any]]:
    """Synchronously read CSV or Excel into normalized strict-schema questions."""
    ext = file_path.suffix.lower()
    if ext in SUPPORTED_CSV_EXTS:
        sep = "\t" if ext == ".tsv" else ","
        df: pd.DataFrame | None = None
        for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                df = pd.read_csv(file_path, sep=sep, encoding=encoding, dtype=str, keep_default_na=False)
                break
            except UnicodeDecodeError:
                continue
        if df is None:
            raise FileParseError("Unable to decode CSV file encoding.")
    else:
        df = pd.read_excel(file_path, engine="openpyxl" if ext != ".xls" else None, dtype=str)
        df = df.fillna("")

    if df.empty:
        return []

    # Normalize column headers for flexible matching (English & Hindi)
    col_map: dict[str, str] = {
        re.sub(r"[^a-z0-9\u0900-\u097f]+", "_", str(c).strip().lower()).strip("_"): str(c)
        for c in df.columns
    }

    q_col = _find_column(col_map, ("q", "question", "question_text", "questions", "stem", "प्रश्न", "सवाल"))
    ans_col = _find_column(
        col_map,
        ("ans", "answer", "correct", "correct_answer", "correct_index", "correct_option", "key", "उत्तर"),
    )
    exp_col = _find_column(col_map, ("exp", "explanation", "solution", "reason", "note", "व्याख्या", "स्पष्टीकरण"))

    opt_cols: list[str] = []
    option_candidates = (
        ("option_a", "opt_a", "a", "option_1", "opt_1", "option1", "choice_1", "choice_a", "विकल्प_1", "विकल्प_a"),
        ("option_b", "opt_b", "b", "option_2", "opt_2", "option2", "choice_2", "choice_b", "विकल्प_2", "विकल्प_b"),
        ("option_c", "opt_c", "c", "option_3", "opt_3", "option3", "choice_3", "choice_c", "विकल्प_3", "विकल्प_c"),
        ("option_d", "opt_d", "d", "option_4", "opt_4", "option4", "choice_4", "choice_d", "विकल्प_4", "विकल्प_d"),
        ("option_e", "opt_e", "e", "option_5", "opt_5", "option5", "choice_5", "choice_e", "विकल्प_5", "विकल्प_e"),
    )
    for cand_group in option_candidates:
        found = _find_column(col_map, cand_group)
        if found and found not in opt_cols and found != q_col and found != ans_col and found != exp_col:
            opt_cols.append(found)

    combined_opts_col = _find_column(col_map, ("options", "choices", "विकल्प")) if len(opt_cols) < 2 else None

    # Positional fallback if header names are non-standard (col 0=Q, cols 1..4=Opts, col 5=Ans, col 6=Exp)
    if not q_col and len(df.columns) >= 5:
        q_col = str(df.columns[0])
        opt_cols = [str(c) for c in df.columns[1:5]]
        ans_col = str(df.columns[5]) if len(df.columns) > 5 else None
        exp_col = str(df.columns[6]) if len(df.columns) > 6 else None

    if not q_col:
        raise FileParseError("Could not detect a 'Question' column in the spreadsheet.")

    raw_items: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        q_val = str(row.get(q_col, "")).strip()
        if not q_val:
            continue

        opts: list[str] = []
        if opt_cols:
            for oc in opt_cols:
                val = str(row.get(oc, "")).strip()
                if val:
                    opts.append(val)
        elif combined_opts_col:
            blob = str(row.get(combined_opts_col, "")).strip()
            if "|" in blob:
                opts = [p.strip() for p in blob.split("|") if p.strip()]
            elif ";" in blob:
                opts = [p.strip() for p in blob.split(";") if p.strip()]
            elif "\n" in blob:
                opts = [p.strip() for p in blob.split("\n") if p.strip()]

        if len(opts) < 2:
            continue

        raw_ans = str(row.get(ans_col, "0")).strip() if ans_col else "0"
        raw_exp = str(row.get(exp_col, "")).strip() if exp_col else ""

        raw_items.append(
            {
                "q": q_val,
                "options": opts,
                "ans": raw_ans,
                "exp": raw_exp,
            }
        )

    return normalize_extracted_questions(raw_items)


async def parse_tabular_file(
    file_path: Path,
    *,
    generate_missing_exp: bool = True,
    language_hint: str = "preserve_original",
    progress_cb: ProgressCallback | None = None,
) -> ParseResult:
    """Async parser for CSV and Excel (.xlsx / .xls) quiz files."""
    if progress_cb:
        await progress_cb(f"Reading spreadsheet '{file_path.name}'...")

    questions = await asyncio.to_thread(_read_tabular_sync, file_path)
    if not questions:
        raise FileParseError(
            "No valid questions found in spreadsheet. Expected columns: Question, Option A-D, Answer, Explanation."
        )

    if generate_missing_exp and (settings.GEMINI_API_KEY or settings.GROQ_API_KEY):
        if progress_cb:
            await progress_cb("Enriching missing explanations...")
        questions = await ai_engine.enrich_missing_explanations(questions, language_hint=language_hint)

    return ParseResult(
        questions=questions,
        source_type="spreadsheet",
        pages_processed=1,
        ai_provider_used=ai_engine.last_provider_used if generate_missing_exp else "pandas",
    )


# =============================================================================
# 4. PDF COLUMN-AWARE EXTRACTOR & SCANNED OCR PIPELINE (150 DPI)
# =============================================================================

def _extract_page_text_column_aware(page: fitz.Page) -> str:
    """
    Extract text from a PyMuPDF page while accurately preserving human reading order
    for BOTH 1-column and 2-column Indian exam books (Lucent, Ghatna Chakra, NCERT, etc.).
    """
    raw_blocks = page.get_text("blocks")
    if not raw_blocks:
        return ""

    page_w = float(page.rect.width) or 595.0
    page_h = float(page.rect.height) or 842.0
    mid_x = page_w / 2.0
    gutter_margin = page_w * 0.04

    # Filter to valid text blocks (block_type == 0)
    text_blocks: list[tuple[float, float, float, float, str]] = []
    for blk in raw_blocks:
        if len(blk) < 7 or blk[6] != 0:
            continue
        x0, y0, x1, y1, txt = float(blk[0]), float(blk[1]), float(blk[2]), float(blk[3]), str(blk[4]).strip()
        if not txt:
            continue
        # Skip tiny standalone page numbers at extreme top/bottom margins
        if (y1 < page_h * 0.05 or y0 > page_h * 0.95) and re.fullmatch(r"[\-\s\d/]+", txt):
            continue
        text_blocks.append((x0, y0, x1, y1, txt))

    if not text_blocks:
        return ""

    left_blocks: list[tuple[float, float, float, float, str]] = []
    right_blocks: list[tuple[float, float, float, float, str]] = []
    full_blocks: list[tuple[float, float, float, float, str]] = []

    for blk in text_blocks:
        x0, y0, x1, y1, txt = blk
        if x1 <= mid_x + gutter_margin:
            left_blocks.append(blk)
        elif x0 >= mid_x - gutter_margin:
            right_blocks.append(blk)
        else:
            full_blocks.append(blk)

    # Detect 2-column layout: meaningful blocks on BOTH sides and fewer full-width crossing blocks
    is_two_column = (
        len(left_blocks) >= 2
        and len(right_blocks) >= 2
        and (len(left_blocks) + len(right_blocks)) >= max(4, len(full_blocks) * 2)
    )

    if not is_two_column:
        ordered = sorted(text_blocks, key=lambda b: (round(b[1], 1), round(b[0], 1)))
        return "\n".join(b[4] for b in ordered).strip()

    # 2-column ordering:
    # Top full-width headers -> Left Column (top-to-bottom) -> Right Column (top-to-bottom) -> Bottom full-width footers
    col_top_y = min(min(b[1] for b in left_blocks), min(b[1] for b in right_blocks))
    col_bottom_y = max(max(b[3] for b in left_blocks), max(b[3] for b in right_blocks))

    top_headers = sorted([b for b in full_blocks if b[3] <= col_top_y + 15], key=lambda b: (b[1], b[0]))
    bottom_footers = sorted([b for b in full_blocks if b[1] >= col_bottom_y - 15], key=lambda b: (b[1], b[0]))
    mid_spanning = sorted(
        [b for b in full_blocks if b not in top_headers and b not in bottom_footers],
        key=lambda b: (b[1], b[0]),
    )

    left_sorted = sorted(left_blocks, key=lambda b: (round(b[1], 1), round(b[0], 1)))
    right_sorted = sorted(right_blocks, key=lambda b: (round(b[1], 1), round(b[0], 1)))

    # If mid-spanning headers divide sections, place them above; otherwise strictly Left then Right
    ordered_final = top_headers + mid_spanning + left_sorted + right_sorted + bottom_footers
    return "\n".join(b[4] for b in ordered_final).strip()


def _render_pdf_page_to_png_bytes(page: fitz.Page, dpi: int = SCAN_DPI) -> bytes:
    """Render a PyMuPDF page at exact 150 DPI into PNG bytes."""
    scale = dpi / 72.0
    matrix = fitz.Matrix(scale, scale)
    pix = page.get_pixmap(matrix=matrix, alpha=False)
    return pix.tobytes("png")


def _text_needs_ocr(extracted_text: str) -> bool:
    """Detect scanned pages or broken non-Unicode font extraction."""
    stripped = re.sub(r"\s+", "", extracted_text or "")
    if len(stripped) < MIN_PAGE_TEXT_CHARS:
        return True
    # Detect high ratio of Unicode replacement / private-use garbled glyphs
    bad_chars = sum(1 for ch in stripped if ch == "\ufffd" or 0xE000 <= ord(ch) <= 0xF8FF)
    if (bad_chars / max(1, len(stripped))) > 0.12:
        return True
    return False


async def _ocr_via_api_key(image_bytes: bytes, filename: str = "page.png") -> str:
    """
    Fallback cloud OCR using configured `OCR_API_KEY` (OCR.space compatible endpoint).
    Auto-compresses oversized images under 950 KB to satisfy free-tier OCR API limits.
    """
    if not settings.OCR_API_KEY:
        return ""

    payload_bytes = image_bytes
    upload_name = filename
    mime = "image/png"

    # Compress to JPEG if > 950 KB so OCR.space free tier (1 MB limit) never rejects the page
    if len(payload_bytes) > 950 * 1024:
        def _compress_jpeg(raw: bytes) -> bytes:
            with Image.open(io.BytesIO(raw)) as img:
                rgb = img.convert("RGB")
                out = io.BytesIO()
                rgb.save(out, format="JPEG", quality=82, optimize=True)
                return out.getvalue()

        payload_bytes = await asyncio.to_thread(_compress_jpeg, payload_bytes)
        upload_name = "page.jpg"
        mime = "image/jpeg"

    async with httpx.AsyncClient(timeout=settings.HTTP_TIMEOUT_SEC) as client:
        # Engine 2 supports multilingual scripts well; fallback to Engine 1 if needed
        for engine in ("2", "1"):
            try:
                resp = await client.post(
                    OCR_SPACE_ENDPOINT,
                    headers={"apikey": settings.OCR_API_KEY},
                    data={
                        "OCREngine": engine,
                        "isTable": "true",
                        "scale": "true",
                        "detectOrientation": "true",
                    },
                    files={"file": (upload_name, payload_bytes, mime)},
                )
                resp.raise_for_status()
                body = resp.json()
                if body.get("IsErroredOnProcessing"):
                    logger.warning("OCR_API_KEY engine %s error: %s", engine, body.get("ErrorMessage"))
                    continue
                parsed_results = body.get("ParsedResults") or []
                text = "\n".join(str(r.get("ParsedText", "")).strip() for r in parsed_results).strip()
                if text:
                    return text
            except Exception as exc:
                logger.warning("OCR_API_KEY request failed (engine %s): %s", engine, exc)
                continue

    return ""


def _ocr_via_local_tesseract(image_bytes: bytes) -> str:
    """Final offline safety-net OCR using Tesseract (eng+hin) baked into our Dockerfile."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            rgb = img.convert("RGB")
            return pytesseract.image_to_string(rgb, lang="eng+hin", config="--psm 6").strip()
    except Exception as exc:
        logger.warning("Local Tesseract OCR failed: %s", exc)
        return ""


async def ocr_image_bytes_with_fallback(
    image_bytes: bytes,
    *,
    mime_type: str = "image/png",
    filename: str = "page.png",
) -> tuple[str, str]:
    """
    Three-tier Vision/OCR pipeline:
      1. Gemini Vision (best accuracy for 2-column Hindi/English exam papers)
      2. OCR_API_KEY (OCR.space cloud API fallback if Gemini fails or returns low text)
      3. Local Tesseract eng+hin (zero-cost offline fallback)
    Returns (extracted_text, ocr_source).
    """
    gemini_text = ""
    if settings.GEMINI_API_KEY:
        try:
            text, model = await ai_engine.extract_text_from_image_bytes(
                image_bytes, mime_type=mime_type
            )
            gemini_text = text.strip()
            if len(re.sub(r"\s+", "", gemini_text)) >= MIN_PAGE_TEXT_CHARS:
                return gemini_text, f"gemini-vision:{model}"
            logger.info("Gemini Vision returned low text (%d chars); trying OCR_API_KEY fallback.", len(gemini_text))
        except Exception as exc:
            logger.warning("Gemini Vision OCR failed (%s); falling back to OCR_API_KEY.", exc)

    if settings.OCR_API_KEY:
        api_text = await _ocr_via_api_key(image_bytes, filename=filename)
        if len(re.sub(r"\s+", "", api_text)) >= max(25, len(re.sub(r"\s+", "", gemini_text))):
            return api_text, "ocr_api_key"

    local_text = await asyncio.to_thread(_ocr_via_local_tesseract, image_bytes)
    if len(re.sub(r"\s+", "", local_text)) > len(re.sub(r"\s+", "", gemini_text)):
        return local_text, "tesseract_local"

    return gemini_text, "gemini-vision-partial" if gemini_text else "none"


def _inspect_pdf_batch_sync(
    pdf_path: Path, start_page: int, end_page: int
) -> list[tuple[int, str, bytes | None]]:
    """
    Read a batch of pages from PDF synchronously (memory-safe for large books).
    Returns list of (1-based page_num, extracted_text, png_bytes_if_needs_ocr).
    """
    results: list[tuple[int, str, bytes | None]] = []
    with fitz.open(pdf_path) as doc:
        actual_end = min(end_page, len(doc))
        for idx in range(start_page, actual_end):
            page = doc.load_page(idx)
            page_text = _extract_page_text_column_aware(page)
            if _text_needs_ocr(page_text):
                png_bytes = _render_pdf_page_to_png_bytes(page, dpi=SCAN_DPI)
                results.append((idx + 1, page_text, png_bytes))
            else:
                results.append((idx + 1, page_text, None))
    return results


def _get_pdf_page_count_sync(pdf_path: Path) -> int:
    with fitz.open(pdf_path) as doc:
        return len(doc)


async def parse_pdf_file(
    pdf_path: Path,
    *,
    language_hint: str = "preserve_original",
    generate_missing_exp: bool = True,
    page_batch_size: int = PDF_PAGE_BATCH_SIZE,
    progress_cb: ProgressCallback | None = None,
) -> ParseResult:
    """
    Parse Normal, 1-column, 2-column, and Scanned PDFs in memory-safe page batches.
    Automatically detects scanned pages and renders them at 150 DPI for Gemini Vision -> OCR_API_KEY.
    """
    total_pages = await asyncio.to_thread(_get_pdf_page_count_sync, pdf_path)
    if total_pages <= 0:
        raise FileParseError("The PDF file contains zero pages.")

    all_questions: list[dict[str, Any]] = []
    seen_sigs: set[str] = set()
    warnings: list[str] = []
    ocr_pages_count = 0
    total_text_len = 0

    for batch_start in range(0, total_pages, page_batch_size):
        batch_end = min(total_pages, batch_start + page_batch_size)
        if progress_cb:
            await progress_cb(f"Reading PDF pages {batch_start + 1}-{batch_end} of {total_pages}...")

        batch_pages = await asyncio.to_thread(_inspect_pdf_batch_sync, pdf_path, batch_start, batch_end)
        batch_texts: list[str] = []

        for page_num, text_layer, png_bytes in batch_pages:
            if png_bytes is not None:
                ocr_pages_count += 1
                if progress_cb:
                    await progress_cb(f"Running 150 DPI Vision/OCR on scanned page {page_num}/{total_pages}...")
                ocr_text, ocr_src = await ocr_image_bytes_with_fallback(
                    png_bytes, mime_type="image/png", filename=f"page_{page_num}.png"
                )
                chosen_text = ocr_text if len(ocr_text.strip()) >= len(text_layer.strip()) else text_layer
                if not chosen_text.strip():
                    warnings.append(f"Page {page_num} produced no readable text (OCR source: {ocr_src}).")
                else:
                    batch_texts.append(chosen_text)
            else:
                batch_texts.append(text_layer)

        combined_batch_text = "\n\n".join(t for t in batch_texts if t.strip()).strip()
        total_text_len += len(combined_batch_text)
        if not combined_batch_text:
            continue

        if progress_cb:
            await progress_cb(
                f"Extracting MCQs from pages {batch_start + 1}-{batch_end}/{total_pages} "
                f"({len(all_questions)} extracted so far)..."
            )

        batch_qs = await ai_engine.extract_questions_from_text(
            combined_batch_text,
            language_hint=language_hint,
            generate_missing_exp=generate_missing_exp,
        )

        for item in batch_qs:
            sig = re.sub(r"\W+", "", item["q"].lower())[:140]
            if sig and sig in seen_sigs:
                continue
            if sig:
                seen_sigs.add(sig)
            all_questions.append(item)

    if not all_questions:
        raise FileParseError(
            "No multiple-choice questions could be extracted from the PDF. "
            "Ensure the pages are legible and contain MCQ options."
        )

    return ParseResult(
        questions=all_questions,
        source_type="pdf_ocr" if ocr_pages_count > 0 else "pdf_text",
        pages_processed=total_pages,
        ocr_pages_count=ocr_pages_count,
        raw_text_length=total_text_len,
        ai_provider_used=ai_engine.last_provider_used,
        warnings=warnings,
    )


async def parse_image_file(
    image_path: Path,
    *,
    language_hint: str = "preserve_original",
    generate_missing_exp: bool = True,
    progress_cb: ProgressCallback | None = None,
) -> ParseResult:
    """Parse a photo or screenshot of exam questions using Gemini Vision -> OCR_API_KEY -> AI Extractor."""
    if progress_cb:
        await progress_cb(f"Scanning image '{image_path.name}' with Vision/OCR...")

    ext = image_path.suffix.lower()
    mime_map = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }
    mime_type = mime_map.get(ext, "image/png")

    # Normalize uncommon image formats (BMP/TIFF) to PNG for Gemini & OCR APIs
    def _load_image_bytes() -> tuple[bytes, str]:
        if ext in {".bmp", ".tif", ".tiff"}:
            with Image.open(image_path) as img:
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="PNG")
                return buf.getvalue(), "image/png"
        return image_path.read_bytes(), mime_type

    img_bytes, final_mime = await asyncio.to_thread(_load_image_bytes)
    extracted_text, ocr_src = await ocr_image_bytes_with_fallback(
        img_bytes, mime_type=final_mime, filename=image_path.name
    )

    if not extracted_text.strip():
        raise FileParseError(f"Could not read text from image '{image_path.name}' (OCR source: {ocr_src}).")

    if progress_cb:
        await progress_cb("Structuring extracted image questions into JSON...")

    questions = await ai_engine.extract_questions_from_text(
        extracted_text,
        language_hint=language_hint,
        generate_missing_exp=generate_missing_exp,
    )
    if not questions:
        raise FileParseError("Text was read from the image, but no valid MCQs were detected.")

    return ParseResult(
        questions=questions,
        source_type=f"image_{ocr_src}",
        pages_processed=1,
        ocr_pages_count=1,
        raw_text_length=len(extracted_text),
        ai_provider_used=ai_engine.last_provider_used,
    )


# =============================================================================
# 5. UNIFIED ENTRYPOINTS (LOCAL FILE / TELEGRAM UPLOAD / GOOGLE DRIVE LINK)
# =============================================================================

async def parse_local_file(
    file_path: Path | str,
    *,
    language_hint: str = "preserve_original",
    generate_missing_exp: bool = True,
    delete_after: bool = True,
    progress_cb: ProgressCallback | None = None,
) -> ParseResult:
    """
    Route any local file (PDF, CSV, XLSX, Image, TXT) to its specialized parser
    and delete temporary file immediately after extraction when `delete_after=True`.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileParseError(f"File not found: {path}")

    try:
        ext = path.suffix.lower() or _detect_file_extension_from_magic(path)

        if ext == ".pdf":
            return await parse_pdf_file(
                path,
                language_hint=language_hint,
                generate_missing_exp=generate_missing_exp,
                progress_cb=progress_cb,
            )
        if ext in SUPPORTED_CSV_EXTS or ext in SUPPORTED_EXCEL_EXTS:
            return await parse_tabular_file(
                path,
                generate_missing_exp=generate_missing_exp,
                language_hint=language_hint,
                progress_cb=progress_cb,
            )
        if ext in SUPPORTED_IMAGE_EXTS:
            return await parse_image_file(
                path,
                language_hint=language_hint,
                generate_missing_exp=generate_missing_exp,
                progress_cb=progress_cb,
            )
        if ext in SUPPORTED_TEXT_EXTS:
            raw = await asyncio.to_thread(path.read_text, encoding="utf-8", errors="ignore")
            return await parse_raw_text(
                raw,
                use_ai="auto",
                language_hint=language_hint,
                generate_missing_exp=generate_missing_exp,
                progress_cb=progress_cb,
            )

        raise FileParseError(
            f"Unsupported file type '{ext}'. Supported formats: PDF, CSV, XLSX, PNG/JPG/WEBP, TXT."
        )
    finally:
        if delete_after:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Could not delete temp file %s: %s", path, exc)


async def parse_gdrive_link(
    gdrive_url: str,
    *,
    language_hint: str = "preserve_original",
    generate_missing_exp: bool = True,
    progress_cb: ProgressCallback | None = None,
) -> ParseResult:
    """
    Download a >20 MB (or any size) Google Drive file into an isolated temp directory,
    parse it in batches, and guarantee immediate full directory deletion afterwards.
    """
    settings.TMP_DIR.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="gdrive_parse_", dir=settings.TMP_DIR))
    try:
        downloaded = await download_gdrive_file(gdrive_url, temp_dir, progress_cb=progress_cb)
        return await parse_local_file(
            downloaded,
            language_hint=language_hint,
            generate_missing_exp=generate_missing_exp,
            delete_after=True,
            progress_cb=progress_cb,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        logger.debug("Cleaned up temporary Google Drive workspace: %s", temp_dir)
