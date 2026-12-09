"""SQLite persistence for phase 2 approval snapshots.

The repository owns atomic state transitions only. Policy, approval business
rules, and tool execution belong to the governance layer.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from agentos.audit.tools import tool_event
from agentos.contracts import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    TaskStorageError,
)
from agentos.models import (
    Approval,
    ApprovalDecisionRequest,
    ApprovalStatus,
    AuditEventType,
)
from agentos.storage import _sqlite
from agentos.storage.audit import SCHEMA as AUDIT_SCHEMA
from agentos.storage.audit import append_audit_event

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    call_key TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    decision_by TEXT,
    reason TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_task_status
    ON approvals (task_id, status);
"""

_COLUMNS: Final = (
    "approval_id, operation_id, task_id, thread_id, call_key, tool_name, "
    "request_digest, status, decision_by, reason, decided_at, created_at, "
    "updated_at"
)

_INSERT: Final = (
    "INSERT INTO approvals (approval_id, operation_id, task_id, thread_id, "
    "call_key, tool_name, request_digest, status, decision_by, reason, "
    "decided_at, created_at, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_DECIDE: Final = (
    "UPDATE approvals SET status = ?, decision_by = ?, reason = ?, "
    "decided_at = ?, updated_at = ? WHERE approval_id = ? AND status = ?"
)

_BINDING_FIELDS: Final = (
    "approval_id",
    "task_id",
    "thread_id",
    "operation_id",
    "call_key",
    "tool_name",
    "request_digest",
)


class SQLiteApprovalRepository:
    """Store validated approval snapshots with atomic decision transitions."""

    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)

    def initialize(self) -> None:
        """Create the approvals table; safe to repeat on an existing database."""
        _sqlite.initialize(self._database_path, _SCHEMA + AUDIT_SCHEMA)

    def create_or_get(self, approval: Approval) -> Approval:
        if approval.status is not ApprovalStatus.PENDING:
            raise ApprovalConflictError(
                f"Approval {approval.approval_id} must be created as PENDING"
            )
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError(
                f"Could not store approval {approval.approval_id}"
            ) from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._find_existing(connection, approval)
            if existing is not None:
                _ensure_same_binding(existing, approval)
                connection.rollback()
                return existing
            self._ensure_task_link(connection, approval)
            try:
                connection.execute(_INSERT, _row_values(approval))
            except sqlite3.IntegrityError as exc:
                raise ApprovalConflictError(
                    f"Approval {approval.approval_id} conflicts with a stored record"
                ) from exc
            append_audit_event(
                connection,
                tool_event(
                    approval,
                    AuditEventType.APPROVAL_REQUESTED,
                    event_time=approval.created_at,
                ),
            )
            connection.commit()
            return approval
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError(
                    f"Could not store approval {approval.approval_id}"
                ) from exc
            raise
        finally:
            connection.close()

    def get(self, approval_id: UUID) -> Approval | None:
        try:
            with closing(self._open()) as connection:
                row = connection.execute(
                    f"SELECT {_COLUMNS} FROM approvals WHERE approval_id = ?",
                    (str(approval_id),),
                ).fetchone()
        except sqlite3.Error as exc:
            raise TaskStorageError(f"Could not read approval {approval_id}") from exc
        if row is None:
            return None
        return _load_approval(row)

    def list(
        self,
        *,
        task_id: UUID | None = None,
        status: ApprovalStatus | None = None,
    ) -> list[Approval]:
        clauses: list[str] = []
        parameters: list[str] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            parameters.append(str(task_id))
        if status is not None:
            clauses.append("status = ?")
            parameters.append(status.value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        query = (
            f"SELECT {_COLUMNS} FROM approvals{where} "
            "ORDER BY created_at ASC, approval_id ASC"
        )
        try:
            with closing(self._open()) as connection:
                rows = connection.execute(query, parameters).fetchall()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not list approvals") from exc
        return [_load_approval(row) for row in rows]

    def decide(
        self,
        approval_id: UUID,
        *,
        decision: ApprovalDecisionRequest,
        decided_at: datetime,
    ) -> Approval:
        try:
            connection = self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError(f"Could not decide approval {approval_id}") from exc
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                f"SELECT {_COLUMNS} FROM approvals WHERE approval_id = ?",
                (str(approval_id),),
            ).fetchone()
            if row is None:
                raise ApprovalNotFoundError(approval_id)
            current = _load_approval(row)
            target = ApprovalStatus(decision.decision.value)
            if current.status is not ApprovalStatus.PENDING:
                if current.status is target:
                    connection.rollback()
                    return current
                raise ApprovalConflictError(
                    f"Approval {approval_id} is already {current.status}"
                )
            snapshot = Approval.model_validate(
                {
                    **current.model_dump(),
                    "status": target,
                    "decision_by": decision.decision_by,
                    "reason": decision.reason,
                    "decided_at": decided_at,
                    "updated_at": max(decided_at, current.updated_at),
                }
            )
            cursor = connection.execute(
                _DECIDE,
                (
                    snapshot.status.value,
                    snapshot.decision_by,
                    snapshot.reason,
                    _sqlite.format_time(snapshot.decided_at),
                    _sqlite.format_time(snapshot.updated_at),
                    str(approval_id),
                    ApprovalStatus.PENDING.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ApprovalConflictError(
                    f"Approval {approval_id} changed while deciding"
                )
            append_audit_event(
                connection,
                tool_event(
                    snapshot,
                    AuditEventType.APPROVAL_APPROVED
                    if target is ApprovalStatus.APPROVED
                    else AuditEventType.APPROVAL_REJECTED,
                    event_time=snapshot.decided_at,
                    reason_code="REJECTED"
                    if target is ApprovalStatus.REJECTED
                    else None,
                ),
            )
            connection.commit()
            return snapshot
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError(
                    f"Could not decide approval {approval_id}"
                ) from exc
            raise
        finally:
            connection.close()

    def _open(self) -> sqlite3.Connection:
        return _sqlite.connect(self._database_path)

    def _find_existing(
        self, connection: sqlite3.Connection, approval: Approval
    ) -> Approval | None:
        rows = connection.execute(
            f"SELECT {_COLUMNS} FROM approvals "
            "WHERE approval_id = ? OR operation_id = ?",
            (str(approval.approval_id), str(approval.operation_id)),
        ).fetchall()
        if not rows:
            return None
        if len(rows) > 1:
            raise ApprovalConflictError(
                f"Approval {approval.approval_id} conflicts with another record"
            )
        return _load_approval(rows[0])

    @staticmethod
    def _ensure_task_link(connection: sqlite3.Connection, approval: Approval) -> None:
        row = connection.execute(
            "SELECT thread_id FROM tasks WHERE task_id = ?",
            (str(approval.task_id),),
        ).fetchone()
        if row is None or row[0] != str(approval.thread_id):
            raise ApprovalConflictError(
                f"Approval {approval.approval_id} has no matching task/thread"
            )


def _ensure_same_binding(existing: Approval, candidate: Approval) -> None:
    for field in _BINDING_FIELDS:
        if getattr(existing, field) != getattr(candidate, field):
            raise ApprovalConflictError(
                f"Approval {candidate.approval_id} changed immutable binding"
            )


def _row_values(approval: Approval) -> tuple[object, ...]:
    return (
        str(approval.approval_id),
        str(approval.operation_id),
        str(approval.task_id),
        str(approval.thread_id),
        approval.call_key,
        approval.tool_name,
        approval.request_digest,
        approval.status.value,
        approval.decision_by,
        approval.reason,
        _optional_time(approval.decided_at),
        _sqlite.format_time(approval.created_at),
        _sqlite.format_time(approval.updated_at),
    )


def _load_approval(row: tuple[object, ...]) -> Approval:
    try:
        return _approval_from_row(row)
    except (TypeError, ValueError) as exc:
        raise TaskStorageError("Stored approval is invalid") from exc


def _approval_from_row(row: tuple[object, ...]) -> Approval:
    (
        approval_id,
        operation_id,
        task_id,
        thread_id,
        call_key,
        tool_name,
        request_digest,
        status,
        decision_by,
        reason,
        decided_at,
        created_at,
        updated_at,
    ) = row
    return Approval.model_validate(
        {
            "approval_id": approval_id,
            "operation_id": operation_id,
            "task_id": task_id,
            "thread_id": thread_id,
            "call_key": call_key,
            "tool_name": tool_name,
            "request_digest": request_digest,
            "status": status,
            "decision_by": decision_by,
            "reason": reason,
            "decided_at": _optional_parsed_time(decided_at),
            "created_at": _sqlite.parse_time(created_at),
            "updated_at": _sqlite.parse_time(updated_at),
        }
    )


def _optional_time(value: datetime | None) -> str | None:
    return _sqlite.format_time(value) if value is not None else None


def _optional_parsed_time(value: object) -> datetime | None:
    return _sqlite.parse_time(value) if value is not None else None
