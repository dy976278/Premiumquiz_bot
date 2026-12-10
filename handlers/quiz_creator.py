"""
handlers/quiz_creator.py
Production-ready Quiz Creation, Owner Administration, Limited Operator Access,
Live Model Switcher, Hybrid Customization Flow (Button + Typed Text Priority),
Quiz Editing, Quiz Listing, Post-Creation Dashboard, Branded PDF/CBT HTML Export,
and APScheduler Live Quiz Scheduler.
"""

from __future__ import annotations

import asyncio
import functools
import html
import logging
import re
import secrets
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
from database import db, is_authorized_operator, is_owner
from file_parser import (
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
    # Quiz Edit Flow
    STATE_EDIT_MENU,
    STATE_EDIT_VALUE,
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
QUIZ_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,31}$")

EDITABLE_QUIZ_FIELDS: dict[str, str] = {
    "title": "Quiz Name (Title)",
    "subject": "Subject",
    "topic": "Topic",
    "timer": "Timer per Question (seconds)",
    "negative_marking": "Negative Marking",
    "shuffle_q": "Shuffle Questions",
    "shuffle_opt": "Shuffle Options",
}

HandlerFunc = Callable[..., Awaitable[Any]]


# =============================================================================
# 1. STRICT PRIVACY DECORATORS (@authorized_only & @owner_only)
# =============================================================================

async def _is_authorized_user(user_id: int) -> bool:
    """
    Verify user via Limited Operator Access (`is_authorized_operator`, which includes Main Owner
    and all active Operators in MongoDB `operators`), with backward-compatible fallback to
    legacy `authorized_users`.
    """
    if await is_authorized_operator(user_id):
        return True
    checker = getattr(db, "is_authorized", db.is_user_authorized)
    return bool(await checker(int(user_id)))


def authorized_only(func: HandlerFunc) -> HandlerFunc:
    """
    Privacy guard for quiz creation, editing, listing, scheduling, and branded Quiz PDF/HTML export.
    - Allows Main Owner and authorized Operators (`await is_authorized_operator(user_id)`).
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
                await update.callback_query.answer(
                    "🔒 Private Bot: Access restricted to Main Owner & authorized Operators.",
                    show_alert=True,
                )
            except TelegramError:
                pass
        elif chat and chat.type == ChatType.PRIVATE and update.effective_message:
            await update.effective_message.reply_text(
                "🔒 <b>Access Restricted</b>\n\n"
                "This is a private Quiz Bot. Contact the Main Bot Owner with your Telegram ID to request Operator access:\n"
                f"<code>{user.id}</code>",
                parse_mode=ParseMode.HTML,
            )
        return ConversationHandler.END

    return wrapper


def owner_only(func: HandlerFunc) -> HandlerFunc:
    """Strict guard allowing ONLY Main Owner via `is_owner(user_id)`."""

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> Any:
        user = update.effective_user
        chat = update.effective_chat
        if user is None:
            return ConversationHandler.END

        if is_owner(user.id):
            return await func(update, context, *args, **kwargs)

        if update.callback_query:
            try:
                await update.callback_query.answer("⛔ Strictly Main Owner-only action.", show_alert=True)
            except TelegramError:
                pass
        elif chat and chat.type == ChatType.PRIVATE and update.effective_message:
            await update.effective_message.reply_text("⛔ This command is restricted strictly to the Main Bot Owner.")
        return ConversationHandler.END

    return wrapper


# =============================================================================
# HELPER UTILITIES
# =============================================================================

def _h(value: Any) -> str:
    return html.escape(str(value or ""))


def _typed_text(update: Update) -> str | None:
    """
    Return user-typed text ONLY for genuine Message updates.
    Never treats a CallbackQuery's underlying bot prompt message as typed text.
    """
    if update.callback_query is not None:
        return None
    if update.effective_message and update.effective_message.text:
        return update.effective_message.text.strip()
    return None


def _build_cbt_webapp_url(quiz_id: str) -> str:
    """Build normalized HTTPS Mini App URL regardless of whether WEBAPP_URL ends with /app."""
    base = settings.WEBAPP_URL.rstrip("/")
    if not base:
        return ""
    if not base.endswith("/app") and "?" not in base:
        base = f"{base}/app"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}quiz_id={quiz_id}"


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
    *,
    viewer_is_owner: bool = True,
    extra_note: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Construct the Post-Creation Dashboard text and role-aware action buttons.
    - Both Main Owner & Operators can Launch Live, Launch CBT Mini App, Schedule, Edit Quiz,
      and Export Branded Quiz PDF + Offline Interactive CBT HTML (using Owner's saved branding).
    - ONLY Main Owner (`is_owner(user_id)`) sees the Global PDF Brand Preset customizer/overwrite buttons.
    """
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
        f"<i>Choose an action below to launch, edit, schedule, or export branded PDF &amp; Interactive CBT HTML:</i>"
    )

    clean_bot_user = bot_username.lstrip("@")
    group_launch_url = f"https://t.me/{clean_bot_user}?startgroup=launch_{qid}"
    webapp_target = _build_cbt_webapp_url(qid)

    # Telegram allows WebAppInfo inline buttons ONLY in private chats
    if webapp_target and is_private_chat:
        webapp_button = InlineKeyboardButton(
            text="📱 Launch in Bot Mini App",
            web_app=WebAppInfo(url=webapp_target),
        )
    elif webapp_target:
        webapp_button = InlineKeyboardButton(
            text="📱 Launch in Bot Mini App",
            url=f"https://t.me/{clean_bot_user}?start=cbt_{qid}",
        )
    else:
        webapp_button = InlineKeyboardButton(
            text="📱 Launch in Bot Mini App",
            callback_data=f"dash:webapp_missing:{qid}",
        )

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🚀 Launch Live in Group", url=group_launch_url)],
        [webapp_button],
        [
            InlineKeyboardButton("🗓 Schedule Live Quiz", callback_data=f"sched:open:{qid}"),
            InlineKeyboardButton("✏️ Edit Quiz", callback_data=f"qedit:open:{qid}"),
        ],
        [InlineKeyboardButton("📄 Export Branded PDF & Interactive HTML", callback_data=f"dash:export_pdf:{qid}")],
    ]

    # Global Custom PDF Brand Preset customization & overwrite are strictly Main Owner-only
    if viewer_is_owner:
        rows.append([InlineKeyboardButton("🎨 Custom Explanation Notes PDF", callback_data=f"pdfm:open:{qid}")])
        rows.append([InlineKeyboardButton("💾 Save Customize PDF Preset", callback_data=f"pdfm:save_preset:{qid}")])

    return summary_text, InlineKeyboardMarkup(rows)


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
    user = update.effective_user
    is_private = bool(chat and chat.type == ChatType.PRIVATE)
    viewer_is_owner = bool(user and is_owner(user.id))

    text, markup = _build_dashboard_content(
        quiz,
        bot_user,
        is_private,
        viewer_is_owner=viewer_is_owner,
        extra_note=extra_note,
    )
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


async def _export_quiz_with_owner_branding(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    quiz: dict[str, Any],
) -> None:
    """
    Generate and send BOTH the branded Explanation Notes PDF (using the Main Owner's
    saved default branding & layout preset read-only) AND the Offline Interactive CBT HTML.
    Usable by Main Owner and all Authorized Operators without risking global preset overwrites.
    """
    qid = quiz["quiz_id"]
    status = await context.bot.send_message(
        chat_id=chat_id,
        text="📄 Generating Branded Explanation Notes <b>PDF</b> + Offline Interactive CBT <b>HTML</b>...",
        parse_mode=ParseMode.HTML,
    )

    owner_preset = await db.get_default_pdf_preset(settings.OWNER_ID)
    pdf_path: Path | None = None
    html_path: Path | None = None

    try:
        from utils.pdf_maker import generate_quiz_notes_bundle

        pdf_path, html_path = await asyncio.to_thread(
            generate_quiz_notes_bundle,
            quiz=quiz,
            preset=owner_preset,
        )
        protect = await db.get_protect_content()
        safe_stem = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(quiz.get("title", "Quiz")))[:45] or qid
        layout_key = str((owner_preset or {}).get("pdf_layout_type", "inline_full"))

        with pdf_path.open("rb") as f_pdf:
            await context.bot.send_document(
                chat_id=chat_id,
                document=f_pdf,
                filename=f"{safe_stem}_{qid}_{layout_key}.pdf",
                caption=(
                    f"📄 <b>Explanation Notes (PDF)</b>\n"
                    f"📝 {_h(quiz.get('title', 'Quiz'))}\n"
                    f"🆔 Quiz ID: <code>{_h(qid)}</code> • {quiz.get('total_questions', 0)} Questions"
                ),
                parse_mode=ParseMode.HTML,
                protect_content=protect,
            )

        with html_path.open("rb") as f_html:
            await context.bot.send_document(
                chat_id=chat_id,
                document=f_html,
                filename=f"{safe_stem}_{qid}_Interactive_CBT.html",
                caption=(
                    f"🌐 <b>Offline Interactive CBT Quiz App (HTML)</b>\n"
                    f"📝 {_h(quiz.get('title', 'Quiz'))} — Exam Mode, Practice Mode &amp; Retest (Works 100% Offline!)"
                ),
                parse_mode=ParseMode.HTML,
                protect_content=protect,
            )

        await status.delete()
    except Exception as exc:
        logger.exception("Branded PDF/HTML export failed for quiz %s", qid)
        try:
            await status.edit_text(f"❌ Export failed: {_h(exc)}", parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
    finally:
        for p in (pdf_path, html_path):
            if p is not None:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass


# =============================================================================
# 2. MAIN OWNER-ONLY ADMIN COMMANDS (/adduser, /removeuser, /users, /models, /protect)
# =============================================================================

@owner_only
async def cmd_adduser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Main Owner-only command: /adduser <user_id> (or reply to a user's message)."""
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
    """Main Owner-only command: /removeuser <user_id>."""
    msg = update.effective_message
    if msg is None:
        return

    if not context.args or not context.args[0].strip().lstrip("-").isdigit():
        await msg.reply_text("Usage: <code>/removeuser &lt;telegram_user_id&gt;</code>", parse_mode=ParseMode.HTML)
        return

    target_id = int(context.args[0].strip())
    if is_owner(target_id):
        await msg.reply_text("⛔ Cannot revoke access for the Main Bot Owner.")
        return

    removed = await db.revoke_user(target_id)
    if removed:
        await msg.reply_text(f"🚫 Access revoked for user <code>{target_id}</code>.", parse_mode=ParseMode.HTML)
    else:
        await msg.reply_text(f"ℹ️ User <code>{target_id}</code> was not in the active allowlist.", parse_mode=ParseMode.HTML)


@owner_only
async def cmd_list_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Main Owner-only command: /users — view all authorized users."""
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
    """Main Owner-only command: /protect [on|off] — toggle Telegram protect_content anti-forwarding."""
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

    for idx, mid in enumerate(live_gemini[:8]):
        prefix = "⭐ " if active_gemini and active_gemini[0] == mid else "💎 "
        rows.append([InlineKeyboardButton(f"{prefix}{mid}", callback_data=f"mdl:setg:{idx}")])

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
    """Main Owner-only command: /models — inspect live Gemini/Groq models & switch dynamically in MongoDB."""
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
    """Main Owner-only callback handler for dynamic model switching from /models."""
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
# 3. QUIZ LISTING, BRANDED EXPORT & DASHBOARD RE-OPEN (/myquizzes, /exportpdf)
# =============================================================================

@authorized_only
async def cmd_myquizzes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List saved quizzes with one-tap Dashboard openers (Main Owner & Operators see all quizzes)."""
    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None:
        return

    # Authorized Operators and Main Owner can list all active quizzes to run/edit/export them
    creator_filter = None if await is_authorized_operator(user.id) else user.id
    quizzes = await db.list_quizzes(creator_id=creator_filter, limit=15)
    if not quizzes:
        await msg.reply_text("📭 No quizzes saved yet. Use /newquiz to create your first quiz!")
        return

    rows: list[list[InlineKeyboardButton]] = []
    for q in quizzes:
        label = f"{q['quiz_id']} • {q['title'][:28]} ({q.get('total_questions', 0)} Qs)"
        rows.append([InlineKeyboardButton(label, callback_data=f"dash:open:{q['quiz_id']}")])

    await msg.reply_text(
        "📚 <b>Saved Quizzes</b>\n<i>Tap any quiz to open its Launch, Edit, Schedule &amp; PDF Dashboard:</i>",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode=ParseMode.HTML,
    )


@authorized_only
async def cmd_exportpdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Authorized Operator & Main Owner command: /exportpdf <QUIZ_ID>
    Immediately generates & sends Branded PDF + Offline Interactive CBT HTML using
    the Main Owner's saved global branding preset (read-only).
    """
    chat = update.effective_chat
    msg = update.effective_message
    if chat is None or msg is None:
        return

    if not context.args:
        await msg.reply_text("Usage: <code>/exportpdf &lt;QUIZ_ID&gt;</code>", parse_mode=ParseMode.HTML)
        return

    qid = context.args[0].strip().upper()
    quiz = await db.get_quiz(qid)
    if not quiz:
        await msg.reply_text(f"❌ Quiz <code>{_h(qid)}</code> not found.", parse_mode=ParseMode.HTML)
        return

    await _export_quiz_with_owner_branding(context, chat.id, quiz)


@authorized_only
async def cb_dashboard_misc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle saved quiz Dashboard open, instant Branded PDF/HTML export, and missing WEBAPP_URL alert."""
    query = update.callback_query
    chat = update.effective_chat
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

    if action == "open" and qid:
        await query.answer()
        quiz = await db.get_quiz(qid)
        if not quiz:
            await _safe_edit_or_reply(update, f"❌ Quiz <code>{_h(qid)}</code> not found.")
            return
        await send_post_creation_dashboard(update, context, quiz, edit_existing=True)
        return

    if action == "export_pdf" and qid and chat is not None:
        quiz = await db.get_quiz(qid)
        if not quiz:
            await query.answer("Quiz not found.", show_alert=True)
            return
        await query.answer("Generating Branded PDF + Interactive CBT HTML...")
        await _export_quiz_with_owner_branding(context, chat.id, quiz)
        return

    await query.answer()


# =============================================================================
# 4. HYBRID QUIZ CREATION CONVERSATION (BUTTON + TYPED TEXT PRIORITY)
# =============================================================================

@authorized_only
async def start_new_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point: /newquiz or /create (Main Owner & Authorized Operators)."""
    if update.callback_query:
        await update.callback_query.answer()

    _clear_draft(context)
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 Bulk Copy-Paste Text (100+ Qs)", callback_data="src:text")],
            [InlineKeyboardButton("📄 PDF / CSV / Excel / Photo (≤20MB)", callback_data="src:file")],
            [InlineKeyboardButton("☁️ Google Drive Link (>20MB)", callback_data="src:gdrive")],
            [InlineKeyboardButton("✨ AI Topic Generator", callback_data="src:ai")],
            [InlineKeyboardButton("❌ Cancel", callback_data="qc:cancel")],
        ]
    )
    text = (
        "🛠 <b>Create New Quiz</b>\n\n"
        "Select a source below, <b>OR</b> directly paste text / upload a file / send a Google Drive link right now:\n\n"
        f"• Direct Telegram file limit: <b>{MAX_TELEGRAM_FILE_MB} MB</b>\n"
        "• Larger PDFs/Books: Use a public <b>Google Drive link</b>\n"
        "• Supports Hindi (including Kruti Dev/Chanakya 2-column Vision OCR), English &amp; Bilingual exam patterns"
    )
    await _safe_edit_or_reply(update, text, reply_markup=keyboard)
    return STATE_CHOOSE_SOURCE


@authorized_only
async def cancel_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Universal /cancel or Cancel button handler."""
    if update.callback_query:
        await update.callback_query.answer("Cancelled")
    _clear_draft(context)
    context.user_data.pop("sched_ctx", None)
    context.user_data.pop("edit_quiz_ctx", None)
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
            "• <b>PDF</b> (Normal, 2-Column Book, Legacy Hindi Font, or Scanned PDF)\n"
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


@authorized_only
async def receive_direct_text_in_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = _typed_text(update)
    if not text:
        return STATE_CHOOSE_SOURCE
    if is_gdrive_url(text):
        return await handle_gdrive_input(update, context)
    context.user_data["bulk_buffer"] = [text]
    return await _process_bulk_text_buffer(update, context)


@authorized_only
async def receive_bulk_text_chunk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.effective_message
    text = _typed_text(update)
    if msg is None or not text:
        return STATE_AWAIT_BULK_TEXT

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
        await status_msg.edit_text(
            f"❌ Parsing failed: {_h(exc)}\n\nPlease re-paste cleanly or /cancel.",
            parse_mode=ParseMode.HTML,
        )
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
        await status_msg.edit_text(
            f"❌ Could not parse file: {_h(exc)}\n\nSend another file or /cancel.",
            parse_mode=ParseMode.HTML,
        )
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
    url = _typed_text(update)
    if msg is None or not url:
        return STATE_AWAIT_GDRIVE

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
        await status_msg.edit_text(
            f"❌ Google Drive parsing failed: {_h(exc)}\n\nSend another link or /cancel.",
            parse_mode=ParseMode.HTML,
        )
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
    topic_text = _typed_text(update)
    if msg is None or not topic_text:
        return STATE_AWAIT_AI_TOPIC

    draft = _get_draft(context)
    draft["ai_topic"] = topic_text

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
    typed_raw = _typed_text(update)

    if typed_raw is not None:
        if typed_raw.isdigit():
            count = int(typed_raw)
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        val = update.callback_query.data.split(":", 1)[1]
        if val.isdigit():
            count = int(val)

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
    typed_raw = _typed_text(update)

    if typed_raw is not None:
        language = typed_raw
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        language = update.callback_query.data.split(":", 1)[1]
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
        await status_msg.edit_text(
            f"❌ AI generation failed: {_h(exc)}\n\nPlease try again with /newquiz.",
            parse_mode=ParseMode.HTML,
        )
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
    typed_raw = _typed_text(update)

    # PRIORITY RULE: Genuine typed text ALWAYS overrides default/button
    if typed_raw is not None:
        typed = typed_raw.upper()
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
    typed_raw = _typed_text(update)
    if typed_raw is not None:
        draft["title"] = typed_raw[:180]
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
    typed_raw = _typed_text(update)
    if typed_raw is not None:
        draft["subject"] = typed_raw[:100]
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
    typed_raw = _typed_text(update)
    if typed_raw is not None:
        draft["topic"] = typed_raw[:120]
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
    typed_raw = _typed_text(update)
    if typed_raw is not None:
        parsed_timer = _parse_timer_text(typed_raw)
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
    typed_raw = _typed_text(update)
    if typed_raw is not None:
        parsed_neg = _parse_negative_text(typed_raw)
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
    typed_raw = _typed_text(update)
    if typed_raw is not None:
        parsed_bool = _parse_yes_no_text(typed_raw)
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
    typed_raw = _typed_text(update)
    if typed_raw is not None:
        parsed_bool = _parse_yes_no_text(typed_raw)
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
# 6. QUIZ EDITING FLOW (/editquiz & Dashboard Edit Button — Main Owner & Operators)
# =============================================================================

def _render_edit_quiz_panel(quiz: dict[str, Any], notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
    qid = quiz["quiz_id"]
    neg_val = float(quiz.get("negative_marking", 0.0))
    neg_str = f"-{neg_val:g}" if neg_val > 0 else "0 (None)"
    notice_line = f"✅ <i>{_h(notice)}</i>\n\n" if notice else ""

    text = (
        f"{notice_line}"
        f"✏️ <b>Edit Quiz Settings</b> — <code>{_h(qid)}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 <b>Title:</b> {_h(quiz.get('title', 'Untitled'))}\n"
        f"📚 <b>Subject:</b> {_h(quiz.get('subject', 'General'))}\n"
        f"🏷 <b>Topic:</b> {_h(quiz.get('topic', 'Mixed'))}\n"
        f"⏱ <b>Timer:</b> {quiz.get('timer', 30)}s / Q\n"
        f"➖ <b>Negative Marking:</b> {neg_str}\n"
        f"🔀 <b>Shuffle Q:</b> {'Yes ✅' if quiz.get('shuffle_q') else 'No ❌'} | "
        f"<b>Shuffle Opt:</b> {'Yes ✅' if quiz.get('shuffle_opt') else 'No ❌'}\n\n"
        "<i>Tap any field below to update via button or custom typed text:</i>"
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✏️ Title", callback_data="qedit:field:title"),
                InlineKeyboardButton("📚 Subject", callback_data="qedit:field:subject"),
            ],
            [
                InlineKeyboardButton("🏷 Topic", callback_data="qedit:field:topic"),
                InlineKeyboardButton("⏱ Timer", callback_data="qedit:field:timer"),
            ],
            [
                InlineKeyboardButton("➖ Negative Marking", callback_data="qedit:field:negative_marking"),
            ],
            [
                InlineKeyboardButton("🔀 Shuffle Q", callback_data="qedit:field:shuffle_q"),
                InlineKeyboardButton("🔀 Shuffle Opt", callback_data="qedit:field:shuffle_opt"),
            ],
            [
                InlineKeyboardButton("⬅️ Back to Quiz Dashboard", callback_data="qedit:done"),
            ],
        ]
    )
    return text, keyboard


@authorized_only
async def cmd_editquiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Command entrypoint: /editquiz <QUIZ_ID> (Main Owner & Authorized Operators)."""
    msg = update.effective_message
    if msg is None:
        return ConversationHandler.END

    if not context.args:
        await msg.reply_text("Usage: <code>/editquiz &lt;QUIZ_ID&gt;</code>", parse_mode=ParseMode.HTML)
        return ConversationHandler.END

    qid = context.args[0].strip().upper()
    quiz = await db.get_quiz(qid)
    if not quiz:
        await msg.reply_text(f"❌ Quiz <code>{_h(qid)}</code> not found.", parse_mode=ParseMode.HTML)
        return ConversationHandler.END

    context.user_data["edit_quiz_ctx"] = {"quiz_id": qid}
    text, markup = _render_edit_quiz_panel(quiz)
    await msg.reply_text(text=text, reply_markup=markup, parse_mode=ParseMode.HTML)
    return STATE_EDIT_MENU


@authorized_only
async def cb_editquiz_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Callback entrypoint from Post-Creation Dashboard: ✏️ Edit Quiz."""
    query = update.callback_query
    if query is None or not query.data:
        return ConversationHandler.END

    qid = query.data.split(":", 2)[2].strip().upper()
    quiz = await db.get_quiz(qid)
    if not quiz:
        await query.answer("Quiz not found.", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    context.user_data["edit_quiz_ctx"] = {"quiz_id": qid}
    text, markup = _render_edit_quiz_panel(quiz)
    await _safe_edit_or_reply(update, text, reply_markup=markup)
    return STATE_EDIT_MENU


@authorized_only
async def cb_editquiz_select_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query is None or not query.data:
        return STATE_EDIT_MENU
    await query.answer()

    edit_ctx = context.user_data.get("edit_quiz_ctx")
    if not edit_ctx:
        await _safe_edit_or_reply(update, "⚠️ Edit session expired. Open /myquizzes to edit again.")
        return ConversationHandler.END

    field_key = query.data.split(":", 2)[2]
    if field_key not in EDITABLE_QUIZ_FIELDS:
        return STATE_EDIT_MENU

    edit_ctx["field"] = field_key
    label = EDITABLE_QUIZ_FIELDS[field_key]
    rows: list[list[InlineKeyboardButton]] = []

    if field_key == "subject":
        for i in range(0, len(PRESET_SUBJECTS), 2):
            rows.append([InlineKeyboardButton(s, callback_data=f"qedit:set:{s}") for s in PRESET_SUBJECTS[i : i + 2]])
    elif field_key == "timer":
        rows.append([InlineKeyboardButton(f"{t}s", callback_data=f"qedit:set:{t}") for t in PRESET_TIMERS])
    elif field_key == "negative_marking":
        rows.append(
            [
                InlineKeyboardButton(f"{n:g}" if n > 0 else "0 (None)", callback_data=f"qedit:set:{n}")
                for n in PRESET_NEGATIVES
            ]
        )
    elif field_key in {"shuffle_q", "shuffle_opt"}:
        rows.append(
            [
                InlineKeyboardButton("✅ Yes", callback_data="qedit:set:1"),
                InlineKeyboardButton("❌ No", callback_data="qedit:set:0"),
            ]
        )

    rows.append([InlineKeyboardButton("⬅️ Back to Edit Menu", callback_data="qedit:back")])
    await _safe_edit_or_reply(
        update,
        f"✏️ <b>Edit {_h(label)}</b>\n\n"
        "Tap a quick preset button (if shown) <b>OR type your new custom value</b>:\n"
        "<i>⚡ Typed text always takes priority!</i>",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return STATE_EDIT_VALUE


@authorized_only
async def handle_editquiz_apply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    edit_ctx = context.user_data.get("edit_quiz_ctx")
    user = update.effective_user
    if not edit_ctx or user is None:
        return ConversationHandler.END

    qid = edit_ctx["quiz_id"]
    field_key = edit_ctx.get("field")
    if not field_key or field_key not in EDITABLE_QUIZ_FIELDS:
        return STATE_EDIT_MENU

    typed_raw = _typed_text(update)
    new_val: Any = None

    if typed_raw is not None:
        if field_key == "timer":
            parsed = _parse_timer_text(typed_raw)
            if parsed is None:
                await update.effective_message.reply_text("⚠️ Enter a valid timer between 5 and 600 seconds.")
                return STATE_EDIT_VALUE
            new_val = parsed
        elif field_key == "negative_marking":
            parsed = _parse_negative_text(typed_raw)
            if parsed is None:
                await update.effective_message.reply_text("⚠️ Enter a valid negative marking value (0 to 5, e.g. 0.25 or 1/3).")
                return STATE_EDIT_VALUE
            new_val = parsed
        elif field_key in {"shuffle_q", "shuffle_opt"}:
            parsed = _parse_yes_no_text(typed_raw)
            if parsed is None:
                await update.effective_message.reply_text("⚠️ Please type <b>Yes</b> or <b>No</b>.", parse_mode=ParseMode.HTML)
                return STATE_EDIT_VALUE
            new_val = parsed
        else:
            new_val = typed_raw
    elif update.callback_query and update.callback_query.data:
        await update.callback_query.answer()
        val_str = update.callback_query.data.split(":", 2)[2]
        if field_key == "timer":
            new_val = int(val_str)
        elif field_key == "negative_marking":
            new_val = float(val_str)
        elif field_key in {"shuffle_q", "shuffle_opt"}:
            new_val = val_str == "1"
        else:
            new_val = val_str
    else:
        return STATE_EDIT_VALUE

    # Operators authorized via is_authorized_operator can edit any quiz (requester_id=None);
    # legacy non-operator creators remain scoped to their own creator_id.
    requester_scope = None if await is_authorized_operator(user.id) else user.id
    updated_quiz = await db.update_quiz(qid, {field_key: new_val}, requester_id=requester_scope)
    edit_ctx.pop("field", None)

    if not updated_quiz:
        await _safe_edit_or_reply(update, f"❌ Unable to update quiz <code>{_h(qid)}</code>.")
        context.user_data.pop("edit_quiz_ctx", None)
        return ConversationHandler.END

    text, markup = _render_edit_quiz_panel(
        updated_quiz,
        notice=f"Updated {EDITABLE_QUIZ_FIELDS[field_key]}!",
    )
    await _safe_edit_or_reply(update, text, reply_markup=markup)
    return STATE_EDIT_MENU


@authorized_only
async def cb_editquiz_back_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query:
        await query.answer()
    edit_ctx = context.user_data.get("edit_quiz_ctx")
    if not edit_ctx:
        return ConversationHandler.END
    edit_ctx.pop("field", None)
    quiz = await db.get_quiz(edit_ctx["quiz_id"])
    if not quiz:
        return ConversationHandler.END
    text, markup = _render_edit_quiz_panel(quiz)
    await _safe_edit_or_reply(update, text, reply_markup=markup)
    return STATE_EDIT_MENU


@authorized_only
async def cb_editquiz_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query:
        await query.answer()
    edit_ctx = context.user_data.pop("edit_quiz_ctx", None)
    if edit_ctx:
        quiz = await db.get_quiz(edit_ctx["quiz_id"])
        if quiz:
            await send_post_creation_dashboard(update, context, quiz, edit_existing=True)
            return ConversationHandler.END
    await _safe_edit_or_reply(update, "✅ Quiz editor closed.")
    return ConversationHandler.END


# =============================================================================
# 7. LIVE QUIZ SCHEDULER FLOW (WIRED TO APSCHEDULER 5M / 1M / 3-2-1 ALERTS)
# =============================================================================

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

    typed_raw = _typed_text(update)
    if typed_raw is not None:
        if not typed_raw.lstrip("-").isdigit():
            await update.effective_message.reply_text(
                "⚠️ Please enter a valid numeric Chat ID (e.g., <code>-1001234567890</code>).",
                parse_mode=ParseMode.HTML,
            )
            return STATE_SCHED_CHAT
        sched_ctx["target_chat_id"] = int(typed_raw)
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
            return datetime.strptime(text, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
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
    typed_raw = _typed_text(update)

    if typed_raw is not None:
        run_at = _parse_ist_datetime(typed_raw)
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

    try:
        from handlers.live_quiz import schedule_live_quiz_with_alerts

        rec = await schedule_live_quiz_with_alerts(
            application=context.application,
            chat_id=int(sched_ctx["target_chat_id"]),
            quiz_id=sched_ctx["quiz_id"],
            host_user_id=user.id,
            run_at_ist=run_at,
            mode="normal",
        )
    except Exception as exc:
        logger.exception("APScheduler scheduling failed")
        await _safe_edit_or_reply(update, f"❌ Could not schedule quiz: {_h(exc)}")
        context.user_data.pop("sched_ctx", None)
        return ConversationHandler.END

    context.user_data.pop("sched_ctx", None)
    await _safe_edit_or_reply(
        update,
        f"✅ <b>Live Quiz Scheduled (APScheduler)!</b>\n\n"
        f"📝 <b>Quiz:</b> {_h(rec['quiz_title'])} (<code>{_h(rec['quiz_id'])}</code>)\n"
        f"📍 <b>Target Chat:</b> <code>{rec['chat_id']}</code>\n"
        f"🗓 <b>Scheduled For:</b> <code>{_h(rec['run_at_ist'])}</code>\n"
        f"🔑 <b>Schedule ID:</b> <code>{_h(rec['schedule_id'])}</code>\n\n"
        "• 5-min Group Announcement: Enabled\n"
        "• 1-min Warning Alert: Enabled\n"
        "• 3-2-1 Animated Countdown: Enabled",
    )
    return ConversationHandler.END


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

    edit_quiz_conv = ConversationHandler(
        entry_points=[
            CommandHandler("editquiz", cmd_editquiz),
            CallbackQueryHandler(cb_editquiz_open, pattern=r"^qedit:open:.+$"),
        ],
        states={
            STATE_EDIT_MENU: [
                CallbackQueryHandler(
                    cb_editquiz_select_field,
                    pattern=r"^qedit:field:(?:title|subject|topic|timer|negative_marking|shuffle_q|shuffle_opt)$",
                ),
                CallbackQueryHandler(cb_editquiz_done, pattern=r"^qedit:done$"),
            ],
            STATE_EDIT_VALUE: [
                CallbackQueryHandler(cb_editquiz_back_menu, pattern=r"^qedit:back$"),
                CallbackQueryHandler(handle_editquiz_apply, pattern=r"^qedit:set:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_editquiz_apply),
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
        name="quiz_editor_conv",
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

    return [
        # Main Owner-Only Administration (strictly is_owner(user_id))
        CommandHandler("adduser", cmd_adduser),
        CommandHandler("removeuser", cmd_removeuser),
        CommandHandler("users", cmd_list_users),
        CommandHandler("protect", cmd_protect_toggle),
        CommandHandler("models", cmd_models),
        CallbackQueryHandler(cb_models_action, pattern=r"^mdl:.+$"),
        # Quiz Catalog, Branded Export & Dashboard (Main Owner & Authorized Operators)
        CommandHandler("myquizzes", cmd_myquizzes),
        CommandHandler("exportpdf", cmd_exportpdf),
        CallbackQueryHandler(cb_dashboard_misc, pattern=r"^dash:(?:open|export_pdf|webapp_missing):.+$"),
        # Core Conversations (Global Brand/PDF Preset Studio strictly in utils/pdf_maker.py)
        quiz_conv,
        edit_quiz_conv,
        scheduler_conv,
    ]
