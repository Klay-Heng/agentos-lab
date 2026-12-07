"""Approval HTTP endpoints; decisions are saved, never executed here."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from agentos.contracts import (
    ApprovalNotFoundError,
    ApprovalService,
    BusinessConflictError,
    TaskStorageError,
)
from agentos.models import Approval, ApprovalDecisionRequest, ApprovalStatus

router = APIRouter(prefix="/api/v1", tags=["approvals"])


def get_approval_service(request: Request) -> ApprovalService:
    """Get the application-owned approval service; tests may override this."""
    return request.app.state.approval_service


@router.get("/approvals", response_model=list[Approval])
def list_approvals(
    service: Annotated[ApprovalService, Depends(get_approval_service)],
    task_id: Annotated[UUID | None, Query()] = None,
    status_filter: Annotated[ApprovalStatus | None, Query(alias="status")] = None,
) -> list[Approval]:
    """Read approval records; combining both filters narrows the result."""
    try:
        return service.list_approvals(task_id=task_id, status=status_filter)
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Approval storage is unavailable",
        ) from exc


@router.post("/approvals/{approval_id}/decision", response_model=Approval)
def decide_approval(
    approval_id: UUID,
    payload: ApprovalDecisionRequest,
    service: Annotated[ApprovalService, Depends(get_approval_service)],
) -> Approval:
    """Persist one decision; resuming the workflow stays a separate request."""
    try:
        return service.decide_approval(approval_id, payload)
    except ApprovalNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found"
        ) from exc
    except BusinessConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Approval decision conflicts with the saved record",
        ) from exc
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Approval storage is unavailable",
        ) from exc
