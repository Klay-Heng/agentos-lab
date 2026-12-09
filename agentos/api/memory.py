"""Processed item HTTP endpoints; records are read-only business memory."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from agentos.api.query import ListLimit
from agentos.contracts import MemoryService, TaskStorageError
from agentos.core.paper_identity import PAPER_ITEM_KEY_MAX_LENGTH
from agentos.models import MemoryScope, ProcessedItem, ProcessingStatus

router = APIRouter(prefix="/api/v1", tags=["memory"])

ItemKeyQuery = Annotated[
    str,
    Query(
        min_length=1,
        max_length=PAPER_ITEM_KEY_MAX_LENGTH,
        description="Normalized business key, such as doi:10.1234/demo.",
    ),
]

ScopeQuery = Annotated[
    MemoryScope,
    Query(
        description=(
            "Processing version to read; papers keeps the phase 3 records and "
            "paper_briefing:v1 holds paper summaries."
        ),
    ),
]


def get_memory_service(request: Request) -> MemoryService:
    """Get the application-owned memory service; tests may override this."""
    return request.app.state.memory_service


@router.get("/processed-items", response_model=list[ProcessedItem])
def list_processed_items(
    service: Annotated[MemoryService, Depends(get_memory_service)],
    item_key: ItemKeyQuery | None = None,
    status_filter: Annotated[
        ProcessingStatus | None,
        Query(
            alias="status",
            description="PROCESSING, PROCESSED or FAILED.",
        ),
    ] = None,
    scope: ScopeQuery = "papers",
    limit: ListLimit = 50,
) -> list[ProcessedItem]:
    """Explain processing, duplication and occupancy from the saved records.

    Only PROCESSED means the offline business handling finished; a record keeps
    its normalized identity, rule version and original claiming task. The two
    scopes stay isolated: the same item_key can be processed once per scope.
    """
    try:
        return service.list_items(
            scope=scope, item_key=item_key, status=status_filter, limit=limit
        )
    except TaskStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Memory storage is unavailable",
        ) from exc
