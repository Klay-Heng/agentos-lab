"""Schedule HTTP endpoints; plans and timers stay behind ScheduleService.

Routes validate parameters and map exceptions only. They never touch the
scheduler object, the graph or the databases, and the fire source is fixed to
manual here because a timer callback is not an HTTP request.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from agentos.api.query import ListLimit
from agentos.contracts import (
    BusinessConflictError,
    ScheduleNotFoundError,
    ScheduleService,
    ScheduleSlotError,
    TaskStorageError,
    TriggerNotFoundError,
    WorkflowConfigurationError,
)
from agentos.models import (
    CreateScheduleRequest,
    FireScheduleRequest,
    Schedule,
    SetScheduleEnabledRequest,
    TriggerResponse,
)

router = APIRouter(prefix="/api/v1", tags=["schedules"])


def get_schedule_service(request: Request) -> ScheduleService:
    """Get the application-owned schedule service; tests may override this."""
    return request.app.state.schedule_service


@router.post(
    "/schedules",
    response_model=Schedule,
    status_code=status.HTTP_201_CREATED,
)
def create_schedule(
    payload: CreateScheduleRequest,
    service: Annotated[ScheduleService, Depends(get_schedule_service)],
) -> Schedule:
    """Save one fixed-interval plan; enabling the timer stays a separate step."""
    try:
        return service.create(payload)
    except WorkflowConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Workflow is unavailable",
        ) from exc
    except BusinessConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Schedule conflicts with the saved record",
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Schedule storage is unavailable",
        ) from exc


@router.get("/schedules", response_model=list[Schedule])
def list_schedules(
    service: Annotated[ScheduleService, Depends(get_schedule_service)],
    limit: ListLimit = 50,
) -> list[Schedule]:
    """Read saved plans and their enabled state without starting any timer."""
    try:
        return service.list(limit=limit)
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Schedule storage is unavailable",
        ) from exc


@router.get("/schedules/{schedule_id}", response_model=Schedule)
def get_schedule(
    schedule_id: UUID,
    service: Annotated[ScheduleService, Depends(get_schedule_service)],
) -> Schedule:
    """Read one plan, including its immutable template and progress."""
    try:
        return service.get(schedule_id)
    except ScheduleNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found"
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Schedule storage is unavailable",
        ) from exc


@router.patch("/schedules/{schedule_id}", response_model=Schedule)
def set_schedule_enabled(
    schedule_id: UUID,
    payload: SetScheduleEnabledRequest,
    service: Annotated[ScheduleService, Depends(get_schedule_service)],
) -> Schedule:
    """Save the enabled flag only; the template, anchor and interval stay fixed."""
    try:
        return service.set_enabled(schedule_id, payload)
    except ScheduleNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found"
        ) from exc
    except BusinessConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Schedule cannot be updated right now",
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Schedule storage is unavailable",
        ) from exc


@router.post(
    "/schedules/{schedule_id}/fire",
    response_model=TriggerResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {
            "model": TriggerResponse,
            "description": "Duplicate slot; reads the original task without replay.",
        }
    },
)
def fire_schedule(
    schedule_id: UUID,
    payload: FireScheduleRequest,
    response: Response,
    service: Annotated[ScheduleService, Depends(get_schedule_service)],
) -> TriggerResponse:
    """Submit one anchored slot through the shared trigger entry.

    The status code reports acceptance only: 201 for the first receiver and 200
    for a reentry that reads the original task without executing it again.
    """
    try:
        # HTTP always submits a manual slot; the timer callback is not a request.
        result = service.fire(schedule_id, payload, source="manual")
    except (ScheduleNotFoundError, TriggerNotFoundError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found"
        ) from exc
    except ScheduleSlotError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Requested time is not a valid schedule slot",
        ) from exc
    except BusinessConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Schedule cannot fire this slot",
        ) from exc
    except WorkflowConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Workflow is unavailable",
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Task storage is unavailable",
        ) from exc
    if result.duplicate:
        response.status_code = status.HTTP_200_OK
    return result
