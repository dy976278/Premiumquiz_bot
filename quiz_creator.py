# -*- coding: utf-8 -*-
"""
Multi-source Quiz Creation & Customization Engine for Authorized Operators.
Enhanced for 2-Column Indian Competitive Exam Books (Ghatna Chakra Purvavlokan, Youth Competition)
with watermarks, combined answers like `उत्तर-(c&d)`, and inline PDF branding setup during quiz creation.
"""

import asyncio
import csv
import gc
import io
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import aiohttp
import fitz  # PyMuPDF
import openpyxl
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, ValidationError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from auth import is_authorized, operator_only
from config import config
from database import db

logger = logging.getLogger("quiz_bot.creator")

TEMP_PDF_PATH = "/tmp/temp_quiz.pdf"
PDF_BATCH_SIZE = 3  # 3 pages per batch ensures zero token truncation on dense 2-column Hindi books
MAX_DIRECT_FILE_BYTES = 20 * 1024 * 1024
GEMINI_MODEL_ID = "gemini-2.5-flash"

(
    STATE_SOURCE_SELECT,
    STATE_AWAIT_RAW_TEXT,
    STATE_AWAIT_SPREADSHEET,
    STATE_AWAIT_PDF_OR_LINK,
    STATE_AWAIT_IMAGE,
    STATE_AI_EXAM_NAME,
    STATE_AI_SUBJECT,
    STATE_AI_TOPIC,
    STATE_AI_DIFFICULTY,
    STATE_AI_LANGUAGE,
    STATE_AI_COUNT,
    STATE_CUSTOM_QUIZ_ID,
    STATE_CUSTOM_TITLE,
    STATE_CUSTOM_SUBJECT,
    STATE_CUSTOM_TOPIC,
    STATE_CUSTOM_TIMER,
    STATE_CUSTOM_NEGATIVE,
    STATE_CUSTOM_SHUFFLE_Q,
    STATE_CUSTOM_SHUFFLE_OPT,
    STATE_CUSTOM_PDF_PROMPT,
) = range(20)


class MCQItem(BaseModel):
    question: str = Field(..., min_length=2)
    options: List[str] = Field(..., min_length=4, max_length=4)
    correct_index: int = Field(..., ge=0, le=3)
    explanation: str = Field(default="")


class MCQBatchResponse(BaseModel):
    questions: List[MCQItem] = Field(default_factory=list)


def _get_gemini_client() -> genai.Client:
    if not config.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured in environment variables.")
    return genai.Client(api_key=config.GEMINI_API_KEY)


def _normalize_questions(raw_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    for item in raw_items:
        try:
            q_text = str(item.get("question", "")).strip()
            opts = [str(o).strip() for o in item.get("options", []) if str(o).strip()]
            if len(opts) < 4:
                continue
            # If 5 options (e.g., BPSC option e), keep first 4 cleanly
            opts = opts[:4]

            c_idx = int(item.get("correct_index", 0))
            if c_idx < 0 or c_idx > 3:
                c_idx = 0

            exp = str(item.get("explanation", "") or "").strip()

            validated = MCQItem(
                question=q_text,
                options=opts,
                correct_index=c_idx,
                explanation=exp,
            )
            cleaned.append(validated.model_dump())
        except (ValueError, TypeError, ValidationError):
            continue
    return cleaned


async def _extract_mcqs_with_gemini(contents: List[Any], system_instruction: str) -> List[Dict[str, Any]]:
    client = _get_gemini_client()
    gen_config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        response_mime_type="application/json",
        response_schema=MCQBatchResponse,
        temperature=0.1,
    )

    response = await client.aio.models.generate_content(
        model=GEMINI_MODEL_ID,
        contents=contents,
        config=gen_config,
    )

    raw_text = (response.text or "").strip()
    if not raw_text:
        return []

    try:
        parsed = json.loads(raw_text)
        items = parsed.get("questions", []) if isinstance(parsed, dict) else parsed
        return _normalize_questions(items)
    except json.JSONDecodeError as exc:
        logger.error("Gemini JSON parse error: %s | Snippet: %s", exc, raw_text[:300])
        return []


def _extract_gdrive_file_id(url: str) -> Optional[str]:
    patterns = [r"/file/d/([a-zA-Z0-9_-]+)", r"[?&]id=([a-zA-Z0-9_-]+)", r"/d/([a-zA-Z0-9_-]+)"]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    return qs["id"][0] if ("id" in qs and qs["id"]) else None


async def _download_gdrive_pdf_streamed(gdrive_url: str, dest_path: str = TEMP_PDF_PATH) -> int:
    file_id = _extract_gdrive_file_id(gdrive_url)
    if not file_id:
        raise ValueError("Invalid Google Drive link. Could not extract File ID.")

    primary_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    fallback_url = f"https://drive.google.com/uc?export=download&confirm=t&id={file_id}"

    if os.path.exists(dest_path):
        os.remove(dest_path)

    timeout = aiohttp.ClientTimeout(total=600, sock_read=60)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for candidate_url in (primary_url, fallback_url):
            async with session.get(candidate_url, allow_redirects=True) as resp:
                if resp.status != 200:
                    continue
                content_type = resp.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    html_snippet = await resp.text(encoding="utf-8", errors="ignore")
                    confirm_match = re.search(r'name="confirm"\s+value="([^"]+)"', html_snippet)
                    uuid_match = re.search(r'name="uuid"\s+value="([^"]+)"', html_snippet)
                    if confirm_match:
                        extra = f"&uuid={uuid_match.group(1)}" if uuid_match else ""
                        confirmed_url = (
                            f"https://drive.usercontent.google.com/download"
                            f"?id={file_id}&export=download&confirm={confirm_match.group(1)}{extra}"
                        )
                        async with session.get(confirmed_url, allow_redirects=True) as resp2:
                            if resp2.status == 200 and "text/html" not in resp2.headers.get("Content-Type", "").lower():
                                return await _stream_response_to_disk(resp2, dest_path)
                    continue
                return await _stream_response_to_disk(resp, dest_path)

    raise RuntimeError("Unable to download from Google Drive. Ensure link is 'Anyone with the link'.")


async def _stream_response_to_disk(resp: aiohttp.ClientResponse, dest_path: str) -> int:
    total_bytes = 0
    with open(dest_path, "wb") as f:
        async for chunk in resp.content.iter_chunked(65536):
            if chunk:
                f.write(chunk)
                total_bytes += len(chunk)

    with open(dest_path, "rb") as f:
        if f.read(5) != b"%PDF-":
            os.remove(dest_path)
            raise ValueError("Downloaded file is not a valid PDF.")
    return total_bytes


# -----------------------------------------------------------------------------
# Enhanced Multi-Column & Watermarked Indian Exam Book PDF Extractor
# -----------------------------------------------------------------------------
async def _process_pdf_in_batches(pdf_path: str, progress_msg: Any) -> List[Dict[str, Any]]:
    """
    Always renders each PDF page as a crisp JPEG image AND passes extracted text so
    2-column layouts (Ghatna Chakra, Youth Competition), watermarks (`TG: @...`),
    and Devanagari conjuncts are read visually without column-scrambling.
    """
    all_questions: List[Dict[str, Any]] = []
    system_prompt = (
        "You are an expert Indian competitive exam MCQ parser (UPSC, BPSC, UPPSC, SSC). "
        "The provided PDF pages may have 1-column or 2-column book layouts (like Ghatna Chakra "
        "Purvavlokan or Youth Competition Times) with background watermarks like 'TG: @...' or "
        "'click here'. IGNORE all watermarks and page headers/footers. "
        "Extract EVERY multiple-choice question in exact reading order (left column top-to-bottom, "
        "then right column top-to-bottom). "
        "Rules:\n"
        "1. Preserve exact Hindi (Devanagari) and English bilingual text.\n"
        "2. Each question must have 4 options (a, b, c, d). If 5 options exist, keep (a)-(d).\n"
        "3. Map `उत्तर-(a)` / `Ans: (a)` to `correct_index` (0=a, 1=b, 2=c, 3=d). If answer says "
        "`उत्तर-(c&d)` or `उत्तर-(a&b)`, pick the first valid option index (e.g., 2 for c, 0 for a) "
        "and mention both in `explanation`.\n"
        "4. Extract the full explanation box (`व्याख्या`) printed below the question into `explanation`. "
        "If it says 'उपर्युक्त प्रश्न की व्याख्या देखें', copy the explanation from the referenced question."
    )

    doc = fitz.open(pdf_path)
    total_pages = len(doc)

    try:
        for start_idx in range(0, total_pages, PDF_BATCH_SIZE):
            end_idx = min(start_idx + PDF_BATCH_SIZE, total_pages)
            page_range_label = f"{start_idx + 1}–{end_idx}"

            try:
                await progress_msg.edit_text(
                    f"⏳ Processing pages {page_range_label} of {total_pages}...\n"
                    f"📊 Extracted so far: {len(all_questions)} MCQs"
                )
            except BadRequest:
                pass

            batch_contents: List[Any] = [
                f"Extract all MCQs and their explanations from pages {page_range_label} of {total_pages}:"
            ]

            for page_num in range(start_idx, end_idx):
                page = doc.load_page(page_num)
                try:
                    # Render visual page image so 2-column layout is read accurately
                    pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)
                    img_bytes = pix.tobytes("jpeg", jpg_quality=82)
                    del pix
                    batch_contents.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))

                    # Also supply raw text layer as secondary hint for crisp Devanagari spelling
                    raw_txt = page.get_text("text").strip()
                    if raw_txt:
                        batch_contents.append(f"[Page {page_num + 1} OCR/Text Hint]:\n{raw_txt[:6000]}")
                finally:
                    page = None

            try:
                batch_mcqs = await _extract_mcqs_with_gemini(batch_contents, system_prompt)
                all_questions.extend(batch_mcqs)
            except Exception as exc:
                logger.error("Error extracting PDF batch %s: %s", page_range_label, exc)
            finally:
                batch_contents.clear()
                gc.collect()

            await asyncio.sleep(0.2)
    finally:
        doc.close()
        gc.collect()

    return all_questions


# -----------------------------------------------------------------------------
# CSV & Excel (.xlsx) Deterministic Parser
# -----------------------------------------------------------------------------
def _parse_answer_to_index(raw_ans: Any, options: List[str]) -> int:
    val = str(raw_ans or "").strip()
    if not val:
        return 0
    upper = val.upper()
    letter_map = {"A": 0, "B": 1, "C": 2, "D": 3, "(A)": 0, "(B)": 1, "(C)": 2, "(D)": 3}
    if upper in letter_map:
        return letter_map[upper]
    if upper in {"1", "2", "3", "4"}:
        return int(upper) - 1
    if upper in {"0", "1", "2", "3"}:
        return int(upper)
    for idx, opt in enumerate(options):
        if val.lower() == opt.strip().lower():
            return idx
    return 0


def _parse_spreadsheet_rows(rows: List[List[Any]]) -> List[Dict[str, Any]]:
    if not rows:
        return []
    first_row_lower = [str(cell or "").strip().lower() for cell in rows[0]]
    has_header = any(
        kw in " ".join(first_row_lower)
        for kw in ("question", "option", "answer", "correct", "प्रश्न", "विकल्प", "उत्तर")
    )
    col_map = {"q": 0, "a": 1, "b": 2, "c": 3, "d": 4, "ans": 5, "exp": 6}
    start_row = 1 if has_header else 0

    if has_header:
        for idx, col_name in enumerate(first_row_lower):
            if "question" in col_name or "प्रश्न" in col_name:
                col_map["q"] = idx
            elif col_name in {"a", "option a", "option_a", "opt a", "option1", "option 1"}:
                col_map["a"] = idx
            elif col_name in {"b", "option b", "option_b", "opt b", "option2", "option 2"}:
                col_map["b"] = idx
            elif col_name in {"c", "option c", "option_c", "opt c", "option3", "option 3"}:
                col_map["c"] = idx
            elif col_name in {"d", "option d", "option_d", "opt d", "option4", "option 4"}:
                col_map["d"] = idx
            elif "ans" in col_name or "correct" in col_name or "उत्तर" in col_name:
                col_map["ans"] = idx
            elif "exp" in col_name or "sol" in col_name or "व्याख्या" in col_name:
                col_map["exp"] = idx

    extracted: List[Dict[str, Any]] = []
    for row in rows[start_row:]:
        if len(row) < 6:
            continue

        def _cell(key: str) -> str:
            c_idx = col_map[key]
            return str(row[c_idx] if c_idx < len(row) and row[c_idx] is not None else "").strip()

        q_text = _cell("q")
        options = [_cell("a"), _cell("b"), _cell("c"), _cell("d")]
        if not q_text or any(not opt for opt in options):
            continue

        extracted.append(
            {
                "question": q_text,
                "options": options,
                "correct_index": _parse_answer_to_index(_cell("ans"), options),
                "explanation": _cell("exp"),
            }
        )
    return _normalize_questions(extracted)


def _parse_csv_bytes(data: bytes) -> List[Dict[str, Any]]:
    text = data.decode("utf-8-sig", errors="replace")
    return _parse_spreadsheet_rows(list(csv.reader(io.StringIO(text))))


def _parse_xlsx_bytes(data: bytes) -> List[Dict[str, Any]]:
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet = wb.active
        return _parse_spreadsheet_rows([list(row) for row in sheet.iter_rows(values_only=True)])
    finally:
        wb.close()


# -----------------------------------------------------------------------------
# Conversation Entry & Source Selection
# -----------------------------------------------------------------------------
def _source_selection_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 1. Copy-Paste Raw Text", callback_data="src_raw_text")],
            [InlineKeyboardButton("📊 2. CSV / Excel (.xlsx)", callback_data="src_spreadsheet")],
            [InlineKeyboardButton("📄 3. PDF File / Google Drive Link", callback_data="src_pdf")],
            [InlineKeyboardButton("🖼️ 4. Photo / Screenshot (OCR)", callback_data="src_image")],
            [InlineKeyboardButton("🤖 5. AI Topic / Exam Generator", callback_data="src_ai_gen")],
            [InlineKeyboardButton("❌ Cancel", callback_data="quiz_create_cancel")],
        ]
    )


@operator_only
async def create_quiz_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["quiz_draft"] = {}
    message = update.effective_message
    if not message:
        return ConversationHandler.END

    await message.reply_text(
        "🛠️ *Create New Quiz — Step 1: Choose Input Source*\n\n"
        "आप किस माध्यम से प्रश्न (MCQs) जोड़ना चाहते हैं? नीचे से एक विकल्प चुनें:\n"
        "_(Use /cancel anytime to abort)_",
        parse_mode="Markdown",
        reply_markup=_source_selection_keyboard(),
    )
    return STATE_SOURCE_SELECT


async def create_quiz_from_dashboard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END

    if not await is_authorized(user.id):
        await query.answer("⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    context.user_data["quiz_draft"] = {}

    if query.message:
        await query.message.reply_text(
            "🛠️ *Create New Quiz — Step 1: Choose Input Source*\n\n"
            "आप किस माध्यम से प्रश्न (MCQs) जोड़ना चाहते हैं? नीचे से एक विकल्प चुनें:\n"
            "_(Use /cancel anytime to abort)_",
            parse_mode="Markdown",
            reply_markup=_source_selection_keyboard(),
        )
    return STATE_SOURCE_SELECT


async def handle_source_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    await query.answer()
    choice = (query.data or "").strip()

    if choice == "quiz_create_cancel":
        context.user_data.pop("quiz_draft", None)
        context.user_data.pop("ai_params", None)
        await query.edit_message_text("❌ Quiz creation cancelled.")
        return ConversationHandler.END

    if choice == "src_raw_text":
        await query.edit_message_text(
            "📝 *Paste Raw Questions Text*\n\n"
            "एक साथ 1 से 100+ प्रश्न पेस्ट करें (Hindi, English या Bilingual)।\n"
            "👇 अब टेक्स्ट भेजें:",
            parse_mode="Markdown",
        )
        return STATE_AWAIT_RAW_TEXT

    if choice == "src_spreadsheet":
        await query.edit_message_text(
            "📊 *Upload CSV or Excel (.xlsx) File*\n\n"
            "कॉलम: `Question | Option A | Option B | Option C | Option D | Answer | Explanation`\n"
            "👇 अपनी `.csv` या `.xlsx` फ़ाइल अपलोड करें:",
            parse_mode="Markdown",
        )
        return STATE_AWAIT_SPREADSHEET

    if choice == "src_pdf":
        await query.edit_message_text(
            "📄 *Upload PDF or Send Google Drive Link*\n\n"
            "• **20MB से छोटी PDF:** सीधे यहाँ Document के रूप में अपलोड करें (2-Column घटना चक्र / यूथ बुक भी समर्थित)।\n"
            "• **20MB से 200MB+ PDF:** Google Drive का Public Share Link पेस्ट करें।\n\n"
            "👇 PDF फ़ाइल या Google Drive लिंक भेजें:",
            parse_mode="Markdown",
        )
        return STATE_AWAIT_PDF_OR_LINK

    if choice == "src_image":
        await query.edit_message_text(
            "🖼️ *Send Question Photo or Screenshot*\n\n"
            "किताब, नोट्स या स्क्रीनशॉट की साफ़ फोटो भेजें:\n"
            "👇 फोटो भेजें:",
            parse_mode="Markdown",
        )
        return STATE_AWAIT_IMAGE

    if choice == "src_ai_gen":
        await query.edit_message_text(
            "🤖 *AI Exam Pattern Quiz Generator — Step 1/6*\n\n"
            "किस परीक्षा (Exam Name) के पैटर्न पर प्रश्न बनाने हैं?\n"
            "उदाहरण: `UPSC Prelims`, `SSC CGL`, `BPSC`, `UP Police`, `NEET`",
            parse_mode="Markdown",
        )
        return STATE_AI_EXAM_NAME

    return STATE_SOURCE_SELECT


async def handle_raw_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message or not message.text:
        return STATE_AWAIT_RAW_TEXT

    raw_text = message.text.strip()
    status_msg = await message.reply_text("⏳ Parsing and structuring questions with Gemini 2.5 Flash...")

    system_prompt = (
        "Extract ALL multiple-choice questions from the user's raw text into strict JSON. "
        "Preserve Hindi (Devanagari), English, Bilingual text, and emojis accurately. "
        "Each question must have exactly 4 options and `correct_index` (0-3)."
    )

    try:
        chunk_size = 12000
        all_mcqs: List[Dict[str, Any]] = []
        for i in range(0, len(raw_text), chunk_size):
            mcqs = await _extract_mcqs_with_gemini([raw_text[i : i + chunk_size]], system_prompt)
            all_mcqs.extend(mcqs)

        if not all_mcqs:
            await status_msg.edit_text("⚠️ कोई वैध 4-विकल्प वाला प्रश्न नहीं मिल सका। कृपया दोबारा भेजें।")
            return STATE_AWAIT_RAW_TEXT

        context.user_data.setdefault("quiz_draft", {})["questions"] = all_mcqs
        await status_msg.edit_text(f"✅ सफलतापूर्वक *{len(all_mcqs)}* प्रश्न निकाल लिए गए हैं!", parse_mode="Markdown")
        return await _prompt_quiz_id(message)
    except Exception as exc:
        await status_msg.edit_text(f"❌ Error extracting questions: {exc}")
        return ConversationHandler.END


async def handle_spreadsheet_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message or not message.document:
        await message.reply_text("⚠️ कृपया एक वैध `.csv` या `.xlsx` फ़ाइल अपलोड करें।")
        return STATE_AWAIT_SPREADSHEET

    doc = message.document
    file_name = (doc.file_name or "").lower()
    if not (file_name.endswith(".csv") or file_name.endswith(".xlsx")):
        await message.reply_text("⚠️ केवल `.csv` या `.xlsx` फ़ाइलें ही समर्थित हैं।")
        return STATE_AWAIT_SPREADSHEET

    status_msg = await message.reply_text("⏳ Reading spreadsheet rows...")
    try:
        tg_file = await doc.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        raw_bytes = buf.getvalue()
        buf.close()

        questions = _parse_csv_bytes(raw_bytes) if file_name.endswith(".csv") else _parse_xlsx_bytes(raw_bytes)
        del raw_bytes
        gc.collect()

        if not questions:
            await status_msg.edit_text("⚠️ स्प्रेडशीट में कोई वैध प्रश्न नहीं मिला।")
            return STATE_AWAIT_SPREADSHEET

        context.user_data.setdefault("quiz_draft", {})["questions"] = questions
        await status_msg.edit_text(f"✅ स्प्रेडशीट से *{len(questions)}* प्रश्न लोड हो गए हैं!", parse_mode="Markdown")
        return await _prompt_quiz_id(message)
    except Exception as exc:
        await status_msg.edit_text(f"❌ Spreadsheet parsing failed: {exc}")
        return ConversationHandler.END


async def handle_pdf_or_link_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message:
        return STATE_AWAIT_PDF_OR_LINK

    status_msg = await message.reply_text("⏳ Initializing PDF pipeline...")

    try:
        if os.path.exists(TEMP_PDF_PATH):
            os.remove(TEMP_PDF_PATH)

        if message.document:
            doc = message.document
            mime = (doc.mime_type or "").lower()
            fname = (doc.file_name or "").lower()
            if "pdf" not in mime and not fname.endswith(".pdf"):
                await status_msg.edit_text("⚠️ कृपया केवल PDF फ़ाइल या Google Drive लिंक भेजें।")
                return STATE_AWAIT_PDF_OR_LINK

            if doc.file_size and doc.file_size > MAX_DIRECT_FILE_BYTES:
                await status_msg.edit_text(
                    "⚠️ 20MB से बड़ी PDF को Google Drive पर अपलोड करके उसका Public Link यहाँ पेस्ट करें।"
                )
                return STATE_AWAIT_PDF_OR_LINK

            await status_msg.edit_text("📥 Downloading PDF directly to temporary disk...")
            tg_file = await doc.get_file()
            await tg_file.download_to_drive(custom_path=TEMP_PDF_PATH)

        elif message.text and ("drive.google.com" in message.text or "docs.google.com" in message.text):
            gdrive_url = message.text.strip()
            await status_msg.edit_text("🌐 Streaming large PDF from Google Drive in chunks...")
            bytes_downloaded = await _download_gdrive_pdf_streamed(gdrive_url, TEMP_PDF_PATH)
            await status_msg.edit_text(
                f"✅ Downloaded {bytes_downloaded / (1024 * 1024):.1f} MB PDF. Starting batch extraction..."
            )
        else:
            await status_msg.edit_text("⚠️ कृपया PDF फ़ाइल अपलोड करें या Google Drive लिंक भेजें।")
            return STATE_AWAIT_PDF_OR_LINK

        questions = await _process_pdf_in_batches(TEMP_PDF_PATH, status_msg)
        if not questions:
            await status_msg.edit_text("⚠️ इस PDF से कोई वैध MCQ नहीं निकाला जा सका।")
            return STATE_AWAIT_PDF_OR_LINK

        context.user_data.setdefault("quiz_draft", {})["questions"] = questions
        await status_msg.edit_text(f"✅ PDF प्रोसेसिंग पूर्ण! कुल *{len(questions)}* प्रश्न निकाले गए।", parse_mode="Markdown")
        return await _prompt_quiz_id(message)

    except Exception as exc:
        logger.exception("PDF extraction error: %s", exc)
        await status_msg.edit_text(f"❌ PDF processing error: {exc}")
        return ConversationHandler.END
    finally:
        if os.path.exists(TEMP_PDF_PATH):
            try:
                os.remove(TEMP_PDF_PATH)
            except OSError:
                pass
        gc.collect()


async def handle_image_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message:
        return STATE_AWAIT_IMAGE

    status_msg = await message.reply_text("⏳ Analyzing image with Gemini Vision...")
    try:
        if message.photo:
            tg_file = await message.photo[-1].get_file()
            mime_type = "image/jpeg"
        elif message.document and (message.document.mime_type or "").startswith("image/"):
            tg_file = await message.document.get_file()
            mime_type = message.document.mime_type or "image/jpeg"
        else:
            await status_msg.edit_text("⚠️ कृपया एक वैध फोटो या इमेज फ़ाइल भेजें।")
            return STATE_AWAIT_IMAGE

        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        img_bytes = buf.getvalue()
        buf.close()

        system_prompt = (
            "Extract all multiple-choice questions visible in this image. "
            "Preserve Hindi (Devanagari), English, or Bilingual text accurately. "
            "Each question must have 4 options and `correct_index` (0-3)."
        )
        part = types.Part.from_bytes(data=img_bytes, mime_type=mime_type)
        questions = await _extract_mcqs_with_gemini([part], system_prompt)
        del img_bytes, part
        gc.collect()

        if not questions:
            await status_msg.edit_text("⚠️ इमेज से कोई स्पष्ट MCQ नहीं मिल सका।")
            return STATE_AWAIT_IMAGE

        context.user_data.setdefault("quiz_draft", {})["questions"] = questions
        await status_msg.edit_text(f"✅ इमेज से *{len(questions)}* प्रश्न निकाले गए!", parse_mode="Markdown")
        return await _prompt_quiz_id(message)
    except Exception as exc:
        await status_msg.edit_text(f"❌ Image extraction error: {exc}")
        return ConversationHandler.END


async def handle_ai_exam_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_AI_EXAM_NAME
    context.user_data["ai_params"] = {"exam_name": text}
    await update.effective_message.reply_text("📚 *Step 2/6:* विषय (Subject) दर्ज करें:", parse_mode="Markdown")
    return STATE_AI_SUBJECT


async def handle_ai_subject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_AI_SUBJECT
    context.user_data["ai_params"]["subject"] = text
    context.user_data.setdefault("quiz_draft", {})["subject"] = text
    await update.effective_message.reply_text("🎯 *Step 3/6:* टॉपिक (Topic) दर्ज करें:", parse_mode="Markdown")
    return STATE_AI_TOPIC


async def handle_ai_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_AI_TOPIC
    context.user_data["ai_params"]["topic"] = text
    context.user_data.setdefault("quiz_draft", {})["topic"] = text

    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("🟢 Easy", callback_data="diff_Easy"),
            InlineKeyboardButton("🟡 Moderate", callback_data="diff_Moderate"),
            InlineKeyboardButton("🔴 Hard", callback_data="diff_Hard"),
        ]]
    )
    await update.effective_message.reply_text("⚡ *Step 4/6:* कठिनाई स्तर चुनें:", parse_mode="Markdown", reply_markup=kb)
    return STATE_AI_DIFFICULTY


async def handle_ai_difficulty(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_AI_DIFFICULTY
    await query.answer()
    diff = (query.data or "").replace("diff_", "")
    context.user_data["ai_params"]["difficulty"] = diff

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🇮🇳 Hindi", callback_data="lang_Hindi"), InlineKeyboardButton("🇬🇧 English", callback_data="lang_English")],
            [InlineKeyboardButton("🌐 Bilingual (Hindi + English)", callback_data="lang_Bilingual")],
        ]
    )
    await query.edit_message_text(f"✅ Difficulty: *{diff}*\n\n🗣️ *Step 5/6:* भाषा चुनें:", parse_mode="Markdown", reply_markup=kb)
    return STATE_AI_LANGUAGE


async def handle_ai_language(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_AI_LANGUAGE
    await query.answer()
    lang = (query.data or "").replace("lang_", "")
    context.user_data["ai_params"]["language"] = lang

    await query.edit_message_text(
        f"✅ Language: *{lang}*\n\n🔢 *Step 6/6:* कितने प्रश्न जनरेट करने हैं? (1 से 50):",
        parse_mode="Markdown",
    )
    return STATE_AI_COUNT


async def handle_ai_count_and_generate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        count = int((message.text or "").strip())
        if count < 1 or count > 50:
            raise ValueError
    except ValueError:
        await message.reply_text("⚠️ कृपया 1 से 50 के बीच एक वैध संख्या दर्ज करें।")
        return STATE_AI_COUNT

    params = context.user_data["ai_params"]
    status_msg = await message.reply_text(f"🤖 Generating *{count}* MCQs...", parse_mode="Markdown")

    system_prompt = (
        "You are a senior competitive exam question setter. Generate original, factually accurate MCQs "
        "matching the requested exam pattern, difficulty, and language with 4 options, `correct_index` (0-3), "
        "and a crisp explanation."
    )
    user_prompt = (
        f"Generate {count} MCQs | Exam: {params['exam_name']} | Subject: {params['subject']} | "
        f"Topic: {params['topic']} | Difficulty: {params['difficulty']} | Language: {params['language']}"
    )

    try:
        questions = await _extract_mcqs_with_gemini([user_prompt], system_prompt)
        if not questions:
            await status_msg.edit_text("❌ AI प्रश्न जनरेट करने में विफल रहा।")
            return ConversationHandler.END

        draft = context.user_data.setdefault("quiz_draft", {})
        draft["questions"] = questions
        draft.setdefault("title", f"{params['exam_name']} - {params['topic']}")
        await status_msg.edit_text(f"✅ AI द्वारा *{len(questions)}* प्रश्न तैयार किए गए हैं!", parse_mode="Markdown")
        return await _prompt_quiz_id(message)
    except Exception as exc:
        await status_msg.edit_text(f"❌ AI generation failed: {exc}")
        return ConversationHandler.END


# -----------------------------------------------------------------------------
# Step-by-Step Quiz Customization + Pre-Save Explanation PDF Branding Prompt
# -----------------------------------------------------------------------------
async def _prompt_quiz_id(message: Any) -> int:
    suggested_id = f"QZ_{uuid.uuid4().hex[:6].upper()}"
    await message.reply_text(
        "🆔 *Quiz Customization — Step 1/8: Unique Quiz ID*\n\n"
        f"यूनिक `quiz_id` दर्ज करें (Auto-ID के लिए `auto` लिखें): `{suggested_id}`",
        parse_mode="Markdown",
    )
    return STATE_CUSTOM_QUIZ_ID


async def handle_custom_quiz_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    raw_id = (message.text or "").strip()

    if raw_id.lower() == "auto":
        quiz_id = f"QZ_{uuid.uuid4().hex[:6].upper()}"
    else:
        if not re.match(r"^[A-Za-z0-9_-]{3,32}$", raw_id):
            await message.reply_text("⚠️ Invalid Quiz ID! केवल 3–32 अक्षरों के A-Z, 0-9, `_` या `-` का उपयोग करें।")
            return STATE_CUSTOM_QUIZ_ID
        quiz_id = raw_id

    if await db.get_quiz(quiz_id) is not None:
        await message.reply_text(f"🚫 `{quiz_id}` पहले से मौजूद है! दूसरा ID दर्ज करें:", parse_mode="Markdown")
        return STATE_CUSTOM_QUIZ_ID

    context.user_data.setdefault("quiz_draft", {})["quiz_id"] = quiz_id
    await message.reply_text(
        f"✅ Quiz ID: `{quiz_id}`\n\n🏷️ *Step 2/8: Quiz Name / Title*\nक्विज़ का शीर्षक दर्ज करें:",
        parse_mode="Markdown",
    )
    return STATE_CUSTOM_TITLE


async def handle_custom_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    title = (update.effective_message.text or "").strip()
    if not title:
        return STATE_CUSTOM_TITLE
    draft = context.user_data.setdefault("quiz_draft", {})
    draft["title"] = title
    pre_subject = draft.get("subject", "")
    hint = f" (या `skip` लिखें `{pre_subject}` रखने के लिए)" if pre_subject else ""
    await update.effective_message.reply_text(f"📘 *Step 3/8: Subject*{hint}\nविषय दर्ज करें:", parse_mode="Markdown")
    return STATE_CUSTOM_SUBJECT


async def handle_custom_subject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_CUSTOM_SUBJECT
    draft = context.user_data.setdefault("quiz_draft", {})
    if text.lower() != "skip" or not draft.get("subject"):
        draft["subject"] = text
    pre_topic = draft.get("topic", "")
    hint = f" (या `skip` लिखें `{pre_topic}` रखने के लिए)" if pre_topic else ""
    await update.effective_message.reply_text(f"🔖 *Step 4/8: Topic*{hint}\nटॉपिक दर्ज करें:", parse_mode="Markdown")
    return STATE_CUSTOM_TOPIC


async def handle_custom_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        return STATE_CUSTOM_TOPIC
    draft = context.user_data.setdefault("quiz_draft", {})
    if text.lower() != "skip" or not draft.get("topic"):
        draft["topic"] = text

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("10s", callback_data="tmr_10"), InlineKeyboardButton("15s", callback_data="tmr_15"), InlineKeyboardButton("30s", callback_data="tmr_30")],
            [InlineKeyboardButton("45s", callback_data="tmr_45"), InlineKeyboardButton("60s", callback_data="tmr_60")],
        ]
    )
    await update.effective_message.reply_text(
        "⏱️ *Step 5/8: Timer Per Question*\nबटन चुनें या सेकंड टाइप करें:",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return STATE_CUSTOM_TIMER


async def handle_custom_timer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_TIMER
    await query.answer()
    seconds = int((query.data or "tmr_30").replace("tmr_", ""))
    context.user_data.setdefault("quiz_draft", {})["timer"] = seconds
    return await _prompt_negative_marking(query.message, edit=True, timer_val=seconds)


async def handle_custom_timer_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        seconds = int((update.effective_message.text or "").strip())
        if seconds < 5 or seconds > 600:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("⚠️ कृपया 5 से 600 सेकंड के बीच संख्या लिखें।")
        return STATE_CUSTOM_TIMER
    context.user_data.setdefault("quiz_draft", {})["timer"] = seconds
    return await _prompt_negative_marking(update.effective_message, edit=False, timer_val=seconds)


async def _prompt_negative_marking(message: Any, edit: bool, timer_val: int) -> int:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("0 (None)", callback_data="neg_0"), InlineKeyboardButton("0.25", callback_data="neg_0.25"), InlineKeyboardButton("0.33", callback_data="neg_0.33")],
            [InlineKeyboardButton("0.50", callback_data="neg_0.50"), InlineKeyboardButton("1.0", callback_data="neg_1.0")],
        ]
    )
    text = f"✅ Timer: *{timer_val}s*\n\n➖ *Step 6/8: Negative Marking*\nचुनें या संख्या टाइप करें:"
    if edit:
        await message.edit_text(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await message.reply_text(text, parse_mode="Markdown", reply_markup=kb)
    return STATE_CUSTOM_NEGATIVE


async def handle_custom_negative_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_NEGATIVE
    await query.answer()
    neg_val = float((query.data or "neg_0").replace("neg_", ""))
    context.user_data.setdefault("quiz_draft", {})["negative_marking"] = neg_val
    return await _prompt_shuffle_questions(query.message, edit=True, neg_val=neg_val)


async def handle_custom_negative_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        neg_val = round(float((update.effective_message.text or "").strip()), 4)
        if neg_val < 0 or neg_val > 10:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("⚠️ कृपया 0 से 10 के बीच संख्या लिखें।")
        return STATE_CUSTOM_NEGATIVE
    context.user_data.setdefault("quiz_draft", {})["negative_marking"] = neg_val
    return await _prompt_shuffle_questions(update.effective_message, edit=False, neg_val=neg_val)


async def _prompt_shuffle_questions(message: Any, edit: bool, neg_val: float) -> int:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes", callback_data="shufq_yes"), InlineKeyboardButton("❌ No", callback_data="shufq_no")]])
    text = f"✅ Negative Marking: *-{neg_val}*\n\n🔀 *Step 7/8: Shuffle Questions?*"
    if edit:
        await message.edit_text(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await message.reply_text(text, parse_mode="Markdown", reply_markup=kb)
    return STATE_CUSTOM_SHUFFLE_Q


async def handle_custom_shuffle_q(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_SHUFFLE_Q
    await query.answer()
    shuffle_q = query.data == "shufq_yes"
    context.user_data.setdefault("quiz_draft", {})["shuffle_questions"] = shuffle_q

    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes", callback_data="shufopt_yes"), InlineKeyboardButton("❌ No", callback_data="shufopt_no")]])
    await query.edit_message_text(
        f"✅ Shuffle Questions: *{'Yes' if shuffle_q else 'No'}*\n\n🔀 *Step 8/8: Shuffle Options?*",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return STATE_CUSTOM_SHUFFLE_OPT


async def handle_custom_shuffle_opt_and_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return STATE_CUSTOM_SHUFFLE_OPT
    await query.answer()
    shuffle_opt = query.data == "shufopt_yes"

    draft = context.user_data.get("quiz_draft", {})
    user = update.effective_user
    user_id = user.id if user else 0

    quiz_doc: Dict[str, Any] = {
        "quiz_id": draft["quiz_id"],
        "title": draft["title"],
        "subject": draft.get("subject", "General"),
        "topic": draft.get("topic", "Mixed"),
        "timer": draft["timer"],
        "negative_marking": draft["negative_marking"],
        "shuffle_questions": draft["shuffle_questions"],
        "shuffle_options": shuffle_opt,
        "questions": draft["questions"],
        "created_by": user_id,
        "created_at": datetime.now(timezone.utc),
    }

    try:
        saved_id = await db.save_quiz(quiz_doc)
        q_count = len(quiz_doc["questions"])
        preset = await db.get_pdf_preset(user_id)

        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🎨 Customize Group PDF Notes Now", callback_data=f"dash:pdf:{saved_id}")],
                [InlineKeyboardButton("▶️ Start Live Quiz Now", callback_data=f"dash:start:{saved_id}")],
            ]
        )

        summary = (
            "🎉 *Quiz Successfully Created & Saved!*\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 *Quiz ID:* `{saved_id}`\n"
            f"🏷️ *Title:* {quiz_doc['title']}\n"
            f"📘 *Subject:* {quiz_doc['subject']} | *Topic:* {quiz_doc['topic']}\n"
            f"❓ *Questions:* {q_count} | ⏱️ *Timer:* {quiz_doc['timer']}s | ➖ *Neg:* -{quiz_doc['negative_marking']}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📄 *Post-Quiz Auto Explanation PDF Settings:*\n"
            f"   • Header: `{preset.get('header_text') or 'Default'}`\n"
            f"   • Watermark: `{'ON' if preset.get('watermark_enabled') else 'OFF'}`\n"
            "क्विज़ खत्म होते ही ग्रुप में कस्टम Explanation PDF + HTML और हर मेंबर को पर्सनल Wrong-Questions PDF अपने आप मिलेगी!"
        )
        await query.edit_message_text(summary, parse_mode="Markdown", reply_markup=kb)
    except Exception as exc:
        await query.edit_message_text(f"❌ Database error while saving quiz: {exc}")
    finally:
        context.user_data.pop("quiz_draft", None)
        context.user_data.pop("ai_params", None)
        gc.collect()

    return ConversationHandler.END


async def cancel_quiz_creation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    context.user_data.pop("quiz_draft", None)
    context.user_data.pop("ai_params", None)
    if os.path.exists(TEMP_PDF_PATH):
        try:
            os.remove(TEMP_PDF_PATH)
        except OSError:
            pass
    gc.collect()
    if update.effective_message:
        await update.effective_message.reply_text("❌ Quiz creation aborted.")
    return ConversationHandler.END


def build_quiz_creator_handler() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("create", create_quiz_start),
            CommandHandler("create_quiz", create_quiz_start),
            CallbackQueryHandler(create_quiz_from_dashboard_callback, pattern=r"^dash:create_quiz$"),
        ],
        states={
            STATE_SOURCE_SELECT: [
                CallbackQueryHandler(
                    handle_source_selection,
                    pattern=r"^(src_raw_text|src_spreadsheet|src_pdf|src_image|src_ai_gen|quiz_create_cancel)$",
                ),
            ],
            STATE_AWAIT_RAW_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_raw_text_input)],
            STATE_AWAIT_SPREADSHEET: [MessageHandler(filters.Document.ALL, handle_spreadsheet_input)],
            STATE_AWAIT_PDF_OR_LINK: [MessageHandler(filters.Document.PDF | (filters.TEXT & ~filters.COMMAND), handle_pdf_or_link_input)],
            STATE_AWAIT_IMAGE: [MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_image_input)],
            STATE_AI_EXAM_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_exam_name)],
            STATE_AI_SUBJECT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_subject)],
            STATE_AI_TOPIC: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_topic)],
            STATE_AI_DIFFICULTY: [CallbackQueryHandler(handle_ai_difficulty, pattern=r"^diff_")],
            STATE_AI_LANGUAGE: [CallbackQueryHandler(handle_ai_language, pattern=r"^lang_")],
            STATE_AI_COUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_count_and_generate)],
            STATE_CUSTOM_QUIZ_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_quiz_id)],
            STATE_CUSTOM_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_title)],
            STATE_CUSTOM_SUBJECT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_subject)],
            STATE_CUSTOM_TOPIC: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_topic)],
            STATE_CUSTOM_TIMER: [
                CallbackQueryHandler(handle_custom_timer_callback, pattern=r"^tmr_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_timer_text),
            ],
            STATE_CUSTOM_NEGATIVE: [
                CallbackQueryHandler(handle_custom_negative_callback, pattern=r"^neg_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_negative_text),
            ],
            STATE_CUSTOM_SHUFFLE_Q: [CallbackQueryHandler(handle_custom_shuffle_q, pattern=r"^shufq_")],
            STATE_CUSTOM_SHUFFLE_OPT: [CallbackQueryHandler(handle_custom_shuffle_opt_and_save, pattern=r"^shufopt_")],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_quiz_creation),
            CallbackQueryHandler(handle_source_selection, pattern=r"^quiz_create_cancel$"),
        ],
        name="quiz_creator_conversation",
        persistent=False,
        allow_reentry=True,
    )


def register_quiz_creator_handlers(application: Any, group: int = 0) -> None:
    application.add_handler(build_quiz_creator_handler(), group=group)
