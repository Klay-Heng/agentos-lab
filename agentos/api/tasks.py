"""Task HTTP endpoints; execution and persistence stay behind TaskRuntime."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status

from agentos.contracts import (
    ApprovalNotFoundError,
    BusinessConflictError,
    ResumableTaskRuntime,
    TaskNotFoundError,
    TaskRuntime,
    TaskStorageError,
    WorkflowConfigurationError,
)
from agentos.models import CreateTaskRequest, ResumeTaskRequest, TaskResponse

router = APIRouter(prefix="/api/v1", tags=["tasks"])


def get_runtime(request: Request) -> TaskRuntime:
    """Get the application-owned runtime; tests may override this dependency."""
    return request.app.state.runtime


@router.post(
    "/tasks",
    response_model=TaskResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_task(
    payload: CreateTaskRequest,
    runtime: Annotated[TaskRuntime, Depends(get_runtime)],
    wait: bool = True,
) -> TaskResponse:
    """Enqueue. With wait=false return a snapshot without waiting for a worker."""
    try:
        if not wait:
            return runtime.create_and_run(payload, wait=False)
        return runtime.create_and_run(payload)
    except WorkflowConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Workflow is unavailable",
        ) from exc
    except TaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        ) from exc
    except BusinessConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task execution conflicts with saved state",
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Task storage is unavailable",
        ) from exc


@router.get("/tasks/{task_id}", response_model=TaskResponse)
def get_task(
    task_id: UUID,
    runtime: Annotated[TaskRuntime, Depends(get_runtime)],
) -> TaskResponse:
    """Read a task without triggering workflow execution."""
    try:
        return runtime.get_task(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Task storage is unavailable",
        ) from exc


@router.post("/tasks/{task_id}/resume", response_model=TaskResponse)
def resume_task(
    task_id: UUID,
    payload: ResumeTaskRequest,
    runtime: Annotated[ResumableTaskRuntime, Depends(get_runtime)],
    wait: bool = True,
) -> TaskResponse:
    """Queue the original thread. Set wait=false for asynchronous admission."""
    try:
        if not wait:
            return runtime.resume_task(task_id, payload, wait=False)
        return runtime.resume_task(task_id, payload)
    except WorkflowConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Workflow is unavailable",
        ) from exc
    except (TaskNotFoundError, ApprovalNotFoundError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task or approval not found"
        ) from exc
    except BusinessConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task cannot resume from this approval",
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Task storage is unavailable",
        ) from exc
