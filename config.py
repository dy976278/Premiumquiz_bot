# -*- coding: utf-8 -*-
"""
Configuration loader for the Telegram Quiz Bot.
Validates required environment variables and configures UTF-8 logging.
"""

import logging
import os
import sys
from typing import Optional
from dotenv import load_dotenv

# Ensure stdout/stderr handle UTF-8 (Devanagari, Emojis) cleanly on all platforms
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# Configure structured logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("quiz_bot.config")

# Load .env file if present (for local development; Render injects env vars directly)
load_dotenv(encoding="utf-8")


class ConfigError(Exception):
    """Raised when a mandatory configuration variable is missing or invalid."""


def _get_required_str(key: str) -> str:
    value = os.getenv(key, "").strip()
    if not value:
        logger.critical(f"❌ Missing required environment variable: {key}")
        raise ConfigError(f"Environment variable '{key}' is required but not set.")
    return value


def _get_optional_str(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _get_required_int(key: str) -> int:
    raw_value = _get_required_str(key)
    try:
        return int(raw_value)
    except ValueError as exc:
        logger.critical(f"❌ Environment variable {key} must be an integer, got: '{raw_value}'")
        raise ConfigError(f"Environment variable '{key}' must be a valid integer.") from exc


def _get_optional_int(key: str, default: int) -> int:
    raw_value = os.getenv(key, "").strip()
    if not raw_value:
        return default
    try:
        return int(raw_value)
    except ValueError:
        logger.warning(f"⚠️ Invalid integer for {key} ('{raw_value}'). Falling back to default: {default}")
        return default


class Settings:
    """Application settings container."""

    def __init__(self) -> None:
        self.BOT_TOKEN: str = _get_required_str("BOT_TOKEN")
        self.MONGO_URL: str = _get_required_str("MONGO_URL")
        self.SUPER_ADMIN_ID: int = _get_required_int("SUPER_ADMIN_ID")

        self.GEMINI_API_KEY: Optional[str] = _get_optional_str("GEMINI_API_KEY") or None
        if not self.GEMINI_API_KEY:
            logger.warning("⚠️ GEMINI_API_KEY is not set. AI quiz extraction features will be disabled.")

        self.WEBAPP_URL: str = _get_optional_str("WEBAPP_URL", "").rstrip("/")
        if not self.WEBAPP_URL:
            logger.warning("⚠️ WEBAPP_URL is not set. Webhook / Mini-App URLs will require manual setup.")

        self.PORT: int = _get_optional_int("PORT", 10000)
        self.DB_NAME: str = _get_optional_str("DB_NAME", "telegram_quiz_bot")

        logger.info(
            "✅ Configuration loaded successfully | SUPER_ADMIN_ID=%s | PORT=%s | DB=%s",
            self.SUPER_ADMIN_ID,
            self.PORT,
            self.DB_NAME,
        )


try:
    config = Settings()
except ConfigError as err:
    logger.critical("🛑 Startup aborted due to configuration error: %s", err)
    sys.exit(1)
