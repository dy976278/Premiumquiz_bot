"""
web_app/server.py
Production FastAPI backend for the Telegram CBT Quiz Mini App.

Features:
  - GET  /health                  -> {"status": "alive"} for 24x7 keep-alive monitors
  - GET  /app (and /)             -> Serves web_app/index.html
  - HTTP Middleware               -> Telegram WebApp initData HMAC-SHA256 verification
  - GET  /api/quizzes             -> List available active quizzes for Mini App picker
  - GET  /api/quiz/{quiz_id}      -> Fetch full quiz OR wrong/skipped subset (?mode=wrong&user_id=...)
  - POST /api/submit              -> Authoritative CBT grading & MongoDB user_attempts persistence
  - POST /api/send_revision_pdf   -> Generates Personal Revision Notes PDF and sends to user via Bot
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError

from config import settings
from database import db
from utils.pdf_maker import generate_personal_revision_pdf

logger = logging.getLogger(__name__)

WEB_APP_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = WEB_APP_DIR / "index.html"

# Injected cleanly from main.py at startup (prevents any circular import)
_bot_instance: Any | None = None


def set_bot_instance(bot: Any | None) -> None:
    """Attach or clear the running python-telegram-bot Bot instance."""
    global _bot_instance
    _bot_instance = bot
    app.state.bot = bot


def get_bot_instance() -> Any | None:
    """Retrieve the active Bot instance if initialized."""
    return _bot_instance or getattr(app.state, "bot", None)


# =============================================================================
# TELEGRAM WEBAPP initData HMAC-SHA256 VERIFIER
# =============================================================================

class InitDataVerificationError(ValueError):
    """Raised when Telegram WebApp initData is missing, tampered, or expired."""


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_sec: int = 86400,
) -> dict[str, Any]:
    """
    Validate Telegram Mini App `initData` strictly per Telegram's official HMAC-SHA256 spec:
      secret_key = HMAC_SHA256(key="WebAppData", msg=BOT_TOKEN)
      expected   = HMAC_SHA256(key=secret_key, msg=sorted_data_check_string).hexdigest()
    Returns a verified user payload dictionary.
    """
    if not init_data or not init_data.strip():
        raise InitDataVerificationError("Missing Telegram WebApp initData.")
    if not bot_token:
        raise InitDataVerificationError("Server BOT_TOKEN is not configured.")

    pairs = parse_qsl(init_data.strip(), keep_blank_values=True)
    if not pairs:
        raise InitDataVerificationError("Malformed initData query string.")

    received_hash = ""
    data_pairs: list[tuple[str, str]] = []
    parsed_map: dict[str, str] = {}

    for key, val in pairs:
        parsed_map[key] = val
        if key == "hash":
            received_hash = val.strip().lower()
        else:
            data_pairs.append((key, val))

    if not received_hash:
        raise InitDataVerificationError("Missing hash parameter in initData.")

    # Validate timestamp freshness
    auth_date_raw = parsed_map.get("auth_date", "")
    if not auth_date_raw.isdigit():
        raise InitDataVerificationError("Invalid or missing auth_date in initData.")

    auth_ts = int(auth_date_raw)
    now_ts = int(time.time())
    if max_age_sec > 0 and (now_ts - auth_ts) > max_age_sec:
        raise InitDataVerificationError("Telegram WebApp session expired. Please reopen the Mini App.")
    if (auth_ts - now_ts) > 300:
        raise InitDataVerificationError("Invalid future auth_date in initData.")

    # Compute HMAC-SHA256 signature
    data_pairs.sort(key=lambda item: item[0])
    data_check_string = "\n".join(f"{k}={v}" for k, v in data_pairs)

    secret_key = hmac.new(
        b"WebAppData",
        bot_token.encode("utf-8"),
        hashlib.sha256,
    ).digest()

    computed_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise InitDataVerificationError("Invalid Telegram initData signature.")

    # Extract user object
    user_raw = parsed_map.get("user")
    if not user_raw:
        raise InitDataVerificationError("Missing user object in verified initData.")

    try:
        user_obj = json.loads(user_raw)
    except json.JSONDecodeError as exc:
        raise InitDataVerificationError("Malformed user JSON in initData.") from exc

    if not isinstance(user_obj, dict) or not user_obj.get("id"):
        raise InitDataVerificationError("Verified initData lacks a valid Telegram user ID.")

    first_name = str(user_obj.get("first_name") or "").strip()
    last_name = str(user_obj.get("last_name") or "").strip()
    full_name = " ".join(part for part in (first_name, last_name) if part).strip() or f"User {user_obj['id']}"

    return {
        "id": int(user_obj["id"]),
        "username": str(user_obj.get("username") or "").lstrip("@") or None,
        "first_name": first_name,
        "last_name": last_name,
        "full_name": full_name,
        "language_code": str(user_obj.get("language_code") or "en"),
        "auth_date": auth_ts,
        "query_id": parsed_map.get("query_id"),
    }


def _extract_init_data_from_request(request: Request) -> str:
    """Read Telegram initData from standard header, Authorization: tma ..., or query fallback."""
    header_val = (request.headers.get("X-Telegram-Init-Data") or "").strip()
    if header_val:
        return header_val

    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("tma "):
        return auth_header[4:].strip()

    query_val = (request.query_params.get("init_data") or "").strip()
    if query_val:
        return query_val

    return ""


# =============================================================================
# FASTAPI APPLICATION & MIDDLEWARE
# =============================================================================

app = FastAPI(
    title="Telegram CBT Quiz Bot Mini App API",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Telegram-Init-Data"],
)


@app.middleware("http")
async def telegram_initdata_auth_middleware(request: Request, call_next: Any) -> Any:
    """
    Enforce Telegram WebApp HMAC-SHA256 authentication strictly on all `/api/*` routes.
    Public routes (`/health`, `/app`, `/`, `/favicon.ico`) remain open for pings and HTML load.
    """
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith("/api/"):
        return await call_next(request)

    raw_init_data = _extract_init_data_from_request(request)
    try:
        verified_user = verify_telegram_init_data(
            init_data=raw_init_data,
            bot_token=settings.BOT_TOKEN,
            max_age_sec=settings.WEBAPP_INITDATA_MAX_AGE_SEC,
        )
    except InitDataVerificationError as exc:
        logger.warning("Rejected unauthorized Mini App API request to %s: %s", path, exc)
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": str(exc)},
        )

    request.state.tg_user = verified_user
    return await call_next(request)


# =============================================================================
# PYDANTIC REQUEST SCHEMAS
# =============================================================================

class AnswerItemPayload(BaseModel):
    q_id: str | None = None
    question_index: int | None = None
    selected_index: int | None = None
    time_taken: float = Field(default=0.0, ge=0.0, le=3600.0)
    bookmarked: bool = False


class SubmitAttemptRequest(BaseModel):
    quiz_id: str = Field(..., min_length=1, max_length=64)
    mode: str = Field(default="cbt_webapp")
    total_time_sec: float = Field(default=0.0, ge=0.0, le=86400.0)
    answers: list[AnswerItemPayload] = Field(default_factory=list)
    wrong_or_skipped_indices: list[int] | None = None
    bookmarked_questions: list[Any] = Field(default_factory=list)
    question_ids: list[str] | None = None


class RevisionPdfRequest(BaseModel):
    quiz_id: str = Field(..., min_length=1, max_length=64)
    attempt_id: str | None = None


# =============================================================================
# PUBLIC ROUTES (/health, /app, /)
# =============================================================================

@app.get("/health")
async def health_endpoint() -> dict[str, str]:
    """24x7 keep-alive liveness endpoint for UptimeRobot / Cron-job.org / Docker HEALTHCHECK."""
    return {"status": "alive"}


@app.get("/app")
@app.get("/")
async def serve_mini_app() -> FileResponse:
    """Serve the single-file CBT Telegram Mini App (`web_app/index.html`)."""
    if not INDEX_HTML_PATH.is_file():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CBT Mini App frontend (web_app/index.html) is not deployed yet.",
        )
    return FileResponse(
        path=INDEX_HTML_PATH,
        media_type="text/html; charset=utf-8",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


# =============================================================================
# PROTECTED API ROUTES (VERIFIED VIA initData HMAC-SHA256 MIDDLEWARE)
# =============================================================================

def _serialize_question_for_cbt(q: dict[str, Any], index: int) -> dict[str, Any]:
    """Normalize a stored question object for the CBT Mini App frontend."""
    options = [str(o) for o in (q.get("options") or [])]
    exp = str(q.get("explanation") or q.get("exp") or "").strip()
    exp_en = str(q.get("explanation_en") or "").strip() or exp
    exp_hi = str(q.get("explanation_hi") or "").strip()
    return {
        "index": index,
        "q_id": str(q.get("q_id") or f"Q{index + 1:03d}"),
        "question": str(q.get("question") or q.get("q") or ""),
        "options": options,
        "correct_index": int(q.get("correct_index", q.get("ans", 0))),
        "explanation": exp,
        "explanation_en": exp_en,
        "explanation_hi": exp_hi,
        "subject": str(q.get("subject") or ""),
        "topic": str(q.get("topic") or ""),
        "previous_status": q.get("status"),
        "previous_selected_index": q.get("selected_index"),
    }


@app.get("/api/quizzes")
async def list_quizzes_api(
    request: Request,
    limit: int = Query(default=25, ge=1, le=100),
) -> dict[str, Any]:
    """List recent active quizzes so users opening `/app` directly can pick a test."""
    tg_user = request.state.tg_user
    quizzes = await db.list_quizzes(include_questions=False, limit=limit)
    items = [
        {
            "quiz_id": q["quiz_id"],
            "title": q.get("title", "Untitled Quiz"),
            "subject": q.get("subject", "General"),
            "topic": q.get("topic", "Mixed"),
            "total_questions": int(q.get("total_questions", 0)),
            "timer": int(q.get("timer", 30)),
            "negative_marking": float(q.get("negative_marking", 0.0)),
        }
        for q in quizzes
    ]
    return {
        "user": {
            "id": tg_user["id"],
            "full_name": tg_user["full_name"],
            "username": tg_user["username"],
        },
        "quizzes": items,
    }


@app.get("/api/quiz/{quiz_id}")
async def get_quiz_api(
    quiz_id: str,
    request: Request,
    mode: str = Query(default="full"),
    user_id: int | None = Query(default=None),
) -> dict[str, Any]:
    """
    Fetch quiz metadata and questions.
    Supports `?mode=wrong&user_id=...` (or `?mode=retest`) to return ONLY the user's
    wrong/skipped questions from MongoDB for targeted Retest.
    """
    tg_user = request.state.tg_user
    verified_uid = int(tg_user["id"])

    # Security guard: non-owners may only query their own wrong/skipped history
    target_uid = verified_uid
    if user_id is not None and int(user_id) != verified_uid:
        if db.is_owner(verified_uid):
            target_uid = int(user_id)
        else:
            logger.warning(
                "User %s attempted to query mode=%s for user_id=%s; clamped to self.",
                verified_uid,
                mode,
                user_id,
            )

    clean_qid = quiz_id.strip().upper()
    quiz = await db.get_quiz(clean_qid)
    if not quiz:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Quiz '{clean_qid}' not found.",
        )

    latest_attempt = await db.get_latest_user_attempt(target_uid, clean_qid)
    latest_wrong_count = len((latest_attempt or {}).get("wrong_or_skipped_questions") or [])

    normalized_mode = (mode or "full").strip().lower()
    is_wrong_mode = normalized_mode in {"wrong", "retest", "wrong_only", "revision"}

    if is_wrong_mode:
        wrong_qs = await db.get_wrong_or_skipped_for_revision(target_uid, quiz_id=clean_qid)
        selected_questions = [_serialize_question_for_cbt(q, idx) for idx, q in enumerate(wrong_qs)]
    else:
        raw_qs = list(quiz.get("questions") or [])
        selected_questions = [_serialize_question_for_cbt(q, idx) for idx, q in enumerate(raw_qs)]

    return {
        "quiz_id": quiz["quiz_id"],
        "title": quiz.get("title", "Untitled Quiz"),
        "subject": quiz.get("subject", "General"),
        "topic": quiz.get("topic", "Mixed"),
        "timer": int(quiz.get("timer", 30)),
        "negative_marking": float(quiz.get("negative_marking", 0.0)),
        "shuffle_q": bool(quiz.get("shuffle_q", False)),
        "shuffle_opt": bool(quiz.get("shuffle_opt", False)),
        "mode": "wrong" if is_wrong_mode else "full",
        "is_retest": is_wrong_mode,
        "original_total_questions": int(quiz.get("total_questions", len(quiz.get("questions") or []))),
        "total_questions": len(selected_questions),
        "has_previous_wrong": latest_wrong_count > 0,
        "previous_wrong_count": latest_wrong_count,
        "questions": selected_questions,
        "user": {
            "id": verified_uid,
            "full_name": tg_user["full_name"],
            "username": tg_user["username"],
        },
    }


@app.post("/api/submit")
async def submit_cbt_attempt_api(
    payload: SubmitAttemptRequest,
    request: Request,
) -> dict[str, Any]:
    """
    Authoritatively grade a completed CBT Mini App attempt on the server and persist:
      - score (with negative marking), accuracy %, avg time
      - wrong_or_skipped_questions & wrong_or_skipped_indices
      - bookmarked_questions
    into MongoDB `user_attempts`.
    """
    tg_user = request.state.tg_user
    user_id = int(tg_user["id"])
    clean_qid = payload.quiz_id.strip().upper()

    quiz = await db.get_quiz(clean_qid)
    if not quiz:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Quiz '{clean_qid}' not found.",
        )

    quiz_questions = list(quiz.get("questions") or [])
    if not quiz_questions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Quiz has no questions to grade.",
        )

    req_mode = (payload.mode or "cbt_webapp").strip().lower()
    is_retest = req_mode in {"retest", "wrong", "wrong_only", "revision"}
    db_mode = "retest" if is_retest else "cbt_webapp"

    # Build authoritative question pool for grading (full quiz OR retest subset)
    q_by_id: dict[str, dict[str, Any]] = {
        str(q.get("q_id") or f"Q{i + 1:03d}"): q for i, q in enumerate(quiz_questions)
    }

    if is_retest:
        if payload.question_ids:
            grading_questions = [q_by_id[qid] for qid in payload.question_ids if qid in q_by_id]
        else:
            prior_wrong = await db.get_wrong_or_skipped_for_revision(user_id, quiz_id=clean_qid)
            grading_questions = [
                q_by_id.get(str(pq.get("q_id")), pq) for pq in prior_wrong if isinstance(pq, dict)
            ]
        if not grading_questions:
            grading_questions = quiz_questions
    else:
        grading_questions = quiz_questions

    # Index submitted answers by q_id and by question_index for rock-solid matching
    ans_by_qid: dict[str, AnswerItemPayload] = {}
    ans_by_idx: dict[int, AnswerItemPayload] = {}
    bookmarked_set: set[str] = set()

    for bm in payload.bookmarked_questions:
        bm_str = str(bm).strip()
        if bm_str:
            bookmarked_set.add(bm_str)

    for ans in payload.answers:
        if ans.q_id:
            ans_by_qid[ans.q_id.strip()] = ans
        if ans.question_index is not None:
            ans_by_idx[int(ans.question_index)] = ans
        if ans.bookmarked:
            if ans.q_id:
                bookmarked_set.add(ans.q_id.strip())
            elif ans.question_index is not None:
                bookmarked_set.add(str(ans.question_index))

    correct_count = 0
    wrong_count = 0
    skipped_count = 0
    summed_q_time = 0.0

    wrong_or_skipped_questions: list[dict[str, Any]] = []
    wrong_or_skipped_indices: list[int] = []
    normalized_answers: list[dict[str, Any]] = []
    review_breakdown: list[dict[str, Any]] = []
    bookmarked_indices: list[int] = []
    bookmarked_qids: list[str] = []

    for idx, q in enumerate(grading_questions):
        q_id = str(q.get("q_id") or f"Q{idx + 1:03d}")
        options = [str(o) for o in (q.get("options") or [])]
        correct_idx = int(q.get("correct_index", q.get("ans", 0)))
        if not (0 <= correct_idx < len(options)):
            correct_idx = 0

        sub = ans_by_qid.get(q_id) or ans_by_idx.get(idx)
        sel_idx: int | None = None
        q_time = 0.0
        is_bookmarked = (q_id in bookmarked_set) or (str(idx) in bookmarked_set)

        if sub is not None:
            q_time = max(0.0, round(float(sub.time_taken), 2))
            if sub.bookmarked:
                is_bookmarked = True
            if sub.selected_index is not None and 0 <= int(sub.selected_index) < len(options):
                sel_idx = int(sub.selected_index)

        if is_bookmarked:
            bookmarked_indices.append(idx)
            bookmarked_qids.append(q_id)

        if sel_idx is None:
            skipped_count += 1
            status_label = "skipped"
            is_correct = False
        elif sel_idx == correct_idx:
            correct_count += 1
            status_label = "correct"
            is_correct = True
            summed_q_time += q_time
        else:
            wrong_count += 1
            status_label = "wrong"
            is_correct = False
            summed_q_time += q_time

        exp = str(q.get("explanation") or q.get("exp") or "").strip()
        exp_en = str(q.get("explanation_en") or "").strip() or exp
        exp_hi = str(q.get("explanation_hi") or "").strip()

        normalized_answers.append(
            {
                "q_id": q_id,
                "question_index": idx,
                "selected_index": sel_idx,
                "correct_index": correct_idx,
                "is_correct": is_correct,
                "status": status_label,
                "time_taken": q_time,
                "bookmarked": is_bookmarked,
            }
        )

        if not is_correct:
            wrong_or_skipped_indices.append(idx)
            wrong_or_skipped_questions.append(
                {
                    "q_id": q_id,
                    "question": str(q.get("question") or q.get("q") or ""),
                    "options": options,
                    "correct_index": correct_idx,
                    "selected_index": sel_idx,
                    "status": status_label,
                    "explanation": exp,
                    "explanation_en": exp_en,
                    "explanation_hi": exp_hi,
                    "subject": str(q.get("subject") or quiz.get("subject") or "General"),
                    "topic": str(q.get("topic") or quiz.get("topic") or "Mixed"),
                }
            )

        review_breakdown.append(
            {
                "index": idx,
                "q_id": q_id,
                "question": str(q.get("question") or q.get("q") or ""),
                "options": options,
                "selected_index": sel_idx,
                "correct_index": correct_idx,
                "status": status_label,
                "bookmarked": is_bookmarked,
                "time_taken": q_time,
                "explanation": exp,
                "explanation_en": exp_en,
                "explanation_hi": exp_hi,
            }
        )

    effective_total_time = round(
        float(payload.total_time_sec) if payload.total_time_sec > 0 else summed_q_time,
        2,
    )
    neg_rate = float(quiz.get("negative_marking", 0.0))

    saved_attempt = await db.record_user_attempt(
        user_id=user_id,
        quiz_id=clean_qid,
        quiz_title=quiz.get("title", "CBT Quiz"),
        total_questions=len(grading_questions),
        correct_count=correct_count,
        wrong_count=wrong_count,
        skipped_count=skipped_count,
        negative_marking=neg_rate,
        total_time_sec=effective_total_time,
        wrong_or_skipped_questions=wrong_or_skipped_questions,
        answers=normalized_answers,
        username=tg_user["username"],
        full_name=tg_user["full_name"],
        mode=db_mode,
        chat_id=user_id,
    )

    # Persist extra CBT telemetry (wrong_or_skipped_indices & bookmarked_questions) on the attempt document
    attempt_id = saved_attempt.get("attempt_id")
    if attempt_id:
        await db.user_attempts.update_one(
            {"attempt_id": attempt_id},
            {
                "$set": {
                    "wrong_or_skipped_indices": wrong_or_skipped_indices,
                    "bookmarked_questions": {
                        "indices": bookmarked_indices,
                        "q_ids": bookmarked_qids,
                    },
                }
            },
        )

    return {
        "ok": True,
        "attempt_id": attempt_id,
        "quiz_id": clean_qid,
        "quiz_title": quiz.get("title", "CBT Quiz"),
        "mode": db_mode,
        "total_questions": saved_attempt["total_questions"],
        "attempted_count": saved_attempt["attempted_count"],
        "correct_count": saved_attempt["correct_count"],
        "wrong_count": saved_attempt["wrong_count"],
        "skipped_count": saved_attempt["skipped_count"],
        "negative_marking": saved_attempt["negative_marking"],
        "raw_score": saved_attempt["raw_score"],
        "negative_deduction": saved_attempt["negative_deduction"],
        "final_score": saved_attempt["final_score"],
        "max_score": saved_attempt["max_score"],
        "accuracy": saved_attempt["accuracy"],
        "total_time_sec": saved_attempt["total_time_sec"],
        "avg_time_sec": saved_attempt["avg_time_sec"],
        "wrong_or_skipped_indices": wrong_or_skipped_indices,
        "wrong_or_skipped_count": len(wrong_or_skipped_questions),
        "bookmarked_indices": bookmarked_indices,
        "bookmarked_q_ids": bookmarked_qids,
        "review": review_breakdown,
    }


@app.post("/api/send_revision_pdf")
async def send_revision_pdf_api(
    payload: RevisionPdfRequest,
    request: Request,
) -> dict[str, Any]:
    """
    Generate the verified user's Personal Revision Notes PDF (wrong/skipped questions ONLY)
    via `utils/pdf_maker.py` and send it directly to their Telegram chat using the running Bot.
    """
    tg_user = request.state.tg_user
    user_id = int(tg_user["id"])
    user_name = str(tg_user["full_name"])
    clean_qid = payload.quiz_id.strip().upper()

    bot = get_bot_instance()
    if bot is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram Bot instance is not ready yet. Please try again in a moment.",
        )

    # Locate the exact attempt belonging to this user
    attempt: dict[str, Any] | None = None
    if payload.attempt_id:
        candidate = await db.get_attempt(payload.attempt_id)
        if candidate and int(candidate.get("user_id", 0)) == user_id:
            attempt = candidate
    if attempt is None:
        attempt = await db.get_latest_user_attempt(user_id, clean_qid)

    if attempt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No completed attempt found for this quiz. Submit the test first.",
        )

    wrong_or_skipped = list(attempt.get("wrong_or_skipped_questions") or [])
    if not wrong_or_skipped:
        return {
            "ok": True,
            "sent": False,
            "wrong_count": 0,
            "message": "Perfect score! You have 0 wrong or skipped questions to revise.",
        }

    quiz = await db.get_quiz(clean_qid)
    quiz_title = (quiz or {}).get("title") or attempt.get("quiz_title") or clean_qid
    preset = await db.get_default_pdf_preset(settings.OWNER_ID)
    protect = await db.get_protect_content()

    pdf_path: Path | None = None
    try:
        pdf_path = await asyncio.to_thread(
            generate_personal_revision_pdf,
            user_name=user_name,
            quiz_title=quiz_title,
            wrong_questions_list=wrong_or_skipped,
            preset=preset,
            attempt=attempt,
        )

        safe_stem = re.sub(r"[^A-Za-z0-9_\-]+", "_", quiz_title).strip("_")[:42] or clean_qid
        filename = f"Revision_{safe_stem}_{clean_qid}.pdf"
        caption = (
            f"📘 <b>Personal Revision Notes PDF</b>\n"
            f"👤 <b>Student:</b> {html.escape(user_name)}\n"
            f"📝 <b>Quiz:</b> {html.escape(quiz_title)} (<code>{html.escape(clean_qid)}</code>)\n"
            f"📊 <b>Score:</b> {attempt.get('final_score', 0):g}/{attempt.get('max_score', 0):g} "
            f"• <b>Accuracy:</b> {attempt.get('accuracy', 0):.1f}%\n"
            f"🎯 <b>Wrong / Skipped Questions Included:</b> {len(wrong_or_skipped)}"
        )

        with pdf_path.open("rb") as pdf_fp:
            await bot.send_document(
                chat_id=user_id,
                document=pdf_fp,
                filename=filename,
                caption=caption,
                parse_mode=ParseMode.HTML,
                protect_content=protect,
            )

        return {
            "ok": True,
            "sent": True,
            "wrong_count": len(wrong_or_skipped),
            "message": f"Personal Revision Notes PDF ({len(wrong_or_skipped)} questions) sent to your Telegram chat!",
        }

    except Forbidden:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot message you on Telegram. Please open the bot chat and press /start first.",
        ) from None
    except TelegramError as exc:
        logger.exception("Telegram delivery failed for Personal Revision PDF (user=%s, quiz=%s)", user_id, clean_qid)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Telegram failed to deliver PDF: {exc}",
        ) from exc
    except Exception as exc:
        logger.exception("Failed generating Personal Revision PDF (user=%s, quiz=%s)", user_id, clean_qid)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"PDF generation error: {exc}",
        ) from exc
    finally:
        if pdf_path is not None:
            try:
                pdf_path.unlink(missing_ok=True)
            except OSError:
                pass
