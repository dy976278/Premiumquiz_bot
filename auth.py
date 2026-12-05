# -*- coding: utf-8 -*-
"""
Hybrid Role-Based Access Control (RBAC) for the Telegram Quiz Bot & CBT Mini App.
Combines:
  - `config.SUPER_ADMIN_ID` (Supreme owner)
  - `config.ALLOWED_USERS` (Environment-configured static allowlist set[int])
  - MongoDB `authorized_operators` (Dynamic allowlist managed via `/allowed_users` or CLI commands)
  - MongoDB `bot_settings` (`strict_mode` toggle for private bot/Mini App access)
"""

import functools
import logging
from typing import Any, Callable, Coroutine, Optional

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

from config import config
from database import db, get_strict_mode

logger = logging.getLogger("quiz_bot.auth")

UNAUTHORIZED_OPERATOR_MSG = (
    "⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।\n"
    "You are not authorized to operate this bot."
)

STRICT_MODE_BLOCK_MSG = (
    "🔒 *Private Bot — Access Restricted*\n"
    "इस बॉट में वर्तमान में Strict Mode चालू है। केवल Super Admin द्वारा अनुमत यूज़र्स ही इसका उपयोग कर सकते हैं।\n"
    "_(This bot is currently in private mode. Contact the Super Admin for access.)_"
)

SUPER_ADMIN_ONLY_MSG = (
    "🚫 यह कमांड केवल Super Admin के लिए आरक्षित है।\n"
    "This command is restricted strictly to the Super Admin."
)


def is_super_admin(user_id: Optional[int]) -> bool:
    """Return True ONLY if `user_id` matches `config.SUPER_ADMIN_ID` (and is non-zero)."""
    if user_id is None or config.SUPER_ADMIN_ID == 0:
        return False
    return user_id == config.SUPER_ADMIN_ID


async def is_authorized(user_id: Optional[int]) -> bool:
    """
    Hybrid authorization check:
      1. `is_super_admin(user_id)`
      2. `user_id in config.ALLOWED_USERS` (env var)
      3. `user_id` exists in MongoDB `authorized_operators`
    """
    if user_id is None or user_id <= 0:
        return False
    if is_super_admin(user_id):
        return True
    if user_id in config.ALLOWED_USERS:
        return True
    return await db.is_operator_in_db(user_id)


def operator_only(
    func: Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, Any]]
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, Any]]:
    """
    Decorator for operator-restricted handlers (creating, editing, deleting, scheduling,
    starting/pausing/stopping quizzes, or editing PDF branding presets).
    """

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> Any:
        user = update.effective_user
        user_id = user.id if user else None

        if not await is_authorized(user_id):
            logger.warning(
                "Unauthorized operator action blocked | user_id=%s | username=%s | handler=%s",
                user_id,
                user.username if user else "unknown",
                func.__name__,
            )
            if update.callback_query:
                await update.callback_query.answer(
                    text="⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।",
                    show_alert=True,
                )
            elif update.effective_message:
                await update.effective_message.reply_text(UNAUTHORIZED_OPERATOR_MSG)
            return None

        return await func(update, context, *args, **kwargs)

    return wrapper


def strict_access_check(
    func: Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, Any]]
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, Any]]:
    """
    Decorator for general participant commands (such as `/start`, `/my_quizzes`, `/revise`).
    - When `strict_mode` is True in MongoDB `bot_settings`: blocks anyone who is not
      an authorized operator / Super Admin.
    - When `strict_mode` is False: allows normal participants to proceed.
    """

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> Any:
        user = update.effective_user
        user_id = user.id if user else None

        if await get_strict_mode():
            if not await is_authorized(user_id):
                logger.info(
                    "Strict Mode blocked non-allowed user_id=%s on handler=%s",
                    user_id,
                    func.__name__,
                )
                if update.callback_query:
                    await update.callback_query.answer(
                        text="🔒 Strict Mode सक्रिय है। केवल अनुमत यूज़र्स ही इसका उपयोग कर सकते हैं।",
                        show_alert=True,
                    )
                elif update.effective_message:
                    await update.effective_message.reply_text(
                        STRICT_MODE_BLOCK_MSG,
                        parse_mode="Markdown",
                    )
                return None

        return await func(update, context, *args, **kwargs)

    return wrapper


def _parse_target_user_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[int]:
    """
    Extract target user_id either from command arguments (`/cmd 123456789`)
    or from a replied-to message.
    """
    if context.args and len(context.args) >= 1:
        raw_id = context.args[0].strip()
        try:
            return int(raw_id)
        except ValueError:
            return None

    if update.effective_message and update.effective_message.reply_to_message:
        replied_user = update.effective_message.reply_to_message.from_user
        if replied_user:
            return replied_user.id

    return None


async def add_operator_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    CLI fallback handler for `/add_operator <user_id>`.
    Restricted strictly to `SUPER_ADMIN_ID`.
    """
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    if not is_super_admin(user.id):
        logger.warning("Non-super-admin user_id=%s tried to run /add_operator", user.id)
        await message.reply_text(SUPER_ADMIN_ONLY_MSG)
        return

    target_id = _parse_target_user_id(update, context)
    if target_id is None or target_id <= 0:
        await message.reply_text(
            "⚠️ कृपया सही User ID दें या किसी यूज़र के मैसेज पर रिप्लाई करें।\n"
            "Usage: `/add_operator <user_id>`",
            parse_mode="Markdown",
        )
        return

    if is_super_admin(target_id):
        await message.reply_text("ℹ️ यह User ID पहले से ही Super Admin है।")
        return

    if target_id in config.ALLOWED_USERS:
        await message.reply_text(
            f"ℹ️ यूज़र `{target_id}` पहले से ही Environment Variable (`ALLOWED_USERS`) में शामिल है।",
            parse_mode="Markdown",
        )
        return

    newly_added = await db.add_operator(user_id=target_id, added_by=user.id)
    if newly_added:
        logger.info("Super Admin %s added operator %s", user.id, target_id)
        await message.reply_text(
            f"✅ यूज़र `{target_id}` को सफलतापूर्वक Operator जोड़ दिया गया है।",
            parse_mode="Markdown",
        )
    else:
        await message.reply_text(
            f"ℹ️ यूज़र `{target_id}` पहले से ही MongoDB Authorized Operator सूची में है।",
            parse_mode="Markdown",
        )


async def remove_operator_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    CLI fallback handler for `/remove_operator <user_id>`.
    Restricted strictly to `SUPER_ADMIN_ID`.
    """
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    if not is_super_admin(user.id):
        logger.warning("Non-super-admin user_id=%s tried to run /remove_operator", user.id)
        await message.reply_text(SUPER_ADMIN_ONLY_MSG)
        return

    target_id = _parse_target_user_id(update, context)
    if target_id is None or target_id <= 0:
        await message.reply_text(
            "⚠️ कृपया सही User ID दें या किसी यूज़र के मैसेज पर रिप्लाई करें।\n"
            "Usage: `/remove_operator <user_id>`",
            parse_mode="Markdown",
        )
        return

    if is_super_admin(target_id):
        await message.reply_text("🚫 Super Admin को हटाया नहीं जा सकता।")
        return

    removed = await db.remove_operator(user_id=target_id)
    if target_id in config.ALLOWED_USERS:
        note = (
            f"\n⚠️ *ध्यान दें:* यूज़र `{target_id}` Render के Environment Variable `ALLOWED_USERS` में हार्डकोड है। "
            "इसे पूरी तरह हटाने के लिए Render Dashboard → Environment से भी हटाएँ।"
        )
        if removed:
            await message.reply_text(
                f"🗑️ यूज़र `{target_id}` को MongoDB से हटा दिया गया है।{note}",
                parse_mode="Markdown",
            )
        else:
            await message.reply_text(
                f"ℹ️ यूज़र `{target_id}` MongoDB में नहीं था, लेकिन यह `ALLOWED_USERS` env में मौजूद है।{note}",
                parse_mode="Markdown",
            )
        return

    if removed:
        logger.info("Super Admin %s removed operator %s", user.id, target_id)
        await message.reply_text(
            f"🗑️ यूज़र `{target_id}` को Operator सूची से हटा दिया गया है।",
            parse_mode="Markdown",
        )
    else:
        await message.reply_text(
            f"⚠️ यूज़र `{target_id}` Operator सूची में नहीं मिला।",
            parse_mode="Markdown",
        )


def register_auth_handlers(application: Any) -> None:
    """Register Super Admin CLI operator management commands onto the PTB Application."""
    application.add_handler(CommandHandler("add_operator", add_operator_command))
    application.add_handler(CommandHandler("remove_operator", remove_operator_command))
