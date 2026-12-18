"""SQLite event log: conversations, provider sessions and their events."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
import platformdirs

from relay.core.events import AgentEvent, Provider, event_from_json

# Each entry upgrades the schema by one version (PRAGMA user_version).
# Append new migrations; never edit old ones.
MIGRATIONS = [
    """
    CREATE TABLE conversations (
        id TEXT PRIMARY KEY,
        project_path TEXT NOT NULL,
        title TEXT,
        provider TEXT NOT NULL,
        model TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX conversations_by_project ON conversations (project_path, updated_at);

    CREATE TABLE provider_sessions (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations (id),
        provider TEXT NOT NULL,
        native_id TEXT,
        model TEXT,
        last_seen_event_id INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX provider_sessions_by_conversation ON provider_sessions (conversation_id);

    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL REFERENCES conversations (id),
        provider_session_id TEXT REFERENCES provider_sessions (id),
        type TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX events_by_conversation ON events (conversation_id, id);
    """,
]


def default_db_path() -> Path:
    return Path(platformdirs.user_data_dir("relay")) / "relay.db"


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class ConversationRecord:
    id: str
    project_path: str
    title: str | None
    provider: Provider
    model: str | None
    created_at: str
    updated_at: str


@dataclass
class ConversationSummary:
    id: str
    title: str | None
    provider: Provider
    model: str | None
    last_activity: str
    message_count: int


@dataclass
class ProviderSessionRecord:
    id: str
    conversation_id: str
    provider: Provider
    native_id: str | None
    model: str | None
    last_seen_event_id: int


@dataclass
class StoredEvent:
    id: int
    conversation_id: str
    provider_session_id: str | None
    provider: Provider | None  # None for user messages and Relay's own notices
    created_at: str
    event: AgentEvent


class Store:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    @classmethod
    async def open(cls, path: Path | str) -> "Store":
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        store = cls(db)
        await store._migrate()
        return store

    async def close(self) -> None:
        await self._db.close()

    async def schema_version(self) -> int:
        rows = await self._db.execute_fetchall("PRAGMA user_version")
        return int(list(rows)[0][0])

    async def _migrate(self) -> None:
        version = await self.schema_version()
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            # executescript commits first, so the version bump rides in the same script.
            await self._db.executescript(
                f"BEGIN; {script}; PRAGMA user_version = {number}; COMMIT;"
            )

    # Conversations

    async def create_conversation(
        self, *, project_path: str, provider: Provider, model: str | None
    ) -> ConversationRecord:
        now = _now()
        record = ConversationRecord(
            id=str(uuid.uuid4()),
            project_path=project_path,
            title=None,
            provider=provider,
            model=model,
            created_at=now,
            updated_at=now,
        )
        await self._db.execute(
            "INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?, ?)",
            (record.id, project_path, None, provider, model, now, now),
        )
        await self._db.commit()
        return record

    async def get_conversation(self, conversation_id: str) -> ConversationRecord | None:
        rows = list(
            await self._db.execute_fetchall(
                "SELECT id, project_path, title, provider, model, created_at, updated_at "
                "FROM conversations WHERE id = ?",
                (conversation_id,),
            )
        )
        return ConversationRecord(**dict(rows[0])) if rows else None

    async def update_conversation(self, record: ConversationRecord) -> None:
        """Save title, provider and model, and mark the conversation as active now."""
        record.updated_at = _now()
        await self._db.execute(
            "UPDATE conversations SET title = ?, provider = ?, model = ?, updated_at = ? "
            "WHERE id = ?",
            (record.title, record.provider, record.model, record.updated_at, record.id),
        )
        await self._db.commit()

    async def list_conversations(self, project_path: str) -> list[ConversationSummary]:
        """Conversations of one project, most recently active first."""
        rows = await self._db.execute_fetchall(
            """
            SELECT c.id, c.title, c.provider, c.model, c.updated_at AS last_activity,
                   (SELECT COUNT(*) FROM events e
                     WHERE e.conversation_id = c.id
                       AND e.type IN ('user_message', 'assistant_message')) AS message_count
            FROM conversations c
            WHERE c.project_path = ?
            ORDER BY c.updated_at DESC, c.rowid DESC
            """,
            (project_path,),
        )
        return [ConversationSummary(**dict(row)) for row in rows]

    # Provider sessions

    async def create_provider_session(
        self, *, conversation_id: str, provider: Provider, model: str | None
    ) -> ProviderSessionRecord:
        record = ProviderSessionRecord(
            id=str(uuid.uuid4()),
            conversation_id=conversation_id,
            provider=provider,
            native_id=None,
            model=model,
            last_seen_event_id=0,
        )
        now = _now()
        await self._db.execute(
            "INSERT INTO provider_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (record.id, conversation_id, provider, None, model, 0, now, now),
        )
        await self._db.commit()
        return record

    async def latest_provider_session(
        self, conversation_id: str, provider: Provider
    ) -> ProviderSessionRecord | None:
        rows = list(
            await self._db.execute_fetchall(
                "SELECT id, conversation_id, provider, native_id, model, last_seen_event_id "
                "FROM provider_sessions WHERE conversation_id = ? AND provider = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (conversation_id, provider),
            )
        )
        return ProviderSessionRecord(**dict(rows[0])) if rows else None

    async def update_provider_session(self, record: ProviderSessionRecord) -> None:
        await self._db.execute(
            "UPDATE provider_sessions SET native_id = ?, model = ?, last_seen_event_id = ?, "
            "updated_at = ? WHERE id = ?",
            (record.native_id, record.model, record.last_seen_event_id, _now(), record.id),
        )
        await self._db.commit()

    # Events

    async def append_event(
        self, conversation_id: str, event: AgentEvent, provider_session_id: str | None = None
    ) -> StoredEvent:
        now = _now()
        cursor = await self._db.execute(
            "INSERT INTO events (conversation_id, provider_session_id, type, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (conversation_id, provider_session_id, event.type, event.model_dump_json(), now),
        )
        await self._db.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id)
        )
        await self._db.commit()
        provider = await self._provider_of(provider_session_id)
        assert cursor.lastrowid is not None
        return StoredEvent(
            cursor.lastrowid, conversation_id, provider_session_id, provider, now, event
        )

    async def events(
        self,
        conversation_id: str,
        *,
        after_id: int = 0,
        before_id: int | None = None,
        exclude_session_id: str | None = None,
    ) -> list[StoredEvent]:
        """Events in id order, with after_id < id < before_id."""
        rows = await self._db.execute_fetchall(
            """
            SELECT e.id, e.conversation_id, e.provider_session_id, s.provider, e.created_at,
                   e.payload
            FROM events e LEFT JOIN provider_sessions s ON s.id = e.provider_session_id
            WHERE e.conversation_id = ? AND e.id > ? AND (? IS NULL OR e.id < ?)
              AND (? IS NULL OR e.provider_session_id IS NOT ?)
            ORDER BY e.id
            """,
            (
                conversation_id,
                after_id,
                before_id,
                before_id,
                exclude_session_id,
                exclude_session_id,
            ),
        )
        return [_stored_event(row) for row in rows]

    async def latest_event_id(self, conversation_id: str) -> int:
        rows = list(
            await self._db.execute_fetchall(
                "SELECT COALESCE(MAX(id), 0) FROM events WHERE conversation_id = ?",
                (conversation_id,),
            )
        )
        return int(rows[0][0])

    async def _provider_of(self, provider_session_id: str | None) -> Provider | None:
        if provider_session_id is None:
            return None
        rows = list(
            await self._db.execute_fetchall(
                "SELECT provider FROM provider_sessions WHERE id = ?", (provider_session_id,)
            )
        )
        return rows[0][0] if rows else None


def _stored_event(row: Any) -> StoredEvent:
    return StoredEvent(
        id=row["id"],
        conversation_id=row["conversation_id"],
        provider_session_id=row["provider_session_id"],
        provider=row["provider"],
        created_at=row["created_at"],
        event=event_from_json(row["payload"]),
    )
