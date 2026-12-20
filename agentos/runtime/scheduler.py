"""Bounded non-preemptive execution. Never prefetch into a second worker queue."""

import logging
import sqlite3
from concurrent.futures import Future
from contextlib import contextmanager
from threading import Condition, Lock, Thread
from uuid import UUID

from agentos.contracts import (
    TaskResumeConflictError,
    TaskStateConflictError,
    TaskStorageError,
)
from agentos.models import TaskError, TaskStatus
from agentos.runtime.queue import ReadyQueue
from agentos.runtime.service import RuntimeService

logger = logging.getLogger(__name__)
_registry = {}
_guard = Lock()


@contextmanager
def pool(runtime, settings):
    """Share a pool for nested lifespans; SQLite releases the lease on process exit."""
    path = settings.task_database_path.resolve()
    with _guard:
        if path not in _registry:
            lease = sqlite3.connect(
                str(path) + ".runtime.sqlite3",
                timeout=0,
                check_same_thread=False,
                isolation_level=None,
            )
            try:
                lease.execute("BEGIN EXCLUSIVE")
                scheduler = RuntimeScheduler(runtime, settings)
                scheduler.start()
                _registry[path] = scheduler, lease
            except BaseException:
                lease.close()
                raise
        scheduler, lease = _registry[path]
        scheduler.users += 1
        runtime.scheduler = scheduler
    try:
        yield scheduler
    finally:
        with _guard:
            scheduler.users -= 1
            if not scheduler.users:
                try:
                    scheduler.stop()
                finally:
                    del _registry[path]
                    lease.close()


class ScheduledRuntime(RuntimeService):
    """Production entry points. Waiting callers never execute the workflow."""

    scheduler: "RuntimeScheduler"

    def create_and_run(self, request, *, wait=True):
        return self.scheduler.submit(
            self,
            self.prepare_task(request),
            wait,
            create=True,
            priority=request.priority,
        )

    def run_created(self, task_id):
        task = self.get_task(task_id)
        if task.status != TaskStatus.CREATED:
            raise TaskStateConflictError("Only a new task may start")
        records = self.triggers.list(task_id=task_id, limit=1)
        trigger = records[0] if records else None
        return self.scheduler.submit(
            self,
            task,
            not trigger or trigger.source != "timer",
            priority=trigger.task_request.priority if trigger else 0,
        )

    def resume_task(self, task_id, request, *, wait=True):
        task = self.get_task(task_id)
        if task.status != TaskStatus.WAITING_APPROVAL:
            raise TaskResumeConflictError("Only a waiting task may resume")
        approval = self.check_approval(task, request.approval_id)
        try:
            return self.scheduler.submit(self, task, wait, approval=approval)
        except TaskStateConflictError as exc:
            raise TaskResumeConflictError("Resume already claimed") from exc


class RuntimeScheduler:
    def __init__(self, runtime, settings):
        self.queue = ReadyQueue(runtime._repository, settings)
        self.runtime = runtime
        self.users = 0
        self.condition = Condition()
        self.stopping = False
        self.pending = {}
        self.active = set()
        self.available = True
        self.workers = []

    def start(self):
        self.queue.initialize()
        self.queue.recover()
        try:
            for index in range(self.queue.size):
                name = f"agent-worker-{index + 1}"
                worker = Thread(
                    target=self._worker, args=(name,), name=name, daemon=True
                )
                worker.start()
                self.workers.append(worker)
        except BaseException:
            self.stop()
            raise

    def wait_idle(self, timeout=60):
        """Wait for submitted slices to finish, including resource waiters."""
        with self.condition:
            return self.condition.wait_for(
                lambda: not self.pending and not self.active and not self.available,
                timeout,
            )

    def stop(self):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()
        for worker in self.workers:
            worker.join()
        for _, future in self.pending.values():
            future.set_exception(TaskStorageError("Shutdown with durable work pending"))

    def submit(self, runtime, task, wait, **options):
        future = Future()
        with self.condition:
            if self.stopping:
                raise TaskStorageError("Runtime stopping")
            ticket = self.queue.enqueue(task, **options)
            self.pending[ticket] = (runtime, future)
            self.available = True
            self.condition.notify_all()
        return future.result() if wait else runtime.get_task(task.task_id)

    def _take(self, name):
        with self.condition:
            while True:
                self.condition.wait_for(lambda: self.stopping or self.available)
                if self.stopping:
                    return None
                row = None
                try:
                    with self.queue.transaction() as db:
                        row = self.queue.head(db)
                        if row is None:
                            self.available = False
                            self.condition.notify_all()
                            continue
                        runtime, future = self.pending.get(
                            row["ticket"], (self.runtime, None)
                        )
                        task = runtime.get_task(UUID(row["task_id"]))
                        claimed = self.queue.claim(db, row, name, task)
                    if claimed:
                        self.active.add(row["ticket"])
                        return row, runtime, future
                except Exception as exc:
                    logger.exception("Queue claim failed")
                    if row is not None:
                        self._claim_failure(row, exc)
                    else:
                        self.condition.wait(timeout=0.5)

    def _claim_failure(self, row, exc):
        # Fail closed on an uncertain claim. Do not invoke or automatically replay.
        try:
            with self.queue.transaction() as db:
                db.execute(
                    "UPDATE runtime_jobs SET issue='CLAIM_ERROR',worker=NULL "
                    "WHERE ticket=?",
                    (row["ticket"],),
                )
        except TaskStorageError:
            self.condition.wait(timeout=0.5)
        entry = self.pending.pop(row["ticket"], None)
        if entry:
            entry[1].set_exception(exc)

    def _worker(self, name):
        while job := self._take(name):
            row, runtime, future = job
            task_id = UUID(row["task_id"])
            error = None
            try:
                task = runtime.get_task(task_id)
                approval = UUID(row["approval_id"]) if row["approval_id"] else None
                result = runtime.execute_running(task, approval)
            except Exception as exc:
                error = exc
                logger.exception("Worker error task=%s", task_id)
            except BaseException:
                logger.exception("Worker interrupted task=%s", task_id)
                try:
                    result = runtime._transition(
                        runtime.get_task(task_id),
                        TaskStatus.FAILED,
                        error=TaskError(
                            code="WORKFLOW_EXECUTION_FAILED",
                            message="Worker interrupted.",
                        ),
                    )
                except Exception as exc:
                    error = exc
            finally:
                with self.condition:
                    try:
                        self.queue.release(row, name)
                    except Exception as exc:
                        logger.exception("Worker release failed")
                        error = exc
                    self.active.discard(row["ticket"])
                    self.pending.pop(row["ticket"], None)
                    self.available = True
                    self.condition.notify_all()
            if future:
                if error is not None:
                    future.set_exception(error)
                else:
                    future.set_result(result)
