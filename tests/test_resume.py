"""Real graph, checkpoint, business storage and lifespan resume integration."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.adapters.langgraph import LangGraphWorkflowAdapter
from agentos.contracts import (
    ApprovalNotFoundError,
    TaskNotFoundError,
    TaskResumeConflictError,
    TaskStorageError,
)
from agentos.core.config import Settings
from agentos.governance import ToolGovernanceService
from agentos.main import create_app
from agentos.models import (
    ApprovalDecisionRequest,
    CreateTaskRequest,
    ResumeTaskRequest,
    TaskStatus,
    ToolOperationStatus,
)
from agentos.storage import (
    SQLiteApprovalRepository,
    SQLiteTaskRepository,
    SQLiteToolOperationRepository,
)


def settings_for(tmp_path):
    return Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )


@pytest.fixture
def env(tmp_path):
    settings = settings_for(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        yield SimpleNamespace(
            app=app,
            client=client,
            settings=settings,
            runtime=app.state.runtime,
            decisions=app.state.approval_service,
            tools=app.state.tool_executor,
        )
    for name in ("runtime", "approval_service", "tool_executor"):
        assert not hasattr(app.state, name)


def create(env, tool="mock_notify"):
    return env.runtime.create_and_run(
        CreateTaskRequest(
            task_type="demo_tool", input={"tool_name": tool, "text": "hello"}
        )
    )


def decision(env, task, value="APPROVED"):
    approval = env.decisions.list_approvals(task_id=task.task_id)[0]
    return env.decisions.decide_approval(
        approval.approval_id,
        ApprovalDecisionRequest(
            decision=value, decision_by="owner", reason="Owner reviewed"
        ),
    )


def resume(env, task, approval):
    return env.runtime.resume_task(
        task.task_id, ResumeTaskRequest(approval_id=approval.approval_id)
    )


@pytest.mark.parametrize(
    ("tool", "executed"), [("mock_echo", True), ("mock_blocked", False)]
)
def test_direct_policy_completes_real_graph(env, tool, executed):
    task = create(env, tool)
    assert task.status == TaskStatus.SUCCEEDED
    assert task.result.executed is executed
    assert len(env.tools.calls) == int(executed)
    assert env.decisions.list_approvals(task_id=task.task_id) == []


@pytest.mark.parametrize("value", ["APPROVED", "REJECTED"])
def test_real_interrupt_decision_and_resume_keep_original_context(env, value):
    task = create(env)
    assert task.status == TaskStatus.WAITING_APPROVAL
    assert task.result is None and task.error is None
    assert env.tools.calls == ()
    approval = decision(env, task, value)
    assert env.tools.calls == ()
    finished = resume(env, task, approval)
    assert finished.status == TaskStatus.SUCCEEDED
    assert (finished.task_id, finished.thread_id) == (task.task_id, task.thread_id)
    assert finished.input == task.input
    assert finished.result.executed is (value == "APPROVED")
    assert len(env.tools.calls) == int(value == "APPROVED")
    if value == "REJECTED":
        assert finished.result.reason == "Owner reviewed"
    graph = env.runtime._adapter._graphs["demo_tool"]
    snapshot = graph.get_state({"configurable": {"thread_id": str(task.thread_id)}})
    assert snapshot.next == () and snapshot.interrupts == ()
    assert snapshot.values["task_id"] == str(task.task_id)
    assert snapshot.values["result"] == finished.result.model_dump(mode="json")
    with pytest.raises(TaskResumeConflictError):
        resume(env, task, approval)
    assert len(env.tools.calls) == int(value == "APPROVED")


@pytest.mark.parametrize("value", ["APPROVED", "REJECTED"])
def test_restart_before_decision_resumes_saved_thread_without_replay(tmp_path, value):
    settings = settings_for(tmp_path)
    first = create_app(settings)
    with TestClient(first):
        task = first.state.runtime.create_and_run(
            CreateTaskRequest(
                task_type="demo_tool",
                input={"tool_name": "mock_notify", "text": "restart"},
            )
        )
        first_tools = first.state.tool_executor
        original_approval = first.state.approval_service.list_approvals(
            task_id=task.task_id
        )[0]
    second = create_app(settings)
    with TestClient(second):
        env = SimpleNamespace(
            runtime=second.state.runtime,
            decisions=second.state.approval_service,
            tools=second.state.tool_executor,
        )
        assert env.runtime.get_task(task.task_id) == task
        assert (
            env.decisions.get_approval(original_approval.approval_id)
            == original_approval
        )
        assert env.tools.calls == first_tools.calls == ()
        finished = resume(env, task, decision(env, task, value))
        assert finished.thread_id == task.thread_id
        assert finished.status == TaskStatus.SUCCEEDED
        assert len(env.tools.calls) == int(value == "APPROVED")
    third = create_app(settings)
    with TestClient(third):
        assert third.state.runtime.get_task(task.task_id) == finished
        assert third.state.tool_executor.calls == ()


def test_pending_missing_or_foreign_approval_never_changes_waiting_task(env):
    task, other = create(env), create(env)
    pending = env.decisions.list_approvals(task_id=task.task_id)[0]
    with pytest.raises(TaskResumeConflictError):
        resume(env, task, pending)
    with pytest.raises(ApprovalNotFoundError):
        env.runtime.resume_task(task.task_id, ResumeTaskRequest(approval_id=uuid4()))
    with pytest.raises(TaskResumeConflictError):
        resume(env, task, decision(env, other))
    with pytest.raises(TaskNotFoundError):
        env.runtime.resume_task(
            uuid4(), ResumeTaskRequest(approval_id=pending.approval_id)
        )
    assert env.runtime.get_task(task.task_id) == task
    assert env.tools.calls == ()


@pytest.mark.parametrize("field", ["request_digest", "thread_id", "tool_name"])
@pytest.mark.parametrize("table", ["approvals", "tool_operations"])
def test_resume_rejects_changed_persistent_binding(env, table, field):
    task = create(env)
    approval = decision(env, task)
    value = {
        "request_digest": "a" * 64,
        "thread_id": str(uuid4()),
        "tool_name": "mock_echo",
    }[field]
    with closing(sqlite3.connect(env.settings.task_database_path)) as db:
        db.execute(f"UPDATE {table} SET {field} = ?", (value,))
        db.commit()
    with pytest.raises(TaskResumeConflictError):
        resume(env, task, approval)
    assert env.runtime.get_task(task.task_id) == task
    assert env.tools.calls == ()


def test_missing_checkpoint_refuses_before_task_claim(env, tmp_path):
    task = create(env)
    approval = decision(env, task)
    with SqliteSaver.from_conn_string(str(tmp_path / "empty.sqlite3")) as saver:
        governance = ToolGovernanceService(
            SQLiteApprovalRepository(env.settings.task_database_path),
            SQLiteToolOperationRepository(env.settings.task_database_path),
            SQLiteTaskRepository(env.settings.task_database_path),
        )
        env.runtime._adapter = LangGraphWorkflowAdapter(saver, governance=governance)
        with pytest.raises(TaskResumeConflictError):
            resume(env, task, approval)
    assert env.runtime.get_task(task.task_id) == task
    assert env.tools.calls == ()


def test_changed_checkpoint_context_refuses_before_task_claim(env):
    task = create(env)
    approval = decision(env, task)
    graph = env.runtime._adapter._graphs["demo_tool"]
    graph.update_state(
        {"configurable": {"thread_id": str(task.thread_id)}},
        {"input": {"tool_name": "mock_notify", "text": "changed"}},
    )
    with pytest.raises(TaskResumeConflictError):
        resume(env, task, approval)
    assert env.runtime.get_task(task.task_id) == task
    assert env.tools.calls == ()


def test_concurrent_resumes_have_one_claim_and_one_tool_call(env, monkeypatch):
    task = create(env)
    approval = decision(env, task)
    original = env.runtime._adapter.validate_resume
    barrier = threading.Barrier(4)

    def validate(task, approval):
        original(task, approval)
        if task.status == TaskStatus.WAITING_APPROVAL:
            barrier.wait(timeout=10)

    monkeypatch.setattr(env.runtime._adapter, "validate_resume", validate)

    def run(_):
        try:
            return resume(env, task, approval)
        except TaskResumeConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, range(4)))
    assert sum(isinstance(item, TaskResumeConflictError) for item in results) == 3
    assert env.runtime.get_task(task.task_id).status == TaskStatus.SUCCEEDED
    assert len(env.tools.calls) == 1


def test_tool_failure_is_safe_failed_task_and_cannot_resume_again(env, monkeypatch):
    task = create(env)
    approval = decision(env, task)
    original = env.tools.__class__.__call__

    def fail(executor, call):
        original(executor, call)
        raise RuntimeError("private tool details")

    monkeypatch.setattr(env.tools.__class__, "__call__", fail)
    finished = resume(env, task, approval)
    assert finished.status == TaskStatus.FAILED
    assert "private" not in finished.model_dump_json()
    with pytest.raises(TaskResumeConflictError):
        resume(env, task, approval)
    assert len(env.tools.calls) == 1


@pytest.mark.parametrize("target", [TaskStatus.RUNNING, TaskStatus.SUCCEEDED])
def test_resume_task_write_failure_preserves_last_committed_state(
    env, monkeypatch, target
):
    task = create(env)
    approval = decision(env, task)
    original = env.runtime._repository.update_state

    def update(*args, **kwargs):
        if kwargs["status"] == target:
            raise TaskStorageError("save unavailable")
        return original(*args, **kwargs)

    if target == TaskStatus.RUNNING:
        monkeypatch.setattr(
            env.runtime.scheduler.queue,
            "claim",
            Mock(side_effect=TaskStorageError("claim unavailable")),
        )
    else:
        monkeypatch.setattr(env.runtime._repository, "update_state", update)
    with pytest.raises(TaskStorageError):
        resume(env, task, approval)
    saved = env.runtime.get_task(task.task_id)
    assert saved.status == (
        TaskStatus.READY if target == TaskStatus.RUNNING else TaskStatus.RUNNING
    )
    assert len(env.tools.calls) == int(target == TaskStatus.SUCCEEDED)
    if target == TaskStatus.SUCCEEDED:
        with pytest.raises(TaskResumeConflictError):
            resume(env, task, approval)
        assert len(env.tools.calls) == 1


def test_checkpoint_read_storage_failure_keeps_task_waiting(env, monkeypatch):
    task = create(env)
    approval = decision(env, task)
    graph = env.runtime._adapter._graphs["demo_tool"]
    monkeypatch.setattr(
        graph, "get_state", Mock(side_effect=sqlite3.OperationalError("unavailable"))
    )
    with pytest.raises(TaskStorageError):
        resume(env, task, approval)
    assert env.runtime.get_task(task.task_id) == task
    assert env.tools.calls == ()


def test_checkpoint_save_after_tool_effect_remains_running_and_never_replays(
    env, monkeypatch
):
    task = create(env)
    approval = decision(env, task)
    saver = env.runtime._adapter._graphs["demo_tool"].checkpointer
    original = saver.put

    def put(config, checkpoint, metadata, new_versions):
        if "result" in checkpoint["channel_values"]:
            raise sqlite3.OperationalError("checkpoint result unavailable")
        return original(config, checkpoint, metadata, new_versions)

    monkeypatch.setattr(saver, "put", put)
    with pytest.raises(TaskStorageError):
        resume(env, task, approval)
    assert env.runtime.get_task(task.task_id).status == TaskStatus.RUNNING
    operation = SQLiteToolOperationRepository(env.settings.task_database_path).get(
        approval.operation_id
    )
    assert operation.status == ToolOperationStatus.SUCCEEDED
    assert len(env.tools.calls) == 1
    with pytest.raises(TaskResumeConflictError):
        resume(env, task, approval)
    assert len(env.tools.calls) == 1


def test_waiting_snapshot_save_failure_does_not_mark_workflow_failed(env, monkeypatch):
    original = env.runtime._repository.update_state

    def update(*args, **kwargs):
        if kwargs["status"] == TaskStatus.WAITING_APPROVAL:
            raise TaskStorageError("waiting save failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(env.runtime._repository, "update_state", update)
    with pytest.raises(TaskStorageError):
        create(env)
    approval = env.decisions.list_approvals()[0]
    saved = env.runtime.get_task(approval.task_id)
    assert saved.status == TaskStatus.RUNNING and saved.error is None
    assert env.tools.calls == ()
    with pytest.raises(TaskResumeConflictError):
        resume(env, saved, approval)


@pytest.mark.parametrize("state", ["missing", "EXECUTING", "SUCCEEDED", "FAILED"])
def test_inconsistent_operation_is_not_repaired_or_replayed(env, state):
    task = create(env)
    approval = decision(env, task)
    operations = SQLiteToolOperationRepository(env.settings.task_database_path)
    if state == "missing":
        with closing(sqlite3.connect(env.settings.task_database_path)) as db:
            db.execute("DELETE FROM tool_operations")
            db.commit()
    else:
        operations.claim(approval.operation_id, started_at=datetime.now(UTC))
        if state != "EXECUTING":
            from agentos.models import TaskResult, ToolOperationError

            operations.finish(
                approval.operation_id,
                status=ToolOperationStatus(state),
                finished_at=datetime.now(UTC),
                result=TaskResult(text="saved") if state == "SUCCEEDED" else None,
                error=ToolOperationError(code="TOOL_EXECUTION_FAILED", message="Failed")
                if state == "FAILED"
                else None,
            )
    with pytest.raises(TaskResumeConflictError):
        resume(env, task, approval)
    assert env.runtime.get_task(task.task_id) == task
    assert env.tools.calls == ()


def test_decision_saved_before_restart_is_resumable(tmp_path):
    settings = settings_for(tmp_path)
    app = create_app(settings)
    with TestClient(app):
        env = SimpleNamespace(
            runtime=app.state.runtime, decisions=app.state.approval_service
        )
        task = create(env)
        approval = decision(env, task)
    restarted = create_app(settings)
    with TestClient(restarted):
        result = restarted.state.runtime.resume_task(
            task.task_id, ResumeTaskRequest(approval_id=approval.approval_id)
        )
        assert result.status == TaskStatus.SUCCEEDED
        assert result.thread_id == task.thread_id
        assert len(restarted.state.tool_executor.calls) == 1
