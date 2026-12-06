# -*- coding: utf-8 -*-
"""
Live Telegram Poll Quiz Engine & IST Scheduler (`live_quiz_engine.py`).
Features:
  - Continuous visible timer message (`⏳ शेष समय: 15 सेकंड...`) directly below each quiz poll
    so participants continue seeing the exact countdown even after selecting an answer
  - Automatic scheduled group announcement (5 mins prior + exact start notice) and hands-free auto-start
  - Owner-only inline controls (`⏸ Pause`, `▶️ Resume`, `⏭ Skip`, `⏹ Stop`) + inactivity auto-pause
  - Instant plain-text group leaderboard at quiz end (Rank 🥇🥈🥉, Name, Score, Right/Wrong/Skipped, Total Time)
  - Strictly Wrong/Skipped Personal DM Revision Notes:
      * Sends ONLY the questions that specific user answered WRONG or SKIPPED (never correct ones)
      * Includes Question text, all 4 Options, ❌ User's Selected Answer (or Skipped), ✅ Correct Answer,
        and Detailed Explanation (plus personalized Wrong-Only PDF + group deep-link fallback button)
  - Group post-quiz Custom Branded Explanation PDF + 3-Mode Interactive Offline `.html` WebApp file
"""

import asyncio
import html
import io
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

POLL_QUESTION_MAX_LEN = 300
POLL_OPTION_MAX_LEN = 100

MODE_LABELS: Dict[str, str] = {
    "normal": "Mode 1: Normal Mode 🎯",
    "sudden_death": "Mode 2: 1-Strike Sudden Death 💀",
    "survival_3": "Mode 3: 3-Lifeline Survival ❤️❤️❤️",
    "fastest_finger": "Mode 4: Fastest Finger First ⚡",
}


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
    chosen_answers_by_orig: Dict[int, str] = field(default_factory=dict)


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
    current_timer_message_id: Optional[int] = None
    current_q_start_ts: float = 0.0
    current_q_correct_arrivals: List[Tuple[float, int]] = field(default_factory=list)
    current_q_answered_users: Set[int] = field(default_factory=set)
    participants: Dict[int, ParticipantState] = field(default_factory=dict)
    controller_message_id: Optional[int] = None


ACTIVE_SESSIONS: Dict[int, ActiveQuizSession] = {}
POLL_TO_CHAT: Dict[str, int] = {}
PENDING_SETUP: Dict[str, Dict[str, Any]] = {}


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
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _controller_keyboard(session: ActiveQuizSession) -> InlineKeyboardMarkup:
    toggle_btn = (
        InlineKeyboardButton("▶️ Resume", callback_data=f"qzctrl:resume:{session.chat_id}")
        if session.paused
        else InlineKeyboardButton("⏸ Pause", callback_data=f"qzctrl:pause:{session.chat_id}")
    )
    skip_btn = InlineKeyboardButton("⏭ Skip", callback_data=f"qzctrl:skip:{session.chat_id}")
    stop_btn = InlineKeyboardButton("⏹ Stop", callback_data=f"qzctrl:stop:{session.chat_id}")
    return InlineKeyboardMarkup([[toggle_btn, skip_btn, stop_btn]])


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


def _format_quiz_card(quiz_doc: Dict[str, Any], mode: str, scheduled_str: Optional[str] = None) -> str:
    q_count = len(quiz_doc.get("questions", []))
    neg = quiz_doc.get("negative_marking", 0)
    timer = quiz_doc.get("timer", 30)
    lines = [
        "🏆 *LIVE QUIZ ANNOUNCEMENT* 🏆",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📌 *Title:* {quiz_doc.get('title', 'Untitled Quiz')}",
        f"🆔 *Quiz ID:* `{quiz_doc.get('quiz_id')}`",
        f"📘 *Subject:* {quiz_doc.get('subject', 'General')} | *Topic:* {quiz_doc.get('topic', 'Mixed')}",
        f"❓ *Total Questions:* {q_count}",
        f"⏱️ *Timer:* {timer} sec / question | ➖ *Neg:* -{neg}",
        f"🎮 *Mode:* {MODE_LABELS.get(mode, mode)}",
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


@operator_only
async def start_quiz_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat:
        return

    if chat.id in ACTIVE_SESSIONS:
        await message.reply_text("⚠️ इस चैट में पहले से एक लाइव क्विज़ चल रहा है! पहले उसे `⏹ Stop` करें।", parse_mode="Markdown")
        return

    if not context.args or len(context.args) < 1:
        await message.reply_text("⚠️ कृपया Quiz ID दें।\nUsage: `/livequiz <quiz_id>`", parse_mode="Markdown")
        return

    quiz_id = context.args[0].strip()
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc or not quiz_doc.get("questions"):
        await message.reply_text(f"❌ Quiz ID `{quiz_id}` नहीं मिला या खाली है।", parse_mode="Markdown")
        return

    setup_token = uuid.uuid4().hex[:10]
    PENDING_SETUP[setup_token] = {
        "action": "instant",
        "chat_id": chat.id,
        "creator_id": user.id,
        "quiz_id": quiz_id,
    }

    await message.reply_text(
        f"🎮 *Select Quiz Mode for* `{quiz_id}` ({quiz_doc.get('title')}):",
        parse_mode="Markdown",
        reply_markup=_mode_selection_keyboard(setup_token),
    )


@operator_only
async def schedule_quiz_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat:
        return

    if not context.args or len(context.args) < 3:
        await message.reply_text(
            "⚠️ सही फ़ॉर्मेट का उपयोग करें (IST समय):\n"
            "Usage: `/schedule <quiz_id> <YYYY-MM-DD HH:MM>`\n"
            "Example: `/schedule BPSC01 2026-12-06 20:30`",
            parse_mode="Markdown",
        )
        return

    quiz_id = context.args[0].strip()
    dt_str = f"{context.args[1].strip()} {context.args[2].strip()}"

    try:
        scheduled_ist = datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    except ValueError:
        await message.reply_text("⚠️ गलत दिनांक/समय फ़ॉर्मेट! कृपया `YYYY-MM-DD HH:MM` लिखें।", parse_mode="Markdown")
        return

    now_ist = datetime.now(IST)
    if scheduled_ist <= now_ist + timedelta(seconds=10):
        await message.reply_text(
            f"⚠️ शेड्यूल समय भविष्य (IST) का होना चाहिए।\nवर्तमान IST: `{now_ist.strftime('%Y-%m-%d %H:%M:%S')}`",
            parse_mode="Markdown",
        )
        return

    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        await message.reply_text(f"❌ Quiz ID `{quiz_id}` नहीं मिला।", parse_mode="Markdown")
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
        f"🗓️ *Schedule Quiz:* `{quiz_id}` at `{scheduled_ist.strftime('%Y-%m-%d %H:%M IST')}`\n\nगेम मोड चुनें:",
        parse_mode="Markdown",
        reply_markup=_mode_selection_keyboard(setup_token),
    )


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
            f"✅ Mode selected: *{MODE_LABELS.get(selected_mode, selected_mode)}*\n🚀 Launching live session...",
            parse_mode="Markdown",
        )
        await _launch_quiz_session(context.application, chat_id, creator_id, quiz_doc, selected_mode)
        return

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
    _register_schedule_jobs(
        context.application, str(inserted_id), chat_id, quiz_id, scheduled_ist, selected_mode, creator_id
    )

    formatted_time = scheduled_ist.strftime("%d %b %Y, %I:%M %p IST")
    card_text = _format_quiz_card(quiz_doc, selected_mode, scheduled_str=formatted_time)
    await query.edit_message_text(
        f"✅ *Quiz Scheduled Successfully!*\n\n{card_text}\n"
        "⏰ स्टार्ट से 5 मिनट पहले अलर्ट भेजा जाएगा और ठीक समय पर बिना किसी बटन के क्विज़ की घोषणा होकर अपने आप शुरू हो जाएगा!",
        parse_mode="Markdown",
    )


def _register_schedule_jobs(
    application: Application,
    schedule_id: str,
    chat_id: int,
    quiz_id: str,
    scheduled_ist: datetime,
    mode: str,
    creator_id: int,
) -> None:
    job_queue = application.job_queue
    if not job_queue:
        return

    now_ist = datetime.now(IST)
    run_at = (now_ist + timedelta(seconds=2)) if scheduled_ist <= now_ist else scheduled_ist

    payload = {
        "schedule_id": schedule_id,
        "chat_id": chat_id,
        "quiz_id": quiz_id,
        "mode": mode,
        "creator_id": creator_id,
    }

    alert_time = scheduled_ist - timedelta(minutes=5)
    if alert_time > now_ist + timedelta(seconds=5):
        job_queue.run_once(callback=_job_pre_quiz_alert, when=alert_time, data=payload, name=f"sched_alert_{schedule_id}")

    job_queue.run_once(callback=_job_execute_scheduled_quiz, when=run_at, data=payload, name=f"sched_start_{schedule_id}")


async def restore_scheduled_quizzes(application: Application) -> None:
    try:
        pending_list = await db.get_pending_schedules()
        now_ist = datetime.now(IST)
        for item in pending_list:
            sched_id = str(item["_id"])
            raw_time = item.get("scheduled_time_ist")
            scheduled_ist = (
                (raw_time.astimezone(IST) if raw_time.tzinfo else raw_time.replace(tzinfo=IST))
                if isinstance(raw_time, datetime)
                else datetime.fromisoformat(str(raw_time)).astimezone(IST)
            )
            if scheduled_ist < now_ist - timedelta(minutes=30):
                assert db.scheduled_quizzes is not None
                await db.scheduled_quizzes.update_one({"_id": item["_id"]}, {"$set": {"status": "expired"}})
                continue

            _register_schedule_jobs(
                application,
                sched_id,
                int(item["chat_id"]),
                str(item["quiz_id"]),
                scheduled_ist,
                str(item.get("mode", "normal")),
                int(item.get("creator_id", config.SUPER_ADMIN_ID)),
            )
    except Exception as exc:
        logger.exception("Failed to restore scheduled quizzes: %s", exc)


async def _job_pre_quiz_alert(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data or {}
    quiz_doc = await db.get_quiz(data["quiz_id"])
    if not quiz_doc:
        return

    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Notify Me / Ready 🔔", callback_data=f"qzready:{data['schedule_id']}")]])
    alert_text = (
        "⏰ *5-MINUTE QUIZ REMINDER!* ⏰\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 *Quiz:* {quiz_doc.get('title')} (`{data['quiz_id']}`)\n"
        f"🎮 *Mode:* {MODE_LABELS.get(data['mode'], data['mode'])}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "तैयार हो जाइए! क्विज़ ठीक **5 मिनट** में अपने आप शुरू होगा 👇"
    )
    try:
        await context.bot.send_message(chat_id=data["chat_id"], text=alert_text, parse_mode="Markdown", reply_markup=kb)
    except TelegramError:
        pass


async def handle_ready_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if query and user:
        await query.answer(f"🔔 {_format_user_display_name(user)}, आप Ready हैं! Best of luck!", show_alert=False)


async def _job_execute_scheduled_quiz(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data or {}
    assert db.scheduled_quizzes is not None
    try:
        await db.scheduled_quizzes.update_one(
            {"_id": ObjectId(data["schedule_id"])},
            {"$set": {"status": "started", "started_at": datetime.now(timezone.utc)}},
        )
    except Exception:
        pass

    if data["chat_id"] in ACTIVE_SESSIONS:
        return

    quiz_doc = await db.get_quiz(data["quiz_id"])
    if not quiz_doc:
        return

    try:
        await context.bot.send_message(
            chat_id=data["chat_id"],
            text=(
                f"📢 *सूचना:* निर्धारित समय हो गया है! *'{quiz_doc.get('title', data['quiz_id'])}'* "
                "क्विज़ अभी शुरू होने जा रहा है—सभी प्रतिभागी तैयार हो जाएँ!"
            ),
            parse_mode="Markdown",
        )
    except TelegramError:
        pass

    await _launch_quiz_session(
        context.application, data["chat_id"], data["creator_id"], quiz_doc, data["mode"]
    )


# -----------------------------------------------------------------------------
# Live Quiz Session Launcher + Continuous Visible Countdown Timer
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
        await application.bot.send_message(chat_id=chat_id, text="⚠️ No valid questions in this quiz.")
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
        card_text = _format_quiz_card(quiz_doc, mode)
        ctrl_msg = await application.bot.send_message(
            chat_id=chat_id,
            text=f"{card_text}\n🎛️ *Host Controls:* (Only quiz host can control)",
            parse_mode="Markdown",
            reply_markup=_controller_keyboard(session),
        )
        session.controller_message_id = ctrl_msg.message_id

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
        logger.exception("Error launching quiz session: %s", exc)
        ACTIVE_SESSIONS.pop(chat_id, None)


def _render_timer_text(remaining: int, total: int, answered_count: int) -> str:
    if remaining <= 0:
        return f"⏰ *00 सेकंड — समय समाप्त!*  |  👥 कुल उत्तर: {answered_count}"
    ratio = max(0.0, min(1.0, remaining / max(1, total)))
    filled = int(round(ratio * 10))
    bar = ("🟩" * filled) + ("⬜" * (10 - filled))
    return (
        f"⏳ *शेष समय: {remaining:02d} सेकंड...* {bar}\n"
        f"👥 उत्तर दे चुके प्रतिभागी: *{answered_count}*"
    )


async def _post_next_question(application: Application, session: ActiveQuizSession) -> None:
    if session.stopped or session.paused:
        return

    total_q = len(session.prepared_questions)
    if session.current_index >= total_q:
        await _finalize_quiz_session(application, session)
        return

    q_item = session.prepared_questions[session.current_index]
    q_num = session.current_index + 1

    poll_question = _truncate_text(f"[{q_num}/{total_q}] " + q_item["question"], POLL_QUESTION_MAX_LEN)
    poll_options = [_truncate_text(opt, POLL_OPTION_MAX_LEN) for opt in q_item["options"]]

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
        logger.error("Failed sending poll Q%d: %s", q_num, exc)
        session.current_index += 1
        await _post_next_question(application, session)
        return

    poll_id = sent_msg.poll.id
    session.current_poll_id = poll_id
    session.current_poll_message_id = sent_msg.message_id
    session.current_q_start_ts = time.monotonic()
    POLL_TO_CHAT[poll_id] = session.chat_id

    try:
        timer_msg = await application.bot.send_message(
            chat_id=session.chat_id,
            text=_render_timer_text(session.timer, session.timer, 0),
            parse_mode="Markdown",
        )
        session.current_timer_message_id = timer_msg.message_id
    except TelegramError:
        session.current_timer_message_id = None

    if application.job_queue:
        application.job_queue.run_repeating(
            callback=_job_tick_visible_timer,
            interval=3.0,
            first=3.0,
            data={"chat_id": session.chat_id, "session_id": session.session_id, "q_index": session.current_index},
            name=f"live_quiz_{session.chat_id}_tick_{session.current_index}",
        )
        application.job_queue.run_once(
            callback=_job_on_question_timeout,
            when=session.timer + 0.5,
            data={"chat_id": session.chat_id, "session_id": session.session_id, "q_index": session.current_index},
            name=f"live_quiz_{session.chat_id}_q_{session.current_index}",
        )


async def _job_tick_visible_timer(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data or {}
    chat_id = data["chat_id"]
    session = ACTIVE_SESSIONS.get(chat_id)

    if (
        not session
        or session.session_id != data["session_id"]
        or session.stopped
        or session.paused
        or session.current_index != data["q_index"]
        or not session.current_timer_message_id
    ):
        context.job.schedule_removal()
        return

    elapsed = int(time.monotonic() - session.current_q_start_ts)
    remaining = max(0, session.timer - elapsed)

    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=session.current_timer_message_id,
            text=_render_timer_text(remaining, session.timer, len(session.current_q_answered_users)),
            parse_mode="Markdown",
        )
    except BadRequest:
        pass

    if remaining <= 0:
        context.job.schedule_removal()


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

    if user_id not in session.participants:
        session.participants[user_id] = ParticipantState(
            user_id=user_id,
            user_name=_format_user_display_name(user),
            hearts=3,
        )
    p_state = session.participants[user_id]
    p_state.user_name = _format_user_display_name(user)

    if q_idx in p_state.answered_q_indices:
        return
    p_state.answered_q_indices.add(q_idx)
    session.current_q_answered_users.add(user_id)

    if p_state.eliminated:
        return

    p_state.answered_count += 1
    p_state.total_response_time += elapsed
    if 0 <= chosen_option < len(q_item["options"]):
        letter = ["A", "B", "C", "D"][chosen_option]
        p_state.chosen_answers_by_orig[orig_q_idx] = f"({letter}) {q_item['options'][chosen_option]}"

    if is_correct:
        p_state.correct_count += 1
        # Ensure a correctly answered question is never marked wrong
        p_state.wrong_original_indices.discard(orig_q_idx)
        if session.mode == "fastest_finger":
            session.current_q_correct_arrivals.append((elapsed, user_id))
            rank = len(session.current_q_correct_arrivals)
            rank_bonus = {1: 0.50, 2: 0.30, 3: 0.15}.get(rank, 0.05)
            speed_ratio = max(0.0, (session.timer - elapsed) / max(1, session.timer))
            p_state.score = round(p_state.score + 1.0 + rank_bonus + (0.25 * speed_ratio), 2)
        else:
            p_state.score = round(p_state.score + 1.0, 2)
    else:
        p_state.wrong_count += 1
        p_state.wrong_original_indices.add(orig_q_idx)

        if session.mode == "sudden_death":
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
            p_state.score = round(p_state.score - session.negative_marking, 2)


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

    if context.application.job_queue:
        for job in context.application.job_queue.get_jobs_by_name(f"live_quiz_{chat_id}_tick_{q_idx}"):
            job.schedule_removal()

    if session.current_timer_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=session.current_timer_message_id,
                text=_render_timer_text(0, session.timer, len(session.current_q_answered_users)),
                parse_mode="Markdown",
            )
        except BadRequest:
            pass
        session.current_timer_message_id = None

    if session.current_poll_id:
        POLL_TO_CHAT.pop(session.current_poll_id, None)
        session.current_poll_id = None

    q_item = session.prepared_questions[q_idx]
    orig_q_idx = q_item["original_index"]
    correct_letter = ["A", "B", "C", "D"][q_item["correct_index"]]
    correct_text = q_item["options"][q_item["correct_index"]]
    explanation = q_item.get("explanation") or "No detailed explanation provided for this question."

    # Mark ONLY participants who skipped this question (did not answer it) as wrong/skipped
    for uid, p_state in session.participants.items():
        if not p_state.eliminated and q_idx not in p_state.answered_q_indices:
            p_state.wrong_original_indices.add(orig_q_idx)

    if len(session.current_q_answered_users) == 0:
        session.consecutive_no_answer_qs += 1
    else:
        session.consecutive_no_answer_qs = 0

    report_kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🚩 Report Question", callback_data=f"qzrep:{session.quiz_id}:{orig_q_idx}")]]
    )

    exp_msg = (
        f"⏱️ *Time's Up! (Q{q_idx + 1}/{len(session.prepared_questions)})*\n"
        f"✅ *Correct Answer:* ({correct_letter}) {correct_text}\n"
        f"💡 *Explanation:* {explanation}"
    )
    try:
        await context.bot.send_message(chat_id=chat_id, text=exp_msg, parse_mode="Markdown", reply_markup=report_kb)
    except TelegramError:
        pass

    session.current_index += 1

    if session.consecutive_no_answer_qs >= 3 and session.current_index < len(session.prepared_questions):
        session.paused = True
        session.consecutive_no_answer_qs = 0
        await _update_controller_markup(context.application, session)
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⏸ *Quiz Auto-Paused Due to Inactivity!* ऊपर `▶️ Resume` दबाकर पुनः शुरू करें।",
                parse_mode="Markdown",
            )
        except TelegramError:
            pass
        return

    await asyncio.sleep(2.5)
    if not session.stopped and not session.paused:
        await _post_next_question(context.application, session)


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

    if user.id != session.creator_id and user.id != config.SUPER_ADMIN_ID:
        await query.answer("🚫 केवल इस क्विज़ के Host या Super Admin ही इसे कंट्रोल कर सकते हैं!", show_alert=True)
        return

    if action == "pause":
        if session.paused:
            await query.answer("⏸ Already paused.")
            return
        session.paused = True
        _clear_chat_jobs(context.application.job_queue, chat_id)
        if session.current_poll_id:
            POLL_TO_CHAT.pop(session.current_poll_id, None)
            session.current_poll_id = None
        await query.answer("⏸ Quiz Paused!")
        await _update_controller_markup(context.application, session)
        await context.bot.send_message(chat_id=chat_id, text="⏸ *Quiz Paused by Host.*", parse_mode="Markdown")

    elif action == "resume":
        if not session.paused:
            await query.answer("▶️ Already running.")
            return
        session.paused = False
        session.consecutive_no_answer_qs = 0
        await query.answer("▶️ Quiz Resumed!")
        await _update_controller_markup(context.application, session)
        await context.bot.send_message(chat_id=chat_id, text="▶️ *Quiz Resumed!*", parse_mode="Markdown")
        await _post_next_question(context.application, session)

    elif action == "skip":
        _clear_chat_jobs(context.application.job_queue, chat_id)
        if session.current_poll_id:
            POLL_TO_CHAT.pop(session.current_poll_id, None)
            session.current_poll_id = None
        session.paused = False
        session.current_index += 1
        await query.answer("⏭ Question Skipped!")
        await context.bot.send_message(chat_id=chat_id, text="⏭ *Question Skipped by Host.*", parse_mode="Markdown")
        await _post_next_question(context.application, session)

    elif action == "stop":
        session.stopped = True
        _clear_chat_jobs(context.application.job_queue, chat_id)
        if session.current_poll_id:
            POLL_TO_CHAT.pop(session.current_poll_id, None)
            session.current_poll_id = None
        await query.answer("⏹ Quiz Stopped!")
        await context.bot.send_message(chat_id=chat_id, text="⏹ *Quiz Stopped by Host.* परिणाम तैयार हो रहे हैं...", parse_mode="Markdown")
        await _finalize_quiz_session(context.application, session)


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

    dedup_key = f"rep:{user.id}:{quiz_id}:{q_idx}"
    if context.bot_data.get(dedup_key):
        await query.answer("ℹ️ आपने इस प्रश्न की रिपोर्ट पहले ही दर्ज कर दी है।", show_alert=True)
        return

    context.bot_data[dedup_key] = True
    await db.report_question(quiz_id=quiz_id, question_index=q_idx, reported_by=user.id, reason="Reported via live poll")
    await query.answer("✅ प्रश्न की रिपोर्ट दर्ज कर ली गई है!", show_alert=True)


def _format_personal_dm_revision_text(
    session_title: str,
    quiz_id: str,
    raw_questions: List[Dict[str, Any]],
    wrong_indices: List[int],
    chosen_map: Dict[int, str],
) -> str:
    """
    Build strictly Wrong/Skipped-only personalized revision notes for private DM:
      - Includes ONLY `wrong_indices` (never correctly answered questions)
      - Shows Question text, Options (A)-(D), ❌ User's Selected Answer (or Skipped),
        ✅ Correct Answer, and Detailed Explanation.
    """
    letters = ["A", "B", "C", "D"]
    lines = [
        "📩 *PERSONAL WRONG-ONLY REVISION NOTES*",
        f"📌 *Quiz:* {session_title} (`{quiz_id}`)",
        f"🎯 *Only Your Wrong / Skipped Questions:* {len(wrong_indices)}",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    for count, orig_idx in enumerate(wrong_indices[:10], start=1):
        if orig_idx < 0 or orig_idx >= len(raw_questions):
            continue
        q = raw_questions[orig_idx]
        opts = q.get("options", [])[:4]
        if len(opts) < 4:
            continue
        c_idx = int(q.get("correct_index", 0))
        c_idx = c_idx if 0 <= c_idx < 4 else 0
        user_choice = chosen_map.get(orig_idx, "⏭️ Skipped (उत्तर नहीं दिया)")
        exp = str(q.get("explanation", "") or "No explanation provided.").strip()

        opts_block = "\n".join(f"   ({letters[i]}) {opts[i]}" for i in range(4))
        lines.append(
            f"*Q{count}. {q.get('question', '').strip()}*\n"
            f"{opts_block}\n"
            f"   ❌ *आपका उत्तर:* {user_choice}\n"
            f"   ✅ *सही उत्तर:* ({letters[c_idx]}) {opts[c_idx]}\n"
            f"   💡 *व्याख्या:* {exp}\n"
        )
    if len(wrong_indices) > 10:
        lines.append(f"_(सभी {len(wrong_indices)} गलत/छूटे प्रश्नों की पूरी व्याख्या संलग्न Wrong-Only PDF में दी गई है)_")
    return "\n".join(lines)[:4000]


# -----------------------------------------------------------------------------
# End-of-Quiz Finalization:
#   1. Instant Plain-Text Group Ranking (No Download Needed)
#   2. Personal DM Wrong-Only Revision Notes (Strictly Wrong/Skipped Questions Only) + PDF
#   3. Custom Branded Group Explanation PDF (Using Selected Layout Type & Hex Colors)
#   4. 3-Mode Interactive Offline `.html` File in Group (`CBT`, `Practice`, `Wrong-Only Retest`)
# -----------------------------------------------------------------------------
async def _finalize_quiz_session(application: Application, session: ActiveQuizSession) -> None:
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
                text=f"🏁 *Quiz Finished:* {session.title} (`{session.quiz_id}`)\nकिसी भी प्रतिभागी ने उत्तर नहीं दिया।",
                parse_mode="Markdown",
            )
        except TelegramError:
            pass
        return

    leaderboard_rows: List[Dict[str, Any]] = []
    now_utc = datetime.now(timezone.utc)
    participant_wrong_map: Dict[int, List[int]] = {}
    participant_chosen_map: Dict[int, Dict[int, str]] = {}

    for p in session.participants.values():
        skipped_count = max(0, total_attempted_qs - (p.correct_count + p.wrong_count))
        accuracy = round((p.correct_count / total_attempted_qs) * 100.0, 2)
        total_time_sec = round(p.total_response_time, 1)
        avg_time = round(p.total_response_time / max(1, p.answered_count), 2)

        # Build strictly wrong OR skipped original indices for this specific user
        answered_orig_indices = {
            session.prepared_questions[idx]["original_index"]
            for idx in p.answered_q_indices
            if idx < len(session.prepared_questions)
        }
        skipped_orig = all_presented_orig_indices - answered_orig_indices
        wrong_only_list = sorted(p.wrong_original_indices | skipped_orig)

        participant_wrong_map[p.user_id] = wrong_only_list
        participant_chosen_map[p.user_id] = p.chosen_answers_by_orig

        result_doc = {
            "user_id": p.user_id,
            "user_name": p.user_name,
            "quiz_id": session.quiz_id,
            "score": round(p.score, 2),
            "accuracy": accuracy,
            "avg_time": avg_time,
            "total_time": total_time_sec,
            "correct_count": p.correct_count,
            "wrong_count": p.wrong_count,
            "skipped_count": skipped_count,
            "total_questions": total_attempted_qs,
            "mode": session.mode,
            "timestamp": now_utc,
        }
        await db.save_user_result(result_doc)
        await db.upsert_wrong_questions(user_id=p.user_id, quiz_id=session.quiz_id, wrong_indices=wrong_only_list)
        leaderboard_rows.append(result_doc)

    leaderboard_rows.sort(key=lambda r: (-r["score"], -r["accuracy"], r["total_time"]))
    for rank_idx, row in enumerate(leaderboard_rows, start=1):
        row["rank"] = rank_idx

    # 1. Instant Plain-Text Group Ranking (No Download Required)
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    ranking_lines = [
        "🏁 *QUIZ COMPLETED — FINAL LEADERBOARD* 🏁",
        f"📌 *{session.title}* (`{session.quiz_id}`)",
        f"🎮 *Mode:* {MODE_LABELS.get(session.mode, session.mode)} | ❓ *Questions:* {total_attempted_qs}",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    for row in leaderboard_rows:
        badge = medals.get(row["rank"], f"#{row['rank']}")
        ranking_lines.append(
            f"{badge} *{row['user_name']}* — Score: `{row['score']}` | "
            f"✅ {row['correct_count']} | ❌ {row['wrong_count']} | ⏭️ {row['skipped_count']} | "
            f"⏱️ {row['total_time']}s"
        )
    ranking_lines.append("━━━━━━━━━━━━━━━━━━━━━━")

    bot_username = getattr(application.bot, "username", "") or ""
    deep_link_kb = None
    if bot_username:
        deep_link_url = f"https://t.me/{bot_username}?start=wrong_{session.quiz_id}"
        deep_link_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("📩 अपने गलत प्रश्नों के नोट्स देखें", url=deep_link_url)]]
        )

    try:
        await application.bot.send_message(
            chat_id=session.chat_id,
            text="\n".join(ranking_lines),
            parse_mode="Markdown",
            reply_markup=deep_link_kb,
        )
    except TelegramError as exc:
        logger.warning("Failed sending plain-text group ranking: %s", exc)

    # 2. Personal DM Wrong-Only Revision Notes (Strictly Wrong/Skipped Questions Only) + PDF
    quiz_doc = await db.get_quiz(session.quiz_id) or {}
    raw_questions = quiz_doc.get("questions", [])
    quiz_custom_branding = quiz_doc.get("pdf_branding") or None

    try:
        from generators import generate_custom_pdf, generate_interactive_html

        for uid, wrong_indices in participant_wrong_map.items():
            if not wrong_indices:
                # Participant got 100% right! Send congratulatory note instead of wrong notes
                try:
                    await application.bot.send_message(
                        chat_id=uid,
                        text=f"🎉 *बधाई हो!* `{session.quiz_id}` ({session.title}) में आपके सभी उत्तर सही थे! कोई गलत प्रश्न नहीं बचा।",
                        parse_mode="Markdown",
                    )
                except (Forbidden, BadRequest):
                    pass
                continue

            try:
                dm_text = _format_personal_dm_revision_text(
                    session_title=session.title,
                    quiz_id=session.quiz_id,
                    raw_questions=raw_questions,
                    wrong_indices=wrong_indices,
                    chosen_map=participant_chosen_map.get(uid, {}),
                )
                await application.bot.send_message(chat_id=uid, text=dm_text, parse_mode="Markdown")

                rev_pdf, rev_fname, rev_cnt = await generate_custom_pdf(
                    quiz_id=session.quiz_id,
                    operator_id=session.creator_id,
                    override_preset=quiz_custom_branding,
                    user_wrong_only=True,
                    user_id=uid,
                )
                await application.bot.send_document(
                    chat_id=uid,
                    document=io.BytesIO(rev_pdf),
                    filename=rev_fname,
                    caption=f"📝 *Personal Wrong-Only Revision PDF:* `{session.quiz_id}` ({rev_cnt} Wrong/Skipped Qs)",
                    parse_mode="Markdown",
                )
                await asyncio.sleep(0.25)
            except (Forbidden, BadRequest):
                logger.info("User %s has not initiated DM; deep-link button provided in group.", uid)
            except Exception as dm_exc:
                logger.warning("Failed sending DM revision notes to %s: %s", uid, dm_exc)

        # 3. Custom Branded Group Explanation PDF
        pdf_bytes, pdf_filename, q_cnt = await generate_custom_pdf(
            quiz_id=session.quiz_id,
            operator_id=session.creator_id,
            override_preset=quiz_custom_branding,
        )
        await application.bot.send_document(
            chat_id=session.chat_id,
            document=io.BytesIO(pdf_bytes),
            filename=pdf_filename,
            caption=f"📄 *Complete Explanation Notes (Custom PDF):* {session.title} ({q_cnt} Qs)",
            parse_mode="Markdown",
        )

        # 4. 3-Mode Interactive Offline HTML WebApp File in Group
        html_bytes, html_filename = await generate_interactive_html(
            quiz_id=session.quiz_id,
            operator_id=session.creator_id,
            override_preset=quiz_custom_branding,
        )
        await application.bot.send_document(
            chat_id=session.chat_id,
            document=io.BytesIO(html_bytes),
            filename=html_filename,
            caption=(
                f"🌐 *3-Mode Interactive Offline HTML App:* {session.title}\n"
                "_(इसमें Mode 1: CBT Exam, Mode 2: Practice और Mode 3: Wrong-Only Retest इनबिल्ट हैं)_"
            ),
            parse_mode="Markdown",
        )

    except Exception as exc:
        logger.exception("Error generating post-quiz PDF/HTML files: %s", exc)


def register_live_quiz_handlers(application: Application) -> None:
    application.add_handler(CommandHandler("start_quiz", start_quiz_command), group=0)
    application.add_handler(CommandHandler("schedule_quiz", schedule_quiz_command), group=0)
    application.add_handler(CallbackQueryHandler(handle_mode_selection_callback, pattern=r"^qzmode:"), group=0)
    application.add_handler(CallbackQueryHandler(handle_ready_button_callback, pattern=r"^qzready:"), group=0)
    application.add_handler(CallbackQueryHandler(handle_controller_callback, pattern=r"^qzctrl:"), group=0)
    application.add_handler(CallbackQueryHandler(handle_report_question_callback, pattern=r"^qzrep:"), group=0)
    application.add_handler(PollAnswerHandler(handle_poll_answer), group=0)
