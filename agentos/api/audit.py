"""Task audit timeline HTTP endpoint; reading never runs or repairs a workflow."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from agentos.api.query import AuditAfterSeq, ListLimit
from agentos.contracts import AuditService, TaskNotFoundError, TaskStorageError
from agentos.models import AuditEventPage, AuditEventType

router = APIRouter(prefix="/api/v1", tags=["audit"])


def get_audit_service(request: Request) -> AuditService:
    """Get the application-owned audit service; tests may override this."""
    return request.app.state.audit_service


@router.get("/tasks/{task_id}/events", response_model=AuditEventPage)
def list_task_events(
    task_id: UUID,
    service: Annotated[AuditService, Depends(get_audit_service)],
    event_type: Annotated[
        AuditEventType | None,
        Query(
            description=(
                "One audit event type; combining it with after_seq and limit "
                "narrows the same timeline."
            )
        ),
    ] = None,
    after_seq: AuditAfterSeq = 0,
    limit: ListLimit = 50,
) -> AuditEventPage:
    """Explain why a task ran, waited, was approved and whether a tool executed.

    Events are ordered by their database sequence, not by event_time. A page
    returns the cursor of its last event; an empty page keeps the given cursor,
    so a caller reads until an empty page instead of treating a limited page as
    the whole timeline.
    """
    try:
        return service.list_events(
            task_id, event_type=event_type, after_seq=after_seq, limit=limit
        )
    except TaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Audit storage is unavailable",
        ) from exc
