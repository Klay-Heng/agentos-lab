"""Snapshot migration, typed receipts and business/audit commit uncertainty."""

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentos.contracts import TaskStorageError, ToolOperationConflictError
from agentos.governance import (
    ApprovalDecisionService,
    MockMailExecutor,
    ToolGovernanceService,
    approval_id_for,
    build_mail_call,
    build_tool_call,
)
from agentos.models import (
    Approval,
    ApprovalDecisionRequest,
    DemoToolInput,
    MockMailArguments,
    MockMailResult,
    OperationBinding,
    Task,
    TaskResult,
    ToolOperation,
    ToolOperationStatus,
)
from agentos.storage import (
    SQLiteApprovalRepository,
    SQLiteAuditRepository,
    SQLiteTaskRepository,
    SQLiteToolOperationRepository,
)


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "business.sqlite3"
    tasks, approvals, operations, audit = (
        SQLiteTaskRepository(path),
        SQLiteApprovalRepository(path),
        SQLiteToolOperationRepository(path),
        SQLiteAuditRepository(path),
    )
    for repository in (tasks, approvals, operations, audit):
        repository.initialize()
    now = datetime.now(UTC)
    task = tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="paper_briefing",
            status="RUNNING",
            input={"recipient": "owner@example.org"},
            created_at=now,
            updated_at=now,
        )
    )
    call = build_mail_call(
        task.task_id,
        task.thread_id,
        MockMailArguments(
            recipient="owner@example.org",
            subject="Security briefing",
            body="Complete body " * 500,
        ),
    )
    tools = MockMailExecutor()
    return SimpleNamespace(
        path=path,
        tasks=tasks,
        approvals=approvals,
        operations=operations,
        audit=audit,
        task=task,
        call=call,
        tools=tools,
        service=ToolGovernanceService(
            approvals, operations, tasks, mail_executor=tools, audit=audit
        ),
        decisions=ApprovalDecisionService(approvals, operations, tasks),
    )


def approve(env, approval_id):
    return env.decisions.decide_approval(
        approval_id, ApprovalDecisionRequest(decision="APPROVED", decision_by="owner")
    )


def test_mail_snapshot_and_typed_receipt_survive_reopen_and_success_reuse(env):
    evaluation = env.service.evaluate(env.call)
    preview = env.decisions.get_preview(evaluation.approval_id)
    assert len(preview.arguments.body) > 2000
    approve(env, evaluation.approval_id)
    delivered = env.service.execute(env.call, approval_id=evaluation.approval_id)
    assert isinstance(delivered.result, MockMailResult)
    reopened = SQLiteToolOperationRepository(env.path)
    reopened.initialize()
    saved = reopened.get(env.call.operation_id)
    assert saved.arguments_snapshot == preview.arguments == env.call.arguments
    assert saved.result == delivered.result
    assert env.service.evaluate(env.call) == evaluation
    assert (
        env.service.execute(env.call, approval_id=evaluation.approval_id) == delivered
    )
    assert (
        env.service.execute(env.call, approval_id=evaluation.approval_id) == delivered
    )
    assert env.tools.calls == (env.call,)
    kinds = [event.event_type for event in env.audit.list_events(env.task.task_id)]
    for kind in (
        "approval_requested",
        "approval_approved",
        "tool_operation_started",
        "tool_operation_succeeded",
        "tool_operation_reused",
    ):
        assert kinds.count(kind) == 1


def test_changed_snapshot_cannot_replace_an_existing_operation(env):
    env.service.evaluate(env.call)
    changed = build_mail_call(
        env.task.task_id,
        env.task.thread_id,
        MockMailArguments(**{**env.call.arguments.model_dump(), "body": "replacement"}),
    )
    with pytest.raises(ToolOperationConflictError):
        env.service.evaluate(changed)
    assert (
        env.operations.get(env.call.operation_id).arguments_snapshot
        == env.call.arguments
    )
    assert env.tools.calls == ()


@pytest.mark.parametrize("phase", ["approval", "decision", "claim", "finish"])
@pytest.mark.parametrize("after_commit", [False, True])
def test_fact_and_audit_share_commit_and_acknowledgement_boundary(
    env, monkeypatch, fail_sqlite_commit, phase, after_commit
):
    now = datetime.now(UTC)
    binding = env.call.model_dump(include=set(OperationBinding.model_fields))
    env.operations.create_or_get(
        ToolOperation(
            **binding,
            arguments_snapshot=env.call.arguments,
            status="PENDING",
            created_at=now,
            updated_at=now,
        )
    )
    candidate = Approval(
        **binding,
        approval_id=approval_id_for(env.call.operation_id),
        status="PENDING",
        created_at=now,
        updated_at=now,
    )
    if phase != "approval":
        env.approvals.create_or_get(candidate)
    if phase in ("claim", "finish"):
        approve(env, candidate.approval_id)
    if phase == "finish":
        env.operations.claim(env.call.operation_id, started_at=datetime.now(UTC))
    target = env.approvals if phase in ("approval", "decision") else env.operations
    original_open = target._open
    fail_sqlite_commit(target, env.path, after_commit=after_commit)
    with pytest.raises(TaskStorageError):
        if phase == "approval":
            env.approvals.create_or_get(candidate)
        elif phase == "decision":
            approve(env, candidate.approval_id)
        elif phase == "claim":
            env.operations.claim(env.call.operation_id, started_at=datetime.now(UTC))
        else:
            env.operations.finish(
                env.call.operation_id,
                status=ToolOperationStatus.SUCCEEDED,
                finished_at=datetime.now(UTC),
                result=MockMailResult(message_id=uuid4()),
            )
    monkeypatch.setattr(target, "_open", original_open)
    kinds = [event.event_type for event in env.audit.list_events(env.task.task_id)]
    expected = {
        "approval": "approval_requested",
        "decision": "approval_approved",
        "claim": "tool_operation_started",
        "finish": "tool_operation_succeeded",
    }[phase]
    assert kinds.count(expected) == int(after_commit)
    if phase == "approval":
        assert (env.approvals.get(candidate.approval_id) is not None) == after_commit
    elif phase == "decision":
        assert env.approvals.get(candidate.approval_id).status == (
            "APPROVED" if after_commit else "PENDING"
        )
    else:
        assert env.operations.get(env.call.operation_id).status == (
            ("EXECUTING" if after_commit else "PENDING")
            if phase == "claim"
            else ("SUCCEEDED" if after_commit else "EXECUTING")
        )
    assert env.tools.calls == ()


def test_phase_three_database_migration_keeps_legacy_results_without_backfill(tmp_path):
    path = tmp_path / "old.sqlite3"
    tasks = SQLiteTaskRepository(path)
    tasks.initialize()
    now = datetime.now(UTC)
    task = tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="demo_tool",
            status="RUNNING",
            input=DemoToolInput(tool_name="mock_echo", text="old"),
            created_at=now,
            updated_at=now,
        )
    )
    call = build_tool_call(task.task_id, task.thread_id, task.input)
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE tool_operations (
            operation_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
            thread_id TEXT NOT NULL, call_key TEXT NOT NULL,
            tool_name TEXT NOT NULL, request_digest TEXT NOT NULL,
            status TEXT NOT NULL, result_json TEXT, error_json TEXT, started_at TEXT,
            finished_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(task_id, call_key))""")
        db.execute(
            "INSERT INTO tool_operations VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(call.operation_id),
                str(task.task_id),
                str(task.thread_id),
                call.call_key,
                call.tool_name,
                call.request_digest,
                "SUCCEEDED",
                '{"text":"old"}',
                None,
                now.isoformat(),
                now.isoformat(),
                now.isoformat(),
                now.isoformat(),
            ),
        )
    before = SQLiteAuditRepository(path).list_events(task.task_id)
    operations = SQLiteToolOperationRepository(path)
    operations.initialize()
    operations.initialize()
    saved = operations.get(call.operation_id)
    assert saved.result == TaskResult(text="old") and saved.arguments_snapshot is None
    assert saved.status == "SUCCEEDED"
    assert SQLiteAuditRepository(path).list_events(task.task_id) == before
    assert tasks.get(task.task_id) == task
