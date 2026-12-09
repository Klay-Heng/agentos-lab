"""Read audit pages without invoking, resuming or repairing a workflow."""

from uuid import UUID

from pydantic import TypeAdapter

from agentos.contracts import AuditRepository, TaskNotFoundError, TaskRepository
from agentos.models import (
    AuditEvent,
    AuditEventPage,
    AuditEventType,
    AuditSequence,
    ListLimit,
    StoredAuditEvent,
)


class TaskAuditService:
    def __init__(self, repository: AuditRepository, tasks: TaskRepository) -> None:
        self._repository = repository
        self._tasks = tasks

    def append(self, event: AuditEvent) -> StoredAuditEvent:
        return self._repository.append(event)

    def list_events(
        self,
        task_id: UUID,
        *,
        event_type: AuditEventType | None = None,
        after_seq: int = 0,
        limit: int = 50,
    ) -> AuditEventPage:
        after_seq = TypeAdapter(AuditSequence).validate_python(after_seq)
        limit = TypeAdapter(ListLimit).validate_python(limit)
        if event_type is not None:
            event_type = TypeAdapter(AuditEventType).validate_python(event_type)
        if self._tasks.get(task_id) is None:
            raise TaskNotFoundError(task_id)
        events = self._repository.list_events(
            task_id,
            event_type=event_type,
            after_seq=after_seq,
            limit=limit,
        )
        return AuditEventPage(
            items=tuple(events),
            next_after_seq=events[-1].seq if events else after_seq,
        )
