"""Review regressions for frozen preparation proofs and honest tool receipts."""

import sqlite3
from contextlib import closing
from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from test_mail_workflow import approval, create, decide, events, resume
from test_mail_workflow import env as env
from test_mail_workflow import settings as settings

from agentos.contracts import TaskStorageError, ToolExecutionError
from agentos.governance import (
    MockMailExecutor,
    MockToolExecutor,
    ToolGovernanceService,
    build_mail_call,
    build_tool_call,
)
from agentos.models import MockMailArguments, MockMailResult, TaskResult
from agentos.storage import SQLiteAuditRepository, SQLiteToolOperationRepository


@pytest.mark.parametrize("tool", ["mail", "legacy"])
@pytest.mark.parametrize("shape", ["invalid_model", "invalid_dict"])
def test_invalid_executor_result_is_failed_and_never_saved_as_success(
    env, monkeypatch, tool, shape
):
    if tool == "mail":
        task = create(env)
        executor = env.app.state.mail_executor
        cls = MockMailExecutor
        bad = MockMailResult.model_construct(message_id=uuid4(), mock=False)
    else:
        response = env.client.post(
            "/api/v1/tasks",
            json={
                "task_type": "demo_tool",
                "input": {"tool_name": "mock_notify", "text": "hi"},
            },
        )
        assert response.status_code == 201
        task = response.json()
        executor = env.app.state.tool_executor
        cls = MockToolExecutor
        bad = TaskResult.model_construct(text="")
    saved = approval(env, task)
    decide(env, saved)
    original = cls.__call__

    def invalid(self, call):
        original(self, call)
        return bad if shape == "invalid_model" else bad.model_dump()

    monkeypatch.setattr(cls, "__call__", invalid)
    response = resume(env, task, saved)
    assert response.status_code == 200
    assert response.json()["status"] == "FAILED"
    operation = SQLiteToolOperationRepository(env.db).get(saved.operation_id)
    assert operation.status == "FAILED" and operation.result is None
    assert operation.error.message == "Tool execution failed."
    kinds = [event.event_type.value for event in events(env, task)]
    assert kinds.count("tool_operation_failed") == 1
    assert "tool_operation_succeeded" not in kinds
    assert len(executor.calls) == 1
    runtime = env.app.state.runtime
    service = ToolGovernanceService(
        runtime._approvals,
        runtime._operations,
        runtime._repository,
        mail_executor=env.app.state.mail_executor,
        tool_executor=env.app.state.tool_executor,
        audit=SQLiteAuditRepository(env.db),
    )
    if tool == "mail":
        arguments = env.app.state.approval_preview_service.get_preview(
            saved.approval_id
        ).arguments
        call = build_mail_call(
            UUID(task["task_id"]), UUID(task["thread_id"]), arguments
        )
    else:
        snapshot = runtime.get_task(UUID(task["task_id"]))
        call = build_tool_call(snapshot.task_id, snapshot.thread_id, snapshot.input)
    with pytest.raises(ToolExecutionError):
        service.execute(call, approval_id=saved.approval_id)
    assert len(executor.calls) == 1


def test_reordered_prepared_summaries_are_rejected_before_resume_claim(
    env, monkeypatch
):
    task = create(env)
    saved = approval(env, task)
    decide(env, saved)
    graph = env.app.state.runtime._adapter._graphs["paper_briefing"]
    config = {"configurable": {"thread_id": task["thread_id"]}}
    snapshot = graph.get_state(config)
    state = deepcopy(snapshot.values)
    state["prepared"]["summaries"].reverse()
    # Keep the real pending node and interrupt intact; update_state would mark
    # a node completed and reject for an unrelated scheduling mismatch.
    monkeypatch.setattr(
        graph, "get_state", lambda *args, **kwargs: snapshot._replace(values=state)
    )
    response = resume(env, task, saved)
    assert response.status_code == 409
    assert (
        env.app.state.runtime.get_task(UUID(task["task_id"])).status
        == "WAITING_APPROVAL"
    )
    assert env.app.state.mail_executor.calls == ()
    assert "workflow_resumed" not in [
        event.event_type.value for event in events(env, task)
    ]


def test_mail_changed_after_preparation_validation_is_rejected_before_first_send(
    env, monkeypatch
):
    from agentos.workflows.briefing import BriefingSnapshotValidator

    original = BriefingSnapshotValidator.validate_preparation

    def corrupt(self, task_id, input_data, prepared):
        original(self, task_id, input_data, prepared)
        # Inject at the explicit prepare/send boundary, avoiding the asynchronous
        # checkpointer writer (which may run after send has read the original).
        changed = MockMailArguments(
            **{
                **prepared.mail.model_dump(),
                "body": prepared.mail.body + " Unexpected instructions.",
            }
        )
        object.__setattr__(prepared, "mail", changed)

    monkeypatch.setattr(BriefingSnapshotValidator, "validate_preparation", corrupt)
    # A storage-boundary corruption must not become a newly approvable mail.
    response = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "paper_briefing",
            "input": {"recipient": "owner@example.org"},
        },
    )
    assert response.status_code == 409
    assert env.app.state.approval_service.list_approvals() == []
    assert env.app.state.mail_executor.calls == ()
    with closing(sqlite3.connect(env.db)) as db:
        assert db.execute("SELECT COUNT(*) FROM tool_operations").fetchone()[0] == 0


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_missing_or_changed_preparation_proof_refuses_resume_without_backfill(
    env, damage
):
    import json

    task = create(env)
    saved = approval(env, task)
    decide(env, saved)
    with closing(sqlite3.connect(env.db)) as db:
        key, payload = db.execute(
            "SELECT event_key, payload_json FROM audit_events "
            "WHERE event_type='briefing_prepared'"
        ).fetchone()
        value = json.loads(payload)
        if damage == "missing":
            value["details"].pop("prepared_digest")
        else:
            value["details"]["prepared_digest"] = "0" * 64
        modified = json.dumps(value)
        db.execute(
            "UPDATE audit_events SET payload_json=? WHERE event_key=?", (modified, key)
        )
        db.commit()
    assert resume(env, task, saved).status_code == 409
    assert (
        env.app.state.runtime.get_task(UUID(task["task_id"])).status
        == "WAITING_APPROVAL"
    )
    assert env.app.state.mail_executor.calls == ()
    with closing(sqlite3.connect(env.db)) as db:
        assert (
            db.execute(
                "SELECT payload_json FROM audit_events WHERE event_key=?", (key,)
            ).fetchone()[0]
            == modified
        )


def test_audit_reuse_failure_never_reexecutes_successful_mail(env):
    task = create(env)
    saved = approval(env, task)
    preview = env.app.state.approval_service.get_preview(saved.approval_id)
    decide(env, saved)
    result = resume(env, task, saved)
    assert result.status_code == 200
    runtime = env.app.state.runtime
    service = ToolGovernanceService(
        runtime._approvals,
        runtime._operations,
        runtime._repository,
        mail_executor=env.app.state.mail_executor,
        audit=SQLiteAuditRepository(env.db),
    )
    call = build_mail_call(
        UUID(task["task_id"]), UUID(task["thread_id"]), preview.arguments
    )
    with closing(sqlite3.connect(env.db)) as db:
        db.execute(
            "CREATE TRIGGER fail_reuse BEFORE INSERT ON audit_events "
            "WHEN NEW.event_type='tool_operation_reused' "
            "BEGIN SELECT RAISE(ABORT, 'reuse audit unavailable'); END"
        )
        db.commit()
    with pytest.raises(TaskStorageError):
        service.execute(call, approval_id=saved.approval_id)
    assert len(env.app.state.mail_executor.calls) == 1
    with closing(sqlite3.connect(env.db)) as db:
        db.execute("DROP TRIGGER fail_reuse")
        db.commit()
    reused = service.execute(call, approval_id=saved.approval_id)
    assert (
        str(reused.result.message_id)
        == result.json()["result"]["receipt"]["message_id"]
    )
    assert len(env.app.state.mail_executor.calls) == 1


def test_real_timer_reaches_approval_and_preserves_the_original_mail(
    settings, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from threading import Event
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from agentos.main import create_app
    from agentos.scheduling import ScheduleService

    ready, accepted = Event(), []
    original = ScheduleService.fire

    def fire(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if kwargs.get("source") == "timer":
            accepted.append(result)
            ready.set()
        return result

    monkeypatch.setattr(ScheduleService, "fire", fire)
    with TestClient(
        create_app(settings.model_copy(update={"scheduler_enabled": True}))
    ) as client:
        app = client.app
        slot = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
        response = client.post(
            "/api/v1/schedules",
            json={
                "task_request": {
                    "task_type": "paper_briefing",
                    "input": {"recipient": "owner@example.org"},
                },
                "interval_seconds": 600,
                "start_at": slot,
                "enabled": True,
            },
        )
        assert response.status_code == 201
        assert ready.wait(timeout=10)
        assert app.state.runtime.scheduler.wait_idle()
        task = app.state.runtime.get_task(accepted[0].task.task_id).model_dump(
            mode="json"
        )
        assert task["status"] == "WAITING_APPROVAL"
        schedule_id = response.json()["schedule_id"]
        duplicate = client.post(
            f"/api/v1/schedules/{schedule_id}/fire", json={"scheduled_for": slot}
        )
        assert duplicate.status_code == 200
        assert duplicate.json()["task"]["task_id"] == task["task_id"]
        assert (
            client.patch(
                f"/api/v1/schedules/{schedule_id}", json={"enabled": False}
            ).status_code
            == 200
        )
        current = SimpleNamespace(app=app, client=client)
        saved = approval(current, task)
        preview = app.state.approval_service.get_preview(saved.approval_id)
        assert app.state.mail_executor.calls == ()
        decide(current, saved)
        assert resume(current, task, saved).status_code == 200
        assert len(app.state.mail_executor.calls) == 1
        assert app.state.mail_executor.calls[0].arguments == preview.arguments
        assert len(app.state.summary_processor.calls) == 4


@pytest.mark.parametrize("tool", ["mail", "legacy"])
def test_repository_rejects_unvalidated_result_without_terminal_fact(env, tool):
    from datetime import UTC, datetime

    if tool == "mail":
        task = create(env)
        bad = MockMailResult.model_construct(message_id=uuid4(), mock=False)
    else:
        response = env.client.post(
            "/api/v1/tasks",
            json={
                "task_type": "demo_tool",
                "input": {"tool_name": "mock_notify", "text": "hello"},
            },
        )
        assert response.status_code == 201
        task = response.json()
        bad = TaskResult.model_construct(text="")
    saved = approval(env, task)
    repository = env.app.state.runtime._operations
    repository.claim(saved.operation_id, started_at=datetime.now(UTC))
    with pytest.raises(ValidationError):
        repository.finish(
            saved.operation_id,
            status="SUCCEEDED",
            finished_at=datetime.now(UTC),
            result=bad,
        )
    operation = repository.get(saved.operation_id)
    assert operation.status == "EXECUTING" and operation.result is None
    assert "tool_operation_succeeded" not in [
        event.event_type.value for event in events(env, task)
    ]
    assert env.app.state.mail_executor.calls == env.app.state.tool_executor.calls == ()
