"""
config.py
Strict environment-driven configuration, global constants, and dynamic AI model
fallback chains for the Telegram Quiz Bot & CBT Mini App.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Tuple

from dotenv import load_dotenv

# Load .env file if present (ignored safely in Docker/cloud platforms where env vars are injected)
load_dotenv(override=False)

logger = logging.getLogger(__name__)


class ConfigurationError(RuntimeError):
    """Raised when required environment variables are missing or malformed."""


def _parse_csv_tuple(env_key: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
    """Parse a comma-separated env variable into a deduplicated tuple of model IDs."""
    raw = os.getenv(env_key, "").strip()
    if not raw:
        return default
    seen: list[str] = []
    for item in raw.split(","):
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return tuple(seen) if seen else default


def _parse_int(env_key: str, default: int | None = None, *, required: bool = False) -> int:
    """Strictly parse an integer environment variable."""
    raw = os.getenv(env_key, "").strip()
    if not raw:
        if required or default is None:
            raise ConfigurationError(f"Missing required integer environment variable: {env_key}")
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"Environment variable {env_key} must be a valid integer, got: {raw!r}") from exc


def _parse_bool(env_key: str, default: bool = False) -> bool:
    """Parse a boolean environment variable."""
    raw = os.getenv(env_key, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


# Default 2026 AI Model Fallback Chains (overridable via env vars or MongoDB bot_settings)
DEFAULT_GEMINI_MODELS: Tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
)

DEFAULT_GROQ_MODELS: Tuple[str, ...] = (
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
)


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable runtime settings loaded strictly from Environment Variables."""

    # --- Required Core Secrets ---
    BOT_TOKEN: str
    OWNER_ID: int
    MONGO_URL: str

    # --- AI & OCR API Keys (Strictly from Env) ---
    GEMINI_API_KEY: str
    GROQ_API_KEY: str
    OCR_API_KEY: str

    # --- Mini App & Server Networking ---
    WEBAPP_URL: str
    MONGO_DB_NAME: str = "telegram_cbt_quiz_bot"
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    LOG_LEVEL: str = "INFO"

    # --- Optional Webhook Mode (leave empty for polling + FastAPI web server) ---
    WEBHOOK_URL: str = ""
    WEBHOOK_SECRET: str = ""

    # --- Dynamic AI Model Fallback Chains ---
    GEMINI_MODEL_CHAIN: Tuple[str, ...] = field(default=DEFAULT_GEMINI_MODELS)
    GROQ_MODEL_CHAIN: Tuple[str, ...] = field(default=DEFAULT_GROQ_MODELS)

    # --- Global Operational Limits ---
    MAX_TELEGRAM_FILE_MB: int = 20
    AUTO_PAUSE_MISSED_LIMIT: int = 4
    DEFAULT_QUESTION_TIMER_SEC: int = 30
    DEFAULT_NEGATIVE_MARKING: float = 0.0
    PROTECT_CONTENT_DEFAULT: bool = True
    HTTP_TIMEOUT_SEC: float = 45.0
    AI_TIMEOUT_SEC: float = 60.0
    WEBAPP_INITDATA_MAX_AGE_SEC: int = 86400  # 24 hours

    # --- Paths ---
    BASE_DIR: Path = field(default_factory=lambda: Path(__file__).resolve().parent)
    TMP_DIR: Path = field(default_factory=lambda: Path(__file__).resolve().parent / "tmp_files")

    @property
    def MAX_TELEGRAM_FILE_BYTES(self) -> int:
        return self.MAX_TELEGRAM_FILE_MB * 1024 * 1024

    def validate(self) -> None:
        """Validate critical secrets and directory readiness at application startup."""
        missing: list[str] = []
        if not self.BOT_TOKEN:
            missing.append("BOT_TOKEN")
        if self.OWNER_ID <= 0:
            missing.append("OWNER_ID (must be a positive Telegram user ID)")
        if not self.MONGO_URL:
            missing.append("MONGO_URL")

        if missing:
            raise ConfigurationError(
                "Missing or invalid critical environment variables: " + ", ".join(missing)
            )

        if not self.GEMINI_API_KEY and not self.GROQ_API_KEY:
            logger.warning(
                "Neither GEMINI_API_KEY nor GROQ_API_KEY is set. AI quiz generation will be disabled."
            )

        if self.WEBAPP_URL and not self.WEBAPP_URL.startswith("https://"):
            logger.warning(
                "WEBAPP_URL (%s) does not start with https:// — Telegram Mini Apps require HTTPS.",
                self.WEBAPP_URL,
            )

        self.TMP_DIR.mkdir(parents=True, exist_ok=True)

    def safe_summary(self) -> dict[str, object]:
        """Return a non-sensitive diagnostic dictionary safe for startup logs."""
        return {
            "owner_id": self.OWNER_ID,
            "mongo_db_name": self.MONGO_DB_NAME,
            "bot_token_set": bool(self.BOT_TOKEN),
            "gemini_key_set": bool(self.GEMINI_API_KEY),
            "groq_key_set": bool(self.GROQ_API_KEY),
            "ocr_key_set": bool(self.OCR_API_KEY),
            "webapp_url": self.WEBAPP_URL or "(not set)",
            "gemini_model_chain": list(self.GEMINI_MODEL_CHAIN),
            "groq_model_chain": list(self.GROQ_MODEL_CHAIN),
            "max_telegram_file_mb": self.MAX_TELEGRAM_FILE_MB,
            "auto_pause_missed_limit": self.AUTO_PAUSE_MISSED_LIMIT,
            "host": self.HOST,
            "port": self.PORT,
        }


def load_settings() -> Settings:
    """Build the immutable Settings object from current environment variables."""
    owner_raw = os.getenv("OWNER_ID", "").strip()
    owner_id = 0
    if owner_raw:
        try:
            owner_id = int(owner_raw)
        except ValueError as exc:
            raise ConfigurationError(f"OWNER_ID must be a numeric Telegram user ID, got: {owner_raw!r}") from exc

    webapp_url = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
    webhook_url = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")

    return Settings(
        BOT_TOKEN=os.getenv("BOT_TOKEN", "").strip(),
        OWNER_ID=owner_id,
        MONGO_URL=os.getenv("MONGO_URL", "").strip(),
        GEMINI_API_KEY=os.getenv("GEMINI_API_KEY", "").strip(),
        GROQ_API_KEY=os.getenv("GROQ_API_KEY", "").strip(),
        OCR_API_KEY=os.getenv("OCR_API_KEY", "").strip(),
        WEBAPP_URL=webapp_url,
        MONGO_DB_NAME=os.getenv("MONGO_DB_NAME", "telegram_cbt_quiz_bot").strip() or "telegram_cbt_quiz_bot",
        HOST=os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0",
        PORT=_parse_int("PORT", default=8000),
        LOG_LEVEL=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        WEBHOOK_URL=webhook_url,
        WEBHOOK_SECRET=os.getenv("WEBHOOK_SECRET", "").strip(),
        GEMINI_MODEL_CHAIN=_parse_csv_tuple("GEMINI_MODEL_CHAIN", DEFAULT_GEMINI_MODELS),
        GROQ_MODEL_CHAIN=_parse_csv_tuple("GROQ_MODEL_CHAIN", DEFAULT_GROQ_MODELS),
        MAX_TELEGRAM_FILE_MB=_parse_int("MAX_TELEGRAM_FILE_MB", default=20),
        AUTO_PAUSE_MISSED_LIMIT=_parse_int("AUTO_PAUSE_MISSED_LIMIT", default=4),
        DEFAULT_QUESTION_TIMER_SEC=_parse_int("DEFAULT_QUESTION_TIMER_SEC", default=30),
        PROTECT_CONTENT_DEFAULT=_parse_bool("PROTECT_CONTENT_DEFAULT", default=True),
    )


# Module-level singleton imported by all other modules
settings: Settings = load_settings()

# Convenience re-exports for direct constant imports
MAX_TELEGRAM_FILE_MB: int = settings.MAX_TELEGRAM_FILE_MB
MAX_TELEGRAM_FILE_BYTES: int = settings.MAX_TELEGRAM_FILE_BYTES
AUTO_PAUSE_MISSED_LIMIT: int = settings.AUTO_PAUSE_MISSED_LIMIT
