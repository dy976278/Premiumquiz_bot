"""
handlers/quiz_creator.py
Production-ready Quiz Creation, Owner Administration, Live Model Switcher,
Hybrid Customization Flow (Button + Typed Text Priority), Post-Creation Dashboard,
Live Quiz Scheduler, and Custom PDF Branding Studio.
"""

from __future__ import annotations

import asyncio
import functools
import html
import logging
import re
import secrets
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from ai_engine import ai_engine, to_db_questions
from config import MAX_TELEGRAM_FILE_MB, settings
from database import DEFAULT_PDF_COLORS, db
from file_parser import (
    FileParseError,
    FileTooLargeError,
    ParseResult,
    is_gdrive_url,
    parse_gdrive_link,
    parse_local_file,
    parse_raw_text,
    validate_telegram_file_size,
)

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
LOGO_DIR = settings.BASE_DIR / "assets" / "logos"

# =============================================================================
# CONVERSATION STATES
# =============================================================================

(
    # Quiz Creator Flow
    STATE_CHOOSE_SOURCE,
    STATE_AWAIT_BULK_TEXT,
    STATE_AWAIT_FILE,
    STATE_AWAIT_GDRIVE,
    STATE_AWAIT_AI_TOPIC,
    STATE_AWAIT_AI_COUNT,
    STATE_AWAIT_AI_LANG,
    STATE_CUSTOM_QUIZ_ID,
    STATE_CUSTOM_TITLE,
    STATE_CUSTOM_SUBJECT,
    STATE_CUSTOM_TOPIC,
    STATE_CUSTOM_TIMER,
    STATE_CUSTOM_NEGATIVE,
    STATE_CUSTOM_SHUFFLE_Q,
    STATE_CUSTOM_SHUFFLE_OPT,
    # Scheduler Flow
    STATE_SCHED_CHAT,
    STATE_SCHED_DATETIME,
    # PDF Customizer Flow
    STATE_PDF_MENU,
    STATE_PDF_EDIT_VALUE,
) = range(19)

PRESET_SUBJECTS: tuple[str, ...] = (
    "General Studies",
    "History",
    "Zoology & Biology",
    "Polity",
    "Geography",
    "General Science",
    "Current Affairs",
    "Mathematics & Reasoning",
)

PRESET_TIMERS: tuple[int, ...] = (10, 15, 30, 45, 60)
PRESET_NEGATIVES: tuple[float, ...] = (0.0, 0.25, 0.33, 0.5)
HEX_RE = re.compile(r"^#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
QUIZ_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,31}$")

PDF_EDITABLE_FIELDS: dict[str, tuple[str, str]] = {
    "header": ("Header Banner Text", "text"),
    "title": ("Document Title Override", "text"),
    "watermark_text": ("Watermark Text", "text"),
    "footer": ("Footer Text", "text"),
    "left_logo": ("Left Logo (Send Photo or Image URL, or type 'none')", "media"),
    "right_logo": ("Right Logo (Send Photo or Image URL, or type 'none')", "media"),
    "watermark_logo": ("Watermark Logo (Send Photo or Image URL, or type 'none')", "media"),
    "color_header_color": ("Header Hex Color (e.g. #1E3A8A)", "color"),
    "color_title_color": ("Title Hex Color (e.g. #0F172A)", "color"),
    "color_watermark_color": ("Watermark Hex Color (e.g. #CBD5E1)", "color"),
    "color_footer_color": ("Footer Hex Color (e.g. #475569)", "color"),
    "color_accent_color": ("Accent Hex Color (e.g. #2563EB)", "color"),
    "color_answer_color": ("Correct Answer Hex Color (e.g. #15803D)", "color"),
}

HandlerFunc = Callable[..., Awaitable[Any]]


# =============================================================================
# 1. STRICT PRIVACY DECORATORS (@authorized_only & @owner_only)
# =============================================================================

async def _is_authorized_user(user_id: int) -> bool:
    """Verify user against OWNER_ID or MongoDB authorized_users allowlist."""
    if int(user_id) == settings.OWNER_ID:
        return True
    checker = getattr(db, "is_authorized", db.is_user_authorized)
    return bool(await checker(int(user_id)))


def authorized_only(func: HandlerFunc) -> HandlerFunc:
    """
    Strict privacy guard for all quiz-creation & administrative actions.
    - Allows OWNER_ID and Owner-approved users in MongoDB.
    - Politely blocks unauthorized users in private DMs; silently ignores in groups.
    """

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> Any:
        user = update.effective_user
        chat = update.effective_chat
        if user is None:
            return ConversationHandler.END

        if await _is_authorized_user(user.id):
            return await func(update, context, *args, **kwargs)

        logger.warning("Blocked unauthorized access attempt by user_id=%s username=%s", user.id, user.username)
        if update.callback_query:
            try:
                await update.callback_query.answer("🔒 Private Bot: Access restricted to authorized users.", show_alert=True)
            except TelegramError:
                pass
        elif chat and chat.type == ChatType.PRIVATE and update.effective_message:
            await update.effective_message.reply_text(
                "🔒 <b>Access Restricted</b>\n\n"
                "This is a private Quiz Bot. Contact the Bot Owner with your Telegram ID to request approval:\n"
                f"<code>{user.id}</code>",
                parse_mode=ParseMode.HTML,
            )
        return ConversationHandler.END

    return wrapper


def owner_only(func: HandlerFunc) -> HandlerFunc:
    """Strict guard allowing ONLY settings.OWNER_ID."""

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> Any:
        user = update.effective_user
        chat = update.effective_chat
        if user is None:
            return ConversationHandler.END

        if int(user.id) == settings.OWNER_ID:
            return await func(update, context, *args, **kwargs)

        if update.callback_query:
            try:
                await update.callback_query.answer("⛔ Owner-only command.", show_alert=True)
            except TelegramError:
                pass
        elif chat and chat.type == ChatType.PRIVATE and update.effective_message:
            await update.effective_message.reply_text("⛔ This command is restricted to the Bot Owner.")
        return ConversationHandler.END

    return wrapper


# =============================================================================
# HELPER UTILITIES
# =============================================================================

def _h(value: Any) -> str:
    return html.escape(str(value or ""))


def _parse_yes_no_text(raw: str) -> bool | None:
    token = (raw or "").strip().lower()
    if token in {"yes", "y", "true", "1", "on", "enable", "enabled", "haan", "han", "हां", "हाँ"}:
        return True
    if token in {"no", "n", "false", "0", "off", "disable", "disabled", "nahi", "nahin", "नहीं"}:
        return False
    return None


def _parse_timer_text(raw: str) -> int | None:
    cleaned = (raw or "").strip().lower().replace("sec", "").replace("seconds", "").replace("s", "").strip()
    if not cleaned.isdigit():
        return None
    val = int(cleaned)
    return val if 5 <= val <= 600 else None


def _parse_negative_text(raw: str) -> float | None:
    cleaned = (raw or "").strip().lower().replace("-", "").strip()
    if cleaned in {"none", "no", "zero", "off"}:
        return 0.0
    if "/" in cleaned:
        parts = cleaned.split("/", 1)
        try:
            num = float(parts[0].strip())
            den = float(parts[1].strip())
            if den > 0 and 0.0 <= (num / den) <= 5.0:
                return round(num / den, 3)
        except ValueError:
            return None
    try:
        val = float(cleaned)
        return round(val, 3) if 0.0 <= val <= 5.0 else None
    except ValueError:
        return None


def _get_draft(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault("quiz_draft", {})


def _clear_draft(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("quiz_draft", None)
    context.user_data.pop("bulk_buffer", None)


async def _safe_edit_or_reply(
    update: Update,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str = ParseMode.HTML,
) -> None:
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    if update.effective_message:
        await update.effective_message.reply_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )


def _build_dashboard_content(
    quiz: dict[str, Any],
    bot_username: str,
    is_private_chat: bool,
    extra_note: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Construct the Post-Creation Dashboard text and action buttons."""
    qid = quiz["quiz_id"]
    neg_val = float(quiz.get("negative_marking", 0.0))
    neg_display = f"-{neg_val:g}" if neg_val > 0 else "None (0)"
    shuf_q = "Yes ✅" if quiz.get("shuffle_q") else "No ❌"
    shuf_opt = "Yes ✅" if quiz.get("shuffle_opt") else "No ❌"

    note_block = f"\n<i>{_h(extra_note)}</i>\n" if extra_note else ""
    summary_text = (
        f"✅ <b>Quiz Ready &amp; Saved!</b>\n"
        f"{note_block}\n"
        f"🆔 <b>Quiz ID:</b> <code>{_h(qid)}</code>\n"
        f"📝 <b>Title:</b> {_h(quiz.get('title', 'Untitled'))}\n"
        f"📚 <b>Subject:</b> {_h(quiz.get('subject', 'General'))}\n"
        f"🏷 <b>Topic:</b> {_h(quiz.get('topic', 'Mixed'))}\n"
        f"❓ <b>Questions:</b> {quiz.get('total_questions', len(quiz.get('questions', [])))}\n"
        f"⏱ <b>Timer:</b> {quiz.get('timer', 30)}s / question\n"
        f"➖ <b>Negative Marking:</b> {neg_display}\n"
        f"🔀 <b>Shuffle Q / Opt:</b> {shuf_q} / {shuf_opt}\n\n"
        f"<i>Choose an action below to launch, schedule, or export custom PDF notes:</i>"
    )

    clean_bot_user = bot_username.lstrip("@")
    group_launch_url = f"https://t.me/{clean_bot_user}?startgroup=launch_{qid}"

    # Telegram allows WebAppInfo inline buttons ONLY in private chats
    if settings.WEBAPP_URL and is_private_chat:
        sep = "&" if "?" in settings.WEBAPP_URL else "?"
        webapp_button = InlineKeyboardButton(
            text="📱 Launch in Bot Mini App",
            web_app=WebAppInfo(url=f"{settings.WEBAPP_URL}{sep}quiz_id={qid}"),
        )
    elif settings.WEBAPP_URL:
        webapp_button = InlineKeyboardButton(
            text="📱 Launch in Bot Mini App",
            url=f"https://t.me/{clean_bot_user}?start=cbt_{qid}",
        )
    else:
        webapp_button = InlineKeyboardButton(
            text="📱 Launch in Bot Mini App",
            callback_data=f"dash:webapp_missing:{qid}",
        )

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🚀 Launch Live in Group", url=group_launch_url)],
            [webapp_button],
            [InlineKeyboardButton("🗓 Schedule Live Quiz", callback_data=f"sched:open:{qid}")],
            [InlineKeyboardButton("🎨 Custom Explanation Notes PDF", callback_data=f"pdf:open:{qid}")],
            [InlineKeyboardButton("💾 Save Customize PDF Preset", callback_data=f"pdf:save_preset:{qid}")],
        ]
    )
    return summary_text, keyboard


async def send_post_creation_dashboard(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    quiz: dict[str, Any],
    *,
    extra_note: str = "",
    edit_existing: bool = False,
) -> None:
    """Render the Post-Creation Dashboard immediately after saving or opening a quiz."""
    bot_user = context.bot.username or (await context.bot.get_me()).username or ""
    chat = update.effective_chat
    is_private = bool(chat and chat.type == ChatType.PRIVATE)
    text, markup = _build_dashboard_content(quiz, bot_user, is_private, extra_note=extra_note)
    if edit_existing and update.callback_query:
        await _safe_edit_or_reply(update, text, reply_markup=markup)
    elif update.effective_message:
        await update.effective_message.reply_text(
            text=text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    elif chat:
        await context.bot.send_message(
            chat_id=chat.id,
            text=text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


# =============================================================================
# 2. OWNER-ONLY ADMIN COMMANDS (/adduser, /removeuser, /users, /models, /protect)
# =============================================================================

@owner_only
async def cmd_adduser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /adduser <user_id> (or reply to a user's message)."""
    msg = update.effective_message
    if msg is None:
        return

    target_id: int | None = None
    username: str | None = None
    full_name: str | None = None

    if context.args:
        raw_id = context.args[0].strip()
        if not raw_id.lstrip("-").isdigit():
            await msg.reply_text("Usage: <code>/adduser &lt;telegram_user_id&gt;</code>", parse_mode=ParseMode.HTML)
            return
        target_id = int(raw_id)
    elif msg.reply_to_message and msg.reply_to_message.from_user:
        replied = msg.reply_to_message.from_user
        target_id = replied.id
        username = replied.username
        full_name = replied.full_name
    else:
        await msg.reply_text(
            "Usage: <code>/adduser &lt;telegram_user_id&gt;</code> or reply to a user's message.",
            parse_mode=ParseMode.HTML,
        )
        return

    if target_id <= 0:
        await msg.reply_text("❌ Telegram User ID must be a positive integer.")
        return

    record = await db.authorize_user(
        user_id=target_id,
        added_by=settings.OWNER_ID,
        username=username,
        full_name=full_name,
    )
    await msg.reply_text(
        f"✅ <b>User Authorized</b>\n"
        f"• ID: <code>{record['user_id']}</code>\n"
        f"• Role: <code>{_h(record.get('role', 'approved'))}</code>",
        parse_mode=ParseMode.HTML,
    )


@owner_only
async def cmd_removeuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /removeuser <user_id>."""
    msg = update.effective_message
    if msg is None:
        return

    if not context.args or not context.args[0].strip().lstrip("-").isdigit():
        await msg.reply_text("Usage: <code>/removeuser &lt;telegram_user_id&gt;</code>", parse_mode=ParseMode.HTML)
        return

    target_id = int(context.args[0].strip())
    if target_id == settings.OWNER_ID:
        await msg.reply_text("⛔ Cannot revoke access for the Bot Owner.")
        return

    removed = await db.revoke_user(target_id)
    if removed:
        await msg.reply_text(f"🚫 Access revoked for user <code>{target_id}</code>.", parse_mode=ParseMode.HTML)
    else:
        await msg.reply_text(f"ℹ️ User <code>{target_id}</code> was not in the active allowlist.", parse_mode=ParseMode.HTML)


@owner_only
async def cmd_list_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /users — view all authorized users."""
    msg = update.effective_message
    if msg is None:
        return

    users = await db.list_authorized_users(include_revoked=False)
    if not users:
        await msg.reply_text("No authorized users found.")
        return

    lines = ["👥 <b>Authorized Users</b>\n"]
    for idx, u in enumerate(users, start=1):
        uname = f" (@{_h(u['username'])})" if u.get("username") else ""
        role = _h(u.get("role", "approved")).upper()
        lines.append(f"{idx}. <code>{u['user_id']}</code>{uname} — <b>{role}</b>")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


@owner_only
async def cmd_protect_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /protect [on|off] — toggle Telegram protect_content anti-forwarding."""
    msg = update.effective_message
    if msg is None:
        return

    current = await db.get_protect_content()
    if context.args:
        parsed = _parse_yes_no_text(context.args[0])
        if parsed is None:
            await msg.reply_text("Usage: <code>/protect on</code> or <code>/protect off</code>", parse_mode=ParseMode.HTML)
            return
        new_state = parsed
    else:
        new_state = not current

    updated = await db.set_protect_content(new_state, updated_by=settings.OWNER_ID)
    state_label = "ENABLED 🔒 (Forwarding & saving blocked)" if updated else "DISABLED 🔓 (Sharing allowed)"
    await msg.reply_text(f"🛡 <b>Protect Content:</b> {state_label}", parse_mode=ParseMode.HTML)


def _render_models_panel(info: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """Render live AI model status and dynamic switching keyboard for /models."""
    active_provider = info.get("active_provider", "auto")
    active_gemini = info.get("active_gemini_chain") or []
    active_groq = info.get("active_groq_chain") or []
    live_gemini = info.get("gemini_models") or []
    live_groq = info.get("groq_models") or []
    errors = info.get("errors") or []

    lines = [
        "🤖 <b>Live AI Model Control Center</b>\n",
        f"⚡ <b>Active Routing:</b> <code>{_h(active_provider.upper())}</code>",
        f"💎 <b>Gemini Chain:</b> <code>{_h(' -> '.join(active_gemini) or 'None')}</code>",
        f"🦙 <b>Groq Chain:</b> <code>{_h(' -> '.join(active_groq) or 'None')}</code>\n",
        "<i>Tap any live model below to promote it to PRIMARY in MongoDB (no restart needed):</i>",
    ]
    if errors:
        lines.append("\n⚠️ <i>" + _h(" | ".join(errors[:2])) + "</i>")

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"{'✅ ' if active_provider == 'auto' else ''}Auto (Gemini→Groq)",
                callback_data="mdl:prov:auto",
            ),
            InlineKeyboardButton(
                f"{'✅ ' if active_provider == 'gemini' else ''}Gemini Only",
                callback_data="mdl:prov:gemini",
            ),
            InlineKeyboardButton(
                f"{'✅ ' if active_provider == 'groq' else ''}Groq Only",
                callback_data="mdl:prov:groq",
            ),
        ]
    ]

    # Top live Gemini models (capped cleanly so callback_data stays < 64 bytes)
    for idx, mid in enumerate(live_gemini[:8]):
        prefix = "⭐ " if active_gemini and active_gemini[0] == mid else "💎 "
        rows.append([InlineKeyboardButton(f"{prefix}{mid}", callback_data=f"mdl:setg:{idx}")])

    # Top live Groq models
    for idx, mid in enumerate(live_groq[:5]):
        prefix = "⭐ " if active_groq and active_groq[0] == mid else "🦙 "
        rows.append([InlineKeyboardButton(f"{prefix}{mid}", callback_data=f"mdl:setr:{idx}")])

    rows.append(
        [
            InlineKeyboardButton("🔄 Refresh Live List", callback_data="mdl:refresh"),
            InlineKeyboardButton("♻️ Reset to Env Defaults", callback_data="mdl:reset"),
        ]
    )

    return "\n".join(lines), InlineKeyboardMarkup(rows)


@owner_only
async def cmd_models(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /models — inspect live Gemini/Groq models & switch dynamically in MongoDB."""
    msg = update.effective_message
    if msg is None:
        return

    status = await msg.reply_text("⏳ Fetching live active AI models from Gemini & Groq...")
    info = await ai_engine.list_available_models(include_groq=True)
    context.bot_data["live_models_cache"] = {
        "gemini": info.get("gemini_models", []),
        "groq": info.get("groq_models", []),
    }
    text, markup = _render_models_panel(info)
    await status.edit_text(text=text, reply_markup=markup, parse_mode=ParseMode.HTML)


@owner_only
async def cb_models_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle dynamic model switching callbacks from /models."""
    query = update.callback_query
    if query is None or not query.data:
        return
    await query.answer()

    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    cache = context.bot_data.get("live_models_cache") or {}

    if action == "prov" and len(parts) == 3:
        provider = parts[2]
        await db.set_ai_model_overrides(updated_by=settings.OWNER_ID, active_ai_provider=provider)
    elif action == "setg" and len(parts) == 3 and parts[2].isdigit():
        live_g = cache.get("gemini") or []
        idx = int(parts[2])
        if 0 <= idx < len(live_g):
            chosen = live_g[idx]
            current = await db.get_effective_ai_models()
            new_chain = [chosen] + [m for m in current["gemini_models"] if m != chosen]
            await db.set_ai_model_overrides(updated_by=settings.OWNER_ID, gemini_models=new_chain[:5])
    elif action == "setr" and len(parts) == 3 and parts[2].isdigit():
        live_r = cache.get("groq") or []
        idx = int(parts[2])
        if 0 <= idx < len(live_r):
            chosen = live_r[idx]
            current = await db.get_effective_ai_models()
            new_chain = [chosen] + [m for m in current["groq_models"] if m != chosen]
            await db.set_ai_model_overrides(updated_by=settings.OWNER_ID, groq_models=new_chain[:5])
    elif action == "reset":
        await db.set_ai_model_overrides(
            updated_by=settings.OWNER_ID,
            gemini_models=[],
            groq_models=[],
            active_ai_provider="auto",
        )

    info = await ai_engine.list_available_models(include_groq=True)
    context.bot_data["live_models_cache"] = {
        "gemini": info.get("gemini_models", []),
        "groq": info.get("groq_models", []),
    }
    text, markup = _render_models_panel(info)
    await _safe_edit_or_reply(update, text, reply_markup=markup)


# =============================================================================
# 3. QUIZ LISTING & DASHBOARD RE-OPEN (/myquizzes)
# =============================================================================

@authorized_only
async def cmd_myquizzes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List recent saved quizzes with one-tap Dashboard openers."""
    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None:
        return

    creator_filter = None if db.is_owner(user.id) else user.id
    quizzes = await db.list_quizzes(creator_id=creator_filter, limit=15)
    if not quizzes:
        await msg.reply_text("📭 No quizzes saved yet. Use /newquiz to create your first quiz!")
        return

    rows: list[list[InlineKeyboardButton]] = []
    for q in quizzes:
        label = f"{q['quiz_id']} • {q['title'][:28]} ({q.get('total_questions', 0)} Qs)"
        rows.append([InlineKeyboardButton(label, callback_data=f"dash:open:{q['quiz_id']}")])

    await msg.reply_text(
        "📚 <b>Saved Quizzes</b>\n<i>Tap any quiz to open its Launch, Schedule &amp; PDF Dashboard:</i>",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode=ParseMode.HTML,
    )


@authorized_only
async def cb_dashboard_misc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open saved quiz dashboard or handle missing WEBAPP_URL alert."""
    query = update.callback_query
    if query is None or not query.data:
        return

    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    qid = parts[2] if len(parts) > 2 else ""

    if action == "webapp_missing":
        await query.answer(
            "Set WEBAPP_URL (HTTPS) in environment variables to enable the CBT Mini App button.",
            show_alert=True,
        )
        return

    await query.answer()
    if action == "open" and qid:
        quiz = await db.get_quiz(qid)
        if not quiz:
            await _safe_edit_or_reply(update, f"❌ Quiz <code>{_h(qid)}</code> not found.")
            return
        await send_post_creation_dashboard(update, context, quiz, edit_existing=True)


# =============================================================================
# 4. HYBRID QUIZ CREATION CONVERSATION (BUTTON + TYPED TEXT PRIORITY)
# =============================================================================

@authorized_only
async def start_new_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point: /newquiz or /create."""
    if update.callback_query:
        await update.callback_query.answer()

    _clear_draft(context)
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📝 Bulk Copy-Paste Text (100+ Qs)", callback_data="src:text"),
            ],
            [
                InlineKeyboardButton("📄 PDF / CSV / Excel / Photo (≤20MB)", callback_data="src:file"),
            ],
            [
                InlineKeyboardButton("☁️ Google Drive Link (>20MB)", callback_data="src:gdrive"),
            ],
            [
                InlineKeyboardButton("✨ AI Topic Generator", callback_data="src:ai"),
            ],
            [
                InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel"),
            ],
        ]
    )
    text = (
        "🛠 <b>Create New Quiz</b>\n\n"
        "Select a source below, <b>OR</b> directly paste text / upload a file / send a Google Drive link right now:\n\n"
        f"• Direct Telegram file limit: <b>{MAX_TELEGRAM_FILE_MB} MB</b>\n"
        "• Larger PDFs/Books: Use a public <b>Google Drive link</b>\n"
        "• Supports Hindi, English &amp; Bilingual exam patterns (Statement, Assertion-Reason, Match-the-Following)"
    )
    await _safe_edit_or_reply(update, text, reply_markup=keyboard)
    return STATE_CHOOSE_SOURCE


@authorized_only
async def cancel_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Universal /cancel or Cancel button handler."""
    if update.callback_query:
        await update.callback_query.answer("Cancelled")
    _clear_draft(context)
    context.user_data.pop("pdf_ctx", None)
    context.user_data.pop("sched_ctx", None)
    await _safe_edit_or_reply(update, "❌ Operation cancelled.")
    return ConversationHandler.END


@authorized_only
async def cb_choose_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query is None or not query.data:
        return ConversationHandler.END
    await query.answer()

    src = query.data.split(":", 1)[1]
    cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")]])

    if src == "text":
        context.user_data["bulk_buffer"] = []
        await _safe_edit_or_reply(
            update,
            "📝 <b>Bulk Copy-Paste Text Mode</b>\n\n"
            "Paste your questions now (supports 100+ questions across 1 or multiple messages).\n"
            "After pasting, tap <b>✅ Parse All Pasted Text</b> (or send /done).",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("✅ Parse All Pasted Text", callback_data="bulk:parse")],
                    [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
                ]
            ),
        )
        return STATE_AWAIT_BULK_TEXT

    if src == "file":
        await _safe_edit_or_reply(
            update,
            f"📄 <b>Upload File or Photo (Max {MAX_TELEGRAM_FILE_MB} MB)</b>\n\n"
            "Send any of the following:\n"
            "• <b>PDF</b> (Normal, 2-Column Book, or Scanned PDF)\n"
            "• <b>CSV / Excel (.xlsx)</b>\n"
            "• <b>Photo / Screenshot</b> of exam questions\n"
            "• <b>.txt</b> file\n\n"
            f"<i>For files larger than {MAX_TELEGRAM_FILE_MB} MB, send a Google Drive link instead.</i>",
            reply_markup=cancel_kb,
        )
        return STATE_AWAIT_FILE

    if src == "gdrive":
        await _safe_edit_or_reply(
            update,
            "☁️ <b>Google Drive Link Mode (>20 MB Supported)</b>\n\n"
            "Send a public Google Drive link (set sharing to <i>Anyone with the link → Viewer</i>).\n"
            "Supports large PDFs, scanned books, CSV, Excel, or images.",
            reply_markup=cancel_kb,
        )
        return STATE_AWAIT_GDRIVE

    if src == "ai":
        await _safe_edit_or_reply(
            update,
            "✨ <b>AI Exam Question Generator</b>\n\n"
            "Type the <b>Topic / Syllabus / Exam Pattern</b> you want questions on.\n"
            "<i>Example: Indian National Movement (1885-1947) for BPSC TRE 4 / UPSC Prelims</i>",
            reply_markup=cancel_kb,
        )
        return STATE_AWAIT_AI_TOPIC

    return STATE_CHOOSE_SOURCE


# --- Direct shortcut handlers when user immediately uploads/pastes in STATE_CHOOSE_SOURCE ---

@authorized_only
async def receive_direct_text_in_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.effective_message
    if msg is None or not msg.text:
        return STATE_CHOOSE_SOURCE
    text = msg.text.strip()
    if is_gdrive_url(text):
        return await handle_gdrive_input(update, context)
    context.user_data["bulk_buffer"] = [text]
    return await _process_bulk_text_buffer(update, context)


@authorized_only
async def receive_bulk_text_chunk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.effective_message
    if msg is None or not msg.text:
        return STATE_AWAIT_BULK_TEXT

    text = msg.text.strip()
    if is_gdrive_url(text) and not context.user_data.get("bulk_buffer"):
        return await handle_gdrive_input(update, context)

    buf: list[str] = context.user_data.setdefault("bulk_buffer", [])
    buf.append(text)
    total_chars = sum(len(x) for x in buf)

    await msg.reply_text(
        f"📥 Buffered chunk <b>#{len(buf)}</b> ({total_chars:,} chars total).\n"
        "Send more chunks if your text was split, or tap below to extract all questions:",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ Parse All Pasted Text", callback_data="bulk:parse")],
                [InlineKeyboardButton("🗑 Clear Buffer", callback_data="bulk:clear")],
                [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
            ]
        ),
        parse_mode=ParseMode.HTML,
    )
    return STATE_AWAIT_BULK_TEXT


@authorized_only
async def cb_bulk_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query is None or not query.data:
        return STATE_AWAIT_BULK_TEXT
    await query.answer()

    action = query.data.split(":", 1)[1]
    if action == "clear":
        context.user_data["bulk_buffer"] = []
        await _safe_edit_or_reply(update, "🗑 Buffer cleared. Paste your questions again or /cancel.")
        return STATE_AWAIT_BULK_TEXT

    if action == "parse":
        return await _process_bulk_text_buffer(update, context)

    return STATE_AWAIT_BULK_TEXT


@authorized_only
async def cmd_done_bulk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _process_bulk_text_buffer(update, context)


async def _process_bulk_text_buffer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    buf: list[str] = context.user_data.get("bulk_buffer") or []
    combined = "\n\n".join(buf).strip()
    if not combined:
        await _safe_edit_or_reply(update, "⚠️ No text received yet. Please paste your questions first.")
        return STATE_AWAIT_BULK_TEXT

    chat = update.effective_chat
    if chat is None:
        return ConversationHandler.END

    status_msg = await context.bot.send_message(
        chat_id=chat.id,
        text="⏳ Parsing bulk questions... Please wait.",
    )

    async def _progress(note: str) -> None:
        try:
            await status_msg.edit_text(f"⏳ {_h(note)}", parse_mode=ParseMode.HTML)
        except TelegramError:
            pass

    try:
        result: ParseResult = await parse_raw_text(
            combined,
            use_ai="auto",
            generate_missing_exp=True,
            progress_cb=_progress,
        )
    except Exception as exc:
        logger.exception("Bulk text parsing failed")
        await status_msg.edit_text(f"❌ Parsing failed: {_h(exc)}\n\nPlease re-paste cleanly or /cancel.", parse_mode=ParseMode.HTML)
        return STATE_AWAIT_BULK_TEXT

    context.user_data.pop("bulk_buffer", None)
    return await _store_parsed_and_start_customization(
        update,
        context,
        status_msg,
        questions=result.questions,
        suggested_title="Bulk Text Mock Test",
        suggested_topic="Mixed",
        source_summary=f"{len(result.questions)} Qs extracted ({result.source_type}, {result.ai_provider_used})",
    )


@authorized_only
async def handle_file_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle direct Telegram Document or Photo upload (<=20 MB)."""
    msg = update.effective_message
    if msg is None:
        return STATE_AWAIT_FILE

    tg_file_id: str | None = None
    file_size: int | None = None
    orig_name = "upload.bin"

    if msg.document:
        tg_file_id = msg.document.file_id
        file_size = msg.document.file_size
        orig_name = msg.document.file_name or "document.pdf"
    elif msg.photo:
        largest = msg.photo[-1]
        tg_file_id = largest.file_id
        file_size = largest.file_size
        orig_name = f"photo_{secrets.token_hex(3)}.jpg"
    else:
        await msg.reply_text("⚠️ Please send a PDF, CSV, Excel, TXT, or Photo/Screenshot.")
        return STATE_AWAIT_FILE

    try:
        validate_telegram_file_size(file_size)
    except FileTooLargeError as exc:
        await msg.reply_text(
            f"⚠️ <b>File Too Large</b>\n\n{_h(exc)}\n\nSend the Google Drive link right here to proceed:",
            parse_mode=ParseMode.HTML,
        )
        return STATE_AWAIT_GDRIVE

    status_msg = await msg.reply_text(f"⬇️ Downloading <b>{_h(orig_name)}</b>...", parse_mode=ParseMode.HTML)

    settings.TMP_DIR.mkdir(parents=True, exist_ok=True)
    safe_ext = Path(orig_name).suffix.lower() or ".bin"
    local_path = settings.TMP_DIR / f"tg_{secrets.token_hex(6)}{safe_ext}"

    async def _progress(note: str) -> None:
        try:
            await status_msg.edit_text(f"⏳ {_h(note)}", parse_mode=ParseMode.HTML)
        except TelegramError:
            pass

    try:
        tg_file = await context.bot.get_file(tg_file_id)
        await tg_file.download_to_drive(custom_path=str(local_path))

        result = await parse_local_file(
            local_path,
            generate_missing_exp=True,
            delete_after=True,
            progress_cb=_progress,
        )
    except Exception as exc:
        local_path.unlink(missing_ok=True)
        logger.exception("Telegram file parsing failed")
        await status_msg.edit_text(f"❌ Could not parse file: {_h(exc)}\n\nSend another file or /cancel.", parse_mode=ParseMode.HTML)
        return STATE_AWAIT_FILE

    clean_stem = re.sub(r"[_\-]+", " ", Path(orig_name).stem).strip().title() or "Uploaded Quiz"
    ocr_note = f", OCR pages: {result.ocr_pages_count}" if result.ocr_pages_count else ""
    return await _store_parsed_and_start_customization(
        update,
        context,
        status_msg,
        questions=result.questions,
        suggested_title=clean_stem[:100],
        suggested_topic=clean_stem[:80],
        source_summary=f"{len(result.questions)} Qs extracted ({result.source_type}{ocr_note})",
    )


@authorized_only
async def handle_gdrive_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle Google Drive link download & batched extraction (>20 MB files supported)."""
    msg = update.effective_message
    if msg is None or not msg.text:
        return STATE_AWAIT_GDRIVE

    url = msg.text.strip()
    if not is_gdrive_url(url):
        await msg.reply_text(
            "⚠️ That does not look like a valid Google Drive link.\n"
            "Send a link like <code>https://drive.google.com/file/d/.../view</code> or /cancel.",
            parse_mode=ParseMode.HTML,
        )
        return STATE_AWAIT_GDRIVE

    status_msg = await msg.reply_text("☁️ Connecting to Google Drive...", parse_mode=ParseMode.HTML)

    async def _progress(note: str) -> None:
        try:
            await status_msg.edit_text(f"⏳ {_h(note)}", parse_mode=ParseMode.HTML)
        except TelegramError:
            pass

    try:
        result = await parse_gdrive_link(
            url,
            generate_missing_exp=True,
            progress_cb=_progress,
        )
    except Exception as exc:
        logger.exception("Google Drive file parsing failed")
        await status_msg.edit_text(f"❌ Google Drive parsing failed: {_h(exc)}\n\nSend another link or /cancel.", parse_mode=ParseMode.HTML)
        return STATE_AWAIT_GDRIVE

    ocr_note = f", OCR pages: {result.ocr_pages_count}" if result.ocr_pages_count else ""
    return await _store_parsed_and_start_customization(
        update,
        context,
        status_msg,
        questions=result.questions,
        suggested_title="Google Drive Mock Test",
        suggested_topic="Mixed",
        source_summary=f"{len(result.questions)} Qs extracted from GDrive ({result.pages_processed} pages{ocr_note})",
    )


# --- AI Topic Generator sub-flow ---

@authorized_only
async def handle_ai_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.effective_message
    if msg is None or not msg.text:
        return STATE_AWAIT_AI_TOPIC

    draft = _get_draft(context)
    draft["ai_topic"] = msg.text.strip()

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("10 Qs", callback_data="aicnt:10"),
                InlineKeyboardButton("20 Qs", callback_data="aicnt:20"),
                InlineKeyboardButton("30 Qs", callback_data="aicnt:30"),
            ],
            [
                InlineKeyboardButton("50 Qs", callback_data="aicnt:50"),
                InlineKeyboardButton("100 Qs", callback_data="aicnt:100"),
            ],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await msg.reply_text(
        f"✨ Topic: <b>{_h(draft['ai_topic'])}</b>\n\n"
        "How many questions should AI generate?\n"
        "<i>Tap a button OR type any custom number (5–150):</i>",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )
    return STATE_AWAIT_AI_COUNT


@authorized_only
async def handle_ai_count(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    count: int | None = None

    if update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        val = update.callback_query.data.split(":", 1)[1]
        if val.isdigit():
            count = int(val)
    elif update.effective_message and update.effective_message.text:
        raw = update.effective_message.text.strip()
        if raw.isdigit():
            count = int(raw)

    if count is None or not (1 <= count <= 150):
        await _safe_edit_or_reply(update, "⚠️ Please tap a button or type a number between <b>1 and 150</b>.")
        return STATE_AWAIT_AI_COUNT

    draft["ai_count"] = count
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🌐 Bilingual (Hindi + English)", callback_data="ailang:Bilingual (Hindi & English)")],
            [
                InlineKeyboardButton("🇮🇳 Hindi Only", callback_data="ailang:Hindi (Devanagari)"),
                InlineKeyboardButton("🇬🇧 English Only", callback_data="ailang:English"),
            ],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"📊 Count set to <b>{count} questions</b>.\n\n"
        "Select Language (or type a custom language/exam style instruction):",
        reply_markup=keyboard,
    )
    return STATE_AWAIT_AI_LANG


@authorized_only
async def handle_ai_language_and_generate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        language = update.callback_query.data.split(":", 1)[1]
    elif update.effective_message and update.effective_message.text:
        language = update.effective_message.text.strip()
    else:
        return STATE_AWAIT_AI_LANG

    topic = draft.get("ai_topic", "General Studies")
    count = int(draft.get("ai_count", 20))
    chat = update.effective_chat
    if chat is None:
        return ConversationHandler.END

    status_msg = await context.bot.send_message(
        chat_id=chat.id,
        text=f"✨ Generating <b>{count}</b> exam-pattern MCQs on <i>{_h(topic)}</i>...",
        parse_mode=ParseMode.HTML,
    )

    async def _progress(note: str) -> None:
        try:
            await status_msg.edit_text(f"✨ {_h(note)}", parse_mode=ParseMode.HTML)
        except TelegramError:
            pass

    try:
        questions = await ai_engine.generate_questions_from_topic(
            topic=topic,
            count=count,
            language=language,
            progress_cb=_progress,
        )
    except Exception as exc:
        logger.exception("AI topic generation failed")
        await status_msg.edit_text(f"❌ AI generation failed: {_h(exc)}\n\nPlease try again with /newquiz.", parse_mode=ParseMode.HTML)
        _clear_draft(context)
        return ConversationHandler.END

    if not questions:
        await status_msg.edit_text("❌ AI returned zero valid questions. Please retry with /newquiz.")
        _clear_draft(context)
        return ConversationHandler.END

    return await _store_parsed_and_start_customization(
        update,
        context,
        status_msg,
        questions=questions,
        suggested_title=topic[:90],
        suggested_topic=topic[:80],
        source_summary=f"{len(questions)} AI Qs generated via {ai_engine.last_provider_used}",
    )


# =============================================================================
# 5. HYBRID CUSTOMIZATION STEPS (BUTTON + TYPED TEXT PRIORITY)
# =============================================================================

async def _store_parsed_and_start_customization(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status_msg: Any,
    *,
    questions: list[dict[str, Any]],
    suggested_title: str,
    suggested_topic: str,
    source_summary: str,
) -> int:
    draft = _get_draft(context)
    draft["questions"] = questions
    draft["suggested_quiz_id"] = f"QZ-{secrets.token_hex(3).upper()}"
    draft["suggested_title"] = suggested_title
    draft["suggested_topic"] = suggested_topic
    draft["source_summary"] = source_summary

    try:
        await status_msg.edit_text(f"✅ <b>{_h(source_summary)}</b>", parse_mode=ParseMode.HTML)
    except TelegramError:
        pass

    return await _prompt_quiz_id(update, context)


async def _prompt_quiz_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    auto_id = draft.get("suggested_quiz_id") or f"QZ-{secrets.token_hex(3).upper()}"
    draft["suggested_quiz_id"] = auto_id

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"⚡ Auto ID ({auto_id})", callback_data=f"qid:{auto_id}")],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    chat = update.effective_chat
    if chat:
        await context.bot.send_message(
            chat_id=chat.id,
            text=(
                "1️⃣ <b>Step 1/8 — Quiz ID</b>\n\n"
                f"Tap button for Auto ID (<code>{_h(auto_id)}</code>) <b>OR type a custom Quiz ID</b> "
                "(e.g., <code>BPSC-HIST-01</code>).\n"
                "<i>⚡ Typed text always takes priority over buttons.</i>"
            ),
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )
    return STATE_CUSTOM_QUIZ_ID


@authorized_only
async def step_quiz_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)

    # PRIORITY RULE: Typed text ALWAYS overrides default/button
    if update.effective_message and update.effective_message.text:
        typed = update.effective_message.text.strip().upper()
        if not QUIZ_ID_RE.match(typed):
            await update.effective_message.reply_text(
                "⚠️ Custom Quiz ID must be 3–32 characters (letters, numbers, `-` or `_`). Try again or tap Auto ID."
            )
            return STATE_CUSTOM_QUIZ_ID
        existing = await db.get_quiz(typed)
        if existing:
            await update.effective_message.reply_text(
                f"⚠️ Quiz ID <code>{_h(typed)}</code> already exists! Type a different ID or tap Auto ID.",
                parse_mode=ParseMode.HTML,
            )
            return STATE_CUSTOM_QUIZ_ID
        draft["quiz_id"] = typed
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        draft["quiz_id"] = update.callback_query.data.split(":", 1)[1].upper()
    else:
        return STATE_CUSTOM_QUIZ_ID

    sug_title = draft.get("suggested_title") or "Mock Test Paper"
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"✅ Use: {sug_title[:36]}", callback_data="qtitle:__suggested__")],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"🆔 Quiz ID: <code>{_h(draft['quiz_id'])}</code>\n\n"
        "2️⃣ <b>Step 2/8 — Quiz Name (Title)</b>\n\n"
        f"Tap to use <b>{_h(sug_title)}</b> <b>OR type your custom Quiz Name</b>:",
        reply_markup=keyboard,
    )
    return STATE_CUSTOM_TITLE


@authorized_only
async def step_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.effective_message and update.effective_message.text:
        draft["title"] = update.effective_message.text.strip()[:180]
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        draft["title"] = (draft.get("suggested_title") or "Mock Test Paper")[:180]
    else:
        return STATE_CUSTOM_TITLE

    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(PRESET_SUBJECTS), 2):
        row = [
            InlineKeyboardButton(sub, callback_data=f"qsub:{sub}")
            for sub in PRESET_SUBJECTS[i : i + 2]
        ]
        rows.append(row)
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")])

    await _safe_edit_or_reply(
        update,
        f"📝 Title: <b>{_h(draft['title'])}</b>\n\n"
        "3️⃣ <b>Step 3/8 — Subject</b>\n\n"
        "Tap a preset Subject <b>OR type any custom Subject</b>:",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return STATE_CUSTOM_SUBJECT


@authorized_only
async def step_subject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.effective_message and update.effective_message.text:
        draft["subject"] = update.effective_message.text.strip()[:100]
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        draft["subject"] = update.callback_query.data.split(":", 1)[1][:100]
    else:
        return STATE_CUSTOM_SUBJECT

    sug_topic = draft.get("suggested_topic") or "Mixed"
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"✅ Use: {sug_topic[:36]}", callback_data="qtopic:__suggested__")],
            [InlineKeyboardButton("📂 Mixed / Full Syllabus", callback_data="qtopic:Mixed / Full Syllabus")],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"📚 Subject: <b>{_h(draft['subject'])}</b>\n\n"
        "4️⃣ <b>Step 4/8 — Topic</b>\n\n"
        "Tap a button <b>OR type any custom Topic</b>:",
        reply_markup=keyboard,
    )
    return STATE_CUSTOM_TOPIC


@authorized_only
async def step_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.effective_message and update.effective_message.text:
        draft["topic"] = update.effective_message.text.strip()[:120]
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        val = update.callback_query.data.split(":", 1)[1]
        draft["topic"] = (draft.get("suggested_topic") or "Mixed") if val == "__suggested__" else val
    else:
        return STATE_CUSTOM_TOPIC

    timer_row = [InlineKeyboardButton(f"{t}s", callback_data=f"qtimer:{t}") for t in PRESET_TIMERS]
    keyboard = InlineKeyboardMarkup(
        [
            timer_row,
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"🏷 Topic: <b>{_h(draft['topic'])}</b>\n\n"
        "5️⃣ <b>Step 5/8 — Timer per Question</b>\n\n"
        "Tap a preset (10s–60s) <b>OR type any custom timer in seconds</b> (e.g., <code>25</code>):",
        reply_markup=keyboard,
    )
    return STATE_CUSTOM_TIMER


@authorized_only
async def step_timer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.effective_message and update.effective_message.text:
        parsed_timer = _parse_timer_text(update.effective_message.text)
        if parsed_timer is None:
            await update.effective_message.reply_text(
                "⚠️ Invalid timer. Type a number between <b>5 and 600</b> seconds (e.g., <code>25</code>) or tap a button.",
                parse_mode=ParseMode.HTML,
            )
            return STATE_CUSTOM_TIMER
        draft["timer"] = parsed_timer
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        draft["timer"] = int(update.callback_query.data.split(":", 1)[1])
    else:
        return STATE_CUSTOM_TIMER

    neg_row = [
        InlineKeyboardButton(f"{n:g}" if n > 0 else "0 (None)", callback_data=f"qneg:{n}")
        for n in PRESET_NEGATIVES
    ]
    keyboard = InlineKeyboardMarkup(
        [
            neg_row,
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"⏱ Timer: <b>{draft['timer']} seconds</b>\n\n"
        "6️⃣ <b>Step 6/8 — Negative Marking</b>\n\n"
        "Tap a preset (0, 0.25, 0.33, 0.5) <b>OR type any custom value</b> (e.g., <code>0.2</code> or <code>1/3</code>):",
        reply_markup=keyboard,
    )
    return STATE_CUSTOM_NEGATIVE


@authorized_only
async def step_negative(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.effective_message and update.effective_message.text:
        parsed_neg = _parse_negative_text(update.effective_message.text)
        if parsed_neg is None:
            await update.effective_message.reply_text(
                "⚠️ Invalid negative marking. Type a number between <b>0 and 5</b> (e.g., <code>0.25</code> or <code>1/3</code>).",
                parse_mode=ParseMode.HTML,
            )
            return STATE_CUSTOM_NEGATIVE
        draft["negative_marking"] = parsed_neg
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        draft["negative_marking"] = float(update.callback_query.data.split(":", 1)[1])
    else:
        return STATE_CUSTOM_NEGATIVE

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Yes (Shuffle)", callback_data="qshufq:1"),
                InlineKeyboardButton("❌ No (Keep Order)", callback_data="qshufq:0"),
            ],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"➖ Negative Marking: <b>{draft['negative_marking']:g}</b>\n\n"
        "7️⃣ <b>Step 7/8 — Shuffle Questions?</b>\n\n"
        "Tap Yes / No <b>OR type Yes / No</b>:",
        reply_markup=keyboard,
    )
    return STATE_CUSTOM_SHUFFLE_Q


@authorized_only
async def step_shuffle_q(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.effective_message and update.effective_message.text:
        parsed_bool = _parse_yes_no_text(update.effective_message.text)
        if parsed_bool is None:
            await update.effective_message.reply_text("⚠️ Please reply <b>Yes</b> or <b>No</b> (or tap a button).", parse_mode=ParseMode.HTML)
            return STATE_CUSTOM_SHUFFLE_Q
        draft["shuffle_q"] = parsed_bool
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        draft["shuffle_q"] = update.callback_query.data.split(":", 1)[1] == "1"
    else:
        return STATE_CUSTOM_SHUFFLE_Q

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Yes (Shuffle Options)", callback_data="qshufo:1"),
                InlineKeyboardButton("❌ No (Keep Options)", callback_data="qshufo:0"),
            ],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"🔀 Shuffle Questions: <b>{'Yes' if draft['shuffle_q'] else 'No'}</b>\n\n"
        "8️⃣ <b>Step 8/8 — Shuffle Options (A/B/C/D)?</b>\n\n"
        "Tap Yes / No <b>OR type Yes / No</b>:",
        reply_markup=keyboard,
    )
    return STATE_CUSTOM_SHUFFLE_OPT


@authorized_only
async def step_shuffle_opt_and_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.effective_message and update.effective_message.text:
        parsed_bool = _parse_yes_no_text(update.effective_message.text)
        if parsed_bool is None:
            await update.effective_message.reply_text("⚠️ Please reply <b>Yes</b> or <b>No</b> (or tap a button).", parse_mode=ParseMode.HTML)
            return STATE_CUSTOM_SHUFFLE_OPT
        draft["shuffle_opt"] = parsed_bool
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        draft["shuffle_opt"] = update.callback_query.data.split(":", 1)[1] == "1"
    else:
        return STATE_CUSTOM_SHUFFLE_OPT

    user = update.effective_user
    if user is None:
        return ConversationHandler.END

    db_questions = to_db_questions(
        draft.get("questions") or [],
        subject=draft.get("subject", "General"),
        topic=draft.get("topic", "Mixed"),
    )
    try:
        saved_quiz = await db.create_quiz(
            quiz_id=draft.get("quiz_id"),
            title=draft.get("title", "Untitled Quiz"),
            subject=draft.get("subject", "General"),
            topic=draft.get("topic", "Mixed"),
            timer=int(draft.get("timer", 30)),
            negative_marking=float(draft.get("negative_marking", 0.0)),
            shuffle_q=bool(draft.get("shuffle_q", False)),
            shuffle_opt=bool(draft.get("shuffle_opt", False)),
            questions=db_questions,
            creator_id=user.id,
        )
    except Exception as exc:
        logger.exception("Failed saving quiz to MongoDB")
        await _safe_edit_or_reply(update, f"❌ Failed to save quiz: {_h(exc)}")
        _clear_draft(context)
        return ConversationHandler.END

    source_summary = draft.get("source_summary", "")
    _clear_draft(context)

    await send_post_creation_dashboard(
        update,
        context,
        saved_quiz,
        extra_note=source_summary,
        edit_existing=bool(update.callback_query),
    )
    return ConversationHandler.END


# =============================================================================
# 6. LIVE QUIZ SCHEDULER FLOW (DATE & TIME PICKER + CUSTOM TEXT)
# =============================================================================

async def _execute_scheduled_quiz_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """JobQueue callback executed at the scheduled IST datetime."""
    job = context.job
    if job is None or not isinstance(job.data, dict):
        return
    data = job.data
    quiz_id = data["quiz_id"]
    target_chat_id = int(data["target_chat_id"])
    host_user_id = int(data["host_user_id"])
    job_key = data["job_key"]

    scheduled_registry: dict[str, Any] = context.bot_data.setdefault("scheduled_quizzes", {})
    scheduled_registry.pop(job_key, None)

    try:
        from handlers.live_quiz import launch_live_quiz_session

        await launch_live_quiz_session(
            context=context,
            chat_id=target_chat_id,
            quiz_id=quiz_id,
            host_user_id=host_user_id,
        )
    except ImportError:
        # Clean fallback if invoked before live_quiz module is wired
        quiz = await db.get_quiz(quiz_id)
        title = quiz["title"] if quiz else quiz_id
        await context.bot.send_message(
            chat_id=target_chat_id,
            text=f"⏰ <b>Scheduled Quiz Ready:</b> {_h(title)} (<code>{_h(quiz_id)}</code>)\n"
            f"Run <code>/startquiz {_h(quiz_id)}</code> to begin!",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.exception("Scheduled quiz execution failed for %s in chat %s", quiz_id, target_chat_id)
        try:
            await context.bot.send_message(
                chat_id=host_user_id,
                text=f"⚠️ Scheduled quiz <code>{_h(quiz_id)}</code> failed to launch in chat <code>{target_chat_id}</code>: {_h(exc)}",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass


@authorized_only
async def sched_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query is None or not query.data:
        return ConversationHandler.END
    await query.answer()

    qid = query.data.split(":", 2)[2]
    quiz = await db.get_quiz(qid)
    if not quiz:
        await _safe_edit_or_reply(update, f"❌ Quiz <code>{_h(qid)}</code> not found.")
        return ConversationHandler.END

    context.user_data["sched_ctx"] = {"quiz_id": qid, "quiz_title": quiz["title"]}
    current_chat = update.effective_chat
    chat_id = current_chat.id if current_chat else 0

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📍 Schedule in THIS Chat", callback_data=f"schedchat:{chat_id}")],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"🗓 <b>Schedule Live Quiz:</b> {_h(quiz['title'])} (<code>{_h(qid)}</code>)\n\n"
        "Tap to schedule in <b>this chat</b> <b>OR type a target Group Chat ID</b> (e.g., <code>-1001234567890</code>).\n"
        "<i>(Make sure the bot is an Admin in the target group.)</i>",
        reply_markup=keyboard,
    )
    return STATE_SCHED_CHAT


@authorized_only
async def sched_set_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    sched_ctx = context.user_data.get("sched_ctx")
    if not sched_ctx:
        return ConversationHandler.END

    if update.effective_message and update.effective_message.text:
        raw = update.effective_message.text.strip()
        if not raw.lstrip("-").isdigit():
            await update.effective_message.reply_text("⚠️ Please enter a valid numeric Chat ID (e.g., <code>-1001234567890</code>).", parse_mode=ParseMode.HTML)
            return STATE_SCHED_CHAT
        sched_ctx["target_chat_id"] = int(raw)
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        sched_ctx["target_chat_id"] = int(update.callback_query.data.split(":", 1)[1])
    else:
        return STATE_SCHED_CHAT

    now_ist = datetime.now(IST)
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏱ In 15 mins", callback_data="scheddt:rel:15"),
                InlineKeyboardButton("⏱ In 1 hour", callback_data="scheddt:rel:60"),
            ],
            [
                InlineKeyboardButton("🌆 Today 8:00 PM IST", callback_data="scheddt:today:20:00"),
                InlineKeyboardButton("🌅 Tomorrow 9:00 AM IST", callback_data="scheddt:tomorrow:09:00"),
            ],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    await _safe_edit_or_reply(
        update,
        f"📍 Target Chat ID: <code>{sched_ctx['target_chat_id']}</code>\n"
        f"🕒 Current IST Time: <code>{now_ist.strftime('%Y-%m-%d %H:%M')}</code>\n\n"
        "Tap a quick time slot <b>OR type exact IST Date &amp; Time</b>:\n"
        "• <code>YYYY-MM-DD HH:MM</code> (e.g., <code>2026-12-10 20:30</code>)\n"
        "• <code>DD-MM-YYYY HH:MM</code> (e.g., <code>10-12-2026 20:30</code>)\n"
        "• <code>HH:MM</code> (today/next occurrence, 24h IST)",
        reply_markup=keyboard,
    )
    return STATE_SCHED_DATETIME


def _parse_ist_datetime(raw: str) -> datetime | None:
    text = raw.strip()
    now_ist = datetime.now(IST)
    for fmt in ("%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M", "%Y/%m/%d %H:%M", "%d/%m/%Y %H:%M"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=IST)
            return dt
        except ValueError:
            continue
    # Time-only HH:MM
    try:
        t = datetime.strptime(text, "%H:%M")
        candidate = now_ist.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if candidate <= now_ist:
            candidate += timedelta(days=1)
        return candidate
    except ValueError:
        return None


@authorized_only
async def sched_confirm_datetime(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    sched_ctx = context.user_data.get("sched_ctx")
    user = update.effective_user
    if not sched_ctx or user is None:
        return ConversationHandler.END

    now_ist = datetime.now(IST)
    run_at: datetime | None = None

    if update.effective_message and update.effective_message.text:
        run_at = _parse_ist_datetime(update.effective_message.text)
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        parts = update.callback_query.data.split(":")
        mode = parts[1]
        if mode == "rel":
            run_at = now_ist + timedelta(minutes=int(parts[2]))
        elif mode == "today":
            run_at = now_ist.replace(hour=int(parts[2]), minute=int(parts[3]), second=0, microsecond=0)
            if run_at <= now_ist:
                run_at += timedelta(days=1)
        elif mode == "tomorrow":
            run_at = (now_ist + timedelta(days=1)).replace(
                hour=int(parts[2]), minute=int(parts[3]), second=0, microsecond=0
            )

    if run_at is None or run_at <= now_ist + timedelta(seconds=10):
        await _safe_edit_or_reply(
            update,
            "⚠️ Please enter a valid future IST date/time (at least 1 minute from now), e.g. <code>2026-12-10 20:30</code>.",
        )
        return STATE_SCHED_DATETIME

    if context.job_queue is None:
        await _safe_edit_or_reply(update, "❌ Scheduler JobQueue is not enabled on this bot instance.")
        context.user_data.pop("sched_ctx", None)
        return ConversationHandler.END

    delay_sec = max(1.0, (run_at - now_ist).total_seconds())
    job_key = f"sched_{sched_ctx['quiz_id']}_{secrets.token_hex(3)}"
    job_payload = {
        "job_key": job_key,
        "quiz_id": sched_ctx["quiz_id"],
        "quiz_title": sched_ctx["quiz_title"],
        "target_chat_id": sched_ctx["target_chat_id"],
        "host_user_id": user.id,
        "run_at_ist": run_at.strftime("%Y-%m-%d %H:%M IST"),
    }

    context.job_queue.run_once(
        _execute_scheduled_quiz_job,
        when=delay_sec,
        data=job_payload,
        name=job_key,
    )
    context.bot_data.setdefault("scheduled_quizzes", {})[job_key] = job_payload
    context.user_data.pop("sched_ctx", None)

    await _safe_edit_or_reply(
        update,
        f"✅ <b>Live Quiz Scheduled!</b>\n\n"
        f"📝 <b>Quiz:</b> {_h(job_payload['quiz_title'])} (<code>{_h(job_payload['quiz_id'])}</code>)\n"
        f"📍 <b>Target Chat:</b> <code>{job_payload['target_chat_id']}</code>\n"
        f"🗓 <b>Scheduled For:</b> <code>{_h(job_payload['run_at_ist'])}</code>\n"
        f"🔑 <b>Job ID:</b> <code>{_h(job_key)}</code>",
    )
    return ConversationHandler.END


# =============================================================================
# 7. INSTANT CUSTOM EXPLANATION NOTES PDF STUDIO & PRESET SAVER
# =============================================================================

async def _build_initial_pdf_draft(quiz: dict[str, Any], user_id: int) -> dict[str, Any]:
    """Load Owner/user default PDF preset from MongoDB and merge quiz defaults."""
    preset = await db.get_default_pdf_preset(user_id)
    if preset is None and user_id != settings.OWNER_ID:
        preset = await db.get_default_pdf_preset(settings.OWNER_ID)

    colors = dict(DEFAULT_PDF_COLORS)
    if preset and isinstance(preset.get("colors"), dict):
        colors.update(preset["colors"])

    return {
        "quiz_id": quiz["quiz_id"],
        "preset_name": (preset or {}).get("name") or "Custom Brand Preset",
        "left_logo": (preset or {}).get("left_logo"),
        "right_logo": (preset or {}).get("right_logo"),
        "header": (preset or {}).get("header") or "PRACTICE QUIZ & EXPLANATIONS",
        "title": quiz.get("title") or (preset or {}).get("title") or "Mock Test Notes",
        "watermark_logo": (preset or {}).get("watermark_logo"),
        "watermark_text": (preset or {}).get("watermark_text") or "STUDY MATERIAL",
        "footer": (preset or {}).get("footer") or "Generated via Telegram CBT Quiz Bot",
        "colors": colors,
    }


def _render_pdf_studio_panel(pdf_ctx: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    colors = pdf_ctx.get("colors") or DEFAULT_PDF_COLORS
    text = (
        f"🎨 <b>Custom Explanation Notes PDF Studio</b>\n"
        f"🆔 Quiz: <code>{_h(pdf_ctx['quiz_id'])}</code>\n\n"
        f"• <b>Header:</b> {_h(pdf_ctx.get('header') or '—')} (<code>{_h(colors.get('header_color'))}</code>)\n"
        f"• <b>Title:</b> {_h(pdf_ctx.get('title') or '—')} (<code>{_h(colors.get('title_color'))}</code>)\n"
        f"• <b>Watermark Text:</b> {_h(pdf_ctx.get('watermark_text') or '—')} (<code>{_h(colors.get('watermark_color'))}</code>)\n"
        f"• <b>Footer:</b> {_h(pdf_ctx.get('footer') or '—')} (<code>{_h(colors.get('footer_color'))}</code>)\n"
        f"• <b>Logos:</b> Left={'✅' if pdf_ctx.get('left_logo') else '❌'} | "
        f"Right={'✅' if pdf_ctx.get('right_logo') else '❌'} | "
        f"Watermark={'✅' if pdf_ctx.get('watermark_logo') else '❌'}\n"
        f"• <b>Accent / Answer Colors:</b> <code>{_h(colors.get('accent_color'))}</code> / <code>{_h(colors.get('answer_color'))}</code>\n\n"
        "<i>Customize any element below, generate the PDF immediately, or save your branding preset to MongoDB:</i>"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✏️ Header", callback_data="pdfedit:header"),
                InlineKeyboardButton("✏️ Title", callback_data="pdfedit:title"),
            ],
            [
                InlineKeyboardButton("💧 Watermark Text", callback_data="pdfedit:watermark_text"),
                InlineKeyboardButton("✏️ Footer", callback_data="pdfedit:footer"),
            ],
            [
                InlineKeyboardButton("🖼 Left Logo", callback_data="pdfedit:left_logo"),
                InlineKeyboardButton("🖼 Right Logo", callback_data="pdfedit:right_logo"),
                InlineKeyboardButton("🖼 WM Logo", callback_data="pdfedit:watermark_logo"),
            ],
            [
                InlineKeyboardButton("🎨 Header Color", callback_data="pdfedit:color_header_color"),
                InlineKeyboardButton("🎨 Title Color", callback_data="pdfedit:color_title_color"),
            ],
            [
                InlineKeyboardButton("🎨 WM Color", callback_data="pdfedit:color_watermark_color"),
                InlineKeyboardButton("🎨 Footer Color", callback_data="pdfedit:color_footer_color"),
            ],
            [
                InlineKeyboardButton("🎨 Accent Color", callback_data="pdfedit:color_accent_color"),
                InlineKeyboardButton("🎨 Answer Color", callback_data="pdfedit:color_answer_color"),
            ],
            [
                InlineKeyboardButton("📄 Generate & Send PDF Now", callback_data="pdfact:generate"),
            ],
            [
                InlineKeyboardButton("💾 Save as Default PDF Preset", callback_data="pdfact:save_preset"),
            ],
            [
                InlineKeyboardButton("⬅️ Back to Quiz Dashboard", callback_data="pdfact:back"),
            ],
        ]
    )
    return text, keyboard


@authorized_only
async def pdf_studio_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point from Dashboard: 🎨 Custom Explanation Notes PDF or 💾 Save Customize PDF Preset."""
    query = update.callback_query
    user = update.effective_user
    if query is None or not query.data or user is None:
        return ConversationHandler.END

    parts = query.data.split(":", 2)
    action = parts[1]
    qid = parts[2]
    quiz = await db.get_quiz(qid)
    if not quiz:
        await query.answer("Quiz not found.", show_alert=True)
        return ConversationHandler.END

    pdf_ctx = await _build_initial_pdf_draft(quiz, user.id)
    context.user_data["pdf_ctx"] = pdf_ctx

    if action == "save_preset":
        await query.answer("Saving PDF preset...")
        saved = await db.save_pdf_preset(
            owner_id=user.id,
            name=pdf_ctx.get("preset_name") or "Default Custom Theme",
            left_logo=pdf_ctx.get("left_logo"),
            right_logo=pdf_ctx.get("right_logo"),
            header=pdf_ctx.get("header", ""),
            title=pdf_ctx.get("title", ""),
            watermark_logo=pdf_ctx.get("watermark_logo"),
            watermark_text=pdf_ctx.get("watermark_text", ""),
            footer=pdf_ctx.get("footer", ""),
            colors=pdf_ctx.get("colors"),
            is_default=True,
        )
        text, markup = _render_pdf_studio_panel(pdf_ctx)
        await _safe_edit_or_reply(
            update,
            f"💾 <b>Saved Default PDF Preset:</b> <code>{_h(saved.get('preset_id'))}</code>\n"
            "<i>You can further customize any branding field below and tap Save again:</i>\n\n" + text,
            reply_markup=markup,
        )
        return STATE_PDF_MENU

    await query.answer()
    text, markup = _render_pdf_studio_panel(pdf_ctx)
    await _safe_edit_or_reply(update, text, reply_markup=markup)
    return STATE_PDF_MENU


@authorized_only
async def pdf_studio_select_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query is None or not query.data:
        return STATE_PDF_MENU
    await query.answer()

    field_key = query.data.split(":", 1)[1]
    if field_key not in PDF_EDITABLE_FIELDS:
        return STATE_PDF_MENU

    pdf_ctx = context.user_data.get("pdf_ctx")
    if not pdf_ctx:
        return ConversationHandler.END

    pdf_ctx["editing_field"] = field_key
    prompt_label, _ = PDF_EDITABLE_FIELDS[field_key]
    await _safe_edit_or_reply(
        update,
        f"✏️ <b>Edit {_h(prompt_label)}</b>\n\nSend the new value now (or type <code>none</code> to clear):",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Cancel Edit", callback_data="pdfact:menu")]]),
    )
    return STATE_PDF_EDIT_VALUE


@authorized_only
async def pdf_studio_apply_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    pdf_ctx = context.user_data.get("pdf_ctx")
    msg = update.effective_message
    if not pdf_ctx or msg is None:
        return ConversationHandler.END

    field_key = pdf_ctx.get("editing_field")
    if not field_key or field_key not in PDF_EDITABLE_FIELDS:
        return STATE_PDF_MENU

    _, kind = PDF_EDITABLE_FIELDS[field_key]

    if kind == "media":
        if msg.photo or msg.document:
            LOGO_DIR.mkdir(parents=True, exist_ok=True)
            file_id = msg.photo[-1].file_id if msg.photo else msg.document.file_id
            ext = Path(msg.document.file_name).suffix.lower() if (msg.document and msg.document.file_name) else ".png"
            dest = LOGO_DIR / f"{field_key}_{secrets.token_hex(4)}{ext or '.png'}"
            tg_file = await context.bot.get_file(file_id)
            await tg_file.download_to_drive(custom_path=str(dest))
            pdf_ctx[field_key] = str(dest)
        elif msg.text:
            val = msg.text.strip()
            pdf_ctx[field_key] = None if val.lower() in {"none", "clear", "remove", "-"} else val
        else:
            await msg.reply_text("⚠️ Send a photo, image URL, or type <code>none</code>.", parse_mode=ParseMode.HTML)
            return STATE_PDF_EDIT_VALUE
    elif kind == "color":
        raw = (msg.text or "").strip()
        if not HEX_RE.match(raw):
            await msg.reply_text("⚠️ Invalid hex color. Example: <code>#1E3A8A</code>", parse_mode=ParseMode.HTML)
            return STATE_PDF_EDIT_VALUE
        hex_val = raw if raw.startswith("#") else f"#{raw}"
        color_key = field_key.removeprefix("color_")
        pdf_ctx.setdefault("colors", dict(DEFAULT_PDF_COLORS))[color_key] = hex_val.upper()
    else:
        raw = (msg.text or "").strip()
        pdf_ctx[field_key] = "" if raw.lower() in {"none", "clear", "-"} else raw

    pdf_ctx.pop("editing_field", None)
    text, markup = _render_pdf_studio_panel(pdf_ctx)
    await msg.reply_text(text=text, reply_markup=markup, parse_mode=ParseMode.HTML)
    return STATE_PDF_MENU


@authorized_only
async def pdf_studio_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    if query is None or not query.data or user is None or chat is None:
        return ConversationHandler.END

    action = query.data.split(":", 1)[1]
    pdf_ctx = context.user_data.get("pdf_ctx")
    if not pdf_ctx:
        await query.answer("Session expired.", show_alert=True)
        return ConversationHandler.END

    if action == "menu":
        await query.answer()
        pdf_ctx.pop("editing_field", None)
        text, markup = _render_pdf_studio_panel(pdf_ctx)
        await _safe_edit_or_reply(update, text, reply_markup=markup)
        return STATE_PDF_MENU

    if action == "back":
        await query.answer()
        quiz = await db.get_quiz(pdf_ctx["quiz_id"])
        context.user_data.pop("pdf_ctx", None)
        if quiz:
            await send_post_creation_dashboard(update, context, quiz, edit_existing=True)
        return ConversationHandler.END

    if action == "save_preset":
        await query.answer("Saved to MongoDB!")
        saved = await db.save_pdf_preset(
            owner_id=user.id,
            name=pdf_ctx.get("preset_name") or "Default Custom Theme",
            left_logo=pdf_ctx.get("left_logo"),
            right_logo=pdf_ctx.get("right_logo"),
            header=pdf_ctx.get("header", ""),
            title=pdf_ctx.get("title", ""),
            watermark_logo=pdf_ctx.get("watermark_logo"),
            watermark_text=pdf_ctx.get("watermark_text", ""),
            footer=pdf_ctx.get("footer", ""),
            colors=pdf_ctx.get("colors"),
            is_default=True,
        )
        text, markup = _render_pdf_studio_panel(pdf_ctx)
        await _safe_edit_or_reply(
            update,
            f"💾 <b>Default PDF Preset Saved!</b> (<code>{_h(saved.get('preset_id'))}</code>)\n\n" + text,
            reply_markup=markup,
        )
        return STATE_PDF_MENU

    if action == "generate":
        await query.answer("Generating Custom PDF...")
        quiz = await db.get_quiz(pdf_ctx["quiz_id"])
        if not quiz:
            await _safe_edit_or_reply(update, "❌ Quiz no longer exists.")
            return ConversationHandler.END

        status = await context.bot.send_message(
            chat_id=chat.id,
            text="📄 Rendering Hindi/English Explanation Notes PDF with WeasyPrint...",
        )
        pdf_path: Path | None = None
        try:
            from utils.pdf_maker import generate_quiz_notes_pdf

            pdf_path = await asyncio.to_thread(
                generate_quiz_notes_pdf,
                quiz=quiz,
                preset=pdf_ctx,
            )
            protect = await db.get_protect_content()
            safe_filename = re.sub(r"[^A-Za-z0-9_\-]+", "_", quiz["title"])[:50] or quiz["quiz_id"]
            with pdf_path.open("rb") as pdf_file:
                await context.bot.send_document(
                    chat_id=chat.id,
                    document=pdf_file,
                    filename=f"{safe_filename}_{quiz['quiz_id']}_Notes.pdf",
                    caption=(
                        f"📄 <b>{_h(quiz['title'])}</b>\n"
                        f"🆔 Quiz ID: <code>{_h(quiz['quiz_id'])}</code> • {quiz.get('total_questions', 0)} Questions with Explanations"
                    ),
                    parse_mode=ParseMode.HTML,
                    protect_content=protect,
                )
            await status.delete()
        except ImportError:
            await status.edit_text("⚠️ PDF module `utils/pdf_maker.py` is not deployed yet.")
        except Exception as exc:
            logger.exception("PDF generation failed for quiz %s", quiz["quiz_id"])
            await status.edit_text(f"❌ PDF generation failed: {_h(exc)}", parse_mode=ParseMode.HTML)
        finally:
            if pdf_path is not None:
                try:
                    pdf_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return STATE_PDF_MENU

    return STATE_PDF_MENU


# =============================================================================
# 8. HANDLER REGISTRATION FACTORY
# =============================================================================

def get_quiz_creator_handlers() -> list[BaseHandler[Any, Any]]:
    """Return all handlers owned by handlers/quiz_creator.py for main.py registration."""
    quiz_conv = ConversationHandler(
        entry_points=[
            CommandHandler(["newquiz", "create"], start_new_quiz),
            CallbackQueryHandler(start_new_quiz, pattern=r"^menu:newquiz$"),
        ],
        states={
            STATE_CHOOSE_SOURCE: [
                CallbackQueryHandler(cb_choose_source, pattern=r"^src:(?:text|file|gdrive|ai)$"),
                MessageHandler(filters.Document.ALL | filters.PHOTO, handle_file_upload),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_direct_text_in_source),
            ],
            STATE_AWAIT_BULK_TEXT: [
                CallbackQueryHandler(cb_bulk_action, pattern=r"^bulk:(?:parse|clear)$"),
                CommandHandler("done", cmd_done_bulk),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_bulk_text_chunk),
            ],
            STATE_AWAIT_FILE: [
                MessageHandler(filters.Document.ALL | filters.PHOTO, handle_file_upload),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_gdrive_input),
            ],
            STATE_AWAIT_GDRIVE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_gdrive_input),
            ],
            STATE_AWAIT_AI_TOPIC: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_topic),
            ],
            STATE_AWAIT_AI_COUNT: [
                CallbackQueryHandler(handle_ai_count, pattern=r"^aicnt:\d+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_count),
            ],
            STATE_AWAIT_AI_LANG: [
                CallbackQueryHandler(handle_ai_language_and_generate, pattern=r"^ailang:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_language_and_generate),
            ],
            STATE_CUSTOM_QUIZ_ID: [
                CallbackQueryHandler(step_quiz_id, pattern=r"^qid:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, step_quiz_id),
            ],
            STATE_CUSTOM_TITLE: [
                CallbackQueryHandler(step_title, pattern=r"^qtitle:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, step_title),
            ],
            STATE_CUSTOM_SUBJECT: [
                CallbackQueryHandler(step_subject, pattern=r"^qsub:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, step_subject),
            ],
            STATE_CUSTOM_TOPIC: [
                CallbackQueryHandler(step_topic, pattern=r"^qtopic:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, step_topic),
            ],
            STATE_CUSTOM_TIMER: [
                CallbackQueryHandler(step_timer, pattern=r"^qtimer:\d+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, step_timer),
            ],
            STATE_CUSTOM_NEGATIVE: [
                CallbackQueryHandler(step_negative, pattern=r"^qneg:[0-9.]+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, step_negative),
            ],
            STATE_CUSTOM_SHUFFLE_Q: [
                CallbackQueryHandler(step_shuffle_q, pattern=r"^qshufq:[01]$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, step_shuffle_q),
            ],
            STATE_CUSTOM_SHUFFLE_OPT: [
                CallbackQueryHandler(step_shuffle_opt_and_save, pattern=r"^qshufo:[01]$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, step_shuffle_opt_and_save),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_conversation),
            CallbackQueryHandler(cancel_conversation, pattern=r"^qc:cancel$"),
        ],
        per_message=False,
        per_chat=True,
        per_user=True,
        allow_reentry=True,
        name="quiz_creator_conv",
    )

    scheduler_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(sched_open, pattern=r"^sched:open:.+$"),
        ],
        states={
            STATE_SCHED_CHAT: [
                CallbackQueryHandler(sched_set_chat, pattern=r"^schedchat:-?\d+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, sched_set_chat),
            ],
            STATE_SCHED_DATETIME: [
                CallbackQueryHandler(sched_confirm_datetime, pattern=r"^scheddt:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, sched_confirm_datetime),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_conversation),
            CallbackQueryHandler(cancel_conversation, pattern=r"^qc:cancel$"),
        ],
        per_message=False,
        per_chat=True,
        per_user=True,
        allow_reentry=True,
        name="quiz_scheduler_conv",
    )

    pdf_studio_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(pdf_studio_open, pattern=r"^pdf:(?:open|save_preset):.+$"),
        ],
        states={
            STATE_PDF_MENU: [
                CallbackQueryHandler(pdf_studio_select_field, pattern=r"^pdfedit:.+$"),
                CallbackQueryHandler(pdf_studio_action, pattern=r"^pdfact:(?:menu|back|save_preset|generate)$"),
            ],
            STATE_PDF_EDIT_VALUE: [
                CallbackQueryHandler(pdf_studio_action, pattern=r"^pdfact:menu$"),
                MessageHandler(
                    (filters.TEXT & ~filters.COMMAND) | filters.PHOTO | filters.Document.IMAGE,
                    pdf_studio_apply_value,
                ),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_conversation),
            CallbackQueryHandler(cancel_conversation, pattern=r"^qc:cancel$"),
        ],
        per_message=False,
        per_chat=True,
        per_user=True,
        allow_reentry=True,
        name="pdf_studio_conv",
    )

    return [
        # Owner-Only Administration
        CommandHandler("adduser", cmd_adduser),
        CommandHandler("removeuser", cmd_removeuser),
        CommandHandler("users", cmd_list_users),
        CommandHandler("protect", cmd_protect_toggle),
        CommandHandler("models", cmd_models),
        CallbackQueryHandler(cb_models_action, pattern=r"^mdl:.+$"),
        # Quiz Catalog & Dashboard
        CommandHandler("myquizzes", cmd_myquizzes),
        CallbackQueryHandler(cb_dashboard_misc, pattern=r"^dash:(?:open|webapp_missing):.+$"),
        # Core Conversations
        quiz_conv,
        scheduler_conv,
        pdf_studio_conv,
    ]
