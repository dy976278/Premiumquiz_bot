# -*- coding: utf-8 -*-
"""
Main Application Entry Point for the Telegram Quiz Bot & CBT Mini App.
Integrates:
  - Native Telegram Slash Command Menu (`set_my_commands`) with all 12 bilingual commands
  - FastAPI + Uvicorn web server (health checks + Mini App WebApp API/UI + Admin Access API)
  - python-telegram-bot (v21.6) async Application + JobQueue + Polling inside FastAPI lifespan
  - MongoDB async connection pool (`database.py`) & startup schedule restoration (`live_quiz_engine.py`)
  - Hindi / English / Emoji font preloading (`generators.py`) & persistent logo restoration (`admin_panel.py`)
  - Strict handler priority: ConversationHandlers & CommandHandlers in group=0 before generic callbacks in group=1
"""

import io
import logging
import traceback
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Dict, List

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from admin_panel import (
    admin_router,
    allowed_users_command,
    register_admin_panel_handlers,
    restore_persistent_logos,
)
from auth import is_authorized, operator_only, register_auth_handlers, strict_access_check
from config import config
from database import db
from generators import (
    PDF_STATE_MENU,
    _format_preset_dashboard,
    _pdf_studio_keyboard,
    ensure_fonts,
    generate_custom_pdf,
    generate_visual_scorecard,
    generate_winner_certificates,
    pdf_settings_entry,
    register_generator_handlers,
)
from live_quiz_engine import (
    PENDING_SETUP,
    _mode_selection_keyboard,
    register_live_quiz_handlers,
    restore_scheduled_quizzes,
    schedule_quiz_command,
    start_quiz_command,
)
from quiz_creator import register_quiz_creator_handlers
from webapp_routes import router as webapp_router

logger = logging.getLogger("quiz_bot.main")


# -----------------------------------------------------------------------------
# Native Telegram Slash Command Menu (12 Bilingual Commands)
# -----------------------------------------------------------------------------
BOT_MENU_COMMANDS: List[BotCommand] = [
    BotCommand("start", "🏠 मुख्य मेनू खोलें / Open Main Menu"),
    BotCommand("create", "🛠️ नया क्विज़ बनाएँ (Text, CSV, PDF, OCR, AI)"),
    BotCommand("myquizzes", "📚 मेरे सभी क्विज़ और कोड देखें / My Quizzes"),
    BotCommand("livequiz", "🎯 ग्रुप में लाइव पोल क्विज़ शुरू करें / Start Group Live Quiz"),
    BotCommand("schedule", "⏰ क्विज़ शेड्यूल करें / Schedule a Quiz"),
    BotCommand("cbt", "🖥️ CBT Mini App पोर्टल खोलें / Open CBT WebApp"),
    BotCommand("retest", "🔄 गलत प्रश्नों का री-टेस्ट दें / Re-test Wrong Questions"),
    BotCommand("leaderboard", "🏆 रैंक, स्कोरकार्ड और सर्टिफिकेट देखें / Leaderboard"),
    BotCommand("branding", "🎨 PDF ब्रांडिंग, लोगो और वाटरमार्क सेटिंग्स"),
    BotCommand("admin", "🔐 एडमिन पैनल (यूज़र परमिशन और Strict Mode)"),
    BotCommand("cancel", "❌ वर्तमान प्रक्रिया रद्द करें / Cancel Current Action"),
    BotCommand("help", "ℹ️ बॉट चलाने की पूरी गाइड / Help & Instructions"),
]


# -----------------------------------------------------------------------------
# Global PTB Error Handler (Prevents Polling Loop Crashes)
# -----------------------------------------------------------------------------
async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log unhandled exceptions cleanly without exposing sensitive tokens."""
    err = context.error
    tb_lines = traceback.format_exception(type(err), err, err.__traceback__) if err else []
    tb_str = "".join(tb_lines)
    if config.BOT_TOKEN and config.BOT_TOKEN in tb_str:
        tb_str = tb_str.replace(config.BOT_TOKEN, "[REDACTED_BOT_TOKEN]")

    logger.error("Unhandled exception in Telegram update handler:\n%s", tb_str)

    if isinstance(update, Update):
        try:
            if update.callback_query:
                await update.callback_query.answer(
                    "⚠️ एक अस्थायी त्रुटि हुई। कृपया पुनः प्रयास करें।",
                    show_alert=False,
                )
            elif update.effective_message:
                await update.effective_message.reply_text(
                    "⚠️ सिस्टम में एक अस्थायी त्रुटि आई है। कृपया थोड़ी देर बाद पुनः प्रयास करें।"
                )
        except TelegramError:
            pass


# -----------------------------------------------------------------------------
# Helper: Fetch Quizzes & Render Dashboard Cards
# -----------------------------------------------------------------------------
async def _fetch_saved_quizzes(limit: int = 20) -> List[Dict[str, Any]]:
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
    return await cursor.to_list(length=limit)


def _build_quiz_action_keyboard(quiz_id: str, user_id: int) -> InlineKeyboardMarkup:
    """Build inline action buttons for a saved quiz."""
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("▶️ Start Live", callback_data=f"dash:start:{quiz_id}"),
            InlineKeyboardButton("⏰ Schedule", callback_data=f"dash:sched:{quiz_id}"),
        ],
        [
            InlineKeyboardButton("📄 Custom PDF", callback_data=f"dash:pdf:{quiz_id}"),
            InlineKeyboardButton("📝 Personal Revision PDF", callback_data=f"dash:revpdf:{quiz_id}"),
        ],
        [
            InlineKeyboardButton("🏆 Leaderboard & Certificates", callback_data=f"dash:lb:{quiz_id}"),
        ],
    ]

    if config.WEBAPP_URL:
        cbt_url = f"{config.WEBAPP_URL}/webapp?quiz_id={quiz_id}&user_id={user_id}"
        rows.append(
            [
                InlineKeyboardButton(
                    "🖥️ Open CBT Mini App",
                    web_app=WebAppInfo(url=cbt_url),
                )
            ]
        )

    rows.append([InlineKeyboardButton("🔙 Back to Quizzes List", callback_data="dash:list_quizzes")])
    return InlineKeyboardMarkup(rows)


# -----------------------------------------------------------------------------
# All Slash Commands (/start, /myquizzes, /livequiz, /schedule, /cbt, /retest,
# /leaderboard, /branding, /admin, /cancel, /help)
# -----------------------------------------------------------------------------
@strict_access_check
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/start` — Bilingual main welcome dashboard."""
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    authorized = await is_authorized(user.id)
    first_name = user.first_name or "Friend"

    if authorized:
        admin_hint = (
            "\n• 🔐 *Admin Panel:* `/admin` से यूज़र परमिशन और Strict Mode कंट्रोल करें"
            if user.id == config.SUPER_ADMIN_ID
            else ""
        )
        text = (
            f"🙏 *नमस्ते {first_name}! Welcome to Smart Quiz & CBT Studio* 🚀\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "आप एक **Authorized Operator** हैं। नीचे दिए गए बटनों या `/` मेनू कमांड्स से सभी टूल्स चलाएँ:\n\n"
            "• 🛠️ `/create` — नया क्विज़ बनाएँ (Text, CSV/Excel, PDF, OCR, AI)\n"
            "• 📚 `/myquizzes` — सेव किए गए क्विज़ और उनके ID देखें\n"
            "• 🎯 `/livequiz` — ग्रुप या चैट में लाइव पोल क्विज़ शुरू करें\n"
            "• ⏰ `/schedule` — IST समय पर ऑटोमैटिक क्विज़ शेड्यूल करें\n"
            "• 🖥️ `/cbt` — NTA/BPSC जैसा CBT Mini App खोलें\n"
            "• 🔄 `/retest` — गलत/छूटे हुए प्रश्नों का री-टेस्ट या PDF लें\n"
            "• 🏆 `/leaderboard` — रैंक, स्कोरकार्ड और सर्टिफिकेट देखें\n"
            "• 🎨 `/branding` — PDF हेडर, लोगो, वॉटरमार्क और रंग सेट करें"
            f"{admin_hint}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 नीचे से कोई विकल्प चुनें:"
        )

        kb_rows: List[List[InlineKeyboardButton]] = [
            [InlineKeyboardButton("➕ Create Quiz (/create)", callback_data="dash:create_quiz")],
            [InlineKeyboardButton("📚 My Quizzes (/myquizzes)", callback_data="dash:list_quizzes")],
            [InlineKeyboardButton("🎨 PDF Branding (/branding)", callback_data="dash:pdf_settings")],
        ]
        if config.WEBAPP_URL:
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        "🖥️ Open CBT Mini App Portal",
                        web_app=WebAppInfo(url=f"{config.WEBAPP_URL}/webapp?user_id={user.id}"),
                    )
                ]
            )

        await message.reply_text(
            text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(kb_rows),
        )
    else:
        text = (
            f"🙏 *नमस्ते {first_name}! Welcome to the Quiz & CBT Practice Portal* 🎯\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 📚 `/myquizzes` — उपलब्ध क्विज़ देखें\n"
            "• 🖥️ `/cbt` — CBT Mini App में ऑनलाइन टेस्ट दें\n"
            "• 🔄 `/retest` — अपने गलत/छूटे हुए प्रश्नों का री-टेस्ट और Revision PDF लें\n"
            "• 🏆 `/leaderboard` — क्विज़ रैंक और स्कोरकार्ड देखें\n"
            "• ℹ️ `/help` — पूरी गाइड पढ़ें"
        )
        kb_rows = [
            [InlineKeyboardButton("📚 Available Quizzes & Revision", callback_data="dash:list_quizzes")]
        ]
        if config.WEBAPP_URL:
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        "🖥️ Open CBT Mini App",
                        web_app=WebAppInfo(url=f"{config.WEBAPP_URL}/webapp?user_id={user.id}"),
                    )
                ]
            )
        await message.reply_text(
            text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(kb_rows),
        )


@strict_access_check
async def my_quizzes_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/myquizzes` & `/my_quizzes` — List saved quizzes with Quiz IDs and quick actions."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    quizzes = await _fetch_saved_quizzes(limit=25)
    if not quizzes:
        await message.reply_text(
            "📭 अभी डेटाबेस में कोई क्विज़ सेव नहीं है।\n"
            "नया क्विज़ बनाने के लिए `/create` का उपयोग करें।",
            parse_mode="Markdown",
        )
        return

    buttons: List[List[InlineKeyboardButton]] = []
    for qz in quizzes:
        qid = qz["quiz_id"]
        title = str(qz.get("title", "Untitled"))[:28]
        q_cnt = len(qz.get("questions", []))
        buttons.append(
            [
                InlineKeyboardButton(
                    f"📘 [{qid}] {title} ({q_cnt} Qs)",
                    callback_data=f"dash:view:{qid}",
                )
            ]
        )

    await message.reply_text(
        "📚 *Saved Quizzes Library (`/myquizzes`)*\n"
        "किसी भी क्विज़ पर क्लिक करके उसे लाइव चलाएँ, शेड्यूल करें, कस्टम PDF डाउनलोड करें या CBT Mini App में खोलें:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@operator_only
async def livequiz_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    `/livequiz [quiz_id]` — Start a live poll quiz in the current group or private chat.
    If `quiz_id` is passed, delegates directly to `start_quiz_command`; otherwise shows
    a clickable list of available quizzes to launch immediately.
    """
    if context.args and len(context.args) >= 1:
        await start_quiz_command(update, context)
        return

    message = update.effective_message
    if not message:
        return

    quizzes = await _fetch_saved_quizzes(limit=15)
    if not quizzes:
        await message.reply_text("📭 कोई क्विज़ उपलब्ध नहीं है। पहले `/create` से क्विज़ बनाएँ।", parse_mode="Markdown")
        return

    buttons = [
        [
            InlineKeyboardButton(
                f"🎯 Start [{qz['quiz_id']}] {str(qz.get('title', ''))[:26]}",
                callback_data=f"dash:start:{qz['quiz_id']}",
            )
        ]
        for qz in quizzes
    ]
    await message.reply_text(
        "🎯 *Start Group / Chat Live Poll Quiz*\n\n"
        "नीचे से क्विज़ चुनें या सीधे कमांड लिखें:\n"
        "`/livequiz <quiz_id>`",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@operator_only
async def schedule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    `/schedule [quiz_id] [YYYY-MM-DD HH:MM]` — Schedule a quiz in IST.
    Delegates to `schedule_quiz_command` if arguments are provided, or displays
    available Quiz IDs with exact IST formatting instructions.
    """
    if context.args and len(context.args) >= 3:
        await schedule_quiz_command(update, context)
        return

    message = update.effective_message
    if not message:
        return

    quizzes = await _fetch_saved_quizzes(limit=10)
    id_hints = "\n".join(
        f"• `{qz['quiz_id']}` — {qz.get('title', 'Untitled')}" for qz in quizzes
    ) or "_(अभी कोई क्विज़ सेव नहीं है)_"

    await message.reply_text(
        "⏰ *Schedule a Quiz (IST Timezone)*\n\n"
        "जिस ग्रुप या चैट में क्विज़ ऑटो-स्टार्ट करना है, वहाँ इस फ़ॉर्मेट में कमांड भेजें:\n"
        "`/schedule <quiz_id> <YYYY-MM-DD HH:MM>`\n\n"
        "उदाहरण:\n"
        "`/schedule BPSC01 2026-12-06 20:30`\n\n"
        f"📋 *उपलब्ध Quiz IDs:*\n{id_hints}",
        parse_mode="Markdown",
    )


@strict_access_check
async def cbt_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/cbt [quiz_id]` — Open the NTA/BPSC-style CBT Mini App WebApp portal."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    if not config.WEBAPP_URL:
        await message.reply_text(
            "⚠️ `WEBAPP_URL` सेट नहीं है। Render Environment Variables में अपना HTTPS URL जोड़ें।",
            parse_mode="Markdown",
        )
        return

    quiz_id = context.args[0].strip() if (context.args and len(context.args) >= 1) else ""
    url = (
        f"{config.WEBAPP_URL}/webapp?quiz_id={quiz_id}&user_id={user.id}"
        if quiz_id
        else f"{config.WEBAPP_URL}/webapp?user_id={user.id}"
    )

    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🖥️ Launch CBT Mini App Portal", web_app=WebAppInfo(url=url))]]
    )
    await message.reply_text(
        "🖥️ *Computer-Based Test (CBT) & Practice Portal*\n\n"
        "• **Exam Mode (CBT):** लाइव टाइमर, कलर-कोडेड Question Palette, Mark for Review और नेगेटिव मार्किंग\n"
        "• **Practice Mode:** हर विकल्प पर क्लिक करते ही तुरंत सही उत्तर और हिंदी/अंग्रेज़ी व्याख्या\n\n"
        "👇 नीचे बटन दबाकर CBT पोर्टल खोलें:",
        parse_mode="Markdown",
        reply_markup=kb,
    )


@strict_access_check
async def retest_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    `/retest [quiz_id]` — Re-test ONLY the user's wrong/skipped questions in CBT Mini App
    or download a Personal Revision PDF.
    """
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    assert db.user_wrong_questions is not None
    cursor = db.user_wrong_questions.find(
        {"user_id": user.id},
        {"_id": 0, "quiz_id": 1, "wrong_indices": 1},
    )
    records = await cursor.to_list(length=30)
    valid_records = [r for r in records if r.get("wrong_indices")]

    if not valid_records:
        await message.reply_text(
            "🎉 *शानदार!* आपके नाम पर अभी कोई गलत या छूटा हुआ प्रश्न दर्ज नहीं है।\n"
            "पहले `/cbt` या लाइव क्विज़ में भाग लें।",
            parse_mode="Markdown",
        )
        return

    rows: List[List[InlineKeyboardButton]] = []
    for rec in valid_records:
        qid = rec["quiz_id"]
        w_cnt = len(rec["wrong_indices"])
        rows.append(
            [
                InlineKeyboardButton(
                    f"📝 Revision PDF: {qid} ({w_cnt} Wrong Qs)",
                    callback_data=f"dash:revpdf:{qid}",
                )
            ]
        )
        if config.WEBAPP_URL:
            cbt_url = f"{config.WEBAPP_URL}/webapp?quiz_id={qid}&user_id={user.id}"
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🎯 CBT Re-test: {qid}",
                        web_app=WebAppInfo(url=cbt_url),
                    )
                ]
            )

    await message.reply_text(
        "🔄 *Personal Wrong & Skipped Questions Re-test*\n\n"
        "जिन क्विज़ में आपके उत्तर गलत हुए या छूटे थे, उनका पर्सनल री-टेस्ट दें या व्याख्या सहित Revision PDF डाउनलोड करें:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(rows),
    )


@strict_access_check
async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    `/leaderboard [quiz_id]` — Display rank standings, PNG visual scorecard,
    and Top-3 winner certificates for a quiz.
    """
    message = update.effective_message
    if not message:
        return

    quiz_id = context.args[0].strip() if (context.args and len(context.args) >= 1) else ""
    if not quiz_id:
        quizzes = await _fetch_saved_quizzes(limit=15)
        if not quizzes:
            await message.reply_text("📭 अभी कोई क्विज़ उपलब्ध नहीं है।")
            return
        buttons = [
            [
                InlineKeyboardButton(
                    f"🏆 [{qz['quiz_id']}] {str(qz.get('title', ''))[:28]}",
                    callback_data=f"dash:lb:{qz['quiz_id']}",
                )
            ]
            for qz in quizzes
        ]
        await message.reply_text(
            "🏆 *Leaderboard, Visual Scorecard & Top-3 Certificates*\n"
            "नीचे से एक क्विज़ चुनें या `/leaderboard <quiz_id>` लिखें:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    await _send_quiz_leaderboard_assets(message, quiz_id)


async def _send_quiz_leaderboard_assets(message: Any, quiz_id: str) -> None:
    """Fetch top scores for `quiz_id` and post text standings + PNG Scorecard + Top-3 Certificates."""
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        await message.reply_text(f"❌ Quiz ID `{quiz_id}` नहीं मिला।", parse_mode="Markdown")
        return

    assert db.user_results is not None
    cursor = db.user_results.find(
        {"quiz_id": quiz_id},
        {"_id": 0},
    ).sort([("score", -1), ("accuracy", -1), ("avg_time", 1)])
    all_results = await cursor.to_list(length=200)

    if not all_results:
        await message.reply_text(
            f"ℹ️ Quiz `{quiz_id}` ({quiz_doc.get('title')}) के लिए अभी तक कोई परिणाम दर्ज नहीं हुआ है।",
            parse_mode="Markdown",
        )
        return

    # Deduplicate keeping each user's best score
    best_by_user: Dict[int, Dict[str, Any]] = {}
    for row in all_results:
        uid = int(row.get("user_id", 0))
        if uid not in best_by_user:
            best_by_user[uid] = row

    ranked_rows = list(best_by_user.values())
    ranked_rows.sort(key=lambda r: (-float(r.get("score", 0)), -float(r.get("accuracy", 0)), float(r.get("avg_time", 999))))
    for idx, r in enumerate(ranked_rows, start=1):
        r["rank"] = idx

    status_msg = await message.reply_text("⏳ Generating Visual Scorecard & Top-3 Winner Certificates...")

    quiz_meta = {
        "quiz_id": quiz_id,
        "title": quiz_doc.get("title", quiz_id),
        "subject": quiz_doc.get("subject", "General"),
        "topic": quiz_doc.get("topic", "Mixed"),
        "total_questions": len(quiz_doc.get("questions", [])),
    }

    try:
        scorecard_bytes = await generate_visual_scorecard(quiz_meta, ranked_rows)
        await message.reply_photo(
            photo=scorecard_bytes,
            caption=f"📊 *Leaderboard Scorecard:* {quiz_meta['title']} (`{quiz_id}`)",
            parse_mode="Markdown",
        )

        certs = await generate_winner_certificates(quiz_meta, ranked_rows[:3])
        for c in certs:
            if c.get("image_bytes"):
                await message.reply_photo(
                    photo=c["image_bytes"],
                    caption=f"🏅 *Rank #{c['rank']} Certificate:* {c['user_name']}",
                    parse_mode="Markdown",
                )
        await status_msg.delete()
    except Exception as exc:
        logger.exception("Leaderboard asset generation failed: %s", exc)
        await status_msg.edit_text(f"❌ Error generating scorecard/certificates: {exc}")


@operator_only
async def branding_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Any:
    """`/branding` — Opens the interactive PDF Branding, Logo & Watermark studio."""
    return await pdf_settings_entry(update, context)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/admin` — Opens the Super Admin Allowed Users & Strict Mode control panel."""
    await allowed_users_command(update, context)


async def global_cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    `/cancel` — Global fallback command when no ConversationHandler is active.
    (Active ConversationHandlers intercept `/cancel` first in `group=0`.)
    """
    context.user_data.clear()
    if update.effective_message:
        await update.effective_message.reply_text(
            "✅ सभी अस्थायी सेशन और ड्राफ़्ट साफ़ कर दिए गए हैं। मुख्य मेनू के लिए `/start` दबाएँ।",
            parse_mode="Markdown",
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/help` — Complete bilingual guide for operators and students."""
    message = update.effective_message
    if not message:
        return

    help_text = (
        "ℹ️ *Smart Quiz & CBT Platform — Complete Guide*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "🔹 *1. क्विज़ बनाना (Operators Only):*\n"
        "   • `/create` — Raw Text, CSV/Excel (`.xlsx`), 200MB तक की PDF (Google Drive लिंक सहित), "
        "फोटो/स्क्रीनशॉट (OCR) या AI से परीक्षा पैटर्न के प्रश्न बनाएँ।\n"
        "   • `/manage_quizzes` — किसी भी प्रश्न को एडिट या क्विज़ डिलीट करें।\n\n"
        "🔹 *2. लाइव पोल क्विज़ और शेड्यूलिंग:*\n"
        "   • `/livequiz <quiz_id>` — ग्रुप या चैट में 4 मोड (Normal, Sudden Death, 3-Lifeline, Fastest Finger) में लाइव क्विज़ चलाएँ।\n"
        "   • `/schedule <quiz_id> YYYY-MM-DD HH:MM` — IST समय पर ऑटोमैटिक क्विज़ शेड्यूल करें।\n\n"
        "🔹 *3. CBT Mini App और पर्सनल रिवीज़न:*\n"
        "   • `/cbt` — NTA/BPSC जैसा ऑनलाइन CBT मॉक टेस्ट और Practice Mode खोलें।\n"
        "   • `/retest` — केवल अपने गलत/छूटे हुए प्रश्नों का री-टेस्ट दें या व्याख्या सहित Revision PDF डाउनलोड करें।\n"
        "   • `/leaderboard` — क्विज़ रैंक, स्कोरकार्ड और Top-3 गोल्ड/सिल्वर/ब्रॉन्ज़ सर्टिफिकेट देखें।\n\n"
        "🔹 *4. कस्टम PDF ब्रांडिंग और एडमिन नियंत्रण:*\n"
        "   • `/branding` — कोचिंग/लाइब्रेरी का नाम, लोगो, तिरछा वॉटरमार्क, Hex रंग और 3 लेआउट सेट करें।\n"
        "   • `/admin` — (Super Admin) नए ऑपरेटर जोड़ें/हटाएँ और Strict Mode चालू/बंद करें।\n"
        "   • `/cancel` — किसी भी चल रही प्रक्रिया को तुरंत रद्द करें।"
    )
    await message.reply_text(help_text, parse_mode="Markdown")


# -----------------------------------------------------------------------------
# Non-Conversation Dashboard Inline Callback Router (`dash:*`, registered in group=1)
# -----------------------------------------------------------------------------
async def handle_dashboard_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Any:
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    if not query or not user or not chat:
        return None

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    quiz_id = parts[2] if len(parts) > 2 else ""

    if action == "pdf_settings":
        if not await is_authorized(user.id):
            await query.answer("⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।", show_alert=True)
            return None
        await query.answer()
        preset = await db.get_pdf_preset(user.id)
        context.user_data["pdf_preset_draft"] = preset
        context.user_data["pdf_target_quiz_id"] = None
        await query.message.reply_text(
            _format_preset_dashboard(preset, None),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=False),
        )
        return PDF_STATE_MENU

    if action == "list_quizzes":
        await query.answer()
        quizzes = await _fetch_saved_quizzes(limit=25)
        if not quizzes:
            await query.edit_message_text("📭 अभी कोई क्विज़ उपलब्ध नहीं है।")
            return None

        buttons: List[List[InlineKeyboardButton]] = []
        for qz in quizzes:
            qid = qz["quiz_id"]
            title = str(qz.get("title", "Untitled"))[:28]
            q_cnt = len(qz.get("questions", []))
            buttons.append(
                [
                    InlineKeyboardButton(
                        f"📘 [{qid}] {title} ({q_cnt} Qs)",
                        callback_data=f"dash:view:{qid}",
                    )
                ]
            )
        await query.edit_message_text(
            "📚 *Saved Quizzes Library*\nनीचे से एक क्विज़ चुनें:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return None

    if action == "view" and quiz_id:
        quiz_doc = await db.get_quiz(quiz_id)
        if not quiz_doc:
            await query.answer("❌ Quiz not found.", show_alert=True)
            return None
        await query.answer()

        q_cnt = len(quiz_doc.get("questions", []))
        card = (
            f"📘 *{quiz_doc.get('title')}*\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 *Quiz ID:* `{quiz_id}`\n"
            f"📚 *Subject:* {quiz_doc.get('subject', 'General')}\n"
            f"🔖 *Topic:* {quiz_doc.get('topic', 'Mixed')}\n"
            f"❓ *Questions:* {q_cnt}\n"
            f"⏱️ *Timer:* {quiz_doc.get('timer', 30)}s | ➖ *Neg:* -{quiz_doc.get('negative_marking', 0)}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "नीचे से एक्शन चुनें:"
        )
        await query.edit_message_text(
            card,
            parse_mode="Markdown",
            reply_markup=_build_quiz_action_keyboard(quiz_id, user.id),
        )
        return None

    if action == "start" and quiz_id:
        if not await is_authorized(user.id):
            await query.answer("⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।", show_alert=True)
            return None
        quiz_doc = await db.get_quiz(quiz_id)
        if not quiz_doc:
            await query.answer("❌ Quiz not found.", show_alert=True)
            return None

        setup_token = uuid.uuid4().hex[:10]
        PENDING_SETUP[setup_token] = {
            "action": "instant",
            "chat_id": chat.id,
            "creator_id": user.id,
            "quiz_id": quiz_id,
        }
        await query.answer()
        await query.message.reply_text(
            f"🎮 *Select Live Quiz Mode for* `{quiz_id}` ({quiz_doc.get('title')}):",
            parse_mode="Markdown",
            reply_markup=_mode_selection_keyboard(setup_token),
        )
        return None

    if action == "sched" and quiz_id:
        if not await is_authorized(user.id):
            await query.answer("⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।", show_alert=True)
            return None
        await query.answer()
        await query.message.reply_text(
            f"⏰ *Schedule Quiz `{quiz_id}`*\n\n"
            "जिस ग्रुप या चैट में क्विज़ शेड्यूल करना है, वहाँ यह कमांड भेजें (IST समय में):\n"
            f"`/schedule {quiz_id} 2026-12-06 20:30`",
            parse_mode="Markdown",
        )
        return None

    if action == "pdf" and quiz_id:
        if not await is_authorized(user.id):
            await query.answer("⛔ केवल Authorized Operators ही फुल पेपर PDF एक्सपोर्ट कर सकते हैं।", show_alert=True)
            return None
        quiz_doc = await db.get_quiz(quiz_id)
        if not quiz_doc:
            await query.answer("❌ Quiz not found.", show_alert=True)
            return None
        await query.answer()
        preset = await db.get_pdf_preset(user.id)
        context.user_data["pdf_preset_draft"] = preset
        context.user_data["pdf_target_quiz_id"] = quiz_id
        await query.message.reply_text(
            _format_preset_dashboard(preset, quiz_id),
            parse_mode="Markdown",
            reply_markup=_pdf_studio_keyboard(preset, has_target_quiz=True),
        )
        return PDF_STATE_MENU

    if action == "revpdf" and quiz_id:
        await query.answer("⏳ Generating your Personal Revision PDF...")
        try:
            pdf_bytes, filename, count = await generate_custom_pdf(
                quiz_id=quiz_id,
                operator_id=user.id,
                user_wrong_only=True,
                user_id=user.id,
            )
            await query.message.reply_document(
                document=io.BytesIO(pdf_bytes),
                filename=filename,
                caption=(
                    f"📝 *Personal Revision Notes:* `{quiz_id}`\n"
                    f"🎯 इसमें आपके कुल *{count}* गलत/छूटे हुए प्रश्न और उनकी व्याख्या शामिल हैं।"
                ),
                parse_mode="Markdown",
            )
        except ValueError as val_err:
            await query.message.reply_text(f"ℹ️ {val_err}")
        except Exception as exc:
            logger.exception("Personal revision PDF failed: %s", exc)
            await query.message.reply_text(f"❌ Revision PDF error: {exc}")
        return None

    if action == "lb" and quiz_id:
        await query.answer("⏳ Loading leaderboard...")
        await _send_quiz_leaderboard_assets(query.message, quiz_id)
        return None

    await query.answer()
    return None


# -----------------------------------------------------------------------------
# Build & Wire python-telegram-bot Application (Strict Priority Order)
# -----------------------------------------------------------------------------
def build_ptb_application() -> Application:
    """
    Create and configure the PTB v21.6 Application with strict handler priority:
      - group=-1 : Strict Mode security gatekeeper (`admin_panel.py`)
      - group=0  : ALL ConversationHandlers FIRST (`quiz_creator`, `pdf_studio`, `admin_panel`),
                   followed by all 12 slash CommandHandlers, `auth`, and `live_quiz_engine`
      - group=1  : General / non-conversation dashboard inline callbacks (`dash:*`) & global `/cancel`
    """
    ptb_app = Application.builder().token(config.BOT_TOKEN).build()

    # 1. group=0 FIRST: Register all ConversationHandlers before any generic handlers
    register_quiz_creator_handlers(ptb_app, group=0)
    register_generator_handlers(ptb_app)
    register_admin_panel_handlers(ptb_app)

    # 2. group=0: Register all 12 Menu Slash CommandHandlers & aliases
    ptb_app.add_handler(CommandHandler("start", start_command), group=0)
    ptb_app.add_handler(CommandHandler(["myquizzes", "my_quizzes", "revise"], my_quizzes_command), group=0)
    ptb_app.add_handler(CommandHandler("livequiz", livequiz_command), group=0)
    ptb_app.add_handler(CommandHandler("schedule", schedule_command), group=0)
    ptb_app.add_handler(CommandHandler("cbt", cbt_command), group=0)
    ptb_app.add_handler(CommandHandler("retest", retest_command), group=0)
    ptb_app.add_handler(CommandHandler("leaderboard", leaderboard_command), group=0)
    ptb_app.add_handler(CommandHandler("branding", branding_command), group=0)
    ptb_app.add_handler(CommandHandler("admin", admin_command), group=0)
    ptb_app.add_handler(CommandHandler("help", help_command), group=0)

    # Register existing auth (/add_operator, /remove_operator) & live engine (/start_quiz, /schedule_quiz, PollAnswerHandler)
    register_auth_handlers(ptb_app)
    register_live_quiz_handlers(ptb_app)

    # 3. group=1: Non-conversation dashboard callbacks & global fallback `/cancel`
    ptb_app.add_handler(
        CallbackQueryHandler(
            handle_dashboard_callbacks,
            pattern=r"^dash:(?!create_quiz$)",
        ),
        group=1,
    )
    ptb_app.add_handler(CommandHandler("cancel", global_cancel_command), group=1)

    # 4. Global Error Handler
    ptb_app.add_error_handler(global_error_handler)

    return ptb_app


# -----------------------------------------------------------------------------
# FastAPI Lifespan & App Instance
# -----------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Manage full startup and shutdown lifecycle:
      1. Connect MongoDB pool
      2. Ensure Devanagari / Latin / Emoji TTF fonts exist in ./fonts/
      3. Restore persistent PDF logos from MongoDB Base64 to ./logos/
      4. Initialize & start PTB Application + register native Telegram Menu commands (`set_my_commands`)
      5. Restore pending IST scheduled quizzes from MongoDB
      6. Start non-blocking polling loop (drop_pending_updates=True)
    """
    logger.info("🚀 Starting Telegram Quiz Bot & CBT WebApp Server...")

    # Step 1: Connect MongoDB
    await db.connect()

    # Step 2: Preload NotoSansDevanagari, NotoSans & NotoEmoji fonts
    await ensure_fonts()

    # Step 3: Restore persistent logos from MongoDB after Render container restart
    await restore_persistent_logos()

    # Step 4: Initialize PTB Application
    ptb_app = build_ptb_application()
    app.state.ptb_app = ptb_app

    await ptb_app.initialize()
    await ptb_app.start()

    # Step 5: Register all 12 bilingual slash commands in Telegram's native Menu button
    try:
        await ptb_app.bot.set_my_commands(BOT_MENU_COMMANDS)
        logger.info("📋 Registered %d slash commands in Telegram native Menu button.", len(BOT_MENU_COMMANDS))
    except TelegramError as cmd_err:
        logger.warning("⚠️ Could not set Telegram bot menu commands: %s", cmd_err)

    # Step 6: Restore pending IST scheduled quizzes from MongoDB
    await restore_scheduled_quizzes(ptb_app)

    # Step 7: Start Polling cleanly in background
    if ptb_app.updater is not None:
        await ptb_app.updater.start_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
        )
        logger.info("📡 Telegram Bot polling started successfully.")

    try:
        yield
    finally:
        logger.info("🛑 Shutting down Telegram Bot & database connections...")
        if ptb_app.updater is not None and ptb_app.updater.running:
            await ptb_app.updater.stop()
        await ptb_app.stop()
        await ptb_app.shutdown()
        await db.disconnect()
        logger.info("✅ Graceful shutdown completed.")


app = FastAPI(
    title="Telegram Quiz Bot & CBT Mini App",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount Telegram Mini App CBT routes (/webapp, /api/...) & Admin Access API
app.include_router(webapp_router)
app.include_router(admin_router)


@app.get("/")
async def root_health() -> Dict[str, str]:
    """Root endpoint for Render & external keep-alive pings."""
    return {"status": "ok"}


@app.get("/health")
async def health_check() -> Dict[str, str]:
    """Dedicated health check endpoint for Render & cron-job.org."""
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=config.PORT,
        reload=False,
        log_level="info",
    )
