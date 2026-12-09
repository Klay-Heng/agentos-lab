"""Security, concurrency and uncertainty guards for the real mail workflow."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from test_mail_workflow import approval, create, decide, events, resume
from test_mail_workflow import env as env
from test_mail_workflow import settings as settings

from agentos.contracts import (
    ApprovalPreviewUnavailableError,
    TaskResumeConflictError,
    TaskStorageError,
    ToolExecutionError,
    ToolOperationConflictError,
)
from agentos.governance import MockMailExecutor, ToolGovernanceService, build_mail_call
from agentos.models import (
    CreateTaskRequest,
    MockMailArguments,
    PreparedBriefing,
    TaskStatus,
)
from agentos.storage import (
    SQLiteApprovalRepository,
    SQLiteAuditRepository,
    SQLiteTaskRepository,
    SQLiteToolOperationRepository,
)


def governance(env):
    return ToolGovernanceService(
        SQLiteApprovalRepository(env.db),
        SQLiteToolOperationRepository(env.db),
        SQLiteTaskRepository(env.db),
        mail_executor=env.app.state.mail_executor,
        audit=SQLiteAuditRepository(env.db),
    )


def mail_call(env, task, saved):
    preview = env.app.state.approval_service.get_preview(saved.approval_id)
    return build_mail_call(
        UUID(task["task_id"]), UUID(task["thread_id"]), preview.arguments
    )


def fail_event(env, kind):
    with sqlite3.connect(env.db) as db:
        db.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events "
            f"WHEN NEW.event_type = '{kind}' "
            "BEGIN SELECT RAISE(ABORT, 'private audit failure'); END"
        )


@pytest.mark.parametrize("field", ["subject", "body"])
def test_new_preparation_still_requires_current_template_consistency(
    env, monkeypatch, field
):
    service = env.app.state.briefing_service
    original = service.prepare

    def inconsistent(*args, **kwargs):
        prepared = original(*args, **kwargs)
        mail = MockMailArguments.model_validate(
            {**prepared.mail.model_dump(), field: "Inconsistent preparation"}
        )
        return PreparedBriefing.model_validate({**prepared.model_dump(), "mail": mail})

    monkeypatch.setattr(service, "prepare", inconsistent)
    with pytest.raises(TaskResumeConflictError, match="Frozen mail"):
        env.app.state.runtime.create_and_run(
            CreateTaskRequest(
                task_type="paper_briefing", input={"recipient": "owner@example.org"}
            )
        )
    assert env.app.state.mail_executor.calls == ()
    assert env.app.state.approval_service.list_approvals() == []
    with sqlite3.connect(env.db) as db:
        assert db.execute("SELECT COUNT(*) FROM tool_operations").fetchone()[0] == 0


def test_undecided_and_wrong_approval_never_send(env):
    waiting = create(env)
    saved = approval(env, waiting)
    assert resume(env, waiting, saved).status_code == 409
    other = create(env, "security_rejected")
    other_approval = approval(env, other)
    decide(env, other_approval)
    assert resume(env, waiting, other_approval).status_code == 409
    assert env.app.state.mail_executor.calls == ()


def test_decision_idempotency_preserves_first_actor_time_and_one_event(env):
    task = create(env)
    saved = approval(env, task)
    first = decide(env, saved)
    again = env.client.post(
        f"/api/v1/approvals/{saved.approval_id}/decision",
        json={"decision": "APPROVED", "decision_by": "different", "reason": "later"},
    )
    assert again.json() == first
    conflict = env.client.post(
        f"/api/v1/approvals/{saved.approval_id}/decision",
        json={"decision": "REJECTED", "decision_by": "different", "reason": "later"},
    )
    assert conflict.status_code == 409
    approved = [
        event for event in events(env, task) if event.event_type == "approval_approved"
    ]
    assert len(approved) == 1 and approved[0].approval_id == saved.approval_id
    assert env.app.state.mail_executor.calls == ()


@pytest.mark.parametrize(
    "field",
    [
        "recipient",
        "subject",
        "body",
        "summary",
        "stats",
        "input",
        "task_id",
        "thread_id",
        "missing_prepared",
        "extra_result",
    ],
)
def test_changed_checkpoint_cannot_send_or_claim_task(env, field):
    task = create(env)
    saved = approval(env, task)
    decide(env, saved)
    graph = env.app.state.runtime._adapter._graphs["paper_briefing"]
    config = {"configurable": {"thread_id": task["thread_id"]}}
    state = graph.get_state(config).values
    if field in ("recipient", "subject", "body"):
        state["prepared"]["mail"][field] = (
            "other@example.org" if field == "recipient" else "changed"
        )
    elif field == "summary":
        state["prepared"]["summaries"][0]["summary"] = "Changed summary"
    elif field == "stats":
        state["prepared"]["stats"]["fetched"] += 1
        state["prepared"]["stats"]["filtered"] += 1
    elif field == "input":
        state["input"]["dataset"] = "security_rejected"
    elif field in ("task_id", "thread_id"):
        state[field] = str(uuid4())
    elif field == "missing_prepared":
        state["prepared"] = None
    else:
        state["result"] = {"untrusted": True}
    graph.update_state(config, state)
    response = resume(env, task, saved)
    assert response.status_code == 409, response.text
    assert (
        env.app.state.runtime.get_task(UUID(task["task_id"])).status
        == TaskStatus.WAITING_APPROVAL
    )
    assert env.app.state.mail_executor.calls == ()


@pytest.mark.parametrize("field", ["recipient", "subject", "body"])
def test_recomputed_call_digest_cannot_replace_persisted_mail(env, field):
    task = create(env)
    saved = approval(env, task)
    decide(env, saved)
    original = mail_call(env, task, saved)
    arguments = MockMailArguments.model_validate(
        {
            **original.arguments.model_dump(),
            field: "other@example.org" if field == "recipient" else "changed",
        }
    )
    forged = build_mail_call(original.task_id, original.thread_id, arguments)
    with pytest.raises(ToolOperationConflictError):
        governance(env).execute(forged, approval_id=saved.approval_id)
    with pytest.raises(ToolOperationConflictError):
        governance(env).evaluate(forged)
    assert env.app.state.mail_executor.calls == ()


@pytest.mark.parametrize("damage", ["missing", "invalid_json", "changed_body"])
def test_corrupt_snapshot_returns_storage_error_not_a_preview(env, damage):
    task = create(env)
    saved = approval(env, task)
    preview = env.app.state.approval_service.get_preview(saved.approval_id)
    if damage == "missing":
        value = None
    elif damage == "invalid_json":
        value = "{"
    else:
        value = MockMailArguments.model_validate(
            {**preview.arguments.model_dump(), "body": "changed"}
        ).model_dump_json()
    with sqlite3.connect(env.db) as db:
        db.execute("UPDATE tool_operations SET arguments_snapshot_json = ?", (value,))
    with pytest.raises(TaskStorageError):
        env.app.state.approval_service.get_preview(saved.approval_id)
    response = env.client.post(
        f"/api/v1/approvals/{saved.approval_id}/decision",
        json={"decision": "APPROVED", "decision_by": "owner"},
    )
    assert response.status_code == 503
    assert env.app.state.mail_executor.calls == ()


def test_legacy_tool_has_no_mail_preview(env):
    task = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "demo_tool",
            "input": {"tool_name": "mock_notify", "text": "demo"},
        },
    ).json()
    saved = approval(env, task)
    with pytest.raises(ApprovalPreviewUnavailableError):
        env.app.state.approval_service.get_preview(saved.approval_id)


def test_concurrent_resumes_have_one_task_claim_and_one_send(env, monkeypatch):
    task = create(env)
    saved = approval(env, task)
    decide(env, saved)
    adapter = env.app.state.runtime._adapter
    original = adapter.validate_resume
    barrier = Barrier(2)

    def validate(task, approval):
        original(task, approval)
        if task.status == TaskStatus.WAITING_APPROVAL:
            barrier.wait(timeout=10)

    monkeypatch.setattr(adapter, "validate_resume", validate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: resume(env, task, saved), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert len(env.app.state.mail_executor.calls) == 1
    kinds = [event.event_type.value for event in events(env, task)]
    for kind in (
        "workflow_resumed",
        "tool_operation_started",
        "tool_operation_succeeded",
    ):
        assert kinds.count(kind) == 1
    operation_facts = [
        event
        for event in events(env, task)
        if event.event_type.value.startswith("tool_operation_")
    ]
    assert all(event.approval_id == saved.approval_id for event in operation_facts)


@pytest.mark.parametrize(
    "kind", ["tool_policy_confirmation_required", "approval_requested"]
)
def test_preparation_audit_failure_stops_before_waiting_or_sending(env, kind):
    fail_event(env, kind)
    response = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "paper_briefing",
            "input": {"recipient": "owner@example.org"},
        },
    )
    assert response.status_code == 503
    assert env.app.state.mail_executor.calls == ()
    with sqlite3.connect(env.db) as db:
        assert db.execute("SELECT status FROM tasks").fetchone()[0] == "RUNNING"
        assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
        assert (
            db.execute(
                "SELECT COUNT(*) FROM audit_events WHERE event_type = ?", (kind,)
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
def test_decision_fact_and_audit_roll_back_together(env, decision):
    task = create(env)
    saved = approval(env, task)
    fail_event(
        env, "approval_approved" if decision == "APPROVED" else "approval_rejected"
    )
    response = env.client.post(
        f"/api/v1/approvals/{saved.approval_id}/decision",
        json={"decision": decision, "decision_by": "owner", "reason": "reviewed"},
    )
    assert response.status_code == 503
    assert (
        env.app.state.approval_service.get_approval(saved.approval_id).status
        == "PENDING"
    )
    assert env.app.state.mail_executor.calls == ()


@pytest.mark.parametrize(
    "fault",
    [
        "start_audit",
        "receipt",
        "success_audit",
        "failure_audit",
        "checkpoint",
        "task_result",
    ],
)
def test_post_claim_or_send_fault_preserves_committed_facts_without_replay(
    env, monkeypatch, fault
):
    task = create(env)
    saved = approval(env, task)
    call = mail_call(env, task, saved)
    decide(env, saved)
    with monkeypatch.context() as patch:
        if fault in ("start_audit", "success_audit", "failure_audit"):
            fail_event(
                env,
                {
                    "start_audit": "tool_operation_started",
                    "success_audit": "tool_operation_succeeded",
                    "failure_audit": "tool_operation_failed",
                }[fault],
            )
            if fault == "failure_audit":
                original = MockMailExecutor.__call__

                def fail(self, call):
                    original(self, call)
                    raise RuntimeError("private provider details")

                patch.setattr(MockMailExecutor, "__call__", fail)
        elif fault == "checkpoint":
            saver = env.app.state.runtime._adapter._graphs[
                "paper_briefing"
            ].checkpointer
            original = saver.put

            def put(config, checkpoint, metadata, new_versions):
                if "result" in checkpoint["channel_values"]:
                    raise sqlite3.OperationalError("private checkpoint path")
                return original(config, checkpoint, metadata, new_versions)

            patch.setattr(saver, "put", put)
        else:
            table = "tool_operations" if fault == "receipt" else "tasks"
            with sqlite3.connect(env.db) as db:
                db.execute(
                    f"CREATE TRIGGER fail_result BEFORE UPDATE ON {table} "
                    "WHEN NEW.status='SUCCEEDED' "
                    "BEGIN SELECT RAISE(ABORT, 'private SQL'); END"
                )
        response = resume(env, task, saved)
        assert response.status_code == 503, response.text
        assert "private" not in response.text
    operation = SQLiteToolOperationRepository(env.db).get(saved.operation_id)
    expected = (
        "PENDING"
        if fault == "start_audit"
        else ("SUCCEEDED" if fault in ("checkpoint", "task_result") else "EXECUTING")
    )
    assert operation.status == expected
    count = 0 if fault == "start_audit" else 1
    assert len(env.app.state.mail_executor.calls) == count
    kinds = [event.event_type.value for event in events(env, task)]
    assert ("tool_operation_succeeded" in kinds) == (expected == "SUCCEEDED")
    assert "tool_operation_failed" not in kinds
    assert "task_succeeded" not in kinds
    with sqlite3.connect(env.db) as db:
        db.execute("DROP TRIGGER IF EXISTS fail_result")
        db.execute("DROP TRIGGER IF EXISTS fail_audit")
    assert resume(env, task, saved).status_code == 409
    if expected == "SUCCEEDED":
        result = governance(env).execute(call, approval_id=saved.approval_id)
        assert result.result == operation.result
        assert (
            sum(
                event.event_type == "tool_operation_reused"
                for event in events(env, task)
            )
            == 1
        )
    elif expected == "EXECUTING":
        with pytest.raises(ToolOperationConflictError):
            governance(env).execute(call, approval_id=saved.approval_id)
    assert len(env.app.state.mail_executor.calls) == count


def test_tool_failure_saves_safe_failed_record_and_never_retries(env, monkeypatch):
    task = create(env)
    saved = approval(env, task)
    call = mail_call(env, task, saved)
    decide(env, saved)
    original = MockMailExecutor.__call__

    def fail(self, call):
        original(self, call)
        raise RuntimeError("private provider token")

    monkeypatch.setattr(MockMailExecutor, "__call__", fail)
    response = resume(env, task, saved)
    assert response.status_code == 200 and response.json()["status"] == "FAILED"
    assert "private" not in response.text
    with pytest.raises(ToolExecutionError, match="^Tool execution failed\\.$"):
        governance(env).execute(call, approval_id=saved.approval_id)
    assert len(env.app.state.mail_executor.calls) == 1
    kinds = [event.event_type.value for event in events(env, task)]
    assert "tool_operation_failed" in kinds and "tool_operation_succeeded" not in kinds


@pytest.mark.parametrize("after_commit", [False, True])
def test_receipt_commit_failure_or_ack_loss_never_sends_again(
    env, monkeypatch, fail_sqlite_commit, after_commit
):
    task = create(env)
    saved = approval(env, task)
    call = mail_call(env, task, saved)
    decide(env, saved)
    repository = env.app.state.runtime._operations
    original_finish, original_open = repository.finish, repository._open

    def finish(*args, **kwargs):
        fail_sqlite_commit(repository, env.db, after_commit=after_commit)
        try:
            return original_finish(*args, **kwargs)
        finally:
            monkeypatch.setattr(repository, "_open", original_open)

    monkeypatch.setattr(repository, "finish", finish)
    response = resume(env, task, saved)
    assert response.status_code == 503
    assert len(env.app.state.mail_executor.calls) == 1
    operation = repository.get(saved.operation_id)
    assert operation.status == ("SUCCEEDED" if after_commit else "EXECUTING")
    kinds = [event.event_type.value for event in events(env, task)]
    assert kinds.count("tool_operation_succeeded") == int(after_commit)
    assert resume(env, task, saved).status_code == 409
    if after_commit:
        assert (
            governance(env).execute(call, approval_id=saved.approval_id).result
            == operation.result
        )
    else:
        with pytest.raises(ToolOperationConflictError):
            governance(env).execute(call, approval_id=saved.approval_id)
    assert len(env.app.state.mail_executor.calls) == 1


@pytest.mark.parametrize("after_commit", [False, True])
def test_execution_claim_ack_loss_never_authorizes_mail(
    env, monkeypatch, fail_sqlite_commit, after_commit
):
    task = create(env)
    saved = approval(env, task)
    decide(env, saved)
    repository = env.app.state.runtime._operations
    original_open = repository._open
    fail_sqlite_commit(repository, env.db, after_commit=after_commit)
    assert resume(env, task, saved).status_code == 503
    monkeypatch.setattr(repository, "_open", original_open)
    assert repository.get(saved.operation_id).status == (
        "EXECUTING" if after_commit else "PENDING"
    )
    kinds = [event.event_type.value for event in events(env, task)]
    assert kinds.count("tool_operation_started") == int(after_commit)
    assert "tool_operation_succeeded" not in kinds
    assert env.app.state.mail_executor.calls == ()
    assert resume(env, task, saved).status_code == 409
    assert env.app.state.mail_executor.calls == ()


def test_schedule_slots_share_memory_but_not_the_original_mail_task(env):
    schedule = env.client.post(
        "/api/v1/schedules",
        json={
            "task_request": {
                "task_type": "paper_briefing",
                "input": {"recipient": "owner@example.org"},
            },
            "interval_seconds": 10,
            "start_at": "2026-01-01T00:00:00Z",
            "enabled": True,
        },
    )
    assert schedule.status_code == 201
    schedule_id = schedule.json()["schedule_id"]
    url = f"/api/v1/schedules/{schedule_id}/fire"
    first = env.client.post(url, json={"scheduled_for": "2026-01-01T00:00:00Z"})
    assert first.status_code == 201
    duplicate = env.client.post(url, json={"scheduled_for": "2026-01-01T00:00:00Z"})
    assert duplicate.status_code == 200
    assert duplicate.json()["task"] == first.json()["task"]
    later = env.client.post(url, json={"scheduled_for": "2026-01-01T00:00:10Z"})
    assert later.status_code == 201
    assert later.json()["task"]["result"]["status"] == "NO_NEW_ITEMS"
    task = first.json()["task"]
    saved = approval(env, task)
    decide(env, saved)
    assert resume(env, task, saved).status_code == 200
    assert len(env.app.state.summary_processor.calls) == 4
    assert len(env.app.state.mail_executor.calls) == 1
    accepted = next(
        event for event in events(env, task) if event.event_type == "trigger_accepted"
    )
    assert str(accepted.schedule_id) == schedule_id
    assert str(accepted.trigger_id) == first.json()["trigger_id"]
