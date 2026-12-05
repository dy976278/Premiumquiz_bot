# -*- coding: utf-8 -*-
"""
FastAPI Router for the Telegram Mini App (WebApp) Computer-Based Test (CBT) Interface.
Provides:
  - GET  /webapp                             -> Serves mobile-first templates/cbt.html (UTF-8)
  - GET  /api/quizzes                        -> Lists available quizzes for in-app switching
  - GET  /api/quiz/{quiz_id}                 -> Fetches quiz & questions (with safe shuffle + original_index mapping)
  - GET  /api/user/{user_id}/wrong/{quiz_id} -> Fetches ONLY wrong/skipped questions for targeted re-test
  - POST /api/submit_result                  -> Evaluates answers, persists user_results & user_wrong_questions
"""

import logging
import os
import random
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from database import db

logger = logging.getLogger("quiz_bot.webapp")

router = APIRouter()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CBT_TEMPLATE_PATH = os.path.join(BASE_DIR, "templates", "cbt.html")


# -----------------------------------------------------------------------------
# Request / Response Schemas
# -----------------------------------------------------------------------------
class SubmittedAnswerItem(BaseModel):
    original_index: int = Field(..., ge=0)
    selected_option_text: Optional[str] = Field(default=None)
    selected_index: Optional[int] = Field(default=None)
    time_spent: float = Field(default=0.0, ge=0.0)


class SubmitResultPayload(BaseModel):
    user_id: int
    user_name: str = Field(default="Student")
    quiz_id: str
    mode: str = Field(default="cbt_exam")
    total_time_taken: float = Field(default=0.0, ge=0.0)
    answers: List[SubmittedAnswerItem] = Field(default_factory=list)


# -----------------------------------------------------------------------------
# Question Preparation Helper (Preserves Original Indices Across Shuffles)
# -----------------------------------------------------------------------------
def _build_webapp_questions(
    raw_questions: List[Dict[str, Any]],
    subset_indices: Optional[List[int]] = None,
    shuffle_questions: bool = False,
    shuffle_options: bool = False,
) -> List[Dict[str, Any]]:
    """
    Prepare questions for the Mini App frontend.
    Always attaches `original_index` (its true 0-based index in MongoDB `quizzes.questions`)
    so result evaluation and `user_wrong_questions` tracking stay accurate even when shuffled.
    """
    target_indices = (
        subset_indices
        if subset_indices is not None
        else list(range(len(raw_questions)))
    )

    prepared: List[Dict[str, Any]] = []
    for orig_idx in target_indices:
        if orig_idx < 0 or orig_idx >= len(raw_questions):
            continue
        q = raw_questions[orig_idx]
        opts = [str(o) for o in q.get("options", [])][:4]
        if len(opts) < 4:
            continue

        c_idx = int(q.get("correct_index", 0))
        if c_idx < 0 or c_idx >= len(opts):
            c_idx = 0
        correct_text = opts[c_idx]

        if shuffle_options:
            paired = list(enumerate(opts))
            random.shuffle(paired)
            display_opts = [text for _, text in paired]
            display_c_idx = next(i for i, (old_i, _) in enumerate(paired) if old_i == c_idx)
        else:
            display_opts = opts
            display_c_idx = c_idx

        prepared.append(
            {
                "original_index": orig_idx,
                "question": str(q.get("question", "")).strip(),
                "options": display_opts,
                "correct_index": display_c_idx,
                "correct_text": correct_text,
                "explanation": str(q.get("explanation", "") or "").strip(),
            }
        )

    if shuffle_questions:
        random.shuffle(prepared)

    return prepared


# -----------------------------------------------------------------------------
# Routes
# -----------------------------------------------------------------------------
@router.get("/webapp", response_class=HTMLResponse)
async def serve_cbt_webapp() -> HTMLResponse:
    """Serve the Telegram Mini App CBT HTML interface with explicit UTF-8 headers."""
    if not os.path.exists(CBT_TEMPLATE_PATH):
        logger.error("CBT template missing at %s", CBT_TEMPLATE_PATH)
        raise HTTPException(status_code=500, detail="CBT interface template not found.")

    with open(CBT_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        html_content = f.read()

    return HTMLResponse(
        content=html_content,
        status_code=200,
        headers={
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


@router.get("/api/quizzes")
async def list_available_quizzes() -> Dict[str, Any]:
    """Return metadata for all available quizzes so users can switch quizzes inside the Mini App."""
    assert db.quizzes is not None
    cursor = db.quizzes.find(
        {},
        {
            "_id": 0,
            "quiz_id": 1,
            "title": 1,
            "subject": 1,
            "topic": 1,
            "timer": 1,
            "negative_marking": 1,
            "questions": 1,
            "created_at": 1,
        },
    ).sort("created_at", -1)

    docs = await cursor.to_list(length=200)
    quiz_list: List[Dict[str, Any]] = []
    for doc in docs:
        q_list = doc.get("questions", [])
        if not q_list:
            continue
        quiz_list.append(
            {
                "quiz_id": doc["quiz_id"],
                "title": doc.get("title", "Untitled Quiz"),
                "subject": doc.get("subject", "General"),
                "topic": doc.get("topic", "Mixed"),
                "total_questions": len(q_list),
                "timer": int(doc.get("timer", 30)),
                "negative_marking": float(doc.get("negative_marking", 0.0)),
            }
        )

    return {"status": "ok", "quizzes": quiz_list}


@router.get("/api/quiz/{quiz_id}")
async def get_quiz_for_webapp(quiz_id: str) -> Dict[str, Any]:
    """
    Fetch quiz metadata and formatted questions from MongoDB `quizzes` collection.
    Applies `shuffle_questions` and `shuffle_options` while preserving `original_index`.
    """
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        raise HTTPException(status_code=404, detail=f"Quiz '{quiz_id}' not found.")

    raw_questions = quiz_doc.get("questions", [])
    if not raw_questions:
        raise HTTPException(status_code=400, detail=f"Quiz '{quiz_id}' contains no questions.")

    questions = _build_webapp_questions(
        raw_questions=raw_questions,
        subset_indices=None,
        shuffle_questions=bool(quiz_doc.get("shuffle_questions", False)),
        shuffle_options=bool(quiz_doc.get("shuffle_options", False)),
    )

    return {
        "status": "ok",
        "quiz": {
            "quiz_id": quiz_doc["quiz_id"],
            "title": quiz_doc.get("title", "Untitled Quiz"),
            "subject": quiz_doc.get("subject", "General"),
            "topic": quiz_doc.get("topic", "Mixed"),
            "timer": int(quiz_doc.get("timer", 30)),
            "negative_marking": float(quiz_doc.get("negative_marking", 0.0)),
            "total_questions": len(questions),
            "is_wrong_retest": False,
            "questions": questions,
        },
    }


@router.get("/api/user/{user_id}/wrong/{quiz_id}")
async def get_user_wrong_quiz_questions(user_id: int, quiz_id: str) -> Dict[str, Any]:
    """
    Fetch `wrong_indices` from `user_wrong_questions` and return ONLY those
    wrong/skipped questions for targeted personal re-testing.
    """
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        raise HTTPException(status_code=404, detail=f"Quiz '{quiz_id}' not found.")

    wrong_indices = await db.get_wrong_questions(user_id=user_id, quiz_id=quiz_id)
    if not wrong_indices:
        return {
            "status": "empty",
            "message": "इस क्विज़ में आपका कोई भी गलत या छूटा हुआ प्रश्न नहीं है!",
            "quiz": None,
        }

    raw_questions = quiz_doc.get("questions", [])
    questions = _build_webapp_questions(
        raw_questions=raw_questions,
        subset_indices=wrong_indices,
        shuffle_questions=bool(quiz_doc.get("shuffle_questions", False)),
        shuffle_options=bool(quiz_doc.get("shuffle_options", False)),
    )

    if not questions:
        return {
            "status": "empty",
            "message": "No matching wrong questions found.",
            "quiz": None,
        }

    return {
        "status": "ok",
        "quiz": {
            "quiz_id": quiz_doc["quiz_id"],
            "title": f"{quiz_doc.get('title', 'Quiz')} (Wrong/Skipped Revision)",
            "subject": quiz_doc.get("subject", "General"),
            "topic": quiz_doc.get("topic", "Mixed"),
            "timer": int(quiz_doc.get("timer", 30)),
            "negative_marking": float(quiz_doc.get("negative_marking", 0.0)),
            "total_questions": len(questions),
            "is_wrong_retest": True,
            "questions": questions,
        },
    }


@router.post("/api/submit_result")
async def submit_webapp_quiz_result(payload: SubmitResultPayload) -> Dict[str, Any]:
    """
    Evaluate submitted Mini App responses against canonical MongoDB quiz data,
    calculate score with negative marking, accuracy %, and average response time,
    persist into `user_results`, and update `user_wrong_questions`.
    """
    quiz_doc = await db.get_quiz(payload.quiz_id)
    if not quiz_doc:
        raise HTTPException(status_code=404, detail=f"Quiz '{payload.quiz_id}' not found.")

    raw_questions = quiz_doc.get("questions", [])
    neg_mark = float(quiz_doc.get("negative_marking", 0.0))

    if not payload.answers:
        raise HTTPException(status_code=400, detail="No question responses submitted.")

    right_count = 0
    wrong_count = 0
    skipped_count = 0
    wrong_or_skipped_orig_indices: List[int] = []
    review_items: List[Dict[str, Any]] = []

    for ans in payload.answers:
        orig_idx = ans.original_index
        if orig_idx < 0 or orig_idx >= len(raw_questions):
            continue

        canonical_q = raw_questions[orig_idx]
        canonical_opts = [str(o) for o in canonical_q.get("options", [])][:4]
        c_idx = int(canonical_q.get("correct_index", 0))
        if c_idx < 0 or c_idx >= len(canonical_opts):
            c_idx = 0
        correct_text = canonical_opts[c_idx]

        chosen_text = (ans.selected_option_text or "").strip()
        is_attempted = bool(chosen_text) or (ans.selected_index is not None and ans.selected_index >= 0)

        if not is_attempted:
            skipped_count += 1
            wrong_or_skipped_orig_indices.append(orig_idx)
            status = "skipped"
        else:
            # Verify by option text first (resilient to option shuffling), fallback to index
            if chosen_text:
                is_correct = chosen_text == correct_text
            else:
                is_correct = ans.selected_index == c_idx

            if is_correct:
                right_count += 1
                status = "right"
            else:
                wrong_count += 1
                wrong_or_skipped_orig_indices.append(orig_idx)
                status = "wrong"

        review_items.append(
            {
                "original_index": orig_idx,
                "question": str(canonical_q.get("question", "")).strip(),
                "options": canonical_opts,
                "correct_index": c_idx,
                "correct_text": correct_text,
                "selected_text": chosen_text if is_attempted else None,
                "status": status,
                "explanation": str(canonical_q.get("explanation", "") or "").strip(),
            }
        )

    total_evaluated = max(1, right_count + wrong_count + skipped_count)
    final_score = round((right_count * 1.0) - (wrong_count * neg_mark), 2)
    accuracy = round((right_count / total_evaluated) * 100.0, 2)
    avg_time = round(payload.total_time_taken / total_evaluated, 2)

    result_doc = {
        "user_id": payload.user_id,
        "user_name": payload.user_name.strip() or f"User_{payload.user_id}",
        "quiz_id": payload.quiz_id,
        "score": final_score,
        "accuracy": accuracy,
        "avg_time": avg_time,
        "correct_count": right_count,
        "wrong_count": wrong_count,
        "skipped_count": skipped_count,
        "total_questions": total_evaluated,
        "mode": payload.mode,
        "timestamp": datetime.now(timezone.utc),
    }

    await db.save_user_result(result_doc)
    await db.upsert_wrong_questions(
        user_id=payload.user_id,
        quiz_id=payload.quiz_id,
        wrong_indices=wrong_or_skipped_orig_indices,
    )

    return {
        "status": "ok",
        "summary": {
            "score": final_score,
            "right": right_count,
            "wrong": wrong_count,
            "skipped": skipped_count,
            "total": total_evaluated,
            "accuracy": accuracy,
            "avg_time": avg_time,
            "negative_marking": neg_mark,
            "wrong_count_saved": len(set(wrong_or_skipped_orig_indices)),
        },
        "review": review_items,
    }
