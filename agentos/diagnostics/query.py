"""Reusable public HTTP queries; no database, Runtime or Checkpointer access."""

from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from pydantic import ValidationError

from agentos.audit import audit_event_id
from agentos.diagnostics.http import DiagnosticError
from agentos.models import AuditEventPage, StoredAuditEvent

Get = Callable[[str], Any]


def query(path: str, **params) -> str:
    return path + "?" + urlencode(params)


def require(condition: bool, code: str = "EVIDENCE_CONFLICT") -> None:
    if not condition:
        raise DiagnosticError(code)


def read_timeline(
    get: Get, task_id: UUID, *, thread_id: UUID | None = None, limit: int = 100
) -> list[StoredAuditEvent]:
    """Read through an empty page, validating cross-page identity and progress.

    The injected GET must enforce the caller's shared deadline. Sequence gaps
    are legal: SQLite sequences are global, while this query is task filtered.
    """
    if isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    cursor = 0
    events = []
    seen = set()
    while True:
        try:
            page = AuditEventPage.model_validate(
                get(
                    query(
                        f"/api/v1/tasks/{task_id}/events", after_seq=cursor, limit=limit
                    )
                )
            )
        except ValidationError:
            raise DiagnosticError("INVALID_AUDIT_PAGE") from None
        if not page.items:
            require(page.next_after_seq == cursor, "INVALID_AUDIT_CURSOR")
            return events
        require(len(page.items) <= limit, "INVALID_AUDIT_PAGE")
        require(page.items[0].seq > cursor, "INVALID_AUDIT_CURSOR")
        for event in page.items:
            require(event.task_id == task_id)
            if thread_id is None:
                thread_id = event.thread_id
            require(event.thread_id == thread_id)
            require(event.event_id == audit_event_id(event.event_key))
            require(event.event_id not in seen)
            seen.add(event.event_id)
            events.append(event)
        cursor = page.next_after_seq
