# -*- coding: utf-8 -*-
"""
Async MongoDB connection manager and collection helpers using Motor.
Fully compatible with `admin_panel.py`, `quiz_creator.py`, `live_quiz_engine.py`,
`generators.py`, `webapp_routes.py`, and `main.py`.
Supports full UTF-8 storage for Hindi (Devanagari), English, and Unicode Emojis.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from motor.motor_asyncio import (
    AsyncIOMotorClient,
    AsyncIOMotorCollection,
    AsyncIOMotorDatabase,
)
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import PyMongoError

from config import config

logger = logging.getLogger("quiz_bot.database")


class DatabaseManager:
    """Async MongoDB client wrapper with connection pooling, index setup, and CRUD helpers."""

    def __init__(self) -> None:
        self.client: Optional[AsyncIOMotorClient] = None
        self.db: Optional[AsyncIOMotorDatabase] = None

        # Collection references
        self.authorized_operators: Optional[AsyncIOMotorCollection] = None
        self.bot_settings: Optional[AsyncIOMotorCollection] = None
        self.quizzes: Optional[AsyncIOMotorCollection] = None
        self.scheduled_quizzes: Optional[AsyncIOMotorCollection] = None
        self.user_results: Optional[AsyncIOMotorCollection] = None
        self.reported_questions: Optional[AsyncIOMotorCollection] = None
        self.user_wrong_questions: Optional[AsyncIOMotorCollection] = None
        self.pdf_presets: Optional[AsyncIOMotorCollection] = None

    async def connect(self) -> None:
        """Initialize Motor client with connection pooling, verify ping, and ensure indexes."""
        if self.client is not None:
            return

        try:
            self.client = AsyncIOMotorClient(
                config.MONGO_URL,
                maxPoolSize=50,
                minPoolSize=5,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=10000,
                socketTimeoutMS=20000,
                retryWrites=True,
                tz_aware=True,
            )

            # Verify connectivity immediately
            await self.client.admin.command("ping")
            self.db = self.client[config.DB_NAME]

            # Bind collections
            self.authorized_operators = self.db["authorized_operators"]
            self.bot_settings = self.db["bot_settings"]
            self.quizzes = self.db["quizzes"]
            self.scheduled_quizzes = self.db["scheduled_quizzes"]
            self.user_results = self.db["user_results"]
            self.reported_questions = self.db["reported_questions"]
            self.user_wrong_questions = self.db["user_wrong_questions"]
            self.pdf_presets = self.db["pdf_presets"]

            await self._create_indexes()
            await self._ensure_default_settings()
            logger.info("✅ Connected to MongoDB (%s) and verified indexes.", config.DB_NAME)

        except PyMongoError as exc:
            logger.critical("❌ Failed to connect to MongoDB: %s", exc)
            raise

    async def _create_indexes(self) -> None:
        """Create indexes for high-speed lookups and data integrity."""
        assert self.authorized_operators is not None
        assert self.bot_settings is not None
        assert self.quizzes is not None
        assert self.scheduled_quizzes is not None
        assert self.user_results is not None
        assert self.reported_questions is not None
        assert self.user_wrong_questions is not None
        assert self.pdf_presets is not None

        # 1. authorized_operators
        await self.authorized_operators.create_index([("user_id", ASCENDING)], unique=True)

        # 2. bot_settings
        await self.bot_settings.create_index([("key", ASCENDING)], unique=True, sparse=True)

        # 3. quizzes
        await self.quizzes.create_index([("quiz_id", ASCENDING)], unique=True)
        await self.quizzes.create_index([("created_by", ASCENDING), ("created_at", DESCENDING)])
        await self.quizzes.create_index([("subject", ASCENDING), ("topic", ASCENDING)])

        # 4. scheduled_quizzes
        await self.scheduled_quizzes.create_index([("status", ASCENDING), ("scheduled_time_ist", ASCENDING)])
        await self.scheduled_quizzes.create_index([("chat_id", ASCENDING)])

        # 5. user_results
        await self.user_results.create_index([("quiz_id", ASCENDING), ("score", DESCENDING), ("avg_time", ASCENDING)])
        await self.user_results.create_index([("user_id", ASCENDING), ("timestamp", DESCENDING)])

        # 6. reported_questions
        await self.reported_questions.create_index([("quiz_id", ASCENDING), ("question_index", ASCENDING)])

        # 7. user_wrong_questions
        await self.user_wrong_questions.create_index(
            [("user_id", ASCENDING), ("quiz_id", ASCENDING)], unique=True
        )

        # 8. pdf_presets
        await self.pdf_presets.create_index([("user_id", ASCENDING)], unique=True)

    async def _ensure_default_settings(self) -> None:
        """Ensure default `strict_mode` document exists in `bot_settings`."""
        assert self.bot_settings is not None
        await self.bot_settings.update_one(
            {"key": "strict_mode"},
            {
                "$setOnInsert": {
                    "key": "strict_mode",
                    "value": False,
                    "updated_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )

    async def disconnect(self) -> None:
        """Gracefully close the Motor connection pool."""
        if self.client is not None:
            self.client.close()
            self.client = None
            self.db = None
            logger.info("🔌 MongoDB connection closed.")

    # -------------------------------------------------------------------------
    # Strict Mode Settings Helpers (`bot_settings`)
    # -------------------------------------------------------------------------
    async def get_strict_mode(self) -> bool:
        """Read `strict_mode` boolean from MongoDB `bot_settings` (default False)."""
        if self.bot_settings is None:
            return False
        doc = await self.bot_settings.find_one({"key": "strict_mode"}, {"_id": 0, "value": 1})
        if doc is not None:
            return bool(doc.get("value", False))
        # Backward-compatible check if stored under legacy `_id: "global"`
        legacy_doc = await self.bot_settings.find_one({"_id": "global"}, {"_id": 0, "strict_mode": 1})
        return bool(legacy_doc.get("strict_mode", False)) if legacy_doc else False

    async def set_strict_mode(self, enabled: bool) -> bool:
        """Persist `strict_mode` boolean in MongoDB `bot_settings`."""
        if self.bot_settings is None:
            return bool(enabled)
        flag = bool(enabled)
        await self.bot_settings.update_one(
            {"key": "strict_mode"},
            {
                "$set": {
                    "key": "strict_mode",
                    "value": flag,
                    "updated_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
        return flag

    # -------------------------------------------------------------------------
    # Operator Management Helpers (`authorized_operators`)
    # -------------------------------------------------------------------------
    async def is_operator_in_db(self, user_id: int) -> bool:
        if self.authorized_operators is None:
            return False
        doc = await self.authorized_operators.find_one({"user_id": user_id}, {"_id": 1})
        return doc is not None

    async def add_operator(self, user_id: int, added_by: int, label: str = "") -> bool:
        """Add an authorized operator. Returns True if newly added, False if already existed."""
        assert self.authorized_operators is not None
        now_utc = datetime.now(timezone.utc)
        update_doc: Dict[str, Any] = {
            "$setOnInsert": {
                "user_id": user_id,
                "added_by": added_by,
                "added_at": now_utc,
            }
        }
        if label:
            update_doc["$set"] = {"label": label.strip()[:50]}
        else:
            update_doc["$setOnInsert"]["label"] = ""

        result = await self.authorized_operators.update_one(
            {"user_id": user_id},
            update_doc,
            upsert=True,
        )
        return result.upserted_id is not None

    async def remove_operator(self, user_id: int) -> bool:
        """Remove an authorized operator from MongoDB. Returns True if removed."""
        assert self.authorized_operators is not None
        result = await self.authorized_operators.delete_one({"user_id": user_id})
        return result.deleted_count > 0

    async def list_operators(self) -> List[Dict[str, Any]]:
        assert self.authorized_operators is not None
        cursor = self.authorized_operators.find({}, {"_id": 0}).sort("added_at", ASCENDING)
        return await cursor.to_list(length=500)

    # -------------------------------------------------------------------------
    # Quiz CRUD Helpers (`quizzes`)
    # -------------------------------------------------------------------------
    async def save_quiz(self, quiz_doc: Dict[str, Any]) -> str:
        assert self.quizzes is not None
        quiz_doc.setdefault("created_at", datetime.now(timezone.utc))
        await self.quizzes.update_one(
            {"quiz_id": quiz_doc["quiz_id"]},
            {"$set": quiz_doc},
            upsert=True,
        )
        return quiz_doc["quiz_id"]

    async def get_quiz(self, quiz_id: str) -> Optional[Dict[str, Any]]:
        assert self.quizzes is not None
        return await self.quizzes.find_one({"quiz_id": quiz_id}, {"_id": 0})

    # -------------------------------------------------------------------------
    # Scheduled Quizzes Helpers (`scheduled_quizzes`)
    # -------------------------------------------------------------------------
    async def add_scheduled_quiz(self, schedule_doc: Dict[str, Any]) -> Any:
        assert self.scheduled_quizzes is not None
        schedule_doc.setdefault("status", "pending")
        res = await self.scheduled_quizzes.insert_one(schedule_doc)
        return res.inserted_id

    async def get_pending_schedules(self) -> List[Dict[str, Any]]:
        assert self.scheduled_quizzes is not None
        cursor = self.scheduled_quizzes.find({"status": "pending"}).sort("scheduled_time_ist", ASCENDING)
        return await cursor.to_list(length=500)

    # -------------------------------------------------------------------------
    # User Results & Wrong Questions Helpers
    # -------------------------------------------------------------------------
    async def save_user_result(self, result_doc: Dict[str, Any]) -> None:
        assert self.user_results is not None
        result_doc.setdefault("timestamp", datetime.now(timezone.utc))
        await self.user_results.insert_one(result_doc)

    async def upsert_wrong_questions(self, user_id: int, quiz_id: str, wrong_indices: List[int]) -> None:
        assert self.user_wrong_questions is not None
        if not wrong_indices:
            await self.user_wrong_questions.delete_one({"user_id": user_id, "quiz_id": quiz_id})
            return

        await self.user_wrong_questions.update_one(
            {"user_id": user_id, "quiz_id": quiz_id},
            {
                "$set": {
                    "user_id": user_id,
                    "quiz_id": quiz_id,
                    "wrong_indices": sorted(set(wrong_indices)),
                    "updated_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )

    async def get_wrong_questions(self, user_id: int, quiz_id: str) -> List[int]:
        assert self.user_wrong_questions is not None
        doc = await self.user_wrong_questions.find_one(
            {"user_id": user_id, "quiz_id": quiz_id}, {"_id": 0, "wrong_indices": 1}
        )
        return doc.get("wrong_indices", []) if doc else []

    # -------------------------------------------------------------------------
    # Question Reporting Helpers (`reported_questions`)
    # -------------------------------------------------------------------------
    async def report_question(
        self, quiz_id: str, question_index: int, reported_by: int, reason: str
    ) -> None:
        assert self.reported_questions is not None
        await self.reported_questions.insert_one(
            {
                "quiz_id": quiz_id,
                "question_index": question_index,
                "reported_by": reported_by,
                "reason": reason,
                "timestamp": datetime.now(timezone.utc),
            }
        )

    # -------------------------------------------------------------------------
    # PDF Preset Helpers (`pdf_presets`)
    # -------------------------------------------------------------------------
    async def get_pdf_preset(self, user_id: int) -> Dict[str, Any]:
        assert self.pdf_presets is not None
        preset = await self.pdf_presets.find_one({"user_id": user_id}, {"_id": 0})
        if preset:
            return preset
        return {
            "user_id": user_id,
            "header_text": "Practice Test Series",
            "title_text": "",
            "subtitle_text": "",
            "watermark_text": "",
            "watermark_enabled": False,
            "logo_path": "",
            "logo_base64": "",
            "highlight_hex": "#1E88E5",
            "layout_mode": "layout_1",
        }

    async def save_pdf_preset(self, user_id: int, preset_data: Dict[str, Any]) -> None:
        assert self.pdf_presets is not None
        preset_data["user_id"] = user_id
        preset_data["updated_at"] = datetime.now(timezone.utc)
        await self.pdf_presets.update_one(
            {"user_id": user_id},
            {"$set": preset_data},
            upsert=True,
        )


# Global database instance & module-level convenience functions
db = DatabaseManager()


async def init_db() -> None:
    """Initialize global MongoDB connection pool and indexes."""
    await db.connect()


async def get_strict_mode() -> bool:
    """Module-level helper returning current `strict_mode` state from MongoDB."""
    return await db.get_strict_mode()


async def set_strict_mode(enabled: bool) -> bool:
    """Module-level helper updating `strict_mode` state in MongoDB."""
    return await db.set_strict_mode(enabled)
