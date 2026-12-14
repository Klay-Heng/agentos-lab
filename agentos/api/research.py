"""Read saved research evidence without fetching papers or invoking a model."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from agentos.contracts import TaskResumeConflictError, TaskStorageError
from agentos.models import ResearchAnalysis, ResearchPreparation, RetrievalManifest
from agentos.research.service import research_id

router = APIRouter(prefix="/api/v1/tasks/{task_id}/research", tags=["research"])


def _service(request, task_id):
    service = request.app.state.research_service
    task = service.tasks.get(task_id)
    if task is None or task.task_type != "paper_research":
        raise HTTPException(status_code=404, detail="Research task not found")
    return service


def _read(request, task_id, kind, record_id):
    try:
        service = _service(request, task_id)
        value = service.repository.get(kind, record_id)
        if (
            value is None
            or (kind == "preparation" and record_id != task_id)
            or (kind != "preparation" and value.task_id != task_id)
        ):
            raise HTTPException(status_code=404, detail="Research record not found")
        return value
    except TaskResumeConflictError:
        raise HTTPException(
            status_code=409, detail="Research evidence conflicts"
        ) from None
    except TaskStorageError:
        raise HTTPException(
            status_code=503, detail="Research storage is unavailable"
        ) from None


@router.get("")
def research_report(task_id: UUID, request: Request) -> dict:
    try:
        return _service(request, task_id).repository.report(task_id)
    except TaskStorageError:
        raise HTTPException(
            status_code=503, detail="Research storage is unavailable"
        ) from None


@router.get("/manifest", response_model=RetrievalManifest)
def research_manifest(task_id: UUID, request: Request):
    return _read(request, task_id, "manifest", research_id(task_id, "manifest"))


@router.get("/preparation", response_model=ResearchPreparation)
def research_preparation(task_id: UUID, request: Request):
    return _read(request, task_id, "preparation", task_id)


@router.get("/analyses/{analysis_id}", response_model=ResearchAnalysis)
def research_analysis(task_id: UUID, analysis_id: UUID, request: Request):
    return _read(request, task_id, "analysis", analysis_id)
