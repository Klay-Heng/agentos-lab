"""One business transaction commits a trigger and its original CREATED Task."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter

from agentos.audit.events import make_audit_event
from agentos.contracts import TaskStorageError, TriggerConflictError
from agentos.models import (
    AuditDetails,
    AuditEventType,
    ListLimit,
    Task,
    TaskStatus,
    TriggerAcceptance,
    TriggerEvent,
    TriggerRecord,
)
from agentos.storage import _sqlite
from agentos.storage.audit import append_audit_event
from agentos.storage.tasks import insert_task
from agentos.triggers.identity import slot_text, trigger_digest, trigger_id_for

_SCHEMA = """
CREATE TABLE IF NOT EXISTS triggers (
    trigger_id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    scheduled_for TEXT NOT NULL,
    source TEXT NOT NULL,
    task_request TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id),
    received_at TEXT NOT NULL,
    UNIQUE (schedule_id, scheduled_for)
);
CREATE INDEX IF NOT EXISTS idx_triggers_received ON triggers(received_at, trigger_id);
"""
_FIELDS = (
    "trigger_id",
    "schedule_id",
    "scheduled_for",
    "source",
    "task_request",
    "request_digest",
    "task_id",
    "received_at",
)
_COLUMNS = ", ".join(_FIELDS)
_LIMIT = TypeAdapter(ListLimit)


class SQLiteTriggerRepository:
    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)

    def initialize(self) -> None:
        _sqlite.initialize(self._database_path, _SCHEMA)

    def _open(self) -> sqlite3.Connection:
        connection = _sqlite.connect(self._database_path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
        except BaseException:
            connection.close()
            raise
        return connection

    def get(self, trigger_id: UUID) -> TriggerRecord | None:
        try:
            with closing(self._open()) as connection:
                row = connection.execute(
                    f"SELECT {_COLUMNS} FROM triggers WHERE trigger_id = ?",
                    (str(trigger_id),),
                ).fetchone()
            return _load(row) if row else None
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not read trigger") from exc

    def list(
        self,
        *,
        schedule_id: UUID | None = None,
        task_id: UUID | None = None,
        limit: int = 50,
    ) -> list[TriggerRecord]:
        limit = _LIMIT.validate_python(limit)
        filters, values = [], []
        for field, value in (("schedule_id", schedule_id), ("task_id", task_id)):
            if value is not None:
                filters.append(f"{field} = ?")
                values.append(str(value))
        where = " WHERE " + " AND ".join(filters) if filters else ""
        try:
            with closing(self._open()) as connection:
                rows = connection.execute(
                    f"SELECT {_COLUMNS} FROM triggers{where} "
                    "ORDER BY received_at, trigger_id LIMIT ?",
                    (*values, limit),
                ).fetchall()
            return [_load(row) for row in rows]
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not list triggers") from exc

    def accept(
        self, event: TriggerEvent, task: Task, *, received_at: datetime
    ) -> TriggerAcceptance:
        if (
            task.status is not TaskStatus.CREATED
            or task.task_type != event.task_request.task_type
            or task.input != event.task_request.input
        ):
            raise TriggerConflictError("Candidate task does not match trigger request")
        record = TriggerRecord(
            **event.model_dump(),
            trigger_id=trigger_id_for(event.schedule_id, event.scheduled_for),
            request_digest=trigger_digest(event),
            task_id=task.task_id,
            received_at=received_at,
        )
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not open trigger transaction") from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                f"SELECT {_COLUMNS} FROM triggers WHERE trigger_id = ? "
                "OR (schedule_id = ? AND scheduled_for = ?)",
                (
                    str(record.trigger_id),
                    str(record.schedule_id),
                    slot_text(record.scheduled_for),
                ),
            ).fetchall()
            if rows:
                if len(rows) != 1:
                    raise TaskStorageError("Stored trigger identities disagree")
                saved = _load(rows[0])
                if (
                    saved.trigger_id != record.trigger_id
                    or saved.request_digest != record.request_digest
                ):
                    raise TriggerConflictError(
                        "Trigger identity has a different request"
                    )
                connection.rollback()
                return TriggerAcceptance(record=saved, created=False)
            insert_task(
                connection,
                task,
                trigger_id=record.trigger_id,
                schedule_id=record.schedule_id,
            )
            data = record.model_dump(mode="json")
            data["scheduled_for"] = slot_text(record.scheduled_for)
            data["received_at"] = slot_text(record.received_at)
            data["task_request"] = record.task_request.model_dump_json()
            connection.execute(
                f"INSERT INTO triggers ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(data[field] for field in _FIELDS),
            )
            append_audit_event(
                connection,
                make_audit_event(
                    event_key=f"trigger:{record.trigger_id}:accepted",
                    event_type=AuditEventType.TRIGGER_ACCEPTED,
                    task_id=task.task_id,
                    thread_id=task.thread_id,
                    trigger_id=record.trigger_id,
                    schedule_id=record.schedule_id,
                    event_time=record.received_at,
                    actor="trigger",
                    details=AuditDetails(source=record.source),
                ),
            )
            connection.commit()
            return TriggerAcceptance(record=record, created=True)
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError(
                    "Could not atomically accept trigger and task"
                ) from exc
            raise
        finally:
            connection.close()


def _load(row: tuple) -> TriggerRecord:
    try:
        data = dict(zip(_FIELDS, row, strict=True))
        data["task_request"] = json.loads(data["task_request"])
        record = TriggerRecord.model_validate(data)
        if record.trigger_id != trigger_id_for(
            record.schedule_id, record.scheduled_for
        ) or record.request_digest != trigger_digest(record):
            raise ValueError("Stored trigger has an invalid canonical binding")
        return record
    except (TypeError, ValueError) as exc:
        raise TaskStorageError("Stored trigger is invalid") from exc
