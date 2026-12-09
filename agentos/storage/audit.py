"""Append facts using the caller's SQLite transaction, never a second connection."""

import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter

from agentos.audit.events import audit_event_id
from agentos.contracts import AuditConflictError, TaskStorageError
from agentos.models import (
    AuditEvent,
    AuditEventType,
    AuditSequence,
    ListLimit,
    StoredAuditEvent,
)
from agentos.storage import _sqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    event_key TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_task_seq ON audit_events(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_task_type_seq
    ON audit_events(task_id, event_type, seq);
"""
_COLUMNS = "seq, event_id, event_key, task_id, event_type, payload_json"
_LIMIT = TypeAdapter(ListLimit)
_SEQUENCE = TypeAdapter(AuditSequence)
_TYPE = TypeAdapter(AuditEventType)


def initialize_audit_schema(connection: sqlite3.Connection) -> None:
    """DDL only, without executescript's implicit transaction commit."""
    for statement in SCHEMA.split(";"):
        if statement.strip():
            connection.execute(statement)


def append_audit_event(
    connection: sqlite3.Connection, event: AuditEvent
) -> StoredAuditEvent:
    """Caller must own an active transaction; this function never commits it.

    event_time is first-writer metadata: a retry with identical business content
    returns the original event and time. All other fields are immutable.
    """
    event = AuditEvent.model_validate(event.model_dump())
    if event.event_id != audit_event_id(event.event_key):
        raise AuditConflictError("Audit identity does not match its event key")
    try:
        if not connection.in_transaction:
            raise TaskStorageError(
                "Audit append requires an active business transaction"
            )
        owner = connection.execute(
            "SELECT thread_id FROM tasks WHERE task_id = ?", (str(event.task_id),)
        ).fetchone()
        if owner is None or owner[0] != str(event.thread_id):
            raise AuditConflictError("Audit task/thread binding does not match")
        row = connection.execute(
            f"SELECT {_COLUMNS} FROM audit_events WHERE event_key = ? OR event_id = ?",
            (event.event_key, str(event.event_id)),
        ).fetchone()
        if row is not None:
            saved = _load(row)
            if _content(saved) != _content(event):
                raise AuditConflictError("Audit key already has different content")
            return saved
        cursor = connection.execute(
            "INSERT INTO audit_events "
            "(event_id, event_key, task_id, event_type, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                str(event.event_id),
                event.event_key,
                str(event.task_id),
                event.event_type.value,
                event.model_dump_json(),
            ),
        )
        return StoredAuditEvent(**event.model_dump(), seq=cursor.lastrowid)
    except sqlite3.Error as exc:
        raise TaskStorageError("Could not append audit event") from exc


class SQLiteAuditRepository:
    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)

    def initialize(self) -> None:
        _sqlite.initialize(self._database_path, SCHEMA)

    def _open(self) -> sqlite3.Connection:
        connection = _sqlite.connect(self._database_path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
        except BaseException:
            connection.close()
            raise
        return connection

    def append_in_transaction(
        self, connection: sqlite3.Connection, event: AuditEvent
    ) -> StoredAuditEvent:
        return append_audit_event(connection, event)

    def append(self, event: AuditEvent) -> StoredAuditEvent:
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not open audit transaction") from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            result = append_audit_event(connection, event)
            connection.commit()
            return result
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError("Could not commit audit event") from exc
            raise
        finally:
            connection.close()

    def list_events(
        self,
        task_id: UUID,
        *,
        event_type: AuditEventType | None = None,
        after_seq: int = 0,
        limit: int = 50,
    ) -> list[StoredAuditEvent]:
        limit = _LIMIT.validate_python(limit)
        after_seq = _SEQUENCE.validate_python(after_seq)
        clauses = ["task_id = ?", "seq > ?"]
        values = [str(task_id), after_seq]
        if event_type is not None:
            clauses.append("event_type = ?")
            values.append(_TYPE.validate_python(event_type).value)
        try:
            with closing(self._open()) as connection:
                rows = connection.execute(
                    f"SELECT {_COLUMNS} FROM audit_events "
                    f"WHERE {' AND '.join(clauses)} "
                    "ORDER BY seq LIMIT ?",
                    (*values, limit),
                ).fetchall()
                events = [_load(row) for row in rows]
                if events:
                    owner = connection.execute(
                        "SELECT thread_id FROM tasks WHERE task_id = ?",
                        (str(task_id),),
                    ).fetchone()
                    if owner is None or any(
                        owner[0] != str(event.thread_id) for event in events
                    ):
                        raise TaskStorageError("Stored audit task/thread is invalid")
            return events
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not query audit events") from exc


def _content(event: AuditEvent) -> dict:
    return event.model_dump(exclude={"event_time", "seq"})


def _load(row: tuple) -> StoredAuditEvent:
    try:
        seq, event_id, event_key, task_id, event_type, payload = row
        event = AuditEvent.model_validate_json(payload)
        if (
            str(event.event_id) != event_id
            or event.event_key != event_key
            or str(event.task_id) != task_id
            or event.event_type.value != event_type
            or event.event_id != audit_event_id(event.event_key)
        ):
            raise ValueError("Audit columns disagree with payload")
        return StoredAuditEvent(**event.model_dump(), seq=seq)
    except (TypeError, ValueError) as exc:
        raise TaskStorageError("Stored audit event is invalid") from exc
