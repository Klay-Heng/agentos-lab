"""Read-only snapshots for the local runtime workbench."""

import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from agentos import __version__
from agentos.models import TaskStatus
from agentos.storage import _sqlite

router = APIRouter()
STATIC = Path(__file__).resolve().parents[1] / "web"


@router.get("/", include_in_schema=False)
def workbench():
    return FileResponse(STATIC / "index.html")


@router.get("/api/v1/workbench/tasks/{task_id}", tags=["workbench"])
def dispatch_history(task_id: UUID, request: Request):
    """Return dispatch evidence separately from workflow events."""
    try:
        with closing(
            _sqlite.connect(request.app.state.settings.task_database_path)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            row = db.execute(
                """SELECT priority,worker,queued_at,started_at,issue
                FROM runtime_jobs WHERE task_id=?""",
                (str(task_id),),
            ).fetchone()
            events = db.execute(
                """SELECT seq,status,event_time,worker,reason
                FROM runtime_events WHERE task_id=? ORDER BY seq""",
                (str(task_id),),
            ).fetchall()
            return {
                "job": dict(row) if row else None,
                "events": list(map(dict, events)),
            }
    except sqlite3.Error as exc:
        raise HTTPException(503, "Dispatch history unavailable") from exc


@router.get("/api/v1/workbench", tags=["workbench"])
def snapshot(
    request: Request,
    status: TaskStatus | None = None,
    search: str = Query("", max_length=100),
    offset: int = Query(0, ge=0, le=2**31 - 1),
    limit: int = Query(10, ge=1, le=100),
):
    settings = request.app.state.settings
    where = """WHERE (:status IS NULL OR t.status = :status)
        AND (instr(lower(t.task_id), lower(:search))
        OR instr(lower(t.task_type), lower(:search))
        OR instr(lower(t.thread_id), lower(:search)))"""
    args = dict(status=status, search=search, offset=offset, limit=limit)
    try:
        with closing(_sqlite.connect(settings.task_database_path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            counts = dict(
                db.execute("SELECT status,count(*) FROM tasks GROUP BY status")
            )
            pending = db.execute(
                "SELECT count(*) FROM approvals WHERE status='PENDING'"
            ).fetchone()[0]
            total = db.execute(
                "SELECT count(*) FROM tasks t " + where, args
            ).fetchone()[0]
            tasks = db.execute(
                """SELECT t.task_id,t.thread_id,t.status,t.task_type,t.created_at,
                t.updated_at,r.source,j.priority,j.worker,j.issue,
                json_extract(t.input_json,'$.tool_name') tool
                FROM tasks t LEFT JOIN triggers r ON t.task_id=r.task_id
                LEFT JOIN runtime_jobs j ON j.task_id=t.task_id """
                + where
                + " ORDER BY t.created_at DESC,t.task_id LIMIT :limit OFFSET :offset",
                args,
            ).fetchall()
            order = request.app.state.runtime.scheduler.queue.order
            queue = db.execute(f"""SELECT t.task_id,t.task_type,t.status,j.priority,
                j.worker,j.queued_at,j.ticket,j.issue,j.approval_id
                FROM runtime_jobs j JOIN tasks t USING(task_id)
                WHERE t.status IN
                 ('READY','RUNNING','WAITING_APPROVAL','WAITING_RESOURCE')
                ORDER BY {order} LIMIT 100""").fetchall()
            activity = db.execute("""SELECT * FROM runtime_events
                ORDER BY seq DESC LIMIT 100""").fetchall()
            active = db.execute(
                "SELECT count(*) FROM runtime_jobs WHERE worker IS NOT NULL"
            ).fetchone()[0]
            events = db.execute(
                """SELECT seq,task_id,event_type,
                json_extract(payload_json,'$.event_time') event_time
                FROM audit_events ORDER BY seq DESC LIMIT 100"""
            ).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(503, "Runtime snapshot unavailable") from exc
    return dict(
        counts=counts,
        pending=pending,
        total=total,
        tasks=list(map(dict, tasks)),
        events=list(map(dict, events)),
        scheduler=settings.scheduler_enabled,
        runtime=dict(
            max_workers=settings.max_workers,
            active=active,
            policy=settings.runtime_policy,
            limits=settings.runtime_limits,
            queue=list(map(dict, queue)),
            events=list(map(dict, activity)),
        ),
        research=settings.research_mode,
        version=__version__,
        environment=settings.environment,
    )
