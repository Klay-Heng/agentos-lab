"""Deterministic contention with real SQLite, Runtime, trigger and checkpoint paths."""

from datetime import UTC, datetime
from threading import Event, current_thread
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import CreateScheduleRequest, CreateTaskRequest, FireScheduleRequest


def settings(path, **kwargs):
    return Settings(
        _env_file=None,
        task_database_path=path / "tasks.db",
        checkpoint_database_path=path / "cp.db",
        **kwargs,
    )


def echo(name, priority=0):
    return CreateTaskRequest(
        task_type="demo_echo", input={"text": name}, priority=priority
    )


def hold_first(runtime, monkeypatch):
    entered, release = Event(), Event()
    seen = []
    original = runtime._adapter.execute

    def execute(kind, payload, *args, **kwargs):
        assert current_thread().name.startswith("agent-worker-")
        seen.append(payload.text)
        if payload.text == "hold":
            entered.set()
            assert release.wait(30)
        return original(kind, payload, *args, **kwargs)

    monkeypatch.setattr(runtime._adapter, "execute", execute)
    runtime.create_and_run(echo("hold"), wait=False)
    assert entered.wait(10)
    return release, seen


@pytest.mark.parametrize(
    "policy,expected",
    [("fcfs", ["low", "timer", "high"]), ("priority", ["timer", "high", "low"])],
)
def test_common_queue_and_timer_admission(tmp_path, monkeypatch, policy, expected):
    app = create_app(settings(tmp_path, max_workers=1, runtime_policy=policy))
    with TestClient(app) as c:
        runtime = app.state.runtime
        schedules = app.state.schedule_service
        start = datetime(2025, 1, 1, tzinfo=UTC)
        plan = schedules.create(
            CreateScheduleRequest(
                task_request=echo("timer", 80),
                interval_seconds=300,
                start_at=start,
                enabled=True,
            )
        )
        release, seen = hold_first(runtime, monkeypatch)
        try:
            r = c.post("/api/v1/tasks?wait=false", json=echo("low", 1).model_dump())
            assert r.json()["status"] == "READY"
            slot = FireScheduleRequest(scheduled_for=start)
            fired = schedules.fire(plan.schedule_id, slot, source="timer")
            assert fired.task.status == "READY"
            assert schedules.fire(plan.schedule_id, slot).duplicate
            runtime.create_and_run(echo("high", 80), wait=False)
            snapshot = c.get("/api/v1/workbench").json()
            assert snapshot["counts"] == {"RUNNING": 1, "READY": 3}
            assert snapshot["runtime"]["active"] == 1
        finally:
            release.set()
        assert runtime.scheduler.wait_idle()
        assert seen == ["hold", *expected]
        assert c.get("/api/v1/workbench").json()["counts"] == {"SUCCEEDED": 4}


def test_resource_wait_does_not_hold_worker(tmp_path, monkeypatch):
    app = create_app(settings(tmp_path, max_workers=2, runtime_limits={"demo_echo": 1}))
    with TestClient(app) as c:
        runtime = app.state.runtime
        release, seen = hold_first(runtime, monkeypatch)
        try:
            second = runtime.create_and_run(echo("later"), wait=False)
            task = c.post(
                "/api/v1/tasks",
                json={
                    "task_type": "demo_tool",
                    "input": {"tool_name": "mock_echo", "text": "other"},
                },
            )
            assert task.json()["status"] == "SUCCEEDED"
            assert runtime.get_task(second.task_id).status == "WAITING_RESOURCE"
            assert seen == ["hold", "other"]
        finally:
            release.set()
        assert runtime.scheduler.wait_idle()
        assert runtime.get_task(second.task_id).status == "SUCCEEDED"
        assert seen == ["hold", "other", "later"]
        history = c.get(f"/api/v1/workbench/tasks/{second.task_id}").json()
        assert [row["status"] for row in history["events"]] == [
            "READY",
            "RUNNING",
            "WAITING_RESOURCE",
            "READY",
            "RUNNING",
            "SUCCEEDED",
        ]
        assert history["job"]["worker"] is None


def test_resume_requeues_once_and_survives_restart(tmp_path, monkeypatch):
    config = settings(tmp_path, max_workers=1)
    app = create_app(config)
    with TestClient(app) as c:
        runtime = app.state.runtime
        task = c.post(
            "/api/v1/tasks",
            json={
                "task_type": "demo_tool",
                "priority": 71,
                "input": {"tool_name": "mock_notify", "text": "notice"},
            },
        ).json()
        approval = c.get("/api/v1/approvals").json()[0]["approval_id"]
        assert c.post(
            f"/api/v1/approvals/{approval}/decision",
            json={"decision": "APPROVED", "decision_by": "test"},
        ).is_success
        release, _ = hold_first(runtime, monkeypatch)
        try:
            url = f"/api/v1/tasks/{task['task_id']}/resume?wait=false"
            assert (
                c.post(url, json={"approval_id": approval}).json()["status"] == "READY"
            )
            assert c.post(url, json={"approval_id": approval}).status_code == 409
            queue = c.get("/api/v1/workbench").json()["runtime"]["queue"]
            assert (
                next(t for t in queue if t["task_id"] == task["task_id"])["priority"]
                == 71
            )
            assert not app.state.tool_executor.calls
            with runtime.scheduler.condition:
                runtime.scheduler.stopping = True
        finally:
            release.set()
    rebuilt = create_app(config)
    with TestClient(rebuilt):
        assert rebuilt.state.runtime.scheduler.wait_idle()
        final = rebuilt.state.runtime.get_task(UUID(task["task_id"]))
        assert final.status == "SUCCEEDED" and str(final.thread_id) == task["thread_id"]
        assert len(rebuilt.state.tool_executor.calls) == 1


def test_worker_survives_exit_and_quarantines_abandoned_claim(tmp_path, monkeypatch):
    config = settings(tmp_path, max_workers=1)
    app = create_app(config)
    with TestClient(app):
        runtime = app.state.runtime
        with monkeypatch.context() as m:

            def crash(*args, **kwargs):
                raise SystemExit()

            m.setattr(runtime._adapter, "execute", crash)
            assert runtime.create_and_run(echo("exit")).status == "FAILED"
        assert runtime.create_and_run(echo("next")).status == "SUCCEEDED"
        assert runtime.scheduler.wait_idle()
        queue = runtime.scheduler.queue
        orphan = runtime.prepare_task(echo("orphan"))
        queue.enqueue(orphan, create=True)
        with queue.transaction() as db:
            assert queue.claim(db, queue.head(db), "lost", orphan)
    with TestClient(create_app(config)) as c:
        row = c.get("/api/v1/workbench").json()["runtime"]["queue"][0]
        assert row["issue"] == "OUTCOME_UNKNOWN" and row["worker"] is None
        assert row["status"] == "RUNNING"
