# -*- coding: utf-8 -*-
"""
Live Telegram Poll Quiz Engine & IST Scheduler.
Features:
  - Instant launch (/start_quiz <quiz_id>) & IST scheduled launch (/schedule_quiz <quiz_id> <YYYY-MM-DD HH:MM>)
  - MongoDB persistence + startup restoration (`restore_scheduled_quizzes`)
  - 5-minute pre-quiz alert with "Notify Me / Ready 🔔" button
  - Formatted Quiz Card + live edited countdown (`3... 2... 1... Let's Go! 🚀`)
  - 4 Distinct Quiz Modes:
      1. Normal Mode (Standard timed quiz + negative marking)
      2. 1-Strike Sudden Death (1 wrong answer eliminates participant)
      3. 3-Lifeline Survival (3 hearts ❤️❤️❤️; losing all 3 eliminates participant)
      4. Fastest Finger First (Timestamp speed bonus points for fastest correct answers)
  - Owner-only inline controls (`⏸ Pause`, `▶️ Resume`, `⏹ Stop`) + 3-question inactivity auto-pause
  - Post-question concise explanation + inline `🚩 Report Question` button
  - End-of-quiz MongoDB persistence (`user_results`, `user_wrong_questions`) + hooks to `generators.py`
"""

import asyncio
import html
import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from bson import ObjectId
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Poll, Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    PollAnswerHandler,
)

from auth import operator_only
from config import config
from database import db

logger = logging.getLogger("quiz_bot.live_engine")

IST = ZoneInfo("Asia/Kolkata")

# Telegram native poll character limits
POLL_QUESTION_MAX_LEN = 300
POLL_OPTION_MAX_LEN = 100
POLL_EXPLANATION_MAX_LEN = 200

MODE_LABELS: Dict[str, str] = {
    "normal": "Mode 1: Normal Mode 🎯",
    "sudden_death": "Mode 2: 1-Strike Sudden Death 💀",
    "survival_3": "Mode 3: 3-Lifeline Survival ❤️❤️❤️",
    "fastest_finger": "Mode 4: Fastest Finger First ⚡",
}


# -----------------------------------------------------------------------------
# In-Memory Session & Participant Models (Isolated Per Chat)
# -----------------------------------------------------------------------------
@dataclass
class ParticipantState:
    user_id: int
    user_name: str
    score: float = 0.0
    correct_count: int = 0
    wrong_count: int = 0
    hearts: int = 3
    eliminated: bool = False
    total_response_time: float = 0.0
    answered_count: int = 0
    answered_q_indices: Set[int] = field(default_factory=set)
    wrong_original_indices: Set[int] = field(default_factory=set)


@dataclass
class ActiveQuizSession:
    session_id: str
    chat_id: int
    creator_id: int
    quiz_id: str
    title: str
    subject: str
    topic: str
    timer: int
    negative_marking: float
    mode: str
    prepared_questions: List[Dict[str, Any]]
    current_index: int = 0
    paused: bool = False
    stopped: bool = False
    consecutive_no_answer_qs: int = 0
    current_poll_id: Optional[str] = None
    current_poll_message_id: Optional[int] = None
    current_q_start_ts: float = 0.0
    current_q_correct_arrivals: List[Tuple[float, int]] = field(default_factory=list)
    current_q_answered_users: Set[int] = field(default_factory=set)
    participants: Dict[int, ParticipantState] = field(default_factory=dict)
    controller_message_id: Optional[int] = None
    ready_users: Set[int] = field(default_factory=set)


# Global registries keyed by chat_id / poll_id
ACTIVE_SESSIONS: Dict[int, ActiveQuizSession] = {}
POLL_TO_CHAT: Dict[str, int] = {}
PENDING_SETUP: Dict[str, Dict[str, Any]] = {}


# -----------------------------------------------------------------------------
# Helper Utilities
# -----------------------------------------------------------------------------
def _format_user_display_name(user: Any) -> str:
    if not user:
        return "Participant"
    full = " ".join(filter(None, [getattr(user, "first_name", ""), getattr(user, "last_name", "")])).strip()
    if full:
        return full
    if getattr(user, "username", None):
        return f"@{user.username}"
    return f"User_{user.id}"


def _prepare_questions_for_session(
    raw_questions: List[Dict[str, Any]],
    shuffle_questions: bool,
    shuffle_options: bool,
) -> List[Dict[str, Any]]:
    """
    Create a session copy of questions preserving each question's `original_index`
    so `user_wrong_questions` and `reported_questions` map accurately to MongoDB.
    """
    indexed: List[Dict[str, Any]] = []
    for orig_idx, q in enumerate(raw_questions):
        opts = list(q.get("options", []))[:4]
        if len(opts) < 4:
            continue
        c_idx = int(q.get("correct_index", 0))
        if c_idx < 0 or c_idx >= len(opts):
            c_idx = 0

        if shuffle_options:
            paired = list(enumerate(opts))
            random.shuffle(paired)
            new_opts = [text for _, text in paired]
            new_c_idx = next(i for i, (old_i, _) in enumerate(paired) if old_i == c_idx)
        else:
            new_opts = opts
            new_c_idx = c_idx

        indexed.append(
            {
                "original_index": orig_idx,
                "question": str(q.get("question", "")).strip(),
                "options": new_opts,
                "correct_index": new_c_idx,
                "explanation": str(q.get("explanation", "") or "").strip(),
            }
        )

    if shuffle_questions:
        random.shuffle(indexed)

    return indexed


def _truncate_text(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _controller_keyboard(session: ActiveQuizSession) -> InlineKeyboardMarkup:
    if session.paused:
        toggle_btn = InlineKeyboardButton("▶️ Resume", callback_data=f"qzctrl:resume:{session.chat_id}")
    else:
        toggle_btn = InlineKeyboardButton("⏸ Pause", callback_data=f"qzctrl:pause:{session.chat_id}")
    stop_btn = InlineKeyboardButton("⏹ Stop", callback_data=f"qzctrl:stop:{session.chat_id}")
    return InlineKeyboardMarkup([[toggle_btn, stop_btn]])


def _mode_selection_keyboard(setup_token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("1️⃣ Normal Mode 🎯", callback_data=f"qzmode:{setup_token}:normal")],
            [InlineKeyboardButton("2️⃣ 1-Strike Sudden Death 💀", callback_data=f"qzmode:{setup_token}:sudden_death")],
            [InlineKeyboardButton("3️⃣ 3-Lifeline Survival ❤️❤️❤️", callback_data=f"qzmode:{setup_token}:survival_3")],
            [InlineKeyboardButton("4️⃣ Fastest Finger First ⚡", callback_data=f"qzmode:{setup_token}:fastest_finger")],
            [InlineKeyboardButton("❌ Cancel", callback_data=f"qzmode:{setup_token}:cancel")],
        ]
    )


def _format_quiz_card(
    quiz_doc: Dict[str, Any],
    mode: str,
    scheduled_str: Optional[str] = None,
) -> str:
    q_count = len(quiz_doc.get("questions", []))
    neg = quiz_doc.get("negative_marking", 0)
    timer = quiz_doc.get("timer", 30)
    mode_label = MODE_LABELS.get(mode, mode)

    lines = [
        "🏆 *LIVE QUIZ ANNOUNCEMENT* 🏆",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📌 *Title:* {quiz_doc.get('title', 'Untitled Quiz')}",
        f"🆔 *Quiz ID:* `{quiz_doc.get('quiz_id')}`",
        f"📘 *Subject:* {quiz_doc.get('subject', 'General')}",
        f"🔖 *Topic:* {quiz_doc.get('topic', 'Mixed')}",
        f"❓ *Total Questions:* {q_count}",
        f"⏱️ *Timer:* {timer} sec / question",
        f"➖ *Negative Marking:* -{neg}",
        f"🎮 *Mode:* {mode_label}",
    ]
    if scheduled_str:
        lines.append(f"🗓️ *Scheduled (IST):* `{scheduled_str}`")
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)


def _clear_chat_jobs(job_queue: Any, chat_id: int) -> None:
    if not job_queue:
        return
    for job in job_queue.jobs():
        if job.name and job.name.startswith(f"live_quiz_{chat_id}_"):
            job.schedule_removal()


# -----------------------------------------------------------------------------
# Commands: /start_quiz & /schedule_quiz
# -----------------------------------------------------------------------------
@operator_only
async def start_quiz_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Instant Quiz Launch: `/start_quiz <quiz_id>`
    Prompts operator to select one of the 4 quiz modes via inline buttons.
    """
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat:
        return

    if chat.id in ACTIVE_SESSIONS:
        await message.reply_text(
            "⚠️ इस चैट में पहले से एक लाइव क्विज़ चल रहा है! पहले उसे `⏹ Stop` करें।",
            parse_mode="Markdown",
        )
        return

    if not context.args or len(context.args) < 1:
        await message.reply_text(
            "⚠️ कृपया Quiz ID दें।\nUsage: `/start_quiz <quiz_id>`",
            parse_mode="Markdown",
        )
        return

    quiz_id = context.args[0].strip()
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        await message.reply_text(f"❌ Quiz ID `{quiz_id}` डेटाबेस में नहीं मिला।", parse_mode="Markdown")
        return

    if not quiz_doc.get("questions"):
        await message.reply_text(f"⚠️ Quiz `{quiz_id}` में कोई प्रश्न नहीं है।", parse_mode="Markdown")
        return

    setup_token = uuid.uuid4().hex[:10]
    PENDING_SETUP[setup_token] = {
        "action": "instant",
        "chat_id": chat.id,
        "creator_id": user.id,
        "quiz_id": quiz_id,
    }

    await message.reply_text(
        f"🎮 *Select Quiz Mode for* `{quiz_id}` ({quiz_doc.get('title')})\n\n"
        "• **Mode 1 (Normal):** Standard timed quiz with negative marking.\n"
        "• **Mode 2 (1-Strike Sudden Death):** 1 wrong answer = immediate elimination.\n"
        "• **Mode 3 (3-Lifeline Survival):** 3 hearts (❤️❤️❤️); 3 mistakes = elimination.\n"
        "• **Mode 4 (Fastest Finger First):** Speed bonus points for fastest correct answers.",
        parse_mode="Markdown",
        reply_markup=_mode_selection_keyboard(setup_token),
    )


@operator_only
async def schedule_quiz_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Scheduled Quiz Launch (IST): `/schedule_quiz <quiz_id> <YYYY-MM-DD HH:MM>`
    Example: `/schedule_quiz BPSC01 2026-12-06 20:30`
    """
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat:
        return

    if not context.args or len(context.args) < 3:
        await message.reply_text(
            "⚠️ सही फ़ॉर्मेट का उपयोग करें (IST समय):\n"
            "Usage: `/schedule_quiz <quiz_id> <YYYY-MM-DD HH:MM>`\n"
            "Example: `/schedule_quiz BPSC01 2026-12-06 20:30`",
            parse_mode="Markdown",
        )
        return

    quiz_id = context.args[0].strip()
    dt_str = f"{context.args[1].strip()} {context.args[2].strip()}"

    try:
        naive_dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M")
        scheduled_ist = naive_dt.replace(tzinfo=IST)
    except ValueError:
        await message.reply_text(
            "⚠️ गलत दिनांक/समय फ़ॉर्मेट! कृपया `YYYY-MM-DD HH:MM` (24-hour IST) का उपयोग करें।\n"
            "Example: `2026-12-06 20:30`",
            parse_mode="Markdown",
        )
        return

    now_ist = datetime.now(IST)
    if scheduled_ist <= now_ist + timedelta(seconds=15):
        await message.reply_text(
            f"⚠️ शेड्यूल समय भविष्य (IST) का होना चाहिए।\n"
            f"वर्तमान IST समय: `{now_ist.strftime('%Y-%m-%d %H:%M:%S')}`",
            parse_mode="Markdown",
        )
        return

    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        await message.reply_text(f"❌ Quiz ID `{quiz_id}` डेटाबेस में नहीं मिला।", parse_mode="Markdown")
        return

    setup_token = uuid.uuid4().hex[:10]
    PENDING_SETUP[setup_token] = {
        "action": "schedule",
        "chat_id": chat.id,
        "creator_id": user.id,
        "quiz_id": quiz_id,
        "scheduled_time_ist": scheduled_ist.isoformat(),
    }

    await message.reply_text(
        f"🗓️ *Schedule Quiz:* `{quiz_id}` at `{scheduled_ist.strftime('%Y-%m-%d %H:%M IST')}`\n\n"
        "कृपया इस शेड्यूल्ड क्विज़ के लिए गेम मोड चुनें:",
        parse_mode="Markdown",
        reply_markup=_mode_selection_keyboard(setup_token),
    )


# -----------------------------------------------------------------------------
# Mode Selection Callback (Triggers Instant Start OR Persists Schedule)
# -----------------------------------------------------------------------------
async def handle_mode_selection_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer()
        return

    _, setup_token, selected_mode = parts
    setup = PENDING_SETUP.get(setup_token)
    if not setup:
        await query.answer("⚠️ यह सेशन समाप्त हो चुका है। कृपया कमांड दोबारा चलाएँ।", show_alert=True)
        return

    if user.id != setup["creator_id"] and user.id != config.SUPER_ADMIN_ID:
        await query.answer("🚫 केवल क्विज़ शुरू करने वाला ऑपरेटर ही मोड चुन सकता है।", show_alert=True)
        return

    await query.answer()
    PENDING_SETUP.pop(setup_token, None)

    if selected_mode == "cancel":
        await query.edit_message_text("❌ Quiz launch cancelled.")
        return

    quiz_id = setup["quiz_id"]
    chat_id = setup["chat_id"]
    creator_id = setup["creator_id"]
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        await query.edit_message_text(f"❌ Quiz `{quiz_id}` not found.", parse_mode="Markdown")
        return

    if setup["action"] == "instant":
        await query.edit_message_text(
            f"✅ Mode selected: *{MODE_LABELS.get(selected_mode, selected_mode)}*\n"
            "🚀 Preparing live session...",
            parse_mode="Markdown",
        )
        await _launch_quiz_session(
            application=context.application,
            chat_id=chat_id,
            creator_id=creator_id,
            quiz_doc=quiz_doc,
            mode=selected_mode,
        )
        return

    # Scheduled launch
    scheduled_ist = datetime.fromisoformat(setup["scheduled_time_ist"]).astimezone(IST)
    schedule_doc = {
        "chat_id": chat_id,
        "quiz_id": quiz_id,
        "scheduled_time_ist": scheduled_ist.isoformat(),
        "mode": selected_mode,
        "creator_id": creator_id,
        "status": "pending",
        "created_at": datetime.now(timezone.utc),
    }
    inserted_id = await db.add_scheduled_quiz(schedule_doc)
    schedule_id_str = str(inserted_id)

    _register_schedule_jobs(
        application=context.application,
        schedule_id=schedule_id_str,
        chat_id=chat_id,
        quiz_id=quiz_id,
        scheduled_ist=scheduled_ist,
        mode=selected_mode,
        creator_id=creator_id,
    )

    formatted_time = scheduled_ist.strftime("%d %b %Y, %I:%M %p IST")
    card_text = _format_quiz_card(quiz_doc, selected_mode, scheduled_str=formatted_time)
    await query.edit_message_text(
        f"✅ *Quiz Scheduled Successfully!*\n\n{card_text}\n"
        "⏰ स्टार्ट से 5 मिनट पहले ऑटोमैटिक रिमाइंडर अलर्ट भेजा जाएगा।",
        parse_mode="Markdown",
    )


# -----------------------------------------------------------------------------
# Scheduler Registration & Startup Restoration
# -----------------------------------------------------------------------------
def _register_schedule_jobs(
    application: Application,
    schedule_id: str,
    chat_id: int,
    quiz_id: str,
    scheduled_ist: datetime,
    mode: str,
    creator_id: int,
) -> None:
    """Register both the T-5m pre-quiz reminder and exact T-0 start job in PTB JobQueue."""
    job_queue = application.job_queue
    if not job_queue:
        logger.error("JobQueue is not available on Application; cannot schedule quiz.")
        return

    now_ist = datetime.now(IST)
    if scheduled_ist <= now_ist:
        # Trigger immediately if slightly overdue after restart
        run_at = now_ist + timedelta(seconds=3)
    else:
        run_at = scheduled_ist

    payload = {
        "schedule_id": schedule_id,
        "chat_id": chat_id,
        "quiz_id": quiz_id,
        "mode": mode,
        "creator_id": creator_id,
        "scheduled_ist": scheduled_ist.isoformat(),
    }

    # 1. Pre-quiz 5-minute alert
    alert_time = scheduled_ist - timedelta(minutes=5)
    if alert_time > now_ist + timedelta(seconds=5):
        job_queue.run_once(
            callback=_job_pre_quiz_alert,
            when=alert_time,
            data=payload,
            name=f"sched_alert_{schedule_id}",
        )

    # 2. Exact scheduled start job
    job_queue.run_once(
        callback=_job_execute_scheduled_quiz,
        when=run_at,
        data=payload,
        name=f"sched_start_{schedule_id}",
    )
    logger.info(
        "Registered scheduled quiz %s (quiz_id=%s, chat_id=%s) for %s",
        schedule_id,
        quiz_id,
        chat_id,
        scheduled_ist.isoformat(),
    )


async def restore_scheduled_quizzes(application: Application) -> None:
    """
    Reload pending scheduled quizzes from MongoDB on server startup so
    scheduled quizzes trigger reliably even after a Render restart.
    """
    try:
        pending_list = await db.get_pending_schedules()
        restored_count = 0
        now_ist = datetime.now(IST)

        for item in pending_list:
            sched_id = str(item["_id"])
            raw_time = item.get("scheduled_time_ist")
            if isinstance(raw_time, datetime):
                scheduled_ist = raw_time.astimezone(IST) if raw_time.tzinfo else raw_time.replace(tzinfo=IST)
            else:
                scheduled_ist = datetime.fromisoformat(str(raw_time)).astimezone(IST)

            # Skip stale schedules older than 30 minutes past due
            if scheduled_ist < now_ist - timedelta(minutes=30):
                assert db.scheduled_quizzes is not None
                await db.scheduled_quizzes.update_one(
                    {"_id": item["_id"]}, {"$set": {"status": "expired"}}
                )
                continue

            _register_schedule_jobs(
                application=application,
                schedule_id=sched_id,
                chat_id=int(item["chat_id"]),
                quiz_id=str(item["quiz_id"]),
                scheduled_ist=scheduled_ist,
                mode=str(item.get("mode", "normal")),
                creator_id=int(item.get("creator_id", config.SUPER_ADMIN_ID)),
            )
            restored_count += 1

        logger.info("🔄 Restored %d pending scheduled quiz(zes) from MongoDB.", restored_count)
    except Exception as exc:
        logger.exception("Failed to restore scheduled quizzes: %s", exc)


async def _job_pre_quiz_alert(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sends T-5 minutes reminder alert with 'Notify Me / Ready 🔔' button."""
    data = context.job.data or {}
    chat_id = data["chat_id"]
    quiz_id = data["quiz_id"]
    mode = data["mode"]
    schedule_id = data["schedule_id"]

    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        return

    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Notify Me / Ready 🔔", callback_data=f"qzready:{schedule_id}")]]
    )
    alert_text = (
        "⏰ *5-MINUTE QUIZ REMINDER!* ⏰\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 *Quiz:* {quiz_doc.get('title')} (`{quiz_id}`)\n"
        f"📘 *Subject:* {quiz_doc.get('subject')} | *Topic:* {quiz_doc.get('topic')}\n"
        f"🎮 *Mode:* {MODE_LABELS.get(mode, mode)}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "तैयार हो जाइए! क्विज़ ठीक **5 मिनट** में शुरू होगा। नीचे बटन दबाकर अपनी उपस्थिति दर्ज करें 👇"
    )
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=alert_text,
            parse_mode="Markdown",
            reply_markup=kb,
        )
    except TelegramError as exc:
        logger.warning("Failed sending pre-quiz alert to chat %s: %s", chat_id, exc)


async def handle_ready_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    name = _format_user_display_name(user)
    await query.answer(f"🔔 {name}, आप इस क्विज़ के लिए Ready हैं! Best of luck!", show_alert=False)


async def _job_execute_scheduled_quiz(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Executes at exact scheduled IST time, marks schedule triggered, and starts quiz."""
    data = context.job.data or {}
    schedule_id = data["schedule_id"]
    chat_id = data["chat_id"]
    quiz_id = data["quiz_id"]
    mode = data["mode"]
    creator_id = data["creator_id"]

    assert db.scheduled_quizzes is not None
    try:
        await db.scheduled_quizzes.update_one(
            {"_id": ObjectId(schedule_id)},
            {"$set": {"status": "started", "started_at": datetime.now(timezone.utc)}},
        )
    except Exception as exc:
        logger.warning("Could not update schedule status for %s: %s", schedule_id, exc)

    if chat_id in ACTIVE_SESSIONS:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ Scheduled quiz `{quiz_id}` skipped because another quiz is currently active in this chat.",
                parse_mode="Markdown",
            )
        except TelegramError:
            pass
        return

    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        return

    await _launch_quiz_session(
        application=context.application,
        chat_id=chat_id,
        creator_id=creator_id,
        quiz_doc=quiz_doc,
        mode=mode,
    )


# -----------------------------------------------------------------------------
# Live Quiz Session Launcher, Countdown & Question Loop
# -----------------------------------------------------------------------------
async def _launch_quiz_session(
    application: Application,
    chat_id: int,
    creator_id: int,
    quiz_doc: Dict[str, Any],
    mode: str,
) -> None:
    prepared = _prepare_questions_for_session(
        raw_questions=quiz_doc.get("questions", []),
        shuffle_questions=bool(quiz_doc.get("shuffle_questions", False)),
        shuffle_options=bool(quiz_doc.get("shuffle_options", False)),
    )
    if not prepared:
        await application.bot.send_message(chat_id=chat_id, text="⚠️ No valid questions available in this quiz.")
        return

    session = ActiveQuizSession(
        session_id=uuid.uuid4().hex[:12],
        chat_id=chat_id,
        creator_id=creator_id,
        quiz_id=str(quiz_doc["quiz_id"]),
        title=str(quiz_doc.get("title", "Live Quiz")),
        subject=str(quiz_doc.get("subject", "General")),
        topic=str(quiz_doc.get("topic", "Mixed")),
        timer=int(quiz_doc.get("timer", 30)),
        negative_marking=float(quiz_doc.get("negative_marking", 0.0)),
        mode=mode,
        prepared_questions=prepared,
    )
    ACTIVE_SESSIONS[chat_id] = session

    try:
        # 1. Send formatted quiz card + owner-only controller buttons
        card_text = _format_quiz_card(quiz_doc, mode)
        ctrl_msg = await application.bot.send_message(
            chat_id=chat_id,
            text=f"{card_text}\n🎛️ *Host Controls:* (Only quiz host can control)",
            parse_mode="Markdown",
            reply_markup=_controller_keyboard(session),
        )
        session.controller_message_id = ctrl_msg.message_id

        # 2. Live edited countdown: 3... 2... 1... Let's Go! 🚀
        countdown_msg = await application.bot.send_message(chat_id=chat_id, text="⏳ Starting in **3...**", parse_mode="Markdown")
        for step_text in ("⏳ Starting in **2...**", "⏳ Starting in **1...**", "🚀 **Let's Go!**"):
            await asyncio.sleep(1.0)
            if session.stopped:
                return
            try:
                await countdown_msg.edit_text(step_text, parse_mode="Markdown")
            except BadRequest:
                pass

        await asyncio.sleep(0.5)
        if not session.stopped:
            await _post_next_question(application, session)

    except Exception as exc:
        logger.exception("Error launching quiz session in chat %s: %s", chat_id, exc)
        ACTIVE_SESSIONS.pop(chat_id, None)


async def _post_next_question(application: Application, session: ActiveQuizSession) -> None:
    """Post the current question as a native Telegram Quiz Poll and schedule timer expiry."""
    if session.stopped or session.paused:
        return

    total_q = len(session.prepared_questions)
    if session.current_index >= total_q:
        await _finalize_quiz_session(application, session)
        return

    q_item = session.prepared_questions[session.current_index]
    q_num = session.current_index + 1

    header_prefix = f"[{q_num}/{total_q}] "
    poll_question = _truncate_text(header_prefix + q_item["question"], POLL_QUESTION_MAX_LEN)
    poll_options = [_truncate_text(opt, POLL_OPTION_MAX_LEN) for opt in q_item["options"]]

    # Reset per-question tracking
    session.current_q_correct_arrivals.clear()
    session.current_q_answered_users.clear()

    try:
        sent_msg = await application.bot.send_poll(
            chat_id=session.chat_id,
            question=poll_question,
            options=poll_options,
            type=Poll.QUIZ,
            correct_option_id=q_item["correct_index"],
            is_anonymous=False,
            open_period=min(max(session.timer, 5), 600),
            allows_multiple_answers=False,
        )
    except RetryAfter as retry_err:
        await asyncio.sleep(float(retry_err.retry_after) + 0.5)
        await _post_next_question(application, session)
        return
    except TelegramError as exc:
        logger.error("Failed sending poll for Q%d in chat %s: %s", q_num, session.chat_id, exc)
        session.current_index += 1
        await _post_next_question(application, session)
        return

    poll_id = sent_msg.poll.id
    session.current_poll_id = poll_id
    session.current_poll_message_id = sent_msg.message_id
    session.current_q_start_ts = time.monotonic()
    POLL_TO_CHAT[poll_id] = session.chat_id

    # Schedule question timeout callback
    if application.job_queue:
        application.job_queue.run_once(
            callback=_job_on_question_timeout,
            when=session.timer + 0.5,
            data={"chat_id": session.chat_id, "session_id": session.session_id, "q_index": session.current_index},
            name=f"live_quiz_{session.chat_id}_q_{session.current_index}",
        )


# -----------------------------------------------------------------------------
# PollAnswerHandler: Live Scoring Across All 4 Game Modes
# -----------------------------------------------------------------------------
async def handle_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    poll_answer = update.poll_answer
    if not poll_answer or not poll_answer.user:
        return

    poll_id = poll_answer.poll_id
    chat_id = POLL_TO_CHAT.get(poll_id)
    if chat_id is None:
        return

    session = ACTIVE_SESSIONS.get(chat_id)
    if not session or session.stopped or session.paused or session.current_poll_id != poll_id:
        return

    if not poll_answer.option_ids:
        return

    user = poll_answer.user
    user_id = user.id
    chosen_option = poll_answer.option_ids[0]
    elapsed = max(0.05, time.monotonic() - session.current_q_start_ts)

    q_idx = session.current_index
    if q_idx >= len(session.prepared_questions):
        return
    q_item = session.prepared_questions[q_idx]
    orig_q_idx = q_item["original_index"]
    is_correct = chosen_option == q_item["correct_index"]

    # Register participant if new
    if user_id not in session.participants:
        session.participants[user_id] = ParticipantState(
            user_id=user_id,
            user_name=_format_user_display_name(user),
            hearts=3,
        )
    p_state = session.participants[user_id]
    p_state.user_name = _format_user_display_name(user)

    # Prevent duplicate processing for the same question
    if q_idx in p_state.answered_q_indices:
        return
    p_state.answered_q_indices.add(q_idx)
    session.current_q_answered_users.add(user_id)

    # Eliminated players in Mode 2 / Mode 3 cannot score further points
    if p_state.eliminated:
        return

    p_state.answered_count += 1
    p_state.total_response_time += elapsed

    if is_correct:
        p_state.correct_count += 1
        base_point = 1.0

        if session.mode == "fastest_finger":
            # Award speed bonus based on arrival rank + response speed ratio
            session.current_q_correct_arrivals.append((elapsed, user_id))
            rank = len(session.current_q_correct_arrivals)
            rank_bonus = {1: 0.50, 2: 0.30, 3: 0.15}.get(rank, 0.05)
            speed_ratio = max(0.0, (session.timer - elapsed) / max(1, session.timer))
            p_state.score = round(p_state.score + base_point + rank_bonus + (0.25 * speed_ratio), 2)
        else:
            p_state.score = round(p_state.score + base_point, 2)
    else:
        p_state.wrong_count += 1
        p_state.wrong_original_indices.add(orig_q_idx)

        if session.mode == "sudden_death":
            # Mode 2: 1-Strike Sudden Death
            p_state.eliminated = True
            p_state.score = round(p_state.score - session.negative_marking, 2)
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"💀 *{html.escape(p_state.user_name)}* gave a wrong answer and is **ELIMINATED** (1-Strike Sudden Death)!",
                    parse_mode="Markdown",
                )
            except TelegramError:
                pass

        elif session.mode == "survival_3":
            # Mode 3: 3-Lifeline Survival
            p_state.hearts = max(0, p_state.hearts - 1)
            p_state.score = round(p_state.score - session.negative_marking, 2)
            hearts_bar = ("❤️" * p_state.hearts) + ("🖤" * (3 - p_state.hearts))
            if p_state.hearts == 0:
                p_state.eliminated = True
                msg_text = f"💔 *{p_state.user_name}* lost all 3 lifelines ({hearts_bar}) and is **ELIMINATED**!"
            else:
                msg_text = f"⚠️ *{p_state.user_name}* lost 1 heart! Remaining: {hearts_bar}"
            try:
                await context.bot.send_message(chat_id=chat_id, text=msg_text, parse_mode="Markdown")
            except TelegramError:
                pass

        else:
            # Mode 1 (Normal) & Mode 4 (Fastest Finger First)
            p_state.score = round(p_state.score - session.negative_marking, 2)


# -----------------------------------------------------------------------------
# Question Timer Expiry: Explanation, Report Button, Inactivity Check & Next Q
# -----------------------------------------------------------------------------
async def _job_on_question_timeout(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data or {}
    chat_id = data["chat_id"]
    session_id = data["session_id"]
    q_idx = data["q_index"]

    session = ACTIVE_SESSIONS.get(chat_id)
    if not session or session.session_id != session_id or session.stopped or session.paused:
        return
    if session.current_index != q_idx:
        return

    # Cleanup poll lookup
    if session.current_poll_id:
        POLL_TO_CHAT.pop(session.current_poll_id, None)
        session.current_poll_id = None

    q_item = session.prepared_questions[q_idx]
    orig_q_idx = q_item["original_index"]
    correct_letter = ["A", "B", "C", "D"][q_item["correct_index"]]
    correct_text = q_item["options"][q_item["correct_index"]]
    explanation = q_item.get("explanation") or "No detailed explanation provided for this question."

    # Track participants who did not answer this question as skipped/wrong for personal revision
    for uid, p_state in session.participants.items():
        if not p_state.eliminated and q_idx not in p_state.answered_q_indices:
            p_state.wrong_original_indices.add(orig_q_idx)

    # Check inactivity (3 consecutive unanswered questions -> auto-pause)
    if len(session.current_q_answered_users) == 0:
        session.consecutive_no_answer_qs += 1
    else:
        session.consecutive_no_answer_qs = 0

    report_kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🚩 Report Question",
                    callback_data=f"qzrep:{session.quiz_id}:{orig_q_idx}",
                )
            ]
        ]
    )

    exp_msg = (
        f"⏱️ *Time's Up! (Q{q_idx + 1}/{len(session.prepared_questions)})*\n"
        f"✅ *Correct Answer:* ({correct_letter}) {correct_text}\n"
        f"💡 *Explanation:* {explanation}"
    )
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=exp_msg,
            parse_mode="Markdown",
            reply_markup=report_kb,
        )
    except TelegramError as exc:
        logger.warning("Failed sending explanation in chat %s: %s", chat_id, exc)

    # Advance question pointer
    session.current_index += 1

    # Auto-pause if 3 consecutive questions had zero participation
    if session.consecutive_no_answer_qs >= 3 and session.current_index < len(session.prepared_questions):
        session.paused = True
        session.consecutive_no_answer_qs = 0
        await _update_controller_markup(context.application, session)
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    "⏸ *Quiz Auto-Paused Due to Inactivity!*\n"
                    "लगातार 3 प्रश्नों पर किसी ने उत्तर नहीं दिया। क्विज़ होस्ट ऊपर `▶️ Resume` दबाकर इसे फिर से शुरू कर सकते हैं।"
                ),
                parse_mode="Markdown",
            )
        except TelegramError:
            pass
        return

    # Brief 2.5s reading pause before posting the next question
    await asyncio.sleep(2.5)
    if not session.stopped and not session.paused:
        await _post_next_question(context.application, session)


# -----------------------------------------------------------------------------
# Owner-Only Inline Controls (Pause / Resume / Stop)
# -----------------------------------------------------------------------------
async def _update_controller_markup(application: Application, session: ActiveQuizSession) -> None:
    if not session.controller_message_id:
        return
    try:
        await application.bot.edit_message_reply_markup(
            chat_id=session.chat_id,
            message_id=session.controller_message_id,
            reply_markup=_controller_keyboard(session),
        )
    except BadRequest:
        pass


async def handle_controller_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer()
        return

    _, action, raw_chat_id = parts
    chat_id = int(raw_chat_id)
    session = ACTIVE_SESSIONS.get(chat_id)

    if not session:
        await query.answer("ℹ️ यह क्विज़ सेशन अब सक्रिय नहीं है।", show_alert=True)
        return

    # Strict Host / Super Admin ownership verification
    if user.id != session.creator_id and user.id != config.SUPER_ADMIN_ID:
        await query.answer(
            "🚫 केवल इस क्विज़ के Host (Creator) या Super Admin ही इसे कंट्रोल कर सकते हैं!",
            show_alert=True,
        )
        return

    if action == "pause":
        if session.paused:
            await query.answer("⏸ Quiz पहले से Paused है।")
            return
        session.paused = True
        _clear_chat_jobs(context.application.job_queue, chat_id)
        if session.current_poll_id:
            POLL_TO_CHAT.pop(session.current_poll_id, None)
            session.current_poll_id = None
        await query.answer("⏸ Quiz Paused!")
        await _update_controller_markup(context.application, session)
        await context.bot.send_message(
            chat_id=chat_id,
            text="⏸ *Quiz Paused by Host.* अगला प्रश्न `▶️ Resume` दबाने पर आएगा।",
            parse_mode="Markdown",
        )

    elif action == "resume":
        if not session.paused:
            await query.answer("▶️ Quiz पहले से चल रहा है।")
            return
        session.paused = False
        session.consecutive_no_answer_qs = 0
        await query.answer("▶️ Quiz Resumed!")
        await _update_controller_markup(context.application, session)
        await context.bot.send_message(
            chat_id=chat_id,
            text="▶️ *Quiz Resumed!* अगला प्रश्न लोड हो रहा है...",
            parse_mode="Markdown",
        )
        await _post_next_question(context.application, session)

    elif action == "stop":
        session.stopped = True
        _clear_chat_jobs(context.application.job_queue, chat_id)
        if session.current_poll_id:
            POLL_TO_CHAT.pop(session.current_poll_id, None)
            session.current_poll_id = None
        await query.answer("⏹ Quiz Stopped!")
        if session.controller_message_id:
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=session.controller_message_id,
                    reply_markup=None,
                )
            except BadRequest:
                pass
        await context.bot.send_message(
            chat_id=chat_id,
            text="⏹ *Quiz Stopped by Host.* अब तक के स्कोर के आधार पर परिणाम तैयार किए जा रहे हैं...",
            parse_mode="Markdown",
        )
        await _finalize_quiz_session(context.application, session)


# -----------------------------------------------------------------------------
# Question Reporting Callback (`🚩 Report Question`)
# -----------------------------------------------------------------------------
async def handle_report_question_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer()
        return

    _, quiz_id, raw_q_idx = parts
    try:
        q_idx = int(raw_q_idx)
    except ValueError:
        await query.answer()
        return

    # Prevent duplicate spam clicks from the same user in current session memory
    dedup_key = f"rep:{user.id}:{quiz_id}:{q_idx}"
    if context.bot_data.get(dedup_key):
        await query.answer("ℹ️ आपने इस प्रश्न की रिपोर्ट पहले ही दर्ज कर दी है।", show_alert=True)
        return

    context.bot_data[dedup_key] = True
    await db.report_question(
        quiz_id=quiz_id,
        question_index=q_idx,
        reported_by=user.id,
        reason="Reported via live poll explanation button",
    )
    await query.answer(
        "✅ प्रश्न की रिपोर्ट दर्ज कर ली गई है! एडमिन इसकी समीक्षा करेंगे।",
        show_alert=True,
    )


# -----------------------------------------------------------------------------
# End-of-Quiz Finalization, Persistence & Generators Hook
# -----------------------------------------------------------------------------
async def _finalize_quiz_session(application: Application, session: ActiveQuizSession) -> None:
    """
    Save all participants' results and wrong/skipped question indices to MongoDB,
    and invoke `generate_visual_scorecard` & `generate_winner_certificates` from `generators.py`.
    """
    ACTIVE_SESSIONS.pop(session.chat_id, None)
    _clear_chat_jobs(application.job_queue, session.chat_id)
    if session.current_poll_id:
        POLL_TO_CHAT.pop(session.current_poll_id, None)

    if session.controller_message_id:
        try:
            await application.bot.edit_message_reply_markup(
                chat_id=session.chat_id,
                message_id=session.controller_message_id,
                reply_markup=None,
            )
        except BadRequest:
            pass

    total_attempted_qs = max(1, session.current_index)
    all_presented_orig_indices = {
        session.prepared_questions[i]["original_index"]
        for i in range(min(session.current_index, len(session.prepared_questions)))
    }

    if not session.participants:
        try:
            await application.bot.send_message(
                chat_id=session.chat_id,
                text=(
                    f"🏁 *Quiz Finished:* {session.title} (`{session.quiz_id}`)\n"
                    "इस क्विज़ में किसी भी प्रतिभागी ने उत्तर नहीं दिया।"
                ),
                parse_mode="Markdown",
            )
        except TelegramError:
            pass
        return

    # Sort leaderboard: higher score first, then higher accuracy, then lower avg_time
    leaderboard_rows: List[Dict[str, Any]] = []
    now_utc = datetime.now(timezone.utc)

    for p in session.participants.values():
        accuracy = round((p.correct_count / total_attempted_qs) * 100.0, 2)
        avg_time = round(p.total_response_time / max(1, p.answered_count), 2)

        # Ensure any unattempted questions from the presented set are included in wrong/revision list
        unanswered_orig = all_presented_orig_indices - {
            session.prepared_questions[idx]["original_index"]
            for idx in p.answered_q_indices
            if idx < len(session.prepared_questions)
        }
        wrong_list = sorted(p.wrong_original_indices | unanswered_orig)

        result_doc = {
            "user_id": p.user_id,
            "user_name": p.user_name,
            "quiz_id": session.quiz_id,
            "score": round(p.score, 2),
            "accuracy": accuracy,
            "avg_time": avg_time,
            "correct_count": p.correct_count,
            "wrong_count": p.wrong_count,
            "total_questions": total_attempted_qs,
            "mode": session.mode,
            "timestamp": now_utc,
        }
        await db.save_user_result(result_doc)
        await db.upsert_wrong_questions(
            user_id=p.user_id,
            quiz_id=session.quiz_id,
            wrong_indices=wrong_list,
        )
        leaderboard_rows.append(result_doc)

    leaderboard_rows.sort(
        key=lambda r: (-r["score"], -r["accuracy"], r["avg_time"])
    )
    for rank_idx, row in enumerate(leaderboard_rows, start=1):
        row["rank"] = rank_idx

    # Text summary fallback / header
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    summary_lines = [
        f"🏁 *QUIZ COMPLETED — FINAL LEADERBOARD* 🏁",
        f"📌 *{session.title}* (`{session.quiz_id}`)",
        f"🎮 *Mode:* {MODE_LABELS.get(session.mode, session.mode)}",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    for row in leaderboard_rows[:15]:
        badge = medals.get(row["rank"], f"#{row['rank']}")
        summary_lines.append(
            f"{badge} *{row['user_name']}* — `{row['score']}` pts | "
            f"🎯 {row['accuracy']}% | ⏱️ {row['avg_time']}s"
        )
    summary_lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    summary_lines.append("🔁 अपने गलत प्रश्नों का रिवीजन करने के लिए बॉट को प्राइवेट में `/revise` भेजें!")

    try:
        await application.bot.send_message(
            chat_id=session.chat_id,
            text="\n".join(summary_lines),
            parse_mode="Markdown",
        )
    except TelegramError as exc:
        logger.warning("Failed sending text leaderboard in chat %s: %s", session.chat_id, exc)

    # Hook into generators.py (Part 4) for Visual Scorecard & Top-3 Winner Certificates
    try:
        from generators import generate_visual_scorecard, generate_winner_certificates

        quiz_meta = {
            "quiz_id": session.quiz_id,
            "title": session.title,
            "subject": session.subject,
            "topic": session.topic,
            "mode": MODE_LABELS.get(session.mode, session.mode),
            "total_questions": total_attempted_qs,
        }

        scorecard_bytes = await generate_visual_scorecard(quiz_meta, leaderboard_rows)
        if scorecard_bytes:
            await application.bot.send_photo(
                chat_id=session.chat_id,
                photo=scorecard_bytes,
                caption=f"📊 *Official Scorecard:* {session.title}",
                parse_mode="Markdown",
            )

        top_3 = leaderboard_rows[:3]
        certificates = await generate_winner_certificates(quiz_meta, top_3)
        for cert_item in certificates or []:
            # Supports either (user_name, rank, bytes) tuple or dict {"user_name", "rank", "image_bytes"}
            if isinstance(cert_item, dict):
                c_bytes = cert_item.get("image_bytes")
                c_name = cert_item.get("user_name", "Winner")
                c_rank = cert_item.get("rank", 1)
            else:
                c_name, c_rank, c_bytes = cert_item

            if c_bytes:
                await application.bot.send_photo(
                    chat_id=session.chat_id,
                    photo=c_bytes,
                    caption=f"🏆 *Rank #{c_rank} Winner Certificate:* {c_name}",
                    parse_mode="Markdown",
                )
    except ImportError:
        logger.info("generators.py not yet loaded; skipping visual scorecard & certificate images.")
    except Exception as exc:
        logger.exception("Error generating visual scorecard/certificates: %s", exc)


# -----------------------------------------------------------------------------
# Handler Registration Helper
# -----------------------------------------------------------------------------
def register_live_quiz_handlers(application: Application) -> None:
    """Register all live quiz commands, callbacks, and PollAnswerHandler onto PTB Application."""
    application.add_handler(CommandHandler("start_quiz", start_quiz_command))
    application.add_handler(CommandHandler("schedule_quiz", schedule_quiz_command))
    application.add_handler(CallbackQueryHandler(handle_mode_selection_callback, pattern=r"^qzmode:"))
    application.add_handler(CallbackQueryHandler(handle_ready_button_callback, pattern=r"^qzready:"))
    application.add_handler(CallbackQueryHandler(handle_controller_callback, pattern=r"^qzctrl:"))
    application.add_handler(CallbackQueryHandler(handle_report_question_callback, pattern=r"^qzrep:"))
    application.add_handler(PollAnswerHandler(handle_poll_answer))
