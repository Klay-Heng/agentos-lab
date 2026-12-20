"""Offline mixed-load experiment. Hold worker entry only to measure saturation."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Lock
from uuid import uuid4

from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import (
    ApprovalDecisionRequest,
    CreateScheduleRequest,
    CreateTaskRequest,
    FireScheduleRequest,
    ResumeTaskRequest,
)


def main():
    directory = Path(".runs/dispatch") / uuid4().hex
    app = create_app(
        Settings(
            _env_file=None,
            task_database_path=directory / "tasks.sqlite3",
            checkpoint_database_path=directory / "checkpoints.sqlite3",
            scheduler_enabled=False,
            max_workers=4,
            runtime_limits={},
            log_level="WARNING",
            research_mode="disabled",
        )
    )
    echo = CreateTaskRequest(task_type="demo_echo", input={"text": "dispatch"})
    notice = CreateTaskRequest(
        task_type="demo_tool", input={"tool_name": "mock_notify", "text": "OK"}
    )
    with TestClient(app) as client:
        runtime = app.state.runtime
        schedules = app.state.schedule_service
        approvals = app.state.approval_service
        resumes = []
        for _ in range(50):
            task = runtime.create_and_run(notice)
            (approval,) = approvals.list_approvals(task_id=task.task_id)
            approvals.decide_approval(
                approval.approval_id,
                ApprovalDecisionRequest(decision="APPROVED", decision_by="experiment"),
            )
            resumes.append(
                (task.task_id, ResumeTaskRequest(approval_id=approval.approval_id))
            )

        start = datetime(2025, 1, 1, tzinfo=UTC)
        schedule = schedules.create(
            CreateScheduleRequest(
                task_request=echo, interval_seconds=1, start_at=start, enabled=True
            )
        )
        execute = runtime.execute_running
        release = Event()
        full = Event()
        lock = Lock()
        active = peak = 0
        entries = []

        def observed(task, approval_id=None):
            nonlocal active, peak
            with lock:
                entries.append(task.task_id)
                active += 1
                peak = max(peak, active)
                if active == 4:
                    full.set()
            try:
                if not release.wait(120):
                    raise TimeoutError("Load admission timed out")
                return execute(task, approval_id)
            finally:
                with lock:
                    active -= 1

        runtime.execute_running = observed
        try:
            for i in range(100):
                schedules.fire(
                    schedule.schedule_id,
                    FireScheduleRequest(scheduled_for=start + timedelta(seconds=i)),
                    source="timer",
                )
            for task_id, request in resumes:
                runtime.resume_task(task_id, request, wait=False)
            for _ in range(20):
                runtime.create_and_run(echo, wait=False)
            assert full.wait(10)
            counts = client.get("/api/v1/workbench").json()["counts"]
            assert counts == {"READY": 166, "RUNNING": 4}, counts
        finally:
            release.set()
        assert runtime.scheduler.wait_idle(180)
        final = client.get("/api/v1/workbench").json()["counts"]
        assert final == {"SUCCEEDED": 170}, final
        assert len(entries) == len(set(entries)) == 170
        assert peak == 4 and len(app.state.tool_executor.calls) == 50
        print(
            json.dumps(
                dict(
                    at_capacity=counts,
                    peak_workers=peak,
                    unique_tasks=len(set(entries)),
                    final=final,
                    notifications=len(app.state.tool_executor.calls),
                    directory=str(directory),
                )
            )
        )


if __name__ == "__main__":
    main()
