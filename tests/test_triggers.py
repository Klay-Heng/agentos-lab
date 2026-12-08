"""Trigger atomicity, durable idempotence and real Runtime integration."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agentos.contracts import (
    TaskStateConflictError,
    TaskStorageError,
    TriggerConflictError,
    WorkflowConfigurationError,
)
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import (
    ApprovalDecisionRequest,
    ResumeTaskRequest,
    TaskStatus,
    TriggerEvent,
)
from agentos.storage import SQLiteTriggerRepository
from agentos.triggers import TriggerSubmissionService, trigger_digest, trigger_id_for

SLOT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def env(tmp_path, monkeypatch):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )
    app = create_app(settings)
    with TestClient(app):
        runtime = app.state.runtime
        execution = Mock(wraps=runtime._adapter.execute)
        monkeypatch.setattr(runtime._adapter, "execute", execution)
        yield SimpleNamespace(
            app=app,
            runtime=runtime,
            service=app.state.trigger_service,
            repo=app.state.trigger_service._repository,
            db=settings.task_database_path,
            settings=settings,
            execution=execution,
        )
    assert not hasattr(app.state, "trigger_service")


def event(**changes):
    data = dict(
        schedule_id=uuid4(),
        scheduled_for=SLOT,
        source="manual",
        task_request={"task_type": "demo_echo", "input": {"text": "hello"}},
    )
    data.update(changes)
    return TriggerEvent.model_validate(data)


def counts(db):
    with closing(sqlite3.connect(db)) as connection:
        return tuple(
            connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("tasks", "triggers")
        )


def test_identity_uses_utc_slot_and_template_not_transport():
    first = event()
    other = event(
        **{
            **first.model_dump(),
            "source": "timer",
            "scheduled_for": SLOT.astimezone(timezone(timedelta(hours=8))),
        }
    )
    assert trigger_id_for(first.schedule_id, first.scheduled_for) == trigger_id_for(
        other.schedule_id, other.scheduled_for
    )
    assert trigger_digest(first) == trigger_digest(other)
    changed = event(
        **{
            **first.model_dump(),
            "task_request": {"task_type": "demo_echo", "input": {"text": "changed"}},
        }
    )
    assert trigger_digest(changed) != trigger_digest(first)
    assert trigger_id_for(
        first.schedule_id, SLOT + timedelta(microseconds=1)
    ) != trigger_id_for(first.schedule_id, SLOT)


def test_submit_executes_original_task_once_and_preserves_first_metadata(env):
    request = event()
    first = env.service.submit(request)
    record = env.service.get_trigger(first.trigger_id)
    second = env.service.submit(event(**{**request.model_dump(), "source": "timer"}))
    assert not first.duplicate and second.duplicate
    assert second.task == first.task
    assert first.task.status == TaskStatus.SUCCEEDED
    assert first.task.task_id != first.task.thread_id
    assert env.service.get_trigger(first.trigger_id) == record
    assert record.source == "manual"
    assert env.execution.call_count == 1
    assert counts(env.db) == (1, 1)


def test_changed_payload_conflicts_without_another_task(env):
    request = event()
    first = env.service.submit(request)
    changed = event(
        **{
            **request.model_dump(),
            "task_request": {"task_type": "demo_echo", "input": {"text": "changed"}},
        }
    )
    with pytest.raises(TriggerConflictError):
        env.service.submit(changed)
    # Also exercise repository uniqueness/binding checks without the service fast path.
    with pytest.raises(TriggerConflictError):
        env.repo.accept(
            changed,
            env.runtime.prepare_task(changed.task_request),
            received_at=datetime.now(UTC),
        )
    assert env.runtime.get_task(first.task.task_id) == first.task
    assert counts(env.db) == (1, 1)
    assert env.execution.call_count == 1


def test_concurrent_submit_accepts_one_task_and_has_one_execution(env, monkeypatch):
    request = event()
    original = env.repo.accept
    barrier = threading.Barrier(8)

    def accept(*args, **kwargs):
        barrier.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(env.repo, "accept", accept)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: env.service.submit(request), range(8)))
    assert sum(not result.duplicate for result in results) == 1
    assert len({result.task.task_id for result in results}) == 1
    assert len({result.task.thread_id for result in results}) == 1
    assert env.execution.call_count == 1 and counts(env.db) == (1, 1)


def test_distinct_slots_create_distinct_tasks_and_filters_are_bounded(env):
    request = event()
    first = env.service.submit(request)
    second = env.service.submit(
        event(**{**request.model_dump(), "scheduled_for": SLOT + timedelta(seconds=1)})
    )
    assert first.task.task_id != second.task.task_id
    assert len(env.service.list_triggers(schedule_id=request.schedule_id)) == 2
    assert (
        env.service.list_triggers(task_id=first.task.task_id)[0].trigger_id
        == first.trigger_id
    )
    assert env.service.list_triggers(schedule_id=uuid4()) == []
    assert len(env.service.list_triggers(limit=1)) == 1
    for limit in (0, 101, True, "1"):
        with pytest.raises(ValueError):
            env.service.list_triggers(limit=limit)


@pytest.mark.parametrize(
    "status", [TaskStatus.CREATED, TaskStatus.RUNNING, TaskStatus.FAILED]
)
def test_duplicate_never_starts_or_retries_saved_task(env, monkeypatch, status):
    request = event()
    candidate = env.runtime.prepare_task(request.task_request)
    assert counts(env.db) == (0, 0)
    env.repo.accept(request, candidate, received_at=datetime.now(UTC))
    if status != TaskStatus.CREATED:
        from agentos.models import TaskError

        env.runtime._repository.update_state(
            candidate.task_id,
            expected_status=TaskStatus.CREATED,
            status=TaskStatus.RUNNING,
            updated_at=datetime.now(UTC),
        )
        if status == TaskStatus.FAILED:
            env.runtime._repository.update_state(
                candidate.task_id,
                expected_status=TaskStatus.RUNNING,
                status=TaskStatus.FAILED,
                updated_at=datetime.now(UTC),
                error=TaskError(
                    code="WORKFLOW_EXECUTION_FAILED", message="Safe failure"
                ),
            )
    start = Mock(side_effect=AssertionError("Duplicate cannot execute"))
    monkeypatch.setattr(env.runtime, "run_created", start)
    result = env.service.submit(request)
    assert result.duplicate and result.task.status == status
    start.assert_not_called()
    assert env.execution.call_count == 0 and counts(env.db) == (1, 1)


def test_triggered_tool_waits_then_uses_original_approval_path(env):
    request = event(
        task_request={
            "task_type": "demo_tool",
            "input": {"tool_name": "mock_notify", "text": "hello"},
        }
    )
    result = env.service.submit(request)
    assert result.task.status == TaskStatus.WAITING_APPROVAL
    assert env.service.submit(request).task == result.task
    assert env.app.state.tool_executor.calls == ()
    approvals = env.app.state.approval_service
    approval = approvals.list_approvals(task_id=result.task.task_id)[0]
    approvals.decide_approval(
        approval.approval_id,
        ApprovalDecisionRequest(decision="APPROVED", decision_by="owner"),
    )
    finished = env.runtime.resume_task(
        result.task.task_id, ResumeTaskRequest(approval_id=approval.approval_id)
    )
    assert env.service.submit(request).task == finished
    assert len(env.app.state.tool_executor.calls) == 1
    assert counts(env.db) == (1, 1)


def test_unregistered_memory_is_rejected_before_any_write(env):
    # P3-03 registers the real graph; explicitly simulate missing configuration.
    env.runtime._adapter._graphs.pop("demo_memory")
    request = event(
        task_request={
            "task_type": "demo_memory",
            "input": {"items": [{"title": "paper"}]},
        }
    )
    with pytest.raises(WorkflowConfigurationError):
        env.service.submit(request)
    assert counts(env.db) == (0, 0)
    env.execution.assert_not_called()


@pytest.mark.parametrize("table", ["tasks", "triggers"])
def test_insert_failure_rolls_back_both_rows(env, table):
    with closing(sqlite3.connect(env.db)) as connection:
        connection.execute(
            f"CREATE TRIGGER fail_insert BEFORE INSERT ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
        connection.commit()
    with pytest.raises(TaskStorageError):
        env.service.submit(event())
    assert counts(env.db) == (0, 0)
    env.execution.assert_not_called()


@pytest.mark.parametrize("after_commit", [False, True])
def test_commit_failure_preserves_atomicity_and_does_not_grant_execution(
    env, fail_sqlite_commit, after_commit
):
    request = event()
    failure = fail_sqlite_commit(env.repo, env.db, after_commit=after_commit)
    with pytest.raises(TaskStorageError) as caught:
        env.service.submit(request)
    assert caught.value.__cause__ is failure
    assert counts(env.db) == ((1, 1) if after_commit else (0, 0))
    env.execution.assert_not_called()
    restored = TriggerSubmissionService(SQLiteTriggerRepository(env.db), env.runtime)
    result = restored.submit(request)
    assert result.duplicate is after_commit
    assert result.task.status == (
        TaskStatus.CREATED if after_commit else TaskStatus.SUCCEEDED
    )
    assert env.execution.call_count == int(not after_commit)
    assert counts(env.db) == (1, 1)


def test_failure_after_execution_keeps_original_running_task(env, monkeypatch):
    request = event()
    original = env.runtime._repository.update_state

    def update(*args, **kwargs):
        if kwargs["status"] == TaskStatus.SUCCEEDED:
            raise TaskStorageError("injected")
        return original(*args, **kwargs)

    monkeypatch.setattr(env.runtime._repository, "update_state", update)
    with pytest.raises(TaskStorageError):
        env.service.submit(request)
    result = env.service.submit(request)
    assert result.duplicate and result.task.status == TaskStatus.RUNNING
    assert env.execution.call_count == 1 and counts(env.db) == (1, 1)


def test_run_created_is_conditional_and_has_no_public_retry_endpoint(env):
    task = env.runtime.prepare_task(event().task_request)
    env.runtime._repository.create(task)
    env.runtime.run_created(task.task_id)
    with pytest.raises(TaskStateConflictError):
        env.runtime.run_created(task.task_id)
    assert env.execution.call_count == 1
    routes = set(env.app.openapi()["paths"])
    assert not any("run_created" in route for route in routes)


def test_reopen_service_returns_original_completed_task_without_execution(env):
    request = event()
    first = env.service.submit(request)
    second_app = create_app(env.settings)
    with TestClient(second_app):
        assert second_app.state.tool_executor.calls == ()
        result = second_app.state.trigger_service.submit(request)
        assert result.duplicate and result.task == first.task
    assert env.execution.call_count == 1


def test_invalid_stored_binding_and_missing_task_are_storage_failures(env):
    request = event()
    first = env.service.submit(request)
    with closing(sqlite3.connect(env.db)) as connection:
        connection.execute("UPDATE triggers SET request_digest = ?", ("a" * 64,))
        connection.commit()
    with pytest.raises(TaskStorageError):
        env.service.submit(request)
    with closing(sqlite3.connect(env.db)) as connection:
        connection.execute(
            "UPDATE triggers SET request_digest = ?", (trigger_digest(request),)
        )
        connection.execute(
            "DELETE FROM tasks WHERE task_id = ?", (str(first.task.task_id),)
        )
        connection.commit()
    with pytest.raises(TaskStorageError):
        env.service.submit(request)
    assert env.execution.call_count == 1


def test_failure_between_acceptance_and_execution_is_not_retried(env, monkeypatch):
    request = event()
    start = env.runtime.run_created
    with monkeypatch.context() as patch:
        patch.setattr(
            env.runtime,
            "run_created",
            Mock(side_effect=TaskStorageError("lost after acceptance")),
        )
        with pytest.raises(TaskStorageError):
            env.service.submit(request)
    result = env.service.submit(request)
    assert result.duplicate and result.task.status == TaskStatus.CREATED
    env.execution.assert_not_called()
    assert counts(env.db) == (1, 1)
    assert env.runtime.run_created == start


def test_return_lost_after_execution_does_not_repeat_effect(env, monkeypatch):
    request = event()
    original = env.runtime.run_created

    def execute_then_fail(task_id):
        original(task_id)
        raise TaskStorageError("response lost")

    with monkeypatch.context() as patch:
        patch.setattr(env.runtime, "run_created", execute_then_fail)
        with pytest.raises(TaskStorageError):
            env.service.submit(request)
    result = env.service.submit(request)
    assert result.duplicate and result.task.status == TaskStatus.SUCCEEDED
    assert env.execution.call_count == 1 and counts(env.db) == (1, 1)
