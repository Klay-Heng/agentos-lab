"""Durable dispatch decisions. Only this module changes queue membership."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from uuid import UUID

from agentos.contracts import TaskStateConflictError, TaskStorageError
from agentos.models import TaskAuditContext, TaskStatus
from agentos.storage.tasks import _append_transition, insert_task

SCHEMA = """
CREATE TABLE IF NOT EXISTS runtime_jobs(
 ticket INTEGER PRIMARY KEY AUTOINCREMENT,
 task_id TEXT UNIQUE NOT NULL REFERENCES tasks(task_id),
 priority INTEGER NOT NULL CHECK(priority BETWEEN 0 AND 100),
 approval_id TEXT, operation_id TEXT,
 worker TEXT, queued_at TEXT NOT NULL, started_at TEXT, issue TEXT
);
CREATE TABLE IF NOT EXISTS runtime_events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,
 task_id TEXT NOT NULL, status TEXT NOT NULL,
 event_time TEXT NOT NULL, worker TEXT, reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runtime_events_task ON runtime_events(task_id,seq);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
"""


def now():
    return datetime.now(UTC).isoformat()


def record(db, key, state, reason, worker=None):
    db.execute(
        "INSERT INTO runtime_events(task_id,status,event_time,worker,reason) "
        "VALUES(?,?,?,?,?)",
        (key, state, now(), worker, reason),
    )


def move(db, key, old, new, reason, worker=None):
    changed = db.execute(
        """UPDATE tasks SET status=?, updated_at=max(updated_at,?)
        WHERE task_id=? AND status=?""",
        (new, now(), key, old),
    )
    if changed.rowcount != 1:
        raise TaskStateConflictError("Task has already been claimed")
    record(db, key, new, reason, worker)


class ReadyQueue:
    def __init__(self, repo, settings):
        self.repo = repo
        self.order = (
            "j.priority DESC,j.ticket"
            if settings.runtime_policy == "priority"
            else "j.ticket"
        )
        self.limits = settings.runtime_limits
        self.size = settings.max_workers

    @contextmanager
    def transaction(self):
        try:
            with closing(self.repo._connect()) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
        except sqlite3.Error as exc:
            raise TaskStorageError("Dispatch storage unavailable") from exc

    def initialize(self):
        with closing(self.repo._connect()) as db:
            db.executescript(SCHEMA)

    def recover(self):
        with self.transaction() as db:
            for row in db.execute("""SELECT j.task_id,t.status
                FROM runtime_jobs j JOIN tasks t USING(task_id)
                WHERE j.worker IS NOT NULL""").fetchall():
                key, state = row
                # A killed process may already have sent a request. Never replay.
                issue = "OUTCOME_UNKNOWN" if state == "RUNNING" else None
                db.execute(
                    "UPDATE runtime_jobs SET worker=NULL, issue=? WHERE task_id=?",
                    (issue, key),
                )
                record(db, key, state, issue or "recovered")
            for row in db.execute("""SELECT j.task_id
                FROM runtime_jobs j JOIN tasks t USING(task_id)
                WHERE t.status='WAITING_RESOURCE'""").fetchall():
                move(db, row[0], "WAITING_RESOURCE", "READY", "restart")

    def enqueue(self, task, *, create=False, priority=0, approval=None):
        key = str(task.task_id)
        with self.transaction() as db:
            if create:
                insert_task(db, task)
            if approval:
                old = db.execute(
                    "SELECT priority FROM runtime_jobs WHERE task_id=?", (key,)
                ).fetchone()
                priority = old[0] if old else 0
            move(
                db,
                key,
                "WAITING_APPROVAL" if approval else "CREATED",
                "READY",
                "resume" if approval else "submit",
            )
            db.execute("DELETE FROM runtime_jobs WHERE task_id=?", (key,))
            cursor = db.execute(
                """INSERT INTO runtime_jobs
                      (task_id,priority,approval_id,operation_id,queued_at)
                      VALUES(?,?,?,?,?)""",
                (
                    key,
                    priority,
                    str(approval.approval_id) if approval else None,
                    str(approval.operation_id) if approval else None,
                    now(),
                ),
            )
            return cursor.lastrowid

    def head(self, db):
        return db.execute(
            f"""SELECT j.*,t.task_type FROM runtime_jobs j JOIN tasks t USING(task_id)
             WHERE t.status='READY' AND j.issue IS NULL
             ORDER BY {self.order} LIMIT 1"""
        ).fetchone()

    def claim(self, db, row, worker, task):
        key = row["task_id"]
        kind = row["task_type"]
        move(db, key, "READY", "RUNNING", "dispatch", worker)
        if kind in self.limits:
            used = db.execute(
                """SELECT count(*) FROM runtime_jobs j JOIN tasks t USING(task_id)
                WHERE worker IS NOT NULL AND t.task_type=?""",
                (kind,),
            ).fetchone()[0]
            if used >= self.limits[kind]:
                move(db, key, "RUNNING", "WAITING_RESOURCE", kind, worker)
                return False
        db.execute(
            "UPDATE runtime_jobs SET worker=?, started_at=? WHERE ticket=?",
            (worker, now(), row["ticket"]),
        )
        context = None
        if row["approval_id"]:
            context = TaskAuditContext(
                approval_id=UUID(row["approval_id"]),
                operation_id=UUID(row["operation_id"]),
            )
        # The checkpoint is entered only after the READY claim commits.
        running = task.model_copy(
            update={
                "status": TaskStatus.RUNNING,
                "updated_at": max(task.updated_at, datetime.now(UTC)),
            }
        )
        _append_transition(db, task, running, context)
        return True

    def release(self, row, worker):
        with self.transaction() as db:
            key = row["task_id"]
            status = db.execute(
                "SELECT status FROM tasks WHERE task_id=?", (key,)
            ).fetchone()[0]
            issue = "OUTCOME_UNKNOWN" if status == "RUNNING" else None
            db.execute(
                "UPDATE runtime_jobs SET worker=NULL,issue=? WHERE ticket=?",
                (issue, row["ticket"]),
            )
            record(db, key, status, issue or "release", worker)
            kind = row["task_type"]
            if kind in self.limits:
                candidate = db.execute(
                    f"""SELECT j.task_id FROM runtime_jobs j JOIN tasks t USING(task_id)
                    WHERE t.status='WAITING_RESOURCE' AND t.task_type=?
                    ORDER BY {self.order} LIMIT 1""",
                    (kind,),
                ).fetchone()
                if candidate:
                    move(
                        db,
                        candidate[0],
                        "WAITING_RESOURCE",
                        "READY",
                        "resource_available",
                    )
