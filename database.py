"""
database.py
Production-ready PyMongo Native Async (AsyncMongoClient) database layer.

Collections:
  1. authorized_users  - Strict Owner + Owner-approved user allowlist
  2. operators         - Limited Operator Access allowlist with fast in-memory cache
  3. quizzes           - Quiz metadata, settings, and normalized MCQ arrays
  4. pdf_presets       - Owner's custom WeasyPrint branding presets, layout type & hex colors
  5. user_attempts     - Per-user quiz scores, timing, accuracy & wrong/skipped list
  6. bot_settings      - Singleton runtime AI model overrides & protect_content toggle
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import certifi
from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

from config import settings

if TYPE_CHECKING:
    from pymongo.asynchronous.collection import AsyncCollection
    from pymongo.asynchronous.database import AsyncDatabase

logger = logging.getLogger(__name__)

HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

DEFAULT_PDF_COLORS: dict[str, str] = {
    "header_color": "#1E3A8A",
    "title_color": "#0F172A",
    "watermark_color": "#CBD5E1",
    "footer_color": "#475569",
    "question_color": "#111827",
    "option_color": "#334155",
    "answer_color": "#15803D",
    "accent_color": "#2563EB",
    "page_bg_color": "#FFFFFF",
}

DEFAULT_PDF_LAYOUT_TYPE = "inline_full"
VALID_PDF_LAYOUT_TYPES: tuple[str, ...] = (
    "test_series",
    "highlight_only",
    "inline_full",
    "two_column_split",
)

GLOBAL_SETTINGS_DOC_ID = "global_settings"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _generate_short_id(prefix: str, nbytes: int = 4) -> str:
    """Generate a URL-safe, collision-resistant uppercase ID (e.g., QZ-A1B2C3D4)."""
    return f"{prefix}-{secrets.token_hex(nbytes).upper()}"


def _clean_doc(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip internal MongoDB _id to keep documents JSON-serializable for FastAPI/PTB."""
    if doc is None:
        return None
    cleaned = dict(doc)
    cleaned.pop("_id", None)
    return cleaned


def _validate_hex_color(value: str | None, fallback: str) -> str:
    """Return a validated uppercase hex color string or safe fallback."""
    if not value or not isinstance(value, str):
        return fallback
    candidate = value.strip()
    if not candidate.startswith("#"):
        candidate = f"#{candidate}"
    if HEX_COLOR_RE.match(candidate):
        return candidate.upper()
    return fallback


def _sanitize_colors(colors: dict[str, Any] | None) -> dict[str, str]:
    """Validate and merge user-provided hex color overrides with defaults."""
    merged = dict(DEFAULT_PDF_COLORS)
    if not colors or not isinstance(colors, dict):
        return merged
    for key, default_val in DEFAULT_PDF_COLORS.items():
        if key in colors:
            merged[key] = _validate_hex_color(colors.get(key), default_val)
    return merged


def _sanitize_pdf_layout_type(value: str | None) -> str:
    """Validate pdf_layout_type with 100% backward-compatible default ('inline_full')."""
    if not value or not isinstance(value, str):
        return DEFAULT_PDF_LAYOUT_TYPE
    candidate = value.strip().lower()
    return candidate if candidate in VALID_PDF_LAYOUT_TYPES else DEFAULT_PDF_LAYOUT_TYPE


def _normalize_preset_doc(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Ensure legacy MongoDB pdf_presets documents always expose pdf_layout_type safely."""
    cleaned = _clean_doc(doc)
    if cleaned is None:
        return None
    cleaned["pdf_layout_type"] = _sanitize_pdf_layout_type(cleaned.get("pdf_layout_type", DEFAULT_PDF_LAYOUT_TYPE))
    cleaned["colors"] = _sanitize_colors(cleaned.get("colors"))
    return cleaned


def _normalize_questions(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Validate and normalize every MCQ item before persistence so live polls,
    CBT Mini App, and WeasyPrint PDFs always receive a uniform structure.
    """
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(questions, start=1):
        if not isinstance(raw, dict):
            continue
        q_text = str(raw.get("question", "")).strip()
        raw_options = raw.get("options") or []
        options = [str(opt).strip() for opt in raw_options if str(opt).strip()]
        if not q_text or len(options) < 2:
            continue

        # Telegram quiz polls support max 10 options; keep safe bounds
        options = options[:10]

        try:
            correct_idx = int(raw.get("correct_index", 0))
        except (TypeError, ValueError):
            correct_idx = 0
        if correct_idx < 0 or correct_idx >= len(options):
            correct_idx = 0

        q_id = str(raw.get("q_id") or f"Q{idx:03d}_{secrets.token_hex(3).upper()}").strip()
        explanation = str(raw.get("explanation", "")).strip()
        explanation_en = str(raw.get("explanation_en", "")).strip() or explanation
        explanation_hi = str(raw.get("explanation_hi", "")).strip()

        normalized.append(
            {
                "q_id": q_id,
                "question": q_text,
                "options": options,
                "correct_index": correct_idx,
                "explanation": explanation,
                "explanation_en": explanation_en,
                "explanation_hi": explanation_hi,
                "subject": str(raw.get("subject", "")).strip(),
                "topic": str(raw.get("topic", "")).strip(),
            }
        )
    return normalized


class Database:
    """
    Asynchronous MongoDB repository powered by PyMongo's native AsyncMongoClient.
    Instantiate once per event loop and connect during application startup.
    """

    def __init__(self) -> None:
        self._client: AsyncMongoClient[dict[str, Any]] | None = None
        self._db: AsyncDatabase[dict[str, Any]] | None = None
        self._operator_cache: set[int] = set()
        self._operator_cache_loaded: bool = False

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._db is not None

    def _require_db(self) -> AsyncDatabase[dict[str, Any]]:
        if self._db is None:
            raise RuntimeError("Database is not connected. Call `await db.connect()` first.")
        return self._db

    @property
    def authorized_users(self) -> AsyncCollection[dict[str, Any]]:
        return self._require_db()["authorized_users"]

    @property
    def operators(self) -> AsyncCollection[dict[str, Any]]:
        return self._require_db()["operators"]

    @property
    def quizzes(self) -> AsyncCollection[dict[str, Any]]:
        return self._require_db()["quizzes"]

    @property
    def pdf_presets(self) -> AsyncCollection[dict[str, Any]]:
        return self._require_db()["pdf_presets"]

    @property
    def user_attempts(self) -> AsyncCollection[dict[str, Any]]:
        return self._require_db()["user_attempts"]

    @property
    def bot_settings(self) -> AsyncCollection[dict[str, Any]]:
        return self._require_db()["bot_settings"]

    # =========================================================================
    # LIFECYCLE & INDEXING
    # =========================================================================

    async def connect(self) -> None:
        """Establish AsyncMongoClient pool, verify ping, create indexes, seed defaults, and warm operator cache."""
        if self._client is not None:
            return

        mongo_url = settings.MONGO_URL
        client_kwargs: dict[str, Any] = {
            "maxPoolSize": 50,
            "minPoolSize": 5,
            "serverSelectionTimeoutMS": 10000,
            "connectTimeoutMS": 10000,
            "socketTimeoutMS": 30000,
            "retryWrites": True,
            "tz_aware": True,
        }

        if mongo_url.startswith("mongodb+srv://") or "tls=true" in mongo_url.lower() or "ssl=true" in mongo_url.lower():
            client_kwargs["tlsCAFile"] = certifi.where()

        self._client = AsyncMongoClient(mongo_url, **client_kwargs)
        self._db = self._client[settings.MONGO_DB_NAME]

        await self._client.admin.command("ping")
        logger.info("Connected to MongoDB database '%s' via PyMongo Native Async.", settings.MONGO_DB_NAME)

        await self.ensure_indexes()
        await self._seed_defaults()
        await self._load_operator_cache()

    async def close(self) -> None:
        """Cleanly close the AsyncMongoClient connection pool and reset in-memory caches."""
        self._operator_cache.clear()
        self._operator_cache_loaded = False
        if self._client is not None:
            await self._client.close()
            self._client = None
            self._db = None
            logger.info("MongoDB AsyncMongoClient connection closed.")

    async def health_check(self) -> bool:
        """Lightweight liveness check used by FastAPI /health endpoint."""
        if self._client is None:
            return False
        try:
            await self._client.admin.command("ping")
            return True
        except PyMongoError as exc:
            logger.error("MongoDB health check failed: %s", exc)
            return False

    async def ensure_indexes(self) -> None:
        """Provision idempotent indexes for fast lookups and data integrity."""
        # 1. authorized_users
        await self.authorized_users.create_index([("user_id", ASCENDING)], unique=True, name="uid_unique")
        await self.authorized_users.create_index([("is_active", ASCENDING)], name="active_users_idx")

        # 2. operators (Limited Operator Access System)
        await self.operators.create_index([("user_id", ASCENDING)], unique=True, name="operator_uid_unique")
        await self.operators.create_index([("added_at", ASCENDING)], name="operator_added_at_idx")

        # 3. quizzes
        await self.quizzes.create_index([("quiz_id", ASCENDING)], unique=True, name="quiz_id_unique")
        await self.quizzes.create_index([("creator_id", ASCENDING), ("created_at", DESCENDING)], name="creator_recent_idx")
        await self.quizzes.create_index([("subject", ASCENDING), ("topic", ASCENDING)], name="subject_topic_idx")
        await self.quizzes.create_index([("created_at", DESCENDING)], name="quiz_created_idx")

        # 4. pdf_presets
        await self.pdf_presets.create_index([("preset_id", ASCENDING)], unique=True, name="preset_id_unique")
        await self.pdf_presets.create_index(
            [("owner_id", ASCENDING), ("name", ASCENDING)],
            unique=True,
            name="owner_preset_name_unique",
        )
        await self.pdf_presets.create_index([("owner_id", ASCENDING), ("is_default", DESCENDING)], name="owner_default_idx")

        # 5. user_attempts
        await self.user_attempts.create_index([("attempt_id", ASCENDING)], unique=True, name="attempt_id_unique")
        await self.user_attempts.create_index(
            [("user_id", ASCENDING), ("quiz_id", ASCENDING), ("created_at", DESCENDING)],
            name="user_quiz_attempts_idx",
        )
        await self.user_attempts.create_index(
            [("quiz_id", ASCENDING), ("final_score", DESCENDING), ("avg_time_sec", ASCENDING)],
            name="quiz_leaderboard_idx",
        )

    async def _seed_defaults(self) -> None:
        """Ensure OWNER_ID, global bot_settings, and a default PDF preset always exist."""
        now = _utc_now()

        await self.authorized_users.update_one(
            {"user_id": settings.OWNER_ID},
            {
                "$set": {
                    "role": "owner",
                    "is_active": True,
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "user_id": settings.OWNER_ID,
                    "username": None,
                    "full_name": "Bot Owner",
                    "added_by": settings.OWNER_ID,
                    "added_at": now,
                    "revoked_at": None,
                },
            },
            upsert=True,
        )

        await self.bot_settings.update_one(
            {"_id": GLOBAL_SETTINGS_DOC_ID},
            {
                "$setOnInsert": {
                    "_id": GLOBAL_SETTINGS_DOC_ID,
                    "gemini_models": [],
                    "groq_models": [],
                    "active_ai_provider": "auto",
                    "protect_content": settings.PROTECT_CONTENT_DEFAULT,
                    "auto_pause_missed_limit": settings.AUTO_PAUSE_MISSED_LIMIT,
                    "updated_by": settings.OWNER_ID,
                    "updated_at": now,
                }
            },
            upsert=True,
        )

        existing_preset = await self.pdf_presets.find_one({"owner_id": settings.OWNER_ID})
        if existing_preset is None:
            await self.save_pdf_preset(
                owner_id=settings.OWNER_ID,
                name="Default Clean Theme",
                left_logo=None,
                right_logo=None,
                header="PRACTICE QUIZ & EXPLANATIONS",
                title="Mock Test Paper",
                watermark_logo=None,
                watermark_text="CONFIDENTIAL • STUDY MATERIAL",
                footer="Generated via Telegram CBT Quiz Bot",
                colors=DEFAULT_PDF_COLORS,
                pdf_layout_type=DEFAULT_PDF_LAYOUT_TYPE,
                is_default=True,
            )

    # =========================================================================
    # 1. AUTHORIZED USERS & LIMITED OPERATOR ACCESS SYSTEM
    # =========================================================================

    def is_owner(self, user_id: int) -> bool:
        """Safely check if user_id matches the immutable environment OWNER_ID."""
        try:
            return int(user_id) == int(settings.OWNER_ID)
        except (TypeError, ValueError):
            return False

    async def _load_operator_cache(self) -> None:
        """Load all operator user IDs from MongoDB into the fast in-memory `_operator_cache`."""
        cursor = self.operators.find({}, projection={"_id": 0, "user_id": 1})
        docs = await cursor.to_list(length=5000)
        loaded_ids: set[int] = set()
        for doc in docs:
            raw_uid = doc.get("user_id")
            if raw_uid is not None:
                try:
                    loaded_ids.add(int(raw_uid))
                except (TypeError, ValueError):
                    continue
        self._operator_cache.clear()
        self._operator_cache.update(loaded_ids)
        self._operator_cache_loaded = True
        logger.debug("Loaded %d operator(s) into in-memory _operator_cache.", len(self._operator_cache))

    async def is_authorized_operator(self, user_id: int) -> bool:
        """
        Return True if `user_id` is the Owner OR exists in the `operators` collection.
        Uses fast in-memory `_operator_cache` (warmed on startup or loaded lazily once).
        """
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False

        if self.is_owner(uid):
            return True

        if not self._operator_cache_loaded:
            await self._load_operator_cache()

        return uid in self._operator_cache

    async def add_operator(self, user_id: int, added_by: int, name: str = "") -> bool:
        """
        Upsert an operator into MongoDB `operators` collection and sync `_operator_cache`.
        Schema: { "user_id": int, "name": str, "added_by": int, "added_at": datetime }
        """
        try:
            uid = int(user_id)
            by_uid = int(added_by)
        except (TypeError, ValueError):
            return False

        if uid <= 0:
            return False

        # Ensure cache is initialized before mutating so no other operators are skipped
        if not self._operator_cache_loaded:
            await self._load_operator_cache()

        clean_name = str(name or "").strip()[:120]
        now = _utc_now()

        res = await self.operators.update_one(
            {"user_id": uid},
            {
                "$set": {
                    "name": clean_name,
                    "added_by": by_uid,
                    "added_at": now,
                },
                "$setOnInsert": {
                    "user_id": uid,
                },
            },
            upsert=True,
        )
        if res.acknowledged:
            self._operator_cache.add(uid)
            return True
        return False

    async def remove_operator(self, user_id: int) -> bool:
        """
        Delete an operator from MongoDB `operators` collection and `_operator_cache`.
        STRICTLY refuses to remove `OWNER_ID`.
        """
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False

        if self.is_owner(uid):
            logger.warning("Refused attempt to remove OWNER_ID (%s) from operators.", uid)
            return False

        if not self._operator_cache_loaded:
            await self._load_operator_cache()

        res = await self.operators.delete_one({"user_id": uid})
        self._operator_cache.discard(uid)
        return res.deleted_count > 0

    async def get_all_operators(self) -> list[dict[str, Any]]:
        """Return all active operator records sorted by added_at and refresh `_operator_cache`."""
        cursor = self.operators.find({}).sort("added_at", ASCENDING)
        docs = await cursor.to_list(length=5000)
        cleaned: list[dict[str, Any]] = []
        refreshed_ids: set[int] = set()
        for doc in docs:
            item = _clean_doc(doc)
            if item is None:
                continue
            cleaned.append(item)
            raw_uid = item.get("user_id")
            if raw_uid is not None:
                try:
                    refreshed_ids.add(int(raw_uid))
                except (TypeError, ValueError):
                    continue
        self._operator_cache.clear()
        self._operator_cache.update(refreshed_ids)
        self._operator_cache_loaded = True
        return cleaned

    async def is_user_authorized(self, user_id: int) -> bool:
        """
        Strict allowlist verification.
        Owner is ALWAYS authorized; all other users must have an active record.
        """
        uid = int(user_id)
        if uid == settings.OWNER_ID:
            return True
        doc = await self.authorized_users.find_one(
            {"user_id": uid, "is_active": True},
            projection={"_id": 1},
        )
        return doc is not None

    async def is_authorized(self, user_id: int) -> bool:
        """Alias for is_user_authorized to guarantee strict cross-module compatibility."""
        return await self.is_user_authorized(user_id)

    async def authorize_user(
        self,
        user_id: int,
        added_by: int,
        username: str | None = None,
        full_name: str | None = None,
        role: str = "approved",
    ) -> dict[str, Any]:
        """Approve or re-activate a user. Only OWNER_ID should invoke this."""
        uid = int(user_id)
        if uid == settings.OWNER_ID:
            role = "owner"
        elif role not in {"approved", "admin"}:
            role = "approved"

        now = _utc_now()
        doc = await self.authorized_users.find_one_and_update(
            {"user_id": uid},
            {
                "$set": {
                    "role": role,
                    "username": username.lstrip("@") if username else None,
                    "full_name": full_name,
                    "added_by": int(added_by),
                    "is_active": True,
                    "revoked_at": None,
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "user_id": uid,
                    "added_at": now,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return _clean_doc(doc) or {}

    async def revoke_user(self, user_id: int) -> bool:
        """Revoke access for a non-owner user. Owner cannot be revoked."""
        uid = int(user_id)
        if uid == settings.OWNER_ID:
            raise ValueError("Cannot revoke access for the bot OWNER_ID.")
        now = _utc_now()
        res = await self.authorized_users.update_one(
            {"user_id": uid, "is_active": True},
            {"$set": {"is_active": False, "revoked_at": now, "updated_at": now}},
        )
        return res.modified_count > 0

    async def get_authorized_user(self, user_id: int) -> dict[str, Any] | None:
        doc = await self.authorized_users.find_one({"user_id": int(user_id)})
        return _clean_doc(doc)

    async def list_authorized_users(self, include_revoked: bool = False) -> list[dict[str, Any]]:
        query: dict[str, Any] = {} if include_revoked else {"is_active": True}
        cursor = self.authorized_users.find(query).sort([("role", DESCENDING), ("added_at", ASCENDING)])
        docs = await cursor.to_list(length=500)
        return [_clean_doc(d) for d in docs if d is not None]

    # =========================================================================
    # 2. QUIZZES CRUD
    # =========================================================================

    async def create_quiz(
        self,
        *,
        title: str,
        questions: list[dict[str, Any]],
        creator_id: int,
        subject: str = "General",
        topic: str = "Mixed",
        timer: int = 30,
        negative_marking: float = 0.0,
        shuffle_q: bool = False,
        shuffle_opt: bool = False,
        quiz_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate, normalize, and store a new quiz with collision-safe quiz_id."""
        normalized_qs = _normalize_questions(questions)
        if not normalized_qs:
            raise ValueError("Cannot create a quiz with zero valid questions.")

        now = _utc_now()
        clean_timer = max(5, min(int(timer), 600))
        clean_neg = max(0.0, min(float(negative_marking), 5.0))

        for _ in range(5):
            qid = (quiz_id or _generate_short_id("QZ")).strip().upper()
            payload: dict[str, Any] = {
                "quiz_id": qid,
                "title": title.strip()[:180] or "Untitled Quiz",
                "subject": subject.strip()[:100] or "General",
                "topic": topic.strip()[:120] or "Mixed",
                "timer": clean_timer,
                "negative_marking": round(clean_neg, 3),
                "shuffle_q": bool(shuffle_q),
                "shuffle_opt": bool(shuffle_opt),
                "questions": normalized_qs,
                "total_questions": len(normalized_qs),
                "creator_id": int(creator_id),
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            }
            try:
                await self.quizzes.insert_one(payload)
                return _clean_doc(payload) or {}
            except DuplicateKeyError:
                if quiz_id is not None:
                    raise ValueError(f"Quiz ID '{qid}' already exists.") from None
                continue

        raise RuntimeError("Failed to generate a unique quiz_id after multiple attempts.")

    async def get_quiz(self, quiz_id: str) -> dict[str, Any] | None:
        doc = await self.quizzes.find_one({"quiz_id": quiz_id.strip().upper(), "is_active": True})
        return _clean_doc(doc)

    async def update_quiz(
        self,
        quiz_id: str,
        updates: dict[str, Any],
        requester_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Update allowed metadata or questions on a quiz with optional ownership check."""
        qid = quiz_id.strip().upper()
        query: dict[str, Any] = {"quiz_id": qid, "is_active": True}
        if requester_id is not None and not self.is_owner(requester_id):
            query["creator_id"] = int(requester_id)

        allowed_fields = {
            "title",
            "subject",
            "topic",
            "timer",
            "negative_marking",
            "shuffle_q",
            "shuffle_opt",
            "questions",
        }
        patch: dict[str, Any] = {}
        for key, value in updates.items():
            if key not in allowed_fields:
                continue
            if key == "timer":
                patch["timer"] = max(5, min(int(value), 600))
            elif key == "negative_marking":
                patch["negative_marking"] = round(max(0.0, min(float(value), 5.0)), 3)
            elif key in {"shuffle_q", "shuffle_opt"}:
                patch[key] = bool(value)
            elif key == "questions":
                normalized = _normalize_questions(value)
                if not normalized:
                    raise ValueError("Updated questions list contains no valid questions.")
                patch["questions"] = normalized
                patch["total_questions"] = len(normalized)
            else:
                patch[key] = str(value).strip()[:180]

        if not patch:
            return await self.get_quiz(qid)

        patch["updated_at"] = _utc_now()
        doc = await self.quizzes.find_one_and_update(
            query,
            {"$set": patch},
            return_document=ReturnDocument.AFTER,
        )
        return _clean_doc(doc)

    async def append_quiz_questions(
        self,
        quiz_id: str,
        new_questions: list[dict[str, Any]],
        requester_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Append additional normalized questions to an existing quiz atomically."""
        normalized = _normalize_questions(new_questions)
        if not normalized:
            raise ValueError("No valid questions provided to append.")

        qid = quiz_id.strip().upper()
        query: dict[str, Any] = {"quiz_id": qid, "is_active": True}
        if requester_id is not None and not self.is_owner(requester_id):
            query["creator_id"] = int(requester_id)

        doc = await self.quizzes.find_one_and_update(
            query,
            {
                "$push": {"questions": {"$each": normalized}},
                "$inc": {"total_questions": len(normalized)},
                "$set": {"updated_at": _utc_now()},
            },
            return_document=ReturnDocument.AFTER,
        )
        return _clean_doc(doc)

    async def delete_quiz(self, quiz_id: str, requester_id: int, hard_delete: bool = False) -> bool:
        """Delete a quiz (enforces Owner or original creator permission)."""
        qid = quiz_id.strip().upper()
        query: dict[str, Any] = {"quiz_id": qid}
        if not self.is_owner(requester_id):
            query["creator_id"] = int(requester_id)

        if hard_delete:
            res = await self.quizzes.delete_one(query)
            return res.deleted_count > 0

        res = await self.quizzes.update_one(
            {**query, "is_active": True},
            {"$set": {"is_active": False, "updated_at": _utc_now()}},
        )
        return res.modified_count > 0

    async def list_quizzes(
        self,
        *,
        creator_id: int | None = None,
        subject: str | None = None,
        topic: str | None = None,
        search_query: str | None = None,
        include_questions: bool = False,
        skip: int = 0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List quizzes with safe regex filtering and optional projection."""
        query: dict[str, Any] = {"is_active": True}
        if creator_id is not None:
            query["creator_id"] = int(creator_id)
        if subject:
            query["subject"] = {"$regex": f"^{re.escape(subject.strip())}$", "$options": "i"}
        if topic:
            query["topic"] = {"$regex": re.escape(topic.strip()), "$options": "i"}
        if search_query:
            safe_term = re.escape(search_query.strip())
            query["$or"] = [
                {"title": {"$regex": safe_term, "$options": "i"}},
                {"subject": {"$regex": safe_term, "$options": "i"}},
                {"topic": {"$regex": safe_term, "$options": "i"}},
                {"quiz_id": {"$regex": safe_term, "$options": "i"}},
            ]

        projection = None if include_questions else {"questions": 0}
        safe_limit = max(1, min(int(limit), 200))
        safe_skip = max(0, int(skip))

        cursor = (
            self.quizzes.find(query, projection)
            .sort("created_at", DESCENDING)
            .skip(safe_skip)
            .limit(safe_limit)
        )
        docs = await cursor.to_list(length=safe_limit)
        return [_clean_doc(d) for d in docs if d is not None]

    async def count_quizzes(self, creator_id: int | None = None) -> int:
        query: dict[str, Any] = {"is_active": True}
        if creator_id is not None:
            query["creator_id"] = int(creator_id)
        return await self.quizzes.count_documents(query)

    async def get_distinct_subjects(self, creator_id: int | None = None) -> list[str]:
        query: dict[str, Any] = {"is_active": True}
        if creator_id is not None:
            query["creator_id"] = int(creator_id)
        subjects = await self.quizzes.distinct("subject", query)
        return sorted(str(s) for s in subjects if s)

    # =========================================================================
    # 3. PDF PRESETS CRUD (OWNER CUSTOM BRANDING + 4 LAYOUT TYPES)
    # =========================================================================

    async def save_pdf_preset(
        self,
        *,
        owner_id: int,
        name: str,
        left_logo: str | None = None,
        right_logo: str | None = None,
        header: str = "",
        title: str = "",
        watermark_logo: str | None = None,
        watermark_text: str = "",
        footer: str = "",
        colors: dict[str, Any] | None = None,
        pdf_layout_type: str | None = None,
        is_default: bool = False,
        preset_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Create or update a custom PDF styling preset with validated hex colors
        and `pdf_layout_type` (test_series | highlight_only | inline_full | two_column_split).
        Backward-compatible: if `pdf_layout_type` is omitted on update, preserves existing
        stored layout or defaults cleanly to 'inline_full'.
        """
        oid = int(owner_id)
        clean_name = name.strip()[:80]
        if not clean_name:
            raise ValueError("PDF preset name cannot be empty.")

        now = _utc_now()
        sanitized_colors = _sanitize_colors(colors)

        lookup: dict[str, Any] = (
            {"preset_id": preset_id.strip().upper(), "owner_id": oid}
            if preset_id
            else {"owner_id": oid, "name": clean_name}
        )

        # Preserve existing layout when legacy callers don't pass pdf_layout_type explicitly
        if pdf_layout_type is None:
            existing_doc = await self.pdf_presets.find_one(lookup, projection={"pdf_layout_type": 1})
            resolved_layout = _sanitize_pdf_layout_type(
                (existing_doc or {}).get("pdf_layout_type", DEFAULT_PDF_LAYOUT_TYPE)
            )
        else:
            resolved_layout = _sanitize_pdf_layout_type(pdf_layout_type)

        if is_default:
            await self.pdf_presets.update_many(
                {"owner_id": oid, "is_default": True},
                {"$set": {"is_default": False, "updated_at": now}},
            )

        generated_id = (preset_id or _generate_short_id("PDF")).strip().upper()

        doc = await self.pdf_presets.find_one_and_update(
            lookup,
            {
                "$set": {
                    "name": clean_name,
                    "left_logo": left_logo.strip() if isinstance(left_logo, str) and left_logo.strip() else None,
                    "right_logo": right_logo.strip() if isinstance(right_logo, str) and right_logo.strip() else None,
                    "header": header.strip()[:200],
                    "title": title.strip()[:200],
                    "watermark_logo": (
                        watermark_logo.strip()
                        if isinstance(watermark_logo, str) and watermark_logo.strip()
                        else None
                    ),
                    "watermark_text": watermark_text.strip()[:120],
                    "footer": footer.strip()[:250],
                    "colors": sanitized_colors,
                    "pdf_layout_type": resolved_layout,
                    "is_default": bool(is_default),
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "preset_id": generated_id,
                    "owner_id": oid,
                    "created_at": now,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return _normalize_preset_doc(doc) or {}

    async def get_pdf_preset(self, preset_id: str) -> dict[str, Any] | None:
        doc = await self.pdf_presets.find_one({"preset_id": preset_id.strip().upper()})
        return _normalize_preset_doc(doc)

    async def get_default_pdf_preset(self, owner_id: int | None = None) -> dict[str, Any] | None:
        oid = int(owner_id) if owner_id is not None else settings.OWNER_ID
        doc = await self.pdf_presets.find_one({"owner_id": oid, "is_default": True})
        if doc is None:
            doc = await self.pdf_presets.find_one({"owner_id": oid}, sort=[("updated_at", DESCENDING)])
        return _normalize_preset_doc(doc)

    async def list_pdf_presets(self, owner_id: int | None = None) -> list[dict[str, Any]]:
        oid = int(owner_id) if owner_id is not None else settings.OWNER_ID
        cursor = self.pdf_presets.find({"owner_id": oid}).sort(
            [("is_default", DESCENDING), ("updated_at", DESCENDING)]
        )
        docs = await cursor.to_list(length=50)
        return [norm for d in docs if (norm := _normalize_preset_doc(d)) is not None]

    async def set_default_pdf_preset(self, owner_id: int, preset_id: str) -> dict[str, Any] | None:
        oid = int(owner_id)
        pid = preset_id.strip().upper()
        target = await self.pdf_presets.find_one({"owner_id": oid, "preset_id": pid})
        if target is None:
            return None

        now = _utc_now()
        await self.pdf_presets.update_many(
            {"owner_id": oid, "is_default": True},
            {"$set": {"is_default": False, "updated_at": now}},
        )
        doc = await self.pdf_presets.find_one_and_update(
            {"owner_id": oid, "preset_id": pid},
            {"$set": {"is_default": True, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        return _normalize_preset_doc(doc)

    async def delete_pdf_preset(self, owner_id: int, preset_id: str) -> bool:
        oid = int(owner_id)
        pid = preset_id.strip().upper()
        res = await self.pdf_presets.delete_one({"owner_id": oid, "preset_id": pid})
        return res.deleted_count > 0

    # =========================================================================
    # 4. USER ATTEMPTS (SCORING, LEADERBOARD, REVISION PDF & RETEST)
    # =========================================================================

    async def record_user_attempt(
        self,
        *,
        user_id: int,
        quiz_id: str,
        quiz_title: str,
        total_questions: int,
        correct_count: int,
        wrong_count: int,
        skipped_count: int,
        negative_marking: float = 0.0,
        total_time_sec: float = 0.0,
        wrong_or_skipped_questions: list[dict[str, Any]] | None = None,
        answers: list[dict[str, Any]] | None = None,
        username: str | None = None,
        full_name: str | None = None,
        mode: str = "cbt_webapp",
        chat_id: int | None = None,
    ) -> dict[str, Any]:
        """
        Persist a completed quiz attempt and compute exact score, negative deduction,
        accuracy percentage, and average response time.
        """
        total_q = max(1, int(total_questions))
        correct = max(0, int(correct_count))
        wrong = max(0, int(wrong_count))
        skipped = max(0, int(skipped_count))
        attempted = correct + wrong

        neg_rate = max(0.0, float(negative_marking))
        raw_score = float(correct)
        negative_deduction = round(wrong * neg_rate, 3)
        final_score = round(raw_score - negative_deduction, 3)

        accuracy = round((correct / attempted) * 100.0, 2) if attempted > 0 else 0.0
        clean_total_time = max(0.0, round(float(total_time_sec), 2))
        avg_time_sec = round(clean_total_time / attempted, 2) if attempted > 0 else 0.0

        valid_mode = mode if mode in {"live_poll", "cbt_webapp", "retest"} else "cbt_webapp"

        payload: dict[str, Any] = {
            "attempt_id": _generate_short_id("ATT", nbytes=5),
            "user_id": int(user_id),
            "username": username.lstrip("@") if username else None,
            "full_name": (full_name or "Student").strip()[:120],
            "quiz_id": quiz_id.strip().upper(),
            "quiz_title": quiz_title.strip()[:180],
            "mode": valid_mode,
            "chat_id": int(chat_id) if chat_id is not None else None,
            "total_questions": total_q,
            "attempted_count": attempted,
            "correct_count": correct,
            "wrong_count": wrong,
            "skipped_count": skipped,
            "negative_marking": neg_rate,
            "raw_score": raw_score,
            "negative_deduction": negative_deduction,
            "final_score": final_score,
            "max_score": float(total_q),
            "accuracy": accuracy,
            "total_time_sec": clean_total_time,
            "avg_time_sec": avg_time_sec,
            "answers": answers or [],
            "wrong_or_skipped_questions": wrong_or_skipped_questions or [],
            "created_at": _utc_now(),
        }

        await self.user_attempts.insert_one(payload)
        return _clean_doc(payload) or {}

    async def get_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        doc = await self.user_attempts.find_one({"attempt_id": attempt_id.strip().upper()})
        return _clean_doc(doc)

    async def get_user_attempts(
        self,
        user_id: int,
        quiz_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"user_id": int(user_id)}
        if quiz_id:
            query["quiz_id"] = quiz_id.strip().upper()
        safe_limit = max(1, min(int(limit), 100))
        cursor = self.user_attempts.find(query).sort("created_at", DESCENDING).limit(safe_limit)
        docs = await cursor.to_list(length=safe_limit)
        return [_clean_doc(d) for d in docs if d is not None]

    async def get_latest_user_attempt(self, user_id: int, quiz_id: str) -> dict[str, Any] | None:
        doc = await self.user_attempts.find_one(
            {"user_id": int(user_id), "quiz_id": quiz_id.strip().upper()},
            sort=[("created_at", DESCENDING)],
        )
        return _clean_doc(doc)

    async def get_wrong_or_skipped_for_revision(
        self,
        user_id: int,
        *,
        quiz_id: str | None = None,
        attempt_id: str | None = None,
        max_attempts: int = 5,
    ) -> list[dict[str, Any]]:
        """
        Retrieve deduplicated wrong/skipped questions for a user to power
        Personal Revision PDFs and CBT Mini App Retests.
        """
        uid = int(user_id)
        if attempt_id:
            attempt = await self.user_attempts.find_one(
                {"attempt_id": attempt_id.strip().upper(), "user_id": uid}
            )
            return list(attempt.get("wrong_or_skipped_questions", [])) if attempt else []

        if quiz_id:
            latest = await self.get_latest_user_attempt(uid, quiz_id)
            return list(latest.get("wrong_or_skipped_questions", [])) if latest else []

        cursor = (
            self.user_attempts.find({"user_id": uid}, projection={"wrong_or_skipped_questions": 1})
            .sort("created_at", DESCENDING)
            .limit(max(1, min(int(max_attempts), 20)))
        )
        attempts = await cursor.to_list(length=max_attempts)

        deduped: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for att in attempts:
            for item in att.get("wrong_or_skipped_questions", []):
                if not isinstance(item, dict):
                    continue
                dedup_key = str(item.get("q_id") or item.get("question", "")).strip()
                if dedup_key and dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    deduped.append(item)
        return deduped

    async def get_quiz_leaderboard(self, quiz_id: str, limit: int = 25) -> list[dict[str, Any]]:
        """
        Compute ranked leaderboard per quiz using each user's best score
        (tie-broken by highest accuracy, then lowest average response time).
        """
        qid = quiz_id.strip().upper()
        safe_limit = max(1, min(int(limit), 100))
        pipeline: list[dict[str, Any]] = [
            {"$match": {"quiz_id": qid}},
            {"$sort": {"final_score": -1, "accuracy": -1, "avg_time_sec": 1, "created_at": 1}},
            {
                "$group": {
                    "_id": "$user_id",
                    "user_id": {"$first": "$user_id"},
                    "username": {"$first": "$username"},
                    "full_name": {"$first": "$full_name"},
                    "final_score": {"$first": "$final_score"},
                    "max_score": {"$first": "$max_score"},
                    "correct_count": {"$first": "$correct_count"},
                    "wrong_count": {"$first": "$wrong_count"},
                    "skipped_count": {"$first": "$skipped_count"},
                    "accuracy": {"$first": "$accuracy"},
                    "avg_time_sec": {"$first": "$avg_time_sec"},
                    "attempts_count": {"$sum": 1},
                    "best_attempt_at": {"$first": "$created_at"},
                }
            },
            {"$sort": {"final_score": -1, "accuracy": -1, "avg_time_sec": 1}},
            {"$limit": safe_limit},
            {"$project": {"_id": 0}},
        ]

        async with await self.user_attempts.aggregate(pipeline) as cursor:
            return await cursor.to_list(length=safe_limit)

    async def delete_quiz_attempts(self, quiz_id: str) -> int:
        res = await self.user_attempts.delete_many({"quiz_id": quiz_id.strip().upper()})
        return res.deleted_count

    # =========================================================================
    # 5. BOT SETTINGS (AI MODEL OVERRIDES & PROTECT_CONTENT TOGGLE)
    # =========================================================================

    async def get_bot_settings(self) -> dict[str, Any]:
        """Fetch global bot settings, auto-healing the singleton if absent."""
        doc = await self.bot_settings.find_one({"_id": GLOBAL_SETTINGS_DOC_ID})
        if doc is None:
            await self._seed_defaults()
            doc = await self.bot_settings.find_one({"_id": GLOBAL_SETTINGS_DOC_ID})
        return _clean_doc(doc) or {
            "gemini_models": [],
            "groq_models": [],
            "active_ai_provider": "auto",
            "protect_content": settings.PROTECT_CONTENT_DEFAULT,
            "auto_pause_missed_limit": settings.AUTO_PAUSE_MISSED_LIMIT,
        }

    async def update_bot_settings(self, updates: dict[str, Any], updated_by: int) -> dict[str, Any]:
        """Update allowed global bot settings fields."""
        allowed = {
            "gemini_models",
            "groq_models",
            "active_ai_provider",
            "protect_content",
            "auto_pause_missed_limit",
        }
        patch: dict[str, Any] = {}
        for key, value in updates.items():
            if key not in allowed:
                continue
            if key in {"gemini_models", "groq_models"}:
                if isinstance(value, str):
                    items = [v.strip() for v in value.split(",") if v.strip()]
                elif isinstance(value, (list, tuple)):
                    items = [str(v).strip() for v in value if str(v).strip()]
                else:
                    items = []
                patch[key] = items
            elif key == "active_ai_provider":
                provider = str(value).strip().lower()
                patch[key] = provider if provider in {"auto", "gemini", "groq"} else "auto"
            elif key == "protect_content":
                patch[key] = bool(value)
            elif key == "auto_pause_missed_limit":
                patch[key] = max(1, min(int(value), 20))

        patch["updated_by"] = int(updated_by)
        patch["updated_at"] = _utc_now()

        doc = await self.bot_settings.find_one_and_update(
            {"_id": GLOBAL_SETTINGS_DOC_ID},
            {"$set": patch},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return _clean_doc(doc) or {}

    async def set_ai_model_overrides(
        self,
        *,
        updated_by: int,
        gemini_models: list[str] | None = None,
        groq_models: list[str] | None = None,
        active_ai_provider: str | None = None,
    ) -> dict[str, Any]:
        """Convenience setter for live AI model chain overrides from Owner panel."""
        patch: dict[str, Any] = {}
        if gemini_models is not None:
            patch["gemini_models"] = gemini_models
        if groq_models is not None:
            patch["groq_models"] = groq_models
        if active_ai_provider is not None:
            patch["active_ai_provider"] = active_ai_provider
        return await self.update_bot_settings(patch, updated_by=updated_by)

    async def get_effective_ai_models(self) -> dict[str, Any]:
        """
        Return the active AI fallback chains, prioritizing DB runtime overrides
        and falling back gracefully to config.py env chains.
        """
        cfg = await self.get_bot_settings()
        gemini_override = cfg.get("gemini_models") or []
        groq_override = cfg.get("groq_models") or []
        return {
            "active_ai_provider": cfg.get("active_ai_provider", "auto"),
            "gemini_models": list(gemini_override) if gemini_override else list(settings.GEMINI_MODEL_CHAIN),
            "groq_models": list(groq_override) if groq_override else list(settings.GROQ_MODEL_CHAIN),
        }

    async def set_protect_content(self, enabled: bool, updated_by: int) -> bool:
        """Toggle Telegram's protect_content flag (blocks forwarding/saving)."""
        doc = await self.update_bot_settings({"protect_content": bool(enabled)}, updated_by=updated_by)
        return bool(doc.get("protect_content", settings.PROTECT_CONTENT_DEFAULT))

    async def get_protect_content(self) -> bool:
        cfg = await self.get_bot_settings()
        return bool(cfg.get("protect_content", settings.PROTECT_CONTENT_DEFAULT))


# Module-level singleton shared across Telegram handlers, FastAPI routes, and schedulers
db: Database = Database()

# Shared reference to the in-memory operator cache (synced automatically with db.operators)
_operator_cache: set[int] = db._operator_cache


# =============================================================================
# MODULE-LEVEL LIMITED OPERATOR ACCESS HELPERS
# =============================================================================

def is_owner(user_id: int) -> bool:
    """Safely return True if `user_id` matches `settings.OWNER_ID`."""
    return db.is_owner(user_id)


async def is_authorized_operator(user_id: int) -> bool:
    """Return True if `user_id` is the Owner OR an active operator in `operators`."""
    return await db.is_authorized_operator(user_id)


async def add_operator(user_id: int, added_by: int, name: str = "") -> bool:
    """Upsert an operator into MongoDB `operators` and update `_operator_cache`."""
    return await db.add_operator(user_id=user_id, added_by=added_by, name=name)


async def remove_operator(user_id: int) -> bool:
    """Delete an operator from MongoDB `operators` and `_operator_cache` (refuses `OWNER_ID`)."""
    return await db.remove_operator(user_id=user_id)


async def get_all_operators() -> list[dict[str, Any]]:
    """Return all active operator records from MongoDB `operators`."""
    return await db.get_all_operators()
