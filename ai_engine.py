"""
ai_engine.py
Async Auto-Fallback AI Client (Gemini 4/3.x -> Groq Llama) with:
  - Dynamic model chain resolution (MongoDB bot_settings override -> config.py)
  - Live model discovery via google-genai SDK for /models admin command
  - Boundary-aware chunked extraction for 100-150+ Indian exam MCQs
  - Multimodal Vision 2-page batch MCQ extractor (clean UTF-8 Unicode Devanagari + 2-column reading order + cross-page overlap)
  - Support for Statement-based, Multi-statement, Assertion-Reason, Match-the-Following, and Bilingual MCQs
  - Topic-based exam MCQ generation & missing explanation enrichment
  - Gemini Vision OCR helper for scanned PDFs and screenshots
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

from google import genai
from google.genai import types as genai_types
from groq import AsyncGroq

from config import settings
from database import db

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str], Awaitable[None]]

# Strict schema returned by all extraction & generation methods:
# [{"q": "...", "options": ["A", "B", "C", "D"], "ans": 0, "exp": "..."}]

EXTRACTION_SYSTEM_PROMPT = """You are an elite Indian Competitive Exam (UPSC, BPSC, Bihar TRE/STET, SSC, State PCS, NEET, Railway) Question Extraction Engine.
Your job is to extract EVERY SINGLE multiple-choice question from the provided text with 100% fidelity and ZERO skipped questions.

STRICT RULES:
1. OUTPUT FORMAT: Return ONLY a valid JSON array of objects matching this exact schema:
   [{"q": "Full question text", "options": ["Option 1", "Option 2", "Option 3", "Option 4"], "ans": 0, "exp": "Concise accurate explanation"}]
   - "q": string (complete question text).
   - "options": array of 2 to 5 clean option strings (remove leading "(A)", "A.", "1)", "(क)" prefixes from each option).
   - "ans": integer 0-based index of the correct option (0=A, 1=B, 2=C, 3=D, 4=E). If the answer key is NOT present in the text, solve the question accurately using subject expertise and set the exact 0-based index.
   - "exp": string. Preserve the source explanation if provided. If missing, write a crisp, factual 1-2 line explanation in the SAME language as the question (Hindi if question is Hindi, English if English, bilingual if bilingual). Keep explanations concise (under 280 characters).
2. PRESERVE COMPLEX INDIAN EXAM FORMATS INSIDE "q" USING NEWLINES (\\n):
   - Statement-based / Multi-statement (1, 2, 3 / I, II, III): Keep the intro prompt, each numbered statement on its own line, and the concluding question ("उपरोक्त में से कौन सा कथन सही है?" / "Which of the statements given above is/are correct?").
   - Assertion-Reason (कथन और कारण): Format cleanly as:
     "कथन (A): ...\\nकारण (R): ..." or "Assertion (A): ...\\nReason (R): ..."
   - Match the Following (सही मिलान करें / List-I & List-II): Format cleanly with clear pairings using newlines, e.g.:
     "सूची-I को सूची-II से सुमेलित करें:\\nA. ... — 1. ...\\nB. ... — 2. ...\\nC. ... — 3. ...\\nD. ... — 4. ..."
     and keep the code options (e.g., "A-2, B-1, C-4, D-3") intact in "options".
3. LANGUAGE FIDELITY: Preserve exact UTF-8 Unicode Hindi (Devanagari), English, or Bilingual (`English / Hindi`) text without translating away the original language. Remove original question numbers ("Q.12", "12.", "प्रश्न 12") from the start of "q".
4. COMPLETENESS: Do NOT summarize, merge, or drop any question. Extract every single question in the chunk.
5. STRICT JSON ONLY: No markdown fences, no commentary, no intro/outro text. Return [] if the chunk contains zero questions."""

VISION_MCQ_SYSTEM_PROMPT = """You are an elite Indian Competitive Exam Book Vision Extraction Engine (Ghatna Chakra Purvalokan, Youth Competition Times, UPSC, BPSC, Bihar TRE/STET, SSC, State PCS, NEET).
You will receive 1 or 2 consecutive rendered PDF exam pages (plus an optional bottom-strip overlap image from the previous page).

STRICT RULES:
1. READING ORDER: On EVERY page, read the ENTIRE LEFT COLUMN from top to bottom first, then read the ENTIRE RIGHT COLUMN from top to bottom (for single-column pages, read top to bottom). Process pages in exact ascending order.
2. CLEAN UTF-8 UNICODE DEVANAGARI ONLY: Transcribe ALL Hindi text strictly in clean, accurate UTF-8 Unicode Devanagari (e.g., "निम्नलिखित में से कौन सा कथन सही है?"). NEVER output garbled legacy ASCII/Kruti Dev/Chanakya characters (such as "efvecve", "ceW", "keâ").
3. CROSS-COLUMN & CROSS-PAGE CONTINUITY:
   - If a question starts at the bottom of the left column and finishes at the top of the right column, merge it into ONE complete question.
   - If a question starts at the bottom of Page N and finishes at the top of Page N+1, merge it into ONE complete question.
   - If an Overlap Context Strip from the previous page is provided, use it ONLY to complete a question that spills onto the first main page; do NOT re-extract questions that already finished completely inside the overlap strip.
4. PRESERVE ALL COMPLEX INDIAN EXAM FORMATS INSIDE "q" USING NEWLINES (\\n):
   - Statement-based / Multi-statement (1, 2, 3 / I, II, III): Keep intro, all statements on separate lines, and the final question line.
   - Assertion-Reason (कथन और कारण): Format as "कथन (A): ...\\nकारण (R): ..." or "Assertion (A): ...\\nReason (R): ...".
   - Match the Following (सही मिलान करें / List-I & List-II): Format pairings clearly with newlines and preserve code options cleanly in "options".
   - Bilingual Questions/Options: Keep both English and Hindi cleanly (e.g., "English / हिंदी" for bilingual options or stacked lines for bilingual stems).
5. OUTPUT STRICT JSON ARRAY ONLY (no markdown, no commentary):
   [{"q": "Complete question text", "options": ["Option 1", "Option 2", "Option 3", "Option 4"], "ans": 0, "exp": "Explanation from book or crisp factual explanation"}]
   - Remove leading question numbers ("12.", "Q.12", "प्रश्न 12") from "q" and leading option labels ("(a)", "A.", "(क)") from "options".
   - "ans": exact 0-based integer index (0=A, 1=B, 2=C, 3=D, 4=E) taken from the printed answer key (e.g., "उत्तर-(b)" -> 1, "Ans. (c)" -> 2). If no printed key is visible, solve accurately using subject expertise.
   - "exp": Preserve the book's printed explanation cleanly in UTF-8 Unicode (summarized concisely under 350 chars if very long). If missing, write a crisp 1-2 line explanation in the same language.
6. COMPLETENESS: Extract EVERY SINGLE MCQ visible on the main pages without skipping any question. Return [] ONLY if no MCQs exist."""

GENERATION_SYSTEM_PROMPT = """You are an expert Indian Competitive Exam paper setter (UPSC, BPSC, Bihar TRE/STET, SSC, NEET, Railways).
Generate high-accuracy, exam-pattern multiple-choice questions strictly matching the user's topic, exam level, and language.

STRICT RULES:
1. Return ONLY a valid JSON array of objects with this exact schema:
   [{"q": "Question text", "options": ["Opt 1", "Opt 2", "Opt 3", "Opt 4"], "ans": 0, "exp": "Crisp factual explanation"}]
2. "options" must contain 4 distinct, plausible choices (no leading "A.", "(A)", "1)" prefixes).
3. "ans" MUST be the exact 0-based integer index (0, 1, 2, or 3) of the single undeniably correct option. Double-check factual accuracy before outputting.
4. "exp" MUST provide a crisp, accurate 1-2 sentence explanation (under 280 characters) in the requested language.
5. Include a realistic mix of direct conceptual, statement-based, assertion-reason, and match-the-following questions when appropriate for the exam level.
6. Never duplicate questions. Output pure JSON array only—no markdown wrappers or commentary."""

EXPLANATION_ENRICH_SYSTEM_PROMPT = """You are a factual academic subject expert.
You will receive a JSON array of MCQs formatted as [{"id": 0, "q": "...", "options": [...], "ans": 0}].
For each item, write a crisp, accurate 1-2 sentence explanation (max 260 characters) justifying why options[ans] is correct.
Match the language of each question (Hindi for Hindi questions, English for English, Bilingual Hindi+English if requested).
Return ONLY a valid JSON array: [{"id": 0, "exp": "..."}]. No markdown or extra text."""

VISION_OCR_PROMPT = """Transcribe ALL readable text from this exam page/image accurately in exact human reading order (top-to-bottom; if two columns exist, finish the ENTIRE LEFT COLUMN from top to bottom first, then the ENTIRE RIGHT COLUMN from top to bottom).
RULES:
1. Transcribe ALL Hindi strictly in clean UTF-8 Unicode Devanagari (NEVER garbled ASCII or legacy Kruti Dev/Chanakya characters).
2. Preserve all English, numbers, mathematical symbols, Assertion-Reason labels, numbered statements (1, 2, 3), Match-the-Following lists, options (A/B/C/D), bilingual English/Hindi text, answer keys, and explanations verbatim.
3. Do NOT add commentary or omit any question.
4. Output plain UTF-8 text only."""


# Regex patterns to detect clean question boundaries for smart text chunking
QUESTION_BOUNDARY_RE = re.compile(
    r"(?m)^(?=(?:\s*(?:Q(?:uestion)?\.?\s*\d+|\d{1,4}\s*[\.\)\:\-]|प्रश्न\s*\d+|\(\d{1,4}\))\s+\S))"
)

OPTION_PREFIX_RE = re.compile(
    r"^\s*(?:\(?[A-Ea-e1-5क-ङ]\)|[A-Ea-e1-5क-ङ][\.\:\-\)])\s+"
)

LEADING_QNUM_RE = re.compile(
    r"^\s*(?:Q(?:uestion)?\.?\s*\d+|प्रश्न\s*(?:सं\.|संख्या)?\s*\d+|\d{1,4}\s*[\.\)\:\-])\s*",
    re.IGNORECASE,
)

ANSWER_LETTER_MAP: dict[str, int] = {
    "a": 0,
    "b": 1,
    "c": 2,
    "d": 3,
    "e": 4,
    "क": 0,
    "ख": 1,
    "ग": 2,
    "घ": 3,
    "ङ": 4,
    "अ": 0,
    "ब": 1,
    "स": 2,
    "द": 3,
}


class AIProviderError(RuntimeError):
    """Raised when every configured Gemini and Groq model fails."""


@dataclass(slots=True)
class AIResponse:
    text: str
    provider: str
    model: str


def _dedupe_models(models: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for item in models:
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


def _question_signature(q_text: str) -> str:
    """Unicode-safe deduplication signature preserving Devanagari letters & matras."""
    return re.sub(r"[^\w\u0900-\u097f]+", "", str(q_text or "").lower())[:160]


def _clean_option_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "").strip())
    cleaned = OPTION_PREFIX_RE.sub("", cleaned).strip()
    return cleaned


def _parse_answer_index(raw_ans: Any, options: list[str]) -> int:
    """Resolve raw answer (int, letter, Hindi letter, 1-based digit, or text match) to 0-based index."""
    max_idx = max(0, len(options) - 1)

    if isinstance(raw_ans, bool):
        return 0

    if isinstance(raw_ans, (int, float)):
        idx = int(raw_ans)
        if 0 <= idx <= max_idx:
            return idx
        if 1 <= idx <= len(options):
            return idx - 1
        return 0

    s = str(raw_ans or "").strip()
    if not s:
        return 0

    s_clean = re.sub(r"^(?:ans(?:wer)?|correct|उत्तर)\s*[\:\-\.]*\s*", "", s, flags=re.IGNORECASE).strip()
    s_clean = re.sub(r"^(?:option|विकल्प)\s*", "", s_clean, flags=re.IGNORECASE).strip()
    s_token = s_clean.strip("()[]{}.,:; ").lower()

    if s_token in ANSWER_LETTER_MAP:
        idx = ANSWER_LETTER_MAP[s_token]
        return idx if 0 <= idx <= max_idx else 0

    if s_token.isdigit():
        num = int(s_token)
        if 0 <= num <= max_idx:
            return num
        if 1 <= num <= len(options):
            return num - 1

    m = re.match(r"^\(?([a-eक-ङ])\)?[\.\)\:\-\s]", s_clean, flags=re.IGNORECASE)
    if m:
        idx = ANSWER_LETTER_MAP.get(m.group(1).lower(), 0)
        if 0 <= idx <= max_idx:
            return idx

    s_lower = s_clean.lower()
    for i, opt in enumerate(options):
        if opt.lower() == s_lower:
            return i

    return 0


def _strip_json_fences(raw_text: str) -> str:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json|JSON)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _salvage_json_objects(raw_text: str) -> list[dict[str, Any]]:
    """
    Fault-tolerant JSON array parser.
    1. Attempts standard json.loads on cleaned text or extracted [...] / {...} slice.
    2. If truncated mid-response (e.g., max_tokens hit on 100+ questions),
       recovers every complete JSON object using json.JSONDecoder.raw_decode.
    """
    cleaned = _strip_json_fences(raw_text)
    if not cleaned:
        return []

    def _unwrap(parsed: Any) -> list[dict[str, Any]]:
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
        if isinstance(parsed, dict):
            for key in ("questions", "items", "data", "mcqs", "results"):
                val = parsed.get(key)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
            if "q" in parsed or "question" in parsed:
                return [parsed]
        return []

    try:
        return _unwrap(json.loads(cleaned))
    except json.JSONDecodeError:
        pass

    arr_start = cleaned.find("[")
    arr_end = cleaned.rfind("]")
    if arr_start != -1 and arr_end > arr_start:
        try:
            return _unwrap(json.loads(cleaned[arr_start : arr_end + 1]))
        except json.JSONDecodeError:
            pass

    repaired = re.sub(r",\s*([\]}])", r"\1", cleaned)
    if arr_start != -1:
        slice_str = repaired[arr_start : arr_end + 1] if arr_end > arr_start else repaired[arr_start:]
        try:
            return _unwrap(json.loads(slice_str))
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    salvaged: list[dict[str, Any]] = []
    idx = 0
    length = len(repaired)
    while idx < length:
        brace_pos = repaired.find("{", idx)
        if brace_pos == -1:
            break
        try:
            obj, end_pos = decoder.raw_decode(repaired, brace_pos)
            if isinstance(obj, dict):
                salvaged.append(obj)
            idx = end_pos
        except json.JSONDecodeError:
            idx = brace_pos + 1

    return salvaged


def normalize_extracted_questions(raw_items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Enforce strict schema:
      [{"q": "...", "options": ["A", "B", "C", "D"], "ans": 0, "exp": "..."}]
    and drop malformed entries without losing valid questions.
    """
    result: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue

        raw_q = item.get("q") or item.get("question") or item.get("stem") or ""
        q_text = LEADING_QNUM_RE.sub("", str(raw_q).strip()).strip()
        q_text = re.sub(r"\n{3,}", "\n\n", q_text)
        if not q_text:
            continue

        raw_opts = item.get("options") or item.get("choices") or []
        if isinstance(raw_opts, dict):
            ordered_keys = sorted(raw_opts.keys(), key=lambda k: str(k))
            raw_opts = [raw_opts[k] for k in ordered_keys]

        options: list[str] = []
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                cleaned_opt = _clean_option_text(str(opt))
                if cleaned_opt:
                    options.append(cleaned_opt)

        if len(options) < 2:
            continue

        options = options[:10]

        raw_ans = item.get("ans")
        if raw_ans is None:
            raw_ans = item.get("correct_index", item.get("answer", item.get("correct", 0)))
        ans_idx = _parse_answer_index(raw_ans, options)

        raw_exp = item.get("exp") or item.get("explanation") or ""
        exp_text = re.sub(r"\s+", " ", str(raw_exp).strip())

        result.append(
            {
                "q": q_text,
                "options": options,
                "ans": ans_idx,
                "exp": exp_text,
            }
        )
    return result


def to_db_questions(items: Sequence[dict[str, Any]], *, subject: str = "", topic: str = "") -> list[dict[str, Any]]:
    """
    Convert strict AI schema (q, options, ans, exp) into database.py's quiz schema
    (question, options, correct_index, explanation, subject, topic).
    """
    db_ready: list[dict[str, Any]] = []
    for item in items:
        q_text = str(item.get("q") or item.get("question") or "").strip()
        options = list(item.get("options") or [])
        if not q_text or len(options) < 2:
            continue
        ans = int(item.get("ans", item.get("correct_index", 0)))
        exp = str(item.get("exp") or item.get("explanation") or "").strip()
        db_ready.append(
            {
                "question": q_text,
                "options": options,
                "correct_index": ans,
                "explanation": exp,
                "subject": subject or str(item.get("subject", "")).strip(),
                "topic": topic or str(item.get("topic", "")).strip(),
            }
        )
    return db_ready


def split_text_into_smart_chunks(
    text: str,
    *,
    max_chars: int = 8500,
    max_questions_per_chunk: int = 18,
) -> list[str]:
    """
    Split large documents (100-150+ questions) cleanly along question boundaries
    so no question or option block is sliced in half.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    if len(normalized) <= max_chars:
        return [normalized]

    segments = [seg.strip() for seg in QUESTION_BOUNDARY_RE.split(normalized) if seg.strip()]

    if len(segments) <= 1:
        segments = [seg.strip() for seg in re.split(r"\n{2,}", normalized) if seg.strip()]

    chunks: list[str] = []
    current_parts: list[str] = []
    current_len = 0

    for seg in segments:
        if len(seg) > max_chars:
            if current_parts:
                chunks.append("\n\n".join(current_parts))
                current_parts = []
                current_len = 0
            lines = seg.split("\n")
            buf: list[str] = []
            buf_len = 0
            for line in lines:
                if buf and buf_len + len(line) + 1 > max_chars:
                    chunks.append("\n".join(buf))
                    buf = [line]
                    buf_len = len(line)
                else:
                    buf.append(line)
                    buf_len += len(line) + 1
            if buf:
                chunks.append("\n".join(buf))
            continue

        would_exceed_chars = current_parts and (current_len + len(seg) + 2 > max_chars)
        would_exceed_count = len(current_parts) >= max_questions_per_chunk
        if would_exceed_chars or would_exceed_count:
            chunks.append("\n\n".join(current_parts))
            current_parts = [seg]
            current_len = len(seg)
        else:
            current_parts.append(seg)
            current_len += len(seg) + 2

    if current_parts:
        chunks.append("\n\n".join(current_parts))

    return chunks


class AIEngine:
    """
    Production Async Auto-Fallback AI Client.
    Failover chain:
      Gemini Primary -> Gemini Secondary/Lite -> Groq Primary -> Groq Fallback
    Dynamically respects live model overrides stored in MongoDB `bot_settings`.
    """

    def __init__(self) -> None:
        self._gemini_client: genai.Client | None = None
        self._groq_client: AsyncGroq | None = None
        self._last_provider_used: str = "none"

    @property
    def last_provider_used(self) -> str:
        return self._last_provider_used

    def _get_gemini_client(self) -> genai.Client | None:
        if not settings.GEMINI_API_KEY:
            return None
        if self._gemini_client is None:
            self._gemini_client = genai.Client(api_key=settings.GEMINI_API_KEY)
        return self._gemini_client

    def _get_groq_client(self) -> AsyncGroq | None:
        if not settings.GROQ_API_KEY:
            return None
        if self._groq_client is None:
            self._groq_client = AsyncGroq(
                api_key=settings.GROQ_API_KEY,
                timeout=settings.AI_TIMEOUT_SEC,
                max_retries=1,
            )
        return self._groq_client

    async def close(self) -> None:
        """Close underlying async HTTP sessions cleanly on shutdown."""
        if self._groq_client is not None:
            try:
                await self._groq_client.close()
            except Exception as exc:
                logger.debug("Error closing Groq client: %s", exc)
            self._groq_client = None
        if self._gemini_client is not None:
            try:
                close_fn = getattr(self._gemini_client, "close", None)
                if callable(close_fn):
                    close_fn()
            except Exception as exc:
                logger.debug("Error closing Gemini client: %s", exc)
            self._gemini_client = None

    async def _resolve_chains(self) -> tuple[str, list[str], list[str]]:
        """Fetch live provider & model chains from MongoDB, falling back to config.py."""
        provider = "auto"
        gemini_models = list(settings.GEMINI_MODEL_CHAIN)
        groq_models = list(settings.GROQ_MODEL_CHAIN)

        if db.is_connected:
            try:
                effective = await db.get_effective_ai_models()
                provider = str(effective.get("active_ai_provider", "auto")).lower()
                if effective.get("gemini_models"):
                    gemini_models = list(effective["gemini_models"])
                if effective.get("groq_models"):
                    groq_models = list(effective["groq_models"])
            except Exception as exc:
                logger.warning("Failed to fetch DB AI overrides, using config defaults: %s", exc)

        return provider, _dedupe_models(gemini_models), _dedupe_models(groq_models)

    # =========================================================================
    # LIVE MODEL DISCOVERY (/models COMMAND)
    # =========================================================================

    async def list_available_models(self, include_groq: bool = True) -> dict[str, Any]:
        """
        Query live active model IDs via google-genai SDK (and Groq if configured)
        so the Owner can run `/models` in Telegram and dynamically switch models in MongoDB.
        """
        gemini_live: list[str] = []
        groq_live: list[str] = []
        errors: list[str] = []

        gemini_client = self._get_gemini_client()
        if gemini_client is not None:
            try:
                pager = await asyncio.wait_for(
                    gemini_client.aio.models.list(),
                    timeout=settings.HTTP_TIMEOUT_SEC,
                )
                async for model in pager:
                    raw_name = getattr(model, "name", "") or ""
                    model_id = raw_name.removeprefix("models/").strip()
                    if not model_id:
                        continue
                    supported = getattr(model, "supported_actions", None) or getattr(
                        model, "supported_generation_methods", None
                    )
                    if supported:
                        actions_lower = {str(a).lower() for a in supported}
                        if "generatecontent" not in actions_lower and "generate_content" not in actions_lower:
                            continue
                    if "gemini" in model_id.lower() and "embedding" not in model_id.lower():
                        gemini_live.append(model_id)
                gemini_live = sorted(set(gemini_live), reverse=True)
            except Exception as exc:
                logger.warning("Failed to list Gemini models: %s", exc)
                errors.append(f"Gemini list error: {exc}")
        else:
            errors.append("GEMINI_API_KEY is not configured.")

        if include_groq:
            groq_client = self._get_groq_client()
            if groq_client is not None:
                try:
                    resp = await asyncio.wait_for(
                        groq_client.models.list(),
                        timeout=settings.HTTP_TIMEOUT_SEC,
                    )
                    for m in getattr(resp, "data", []) or []:
                        mid = str(getattr(m, "id", "")).strip()
                        if mid and not any(skip in mid.lower() for skip in ("whisper", "tts", "guard", "embed")):
                            groq_live.append(mid)
                    groq_live = sorted(set(groq_live), reverse=True)
                except Exception as exc:
                    logger.warning("Failed to list Groq models: %s", exc)
                    errors.append(f"Groq list error: {exc}")

        active_provider, active_gemini, active_groq = await self._resolve_chains()
        return {
            "active_provider": active_provider,
            "active_gemini_chain": active_gemini,
            "active_groq_chain": active_groq,
            "gemini_models": gemini_live,
            "groq_models": groq_live,
            "errors": errors,
        }

    # =========================================================================
    # CORE AUTO-FALLBACK COMPLETION ENGINE
    # =========================================================================

    def _extract_gemini_response_text(self, response: Any) -> str:
        text = getattr(response, "text", None)
        if not text:
            candidates = getattr(response, "candidates", None) or []
            parts_text: list[str] = []
            for cand in candidates:
                content = getattr(cand, "content", None)
                for part in getattr(content, "parts", None) or []:
                    if getattr(part, "text", None):
                        parts_text.append(part.text)
            text = "\n".join(parts_text).strip()
        return str(text or "").strip()

    async def _call_gemini_text(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        expect_json: bool = True,
        temperature: float = 0.2,
        max_output_tokens: int = 8192,
    ) -> str:
        client = self._get_gemini_client()
        if client is None:
            raise RuntimeError("GEMINI_API_KEY is not set.")

        config_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "temperature": temperature,
            "max_output_tokens": max_output_tokens,
        }
        if expect_json:
            config_kwargs["response_mime_type"] = "application/json"

        gen_config = genai_types.GenerateContentConfig(**config_kwargs)

        response = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model,
                contents=user_prompt,
                config=gen_config,
            ),
            timeout=settings.AI_TIMEOUT_SEC,
        )

        text = self._extract_gemini_response_text(response)
        if not text:
            raise RuntimeError(f"Gemini model '{model}' returned an empty response.")
        return text

    async def _call_groq_text(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        expect_json: bool = True,
        temperature: float = 0.2,
        max_output_tokens: int = 8192,
    ) -> str:
        client = self._get_groq_client()
        if client is None:
            raise RuntimeError("GROQ_API_KEY is not set.")

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": min(max_output_tokens, 8192) if expect_json else min(max_output_tokens, 4096),
        }

        response = await asyncio.wait_for(
            client.chat.completions.create(**kwargs),
            timeout=settings.AI_TIMEOUT_SEC,
        )
        choices = getattr(response, "choices", None) or []
        if not choices or not getattr(choices[0].message, "content", None):
            raise RuntimeError(f"Groq model '{model}' returned an empty response.")
        return str(choices[0].message.content).strip()

    async def generate_with_fallback(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        expect_json: bool = True,
        temperature: float = 0.2,
        max_output_tokens: int = 8192,
        prefer_provider: str | None = None,
    ) -> AIResponse:
        """
        Execute completion through the full dynamic fallback chain:
        Gemini Primary -> Gemini Secondary/Lite -> Groq Primary -> Groq Fallback.
        Optional `prefer_provider="groq"` lets OCR fallback routes try Groq first
        when Gemini Vision has already failed/hit quota, while preserving fallback safety.
        """
        active_provider, gemini_chain, groq_chain = await self._resolve_chains()

        attempt_plan: list[tuple[str, str]] = []
        if prefer_provider == "groq":
            attempt_plan.extend(("groq", m) for m in groq_chain)
            if active_provider != "groq":
                attempt_plan.extend(("gemini", m) for m in gemini_chain)
        elif active_provider == "gemini":
            attempt_plan.extend(("gemini", m) for m in gemini_chain)
        elif active_provider == "groq":
            attempt_plan.extend(("groq", m) for m in groq_chain)
        else:
            attempt_plan.extend(("gemini", m) for m in gemini_chain)
            attempt_plan.extend(("groq", m) for m in groq_chain)

        errors: list[str] = []
        for provider, model in attempt_plan:
            if provider == "gemini" and not settings.GEMINI_API_KEY:
                continue
            if provider == "groq" and not settings.GROQ_API_KEY:
                continue

            try:
                if provider == "gemini":
                    text = await self._call_gemini_text(
                        model=model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        expect_json=expect_json,
                        temperature=temperature,
                        max_output_tokens=max_output_tokens,
                    )
                else:
                    text = await self._call_groq_text(
                        model=model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        expect_json=expect_json,
                        temperature=temperature,
                        max_output_tokens=max_output_tokens,
                    )

                self._last_provider_used = f"{provider}:{model}"
                return AIResponse(text=text, provider=provider, model=model)

            except Exception as exc:
                err_msg = f"{provider}/{model}: {type(exc).__name__}: {exc}"
                logger.warning("AI fallback triggered -> %s", err_msg)
                errors.append(err_msg)
                if "429" in str(exc) or "rate" in str(exc).lower() or "quota" in str(exc).lower():
                    await asyncio.sleep(0.6)
                continue

        raise AIProviderError(
            "All configured AI models failed. Errors:\n" + "\n".join(errors or ["No API keys configured."])
        )

    # =========================================================================
    # GEMINI MULTIMODAL VISION (SINGLE IMAGE OCR + 2-PAGE BATCH MCQ EXTRACTOR)
    # =========================================================================

    async def extract_text_from_image_bytes(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/png",
        custom_prompt: str | None = None,
    ) -> tuple[str, str]:
        """
        Transcribe text from an image/scanned page using Gemini Vision across
        the configured Gemini fallback chain.
        Returns (extracted_text, model_used).
        """
        client = self._get_gemini_client()
        if client is None:
            raise AIProviderError("GEMINI_API_KEY is not configured for Vision OCR.")

        _, gemini_chain, _ = await self._resolve_chains()
        prompt = custom_prompt or VISION_OCR_PROMPT
        image_part = genai_types.Part.from_bytes(data=image_bytes, mime_type=mime_type)

        errors: list[str] = []
        for model in gemini_chain:
            try:
                response = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=model,
                        contents=[image_part, prompt],
                        config=genai_types.GenerateContentConfig(
                            temperature=0.0,
                            max_output_tokens=8192,
                        ),
                    ),
                    timeout=settings.AI_TIMEOUT_SEC,
                )
                text = self._extract_gemini_response_text(response)
                if text:
                    self._last_provider_used = f"gemini-vision:{model}"
                    return text, model
                raise RuntimeError("Empty Vision OCR response")
            except Exception as exc:
                logger.warning("Gemini Vision fallback on %s: %s", model, exc)
                errors.append(f"{model}: {exc}")
                if "429" in str(exc) or "rate" in str(exc).lower() or "quota" in str(exc).lower():
                    await asyncio.sleep(0.6)
                continue

        raise AIProviderError("Gemini Vision failed across all models: " + "; ".join(errors))

    async def extract_questions_from_page_images(
        self,
        pages: Sequence[tuple[int, bytes]],
        *,
        overlap_strip_bytes: bytes | None = None,
        overlap_page_num: int | None = None,
        mime_type: str = "image/png",
        language_hint: str = "preserve_original",
    ) -> tuple[list[dict[str, Any]], str]:
        """
        Multimodal Vision MCQ extractor for 1-2 consecutive rendered PDF pages
        (180-200 DPI) with an optional bottom-strip overlap image from the previous page
        so questions split across column or page boundaries are never lost.
        Returns (normalized_questions, model_used).
        Raises AIProviderError when all Gemini Vision models fail/hit quota so caller
        can automatically fall back to OCR_API_KEY -> Groq.
        """
        client = self._get_gemini_client()
        if client is None:
            raise AIProviderError("GEMINI_API_KEY is not configured for Multimodal Vision.")
        if not pages:
            return [], "none"

        active_provider, gemini_chain, _ = await self._resolve_chains()
        if active_provider == "groq":
            raise AIProviderError("Active AI provider is locked to Groq; bypassing Gemini Vision.")

        contents: list[Any] = []
        page_nums = [int(pnum) for pnum, _ in pages]

        if overlap_strip_bytes:
            prev_label = f"Page {overlap_page_num}" if overlap_page_num is not None else "the previous page"
            contents.append(
                f"OVERLAP CONTEXT STRIP (bottom section of {prev_label} ONLY — use this solely to "
                f"complete any question that starts here and continues onto Page {page_nums[0]}; "
                "do NOT re-extract questions that already finished completely inside this strip):"
            )
            contents.append(genai_types.Part.from_bytes(data=overlap_strip_bytes, mime_type=mime_type))

        for page_num, img_bytes in pages:
            contents.append(
                f"MAIN EXAM PAGE {page_num} — Read Left Column top-to-bottom first, then Right Column top-to-bottom:"
            )
            contents.append(genai_types.Part.from_bytes(data=img_bytes, mime_type=mime_type))

        contents.append(
            f"Language preference: {language_hint}.\n"
            f"Pages in this batch: {', '.join(str(p) for p in page_nums)}.\n"
            "Extract EVERY multiple-choice question from the MAIN EXAM PAGE image(s) into the strict JSON array schema.\n"
            "Transcribe ALL Hindi strictly in clean UTF-8 Unicode Devanagari (never garbled ASCII).\n"
            "Preserve Statement-based, Multi-statement (1, 2, 3), Assertion-Reason, Match-the-Following, "
            "and Bilingual (English / Hindi) options cleanly. Return ONLY the JSON array."
        )

        vision_timeout = max(settings.AI_TIMEOUT_SEC, 90.0)
        errors: list[str] = []

        for model in gemini_chain:
            try:
                response = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=model,
                        contents=contents,
                        config=genai_types.GenerateContentConfig(
                            system_instruction=VISION_MCQ_SYSTEM_PROMPT,
                            temperature=0.05,
                            max_output_tokens=8192,
                            response_mime_type="application/json",
                        ),
                    ),
                    timeout=vision_timeout,
                )
                raw_text = self._extract_gemini_response_text(response)
                if not raw_text:
                    raise RuntimeError(f"Empty Multimodal Vision response from '{model}'")

                parsed_raw = _salvage_json_objects(raw_text)
                normalized = normalize_extracted_questions(parsed_raw)
                self._last_provider_used = f"gemini-vision:{model}"
                logger.info(
                    "Gemini Vision (%s) extracted %d MCQs from page(s) %s",
                    model,
                    len(normalized),
                    page_nums,
                )
                return normalized, model
            except Exception as exc:
                err_msg = f"gemini-vision/{model}: {type(exc).__name__}: {exc}"
                logger.warning("Gemini Vision MCQ batch fallback -> %s", err_msg)
                errors.append(err_msg)
                if "429" in str(exc) or "rate" in str(exc).lower() or "quota" in str(exc).lower():
                    await asyncio.sleep(0.8)
                continue

        raise AIProviderError("Gemini Multimodal Vision failed across all models: " + "; ".join(errors))

    # =========================================================================
    # UNIVERSAL QUESTION EXTRACTION (100 - 150+ QUESTIONS IN CHUNKS)
    # =========================================================================

    async def extract_questions_from_text(
        self,
        raw_text: str,
        *,
        language_hint: str = "preserve_original",
        generate_missing_exp: bool = True,
        chunk_max_chars: int = 8500,
        max_questions_per_chunk: int = 18,
        concurrency: int = 2,
        progress_cb: ProgressCallback | None = None,
        prefer_provider: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Extract 100 to 150+ complex Indian exam MCQs reliably in ordered chunks.
        Returns strict schema:
          [{"q": "...", "options": ["A", "B", "C", "D"], "ans": 0, "exp": "..."}]
        """
        chunks = split_text_into_smart_chunks(
            raw_text,
            max_chars=chunk_max_chars,
            max_questions_per_chunk=max_questions_per_chunk,
        )
        if not chunks:
            return []

        total_chunks = len(chunks)
        semaphore = asyncio.Semaphore(max(1, min(concurrency, 3)))
        chunk_results: list[list[dict[str, Any]]] = [[] for _ in range(total_chunks)]
        completed_count = 0

        async def _process_chunk(index: int, chunk_text: str) -> None:
            nonlocal completed_count
            async with semaphore:
                user_prompt = (
                    f"Language preference: {language_hint}.\n"
                    f"Chunk {index + 1} of {total_chunks}.\n"
                    "Extract ALL multiple-choice questions from the text below into the strict JSON array schema.\n"
                    "Keep every Statement, Multi-Statement (1,2,3), Assertion-Reason, and Match-the-Following block complete.\n\n"
                    f"--- SOURCE TEXT START ---\n{chunk_text}\n--- SOURCE TEXT END ---"
                )
                try:
                    ai_resp = await self.generate_with_fallback(
                        system_prompt=EXTRACTION_SYSTEM_PROMPT,
                        user_prompt=user_prompt,
                        expect_json=True,
                        temperature=0.1,
                        max_output_tokens=8192,
                        prefer_provider=prefer_provider,
                    )
                    parsed_raw = _salvage_json_objects(ai_resp.text)
                    normalized = normalize_extracted_questions(parsed_raw)
                    chunk_results[index] = normalized
                    logger.info(
                        "Chunk %d/%d extracted %d questions via %s:%s",
                        index + 1,
                        total_chunks,
                        len(normalized),
                        ai_resp.provider,
                        ai_resp.model,
                    )
                except Exception as exc:
                    logger.error("Failed extracting chunk %d/%d: %s", index + 1, total_chunks, exc)
                    chunk_results[index] = []

                completed_count += 1
                if progress_cb is not None:
                    try:
                        await progress_cb(f"Processed chunk {completed_count}/{total_chunks}...")
                    except Exception:
                        pass

        await asyncio.gather(*(_process_chunk(i, c) for i, c in enumerate(chunks)))

        merged: list[dict[str, Any]] = []
        seen_signatures: set[str] = set()
        for batch in chunk_results:
            for item in batch:
                sig = _question_signature(item["q"])
                if sig and sig in seen_signatures:
                    continue
                if sig:
                    seen_signatures.add(sig)
                merged.append(item)

        if generate_missing_exp and merged:
            merged = await self.enrich_missing_explanations(
                merged,
                language_hint=language_hint,
                prefer_provider=prefer_provider,
            )

        return merged

    # =========================================================================
    # TOPIC-BASED EXAM QUESTION GENERATOR
    # =========================================================================

    async def generate_questions_from_topic(
        self,
        *,
        topic: str,
        count: int = 20,
        subject: str = "General Studies",
        exam_pattern: str = "BPSC / UPSC / Bihar TRE & STET",
        language: str = "Bilingual (Hindi & English)",
        difficulty: str = "Moderate to Hard",
        include_complex_types: bool = True,
        progress_cb: ProgressCallback | None = None,
    ) -> list[dict[str, Any]]:
        """
        Generate exam-pattern MCQs from a topic prompt in safe batches (supports 5 to 150+ Qs).
        Returns strict schema:
          [{"q": "...", "options": ["A", "B", "C", "D"], "ans": 0, "exp": "..."}]
        """
        target_count = max(1, min(int(count), 150))
        batch_size = 20
        collected: list[dict[str, Any]] = []
        seen_sigs: set[str] = set()

        max_rounds = (target_count // batch_size) + 3
        round_num = 0

        while len(collected) < target_count and round_num < max_rounds:
            round_num += 1
            remaining = target_count - len(collected)
            ask_now = min(batch_size, remaining)

            avoid_titles = [q["q"][:85] for q in collected[-25:]]
            avoid_block = (
                "\nDO NOT repeat or closely paraphrase any of these already generated questions:\n- "
                + "\n- ".join(avoid_titles)
                if avoid_titles
                else ""
            )

            complex_note = (
                "Include a balanced mix of conceptual MCQs, multi-statement (1, 2, 3), "
                "Assertion-Reason (कथन-कारण), and Match-the-Following questions."
                if include_complex_types
                else "Focus on crisp, single-best-answer conceptual and factual MCQs."
            )

            user_prompt = (
                f"Generate exactly {ask_now} unique, high-accuracy multiple-choice questions.\n"
                f"Subject: {subject}\n"
                f"Topic: {topic}\n"
                f"Exam Pattern: {exam_pattern}\n"
                f"Difficulty: {difficulty}\n"
                f"Language: {language}\n"
                f"Format guidance: {complex_note}\n"
                "Return ONLY the strict JSON array: "
                '[{"q": "...", "options": ["...", "...", "...", "..."], "ans": 0, "exp": "..."}]'
                f"{avoid_block}"
            )

            ai_resp = await self.generate_with_fallback(
                system_prompt=GENERATION_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                expect_json=True,
                temperature=0.35,
                max_output_tokens=8192,
            )

            batch = normalize_extracted_questions(_salvage_json_objects(ai_resp.text))
            added_in_round = 0
            for item in batch:
                sig = _question_signature(item["q"])
                if sig and sig in seen_sigs:
                    continue
                if sig:
                    seen_sigs.add(sig)
                collected.append(item)
                added_in_round += 1
                if len(collected) >= target_count:
                    break

            if progress_cb is not None:
                try:
                    await progress_cb(f"Generated {len(collected)}/{target_count} questions...")
                except Exception:
                    pass

            if added_in_round == 0:
                break

        return collected[:target_count]

    # =========================================================================
    # CRISP EXPLANATION ENRICHMENT FOR MISSING EXPLANATIONS
    # =========================================================================

    async def enrich_missing_explanations(
        self,
        questions: list[dict[str, Any]],
        *,
        language_hint: str = "same_as_question",
        batch_size: int = 20,
        prefer_provider: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Fill crisp explanations ONLY for questions whose `exp` field is blank or < 8 chars.
        Never overwrites existing explanations.
        """
        missing_indices = [
            idx for idx, item in enumerate(questions) if len(str(item.get("exp", "")).strip()) < 8
        ]
        if not missing_indices:
            return questions

        for start in range(0, len(missing_indices), batch_size):
            batch_ids = missing_indices[start : start + batch_size]
            payload = [
                {
                    "id": idx,
                    "q": questions[idx]["q"],
                    "options": questions[idx]["options"],
                    "ans": questions[idx]["ans"],
                }
                for idx in batch_ids
            ]

            user_prompt = (
                f"Language instruction: {language_hint}.\n"
                "Generate concise explanations for these MCQs and return JSON array "
                '[{"id": <int>, "exp": "<string>"}]:\n'
                f"{json.dumps(payload, ensure_ascii=False)}"
            )

            try:
                ai_resp = await self.generate_with_fallback(
                    system_prompt=EXPLANATION_ENRICH_SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    expect_json=True,
                    temperature=0.15,
                    max_output_tokens=4096,
                    prefer_provider=prefer_provider,
                )
                objs = _salvage_json_objects(ai_resp.text)
                for obj in objs:
                    try:
                        qid = int(obj["id"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    exp = str(obj.get("exp") or obj.get("explanation") or "").strip()
                    if exp and 0 <= qid < len(questions):
                        questions[qid]["exp"] = re.sub(r"\s+", " ", exp)
            except Exception as exc:
                logger.warning("Explanation enrichment batch failed (non-fatal): %s", exc)
                continue

        return questions


# Module-level singleton shared across file_parser, handlers, and web_app
ai_engine: AIEngine = AIEngine()
