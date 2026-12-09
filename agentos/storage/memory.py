"""Atomic business-item claims and owner-checked completion in the task database."""

import sqlite3
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import TypeAdapter

from agentos.contracts import MemoryConflictError, TaskStorageError
from agentos.models import (
    AuditEvent,
    AuditEventType,
    ItemKey,
    ItemProcessingError,
    ListLimit,
    MemoryClaim,
    MemoryScope,
    PaperSummary,
    ProcessedItem,
    ProcessingStatus,
    TaskResult,
)
from agentos.storage import _sqlite
from agentos.storage.audit import append_audit_event

_SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_items (
    scope TEXT NOT NULL,
    item_key TEXT NOT NULL,
    identity_kind TEXT NOT NULL,
    normalized_identity TEXT NOT NULL,
    identity_version INTEGER NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    status TEXT NOT NULL,
    result_json TEXT,
    error_json TEXT,
    processed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (scope, item_key)
);
CREATE INDEX IF NOT EXISTS idx_processed_items_status
    ON processed_items(status, created_at, item_key);
"""
_FIELDS = (
    "scope",
    "item_key",
    "identity_kind",
    "normalized_identity",
    "identity_version",
    "task_id",
    "status",
    "result_json",
    "error_json",
    "processed_at",
    "created_at",
    "updated_at",
)
_COLUMNS = ", ".join(_FIELDS)
_SELECT = f"SELECT {_COLUMNS} FROM processed_items WHERE scope = ? AND item_key = ?"
_INSERT = (
    f"INSERT INTO processed_items ({_COLUMNS}) "
    f"VALUES ({', '.join('?' for _ in _FIELDS)})"
)
_LIMIT = TypeAdapter(ListLimit)
_KEY = TypeAdapter(ItemKey)
_STATUS = TypeAdapter(ProcessingStatus)


class SQLiteMemoryRepository:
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

    def claim(
        self, candidate: ProcessedItem, *, event: AuditEvent | None = None
    ) -> MemoryClaim:
        # P4-02 persists both processing scopes; old rows keep their own semantics.
        _check_scope(candidate.scope)
        if candidate.status is not ProcessingStatus.PROCESSING:
            raise MemoryConflictError("New memory claim must be PROCESSING")
        _validate_identity(candidate)
        _check_event(candidate, event, AuditEventType.ITEM_CLAIMED)
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not open memory transaction") from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                _SELECT,
                (candidate.scope, candidate.item_key),
            ).fetchone()
            if row is not None:
                saved = _load(row)
                if any(
                    getattr(saved, field) != getattr(candidate, field)
                    for field in (
                        "identity_kind",
                        "normalized_identity",
                        "identity_version",
                    )
                ):
                    raise MemoryConflictError("Memory identity does not match")
                connection.rollback()
                return MemoryClaim(record=saved, acquired=False)
            if (
                connection.execute(
                    "SELECT task_id FROM tasks WHERE task_id = ?",
                    (str(candidate.task_id),),
                ).fetchone()
                is None
            ):
                raise MemoryConflictError("Memory owner task does not exist")
            connection.execute(
                _INSERT,
                _values(candidate),
            )
            if event is not None:
                append_audit_event(connection, event)
            connection.commit()
            return MemoryClaim(record=candidate, acquired=True)
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError("Could not claim memory item") from exc
            raise
        finally:
            connection.close()

    def get(self, scope: MemoryScope, item_key: str) -> ProcessedItem | None:
        _check_scope(scope)
        item_key = _KEY.validate_python(item_key)
        try:
            with closing(self._open()) as connection:
                row = connection.execute(
                    _SELECT,
                    (scope, item_key),
                ).fetchone()
            return _load(row) if row else None
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not read memory item") from exc

    def finish(
        self,
        scope: MemoryScope,
        item_key: str,
        *,
        task_id: UUID,
        status: Literal[ProcessingStatus.PROCESSED, ProcessingStatus.FAILED],
        updated_at: datetime,
        result: TaskResult | PaperSummary | None = None,
        error: ItemProcessingError | None = None,
        event: AuditEvent | None = None,
    ) -> ProcessedItem:
        _check_scope(scope)
        item_key = _KEY.validate_python(item_key)
        if status not in (ProcessingStatus.PROCESSED, ProcessingStatus.FAILED):
            raise MemoryConflictError("Memory finish requires a terminal status")
        _check_result_scope(scope, result)
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not open memory transaction") from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                _SELECT,
                (scope, item_key),
            ).fetchone()
            if row is None:
                raise MemoryConflictError("Expected memory item is missing")
            current = _load(row)
            if (
                current.task_id != task_id
                or current.status is not ProcessingStatus.PROCESSING
            ):
                raise MemoryConflictError(
                    "Memory claim is not owned or is already complete"
                )
            snapshot = ProcessedItem.model_validate(
                {
                    **current.model_dump(),
                    "status": status,
                    "result": result,
                    "error": error,
                    "updated_at": updated_at,
                    "processed_at": updated_at
                    if status == ProcessingStatus.PROCESSED
                    else None,
                }
            )
            if snapshot.updated_at < current.updated_at:
                raise MemoryConflictError("Memory update time cannot move backwards")
            _check_event(
                snapshot,
                event,
                AuditEventType.ITEM_PROCESSED
                if status == ProcessingStatus.PROCESSED
                else AuditEventType.ITEM_FAILED,
            )
            cursor = connection.execute(
                "UPDATE processed_items SET status = ?, result_json = ?, "
                "error_json = ?, "
                "processed_at = ?, updated_at = ? "
                "WHERE scope = ? AND item_key = ? AND task_id = ? AND status = ?",
                (
                    snapshot.status.value,
                    _dump(snapshot.result),
                    _dump(snapshot.error),
                    _time(snapshot.processed_at),
                    _time(snapshot.updated_at),
                    scope,
                    item_key,
                    str(task_id),
                    ProcessingStatus.PROCESSING.value,
                ),
            )
            if cursor.rowcount != 1:
                raise MemoryConflictError("Memory item changed while finishing")
            if event is not None:
                append_audit_event(connection, event)
            connection.commit()
            return snapshot
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError("Could not finish memory item") from exc
            raise
        finally:
            connection.close()

    def list(
        self,
        *,
        scope: MemoryScope = "papers",
        item_key: str | None = None,
        status: ProcessingStatus | None = None,
        limit: int = 50,
    ) -> list[ProcessedItem]:
        limit = _LIMIT.validate_python(limit)
        _check_scope(scope)
        clauses, parameters = ["scope = ?"], [scope]
        if item_key is not None:
            clauses.append("item_key = ?")
            parameters.append(_KEY.validate_python(item_key))
        if status is not None:
            clauses.append("status = ?")
            parameters.append(_STATUS.validate_python(status).value)
        try:
            with closing(self._open()) as connection:
                rows = connection.execute(
                    f"SELECT {_COLUMNS} FROM processed_items "
                    f"WHERE {' AND '.join(clauses)} "
                    "ORDER BY created_at, item_key LIMIT ?",
                    (*parameters, limit),
                ).fetchall()
            return [_load(row) for row in rows]
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not list memory items") from exc


_VALID_SCOPES = ("papers", "paper_briefing:v1")


def _check_event(
    record: ProcessedItem, event: AuditEvent | None, kind: AuditEventType
) -> None:
    if event is None:
        return
    if (
        event.event_type is not kind
        or event.task_id != record.task_id
        or event.actor != "memory"
        or event.details.scope != record.scope
        or event.details.owner_task_id != record.task_id
        or event.details.item_sha256
        != sha256(record.item_key.encode("utf-8")).hexdigest()
    ):
        raise MemoryConflictError("Memory audit event does not match the saved fact")


def _check_scope(scope: str) -> None:
    if scope not in _VALID_SCOPES:
        raise MemoryConflictError("Unsupported memory scope")


def _check_result_scope(
    scope: MemoryScope, result: TaskResult | PaperSummary | None
) -> None:
    if result is None:
        return
    expected = PaperSummary if scope == "paper_briefing:v1" else TaskResult
    if not isinstance(result, expected):
        raise MemoryConflictError("Memory result does not match its scope")


def _validate_identity(record: ProcessedItem) -> None:
    if record.item_key != f"{record.identity_kind}:{record.normalized_identity}":
        raise MemoryConflictError("Memory key does not match its normalized identity")


def _dump(value: TaskResult | PaperSummary | ItemProcessingError | None) -> str | None:
    return value.model_dump_json() if value is not None else None


def _time(value: datetime | None) -> str | None:
    return _sqlite.format_time(value) if value is not None else None


def _values(record: ProcessedItem) -> tuple:
    return (
        record.scope,
        record.item_key,
        record.identity_kind,
        record.normalized_identity,
        record.identity_version,
        str(record.task_id),
        record.status.value,
        _dump(record.result),
        _dump(record.error),
        _time(record.processed_at),
        _time(record.created_at),
        _time(record.updated_at),
    )


def _load(row: tuple) -> ProcessedItem:
    try:
        data = dict(zip(_FIELDS, row, strict=True))
        result = data.pop("result_json")
        error = data.pop("error_json")
        record = ProcessedItem.model_validate(
            {
                **data,
                "result": _parse_result(data["scope"], result),
                "error": ItemProcessingError.model_validate_json(error)
                if error is not None
                else None,
            }
        )
        _validate_identity(record)
        return record
    except (TypeError, ValueError, MemoryConflictError) as exc:
        raise TaskStorageError("Stored memory item is invalid") from exc


def _parse_result(scope: str, value: str | None) -> TaskResult | PaperSummary | None:
    if value is None:
        return None
    model = PaperSummary if scope == "paper_briefing:v1" else TaskResult
    return model.model_validate_json(value)
