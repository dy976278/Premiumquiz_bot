"""
main.py
Unified single-event-loop async entrypoint for:
  1. PyMongo Native Async MongoDB connection & startup verification
  2. python-telegram-bot v22 Application (all handlers from quiz_creator, live_quiz + PollAnswerHandler, pdf_maker)
  3. APScheduler Live Quiz Scheduler (5-min & 1-min alerts + 3-2-1 countdown launches)
  4. FastAPI + Uvicorn server hosting /health, /app (CBT Mini App), and HMAC-protected /api/*
"""

from __future__ import annotations

import asyncio
import html
import logging
import signal
import sys
from typing import Any

import uvicorn
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ParseMode
from telegram.error import Conflict, NetworkError, TelegramError
from telegram.ext import (
    AIORateLimiter,
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    filters,
)

from ai_engine import ai_engine
from config import ConfigurationError, settings
from database import db
from handlers.live_quiz import (
    ACTIVE_SESSIONS,
    get_live_quiz_handlers,
    init_live_scheduler,
    shutdown_live_scheduler,
)
from handlers.quiz_creator import get_quiz_creator_handlers
from utils.pdf_maker import get_pdf_customizer_handlers
from web_app.server import app as fastapi_app
from web_app.server import set_bot_instance


# =============================================================================
# LOGGING CONFIGURATION
# =============================================================================

def _configure_logging() -> None:
    level = getattr(logging, settings.LOG_LEVEL, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )
    # Reduce noisy third-party library logs while keeping errors visible
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.INFO)
    logging.getLogger("weasyprint").setLevel(logging.WARNING)
    logging.getLogger("fontTools").setLevel(logging.WARNING)


logger = logging.getLogger("main")


# =============================================================================
# PRIVATE /start, /help & GLOBAL ERROR HANDLERS
# =============================================================================

def _build_webapp_url(quiz_id: str | None = None, mode: str | None = None) -> str:
    base = settings.WEBAPP_URL.rstrip("/")
    if not base:
        return ""
    if not base.endswith("/app"):
        base = f"{base}/app"
    params: list[str] = []
    if quiz_id:
        params.append(f"quiz_id={quiz_id}")
    if mode:
        params.append(f"mode={mode}")
    return f"{base}?{'&'.join(params)}" if params else base


async def cmd_start_private(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Private chat /start handler:
      - Deep-link `/start cbt_<QUIZ_ID>`    -> Instant CBT Mini App launch button
      - Deep-link `/start retest_<QUIZ_ID>` -> Instant Retest Wrong Qs Mini App button
      - Plain `/start`                      -> Role-aware Welcome & Control Panel
    """
    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None:
        return

    # 1. Handle CBT & Retest Deep-Links (works for any participant arriving from a Group)
    if context.args:
        payload = context.args[0].strip()
        if payload.startswith("cbt_") or payload.startswith("retest_"):
            is_retest = payload.startswith("retest_")
            qid = payload.split("_", 1)[1].strip().upper()
            quiz = await db.get_quiz(qid)
            if not quiz:
                await msg.reply_text(
                    f"❌ Quiz <code>{html.escape(qid)}</code> was not found.",
                    parse_mode=ParseMode.HTML,
                )
                return

            mode_arg = "wrong" if is_retest else "full"
            webapp_url = _build_webapp_url(quiz_id=qid, mode=mode_arg)
            if not webapp_url:
                await msg.reply_text(
                    "⚠️ CBT Mini App URL (`WEBAPP_URL`) is not configured yet. Please contact the Bot Owner."
                )
                return

            btn_label = "🔁 Retest Wrong Questions (CBT)" if is_retest else "📱 Open Exam CBT Mini App"
            mode_title = "Targeted Retest (Wrong & Skipped Only)" if is_retest else "Full CBT Exam Mode"
            await msg.reply_text(
                f"📱 <b>{html.escape(quiz['title'])}</b>\n"
                f"🆔 <b>Quiz ID:</b> <code>{html.escape(qid)}</code>\n"
                f"🎯 <b>Mode:</b> {mode_title}\n"
                f"❓ <b>Questions:</b> {quiz.get('total_questions', 0)} | ⏱ <b>Timer:</b> {quiz.get('timer', 30)}s/Q\n\n"
                "<i>Tap below to launch the CBT interface inside Telegram:</i>",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton(btn_label, web_app=WebAppInfo(url=webapp_url))]]
                ),
                parse_mode=ParseMode.HTML,
            )
            return

    # 2. Check authorization for creator/owner dashboard
    is_owner = db.is_owner(user.id)
    is_auth = is_owner or await db.is_user_authorized(user.id)

    if not is_auth:
        rows: list[list[InlineKeyboardButton]] = []
        home_url = _build_webapp_url()
        if home_url:
            rows.append([InlineKeyboardButton("📱 Open CBT Mini App", web_app=WebAppInfo(url=home_url))])
        await msg.reply_text(
            f"👋 Hello <b>{html.escape(user.full_name)}</b>!\n\n"
            "You can participate in Live Group Quizzes, open CBT Mini App tests, and receive your "
            "<b>Personal Revision Notes PDF</b> directly in this chat.\n\n"
            f"🔒 Quiz creation is restricted to approved hosts. Your Telegram ID: <code>{user.id}</code>",
            reply_markup=InlineKeyboardMarkup(rows) if rows else None,
            parse_mode=ParseMode.HTML,
        )
        return

    role_badge = "👑 BOT OWNER" if is_owner else "✅ AUTHORIZED CREATOR"
    rows = [
        [InlineKeyboardButton("➕ Create New Quiz (/newquiz)", callback_data="menu:newquiz")],
        [InlineKeyboardButton("🎨 PDF Branding Studio", callback_data="pdfm:open:none")],
    ]
    home_url = _build_webapp_url()
    if home_url:
        rows.append([InlineKeyboardButton("📱 Open CBT Mini App", web_app=WebAppInfo(url=home_url))])

    owner_cmds = (
        "\n\n<b>👑 Owner Controls:</b>\n"
        "• /models — Live Gemini/Groq AI model switcher\n"
        "• /adduser &lt;id&gt; | /removeuser &lt;id&gt; | /users\n"
        "• /protect [on|off] — Toggle anti-forwarding\n"
        "• /scheduled — View/cancel scheduled quizzes"
        if is_owner
        else ""
    )

    await msg.reply_text(
        f"🚀 <b>Telegram CBT Quiz Bot</b>  <code>[{role_badge}]</code>\n\n"
        "<b>Core Commands:</b>\n"
        "• /newquiz — Create quiz (Bulk Text, PDF, CSV/Excel, Photo, GDrive &gt;20MB, AI)\n"
        "• /myquizzes — Open saved quizzes &amp; launch dashboard\n"
        "• /startquiz &lt;ID&gt; — Launch 4-Mode Native Poll Live Quiz in Group or DM\n"
        "• /schedulelive &lt;ID&gt; &lt;YYYY-MM-DD&gt; &lt;HH:MM&gt; [mode] — Smart 5m/1m/3-2-1 scheduler\n"
        "• /pdfstudio [ID] — Pro Test-Series PDF &amp; HTML customizer\n"
        "• /pause | /resume | /stop — Live quiz controls"
        f"{owner_cmds}",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode=ParseMode.HTML,
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Quick /help reference."""
    msg = update.effective_message
    if msg is None:
        return
    await msg.reply_text(
        "📘 <b>Quick Help Guide</b>\n\n"
        "1. <b>Create Quiz:</b> /newquiz (paste 100+ MCQs, upload PDF/CSV/Excel/Photo ≤20MB, send Google Drive link &gt;20MB, or generate via AI).\n"
        "2. <b>Live Group Quiz:</b> Use <i>🚀 Launch Live in Group</i> or run <code>/startquiz QUIZ_ID</code> in your group.\n"
        "3. <b>Native Quiz Polls &amp; 4 Modes:</b> Normal, 1-Strike Sudden Death, 3-Lifeline Survival, Fastest Finger First.\n"
        "4. <b>Auto-Pause:</b> Pauses automatically after 4 unanswered questions; any group member can click Resume.\n"
        "5. <b>Custom PDF Notes:</b> /pdfstudio to customize logos, watermarks, hex colors &amp; save default preset.\n"
        "6. <b>CBT Mini App:</b> Launch from quiz dashboard or group Retest button.",
        parse_mode=ParseMode.HTML,
    )


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch all unhandled handler exceptions cleanly so the 24x7 process never crashes."""
    err = context.error
    if isinstance(err, Conflict):
        logger.error("Telegram Conflict: Another bot instance is polling with the same BOT_TOKEN.")
        return
    if isinstance(err, NetworkError):
        logger.warning("Transient Telegram NetworkError: %s", err)
        return

    logger.error("Unhandled exception while processing update %r", update, exc_info=err)

    if isinstance(update, Update):
        try:
            if update.callback_query:
                await update.callback_query.answer("⚠️ An unexpected error occurred. Please retry.", show_alert=False)
            elif update.effective_message and update.effective_chat and update.effective_chat.type == "private":
                await update.effective_message.reply_text(
                    "⚠️ Something went wrong while processing your request. The error has been logged."
                )
        except TelegramError:
            pass


# =============================================================================
# BOT APPLICATION FACTORY & STARTUP COMMAND SYNC
# =============================================================================

def build_telegram_application() -> Application[Any, Any, Any, Any, Any, Any]:
    """Assemble PTB v22 Application with rate limiter and all modular handlers."""
    application = (
        ApplicationBuilder()
        .token(settings.BOT_TOKEN)
        .rate_limiter(
            AIORateLimiter(
                overall_max_rate=25,
                overall_time_period=1,
                group_max_rate=18,
                group_time_period=60,
            )
        )
        .concurrent_updates(True)
        .build()
    )

    # 1. Core private /start & /help
    application.add_handler(CommandHandler("start", cmd_start_private, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler("help", cmd_help))

    # 2. Quiz Creator, Owner Admin (/adduser, /removeuser, /models), Hybrid Flow & Dashboard
    for handler in get_quiz_creator_handlers():
        application.add_handler(handler)

    # 3. Pro PDF/HTML Customizer Studio (/pdfstudio, /pdfpreset, pdfm:* callbacks)
    for handler in get_pdf_customizer_handlers():
        application.add_handler(handler)

    # 4. Live Quiz Engine (Native Quiz Polls + PollAnswerHandler, 4 Modes, 5s Status Bar, Auto-Pause, APScheduler)
    for handler in get_live_quiz_handlers():
        application.add_handler(handler)

    # 5. Global resilient error handler
    application.add_error_handler(global_error_handler)
    return application


async def _register_bot_commands(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Sync Telegram's native `/` command menu cleanly on startup."""
    commands = [
        BotCommand("start", "Open dashboard / help menu"),
        BotCommand("newquiz", "Create a new quiz (Text, PDF, CSV, GDrive, AI)"),
        BotCommand("myquizzes", "View saved quizzes & launch dashboard"),
        BotCommand("startquiz", "Launch a 4-Mode Native Poll Live Quiz"),
        BotCommand("schedulelive", "Schedule live quiz with 5m/1m alerts"),
        BotCommand("pdfstudio", "Customize Pro Test-Series PDF & HTML preset"),
        BotCommand("models", "Owner: View & switch live Gemini/Groq models"),
        BotCommand("pause", "Owner: Pause active live quiz"),
        BotCommand("resume", "Resume paused live quiz"),
        BotCommand("stop", "Owner: Stop active live quiz"),
        BotCommand("cancel", "Cancel current step"),
        BotCommand("help", "Quick usage guide"),
    ]
    try:
        await application.bot.set_my_commands(commands)
    except TelegramError as exc:
        logger.warning("Failed to set Telegram bot commands (non-fatal): %s", exc)


async def _graceful_stop_active_live_sessions() -> None:
    """Cancel any running live quiz asyncio tasks cleanly before shutdown."""
    sessions = list(ACTIVE_SESSIONS.values())
    for session in sessions:
        session.stopped = True
        session.paused = False
        session.resume_event.set()
        if session.runner_task and not session.runner_task.done():
            session.runner_task.cancel()
    if sessions:
        await asyncio.gather(
            *(s.runner_task for s in sessions if s.runner_task is not None),
            return_exceptions=True,
        )
    ACTIVE_SESSIONS.clear()


# =============================================================================
# UNIFIED ASYNC RUNTIME (PTB BOT + APSCHEDULER + FASTAPI UVICORN)
# =============================================================================

async def run_application() -> None:
    """Run Database, Telegram Bot, APScheduler, and FastAPI Uvicorn in one event loop."""
    _configure_logging()

    # 1. Validate critical secrets & environment configuration
    try:
        settings.validate()
    except ConfigurationError as exc:
        logger.critical("Configuration error: %s", exc)
        sys.exit(1)

    logger.info("Booting Telegram CBT Quiz Bot with config: %s", settings.safe_summary())

    application: Application[Any, Any, Any, Any, Any, Any] | None = None
    bot_initialized = False
    bot_started = False

    try:
        # 2. Connect & verify MongoDB Native Async before starting Telegram/HTTP listeners
        await db.connect()
        if not await db.health_check():
            raise RuntimeError("MongoDB health check failed immediately after connect().")

        # 3. Build & initialize PTB Application (non-blocking async — NEVER run_polling())
        application = build_telegram_application()
        await application.initialize()
        bot_initialized = True
        await _register_bot_commands(application)

        # 4. Bind APScheduler & inject Bot instance cleanly into web_app/server.py
        init_live_scheduler(application)
        set_bot_instance(application.bot)

        # 5. Start Bot & non-blocking async Updater polling with explicit poll & poll_answer delivery
        await application.start()
        bot_started = True
        if application.updater is None:
            raise RuntimeError("PTB Updater is unavailable; cannot start polling.")

        explicit_allowed_updates = sorted(set(Update.ALL_TYPES) | {"poll", "poll_answer"})
        await application.updater.start_polling(
            drop_pending_updates=True,
            allowed_updates=explicit_allowed_updates,
        )
        me = await application.bot.get_me()
        logger.info(
            "Telegram Bot '@%s' (id=%s) is online and polling (poll & poll_answer enabled).",
            me.username,
            me.id,
        )

        # 6. Serve FastAPI inside the SAME running asyncio event loop
        uvicorn_config = uvicorn.Config(
            app=fastapi_app,
            host=settings.HOST,
            port=settings.PORT,
            log_level=settings.LOG_LEVEL.lower(),
            access_log=False,
            lifespan="on",
            proxy_headers=True,
            forwarded_allow_ips="*",
        )
        uvicorn_server = uvicorn.Server(uvicorn_config)
        # Disable Uvicorn's own signal handlers so our unified shutdown orchestrates BOTH Bot & Server
        uvicorn_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def _trigger_shutdown(sig_name: str) -> None:
            logger.info("Received signal %s — initiating graceful shutdown...", sig_name)
            uvicorn_server.should_exit = True

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _trigger_shutdown, sig.name)
            except NotImplementedError:
                signal.signal(sig, lambda *_args, _s=sig.name: _trigger_shutdown(_s))

        logger.info(
            "FastAPI CBT Mini App & /health server listening on http://%s:%s",
            settings.HOST,
            settings.PORT,
        )
        await uvicorn_server.serve()

    finally:
        logger.info("Shutting down services cleanly...")
        set_bot_instance(None)
        await _graceful_stop_active_live_sessions()
        shutdown_live_scheduler()

        if application is not None:
            try:
                if application.updater and application.updater.running:
                    await application.updater.stop()
            except Exception as exc:
                logger.warning("Error stopping PTB updater: %s", exc)
            if bot_started:
                try:
                    await application.stop()
                except Exception as exc:
                    logger.warning("Error stopping PTB application: %s", exc)
            if bot_initialized:
                try:
                    await application.shutdown()
                except Exception as exc:
                    logger.warning("Error shutting down PTB application: %s", exc)

        await ai_engine.close()
        await db.close()
        logger.info("Graceful shutdown complete. Goodbye!")


if __name__ == "__main__":
    try:
        asyncio.run(run_application())
    except KeyboardInterrupt:
        pass
