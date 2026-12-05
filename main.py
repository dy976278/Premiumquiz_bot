# -*- coding: utf-8 -*-
"""
Main Application Entry Point for the Telegram Quiz Bot & CBT Mini App.
Integrates:
  - FastAPI + Uvicorn web server (health checks + Mini App WebApp API/UI + Admin Access API)
  - python-telegram-bot (v21.6) async Application + JobQueue + Polling inside FastAPI lifespan
  - MongoDB async connection pool (`database.py`) & startup schedule restoration (`live_quiz_engine.py`)
  - Hindi / English / Emoji font preloading (`generators.py`) & persistent logo restoration (`admin_panel.py`)
  - Bilingual `/start` & `/my_quizzes` interactive dashboard with quick action buttons
  - Global error handler preventing polling loop crashes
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
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from admin_panel import (
    admin_router,
    register_admin_panel_handlers,
    restore_persistent_logos,
)
from auth import is_authorized, register_auth_handlers
from config import config
from database import db
from generators import (
    PDF_STATE_MENU,
    _format_preset_dashboard,
    _pdf_studio_keyboard,
    ensure_fonts,
    generate_custom_pdf,
    register_generator_handlers,
)
from live_quiz_engine import (
    PENDING_SETUP,
    _mode_selection_keyboard,
    register_live_quiz_handlers,
    restore_scheduled_quizzes,
)
from quiz_creator import (
    STATE_SOURCE_SELECT,
    _source_selection_keyboard,
    register_quiz_creator_handlers,
)
from webapp_routes import router as webapp_router

logger = logging.getLogger("quiz_bot.main")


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
    """
    Build inline action buttons for a saved quiz:
      - ▶️ Start Live
      - ⏰ Schedule
      - 📄 Custom PDF
      - 📝 Personal Revision PDF
      - 🖥️ Open CBT Mini App (WebAppInfo if WEBAPP_URL is configured)
    """
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("▶️ Start Live", callback_data=f"dash:start:{quiz_id}"),
            InlineKeyboardButton("⏰ Schedule", callback_data=f"dash:sched:{quiz_id}"),
        ],
        [
            InlineKeyboardButton("📄 Custom PDF", callback_data=f"dash:pdf:{quiz_id}"),
            InlineKeyboardButton("📝 Personal Revision PDF", callback_data=f"dash:revpdf:{quiz_id}"),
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
# Main Commands: /start, /my_quizzes & /revise
# -----------------------------------------------------------------------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Bilingual (Hindi + English + Emoji) `/start` welcome menu.
    Shows operator dashboard buttons for authorized operators, and Mini App / Revision
    options for students/participants.
    """
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    authorized = await is_authorized(user.id)
    first_name = user.first_name or "Friend"

    if authorized:
        admin_hint = (
            "\n• 🛡️ *Super Admin:* `/allowed_users` से यूज़र परमिशन और Strict Mode कंट्रोल करें"
            if user.id == config.SUPER_ADMIN_ID
            else ""
        )
        text = (
            f"🙏 *नमस्ते {first_name}! Welcome to Smart Quiz & CBT Studio* 🚀\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "आप एक **Authorized Operator** हैं। यहाँ से आप AI/PDF/Excel द्वारा क्विज़ बना सकते हैं, "
            "टेलीग्राम ग्रुप में लाइव पोल क्विज़ चला सकते हैं, कस्टम ब्रांडेड PDF जनरेट कर सकते हैं, "
            "या NTA/BPSC जैसा CBT Mini App खोल सकते हैं:\n\n"
            "• ➕ *Create Quiz:* Text, CSV/Excel, 200MB PDF, Photo या AI से प्रश्न बनाएँ\n"
            "• 📚 *My Quizzes:* सेव किए गए क्विज़ देखें, लाइव चलाएँ या PDF/CBT खोलें\n"
            "• 🛠️ *Manage Quizzes:* `/manage_quizzes` से प्रश्न एडिट या क्विज़ डिलीट करें\n"
            "• 🎨 *PDF Branding Settings:* कोचिंग हेडर, लोगो (`/set_logo`), वॉटरमार्क और रंग सेट करें"
            f"{admin_hint}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 नीचे दिए गए विकल्पों में से चुनें:"
        )

        kb_rows: List[List[InlineKeyboardButton]] = [
            [InlineKeyboardButton("➕ Create Quiz", callback_data="dash:create_quiz")],
            [InlineKeyboardButton("📚 My Quizzes", callback_data="dash:list_quizzes")],
            [InlineKeyboardButton("🎨 PDF Branding Settings", callback_data="dash:pdf_settings")],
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
            "यहाँ आप अपने गलत या छूटे हुए प्रश्नों का **Personal Revision PDF** डाउनलोड कर सकते हैं "
            "और **CBT Mini App** में ऑनलाइन मॉक टेस्ट दे सकते हैं:\n"
            "• अपने गलत प्रश्नों की सूची देखने के लिए `/my_quizzes` या `/revise` भेजें।"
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


async def my_quizzes_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List saved quizzes from MongoDB with interactive selection buttons."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    quizzes = await _fetch_saved_quizzes(limit=20)
    if not quizzes:
        await message.reply_text(
            "📭 अभी डेटाबेस में कोई क्विज़ सेव नहीं है।\n"
            "नया क्विज़ बनाने के लिए `/create_quiz` का उपयोग करें।",
            parse_mode="Markdown",
        )
        return

    buttons: List[List[InlineKeyboardButton]] = []
    for qz in quizzes:
        qid = qz["quiz_id"]
        title = str(qz.get("title", "Untitled"))[:30]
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
        "📚 *Saved Quizzes Library*\n"
        "किसी भी क्विज़ पर क्लिक करके उसे लाइव चलाएँ, शेड्यूल करें, कस्टम PDF डाउनलोड करें या CBT Mini App में खोलें:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


# -----------------------------------------------------------------------------
# Dashboard Inline Callback Router (`dash:*`)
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

    # 1. Trigger Create Quiz Menu
    if action == "create_quiz":
        if not await is_authorized(user.id):
            await query.answer("⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।", show_alert=True)
            return None
        await query.answer()
        context.user_data["quiz_draft"] = {}
        await query.message.reply_text(
            "🛠️ *Create New Quiz — Step 1: Choose Input Source*\n\n"
            "आप किस माध्यम से प्रश्न (MCQs) जोड़ना चाहते हैं? नीचे से एक विकल्प चुनें:\n"
            "_(Use /cancel anytime to abort)_",
            parse_mode="Markdown",
            reply_markup=_source_selection_keyboard(),
        )
        return STATE_SOURCE_SELECT

    # 2. Trigger PDF Branding Settings Menu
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

    # 3. List Saved Quizzes
    if action == "list_quizzes":
        await query.answer()
        quizzes = await _fetch_saved_quizzes(limit=20)
        if not quizzes:
            await query.edit_message_text("📭 अभी कोई क्विज़ उपलब्ध नहीं है।")
            return None

        buttons: List[List[InlineKeyboardButton]] = []
        for qz in quizzes:
            qid = qz["quiz_id"]
            title = str(qz.get("title", "Untitled"))[:30]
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
            "📚 *Saved Quizzes Library*\n"
            "नीचे से एक क्विज़ चुनें:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return None

    # 4. View Single Quiz Action Card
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

    # 5. Quick Start Live Quiz (Prompts 4-Mode Selector from live_quiz_engine)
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

    # 6. Schedule Helper Instruction
    if action == "sched" and quiz_id:
        if not await is_authorized(user.id):
            await query.answer("⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।", show_alert=True)
            return None
        await query.answer()
        await query.message.reply_text(
            f"⏰ *Schedule Quiz `{quiz_id}`*\n\n"
            "जिस ग्रुप या चैट में क्विज़ शेड्यूल करना है, वहाँ यह कमांड भेजें (IST समय में):\n"
            f"`/schedule_quiz {quiz_id} 2026-12-06 20:30`",
            parse_mode="Markdown",
        )
        return None

    # 7. Open Custom PDF Studio for this Quiz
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

    # 8. Generate Personal Revision PDF (Wrong / Skipped Questions Only)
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

    return None


# -----------------------------------------------------------------------------
# Build & Wire python-telegram-bot Application
# -----------------------------------------------------------------------------
def build_ptb_application() -> Application:
    """Create and configure the PTB v21.6 Application with all modular handlers."""
    ptb_app = Application.builder().token(config.BOT_TOKEN).build()

    # 1. Core Start & Library Commands
    ptb_app.add_handler(CommandHandler("start", start_command))
    ptb_app.add_handler(CommandHandler("my_quizzes", my_quizzes_command))
    ptb_app.add_handler(CommandHandler("revise", my_quizzes_command))

    # 2. Auth Handlers (/add_operator, /remove_operator)
    register_auth_handlers(ptb_app)

    # 3. ConversationHandlers (Quiz Creator & PDF Branding Studio)
    register_quiz_creator_handlers(ptb_app)
    register_generator_handlers(ptb_app)

    # 4. Dashboard Quick-Action Callbacks
    ptb_app.add_handler(CallbackQueryHandler(handle_dashboard_callbacks, pattern=r"^dash:"))

    # 5. Live Poll Quiz Engine & Scheduler Handlers
    register_live_quiz_handlers(ptb_app)

    # 6. Admin Panel, Allowed Users Manager, Quiz Editor & Strict Mode Gatekeeper
    register_admin_panel_handlers(ptb_app)

    # 7. Global Error Handler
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
      4. Initialize & start PTB Application + restore pending IST scheduled quizzes
      5. Start non-blocking polling loop (drop_pending_updates=True)
      6. On shutdown: cleanly stop updater, PTB app, and MongoDB pool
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

    # Step 5: Restore pending IST scheduled quizzes from MongoDB
    await restore_scheduled_quizzes(ptb_app)

    # Step 6: Start Polling cleanly in background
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
