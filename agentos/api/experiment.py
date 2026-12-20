"""Offline scheduling lab. Each round owns a private app, worker pool and databases."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import sleep
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, StrictBool

from agentos.core.config import Settings
from agentos.models import (
    ApprovalDecisionRequest,
    ContractModel,
    CreateScheduleRequest,
    CreateTaskRequest,
    FireScheduleRequest,
    ResumeTaskRequest,
)

router = APIRouter(prefix="/api/v1/experiment", tags=["experiment"])
logger = logging.getLogger(__name__)


class Experiment(ContractModel):
    workers: int = Field(4, strict=True, ge=1, le=12)
    policy: Literal["fcfs", "priority"] = "fcfs"
    compare: StrictBool = False
    limit_echo: StrictBool = False


def read_events(path, after):
    with closing(sqlite3.connect(path, timeout=3)) as db:
        return db.execute(
            """SELECT seq,task_id,status,event_time,worker,reason
            FROM runtime_events WHERE seq>? ORDER BY seq""",
            (after,),
        ).fetchall()


class Lab:
    def __init__(self):
        self.lock = Lock()
        self.thread = None
        self.current = None
        self.history = []
        self.busy = False

    def start(self, config):
        with self.lock:
            if self.busy:
                raise HTTPException(409, "已有实验正在运行")
            self.busy = True
            self.current = None
            self.thread = Thread(
                target=self._run, args=(config,), name="dispatch-lab", daemon=True
            )
            self.thread.start()

    def close(self):
        if self.thread:
            self.thread.join()

    def snapshot(self):
        with self.lock:
            return dict(busy=self.busy, current=self.current, history=self.history[:])

    def publish(self, **values):
        with self.lock:
            self.current = {**(self.current or {}), **values}

    def _run(self, config):
        policies = [config.policy]
        if config.compare:
            policies.append("priority" if config.policy == "fcfs" else "fcfs")
        batch = uuid4().hex
        try:
            for index, policy in enumerate(policies):
                with self.lock:
                    self.current = dict(
                        id=uuid4().hex,
                        batch=batch,
                        phase="prepare",
                        index=index + 1,
                        total=len(policies),
                        policy=policy,
                        workers=config.workers,
                        limit=config.limit_echo,
                        prepared=0,
                        blocked=0,
                        elapsed=0,
                        items=[],
                    )
                with TemporaryDirectory(prefix="agentos-lab-") as td:
                    asyncio.run(self._round(Path(td), config, policy))
                with self.lock:
                    self.current = {**self.current, "phase": "done"}
                    self.history = [self.current, *self.history[:7]]
        except Exception:
            logger.exception("Offline experiment failed")
            self.publish(phase="error")
        finally:
            with self.lock:
                self.busy = False

    async def _round(self, path, config, policy):
        from agentos.main import create_app

        settings = Settings(
            _env_file=None,
            task_database_path=path / "business.sqlite3",
            checkpoint_database_path=path / "graph.sqlite3",
            scheduler_enabled=False,
            research_mode="disabled",
            max_workers=config.workers,
            runtime_policy=policy,
            runtime_limits={"demo_echo": max(1, config.workers // 2)}
            if config.limit_echo
            else {},
        )
        app = create_app(settings, experiment=True)
        async with app.router.lifespan_context(app):
            self.execute(app.state, settings.task_database_path)

    def execute(self, state, path):
        runtime = state.runtime
        scheduler = runtime.scheduler
        approvals = state.approval_service
        notice = CreateTaskRequest(
            task_type="demo_tool",
            priority=90,
            input={"tool_name": "mock_notify", "text": "dispatch"},
        )
        waiting = []
        for i in range(50):
            task = runtime.create_and_run(notice, wait=False)
            waiting.append(task.task_id)
            self.publish(prepared=i + 1)
        waiting_ids = {str(key): f"R{i + 1:02}" for i, key in enumerate(waiting)}
        for _ in range(600):
            if scheduler.wait_idle(0.2):
                break
            with closing(sqlite3.connect(path)) as db:
                rows = db.execute(
                    "SELECT task_id FROM tasks WHERE status='WAITING_APPROVAL'"
                )
                self.publish(approvals=[waiting_ids[k] for (k,) in rows])
        else:
            raise TimeoutError("Approval preparation")
        self.publish(phase="admit", approvals=list(waiting_ids.values()))
        resumes = []
        for key in waiting:
            (approval,) = approvals.list_approvals(task_id=key)
            approvals.decide_approval(
                approval.approval_id,
                ApprovalDecisionRequest(decision="APPROVED", decision_by="experiment"),
            )
            resumes.append((key, ResumeTaskRequest(approval_id=approval.approval_id)))
        start = datetime(2025, 1, 1, tzinfo=UTC)
        echo = CreateTaskRequest(
            task_type="demo_echo", priority=10, input={"text": "dispatch"}
        )
        schedule = state.schedule_service.create(
            CreateScheduleRequest(
                task_request=echo, start_at=start, interval_seconds=1, enabled=True
            )
        )
        execute = runtime.execute_running

        def paced(task, approval_id=None):
            # Fixed simulated I/O keeps the measured slices visible in a live lecture.
            sleep(0.18)
            return execute(task, approval_id)

        runtime.execute_running = paced
        jobs = {}

        def add(key, label, priority):
            jobs[str(key)] = dict(
                label=label, priority=priority, status="READY", spans=[], blocks=[]
            )
            self.publish(
                admitted=len(jobs),
                approvals=list(waiting_ids.values())[max(0, len(jobs) - 100) :],
                items=[
                    dict(label=j["label"], priority=j["priority"], spans=[], blocks=[])
                    for j in jobs.values()
                ],
            )

        # The condition is reentrant. No partial batch can be selected by a worker.
        with scheduler.condition:
            for i in range(100):
                fired = state.schedule_service.fire(
                    schedule.schedule_id,
                    FireScheduleRequest(scheduled_for=start + timedelta(seconds=i)),
                    source="timer",
                )
                add(fired.task.task_id, f"T{i + 1:03}", 10)
            for i, (key, request) in enumerate(resumes):
                runtime.resume_task(key, request, wait=False)
                add(key, f"R{i + 1:02}", 90)
            for i in range(20):
                task = runtime.create_and_run(
                    echo.model_copy(update={"priority": 50}), wait=False
                )
                add(task.task_id, f"U{i + 1:02}", 50)
            seq = read_events(path, 0)[-1][0]
            origin = datetime.now(UTC)
        if len(jobs) != 170:
            raise RuntimeError("Unexpected duplicate admission")
        self.observe(scheduler, path, jobs, seq, origin)
        if len(state.tool_executor.calls) != 50:
            raise RuntimeError("Unexpected notification count")

    def observe(self, scheduler, path, jobs, seq, origin):
        from copy import deepcopy

        last = 0
        while True:
            idle = scheduler.wait_idle(0.18)
            for cursor, key, status, stamp, worker, reason in read_events(path, seq):
                seq = cursor
                last = max(
                    last,
                    (datetime.fromisoformat(stamp) - origin).total_seconds() * 1000,
                )
                t = round(last, 2)
                item = jobs[key]
                item["status"] = status
                if status == "RUNNING" and reason == "dispatch":
                    item["spans"].append([int(worker.split("-")[-1]), t, None])
                elif status == "WAITING_RESOURCE":
                    # Admission refusal and dispatch are one transaction; no graph ran.
                    item["spans"].pop()
                    item["blocks"].append([t, None])
                elif status == "READY":
                    item["blocks"][-1][1] = t
                elif reason == "release":
                    item["spans"][-1][2] = t
            elapsed = (
                last if idle else (datetime.now(UTC) - origin).total_seconds() * 1000
            )
            self.publish(
                phase="running",
                items=deepcopy(list(jobs.values())),
                elapsed=round(elapsed, 2),
            )
            if idle:
                if any(
                    j["status"] != "SUCCEEDED" or len(j["spans"]) != 1
                    for j in jobs.values()
                ):
                    raise RuntimeError("Incomplete dispatch")
                return
            if elapsed > 240000:
                raise TimeoutError("Dispatch timeout")


@router.get("")
def experiment_status(request: Request):
    return request.app.state.lab.snapshot()


@router.post("", status_code=202)
def launch(config: Experiment, request: Request):
    request.app.state.lab.start(config)
    return {"accepted": True}
