"""
main.py
Unified single-event-loop async entrypoint for:
  1. PyMongo Native Async MongoDB connection & startup verification
  2. python-telegram-bot v22 Application (all handlers from quiz_creator, live_quiz + PollAnswerHandler, pdf_maker)
  3. Main Owner-only Limited Operator Access management (/addadmin, /removeadmin, /admins)
  4. APScheduler Live Quiz Scheduler (5-min & 1-min alerts + 3-2-1 countdown launches)
  5. FastAPI + Uvicorn server hosting /health, /app (CBT Mini App), and HMAC-protected /api/*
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
from telegram.constants import ChatType, ParseMode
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
from database import (
    add_operator,
    db,
    get_all_operators,
    is_authorized_operator,
    is_owner,
    remove_operator,
)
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
# MAIN OWNER-ONLY OPERATOR MANAGEMENT COMMANDS (/addadmin, /removeadmin, /admins)
# =============================================================================

async def _deny_if_not_main_owner(update: Update) -> bool:
    """
    Strictly enforce Main Owner-only access via `is_owner(user_id)`.
    Returns True if access was denied (caller should return immediately).
    """
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if user is None or msg is None:
        return True

    if is_owner(user.id):
        return False

    logger.warning(
        "Blocked Main-Owner-only command attempt by user_id=%s username=%s",
        user.id,
        user.username,
    )
    if chat and chat.type == ChatType.PRIVATE:
        await msg.reply_text("⛔ This command is restricted strictly to the Main Bot Owner.")
    return True


async def cmd_addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Main Owner-only command: /addadmin <user_id> [optional name]
    Also supports replying to any user's message with `/addadmin` to auto-capture
    their `user_id` and `full_name`.
    """
    if await _deny_if_not_main_owner(update):
        return

    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None:
        return

    target_id: int | None = None
    target_name = ""

    if context.args:
        raw_id = context.args[0].strip()
        if not raw_id.lstrip("-").isdigit():
            await msg.reply_text(
                "Usage:\n"
                "• <code>/addadmin &lt;telegram_user_id&gt; [Name]</code>\n"
                "• Or reply to a user's message with <code>/addadmin</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        target_id = int(raw_id)
        if len(context.args) > 1:
            target_name = " ".join(context.args[1:]).strip()
    elif msg.reply_to_message and msg.reply_to_message.from_user:
        replied = msg.reply_to_message.from_user
        if replied.is_bot:
            await msg.reply_text("❌ Cannot add a Telegram bot as an Operator.")
            return
        target_id = replied.id
        target_name = (replied.full_name or replied.first_name or "").strip()
    else:
        await msg.reply_text(
            "Usage:\n"
            "• <code>/addadmin &lt;telegram_user_id&gt; [Name]</code>\n"
            "• Or reply to any user's message with <code>/addadmin</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if target_id <= 0:
        await msg.reply_text("❌ Telegram User ID must be a positive integer.")
        return

    if is_owner(target_id):
        await msg.reply_text(
            f"👑 User <code>{target_id}</code> is already the <b>Main Bot Owner</b> with full privileges.",
            parse_mode=ParseMode.HTML,
        )
        return

    # Attempt to resolve display name via Telegram if only numeric ID was provided
    if not target_name:
        try:
            chat_info = await context.bot.get_chat(target_id)
            resolved_first = (getattr(chat_info, "first_name", "") or "").strip()
            resolved_last = (getattr(chat_info, "last_name", "") or "").strip()
            target_name = " ".join(p for p in (resolved_first, resolved_last) if p).strip()
            if not target_name and getattr(chat_info, "username", None):
                target_name = f"@{chat_info.username}"
        except TelegramError:
            target_name = ""

    display_name = target_name or f"Operator {target_id}"
    ok = await add_operator(user_id=target_id, added_by=user.id, name=display_name)
    if not ok:
        await msg.reply_text(
            f"❌ Failed to save Operator <code>{target_id}</code>. Please try again.",
            parse_mode=ParseMode.HTML,
        )
        return

    await msg.reply_text(
        "✅ <b>Operator Added Successfully!</b>\n\n"
        f"👤 <b>Name:</b> {html.escape(display_name)}\n"
        f"🆔 <b>User ID:</b> <code>{target_id}</code>\n"
        "🔑 <b>Role:</b> Limited Operator\n\n"
        "<i>Use /admins to view all Operators or /removeadmin &lt;user_id&gt; to revoke access anytime.</i>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_removeadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Main Owner-only command: /removeadmin <user_id>
    Also supports replying to a user's message with `/removeadmin`.
    STRICTLY refuses to remove the Main Bot Owner.
    """
    if await _deny_if_not_main_owner(update):
        return

    msg = update.effective_message
    if msg is None:
        return

    target_id: int | None = None
    target_label = ""

    if context.args:
        raw_id = context.args[0].strip()
        if not raw_id.lstrip("-").isdigit():
            await msg.reply_text(
                "Usage:\n"
                "• <code>/removeadmin &lt;telegram_user_id&gt;</code>\n"
                "• Or reply to a user's message with <code>/removeadmin</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        target_id = int(raw_id)
    elif msg.reply_to_message and msg.reply_to_message.from_user:
        replied = msg.reply_to_message.from_user
        target_id = replied.id
        target_label = (replied.full_name or replied.first_name or "").strip()
    else:
        await msg.reply_text(
            "Usage:\n"
            "• <code>/removeadmin &lt;telegram_user_id&gt;</code>\n"
            "• Or reply to a user's message with <code>/removeadmin</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if is_owner(target_id):
        await msg.reply_text(
            "⛔ <b>Action Refused:</b> You cannot remove the <b>Main Bot Owner</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    removed = await remove_operator(target_id)
    name_suffix = f" ({html.escape(target_label)})" if target_label else ""
    if removed:
        await msg.reply_text(
            f"🚫 <b>Operator Removed</b>\n\n"
            f"• <b>User ID:</b> <code>{target_id}</code>{name_suffix}\n"
            "• Operator access has been revoked immediately.",
            parse_mode=ParseMode.HTML,
        )
    else:
        await msg.reply_text(
            f"ℹ️ User <code>{target_id}</code>{name_suffix} is not in the authorized Operators list.",
            parse_mode=ParseMode.HTML,
        )


async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Main Owner-only command: /admins
    Displays Main Owner + formatted list of all authorized Operators (Name + ID)
    along with add/remove instructions.
    """
    if await _deny_if_not_main_owner(update):
        return

    msg = update.effective_message
    if msg is None:
        return

    operators = await get_all_operators()
    lines: list[str] = [
        "👑 <b>Bot Access Directory</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"👑 <b>Main Owner:</b> <code>{settings.OWNER_ID}</code> <i>(Full Control)</i>",
        "",
        f"🛠 <b>Authorized Operators ({len(operators)}):</b>",
    ]

    if not operators:
        lines.append("<i>• No Operators added yet.</i>")
    else:
        for idx, op in enumerate(operators, start=1):
            uid = op.get("user_id", "")
            op_name = str(op.get("name") or "").strip() or f"Operator {uid}"
            lines.append(f"{idx}. <b>{html.escape(op_name)}</b> — <code>{uid}</code>")

    lines.extend(
        [
            "",
            "━━━━━━━━━━━━━━━━━━━━",
            "<b>Management Commands (Main Owner Only):</b>",
            "• Add: <code>/addadmin &lt;user_id&gt;</code> (or reply to message)",
            "• Remove: <code>/removeadmin &lt;user_id&gt;</code> (or reply to message)",
        ]
    )

    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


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
        (Global Brand/PDF Preset Studio & /models strictly restricted to Main Owner)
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

    # 2. Check Main Owner vs Operator / Authorized access for dashboard
    main_owner = is_owner(user.id)
    operator_access = main_owner or await is_authorized_operator(user.id)
    legacy_auth = operator_access or await db.is_user_authorized(user.id)

    if not legacy_auth:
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

    role_badge = "👑 MAIN OWNER" if main_owner else "🛠 AUTHORIZED OPERATOR"
    rows = [
        [InlineKeyboardButton("➕ Create New Quiz (/newquiz)", callback_data="menu:newquiz")],
    ]
    # Global Brand / PDF Preset overwrite studio is strictly Main Owner-only
    if main_owner:
        rows.append([InlineKeyboardButton("🎨 PDF Branding Studio (Owner)", callback_data="pdfm:open:none")])

    home_url = _build_webapp_url()
    if home_url:
        rows.append([InlineKeyboardButton("📱 Open CBT Mini App", web_app=WebAppInfo(url=home_url))])

    owner_cmds = (
        "\n\n<b>👑 Main Owner Controls:</b>\n"
        "• /addadmin &lt;id&gt; | /removeadmin &lt;id&gt; | /admins — Manage Operators\n"
        "• /models — Live Gemini/Groq AI model switcher\n"
        "• /pdfstudio [ID] — Global Brand &amp; PDF Preset customizer\n"
        "• /adduser &lt;id&gt; | /removeuser &lt;id&gt; | /users\n"
        "• /protect [on|off] — Toggle anti-forwarding\n"
        "• /scheduled — View/cancel scheduled quizzes"
        if main_owner
        else ""
    )

    await msg.reply_text(
        f"🚀 <b>Telegram CBT Quiz Bot</b>  <code>[{role_badge}]</code>\n\n"
        "<b>Core Commands:</b>\n"
        "• /newquiz — Create quiz (Bulk Text, PDF, CSV/Excel, Photo, GDrive &gt;20MB, AI)\n"
        "• /myquizzes — Open saved quizzes &amp; launch dashboard\n"
        "• /startquiz &lt;ID&gt; — Launch 4-Mode Native Poll Live Quiz in Group or DM\n"
        "• /schedulelive &lt;ID&gt; &lt;YYYY-MM-DD&gt; &lt;HH:MM&gt; [mode] — Smart 5m/1m/3-2-1 scheduler\n"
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
        "5. <b>CBT Mini App:</b> Launch from quiz dashboard or group Retest button.\n"
        "6. <b>Main Owner Only:</b> /addadmin, /removeadmin, /admins, /models, and global PDF branding presets.",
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

    # 2. Main Owner-Only Operator Management (/addadmin, /removeadmin, /admins)
    application.add_handler(CommandHandler("addadmin", cmd_addadmin))
    application.add_handler(CommandHandler("removeadmin", cmd_removeadmin))
    application.add_handler(CommandHandler("admins", cmd_admins))

    # 3. Quiz Creator, Owner Admin (/adduser, /removeuser, /models), Hybrid Flow & Dashboard
    for handler in get_quiz_creator_handlers():
        application.add_handler(handler)

    # 4. Pro PDF/HTML Customizer Studio (/pdfstudio, /pdfpreset, pdfm:* callbacks)
    for handler in get_pdf_customizer_handlers():
        application.add_handler(handler)

    # 5. Live Quiz Engine (Native Quiz Polls + PollAnswerHandler, 4 Modes, 5s Status Bar, Auto-Pause, APScheduler)
    for handler in get_live_quiz_handlers():
        application.add_handler(handler)

    # 6. Global resilient error handler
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
        BotCommand("pdfstudio", "Main Owner: Customize global PDF & HTML preset"),
        BotCommand("models", "Main Owner: View & switch live Gemini/Groq models"),
        BotCommand("addadmin", "Main Owner: Add an authorized Operator"),
        BotCommand("removeadmin", "Main Owner: Remove an Operator"),
        BotCommand("admins", "Main Owner: View Owner & all Operators"),
        BotCommand("pause", "Pause active live quiz"),
        BotCommand("resume", "Resume paused live quiz"),
        BotCommand("stop", "Stop active live quiz"),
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
