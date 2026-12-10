"""
handlers/live_quiz.py
Production-ready Live Quiz Engine for Groups & Private Chats using Native Telegram Quiz Polls
with Limited Operator Access & Strict Host-Only Control.

Features:
  1. Native Telegram Quiz Polls (Poll.QUIZ):
     - Native Red ❌ / Green ✅, live % bars, View Votes, and Telegram built-in open_period countdown
     - Automatic safe length handling (<=300q & <=100opt inline; longer questions/options sent in
       full formatted HTML message first + companion Native Quiz Poll with <=95-char options)
  2. Live Status & Host/Owner Control Bar:
     - Compact status bar immediately below each poll:
       "⏳ Remaining Time: {rem}s  |  👥 Answered: {count}" + Pause/Stop buttons
     - Safely updated every 5 seconds with silent RetryAfter (FloodWait) & BadRequest handling
  3. Real-Time Vote Tracking via PollAnswerHandler:
     - In-memory poll_id -> (LiveQuizSession, q_index) mapping with zero-leak teardown
     - 1.5s network grace window on natural timeout so final-second votes are never dropped
     - Tracks exact response times, negative marking, and all 4 Live Quiz Modes:
       * Mode 1: Normal Traditional Quiz
       * Mode 2: 1-Strike Sudden Death (1 wrong eliminates user; subsequent votes ignored in scoring)
       * Mode 3: 3-Lifeline Survival (3 wrong answers eliminate user; subsequent votes ignored)
       * Mode 4: Fastest Finger First (speed + accuracy weighted scoring)
     - Cleanly stops active poll via bot.stop_poll() on Pause/Stop mid-question
  4. Strict Host-Only Control & Limited Operator Access:
     - Any Authorized Operator (`is_authorized_operator`) or Main Owner (`is_owner`) can start
       and schedule live quizzes in groups or DMs.
     - Every active live session and scheduled job stores `started_by: int(user_id)`.
     - /pause, /stop, manual /resume, and Pause/Stop inline buttons are permitted ONLY if
       `int(user_id) == int(session.get("started_by", 0))` OR `is_owner(user_id)`.
     - Main Owner retains full override authority on any running or scheduled quiz.
     - 4-Question Inactivity Auto-Pause: ANY group member can tap Resume (and ONLY Resume, never Stop).
  5. Post-Timer Result & Complete Explanation Summary:
     - Edits Live Status Bar into Time Up! summary with Correct/Wrong counts & percentages,
       full-length Detailed Explanation, and 🚩 Report Question button -> Owner DM
  6. APScheduler Smart Scheduler & End-of-Quiz Deliverables:
     - T-5 min announcement, T-1 min warning, T-0 animated "3... 2... 1... Let's Go! 🚀"
     - Formatted TEXT Scorecard with Top-3 Awards & full leaderboard
     - Saves wrong/skipped questions per user to MongoDB (`user_attempts`)
     - Auto-sends BOTH Explanation Notes PDF and Offline Interactive CBT HTML directly to the group
     - Per-user Personal Revision Notes PDF button & CBT Mini App Retest link
"""

from __future__ import annotations

import asyncio
import copy
import html
import logging
import random
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Poll, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    PollAnswerHandler,
    filters,
)

from config import AUTO_PAUSE_MISSED_LIMIT, settings
from database import DEFAULT_PDF_COLORS, db, is_authorized_operator, is_owner

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
OPTION_LABELS: tuple[str, ...] = ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J")

POLL_QUESTION_MAX_LEN = 300
POLL_OPTION_MAX_LEN = 100
POLL_TRUNCATED_OPTION_MAX_LEN = 95
# Grace window after natural timer expiry so late-arriving final-second Telegram PollAnswers are captured
POLL_GRACE_PERIOD_SEC = 1.5

HOST_ONLY_DENIED_MSG = "⛔ केवल वही व्यक्ति इस क्विज़ को रोक सकता है जिसने इसे शुरू किया है।"

MODE_META: dict[str, dict[str, str]] = {
    "normal": {
        "name": "Normal Traditional Quiz",
        "emoji": "🎯",
        "desc": "Standard scoring (+1 correct, negative marking if enabled).",
    },
    "sudden_death": {
        "name": "1-Strike Sudden Death",
        "emoji": "💀",
        "desc": "1 wrong answer immediately eliminates you from the current quiz!",
    },
    "survival_3": {
        "name": "3-Lifeline Survival",
        "emoji": "❤️",
        "desc": "Start with 3 lifelines (❤️❤️❤️). 3 wrong answers eliminate you!",
    },
    "fastest_finger": {
        "name": "Fastest Finger First",
        "emoji": "⚡",
        "desc": "Speed + Accuracy scoring (+1.0 base + up to +1.0 speed bonus).",
    },
}

# Max time an auto-paused or manually paused quiz stays alive before auto-closing (6 hours)
MAX_PAUSE_WAIT_SEC = 6 * 3600


# =============================================================================
# DATA STRUCTURES FOR LIVE QUIZ STATE
# =============================================================================

@dataclass(slots=True)
class PreparedQuestion:
    """Question instance prepared for a live session (with shuffling applied cleanly)."""

    index: int  # 0-based position in this live run
    q_id: str
    question: str
    options: list[str]
    correct_index: int
    explanation: str
    explanation_en: str
    explanation_hi: str
    subject: str
    topic: str


@dataclass(slots=True)
class PlayerState:
    """Real-time per-user stats tracked throughout a live quiz session."""

    user_id: int
    username: str | None
    full_name: str
    score: float = 0.0
    correct_count: int = 0
    wrong_count: int = 0
    total_time_sec: float = 0.0
    lives_left: int = 3
    eliminated: bool = False
    eliminated_at_q: int | None = None
    # q_index -> {selected_index, correct_index, is_correct, time_taken, points_delta}
    answers: dict[int, dict[str, Any]] = field(default_factory=dict)


@dataclass
class LiveQuizSession:
    """Complete runtime state of an active live quiz in a Telegram chat."""

    session_id: str
    chat_id: int
    is_private: bool
    quiz_id: str
    quiz_doc: dict[str, Any]
    host_user_id: int
    started_by: int
    mode: str
    questions: list[PreparedQuestion]
    timer_sec: int
    negative_marking: float
    protect_content: bool
    auto_pause_limit: int

    # Live poll & status bar lifecycle flags
    current_q_index: int = -1
    current_poll_id: str | None = None
    current_poll_msg_id: int | None = None
    current_poll_closed: bool = True
    current_status_msg_id: int | None = None
    current_q_started_at: float = 0.0
    current_q_remaining: float = 0.0
    current_q_accepting: bool = False
    current_q_answered_users: set[int] = field(default_factory=set)
    poll_ids: list[str] = field(default_factory=list)

    paused: bool = False
    auto_paused: bool = False
    paused_by_label: str = "HOST"
    stopped: bool = False
    stopped_by_user_id: int | None = None
    consecutive_zero_answers: int = 0
    questions_presented: int = 0

    players: dict[int, PlayerState] = field(default_factory=dict)
    resume_event: asyncio.Event = field(default_factory=asyncio.Event)
    answer_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    runner_task: asyncio.Task[Any] | None = None
    pause_notice_msg_id: int | None = None
    flood_until: float = 0.0

    def __post_init__(self) -> None:
        self.started_by = int(self.started_by or self.host_user_id)
        self.host_user_id = int(self.host_user_id or self.started_by)
        self.resume_event.set()

    def get(self, key: str, default: Any = None) -> Any:
        """Dict-style accessor so `session.get("started_by", 0)` always works cleanly."""
        return getattr(self, key, default)


# Global runtime registries
ACTIVE_SESSIONS: dict[int, LiveQuizSession] = {}  # chat_id -> LiveQuizSession
POLL_TO_SESSION: dict[str, tuple[LiveQuizSession, int]] = {}  # poll_id -> (session, q_index)
REPORTABLE_QUESTIONS: dict[str, dict[str, Any]] = {}  # token -> metadata for Report Question button
SCHEDULED_JOBS: dict[str, dict[str, Any]] = {}  # schedule_id -> metadata (includes "started_by")

_LIVE_SCHEDULER: AsyncIOScheduler | None = None
_BOUND_APPLICATION: Application[Any, Any, Any, Any, Any, Any] | None = None


# =============================================================================
# HELPER UTILITIES & STRICT HOST-ONLY ACCESS CONTROL
# =============================================================================

def _h(value: Any) -> str:
    return html.escape(str(value or ""))


def _truncate(text: str, limit: int) -> str:
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


async def _can_launch_or_schedule(user_id: int) -> bool:
    """
    Allow Main Owner (`is_owner`) and any Authorized Operator (`is_authorized_operator`),
    with backward-compatible support for legacy `authorized_users`.
    """
    if await is_authorized_operator(user_id):
        return True
    return await db.is_user_authorized(user_id)


def _can_pause_or_stop(user_id: int, session: LiveQuizSession) -> bool:
    """
    Strict Host-Only Control Rule:
    - Permitted ONLY if `int(user_id) == int(session.get("started_by", 0))` OR `is_owner(user_id)`.
    - An Operator CANNOT pause or stop a quiz started by the Main Owner or another Operator.
    - Main Owner (`OWNER_ID`) always retains full override authority on any running quiz.
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False

    if is_owner(uid):
        return True
    return uid == int(session.get("started_by", 0))


def _can_resume(user_id: int, session: LiveQuizSession) -> bool:
    """
    Resume Rule:
    - If paused due to 4-question inactivity auto-pause (`session.auto_paused == True`),
      ANY group member can Resume (and ONLY Resume, never Stop).
    - If paused manually, ONLY the Host (`started_by`) or Main Owner (`is_owner`) can Resume.
    """
    if session.auto_paused:
        return True
    return _can_pause_or_stop(user_id, session)


def _prepare_session_questions(quiz: dict[str, Any]) -> list[PreparedQuestion]:
    """Build normalized question list applying shuffle_q and shuffle_opt safely."""
    raw_questions = copy.deepcopy(list(quiz.get("questions") or []))
    if quiz.get("shuffle_q"):
        random.shuffle(raw_questions)

    shuffle_opt = bool(quiz.get("shuffle_opt"))
    prepared: list[PreparedQuestion] = []

    for idx, q in enumerate(raw_questions):
        q_text = str(q.get("question") or q.get("q") or "").strip()
        opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
        if not q_text or len(opts) < 2:
            continue

        correct_idx = int(q.get("correct_index", q.get("ans", 0)))
        if not (0 <= correct_idx < len(opts)):
            correct_idx = 0

        if shuffle_opt and len(opts) > 1:
            indexed = list(enumerate(opts))
            random.shuffle(indexed)
            opts = [val for _, val in indexed]
            correct_idx = next(new_i for new_i, (orig_i, _) in enumerate(indexed) if orig_i == correct_idx)

        exp = str(q.get("explanation") or q.get("exp") or "").strip()
        exp_en = str(q.get("explanation_en") or "").strip() or exp
        exp_hi = str(q.get("explanation_hi") or "").strip()

        prepared.append(
            PreparedQuestion(
                index=idx,
                q_id=str(q.get("q_id") or f"Q{idx + 1:03d}"),
                question=q_text,
                options=opts[:10],
                correct_index=correct_idx,
                explanation=exp,
                explanation_en=exp_en,
                explanation_hi=exp_hi,
                subject=str(q.get("subject") or quiz.get("subject") or "General"),
                topic=str(q.get("topic") or quiz.get("topic") or "Mixed"),
            )
        )
    return prepared


def _register_report_token(session: LiveQuizSession, q: PreparedQuestion) -> str:
    """Store compact lookup metadata for the 🚩 Report Question button."""
    if len(REPORTABLE_QUESTIONS) > 2000:
        oldest_keys = list(REPORTABLE_QUESTIONS.keys())[:500]
        for k in oldest_keys:
            REPORTABLE_QUESTIONS.pop(k, None)

    token = secrets.token_hex(4)
    REPORTABLE_QUESTIONS[token] = {
        "quiz_id": session.quiz_id,
        "quiz_title": session.quiz_doc.get("title", "Quiz"),
        "chat_id": session.chat_id,
        "q_number": q.index + 1,
        "q_id": q.q_id,
        "question": q.question,
        "options": list(q.options),
        "correct_index": q.correct_index,
        "explanation": q.explanation,
    }
    return token


async def _safe_send_message(
    bot: Any,
    chat_id: int,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    protect_content: bool = False,
) -> Any | None:
    """Rate-limit resilient HTML message sender."""
    for attempt in range(3):
        try:
            return await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                protect_content=protect_content,
            )
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
        except TelegramError as exc:
            if attempt == 2:
                logger.warning("Failed sending message to chat %s: %s", chat_id, exc)
                return None
            await asyncio.sleep(0.5)
    return None


async def _safe_send_poll(
    bot: Any,
    *,
    chat_id: int,
    question: str,
    options: list[str],
    correct_option_id: int,
    open_period: int,
    protect_content: bool,
) -> Any | None:
    """Rate-limit resilient Native Telegram Quiz Poll sender."""
    safe_q = _truncate(question, POLL_QUESTION_MAX_LEN)
    safe_opts = [_truncate(opt, POLL_OPTION_MAX_LEN) for opt in options[:10]]
    safe_period = max(5, min(int(open_period), 600))
    safe_correct = correct_option_id if 0 <= correct_option_id < len(safe_opts) else 0

    for attempt in range(3):
        try:
            return await bot.send_poll(
                chat_id=chat_id,
                question=safe_q,
                options=safe_opts,
                is_anonymous=False,
                type=Poll.QUIZ,
                correct_option_id=safe_correct,
                open_period=safe_period,
                protect_content=protect_content,
            )
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
        except TelegramError as exc:
            if attempt == 2:
                logger.warning("Failed sending native quiz poll to chat %s: %s", chat_id, exc)
                return None
            await asyncio.sleep(0.5)
    return None


async def _safe_stop_poll(bot: Any, session: LiveQuizSession) -> None:
    """Cleanly stop the currently active Telegram Quiz Poll if still open."""
    if session.current_poll_closed or session.current_poll_msg_id is None:
        return
    session.current_poll_closed = True
    try:
        await bot.stop_poll(
            chat_id=session.chat_id,
            message_id=session.current_poll_msg_id,
        )
    except BadRequest:
        # Poll already auto-closed by open_period expiry or previously stopped
        pass
    except RetryAfter as exc:
        session.flood_until = max(session.flood_until, time.monotonic() + float(exc.retry_after) + 1.0)
    except TelegramError as exc:
        logger.debug("stop_poll non-fatal error in chat %s: %s", session.chat_id, exc)


async def _safe_edit_message(
    bot: Any,
    chat_id: int,
    message_id: int,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    session: LiveQuizSession | None = None,
    critical: bool = False,
) -> bool:
    """
    Flood-safe message editor.
    - Non-critical 5-second live status bar ticks silently skip edits during active FloodWait
      (`session.flood_until`) and catch RetryAfter / BadRequest cleanly so the timer never stalls.
    - Critical edits (post-timer explanation summary + Report button, pause notice) honor RetryAfter.
    """
    now_m = time.monotonic()
    if session is not None and not critical and now_m < session.flood_until:
        return False

    max_attempts = 3 if critical else 1
    for attempt in range(max_attempts):
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return True
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return True
            logger.debug("Edit message BadRequest in chat %s: %s", chat_id, exc)
            return False
        except RetryAfter as exc:
            wait_sec = float(exc.retry_after) + 1.0
            logger.warning("Telegram RetryAfter (%ss) in chat %s during status bar edit.", exc.retry_after, chat_id)
            if session is not None:
                session.flood_until = max(session.flood_until, time.monotonic() + wait_sec)
            if critical and attempt + 1 < max_attempts:
                await asyncio.sleep(wait_sec)
                continue
            return False
        except TelegramError as exc:
            logger.debug("Edit message error in chat %s: %s", chat_id, exc)
            if critical and attempt + 1 < max_attempts:
                await asyncio.sleep(0.6)
                continue
            return False
    return False


# =============================================================================
# NATIVE QUIZ POLL PAYLOAD & LIVE STATUS BAR RENDERERS
# =============================================================================

def _format_long_question_message(session: LiveQuizSession, q: PreparedQuestion) -> str:
    """
    Render the full formatted question & options message sent immediately BEFORE
    the Native Quiz Poll whenever len(question) > 300 OR any option > 100 chars
    (Statement-based, Assertion-Reason, Match-the-Following, Bilingual blocks).
    """
    mode_info = MODE_META.get(session.mode, MODE_META["normal"])
    total_q = len(session.questions)
    neg_str = f" | ➖ -{session.negative_marking:g}" if session.negative_marking > 0 else ""

    option_lines = []
    for idx, opt in enumerate(q.options):
        lbl = OPTION_LABELS[idx] if idx < len(OPTION_LABELS) else str(idx + 1)
        option_lines.append(f"<b>({lbl})</b> {_h(opt)}")

    text = (
        f"{mode_info['emoji']} <b>Q.{q.index + 1}/{total_q}</b> • {_h(mode_info['name'])}{neg_str}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>{_h(q.question)}</b>\n\n"
        + "\n".join(option_lines)
        + "\n\n<i>👇 Tick your answer in the Quiz Poll below!</i>"
    )
    return _truncate(text, 4050)


def _prepare_native_poll_content(session: LiveQuizSession, q: PreparedQuestion) -> tuple[str | None, str, list[str]]:
    """
    Enforce Telegram Native Quiz Poll character limits cleanly:
      - If len(question) <= 300 AND all options <= 100 chars:
          Send everything directly inside send_poll() (full_msg_html = None).
      - If len(question) > 300 OR any option > 100 chars:
          Return full formatted HTML message + short poll header
          ("Q.{n} — Choose the correct option below:") + options cleanly truncated <= 95 chars.
    """
    total_q = len(session.questions)
    fits_inline = (
        len(q.question) <= POLL_QUESTION_MAX_LEN
        and all(len(opt) <= POLL_OPTION_MAX_LEN for opt in q.options)
    )

    if fits_inline:
        prefix = f"Q.{q.index + 1}/{total_q} "
        poll_question = f"{prefix}{q.question}" if (len(prefix) + len(q.question) <= POLL_QUESTION_MAX_LEN) else q.question
        return None, poll_question, list(q.options)

    full_msg_html = _format_long_question_message(session, q)
    poll_question = f"Q.{q.index + 1}/{total_q} — Choose the correct option below:"
    truncated_options: list[str] = []
    for idx, opt in enumerate(q.options):
        lbl = OPTION_LABELS[idx] if idx < len(OPTION_LABELS) else str(idx + 1)
        label_prefix = f"({lbl}) "
        max_body = POLL_TRUNCATED_OPTION_MAX_LEN - len(label_prefix)
        truncated_options.append(f"{label_prefix}{_truncate(opt, max_body)}")

    return full_msg_html, poll_question, truncated_options


def _format_live_status_bar_text(
    session: LiveQuizSession,
    q: PreparedQuestion,
    remaining_sec: int,
    *,
    paused_label: str | None = None,
) -> str:
    """Compact Live Status & Host/Owner Control Bar displayed immediately below the Native Quiz Poll."""
    mode_info = MODE_META.get(session.mode, MODE_META["normal"])
    total_q = len(session.questions)
    answered_cnt = len(session.current_q_answered_users)
    neg_str = f" | ➖ -{session.negative_marking:g}" if session.negative_marking > 0 else ""

    if paused_label:
        status_line = f"⏸ <b>{paused_label}</b>  |  👥 <b>Answered:</b> <code>{answered_cnt}</code>"
    else:
        status_line = f"⏳ <b>Remaining Time:</b> <code>{remaining_sec}s</code>  |  👥 <b>Answered:</b> <code>{answered_cnt}</code>"

    return (
        f"{mode_info['emoji']} <b>Q.{q.index + 1}/{total_q}</b> • {_h(mode_info['name'])}{neg_str}\n"
        f"{status_line}"
    )


def _build_host_control_keyboard(session: LiveQuizSession) -> InlineKeyboardMarkup:
    """Compact Host/Owner Pause/Resume & Stop inline control row."""
    ctrl_btn = (
        InlineKeyboardButton("▶️ Resume", callback_data=f"lqctrl:{session.session_id}:resume")
        if session.paused
        else InlineKeyboardButton("⏸ Pause", callback_data=f"lqctrl:{session.session_id}:pause")
    )
    return InlineKeyboardMarkup(
        [
            [
                ctrl_btn,
                InlineKeyboardButton("🛑 Stop Quiz", callback_data=f"lqctrl:{session.session_id}:stop"),
            ]
        ]
    )


def _format_post_timer_summary_text(
    session: LiveQuizSession,
    q: PreparedQuestion,
) -> str:
    """
    Build the Post-Timer Result & Complete Explanation Summary shown in the Live Status Bar
    immediately after the timer expires (or poll is closed):
      - ⏱ Time Up! | 👥 Answered before timeout: {total_answered}
      - ✅ Correct: {correct_count} ({correct_pct:.1f}%) | ❌ Wrong: {wrong_count} ({wrong_pct:.1f}%)
      - Correct Answer + Complete Detailed Explanation (full length)
    """
    total_q = len(session.questions)
    correct_lbl = OPTION_LABELS[q.correct_index] if q.correct_index < len(OPTION_LABELS) else str(q.correct_index + 1)
    correct_opt = q.options[q.correct_index] if q.correct_index < len(q.options) else ""

    correct_count = 0
    wrong_count = 0
    fastest_name: str | None = None
    fastest_time: float = 9999.0

    for player in session.players.values():
        rec = player.answers.get(q.index)
        if not rec:
            continue
        if rec["is_correct"]:
            correct_count += 1
            if rec["time_taken"] < fastest_time:
                fastest_time = rec["time_taken"]
                fastest_name = player.full_name
        else:
            wrong_count += 1

    total_answered = correct_count + wrong_count
    correct_pct = (correct_count / total_answered * 100.0) if total_answered > 0 else 0.0
    wrong_pct = (wrong_count / total_answered * 100.0) if total_answered > 0 else 0.0

    exp_parts: list[str] = []
    if q.explanation_en:
        exp_parts.append(_h(q.explanation_en))
    if q.explanation_hi and q.explanation_hi != q.explanation_en:
        exp_parts.append(_h(q.explanation_hi))
    if not exp_parts and q.explanation:
        exp_parts.append(_h(q.explanation))
    full_explanation = "\n\n".join(exp_parts) if exp_parts else "No additional explanation provided."

    fastest_line = (
        f"\n⚡ <b>Fastest Correct:</b> {_h(fastest_name)} (<code>{fastest_time:.2f}s</code>)"
        if fastest_name
        else ""
    )

    text = (
        f"⏱ <b>Time Up!</b> (Q.{q.index + 1}/{total_q}) | 👥 <b>Answered before timeout:</b> <code>{total_answered}</code>\n"
        f"✅ <b>Correct:</b> <code>{correct_count}</code> (<code>{correct_pct:.1f}%</code>)  |  "
        f"❌ <b>Wrong:</b> <code>{wrong_count}</code> (<code>{wrong_pct:.1f}%</code>){fastest_line}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>Correct Answer:</b> ({correct_lbl}) {_h(correct_opt)}\n\n"
        f"💡 <b>Detailed Explanation:</b>\n{full_explanation}"
    )
    return _truncate(text, 4050)


# =============================================================================
# LIVE QUIZ EXECUTION LOOP (NATIVE POLLS + 5s STATUS BAR + AUTO-PAUSE)
# =============================================================================

async def _run_animated_countdown(bot: Any, chat_id: int, quiz_title: str, mode: str, protect: bool) -> None:
    """Animated start sequence: '3... 2... 1... Let's Go! 🚀'."""
    mode_info = MODE_META.get(mode, MODE_META["normal"])
    msg = await _safe_send_message(
        bot,
        chat_id,
        f"🚦 <b>{_h(quiz_title)}</b>\n{mode_info['emoji']} <i>{_h(mode_info['name'])}</i>\n\n<b>3...</b>",
        protect_content=protect,
    )
    if msg is None:
        return
    await asyncio.sleep(1.0)
    await _safe_edit_message(
        bot,
        chat_id,
        msg.message_id,
        f"🚦 <b>{_h(quiz_title)}</b>\n{mode_info['emoji']} <i>{_h(mode_info['name'])}</i>\n\n<b>3... 2...</b>",
    )
    await asyncio.sleep(1.0)
    await _safe_edit_message(
        bot,
        chat_id,
        msg.message_id,
        f"🚦 <b>{_h(quiz_title)}</b>\n{mode_info['emoji']} <i>{_h(mode_info['name'])}</i>\n\n<b>3... 2... 1...</b>",
    )
    await asyncio.sleep(1.0)
    await _safe_edit_message(
        bot,
        chat_id,
        msg.message_id,
        f"🚦 <b>{_h(quiz_title)}</b>\n{mode_info['emoji']} <i>{_h(mode_info['name'])}</i>\n\n<b>3... 2... 1... Let's Go! 🚀</b>",
    )
    await asyncio.sleep(0.8)


async def _wait_if_paused(bot: Any, session: LiveQuizSession) -> bool:
    """
    Block cleanly while session.paused is True.
    Returns False if stopped or abandoned past MAX_PAUSE_WAIT_SEC.
    """
    if not session.paused:
        return not session.stopped

    try:
        await asyncio.wait_for(session.resume_event.wait(), timeout=MAX_PAUSE_WAIT_SEC)
    except asyncio.TimeoutError:
        session.stopped = True
        await _safe_send_message(
            bot,
            session.chat_id,
            "⏰ Quiz was paused for over 6 hours and has been automatically ended. Generating results...",
            protect_content=session.protect_content,
        )
        return False

    return not session.stopped


async def _trigger_inactivity_autopause(bot: Any, session: LiveQuizSession) -> None:
    """
    Pause the quiz automatically after 4 consecutive unanswered questions.
    ANY group member can tap Resume (and ONLY Resume, never Stop).
    """
    session.paused = True
    session.auto_paused = True
    session.paused_by_label = "AUTO-PAUSED"
    session.resume_event.clear()

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("▶️ Resume Quiz (Anyone Can Resume)", callback_data=f"lqctrl:{session.session_id}:resume")],
            [InlineKeyboardButton("🛑 Stop Quiz (Host / Owner Only)", callback_data=f"lqctrl:{session.session_id}:stop")],
        ]
    )
    msg = await _safe_send_message(
        bot,
        session.chat_id,
        f"⏸ <b>Quiz Auto-Paused Due to Inactivity</b>\n\n"
        f"The last <b>{session.auto_pause_limit}</b> consecutive questions received <b>0 answers</b>.\n"
        f"Progress is safely saved at <b>Q{session.current_q_index + 1}/{len(session.questions)}</b>.\n\n"
        f"👉 <i>Any group member can tap <b>▶️ Resume Quiz</b> below (or send /resume) to continue!</i>",
        reply_markup=kb,
        protect_content=session.protect_content,
    )
    if msg:
        session.pause_notice_msg_id = msg.message_id


async def _run_single_question(bot: Any, session: LiveQuizSession, q: PreparedQuestion) -> None:
    """
    Send one Native Telegram Quiz Poll (+ optional full question message if >300q / >100opt),
    maintain the 5-second FloodWait-safe Live Status Bar below it, allow a 1.5s network grace
    window on natural timeout so final-second PollAnswer votes are never lost, stop poll cleanly
    on Pause/Stop, and edit the status bar into the full Post-Timer Result & Explanation Summary.
    """
    session.current_q_index = q.index
    session.current_poll_id = None
    session.current_poll_msg_id = None
    session.current_poll_closed = True
    session.current_status_msg_id = None
    session.current_q_answered_users = set()
    session.current_q_remaining = float(session.timer_sec)
    session.current_q_accepting = False
    session.questions_presented += 1

    # 1. Prepare poll content (split long questions/options safely if exceeding Telegram limits)
    full_msg_html, poll_question, poll_options = _prepare_native_poll_content(session, q)
    if full_msg_html:
        await _safe_send_message(
            bot,
            session.chat_id,
            full_msg_html,
            protect_content=session.protect_content,
        )

    # 2. Send Native Telegram Quiz Poll (Red ❌ / Green ✅ / Live % / View Votes / Native Timer)
    poll_msg = await _safe_send_poll(
        bot,
        chat_id=session.chat_id,
        question=poll_question,
        options=poll_options,
        correct_option_id=q.correct_index,
        open_period=session.timer_sec,
        protect_content=session.protect_content,
    )
    if poll_msg is None or poll_msg.poll is None:
        return

    poll_id = poll_msg.poll.id
    now_m = time.monotonic()

    session.current_poll_id = poll_id
    session.current_poll_msg_id = poll_msg.message_id
    session.current_poll_closed = False
    session.current_q_started_at = now_m
    session.current_q_accepting = True
    session.poll_ids.append(poll_id)
    POLL_TO_SESSION[poll_id] = (session, q.index)

    # 3. Immediately send compact Live Status & Host/Owner Control Bar below the poll
    status_msg = await _safe_send_message(
        bot,
        session.chat_id,
        _format_live_status_bar_text(session, q, session.timer_sec),
        reply_markup=_build_host_control_keyboard(session),
        protect_content=session.protect_content,
    )
    if status_msg is not None:
        session.current_status_msg_id = status_msg.message_id

    deadline = now_m + float(session.timer_sec)
    EDIT_INTERVAL_SEC = 5.0
    next_edit_at = now_m + EDIT_INTERVAL_SEC
    paused_mid_question = False

    # 4. Countdown loop: update Live Status Bar strictly every 5 seconds (FloodWait-safe)
    while not session.stopped:
        now_m = time.monotonic()
        remaining = max(0.0, deadline - now_m)
        session.current_q_remaining = remaining

        if remaining <= 0.0:
            break

        # Handle Host/Owner Pause mid-question: cleanly stop the active poll via bot.stop_poll()
        if session.paused:
            paused_mid_question = True
            session.current_q_accepting = False
            await _safe_stop_poll(bot, session)
            if session.current_status_msg_id is not None:
                await _safe_edit_message(
                    bot,
                    session.chat_id,
                    session.current_status_msg_id,
                    _format_live_status_bar_text(
                        session,
                        q,
                        max(0, int(round(remaining))),
                        paused_label=f"PAUSED BY {session.paused_by_label} (Poll Closed)",
                    ),
                    reply_markup=_build_host_control_keyboard(session),
                    session=session,
                    critical=True,
                )
            ok = await _wait_if_paused(bot, session)
            if not ok or session.stopped:
                break
            # Stopped polls cannot be reopened in Telegram; finalize this question's summary and proceed to next Q
            break

        # Safe 5-second refresh of Remaining Time & live Answered count
        if now_m >= next_edit_at and remaining > 1.0 and session.current_status_msg_id is not None:
            sec_int = max(1, int(round(remaining)))
            await _safe_edit_message(
                bot,
                session.chat_id,
                session.current_status_msg_id,
                _format_live_status_bar_text(session, q, sec_int),
                reply_markup=_build_host_control_keyboard(session),
                session=session,
                critical=False,
            )
            next_edit_at = time.monotonic() + EDIT_INTERVAL_SEC

        await asyncio.sleep(min(0.5, remaining))

    # 5. 1.5s network grace window on natural timeout so final-second PollAnswer votes aren't dropped
    #    (while still reacting immediately if Host/Owner calls /stop or /pause)
    if not session.stopped and not paused_mid_question:
        grace_end = time.monotonic() + POLL_GRACE_PERIOD_SEC
        while not session.stopped and not session.paused and time.monotonic() < grace_end:
            await asyncio.sleep(min(0.25, max(0.0, grace_end - time.monotonic())))

    # Lock scoring and stop poll cleanly if stopped early or still open
    session.current_q_accepting = False
    session.current_q_remaining = 0.0
    if session.stopped or paused_mid_question or not session.current_poll_closed:
        await _safe_stop_poll(bot, session)

    # 6. Edit Live Status Bar into Post-Timer Result + Full Detailed Explanation + 🚩 Report Question
    report_token = _register_report_token(session, q)
    summary_text = _format_post_timer_summary_text(session, q)
    report_kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🚩 Report Question", callback_data=f"lqrep:{report_token}")]]
    )
    if session.current_status_msg_id is not None:
        edited = await _safe_edit_message(
            bot,
            session.chat_id,
            session.current_status_msg_id,
            summary_text,
            reply_markup=report_kb,
            session=session,
            critical=True,
        )
        if not edited:
            await _safe_send_message(
                bot,
                session.chat_id,
                summary_text,
                reply_markup=report_kb,
                protect_content=session.protect_content,
            )
    else:
        await _safe_send_message(
            bot,
            session.chat_id,
            summary_text,
            reply_markup=report_kb,
            protect_content=session.protect_content,
        )

    # 7. Track consecutive unanswered questions for 4-question Inactivity Auto-Pause
    if len(session.current_q_answered_users) == 0:
        session.consecutive_zero_answers += 1
    else:
        session.consecutive_zero_answers = 0


async def _session_runner(bot: Any, bot_username: str, session: LiveQuizSession) -> None:
    """Main async orchestrator for a live quiz session from start to final deliverables."""
    try:
        quiz_title = session.quiz_doc.get("title", "Live Quiz")
        await _run_animated_countdown(bot, session.chat_id, quiz_title, session.mode, session.protect_content)

        for idx, q in enumerate(session.questions):
            if session.stopped:
                break

            if session.paused:
                ok = await _wait_if_paused(bot, session)
                if not ok:
                    break

            await _run_single_question(bot, session, q)
            if session.stopped:
                break

            # Auto-Pause check (only if more questions remain)
            has_more = idx + 1 < len(session.questions)
            if has_more and session.consecutive_zero_answers >= session.auto_pause_limit:
                await _trigger_inactivity_autopause(bot, session)
                ok = await _wait_if_paused(bot, session)
                if not ok:
                    break

            # Brief reading pause for the Detailed Explanation before next Native Poll
            if has_more and not session.stopped:
                for _ in range(4):
                    if session.stopped:
                        break
                    if session.paused:
                        ok = await _wait_if_paused(bot, session)
                        if not ok:
                            break
                    await asyncio.sleep(1.0)

        # Finalize: Persist attempts, send TEXT scorecard, auto-send PDF + Interactive CBT HTML + Revision PDF button
        await _finalize_session(bot, bot_username, session)

    except asyncio.CancelledError:
        logger.info("Live quiz session %s in chat %s was cancelled.", session.session_id, session.chat_id)
        await _safe_stop_poll(bot, session)
    except Exception:
        logger.exception("Unhandled error in live quiz session %s (chat %s)", session.session_id, session.chat_id)
        await _safe_stop_poll(bot, session)
        await _safe_send_message(
            bot,
            session.chat_id,
            "⚠️ The live quiz encountered an unexpected error and had to stop. Partial scores were saved if available.",
            protect_content=session.protect_content,
        )
    finally:
        # Clean up poll_id mappings so 24x7 memory stays completely leak-free
        for pid in session.poll_ids:
            POLL_TO_SESSION.pop(pid, None)
        if ACTIVE_SESSIONS.get(session.chat_id) is session:
            ACTIVE_SESSIONS.pop(session.chat_id, None)


# =============================================================================
# END-OF-QUIZ SCORECARD, MONGODB PERSISTENCE & AUTO PDF/CBT HTML DELIVERY
# =============================================================================

def _build_ranked_results(session: LiveQuizSession) -> list[dict[str, Any]]:
    """Compute final per-player metrics, wrong/skipped lists, and ranked leaderboard."""
    presented_qs = session.questions[: max(1, session.questions_presented)]
    total_presented = len(presented_qs)
    ranked: list[dict[str, Any]] = []

    for player in session.players.values():
        attempted = player.correct_count + player.wrong_count
        skipped = max(0, total_presented - attempted)
        accuracy = round((player.correct_count / attempted) * 100.0, 2) if attempted > 0 else 0.0
        avg_time = round(player.total_time_sec / attempted, 2) if attempted > 0 else 0.0

        if session.mode == "fastest_finger":
            final_score = round(player.score, 2)
        else:
            raw = float(player.correct_count)
            deduction = round(player.wrong_count * session.negative_marking, 3)
            final_score = round(raw - deduction, 3)

        wrong_or_skipped: list[dict[str, Any]] = []
        answer_log: list[dict[str, Any]] = []

        for q in presented_qs:
            rec = player.answers.get(q.index)
            if rec is None:
                answer_log.append(
                    {
                        "q_id": q.q_id,
                        "selected_index": None,
                        "correct_index": q.correct_index,
                        "is_correct": False,
                        "status": "skipped",
                        "time_taken": 0.0,
                    }
                )
                wrong_or_skipped.append(
                    {
                        "q_id": q.q_id,
                        "question": q.question,
                        "options": q.options,
                        "correct_index": q.correct_index,
                        "selected_index": None,
                        "status": "skipped",
                        "explanation": q.explanation,
                        "explanation_en": q.explanation_en,
                        "explanation_hi": q.explanation_hi,
                        "subject": q.subject,
                        "topic": q.topic,
                    }
                )
            else:
                status = "correct" if rec["is_correct"] else "wrong"
                answer_log.append(
                    {
                        "q_id": q.q_id,
                        "selected_index": rec["selected_index"],
                        "correct_index": q.correct_index,
                        "is_correct": rec["is_correct"],
                        "status": status,
                        "time_taken": round(float(rec["time_taken"]), 2),
                    }
                )
                if not rec["is_correct"]:
                    wrong_or_skipped.append(
                        {
                            "q_id": q.q_id,
                            "question": q.question,
                            "options": q.options,
                            "correct_index": q.correct_index,
                            "selected_index": rec["selected_index"],
                            "status": "wrong",
                            "explanation": q.explanation,
                            "explanation_en": q.explanation_en,
                            "explanation_hi": q.explanation_hi,
                            "subject": q.subject,
                            "topic": q.topic,
                        }
                    )

        ranked.append(
            {
                "player": player,
                "final_score": final_score,
                "correct": player.correct_count,
                "wrong": player.wrong_count,
                "skipped": skipped,
                "total_presented": total_presented,
                "accuracy": accuracy,
                "avg_time": avg_time,
                "total_time": round(player.total_time_sec, 2),
                "eliminated": player.eliminated,
                "answers": answer_log,
                "wrong_or_skipped": wrong_or_skipped,
            }
        )

    ranked.sort(
        key=lambda r: (
            -r["final_score"],
            -r["accuracy"],
            r["avg_time"] if (r["correct"] + r["wrong"]) > 0 else 99999.0,
            -r["correct"],
        )
    )
    return ranked


def _format_text_scorecard(session: LiveQuizSession, ranked: list[dict[str, Any]]) -> str:
    """Generate a clean, well-formatted TEXT Scorecard (NOT an image) with Top-3 Awards."""
    mode_info = MODE_META.get(session.mode, MODE_META["normal"])
    title = session.quiz_doc.get("title", "Live Quiz")
    neg_label = f"-{session.negative_marking:g}" if session.negative_marking > 0 else "None (0)"
    stopped_tag = " (Stopped Early)" if session.stopped else ""

    lines: list[str] = [
        f"🏁 <b>LIVE QUIZ SCORECARD{stopped_tag}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📝 <b>Quiz:</b> {_h(title)}",
        f"🆔 <b>Quiz ID:</b> <code>{_h(session.quiz_id)}</code>",
        f"{mode_info['emoji']} <b>Mode:</b> {_h(mode_info['name'])}",
        f"❓ <b>Questions Played:</b> {session.questions_presented}/{len(session.questions)} | ➖ <b>Negative:</b> {neg_label}",
        f"👥 <b>Total Participants:</b> {len(ranked)}",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]

    if not ranked:
        lines.append("\n<i>No answers were submitted during this quiz.</i>")
        return "\n".join(lines)

    podium_badges = [
        ("🥇", "🏆 CHAMPION — Gold Medalist"),
        ("🥈", "⭐ RUNNER-UP — Silver Star"),
        ("🥉", "🎖 2ND RUNNER-UP — Bronze Achiever"),
    ]
    lines.append("\n🏅 <b>TOP RANKERS &amp; SPECIAL AWARDS</b>")
    for idx, entry in enumerate(ranked[:3]):
        medal, award_title = podium_badges[idx]
        p: PlayerState = entry["player"]
        handle = f" (@{_h(p.username)})" if p.username else ""
        lines.append(
            f"{medal} <b>{_h(p.full_name)}</b>{handle}\n"
            f"   └ <i>{award_title}</i>\n"
            f"   └ Score: <b>{entry['final_score']:g}</b> | Acc: <b>{entry['accuracy']:.1f}%</b> | Avg: <b>{entry['avg_time']:.2f}s</b>"
        )

    lines.append("\n📊 <b>FULL LEADERBOARD</b>")
    for rank_num, entry in enumerate(ranked[:30], start=1):
        p = entry["player"]
        prefix = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank_num, f"<b>#{rank_num}</b>")
        elim_tag = " 💀" if entry["eliminated"] else ""
        lines.append(
            f"{prefix} {_h(_truncate(p.full_name, 26))}{elim_tag}\n"
            f"    Score: <b>{entry['final_score']:g}</b>  •  ✅{entry['correct']} ❌{entry['wrong']} ⏭{entry['skipped']}  •  "
            f"🎯{entry['accuracy']:.1f}%  •  ⏱{entry['avg_time']:.2f}s/Q"
        )

    if len(ranked) > 30:
        lines.append(f"\n<i>…and {len(ranked) - 30} more participants saved to database.</i>")

    lines.append("\n━━━━━━━━━━━━━━━━━━━━━━")
    lines.append("📘 <i>Tap the button below to receive your Personal Revision Notes PDF (only your wrong/skipped questions)!</i>")
    return _truncate("\n".join(lines), 4050)


def _generate_fallback_html_notes(quiz: dict[str, Any], preset: dict[str, Any] | None) -> Path:
    """Self-contained responsive HTML notes fallback."""
    colors = dict(DEFAULT_PDF_COLORS)
    if preset and isinstance(preset.get("colors"), dict):
        colors.update(preset["colors"])

    header_txt = _h((preset or {}).get("header") or "QUIZ EXPLANATION NOTES")
    title_txt = _h(quiz.get("title") or (preset or {}).get("title") or "Mock Test Notes")
    footer_txt = _h((preset or {}).get("footer") or "Generated via Telegram CBT Quiz Bot")
    watermark_txt = _h((preset or {}).get("watermark_text") or "")

    q_cards: list[str] = []
    for idx, q in enumerate(quiz.get("questions") or [], start=1):
        q_text = _h(q.get("question") or q.get("q") or "").replace("\n", "<br>")
        opts = q.get("options") or []
        c_idx = int(q.get("correct_index", q.get("ans", 0)))
        exp_en = _h(q.get("explanation_en") or q.get("explanation") or q.get("exp") or "")
        exp_hi = _h(q.get("explanation_hi") or "")

        opt_html = []
        for oi, opt in enumerate(opts):
            lbl = OPTION_LABELS[oi] if oi < len(OPTION_LABELS) else str(oi + 1)
            cls = "opt correct" if oi == c_idx else "opt"
            opt_html.append(f'<div class="{cls}"><b>({lbl})</b> {_h(opt)}</div>')

        exp_html = exp_en
        if exp_hi and exp_hi != exp_en:
            exp_html = f"{exp_en}<br>{exp_hi}" if exp_en else exp_hi

        q_cards.append(
            f"""
            <div class="card">
              <div class="q-title">Q{idx}. {q_text}</div>
              <div class="opts">{"".join(opt_html)}</div>
              <div class="exp"><b>Explanation:</b> {exp_html or "—"}</div>
            </div>
            """
        )

    doc_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title_txt}</title>
<style>
  body {{ font-family: 'Noto Sans', 'Noto Sans Devanagari', system-ui, sans-serif; margin: 0; padding: 24px; background: #f8fafc; color: {colors['question_color']}; }}
  .wrap {{ max-width: 900px; margin: 0 auto; background: #fff; padding: 28px; border-radius: 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.06); position: relative; }}
  .hdr {{ text-align: center; border-bottom: 3px solid {colors['accent_color']}; padding-bottom: 14px; margin-bottom: 22px; }}
  .hdr .sub {{ color: {colors['header_color']}; font-weight: 700; letter-spacing: 0.08em; font-size: 13px; text-transform: uppercase; }}
  .hdr h1 {{ color: {colors['title_color']}; margin: 6px 0 4px; font-size: 24px; }}
  .meta {{ color: #64748b; font-size: 13px; }}
  .card {{ border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; margin-bottom: 16px; page-break-inside: avoid; }}
  .q-title {{ font-weight: 700; font-size: 15.5px; line-height: 1.5; margin-bottom: 10px; }}
  .opts {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 8px; margin-bottom: 10px; }}
  .opt {{ padding: 8px 10px; border-radius: 6px; background: #f8fafc; color: {colors['option_color']}; border: 1px solid #e2e8f0; font-size: 14px; }}
  .opt.correct {{ background: #dcfce7; border-color: {colors['answer_color']}; color: {colors['answer_color']}; font-weight: 700; }}
  .exp {{ background: #eff6ff; border-left: 4px solid {colors['accent_color']}; padding: 10px 12px; border-radius: 4px; font-size: 13.5px; line-height: 1.5; }}
  .ftr {{ text-align: center; margin-top: 24px; padding-top: 12px; border-top: 1px solid #e2e8f0; color: {colors['footer_color']}; font-size: 12.5px; }}
  .wm {{ position: fixed; top: 45%; left: 50%; transform: translate(-50%, -50%) rotate(-30deg); font-size: 46px; font-weight: 800; color: {colors['watermark_color']}; opacity: 0.14; pointer-events: none; z-index: 0; white-space: nowrap; }}
</style>
</head>
<body>
  {f'<div class="wm">{watermark_txt}</div>' if watermark_txt else ''}
  <div class="wrap">
    <div class="hdr">
      <div class="sub">{header_txt}</div>
      <h1>{title_txt}</h1>
      <div class="meta">Quiz ID: {_h(quiz.get('quiz_id', ''))} &bull; Subject: {_h(quiz.get('subject', 'General'))} &bull; Total Questions: {len(quiz.get('questions') or [])}</div>
    </div>
    {"".join(q_cards)}
    <div class="ftr">{footer_txt}</div>
  </div>
</body>
</html>"""

    settings.TMP_DIR.mkdir(parents=True, exist_ok=True)
    out_path = settings.TMP_DIR / f"notes_{quiz.get('quiz_id', 'quiz')}_{secrets.token_hex(4)}.html"
    out_path.write_text(doc_html, encoding="utf-8")
    return out_path


async def _finalize_session(bot: Any, bot_username: str, session: LiveQuizSession) -> None:
    """Save attempts to MongoDB, post TEXT Scorecard, and auto-send Explanation Notes PDF + Interactive CBT HTML."""
    ranked = _build_ranked_results(session)

    # 1. Persist every participant's attempt & wrong/skipped questions in MongoDB
    for entry in ranked:
        p: PlayerState = entry["player"]
        try:
            await db.record_user_attempt(
                user_id=p.user_id,
                quiz_id=session.quiz_id,
                quiz_title=session.quiz_doc.get("title", "Live Quiz"),
                total_questions=entry["total_presented"],
                correct_count=entry["correct"],
                wrong_count=entry["wrong"],
                skipped_count=entry["skipped"],
                negative_marking=session.negative_marking,
                total_time_sec=entry["total_time"],
                wrong_or_skipped_questions=entry["wrong_or_skipped"],
                answers=entry["answers"],
                username=p.username,
                full_name=p.full_name,
                mode="live_poll",
                chat_id=session.chat_id,
            )
        except Exception:
            logger.exception("Failed saving user_attempt for user=%s quiz=%s", p.user_id, session.quiz_id)

    # 2. Send clean TEXT Scorecard + Personal Revision Notes PDF button
    scorecard_text = _format_text_scorecard(session, ranked)
    buttons: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                "📘 Get Personal Revision Notes PDF (Wrong/Skipped)",
                callback_data=f"revpdf:{session.quiz_id}",
            )
        ]
    ]

    clean_bot = (bot_username or "").lstrip("@")
    if settings.WEBAPP_URL:
        if session.is_private:
            base = settings.WEBAPP_URL.rstrip("/")
            if not base.endswith("/app") and "?" not in base:
                base = f"{base}/app"
            sep = "&" if "?" in base else "?"
            buttons.append(
                [
                    InlineKeyboardButton(
                        "🔁 Retest Wrong Qs in CBT Mini App",
                        web_app=WebAppInfo(url=f"{base}{sep}quiz_id={session.quiz_id}&mode=retest"),
                    )
                ]
            )
        elif clean_bot:
            buttons.append(
                [
                    InlineKeyboardButton(
                        "🔁 Retest Wrong Qs in CBT Mini App",
                        url=f"https://t.me/{clean_bot}?start=retest_{session.quiz_id}",
                    )
                ]
            )

    await _safe_send_message(
        bot,
        session.chat_id,
        scorecard_text,
        reply_markup=InlineKeyboardMarkup(buttons),
        protect_content=session.protect_content,
    )

    # 3. Auto-generate & send BOTH Explanation Notes PDF AND Offline Interactive CBT HTML directly to the chat
    preset = await db.get_default_pdf_preset(settings.OWNER_ID)
    safe_stem = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(session.quiz_doc.get("title", "Quiz")))[:48] or session.quiz_id

    pdf_path: Path | None = None
    html_path: Path | None = None
    try:
        try:
            from utils.pdf_maker import generate_quiz_notes_bundle

            pdf_path, html_path = await asyncio.to_thread(
                generate_quiz_notes_bundle,
                quiz=session.quiz_doc,
                preset=preset,
            )
        except ImportError:
            html_path = await asyncio.to_thread(_generate_fallback_html_notes, session.quiz_doc, preset)
        except Exception:
            logger.exception("Auto Explanation Notes bundle generation failed for %s", session.quiz_id)

        if pdf_path and pdf_path.is_file():
            with pdf_path.open("rb") as fp:
                await bot.send_document(
                    chat_id=session.chat_id,
                    document=fp,
                    filename=f"{safe_stem}_{session.quiz_id}_Explanation_Notes.pdf",
                    caption=(
                        f"📄 <b>Complete Explanation Notes (PDF)</b>\n"
                        f"📝 {_h(session.quiz_doc.get('title', 'Quiz'))} (<code>{_h(session.quiz_id)}</code>)"
                    ),
                    parse_mode=ParseMode.HTML,
                    protect_content=session.protect_content,
                )

        if html_path and html_path.is_file():
            with html_path.open("rb") as fh:
                await bot.send_document(
                    chat_id=session.chat_id,
                    document=fh,
                    filename=f"{safe_stem}_{session.quiz_id}_Interactive_CBT.html",
                    caption=(
                        f"🌐 <b>Offline Interactive CBT Quiz App (HTML)</b>\n"
                        f"📝 {_h(session.quiz_doc.get('title', 'Quiz'))} — Exam Mode, Practice Mode &amp; Retest (Works 100% Offline!)"
                    ),
                    parse_mode=ParseMode.HTML,
                    protect_content=session.protect_content,
                )
    except TelegramError as exc:
        logger.warning("Failed sending end-of-quiz notes to chat %s: %s", session.chat_id, exc)
    finally:
        for temp_file in (pdf_path, html_path):
            if temp_file is not None:
                try:
                    temp_file.unlink(missing_ok=True)
                except OSError:
                    pass


# =============================================================================
# PUBLIC LAUNCH API (USED BY COMMANDS, DEEP-LINKS & SCHEDULER)
# =============================================================================

async def launch_live_quiz_session(
    *,
    context: ContextTypes.DEFAULT_TYPE | None = None,
    application: Application[Any, Any, Any, Any, Any, Any] | None = None,
    chat_id: int,
    quiz_id: str,
    host_user_id: int,
    started_by: int | None = None,
    mode: str = "normal",
) -> LiveQuizSession | None:
    """
    Launch a live quiz immediately in `chat_id`.
    Records `started_by: int(user_id)` on the active LiveQuizSession to enforce
    strict Host-Only Pause/Stop/Manual-Resume control (with Main Owner override).
    """
    bot = context.bot if context is not None else (application.bot if application is not None else None)
    if bot is None:
        raise RuntimeError("launch_live_quiz_session requires either `context` or `application`.")

    if chat_id in ACTIVE_SESSIONS:
        await _safe_send_message(
            bot,
            chat_id,
            "⚠️ A live quiz is already running in this chat. Wait for it to finish or ask the Host/Owner to /stop it first.",
        )
        return None

    quiz = await db.get_quiz(quiz_id)
    if not quiz:
        await _safe_send_message(bot, chat_id, f"❌ Quiz <code>{_h(quiz_id)}</code> was not found in the database.")
        return None

    prepared_qs = _prepare_session_questions(quiz)
    if not prepared_qs:
        await _safe_send_message(bot, chat_id, f"❌ Quiz <code>{_h(quiz_id)}</code> has no valid questions.")
        return None

    bot_cfg = await db.get_bot_settings()
    protect_content = bool(bot_cfg.get("protect_content", settings.PROTECT_CONTENT_DEFAULT))
    auto_pause_limit = int(bot_cfg.get("auto_pause_missed_limit", AUTO_PAUSE_MISSED_LIMIT))

    valid_mode = mode if mode in MODE_META else "normal"
    is_private = chat_id > 0
    starter_id = int(started_by if started_by is not None else host_user_id)

    session = LiveQuizSession(
        session_id=secrets.token_hex(3),
        chat_id=int(chat_id),
        is_private=is_private,
        quiz_id=quiz["quiz_id"],
        quiz_doc=quiz,
        host_user_id=starter_id,
        started_by=starter_id,
        mode=valid_mode,
        questions=prepared_qs,
        timer_sec=max(5, min(int(quiz.get("timer", 30)), 600)),
        negative_marking=float(quiz.get("negative_marking", 0.0)),
        protect_content=protect_content,
        auto_pause_limit=max(1, auto_pause_limit),
    )

    ACTIVE_SESSIONS[chat_id] = session
    bot_username = bot.username or (await bot.get_me()).username or ""
    session.runner_task = asyncio.create_task(
        _session_runner(bot, bot_username, session),
        name=f"live_quiz_{chat_id}_{session.session_id}",
    )
    return session


# =============================================================================
# APSCHEDULER SMART SCHEDULER (5-MIN ANNOUNCEMENT, 1-MIN ALERT, T-0 COUNTDOWN)
# =============================================================================

def init_live_scheduler(application: Application[Any, Any, Any, Any, Any, Any]) -> AsyncIOScheduler:
    """Initialize and start the global AsyncIOScheduler bound to the PTB Application."""
    global _LIVE_SCHEDULER, _BOUND_APPLICATION
    _BOUND_APPLICATION = application
    if _LIVE_SCHEDULER is None:
        _LIVE_SCHEDULER = AsyncIOScheduler(timezone=IST)
    if not _LIVE_SCHEDULER.running:
        _LIVE_SCHEDULER.start()
        logger.info("APScheduler AsyncIOScheduler started (timezone=Asia/Kolkata).")
    return _LIVE_SCHEDULER


def shutdown_live_scheduler() -> None:
    """Cleanly shut down APScheduler during application teardown."""
    global _LIVE_SCHEDULER
    if _LIVE_SCHEDULER is not None and _LIVE_SCHEDULER.running:
        _LIVE_SCHEDULER.shutdown(wait=False)
        logger.info("APScheduler AsyncIOScheduler stopped.")


async def _aps_send_5min_announcement(chat_id: int, quiz_id: str, quiz_title: str, mode: str, start_str: str) -> None:
    if _BOUND_APPLICATION is None:
        return
    mode_info = MODE_META.get(mode, MODE_META["normal"])
    protect = await db.get_protect_content()
    await _safe_send_message(
        _BOUND_APPLICATION.bot,
        chat_id,
        f"📢 <b>LIVE QUIZ STARTING IN 5 MINUTES!</b>\n\n"
        f"📝 <b>Quiz:</b> {_h(quiz_title)} (<code>{_h(quiz_id)}</code>)\n"
        f"{mode_info['emoji']} <b>Mode:</b> {_h(mode_info['name'])}\n"
        f"🕒 <b>Start Time:</b> <code>{_h(start_str)}</code>\n\n"
        f"<i>Get ready and invite everyone — quiz launches automatically!</i>",
        protect_content=protect,
    )


async def _aps_send_1min_warning(chat_id: int, quiz_id: str, quiz_title: str, mode: str) -> None:
    if _BOUND_APPLICATION is None:
        return
    mode_info = MODE_META.get(mode, MODE_META["normal"])
    protect = await db.get_protect_content()
    await _safe_send_message(
        _BOUND_APPLICATION.bot,
        chat_id,
        f"⚠️ <b>FINAL WARNING — 1 MINUTE LEFT!</b>\n\n"
        f"📝 <b>{_h(quiz_title)}</b> (<code>{_h(quiz_id)}</code>)\n"
        f"{mode_info['emoji']} <b>Mode:</b> {_h(mode_info['name'])}\n\n"
        f"🔥 <i>Eyes on screen! Countdown begins in 60 seconds!</i>",
        protect_content=protect,
    )


async def _aps_launch_scheduled_quiz(
    schedule_id: str,
    chat_id: int,
    quiz_id: str,
    started_by: int,
    mode: str,
) -> None:
    SCHEDULED_JOBS.pop(schedule_id, None)
    if _BOUND_APPLICATION is None:
        return
    await launch_live_quiz_session(
        application=_BOUND_APPLICATION,
        chat_id=chat_id,
        quiz_id=quiz_id,
        host_user_id=int(started_by),
        started_by=int(started_by),
        mode=mode,
    )


async def schedule_live_quiz_with_alerts(
    *,
    application: Application[Any, Any, Any, Any, Any, Any],
    chat_id: int,
    quiz_id: str,
    host_user_id: int,
    run_at_ist: datetime,
    mode: str = "normal",
    started_by: int | None = None,
) -> dict[str, Any]:
    """
    Register a 3-stage APScheduler launch pipeline storing `"started_by": int(user_id)`:
      - T-5 min: Group announcement
      - T-1 min: Warning alert
      - T-0: Animated 3-2-1 countdown & live quiz launch (owned by `started_by`)
    """
    scheduler = init_live_scheduler(application)
    quiz = await db.get_quiz(quiz_id)
    if not quiz:
        raise ValueError(f"Quiz '{quiz_id}' does not exist.")

    run_at = run_at_ist.astimezone(IST) if run_at_ist.tzinfo else run_at_ist.replace(tzinfo=IST)
    now = datetime.now(IST)
    if run_at <= now + timedelta(seconds=10):
        raise ValueError("Scheduled time must be in the future (IST).")

    valid_mode = mode if mode in MODE_META else "normal"
    starter_id = int(started_by if started_by is not None else host_user_id)
    schedule_id = f"SCH-{secrets.token_hex(3).upper()}"
    start_str = run_at.strftime("%Y-%m-%d %H:%M IST")
    job_ids: list[str] = []

    t_minus_5 = run_at - timedelta(minutes=5)
    if t_minus_5 > now + timedelta(seconds=5):
        j5 = f"{schedule_id}_5m"
        scheduler.add_job(
            _aps_send_5min_announcement,
            trigger=DateTrigger(run_date=t_minus_5, timezone=IST),
            args=[chat_id, quiz["quiz_id"], quiz["title"], valid_mode, start_str],
            id=j5,
            replace_existing=True,
        )
        job_ids.append(j5)

    t_minus_1 = run_at - timedelta(minutes=1)
    if t_minus_1 > now + timedelta(seconds=5):
        j1 = f"{schedule_id}_1m"
        scheduler.add_job(
            _aps_send_1min_warning,
            trigger=DateTrigger(run_date=t_minus_1, timezone=IST),
            args=[chat_id, quiz["quiz_id"], quiz["title"], valid_mode],
            id=j1,
            replace_existing=True,
        )
        job_ids.append(j1)

    j0 = f"{schedule_id}_start"
    scheduler.add_job(
        _aps_launch_scheduled_quiz,
        trigger=DateTrigger(run_date=run_at, timezone=IST),
        args=[schedule_id, chat_id, quiz["quiz_id"], starter_id, valid_mode],
        id=j0,
        replace_existing=True,
    )
    job_ids.append(j0)

    record = {
        "schedule_id": schedule_id,
        "quiz_id": quiz["quiz_id"],
        "quiz_title": quiz["title"],
        "chat_id": int(chat_id),
        "host_user_id": starter_id,
        "started_by": starter_id,
        "mode": valid_mode,
        "run_at_ist": start_str,
        "job_ids": job_ids,
    }
    SCHEDULED_JOBS[schedule_id] = record
    return record


# =============================================================================
# MODE PICKER & LAUNCH COMMANDS (/startquiz, /schedulelive, startgroup deep-link)
# =============================================================================

async def _send_mode_picker(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    quiz_id: str,
) -> None:
    """Display the 4-Mode selector before launching a live quiz in a Group or Private Chat."""
    msg = update.effective_message
    if msg is None:
        return

    quiz = await db.get_quiz(quiz_id)
    if not quiz:
        await msg.reply_text(f"❌ Quiz <code>{_h(quiz_id)}</code> not found.", parse_mode=ParseMode.HTML)
        return

    qid = quiz["quiz_id"]
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎯 1. Normal Traditional Quiz", callback_data=f"lqmode:{qid}:normal")],
            [InlineKeyboardButton("💀 2. 1-Strike Sudden Death", callback_data=f"lqmode:{qid}:sudden_death")],
            [InlineKeyboardButton("❤️ 3. 3-Lifeline Survival", callback_data=f"lqmode:{qid}:survival_3")],
            [InlineKeyboardButton("⚡ 4. Fastest Finger First", callback_data=f"lqmode:{qid}:fastest_finger")],
        ]
    )
    neg_label = f"-{quiz.get('negative_marking', 0):g}" if float(quiz.get("negative_marking", 0)) > 0 else "None"
    await msg.reply_text(
        f"🚀 <b>Launch Live Quiz (Native Quiz Polls)</b>\n\n"
        f"📝 <b>Title:</b> {_h(quiz['title'])}\n"
        f"🆔 <b>Quiz ID:</b> <code>{_h(qid)}</code>\n"
        f"❓ <b>Questions:</b> {quiz.get('total_questions', len(quiz.get('questions', [])))} | "
        f"⏱ <b>Timer:</b> {quiz.get('timer', 30)}s | ➖ <b>Negative:</b> {neg_label}\n\n"
        "<i>Choose a Live Quiz Mode below:</i>",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )


async def cmd_startquiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Launch a live quiz in the current Group or Private Chat: /startquiz <quiz_id>."""
    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None:
        return

    if not await _can_launch_or_schedule(user.id):
        if update.effective_chat and update.effective_chat.type == ChatType.PRIVATE:
            await msg.reply_text("🔒 Only the Main Owner or Authorized Operators can launch quizzes.")
        return

    if not context.args:
        await msg.reply_text("Usage: <code>/startquiz &lt;QUIZ_ID&gt;</code>", parse_mode=ParseMode.HTML)
        return

    await _send_mode_picker(update, context, context.args[0].strip().upper())


async def cmd_start_deeplink_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle deep-link launches in Groups: /start launch_<QUIZ_ID>
    (triggered automatically by `https://t.me/<bot>?startgroup=launch_<QUIZ_ID>`).
    """
    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None or not context.args:
        return

    payload = context.args[0].strip()
    if not payload.startswith("launch_"):
        return

    if not await _can_launch_or_schedule(user.id):
        return

    qid = payload.removeprefix("launch_").strip().upper()
    await _send_mode_picker(update, context, qid)


async def cb_select_live_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start the live quiz immediately in the chosen game mode (Main Owner or Authorized Operator)."""
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    if query is None or not query.data or user is None or chat is None:
        return

    if not await _can_launch_or_schedule(user.id):
        await query.answer("🔒 Only authorized Operators or the Main Owner can launch a live quiz.", show_alert=True)
        return

    parts = query.data.split(":")
    if len(parts) != 3:
        await query.answer()
        return

    _, qid, mode = parts
    if chat.id in ACTIVE_SESSIONS:
        await query.answer("⚠️ A live quiz is already running in this chat!", show_alert=True)
        return

    await query.answer(f"Starting {MODE_META.get(mode, {}).get('name', mode)}!")
    try:
        await query.edit_message_text(
            f"✅ Mode selected: <b>{_h(MODE_META.get(mode, {}).get('name', mode))}</b>. Preparing live arena...",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass

    await launch_live_quiz_session(
        context=context,
        chat_id=chat.id,
        quiz_id=qid,
        host_user_id=user.id,
        started_by=user.id,
        mode=mode,
    )


async def cmd_schedulelive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Direct APScheduler command for Groups/DMs (Main Owner & Authorized Operators):
    /schedulelive <QUIZ_ID> <YYYY-MM-DD> <HH:MM> [normal|sudden_death|survival_3|fastest_finger]
    """
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if user is None or chat is None or msg is None:
        return

    if not await _can_launch_or_schedule(user.id):
        if chat.type == ChatType.PRIVATE:
            await msg.reply_text("🔒 Only the Main Owner or Authorized Operators can schedule live quizzes.")
        return

    if len(context.args) < 3:
        await msg.reply_text(
            "🗓 <b>Usage:</b>\n"
            "<code>/schedulelive QUIZ_ID YYYY-MM-DD HH:MM [mode]</code>\n\n"
            "<b>Modes:</b> <code>normal</code>, <code>sudden_death</code>, <code>survival_3</code>, <code>fastest_finger</code>\n"
            "<i>Example:</i> <code>/schedulelive QZ-1A2B3C 2026-12-10 20:00 fastest_finger</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    qid = context.args[0].strip().upper()
    dt_str = f"{context.args[1].strip()} {context.args[2].strip()}"
    mode = context.args[3].strip().lower() if len(context.args) >= 4 else "normal"

    try:
        run_at = datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    except ValueError:
        await msg.reply_text("⚠️ Invalid date/time format. Use <code>YYYY-MM-DD HH:MM</code> (24h IST).", parse_mode=ParseMode.HTML)
        return

    try:
        rec = await schedule_live_quiz_with_alerts(
            application=context.application,
            chat_id=chat.id,
            quiz_id=qid,
            host_user_id=user.id,
            started_by=user.id,
            run_at_ist=run_at,
            mode=mode,
        )
    except Exception as exc:
        await msg.reply_text(f"❌ Could not schedule quiz: {_h(exc)}", parse_mode=ParseMode.HTML)
        return

    mode_info = MODE_META.get(rec["mode"], MODE_META["normal"])
    await msg.reply_text(
        f"✅ <b>Smart Live Quiz Scheduled (APScheduler)!</b>\n\n"
        f"🆔 <b>Schedule ID:</b> <code>{_h(rec['schedule_id'])}</code>\n"
        f"📝 <b>Quiz:</b> {_h(rec['quiz_title'])} (<code>{_h(rec['quiz_id'])}</code>)\n"
        f"{mode_info['emoji']} <b>Mode:</b> {_h(mode_info['name'])}\n"
        f"🕒 <b>Start:</b> <code>{_h(rec['run_at_ist'])}</code>\n\n"
        f"• 5-min Announcement: Enabled\n"
        f"• 1-min Warning Alert: Enabled\n"
        f"• 3-2-1 Animated Launch: Enabled",
        parse_mode=ParseMode.HTML,
    )


async def cmd_cancelschedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    View or cancel scheduled live quizzes: /scheduled or /cancelschedule <SCHEDULE_ID>.
    - Main Owner can view and cancel ANY scheduled quiz.
    - Authorized Operators can view and cancel ONLY the scheduled quizzes they created (`started_by`).
    """
    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None:
        return

    if not await _can_launch_or_schedule(user.id):
        return

    main_owner = is_owner(user.id)

    if not context.args:
        visible_jobs = [
            (sid, rec)
            for sid, rec in SCHEDULED_JOBS.items()
            if main_owner or int(rec.get("started_by", 0)) == int(user.id)
        ]
        if not visible_jobs:
            await msg.reply_text("📭 No active scheduled live quizzes.")
            return
        lines = ["🗓 <b>Active Scheduled Quizzes</b>\n"]
        for sid, rec in visible_jobs:
            lines.append(f"• <code>{_h(sid)}</code> — {_h(rec['quiz_title'])} at <code>{_h(rec['run_at_ist'])}</code>")
        lines.append("\nCancel with: <code>/cancelschedule &lt;SCHEDULE_ID&gt;</code>")
        await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return

    sid = context.args[0].strip().upper()
    rec = SCHEDULED_JOBS.get(sid)
    if not rec:
        await msg.reply_text(f"❌ Schedule ID <code>{_h(sid)}</code> not found.", parse_mode=ParseMode.HTML)
        return

    if not (main_owner or int(rec.get("started_by", 0)) == int(user.id)):
        await msg.reply_text(HOST_ONLY_DENIED_MSG)
        return

    SCHEDULED_JOBS.pop(sid, None)
    if _LIVE_SCHEDULER is not None:
        for jid in rec.get("job_ids", []):
            try:
                _LIVE_SCHEDULER.remove_job(jid)
            except Exception:
                pass
    await msg.reply_text(f"🗑 Cancelled scheduled quiz <code>{_h(sid)}</code>.", parse_mode=ParseMode.HTML)


# =============================================================================
# REAL-TIME NATIVE POLL VOTE TRACKING (PollAnswerHandler — ALL 4 MODES)
# =============================================================================

async def handle_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Process real-time Native Quiz Poll votes via Telegram PollAnswer updates:
      - Maps poll_id -> active LiveQuizSession & question index
      - Records exact response time (for Fastest Finger First & Avg Time)
      - Applies negative marking, 1-Strike Sudden Death, and 3-Lifeline Survival rules
      - Strictly ignores votes from already-eliminated users in scoring
      - Tracks wrong/skipped questions automatically for Personal Revision PDF
    """
    poll_answer = update.poll_answer
    if poll_answer is None:
        return

    user = poll_answer.user
    option_ids = poll_answer.option_ids
    if user is None or not option_ids:
        return

    mapped = POLL_TO_SESSION.get(poll_answer.poll_id)
    if mapped is None:
        return

    session, q_idx = mapped
    opt_idx = int(option_ids[0])

    async with session.answer_lock:
        if session.stopped or session.paused:
            return
        if not session.current_q_accepting or q_idx != session.current_q_index:
            return
        if not (0 <= q_idx < len(session.questions)):
            return

        q = session.questions[q_idx]
        if not (0 <= opt_idx < len(q.options)):
            return

        # Fetch or register participant
        player = session.players.get(user.id)
        if player is None:
            initial_lives = 1 if session.mode == "sudden_death" else 3
            player = PlayerState(
                user_id=user.id,
                username=user.username,
                full_name=user.full_name or user.first_name or f"User {user.id}",
                lives_left=initial_lives,
            )
            session.players[user.id] = player

        # Ignore votes of eliminated users in scoring (Mode 2 Sudden Death / Mode 3 Survival)
        if player.eliminated:
            return

        # Prevent double-counting if duplicate update arrives
        if q_idx in player.answers:
            return

        elapsed = max(0.05, min(float(session.timer_sec), time.monotonic() - session.current_q_started_at))
        remaining_ratio = max(0.0, (session.timer_sec - elapsed) / float(session.timer_sec))
        is_correct = opt_idx == q.correct_index

        points_delta = 0.0
        if is_correct:
            player.correct_count += 1
            if session.mode == "fastest_finger":
                speed_bonus = round(remaining_ratio * 1.0, 2)
                points_delta = round(1.0 + speed_bonus, 2)
                player.score = round(player.score + points_delta, 2)
            else:
                points_delta = 1.0
                player.score = round(player.score + 1.0, 3)
        else:
            player.wrong_count += 1
            if session.negative_marking > 0:
                points_delta = -session.negative_marking
                player.score = round(player.score - session.negative_marking, 3)

            if session.mode == "sudden_death":
                player.lives_left = 0
                player.eliminated = True
                player.eliminated_at_q = q_idx
            elif session.mode == "survival_3":
                player.lives_left = max(0, player.lives_left - 1)
                if player.lives_left <= 0:
                    player.eliminated = True
                    player.eliminated_at_q = q_idx

        player.total_time_sec = round(player.total_time_sec + elapsed, 3)
        player.answers[q_idx] = {
            "selected_index": opt_idx,
            "correct_index": q.correct_index,
            "is_correct": is_correct,
            "time_taken": round(elapsed, 2),
            "points_delta": points_delta,
        }
        session.current_q_answered_users.add(user.id)


# =============================================================================
# PAUSE / RESUME / STOP CONTROLS (STRICT HOST-ONLY + MAIN OWNER OVERRIDE)
# =============================================================================

async def _execute_pause(session: LiveQuizSession, actor_id: int, actor_name: str, bot: Any) -> str:
    if session.paused:
        return "ℹ️ Quiz is already paused."
    role_title = "Owner" if is_owner(actor_id) else "Host"
    session.paused = True
    session.auto_paused = False
    session.paused_by_label = role_title.upper()
    session.current_q_accepting = False
    session.resume_event.clear()

    # Stop the active Telegram Quiz Poll cleanly so voting halts immediately
    await _safe_stop_poll(bot, session)

    await _safe_send_message(
        bot,
        session.chat_id,
        f"⏸ <b>Quiz Paused by {role_title} ({_h(actor_name)})</b>\n"
        "<i>Only the quiz Host or Main Owner can resume or stop.</i>",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("▶️ Resume (Host/Owner)", callback_data=f"lqctrl:{session.session_id}:resume"),
                    InlineKeyboardButton("🛑 Stop (Host/Owner)", callback_data=f"lqctrl:{session.session_id}:stop"),
                ]
            ]
        ),
        protect_content=session.protect_content,
    )
    return "⏸ Quiz paused."


async def _execute_resume(session: LiveQuizSession, actor_id: int, actor_name: str, bot: Any) -> str:
    if not session.paused:
        return "ℹ️ Quiz is already running."
    was_auto = session.auto_paused
    session.paused = False
    session.auto_paused = False
    session.consecutive_zero_answers = 0
    session.resume_event.set()
    if was_auto:
        who = f"{_h(actor_name)} (Inactivity Resume)"
    else:
        role_title = "Owner" if is_owner(actor_id) else "Host"
        who = f"{role_title} ({_h(actor_name)})"
    await _safe_send_message(
        bot,
        session.chat_id,
        f"▶️ <b>Quiz Resumed by {who}!</b> Continuing live session...",
        protect_content=session.protect_content,
    )
    return "▶️ Quiz resumed!"


async def _execute_stop(session: LiveQuizSession, actor_id: int, actor_name: str, bot: Any) -> str:
    if session.stopped:
        return "ℹ️ Quiz is already stopping."
    role_title = "Owner" if is_owner(actor_id) else "Host"
    session.stopped = True
    session.stopped_by_user_id = actor_id
    session.current_q_accepting = False
    session.paused = False
    session.auto_paused = False
    session.resume_event.set()

    # Stop the active Telegram Quiz Poll cleanly before generating final scorecard
    await _safe_stop_poll(bot, session)

    await _safe_send_message(
        bot,
        session.chat_id,
        f"🛑 <b>Live Quiz Stopped by {role_title} ({_h(actor_name)}).</b>\nGenerating final scorecard &amp; notes...",
        protect_content=session.protect_content,
    )
    return "🛑 Stopping quiz..."


async def cb_live_control(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle inline Pause / Resume / Stop buttons:
    - Pause, Stop, and Manual Resume: ONLY `started_by` OR `is_owner(user.id)`.
    - Auto-Pause Resume (`session.auto_paused == True`): ANY group member can tap Resume (never Stop).
    """
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    if query is None or not query.data or user is None or chat is None:
        return

    parts = query.data.split(":")
    if len(parts) != 3:
        await query.answer()
        return

    _, sid, action = parts
    session = ACTIVE_SESSIONS.get(chat.id)
    if session is None or session.session_id != sid:
        await query.answer("ℹ️ No matching active live quiz.", show_alert=False)
        return

    actor_name = user.full_name or user.first_name or str(user.id)

    if action == "pause":
        if not _can_pause_or_stop(user.id, session):
            await query.answer(HOST_ONLY_DENIED_MSG, show_alert=True)
            return
        reply = await _execute_pause(session, user.id, actor_name, context.bot)
        await query.answer(reply, show_alert=False)

    elif action == "stop":
        if not _can_pause_or_stop(user.id, session):
            await query.answer(HOST_ONLY_DENIED_MSG, show_alert=True)
            return
        reply = await _execute_stop(session, user.id, actor_name, context.bot)
        await query.answer(reply, show_alert=False)

    elif action == "resume":
        if not _can_resume(user.id, session):
            await query.answer(HOST_ONLY_DENIED_MSG, show_alert=True)
            return
        reply = await _execute_resume(session, user.id, actor_name, context.bot)
        await query.answer(reply, show_alert=False)


async def cmd_pause_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Text command: /pause — strictly Host (`started_by`) or Main Owner (`is_owner`)."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if user is None or chat is None or msg is None:
        return

    session = ACTIVE_SESSIONS.get(chat.id)
    if session is None:
        if await _can_launch_or_schedule(user.id):
            await msg.reply_text("ℹ️ No live quiz is currently running in this chat.")
        return

    if not _can_pause_or_stop(user.id, session):
        await msg.reply_text(HOST_ONLY_DENIED_MSG)
        return

    await _execute_pause(session, user.id, user.full_name or str(user.id), context.bot)


async def cmd_resume_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Text command: /resume
    - Auto-paused (4 consecutive unanswered Qs): ANY group member allowed.
    - Manually paused: strictly Host (`started_by`) or Main Owner (`is_owner`).
    """
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if user is None or chat is None or msg is None:
        return

    session = ACTIVE_SESSIONS.get(chat.id)
    if session is None:
        if await _can_launch_or_schedule(user.id):
            await msg.reply_text("ℹ️ No live quiz is currently running in this chat.")
        return

    if not _can_resume(user.id, session):
        await msg.reply_text(HOST_ONLY_DENIED_MSG)
        return

    await _execute_resume(session, user.id, user.full_name or str(user.id), context.bot)


async def cmd_stop_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Text command: /stop — strictly Host (`started_by`) or Main Owner (`is_owner`)."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if user is None or chat is None or msg is None:
        return

    session = ACTIVE_SESSIONS.get(chat.id)
    if session is None:
        if await _can_launch_or_schedule(user.id):
            await msg.reply_text("ℹ️ No live quiz is currently running in this chat.")
        return

    if not _can_pause_or_stop(user.id, session):
        await msg.reply_text(HOST_ONLY_DENIED_MSG)
        return

    await _execute_stop(session, user.id, user.full_name or str(user.id), context.bot)


# =============================================================================
# REPORT QUESTION & PERSONAL REVISION NOTES PDF CALLBACKS
# =============================================================================

async def cb_report_question(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Forward 🚩 Question Reports directly to OWNER_ID with complete context."""
    query = update.callback_query
    user = update.effective_user
    if query is None or not query.data or user is None:
        return

    token = query.data.split(":", 1)[1]
    meta = REPORTABLE_QUESTIONS.get(token)
    if meta is None:
        await query.answer("ℹ️ Report window for this question has expired.", show_alert=False)
        return

    reporters: set[int] = meta.setdefault("reporters", set())
    if user.id in reporters:
        await query.answer("✅ You have already reported this question to the Owner.", show_alert=False)
        return
    reporters.add(user.id)

    c_idx = int(meta.get("correct_index", 0))
    opts = meta.get("options") or []
    opt_text = "\n".join(
        f"{'✅' if i == c_idx else '•'} ({OPTION_LABELS[i] if i < len(OPTION_LABELS) else i + 1}) {_h(o)}"
        for i, o in enumerate(opts)
    )
    reporter_handle = f" (@{_h(user.username)})" if user.username else ""

    report_msg = (
        f"🚩 <b>QUESTION REPORT RECEIVED</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Reported By:</b> {_h(user.full_name)}{reporter_handle} (<code>{user.id}</code>)\n"
        f"📍 <b>Chat ID:</b> <code>{meta['chat_id']}</code>\n"
        f"🆔 <b>Quiz:</b> {_h(meta['quiz_title'])} (<code>{_h(meta['quiz_id'])}</code>)\n"
        f"❓ <b>Question #{meta['q_number']}</b> (<code>{_h(meta['q_id'])}</code>)\n\n"
        f"<b>{_h(_truncate(meta['question'], 1000))}</b>\n\n"
        f"{opt_text}\n\n"
        f"💡 <b>Stored Explanation:</b> {_h(_truncate(meta.get('explanation', '—'), 500))}"
    )

    try:
        await context.bot.send_message(
            chat_id=settings.OWNER_ID,
            text=_truncate(report_msg, 4050),
            parse_mode=ParseMode.HTML,
        )
        await query.answer("🚩 Question reported to the Bot Owner for review. Thank you!", show_alert=True)
    except TelegramError as exc:
        logger.warning("Failed sending question report to OWNER_ID: %s", exc)
        await query.answer("⚠️ Could not reach Bot Owner right now. Please try later.", show_alert=True)


async def cb_personal_revision_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Generate & send a Personal Revision Notes PDF containing ONLY the clicking user's
    wrong or skipped questions from MongoDB (`user_attempts`).
    """
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    if query is None or not query.data or user is None or chat is None:
        return

    qid = query.data.split(":", 1)[1].strip().upper()
    latest_attempt = await db.get_latest_user_attempt(user.id, qid)
    if latest_attempt is None:
        await query.answer(
            "ℹ️ No attempt found for you in this quiz. Participate in a quiz first!",
            show_alert=True,
        )
        return

    wrong_or_skipped = list(latest_attempt.get("wrong_or_skipped_questions") or [])
    if not wrong_or_skipped:
        await query.answer(
            "🎉 Perfect score! You have 0 wrong or skipped questions to revise in this quiz!",
            show_alert=True,
        )
        return

    await query.answer("📘 Generating your Personal Revision PDF...", show_alert=False)

    quiz = await db.get_quiz(qid) or {
        "quiz_id": qid,
        "title": latest_attempt.get("quiz_title", "Personal Revision Notes"),
        "subject": "Revision",
        "topic": "Wrong & Skipped Questions",
        "questions": wrong_or_skipped,
    }
    preset = await db.get_default_pdf_preset(settings.OWNER_ID)
    protect = await db.get_protect_content()
    user_display = user.full_name or user.first_name or f"User_{user.id}"

    pdf_path: Path | None = None
    try:
        try:
            from utils.pdf_maker import generate_revision_notes_pdf

            pdf_path = await asyncio.to_thread(
                generate_revision_notes_pdf,
                quiz=quiz,
                wrong_or_skipped=wrong_or_skipped,
                user_name=user_display,
                attempt=latest_attempt,
                preset=preset,
            )
        except (ImportError, AttributeError):
            from utils.pdf_maker import generate_quiz_notes_pdf

            rev_quiz = dict(quiz)
            rev_quiz["title"] = f"Personal Revision Notes — {quiz.get('title', qid)} ({user_display})"
            rev_quiz["questions"] = wrong_or_skipped
            rev_quiz["total_questions"] = len(wrong_or_skipped)
            pdf_path = await asyncio.to_thread(generate_quiz_notes_pdf, quiz=rev_quiz, preset=preset)

        caption = (
            f"📘 <b>Personal Revision Notes PDF</b>\n"
            f"👤 <b>Student:</b> {_h(user_display)}\n"
            f"📝 <b>Quiz:</b> {_h(quiz.get('title', qid))} (<code>{_h(qid)}</code>)\n"
            f"🎯 <b>Wrong / Skipped Questions Included:</b> {len(wrong_or_skipped)}"
        )
        filename = f"Revision_{qid}_{user.id}.pdf"

        try:
            with pdf_path.open("rb") as fp:
                await context.bot.send_document(
                    chat_id=user.id,
                    document=fp,
                    filename=filename,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    protect_content=protect,
                )
            if chat.id != user.id:
                await _safe_send_message(
                    context.bot,
                    chat.id,
                    f"📩 {_h(user_display)}, your <b>Personal Revision PDF</b> ({len(wrong_or_skipped)} wrong/skipped Qs) has been sent to your DM!",
                )
        except Forbidden:
            with pdf_path.open("rb") as fp:
                await context.bot.send_document(
                    chat_id=chat.id,
                    document=fp,
                    filename=filename,
                    caption=caption + "\n<i>(Start the bot in DM to receive future revision PDFs privately.)</i>",
                    parse_mode=ParseMode.HTML,
                    protect_content=protect,
                )
    except ImportError:
        await _safe_send_message(
            context.bot,
            chat.id,
            "⚠️ Revision PDF generator (`utils/pdf_maker.py`) is not deployed yet.",
        )
    except Exception as exc:
        logger.exception("Personal Revision PDF generation failed for user=%s quiz=%s", user.id, qid)
        await _safe_send_message(
            context.bot,
            chat.id,
            f"❌ Failed generating personal revision PDF: {_h(exc)}",
        )
    finally:
        if pdf_path is not None:
            try:
                pdf_path.unlink(missing_ok=True)
            except OSError:
                pass


# =============================================================================
# HANDLER REGISTRATION FACTORY
# =============================================================================

def get_live_quiz_handlers() -> list[BaseHandler[Any, Any]]:
    """Return all live quiz handlers (including Native PollAnswerHandler) for main.py registration."""
    return [
        # Real-time Native Quiz Poll Vote Tracker
        PollAnswerHandler(handle_poll_answer),
        # Launch & Deep-link commands (Main Owner & Authorized Operators)
        CommandHandler(["startquiz", "livequiz"], cmd_startquiz),
        CommandHandler("start", cmd_start_deeplink_group, filters=filters.ChatType.GROUPS),
        CommandHandler("schedulelive", cmd_schedulelive),
        CommandHandler(["scheduled", "cancelschedule"], cmd_cancelschedule),
        # Host-Only / Main Owner Override / Auto-Pause Resume text controls
        CommandHandler("pause", cmd_pause_quiz),
        CommandHandler("resume", cmd_resume_quiz),
        CommandHandler("stop", cmd_stop_quiz),
        # Callbacks (Mode Picker, Host/Owner Controls, Report Question, Personal Revision PDF)
        CallbackQueryHandler(cb_select_live_mode, pattern=r"^lqmode:.+:(?:normal|sudden_death|survival_3|fastest_finger)$"),
        CallbackQueryHandler(cb_live_control, pattern=r"^lqctrl:[a-f0-9]+:(?:pause|resume|stop)$"),
        CallbackQueryHandler(cb_report_question, pattern=r"^lqrep:[a-f0-9]+$"),
        CallbackQueryHandler(cb_personal_revision_pdf, pattern=r"^revpdf:.+$"),
    ]
