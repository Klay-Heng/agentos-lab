"""Task HTTP endpoints; execution and persistence stay behind TaskRuntime."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status

from agentos.contracts import (
    TaskNotFoundError,
    TaskRuntime,
    TaskStorageError,
    WorkflowConfigurationError,
)
from agentos.models import CreateTaskRequest, TaskResponse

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
) -> TaskResponse:
    """Create and execute until completion or a persisted approval wait."""
    try:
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
