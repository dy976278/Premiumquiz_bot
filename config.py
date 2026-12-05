# -*- coding: utf-8 -*-
"""
Configuration loader for the Telegram Quiz Bot & CBT Mini App.
Loads environment variables safely, parses comma-separated ALLOWED_USERS into set[int],
and configures UTF-8 logging for Hindi (Devanagari), English, and Unicode Emojis.
"""

import logging
import os
import sys
from typing import Optional, Set
from dotenv import load_dotenv

# Ensure stdout/stderr handle UTF-8 (Devanagari, Emojis) cleanly across environments
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# Configure structured UTF-8 logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("quiz_bot.config")

# Load .env if present (local development; Render injects environment variables directly)
load_dotenv(encoding="utf-8")


class ConfigError(Exception):
    """Raised when a mandatory environment variable is missing or invalid."""


def _get_required_str(key: str) -> str:
    value = os.getenv(key, "").strip()
    if not value:
        logger.critical("❌ Missing required environment variable: %s", key)
        raise ConfigError(f"Environment variable '{key}' is required but not set.")
    return value


def _get_optional_str(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _get_optional_int(key: str, default: int) -> int:
    raw_value = os.getenv(key, "").strip()
    if not raw_value:
        return default
    try:
        return int(raw_value)
    except ValueError:
        logger.warning(
            "⚠️ Invalid integer for %s ('%s'). Falling back to default: %s",
            key,
            raw_value,
            default,
        )
        return default


def _parse_int_set(raw_csv: str, var_name: str = "ALLOWED_USERS") -> Set[int]:
    """
    Safely parse a comma-separated string of Telegram user IDs into a set[int].
    Example: "123456, 789012 , " -> {123456, 789012}
    """
    parsed_ids: Set[int] = set()
    if not raw_csv:
        return parsed_ids

    for token in raw_csv.split(","):
        cleaned = token.strip()
        if not cleaned:
            continue
        try:
            uid = int(cleaned)
            if uid > 0:
                parsed_ids.add(uid)
            else:
                logger.warning("⚠️ Ignoring non-positive user ID in %s: '%s'", var_name, cleaned)
        except ValueError:
            logger.warning("⚠️ Ignoring invalid non-integer ID in %s: '%s'", var_name, cleaned)

    return parsed_ids


class Settings:
    """Application settings container."""

    def __init__(self) -> None:
        self.BOT_TOKEN: str = _get_required_str("BOT_TOKEN")
        self.MONGO_URL: str = _get_required_str("MONGO_URL")

        self.SUPER_ADMIN_ID: int = _get_optional_int("SUPER_ADMIN_ID", 0)
        if self.SUPER_ADMIN_ID == 0:
            logger.warning(
                "⚠️ SUPER_ADMIN_ID is 0 or not set. Super Admin commands will be inaccessible until configured."
            )

        self.ALLOWED_USERS: Set[int] = _parse_int_set(
            _get_optional_str("ALLOWED_USERS", ""), "ALLOWED_USERS"
        )

        self.GEMINI_API_KEY: Optional[str] = _get_optional_str("GEMINI_API_KEY") or None
        if not self.GEMINI_API_KEY:
            logger.warning("⚠️ GEMINI_API_KEY is not set. AI quiz creation/extraction features will be disabled.")

        self.WEBAPP_URL: str = _get_optional_str("WEBAPP_URL", "").rstrip("/")
        if not self.WEBAPP_URL:
            logger.warning("⚠️ WEBAPP_URL is not set. Telegram Mini App WebAppInfo buttons will be hidden.")

        self.PORT: int = _get_optional_int("PORT", 10000)
        self.DB_NAME: str = _get_optional_str("DB_NAME", "telegram_quiz_bot")

        logger.info(
            "✅ Configuration loaded | SUPER_ADMIN_ID=%s | ENV_ALLOWED_USERS=%d | PORT=%s | DB=%s",
            self.SUPER_ADMIN_ID,
            len(self.ALLOWED_USERS),
            self.PORT,
            self.DB_NAME,
        )


try:
    config = Settings()
except ConfigError as err:
    logger.critical("🛑 Startup aborted due to configuration error: %s", err)
    sys.exit(1)
