# -*- coding: utf-8 -*-
"""
Strict Role-Based Access Control (RBAC) for the Telegram Quiz Bot.
Protects operator commands and provides Super Admin commands for managing operators.
"""

import functools
import logging
from typing import Any, Callable, Coroutine, Optional

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

from config import config
from database import db

logger = logging.getLogger("quiz_bot.auth")

UNAUTHORIZED_MSG = (
    "⛔ आपको इस बॉट को ऑपरेट करने की अनुमति नहीं है।\n"
    "You are not authorized to operate this bot."
)

SUPER_ADMIN_ONLY_MSG = (
    "🚫 यह कमांड केवल Super Admin के लिए आरक्षित है।\n"
    "This command is restricted strictly to the Super Admin."
)


async def is_authorized(user_id: Optional[int]) -> bool:
    """
    Verify if a Telegram user_id is authorized to operate the bot.
    Returns True ONLY if user_id == SUPER_ADMIN_ID OR user_id exists in authorized_operators.
    """
    if user_id is None:
        return False
    if user_id == config.SUPER_ADMIN_ID:
        return True
    return await db.is_operator_in_db(user_id)


def operator_only(
    func: Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, Any]]
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, Any]]:
    """
    Decorator for python-telegram-bot handlers.
    Blocks execution and replies politely if the caller is not an authorized operator.
    """

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> Any:
        user = update.effective_user
        user_id = user.id if user else None

        if not await is_authorized(user_id):
            logger.warning(
                "Unauthorized access attempt by user_id=%s (username=%s) on handler=%s",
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
                await update.effective_message.reply_text(UNAUTHORIZED_MSG)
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
    Handler for `/add_operator <user_id>`.
    Restricted strictly to SUPER_ADMIN_ID.
    """
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    if user.id != config.SUPER_ADMIN_ID:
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

    if target_id == config.SUPER_ADMIN_ID:
        await message.reply_text("ℹ️ यह User ID पहले से ही Super Admin है।")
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
            f"ℹ️ यूज़र `{target_id}` पहले से ही Authorized Operator है।",
            parse_mode="Markdown",
        )


async def remove_operator_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handler for `/remove_operator <user_id>`.
    Restricted strictly to SUPER_ADMIN_ID.
    """
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    if user.id != config.SUPER_ADMIN_ID:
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

    if target_id == config.SUPER_ADMIN_ID:
        await message.reply_text("🚫 Super Admin को हटाया नहीं जा सकता।")
        return

    removed = await db.remove_operator(user_id=target_id)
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
    """Register Super Admin operator management commands onto the PTB Application."""
    application.add_handler(CommandHandler("add_operator", add_operator_command))
    application.add_handler(CommandHandler("remove_operator", remove_operator_command))
