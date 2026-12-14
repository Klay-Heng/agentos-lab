"""Immutable research facts and atomic ownership/call budgets in the business DB."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from agentos.audit.events import make_audit_event
from agentos.contracts import TaskResumeConflictError, TaskStorageError
from agentos.models import (
    AuditDetails,
    AuditEvent,
    AuditEventType,
    ResearchAnalysis,
    ResearchBatch,
    ResearchModelCall,
    ResearchPreparation,
    RetrievalManifest,
)
from agentos.research.contracts import ResearchFailure, digest
from agentos.storage import _sqlite
from agentos.storage.audit import append_audit_event

_SCHEMA = """
CREATE TABLE IF NOT EXISTS research_schema_versions (
    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_records (
    kind TEXT NOT NULL, record_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id), payload_json TEXT NOT NULL,
    PRIMARY KEY (kind, record_id)
);
CREATE INDEX IF NOT EXISTS research_records_task ON research_records(task_id, kind);
CREATE TABLE IF NOT EXISTS research_items (
    subscription_id TEXT NOT NULL, profile TEXT NOT NULL, paper_key TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    status TEXT NOT NULL, analysis_id TEXT,
    PRIMARY KEY (subscription_id, profile, paper_key)
);
CREATE TABLE IF NOT EXISTS research_model_calls (
    call_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
    budget_day TEXT NOT NULL, provider TEXT NOT NULL, status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_failures (
    task_id TEXT NOT NULL REFERENCES tasks(task_id), paper_digest TEXT NOT NULL,
    reason_code TEXT NOT NULL, call_id TEXT,
    PRIMARY KEY (task_id, paper_digest)
);
INSERT OR IGNORE INTO research_schema_versions
VALUES (1, strftime('%Y-%m-%dT%H:%M:%fZ','now'));
"""
_MODELS = {
    "manifest": RetrievalManifest,
    "analysis": ResearchAnalysis,
    "preparation": ResearchPreparation,
    "batch": ResearchBatch,
}
_EVENTS = {
    "manifest": AuditEventType.RESEARCH_MANIFEST_SAVED,
    "analysis": AuditEventType.RESEARCH_ANALYSIS_SAVED,
    "preparation": AuditEventType.RESEARCH_PREPARED,
    "batch": AuditEventType.RESEARCH_BATCH_SAVED,
}


class ResearchRepository:
    def __init__(self, path: str | Path):
        self.path = path

    def initialize(self) -> None:
        _sqlite.initialize(self.path, _SCHEMA)

    def _open(self):
        connection = _sqlite.connect(self.path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
        except BaseException:
            connection.close()
            raise
        return connection

    @contextmanager
    def _transaction(self):
        try:
            with closing(self._open()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                    connection.commit()
                except BaseException:
                    _sqlite.rollback(connection)
                    raise
        except sqlite3.Error:
            raise TaskStorageError("Research persistence failed") from None

    def _event(self, connection, task_id, step, event_type, **details):
        owner = connection.execute(
            "SELECT thread_id FROM tasks WHERE task_id = ?", (str(task_id),)
        ).fetchone()
        if owner is None:
            raise TaskStorageError("Research fact has no task")
        append_audit_event(
            connection,
            make_audit_event(
                event_key=f"research:{task_id}:{step}",
                event_type=event_type,
                task_id=task_id,
                thread_id=UUID(owner[0]),
                actor="workflow",
                event_time=datetime.now(UTC),
                details=AuditDetails(**details),
            ),
        )

    @staticmethod
    def _decode(kind, row):
        if row is None:
            return None
        try:
            value = _MODELS[kind].model_validate_json(row[1])
            if hasattr(value, "task_id") and str(value.task_id) != row[0]:
                raise ValueError("Owner mismatch")
            return value
        except (ValueError, ValidationError):
            raise TaskStorageError("Research record is corrupt") from None

    @staticmethod
    def _identity(kind, value, task_id):
        if kind == "manifest":
            return value.manifest_id
        if kind == "analysis":
            return value.analysis_id
        return UUID(str(task_id))

    def get(self, kind: str, record_id: UUID):
        if kind not in _MODELS:
            raise ValueError("Unknown research record type")
        try:
            with closing(self._open()) as connection:
                row = connection.execute(
                    "SELECT task_id, payload_json FROM research_records "
                    "WHERE kind = ? AND record_id = ?",
                    (kind, str(record_id)),
                ).fetchone()
                value = self._decode(kind, row)
                if value is not None:
                    if self._identity(kind, value, row[0]) != record_id:
                        raise TaskStorageError("Research record identity is corrupt")
                    proof = connection.execute(
                        "SELECT payload_json FROM audit_events WHERE event_key = ?",
                        (f"research:{row[0]}:{kind}:{record_id}",),
                    ).fetchone()
                    try:
                        event = (
                            AuditEvent.model_validate_json(proof[0]) if proof else None
                        )
                    except ValueError:
                        raise TaskStorageError("Research proof is corrupt") from None
                    if event is None or event.details.research_digest != digest(value):
                        raise TaskResumeConflictError("Research proof does not match")
            return value
        except sqlite3.Error:
            raise TaskStorageError("Could not read research record") from None

    def _save(self, connection, kind, record_id, task_id, value):
        value = _MODELS[kind].model_validate(value.model_dump())
        if hasattr(value, "task_id") and value.task_id != task_id:
            raise TaskResumeConflictError("Research record owner does not match")
        if self._identity(kind, value, task_id) != record_id:
            raise TaskResumeConflictError("Research record identity does not match")
        row = connection.execute(
            "SELECT task_id, payload_json FROM research_records "
            "WHERE kind = ? AND record_id = ?",
            (kind, str(record_id)),
        ).fetchone()
        if row is not None:
            if row[0] != str(task_id) or self._decode(kind, row) != value:
                raise TaskResumeConflictError("Research fact is immutable")
            return
        connection.execute(
            "INSERT INTO research_records VALUES (?, ?, ?, ?)",
            (kind, str(record_id), str(task_id), value.model_dump_json()),
        )
        self._event(
            connection,
            task_id,
            f"{kind}:{record_id}",
            _EVENTS[kind],
            research_digest=digest(value),
        )

    def save(self, kind, record_id, task_id, value):
        with self._transaction() as connection:
            self._save(connection, kind, record_id, task_id, value)

    def claim(self, request, paper_key: str, task_id: UUID, *, simulation=False) -> str:
        with self._transaction() as connection:
            return self._claim(connection, request, paper_key, task_id, simulation)

    def claim_and_start(
        self,
        request,
        paper_key: str,
        task_id: UUID,
        call: ResearchModelCall,
        *,
        daily_limit: int,
        task_limit: int,
        simulation=False,
    ) -> str:
        """Commit ownership, budget and audit together before any model request."""
        call = self._validate_start(call)
        if call.task_id != task_id or call.paper_key != paper_key:
            raise TaskResumeConflictError("Model call ownership mismatch")
        if simulation != (call.provider == "fake"):
            raise TaskResumeConflictError("Model call simulation mismatch")
        with self._transaction() as connection:
            state = self._claim(connection, request, paper_key, task_id, simulation)
            if state == "ACQUIRED":
                self._start_call(connection, call, daily_limit, task_limit)
            return state

    def _claim(self, connection, request, paper_key, task_id, simulation):
        profile = (
            "simulation:" if simulation else "online:"
        ) + request.processing_profile_version
        key = (request.subscription_id, profile, paper_key)
        row = connection.execute(
            "SELECT task_id, status FROM research_items "
            "WHERE subscription_id = ? AND profile = ? AND paper_key = ?",
            key,
        ).fetchone()
        if row is not None:
            if row[1] == "PROCESSED":
                state = "OWN" if row[0] == str(task_id) else "DUPLICATE"
                if state == "DUPLICATE":
                    self._event(
                        connection,
                        task_id,
                        f"duplicate:{digest(paper_key)}",
                        AuditEventType.RESEARCH_DUPLICATE,
                        research_digest=digest(paper_key),
                    )
                return state
            raise ResearchFailure("ITEM_BLOCKED")
        connection.execute(
            "INSERT INTO research_items VALUES (?, ?, ?, ?, 'PROCESSING', NULL)",
            (*key, str(task_id)),
        )
        self._event(
            connection,
            task_id,
            f"claimed:{digest(paper_key)}",
            AuditEventType.RESEARCH_ITEM_CLAIMED,
            research_digest=digest(paper_key),
        )
        return "ACQUIRED"

    @staticmethod
    def _validate_start(call):
        call = ResearchModelCall.model_validate(call.model_dump())
        if call.status != "STARTED":
            raise ValueError("Only STARTED calls can be reserved")
        return call

    def start_call(self, call: ResearchModelCall, *, daily_limit: int, task_limit: int):
        call = self._validate_start(call)
        with self._transaction() as connection:
            self._start_call(connection, call, daily_limit, task_limit)

    def _start_call(self, connection, call, daily_limit, task_limit):
        if connection.execute(
            "SELECT 1 FROM research_model_calls WHERE call_id = ?",
            (str(call.call_id),),
        ).fetchone():
            raise ResearchFailure("ITEM_BLOCKED")
        day = call.created_at.astimezone(UTC).date().isoformat()
        used = connection.execute(
            "SELECT COUNT(*) FROM research_model_calls "
            "WHERE budget_day = ? AND provider != 'fake'",
            (day,),
        ).fetchone()[0]
        active = connection.execute(
            "SELECT 1 FROM research_model_calls "
            "WHERE status = 'STARTED' AND provider != 'fake' LIMIT 1"
        ).fetchone()
        task_used = connection.execute(
            "SELECT COUNT(*) FROM research_model_calls WHERE task_id = ?",
            (str(call.task_id),),
        ).fetchone()[0]
        if task_used >= task_limit or (
            call.provider != "fake" and (used >= daily_limit or active)
        ):
            raise ResearchFailure("BUDGET_EXHAUSTED")
        connection.execute(
            "INSERT INTO research_model_calls VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(call.call_id),
                str(call.task_id),
                day,
                call.provider,
                call.status,
                call.model_dump_json(),
            ),
        )
        self._event(
            connection,
            call.task_id,
            f"call:{call.call_id}:started",
            AuditEventType.RESEARCH_MODEL_STARTED,
            research_digest=call.input_digest,
            model_call_id=call.call_id,
        )

    def complete(self, request, analysis: ResearchAnalysis, *, simulation=False):
        analysis = ResearchAnalysis.model_validate(analysis.model_dump())
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM research_model_calls "
                "WHERE call_id = ? AND status = 'STARTED'",
                (str(analysis.analysis_id),),
            ).fetchone()
            if row is None:
                raise TaskResumeConflictError("Model call is not pending")
            call = self._decode_call(row[0])
            if (
                call.call_id != analysis.analysis_id
                or call.task_id != analysis.task_id
                or call.paper_key != analysis.paper_key
                or call.input_digest != digest(analysis.input_text)
                or call.provider != analysis.provider
                or call.model != analysis.model
            ):
                raise TaskResumeConflictError("Analysis does not match its model call")
            updated = ResearchModelCall(
                **{
                    **call.model_dump(),
                    "status": "SUCCEEDED",
                    "usage": analysis.usage,
                    "finished_at": datetime.now(UTC),
                }
            )
            connection.execute(
                "UPDATE research_model_calls SET status = ?, payload_json = ? "
                "WHERE call_id = ?",
                (updated.status, updated.model_dump_json(), str(call.call_id)),
            )
            self._save(
                connection, "analysis", analysis.analysis_id, analysis.task_id, analysis
            )
            changed = connection.execute(
                "UPDATE research_items SET status = 'PROCESSED', analysis_id = ? "
                "WHERE subscription_id = ? AND profile = ? AND paper_key = ? "
                "AND task_id = ? AND status = 'PROCESSING'",
                (
                    str(analysis.analysis_id),
                    request.subscription_id,
                    ("simulation:" if simulation else "online:")
                    + request.processing_profile_version,
                    analysis.paper_key,
                    str(analysis.task_id),
                ),
            ).rowcount
            if changed != 1:
                raise TaskResumeConflictError("Research ownership changed")
            self._event(
                connection,
                analysis.task_id,
                f"call:{call.call_id}:finished",
                AuditEventType.RESEARCH_MODEL_FINISHED,
                research_digest=digest(analysis),
                model_call_id=call.call_id,
            )

    @staticmethod
    def _decode_call(payload):
        try:
            return ResearchModelCall.model_validate_json(payload)
        except ValueError:
            raise TaskStorageError("Research model call is corrupt") from None

    def validate_completed(self, request, analysis):
        profile = (
            "simulation:" if analysis.provider == "fake" else "online:"
        ) + request.processing_profile_version
        try:
            with closing(self._open()) as connection:
                item = connection.execute(
                    "SELECT task_id, status, analysis_id FROM research_items "
                    "WHERE subscription_id = ? AND profile = ? AND paper_key = ?",
                    (request.subscription_id, profile, analysis.paper_key),
                ).fetchone()
                row = connection.execute(
                    "SELECT payload_json FROM research_model_calls WHERE call_id = ?",
                    (str(analysis.analysis_id),),
                ).fetchone()
            call = self._decode_call(row[0]) if row else None
            if (
                item != (str(analysis.task_id), "PROCESSED", str(analysis.analysis_id))
                or call is None
            ):
                raise TaskResumeConflictError("Research ownership is inconsistent")
            if (
                call.status != "SUCCEEDED"
                or call.task_id != analysis.task_id
                or call.paper_key != analysis.paper_key
                or call.provider != analysis.provider
                or call.model != analysis.model
                or call.usage != analysis.usage
                or call.input_digest != digest(analysis.input_text)
            ):
                raise TaskResumeConflictError("Research call outcome is inconsistent")
        except sqlite3.Error:
            raise TaskStorageError("Could not validate research ownership") from None

    def fail(
        self,
        task_id: UUID,
        paper_key: str,
        failure: ResearchFailure,
        call_id: UUID | None,
    ):
        with self._transaction() as connection:
            if call_id is not None:
                row = connection.execute(
                    "SELECT payload_json FROM research_model_calls "
                    "WHERE call_id = ? AND status = 'STARTED'",
                    (str(call_id),),
                ).fetchone()
                if row is not None:
                    call = self._decode_call(row[0])
                    if call.task_id != task_id:
                        raise TaskResumeConflictError("Model call ownership mismatch")
                    status = (
                        "OUTCOME_UNKNOWN"
                        if failure.code == "OUTCOME_UNKNOWN"
                        else "FAILED"
                    )
                    updated = ResearchModelCall(
                        **{
                            **call.model_dump(),
                            "status": status,
                            "reason_code": failure.code,
                            "usage": failure.usage,
                            "finished_at": datetime.now(UTC),
                        }
                    )
                    connection.execute(
                        "UPDATE research_model_calls SET status = ?, payload_json = ? "
                        "WHERE call_id = ?",
                        (status, updated.model_dump_json(), str(call_id)),
                    )
            connection.execute(
                "UPDATE research_items SET status = 'FAILED' "
                "WHERE task_id = ? AND paper_key = ? AND status = 'PROCESSING'",
                (str(task_id), paper_key),
            )
            connection.execute(
                "INSERT OR IGNORE INTO research_failures VALUES (?, ?, ?, ?)",
                (
                    str(task_id),
                    digest(paper_key),
                    failure.code,
                    str(call_id) if call_id else None,
                ),
            )
            self._event(
                connection,
                task_id,
                f"failed:{digest(paper_key)}",
                AuditEventType.RESEARCH_FAILED,
                research_digest=digest(failure.code),
                model_call_id=call_id,
                research_reason_code=failure.code,
            )

    def report(self, task_id: UUID):
        try:
            with closing(self._open()) as connection:
                connection.execute("BEGIN")
                rows = connection.execute(
                    "SELECT kind, record_id, task_id, payload_json "
                    "FROM research_records WHERE task_id = ? ORDER BY kind, record_id",
                    (str(task_id),),
                ).fetchall()
                calls = connection.execute(
                    "SELECT payload_json FROM research_model_calls "
                    "WHERE task_id = ? ORDER BY call_id",
                    (str(task_id),),
                ).fetchall()
                items = connection.execute(
                    "SELECT subscription_id, profile, paper_key, status, analysis_id "
                    "FROM research_items WHERE task_id = ? ORDER BY paper_key",
                    (str(task_id),),
                ).fetchall()
                failures = connection.execute(
                    "SELECT paper_digest, reason_code, call_id "
                    "FROM research_failures WHERE task_id = ? ORDER BY paper_digest",
                    (str(task_id),),
                ).fetchall()
            facts = []
            for kind, record_id, owner, payload in rows:
                value = self._decode(kind, (owner, payload))
                if str(self._identity(kind, value, owner)) != record_id:
                    raise TaskStorageError("Research record identity is corrupt")
                facts.append(
                    {"kind": kind, "record_id": record_id, "digest": digest(value)}
                )
            return {
                "task_id": str(task_id),
                "records": facts,
                "model_calls": [
                    self._decode_call(row[0]).model_dump(mode="json") for row in calls
                ],
                "failures": [
                    {
                        "paper_digest": row[0],
                        "reason_code": ResearchFailure(row[1]).code,
                        "call_id": row[2],
                    }
                    for row in failures
                ],
                "items": [
                    dict(
                        zip(
                            (
                                "subscription_id",
                                "profile",
                                "paper_key",
                                "status",
                                "analysis_id",
                            ),
                            row,
                            strict=True,
                        )
                    )
                    for row in items
                ],
            }
        except (sqlite3.Error, ValueError):
            raise TaskStorageError("Could not read research evidence") from None
