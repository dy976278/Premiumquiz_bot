# -*- coding: utf-8 -*-
"""
Production Upgrades & Admin Management Module (`admin_panel.py`).
Implements:
  1. Interactive Allowed Users Manager (`/allowed_users` — Super Admin Only)
     - List all authorized operators from MongoDB `authorized_operators`
     - `➕ Allow New User` flow (numeric User ID or forwarded user message)
     - One-tap `❌ Remove <user_id>` revocation
     - `🔒 Strict Mode Toggle` stored in MongoDB `bot_settings`
       (When ON, private-chat `/start` & Mini App endpoints restrict access strictly
        to `SUPER_ADMIN_ID` and `authorized_operators`)
  2. Quiz Edit & Delete Manager (`/manage_quizzes` — Allowed Users)
     - Lists operator's quizzes (or all quizzes for Super Admin)
     - `🗑️ Delete Quiz` with `✅ Confirm Delete` safeguard
     - `✏️ Edit Question` (Question Text, Options, Correct Answer, or Explanation)
  3. Persistent Logo Storage for Render
     - Stores uploaded logos as Base64 in `pdf_presets` (`logo_base64`) and restores
       all missing `./logos/logo_<user_id>.png` files automatically on startup
  4. Rate-Limit (`RetryAfter`) Safe Messaging Wrapper (`safe_send_message`)
"""

import asyncio
import base64
import io
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from PIL import Image
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from auth import is_authorized, operator_only
from config import config
from database import db

logger = logging.getLogger("quiz_bot.admin_panel")

LOGOS_DIR = "./logos"

# Conversation states for Allowed Users & Quiz Manager
(
    ADM_STATE_AWAIT_NEW_USER,
    ADM_STATE_AWAIT_Q_NUM,
    ADM_STATE_SELECT_FIELD,
    ADM_STATE_EDIT_FIELD_VALUE,
    ADM_STATE_UPLOAD_PERSISTENT_LOGO,
) = range(200, 205)

# FastAPI router for Strict Mode enforcement on WebApp / API endpoints
admin_router = APIRouter()


# -----------------------------------------------------------------------------
# 4. Rate-Limit (`RetryAfter`) Safe Message Wrapper
# -----------------------------------------------------------------------------
async def safe_send_message(
    bot: Bot,
    chat_id: int | str,
    text: str,
    max_retries: int = 3,
    **kwargs: Any,
) -> Optional[Message]:
    """
    Send a Telegram message safely, automatically sleeping `e.retry_after + 1`
    seconds if Telegram raises `RetryAfter` during group broadcasts or heavy load.
    """
    attempt = 0
    while attempt <= max_retries:
        try:
            return await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        except RetryAfter as exc:
            wait_sec = float(exc.retry_after) + 1.0
            logger.warning(
                "Telegram RetryAfter on chat_id=%s; sleeping %.1fs (attempt %d/%d)",
                chat_id,
                wait_sec,
                attempt + 1,
                max_retries,
            )
            await asyncio.sleep(wait_sec)
            attempt += 1
        except (Forbidden, BadRequest) as exc:
            logger.warning("Non-retryable Telegram error for chat_id=%s: %s", chat_id, exc)
            return None
        except TelegramError as exc:
            logger.error("TelegramError sending message to chat_id=%s: %s", chat_id, exc)
            attempt += 1
            await asyncio.sleep(1.5)
    return None


# -----------------------------------------------------------------------------
# MongoDB `bot_settings` Strict Mode Helpers
# -----------------------------------------------------------------------------
async def get_strict_mode() -> bool:
    """Read `strict_mode` flag from MongoDB `bot_settings` collection (default False)."""
    if db.db is None:
        return False
    doc = await db.db["bot_settings"].find_one({"_id": "global"}, {"_id": 0, "strict_mode": 1})
    return bool(doc.get("strict_mode", False)) if doc else False


async def set_strict_mode(enabled: bool) -> bool:
    """Persist `strict_mode` flag in MongoDB `bot_settings` collection."""
    if db.db is None:
        return enabled
    await db.db["bot_settings"].update_one(
        {"_id": "global"},
        {
            "$set": {
                "strict_mode": bool(enabled),
                "updated_at": datetime.now(timezone.utc),
            }
        },
        upsert=True,
    )
    return bool(enabled)


# -----------------------------------------------------------------------------
# 3. Persistent Logo Storage & Startup Restoration (Render Ephemeral Disk Fix)
# -----------------------------------------------------------------------------
async def save_persistent_logo_for_user(user_id: int, raw_image_bytes: bytes) -> str:
    """
    Normalize logo to PNG (max 300x300), save to `./logos/logo_<user_id>.png`,
    and persist its Base64 encoding inside MongoDB `pdf_presets` (`logo_base64`)
    so it survives Render container restarts.
    """
    os.makedirs(LOGOS_DIR, exist_ok=True)
    logo_path = os.path.join(LOGOS_DIR, f"logo_{user_id}.png")

    pil_img = Image.open(io.BytesIO(raw_image_bytes)).convert("RGBA")
    pil_img.thumbnail((300, 300))
    out_buf = io.BytesIO()
    pil_img.save(out_buf, format="PNG")
    pil_img.close()
    png_bytes = out_buf.getvalue()
    out_buf.close()

    with open(logo_path, "wb") as f:
        f.write(png_bytes)

    b64_str = base64.b64encode(png_bytes).decode("ascii")

    assert db.pdf_presets is not None
    await db.pdf_presets.update_one(
        {"user_id": user_id},
        {
            "$set": {
                "user_id": user_id,
                "logo_path": logo_path,
                "logo_base64": b64_str,
                "updated_at": datetime.now(timezone.utc),
            }
        },
        upsert=True,
    )
    return logo_path


async def restore_persistent_logos() -> int:
    """
    Scan MongoDB `pdf_presets` for any `logo_base64` records and restore missing
    PNG files into `./logos/` after a Render container restart.
    """
    if db.pdf_presets is None:
        return 0

    os.makedirs(LOGOS_DIR, exist_ok=True)
    restored = 0
    cursor = db.pdf_presets.find(
        {"logo_base64": {"$exists": True, "$ne": ""}},
        {"_id": 0, "user_id": 1, "logo_path": 1, "logo_base64": 1},
    )
    presets = await cursor.to_list(length=500)

    for item in presets:
        uid = item.get("user_id")
        b64_data = item.get("logo_base64", "")
        if not uid or not b64_data:
            continue
        target_path = item.get("logo_path") or os.path.join(LOGOS_DIR, f"logo_{uid}.png")
        if not os.path.exists(target_path) or os.path.getsize(target_path) == 0:
            try:
                raw_bytes = base64.b64decode(b64_data)
                with open(target_path, "wb") as f:
                    f.write(raw_bytes)
                restored += 1
            except Exception as exc:
                logger.warning("Could not restore logo for user_id=%s: %s", uid, exc)

    if restored:
        logger.info("🖼️ Restored %d persistent PDF logo(s) from MongoDB to %s.", restored, LOGOS_DIR)
    return restored


@operator_only
async def set_logo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Command `/set_logo` to upload a persistent logo saved in MongoDB Base64."""
    message = update.effective_message
    if not message:
        return ConversationHandler.END
    await message.reply_text(
        "🖼️ *Upload Persistent Brand Logo*\n\n"
        "अपना PNG या JPG लोगो भेजें। यह MongoDB में Base64 के रूप में सुरक्षित रहेगा "
        "और Render रीस्टार्ट के बाद भी अपने आप रीस्टोर हो जाएगा।\n"
        "_(रद्द करने के लिए /cancel भेजें)_",
        parse_mode="Markdown",
    )
    return ADM_STATE_UPLOAD_PERSISTENT_LOGO


async def handle_persistent_logo_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return ADM_STATE_UPLOAD_PERSISTENT_LOGO

    try:
        if message.photo:
            tg_file = await message.photo[-1].get_file()
        elif message.document and (message.document.mime_type or "").startswith("image/"):
            tg_file = await message.document.get_file()
        else:
            await message.reply_text("⚠️ कृपया एक वैध PNG या JPG इमेज भेजें।")
            return ADM_STATE_UPLOAD_PERSISTENT_LOGO

        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        saved_path = await save_persistent_logo_for_user(user.id, buf.getvalue())
        buf.close()

        await message.reply_text(
            f"✅ आपका लोगो सफलतापूर्वक सेव कर लिया गया है (`{saved_path}`) और MongoDB में बैकअप भी हो गया है!",
            parse_mode="Markdown",
        )
        return ConversationHandler.END
    except Exception as exc:
        logger.exception("Persistent logo save error: %s", exc)
        await message.reply_text(f"❌ Logo upload failed: {exc}")
        return ConversationHandler.END


# -----------------------------------------------------------------------------
# Strict Mode Gatekeeper (PTB High-Priority Pre-Handler + FastAPI Middleware)
# -----------------------------------------------------------------------------
async def strict_mode_ptb_gatekeeper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Registered in handler group -1.
    When `strict_mode` is ON in `bot_settings`, blocks unauthorized users in private chats
    from using `/start` or any private bot interaction.
    """
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.type != "private":
        return

    if await is_authorized(user.id):
        return

    if not await get_strict_mode():
        return

    from telegram.ext import ApplicationHandlerStop

    if update.callback_query:
        await update.callback_query.answer(
            "🔒 Strict Mode सक्रिय है। केवल अधिकृत यूज़र्स ही इस बॉट का उपयोग कर सकते हैं।",
            show_alert=True,
        )
    elif update.effective_message:
        await update.effective_message.reply_text(
            "🔒 *Strict Mode Active*\n"
            "यह बॉट वर्तमान में निजी (Private) मोड में है। केवल Super Admin द्वारा अनुमत यूज़र्स ही इसका उपयोग कर सकते हैं।",
            parse_mode="Markdown",
        )
    raise ApplicationHandlerStop()


@admin_router.get("/api/access_status/{user_id}")
async def check_webapp_access_status(user_id: int) -> Dict[str, Any]:
    """Check whether a user is allowed to access the Mini App under current Strict Mode."""
    strict = await get_strict_mode()
    allowed = await is_authorized(user_id) if strict else True
    return {"strict_mode": strict, "allowed": allowed}


# -----------------------------------------------------------------------------
# 1. Interactive Allowed Users Manager (`/allowed_users` — Super Admin Only)
# -----------------------------------------------------------------------------
async def _render_allowed_users_panel() -> tuple[str, InlineKeyboardMarkup]:
    operators = await db.list_operators()
    strict_on = await get_strict_mode()

    strict_badge = "🔒 ON (Private Restricted)" if strict_on else "🔓 OFF (Public Play Allowed)"
    lines = [
        "🛡️ *SUPER ADMIN — ALLOWED USERS & ACCESS CONTROL*",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"👑 *Super Admin ID:* `{config.SUPER_ADMIN_ID}`",
        f"🔐 *Strict Mode:* *{strict_badge}*",
        f"👥 *Authorized Operators ({len(operators)}):*",
        "",
    ]

    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton("➕ Allow New User", callback_data="adm_usr:add")],
        [
            InlineKeyboardButton(
                f"🔒 Strict Mode: {'ON ✅' if strict_on else 'OFF ❌'}",
                callback_data="adm_usr:toggle_strict",
            )
        ],
    ]

    if not operators:
        lines.append("_अभी कोई अतिरिक्त Operator जोड़ा नहीं गया है।_")
    else:
        for idx, op in enumerate(operators, start=1):
            uid = op["user_id"]
            label = str(op.get("label", "") or "").strip()
            added_at = op.get("added_at")
            date_str = added_at.strftime("%d %b %Y") if isinstance(added_at, datetime) else "N/A"
            display_tag = f"{uid} ({label})" if label else f"{uid}"
            lines.append(f"{idx}. `{display_tag}` • Added: _{date_str}_")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"❌ Remove {display_tag[:26]}",
                        callback_data=f"adm_usr:remove:{uid}",
                    )
                ]
            )

    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="adm_usr:refresh")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def allowed_users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Super Admin Only command `/allowed_users`."""
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    if user.id != config.SUPER_ADMIN_ID:
        await message.reply_text("🚫 यह कमांड केवल Super Admin के लिए है।")
        return

    text, kb = await _render_allowed_users_panel()
    await message.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def handle_allowed_users_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END

    if user.id != config.SUPER_ADMIN_ID:
        await query.answer("🚫 Super Admin Only!", show_alert=True)
        return ConversationHandler.END

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "add":
        await query.answer()
        await query.message.reply_text(
            "➕ *Allow New User*\n\n"
            "उस यूज़र की **Numeric Telegram User ID** भेजें (उदाहरण: `123456789`) "
            "या उस यूज़र का कोई मैसेज यहाँ **Forward** करें।\n"
            "_(आप ID के साथ नाम भी लिख सकते हैं, जैसे: `123456789 Rahul Sir`)_\n\n"
            "रद्द करने के लिए `/cancel` भेजें।",
            parse_mode="Markdown",
        )
        return ADM_STATE_AWAIT_NEW_USER

    if action == "toggle_strict":
        current = await get_strict_mode()
        new_state = await set_strict_mode(not current)
        await query.answer(f"Strict Mode {'ON 🔒' if new_state else 'OFF 🔓'}")
        text, kb = await _render_allowed_users_panel()
        try:
            await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
        except BadRequest:
            pass
        return ConversationHandler.END

    if action == "remove" and len(parts) == 3:
        target_uid = int(parts[2])
        removed = await db.remove_operator(target_uid)
        await query.answer(
            f"🗑️ User {target_uid} removed!" if removed else "⚠️ User not found.",
            show_alert=False,
        )
        text, kb = await _render_allowed_users_panel()
        try:
            await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
        except BadRequest:
            pass
        return ConversationHandler.END

    if action == "refresh":
        await query.answer("🔄 Refreshed")
        text, kb = await _render_allowed_users_panel()
        try:
            await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
        except BadRequest:
            pass
        return ConversationHandler.END

    return ConversationHandler.END


async def handle_new_allowed_user_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or user.id != config.SUPER_ADMIN_ID:
        return ConversationHandler.END

    target_id: Optional[int] = None
    label: str = ""

    # Case A: Forwarded message from target user
    if message.forward_origin:
        origin = message.forward_origin
        sender_user = getattr(origin, "sender_user", None)
        if sender_user:
            target_id = sender_user.id
            label = " ".join(
                filter(None, [sender_user.first_name, sender_user.last_name])
            ).strip()
        else:
            await message.reply_text(
                "⚠️ इस यूज़र की Forward Privacy चालू है, इसलिए ID नहीं दिख रही। कृपया सीधे Numeric User ID टाइप करें।"
            )
            return ADM_STATE_AWAIT_NEW_USER

    # Case B: Numeric User ID typed directly (optionally followed by label)
    elif message.text:
        tokens = message.text.strip().split(maxsplit=1)
        try:
            target_id = int(tokens[0])
            if len(tokens) > 1:
                label = tokens[1].strip()[:40]
        except ValueError:
            await message.reply_text(
                "⚠️ कृपया एक वैध Numeric Telegram User ID भेजें (जैसे `123456789`) या यूज़र का मैसेज Forward करें।",
                parse_mode="Markdown",
            )
            return ADM_STATE_AWAIT_NEW_USER

    if not target_id or target_id <= 0:
        await message.reply_text("⚠️ अमान्य User ID। कृपया पुनः प्रयास करें।")
        return ADM_STATE_AWAIT_NEW_USER

    if target_id == config.SUPER_ADMIN_ID:
        await message.reply_text("ℹ️ यह ID पहले से ही Super Admin है।")
        return ConversationHandler.END

    await db.add_operator(user_id=target_id, added_by=user.id)
    if label and db.authorized_operators is not None:
        await db.authorized_operators.update_one(
            {"user_id": target_id},
            {"$set": {"label": label}},
        )

    await message.reply_text(
        f"✅ यूज़र `{target_id}` {f'({label}) ' if label else ''}को Allowed Users में जोड़ दिया गया है!",
        parse_mode="Markdown",
    )
    text, kb = await _render_allowed_users_panel()
    await message.reply_text(text, parse_mode="Markdown", reply_markup=kb)
    return ConversationHandler.END


# -----------------------------------------------------------------------------
# 2. Quiz Edit & Delete Manager (`/manage_quizzes` — Allowed Users)
# -----------------------------------------------------------------------------
async def _get_manageable_quizzes(user_id: int) -> List[Dict[str, Any]]:
    assert db.quizzes is not None
    query_filter: Dict[str, Any] = {} if user_id == config.SUPER_ADMIN_ID else {"created_by": user_id}
    cursor = db.quizzes.find(
        query_filter,
        {"_id": 0, "quiz_id": 1, "title": 1, "subject": 1, "topic": 1, "questions": 1, "created_at": 1},
    ).sort("created_at", -1)
    return await cursor.to_list(length=100)


@operator_only
async def manage_quizzes_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Entry command `/manage_quizzes` for editing questions or deleting quizzes."""
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    quizzes = await _get_manageable_quizzes(user.id)
    if not quizzes:
        await message.reply_text(
            "📭 आपके द्वारा बनाया गया कोई क्विज़ नहीं मिला।\n"
            "नया क्विज़ बनाने के लिए `/create_quiz` का उपयोग करें।",
            parse_mode="Markdown",
        )
        return

    rows: List[List[InlineKeyboardButton]] = []
    for qz in quizzes:
        qid = qz["quiz_id"]
        title = str(qz.get("title", "Untitled"))[:28]
        q_cnt = len(qz.get("questions", []))
        rows.append(
            [
                InlineKeyboardButton(
                    f"⚙️ [{qid}] {title} ({q_cnt} Qs)",
                    callback_data=f"mgqz:select:{qid}",
                )
            ]
        )

    await message.reply_text(
        "🛠️ *Manage Quizzes (Edit Questions / Delete)*\n"
        "नीचे से उस क्विज़ को चुनें जिसे आप एडिट या डिलीट करना चाहते हैं:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def handle_manage_quizzes_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END

    if not await is_authorized(user.id):
        await query.answer("⛔ Unauthorized!", show_alert=True)
        return ConversationHandler.END

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    quiz_id = parts[2] if len(parts) > 2 else ""

    if action == "list":
        await query.answer()
        quizzes = await _get_manageable_quizzes(user.id)
        rows = [
            [
                InlineKeyboardButton(
                    f"⚙️ [{qz['quiz_id']}] {str(qz.get('title', ''))[:28]} ({len(qz.get('questions', []))} Qs)",
                    callback_data=f"mgqz:select:{qz['quiz_id']}",
                )
            ]
            for qz in quizzes
        ]
        await query.edit_message_text(
            "🛠️ *Manage Quizzes*\nनीचे से एक क्विज़ चुनें:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(rows) if rows else None,
        )
        return ConversationHandler.END

    if action == "select" and quiz_id:
        quiz_doc = await db.get_quiz(quiz_id)
        if not quiz_doc:
            await query.answer("❌ Quiz not found.", show_alert=True)
            return ConversationHandler.END

        if user.id != config.SUPER_ADMIN_ID and quiz_doc.get("created_by") != user.id:
            await query.answer("🚫 आप केवल अपने बनाए गए क्विज़ मैनेज कर सकते हैं।", show_alert=True)
            return ConversationHandler.END

        await query.answer()
        q_cnt = len(quiz_doc.get("questions", []))
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✏️ Edit Question", callback_data=f"mgqz:edit_q:{quiz_id}")],
                [InlineKeyboardButton("🗑️ Delete Quiz", callback_data=f"mgqz:del_ask:{quiz_id}")],
                [InlineKeyboardButton("🔙 Back to List", callback_data="mgqz:list")],
            ]
        )
        await query.edit_message_text(
            f"⚙️ *Managing Quiz:* `{quiz_id}`\n"
            f"📌 *Title:* {quiz_doc.get('title')}\n"
            f"📘 *Subject:* {quiz_doc.get('subject')} | *Topic:* {quiz_doc.get('topic')}\n"
            f"❓ *Total Questions:* {q_cnt}\n\n"
            "क्या करना चाहते हैं?",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return ConversationHandler.END

    if action == "del_ask" and quiz_id:
        await query.answer()
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Confirm Delete", callback_data=f"mgqz:del_confirm:{quiz_id}"),
                    InlineKeyboardButton("❌ Cancel", callback_data=f"mgqz:select:{quiz_id}"),
                ]
            ]
        )
        await query.edit_message_text(
            f"⚠️ *Are you sure you want to permanently delete quiz `{quiz_id}`?*\n"
            "यह क्रिया वापस नहीं ली जा सकती।",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return ConversationHandler.END

    if action == "del_confirm" and quiz_id:
        quiz_doc = await db.get_quiz(quiz_id)
        if not quiz_doc:
            await query.answer("❌ Quiz already deleted.", show_alert=True)
            return ConversationHandler.END

        if user.id != config.SUPER_ADMIN_ID and quiz_doc.get("created_by") != user.id:
            await query.answer("🚫 Unauthorized!", show_alert=True)
            return ConversationHandler.END

        assert db.quizzes is not None
        await db.quizzes.delete_one({"quiz_id": quiz_id})
        await query.answer("🗑️ Quiz deleted permanently!")
        await query.edit_message_text(
            f"🗑️ Quiz **`{quiz_id}`** को डेटाबेस से सफलतापूर्वक डिलीट कर दिया गया है।",
            parse_mode="Markdown",
        )
        return ConversationHandler.END

    if action == "edit_q" and quiz_id:
        quiz_doc = await db.get_quiz(quiz_id)
        if not quiz_doc:
            await query.answer("❌ Quiz not found.", show_alert=True)
            return ConversationHandler.END

        total_q = len(quiz_doc.get("questions", []))
        if total_q == 0:
            await query.answer("⚠️ इस क्विज़ में कोई प्रश्न नहीं है।", show_alert=True)
            return ConversationHandler.END

        context.user_data["edit_quiz_ctx"] = {"quiz_id": quiz_id}
        await query.answer()
        await query.message.reply_text(
            f"✏️ *Edit Question in `{quiz_id}`*\n\n"
            f"इस क्विज़ में कुल **{total_q}** प्रश्न हैं (1 से {total_q})।\n"
            "जिस प्रश्न को एडिट करना है, उसका **Question Number** टाइप करें (जैसे `1` या `5`):\n"
            "_(रद्द करने के लिए /cancel भेजें)_",
            parse_mode="Markdown",
        )
        return ADM_STATE_AWAIT_Q_NUM

    if action == "field" and len(parts) == 3:
        field_name = parts[2]
        edit_ctx = context.user_data.get("edit_quiz_ctx")
        if not edit_ctx:
            await query.answer("⚠️ Session expired.", show_alert=True)
            return ConversationHandler.END

        edit_ctx["field"] = field_name
        await query.answer()

        prompts = {
            "question": "📝 नया **Question Text** लिखकर भेजें:",
            "options": (
                "🔤 चारों नए विकल्प (Options) **4 अलग-अलग लाइनों** में लिखकर भेजें:\n"
                "उदाहरण:\n"
                "`नई दिल्ली`\n"
                "`मुंबई`\n"
                "`कोलकाता`\n"
                "`चेन्नई`"
            ),
            "correct": "✅ सही विकल्प चुनें (`A`, `B`, `C`, या `D` लिखें):",
            "explanation": "💡 नई **Explanation (व्याख्या)** लिखकर भेजें:",
        }
        await query.message.reply_text(prompts.get(field_name, "Enter new value:"), parse_mode="Markdown")
        return ADM_STATE_EDIT_FIELD_VALUE

    return ConversationHandler.END


async def handle_edit_question_number(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    edit_ctx = context.user_data.get("edit_quiz_ctx")
    if not message or not edit_ctx:
        return ConversationHandler.END

    quiz_id = edit_ctx["quiz_id"]
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        await message.reply_text("❌ Quiz not found.")
        return ConversationHandler.END

    questions = quiz_doc.get("questions", [])
    try:
        q_num = int((message.text or "").strip())
        if q_num < 1 or q_num > len(questions):
            raise ValueError
    except ValueError:
        await message.reply_text(f"⚠️ कृपया 1 से {len(questions)} के बीच एक वैध प्रश्न संख्या लिखें।")
        return ADM_STATE_AWAIT_Q_NUM

    q_idx = q_num - 1
    edit_ctx["q_index"] = q_idx
    q_item = questions[q_idx]
    letters = ["A", "B", "C", "D"]
    opts_preview = "\n".join(
        f"  ({letters[i]}) {opt} {'✅' if i == q_item.get('correct_index') else ''}"
        for i, opt in enumerate(q_item.get("options", [])[:4])
    )

    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📝 Question Text", callback_data="mgqz:field:question"),
                InlineKeyboardButton("🔤 All 4 Options", callback_data="mgqz:field:options"),
            ],
            [
                InlineKeyboardButton("✅ Correct Answer", callback_data="mgqz:field:correct"),
                InlineKeyboardButton("💡 Explanation", callback_data="mgqz:field:explanation"),
            ],
        ]
    )

    await message.reply_text(
        f"📋 *Question #{q_num} Preview:*\n"
        f"*Q:* {q_item.get('question')}\n"
        f"{opts_preview}\n"
        f"*Exp:* {q_item.get('explanation') or '(None)'}\n\n"
        "👇 आप इस प्रश्न का कौन-सा हिस्सा बदलना चाहते हैं?",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return ADM_STATE_SELECT_FIELD


async def handle_edit_field_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    edit_ctx = context.user_data.get("edit_quiz_ctx")
    if not message or not message.text or not edit_ctx:
        return ConversationHandler.END

    quiz_id = edit_ctx["quiz_id"]
    q_idx = edit_ctx["q_index"]
    field_name = edit_ctx["field"]
    raw_val = message.text.strip()

    assert db.quizzes is not None
    update_ops: Dict[str, Any] = {}

    if field_name == "question":
        update_ops[f"questions.{q_idx}.question"] = raw_val

    elif field_name == "options":
        lines = [ln.strip() for ln in raw_val.splitlines() if ln.strip()]
        if len(lines) != 4:
            await message.reply_text(
                "⚠️ कृपया ठीक **4 विकल्प** (हर विकल्प एक नई लाइन पर) भेजें।"
            )
            return ADM_STATE_EDIT_FIELD_VALUE
        update_ops[f"questions.{q_idx}.options"] = lines

    elif field_name == "correct":
        letter_map = {"A": 0, "B": 1, "C": 2, "D": 3, "1": 0, "2": 1, "3": 2, "4": 3}
        c_idx = letter_map.get(raw_val.upper())
        if c_idx is None:
            await message.reply_text("⚠️ कृपया `A`, `B`, `C`, या `D` में से एक लिखें।", parse_mode="Markdown")
            return ADM_STATE_EDIT_FIELD_VALUE
        update_ops[f"questions.{q_idx}.correct_index"] = c_idx

    elif field_name == "explanation":
        update_ops[f"questions.{q_idx}.explanation"] = raw_val

    await db.quizzes.update_one({"quiz_id": quiz_id}, {"$set": update_ops})
    context.user_data.pop("edit_quiz_ctx", None)

    await message.reply_text(
        f"✅ Quiz `{quiz_id}` के **Question #{q_idx + 1}** को सफलतापूर्वक अपडेट कर दिया गया है!",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


async def cancel_admin_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("edit_quiz_ctx", None)
    if update.effective_message:
        await update.effective_message.reply_text("❌ Action cancelled.")
    return ConversationHandler.END


# -----------------------------------------------------------------------------
# Master Registration Function for PTB Application
# -----------------------------------------------------------------------------
def register_admin_panel_handlers(application: Application) -> None:
    """Register Strict Mode gatekeeper, `/allowed_users`, `/manage_quizzes`, and `/set_logo`."""
    # High-priority Strict Mode gatekeeper in group -1
    application.add_handler(TypeHandler(Update, strict_mode_ptb_gatekeeper), group=-1)

    # ConversationHandler for interactive admin flows (Add User, Edit Question, Persistent Logo)
    admin_conv = ConversationHandler(
        entry_points=[
            CommandHandler("set_logo", set_logo_command),
            CallbackQueryHandler(handle_allowed_users_callbacks, pattern=r"^adm_usr:add$"),
            CallbackQueryHandler(handle_manage_quizzes_callbacks, pattern=r"^mgqz:edit_q:"),
        ],
        states={
            ADM_STATE_AWAIT_NEW_USER: [
                MessageHandler(filters.ALL & ~filters.COMMAND, handle_new_allowed_user_input),
            ],
            ADM_STATE_AWAIT_Q_NUM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_edit_question_number),
            ],
            ADM_STATE_SELECT_FIELD: [
                CallbackQueryHandler(handle_manage_quizzes_callbacks, pattern=r"^mgqz:field:"),
            ],
            ADM_STATE_EDIT_FIELD_VALUE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_edit_field_value),
            ],
            ADM_STATE_UPLOAD_PERSISTENT_LOGO: [
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_persistent_logo_upload),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_admin_conversation)],
        name="admin_panel_conversation",
        persistent=False,
        allow_reentry=True,
    )
    application.add_handler(admin_conv)

    # Standalone Commands & Non-Conversation Inline Callbacks
    application.add_handler(CommandHandler("allowed_users", allowed_users_command))
    application.add_handler(CommandHandler("manage_quizzes", manage_quizzes_command))
    application.add_handler(
        CallbackQueryHandler(
            handle_allowed_users_callbacks,
            pattern=r"^adm_usr:(toggle_strict|remove|refresh)",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            handle_manage_quizzes_callbacks,
            pattern=r"^mgqz:(list|select|del_ask|del_confirm)",
        )
    )
