"""Trigger record HTTP endpoints; reading a record never executes its task."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from agentos.api.query import ListLimit
from agentos.contracts import TaskStorageError, TriggerNotFoundError, TriggerService
from agentos.models import TriggerRecord

router = APIRouter(prefix="/api/v1", tags=["triggers"])


def get_trigger_service(request: Request) -> TriggerService:
    """Get the application-owned trigger service; tests may override this."""
    return request.app.state.trigger_service


@router.get("/triggers", response_model=list[TriggerRecord])
def list_triggers(
    service: Annotated[TriggerService, Depends(get_trigger_service)],
    schedule_id: Annotated[UUID | None, Query()] = None,
    task_id: Annotated[UUID | None, Query()] = None,
    limit: ListLimit = 50,
) -> list[TriggerRecord]:
    """Read accepted triggers; combining both filters narrows the result."""
    try:
        return service.list_triggers(
            schedule_id=schedule_id, task_id=task_id, limit=limit
        )
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Trigger storage is unavailable",
        ) from exc


@router.get("/triggers/{trigger_id}", response_model=TriggerRecord)
def get_trigger(
    trigger_id: UUID,
    service: Annotated[TriggerService, Depends(get_trigger_service)],
) -> TriggerRecord:
    """Locate the original task of one accepted trigger without executing it."""
    try:
        return service.get_trigger(trigger_id)
    except TriggerNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Trigger not found"
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Trigger storage is unavailable",
        ) from exc
