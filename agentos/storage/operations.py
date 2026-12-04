"""SQLite persistence for phase 2 tool operations.

The repository grants execution eligibility with an atomic claim. Callers must
not invoke a tool without a committed PENDING -> EXECUTING transition.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Final, Literal
from uuid import UUID

from agentos.contracts import (
    TaskStorageError,
    ToolOperationConflictError,
    ToolOperationNotFoundError,
)
from agentos.models import (
    TaskResult,
    ToolOperation,
    ToolOperationError,
    ToolOperationStatus,
)
from agentos.storage import _sqlite

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS tool_operations (
    operation_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    call_key TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    error_json TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (task_id, call_key)
);
"""

_COLUMNS: Final = (
    "operation_id, task_id, thread_id, call_key, tool_name, request_digest, "
    "status, result_json, error_json, started_at, finished_at, created_at, "
    "updated_at"
)

_INSERT: Final = (
    "INSERT INTO tool_operations (operation_id, task_id, thread_id, call_key, "
    "tool_name, request_digest, status, result_json, error_json, started_at, "
    "finished_at, created_at, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_CLAIM: Final = (
    "UPDATE tool_operations SET status = ?, started_at = ?, updated_at = ? "
    "WHERE operation_id = ? AND status = ?"
)

_FINISH: Final = (
    "UPDATE tool_operations SET status = ?, result_json = ?, error_json = ?, "
    "finished_at = ?, updated_at = ? WHERE operation_id = ? AND status = ?"
)

_BINDING_FIELDS: Final = (
    "operation_id",
    "task_id",
    "thread_id",
    "call_key",
    "tool_name",
    "request_digest",
)


class SQLiteToolOperationRepository:
    """Store validated tool operations with atomic claim/finish transitions."""

    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)

    def initialize(self) -> None:
        """Create the tool_operations table; safe to repeat."""
        _sqlite.initialize(self._database_path, _SCHEMA)

    def create_or_get(self, operation: ToolOperation) -> ToolOperation:
        if operation.status is not ToolOperationStatus.PENDING:
            raise ToolOperationConflictError(
                f"Operation {operation.operation_id} must be created as PENDING"
            )
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError(
                f"Could not store operation {operation.operation_id}"
            ) from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._find_existing(connection, operation)
            if existing is not None:
                _ensure_same_binding(existing, operation)
                connection.rollback()
                return existing
            self._ensure_task_link(connection, operation)
            try:
                connection.execute(_INSERT, _row_values(operation))
            except sqlite3.IntegrityError as exc:
                raise ToolOperationConflictError(
                    f"Operation {operation.operation_id} conflicts with a stored record"
                ) from exc
            connection.commit()
            return operation
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError(
                    f"Could not store operation {operation.operation_id}"
                ) from exc
            raise
        finally:
            connection.close()

    def get(self, operation_id: UUID) -> ToolOperation | None:
        try:
            with closing(self._open()) as connection:
                row = connection.execute(
                    f"SELECT {_COLUMNS} FROM tool_operations WHERE operation_id = ?",
                    (str(operation_id),),
                ).fetchone()
        except sqlite3.Error as exc:
            raise TaskStorageError(f"Could not read operation {operation_id}") from exc
        if row is None:
            return None
        return _load_operation(row)

    def claim(self, operation_id: UUID, *, started_at: datetime) -> ToolOperation:
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError(f"Could not claim operation {operation_id}") from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._load_current(connection, operation_id)
            if current.status is not ToolOperationStatus.PENDING:
                raise ToolOperationConflictError(
                    f"Operation {operation_id} is {current.status}, not PENDING"
                )
            snapshot = ToolOperation.model_validate(
                {
                    **current.model_dump(),
                    "status": ToolOperationStatus.EXECUTING,
                    "started_at": started_at,
                    "updated_at": max(started_at, current.updated_at),
                }
            )
            cursor = connection.execute(
                _CLAIM,
                (
                    snapshot.status.value,
                    _sqlite.format_time(snapshot.started_at),
                    _sqlite.format_time(snapshot.updated_at),
                    str(operation_id),
                    ToolOperationStatus.PENDING.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ToolOperationConflictError(
                    f"Operation {operation_id} changed while claiming"
                )
            connection.commit()
            return snapshot
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError(
                    f"Could not claim operation {operation_id}"
                ) from exc
            raise
        finally:
            connection.close()

    def finish(
        self,
        operation_id: UUID,
        *,
        status: Literal[ToolOperationStatus.SUCCEEDED, ToolOperationStatus.FAILED],
        finished_at: datetime,
        result: TaskResult | None = None,
        error: ToolOperationError | None = None,
    ) -> ToolOperation:
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError(
                f"Could not finish operation {operation_id}"
            ) from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._load_current(connection, operation_id)
            if current.status is not ToolOperationStatus.EXECUTING:
                raise ToolOperationConflictError(
                    f"Operation {operation_id} is {current.status}, not EXECUTING"
                )
            snapshot = ToolOperation.model_validate(
                {
                    **current.model_dump(),
                    "status": status,
                    "result": result,
                    "error": error,
                    "finished_at": finished_at,
                    "updated_at": max(finished_at, current.updated_at),
                }
            )
            cursor = connection.execute(
                _FINISH,
                (
                    snapshot.status.value,
                    _dump_optional(snapshot.result),
                    _dump_optional(snapshot.error),
                    _sqlite.format_time(snapshot.finished_at),
                    _sqlite.format_time(snapshot.updated_at),
                    str(operation_id),
                    ToolOperationStatus.EXECUTING.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ToolOperationConflictError(
                    f"Operation {operation_id} changed while finishing"
                )
            connection.commit()
            return snapshot
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError(
                    f"Could not finish operation {operation_id}"
                ) from exc
            raise
        finally:
            connection.close()

    def _open(self) -> sqlite3.Connection:
        return _sqlite.connect(self._database_path)

    def _load_current(
        self, connection: sqlite3.Connection, operation_id: UUID
    ) -> ToolOperation:
        row = connection.execute(
            f"SELECT {_COLUMNS} FROM tool_operations WHERE operation_id = ?",
            (str(operation_id),),
        ).fetchone()
        if row is None:
            raise ToolOperationNotFoundError(f"Operation {operation_id} was not found")
        return _load_operation(row)

    def _find_existing(
        self, connection: sqlite3.Connection, operation: ToolOperation
    ) -> ToolOperation | None:
        rows = connection.execute(
            f"SELECT {_COLUMNS} FROM tool_operations "
            "WHERE operation_id = ? OR (task_id = ? AND call_key = ?)",
            (
                str(operation.operation_id),
                str(operation.task_id),
                operation.call_key,
            ),
        ).fetchall()
        if not rows:
            return None
        if len(rows) > 1:
            raise ToolOperationConflictError(
                f"Operation {operation.operation_id} conflicts with another record"
            )
        return _load_operation(rows[0])

    @staticmethod
    def _ensure_task_link(
        connection: sqlite3.Connection, operation: ToolOperation
    ) -> None:
        row = connection.execute(
            "SELECT thread_id FROM tasks WHERE task_id = ?",
            (str(operation.task_id),),
        ).fetchone()
        if row is None or row[0] != str(operation.thread_id):
            raise ToolOperationConflictError(
                f"Operation {operation.operation_id} has no matching task/thread"
            )


def _ensure_same_binding(existing: ToolOperation, candidate: ToolOperation) -> None:
    for field in _BINDING_FIELDS:
        if getattr(existing, field) != getattr(candidate, field):
            raise ToolOperationConflictError(
                f"Operation {candidate.operation_id} changed immutable binding"
            )


def _row_values(operation: ToolOperation) -> tuple[object, ...]:
    return (
        str(operation.operation_id),
        str(operation.task_id),
        str(operation.thread_id),
        operation.call_key,
        operation.tool_name,
        operation.request_digest,
        operation.status.value,
        _dump_optional(operation.result),
        _dump_optional(operation.error),
        _optional_time(operation.started_at),
        _optional_time(operation.finished_at),
        _sqlite.format_time(operation.created_at),
        _sqlite.format_time(operation.updated_at),
    )


def _load_operation(row: tuple[object, ...]) -> ToolOperation:
    try:
        return _operation_from_row(row)
    except (TypeError, ValueError) as exc:
        raise TaskStorageError("Stored tool operation is invalid") from exc


def _operation_from_row(row: tuple[object, ...]) -> ToolOperation:
    (
        operation_id,
        task_id,
        thread_id,
        call_key,
        tool_name,
        request_digest,
        status,
        result_json,
        error_json,
        started_at,
        finished_at,
        created_at,
        updated_at,
    ) = row
    return ToolOperation.model_validate(
        {
            "operation_id": operation_id,
            "task_id": task_id,
            "thread_id": thread_id,
            "call_key": call_key,
            "tool_name": tool_name,
            "request_digest": request_digest,
            "status": status,
            "result": (json.loads(result_json) if result_json is not None else None),
            "error": (
                ToolOperationError.model_validate_json(error_json)
                if error_json is not None
                else None
            ),
            "started_at": _optional_parsed_time(started_at),
            "finished_at": _optional_parsed_time(finished_at),
            "created_at": _sqlite.parse_time(created_at),
            "updated_at": _sqlite.parse_time(updated_at),
        }
    )


def _dump_optional(
    value: TaskResult | ToolOperationError | None,
) -> str | None:
    return value.model_dump_json() if value is not None else None


def _optional_time(value: datetime | None) -> str | None:
    return _sqlite.format_time(value) if value is not None else None


def _optional_parsed_time(value: object) -> datetime | None:
    return _sqlite.parse_time(value) if value is not None else None
