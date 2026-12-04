"""P2-03 business rules against real SQLite, including races and uncertainty."""

import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest

from agentos.contracts import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    TaskStorageError,
    ToolExecutionError,
    ToolOperationConflictError,
    ToolOperationNotFoundError,
)
from agentos.governance import (
    ApprovalDecisionService,
    MockToolExecutor,
    ToolGovernanceService,
    approval_id_for,
    build_tool_call,
    operation_id_for,
    request_digest_for,
)
from agentos.models import (
    ApprovalDecisionRequest,
    ApprovalStatus,
    DemoToolInput,
    Task,
    TaskError,
    TaskResult,
    TaskStatus,
    ToolCall,
    ToolOperationStatus,
)
from agentos.storage import (
    SQLiteApprovalRepository,
    SQLiteTaskRepository,
    SQLiteToolOperationRepository,
)


@pytest.fixture
def env(tmp_path):
    database = tmp_path / "business.sqlite3"
    tasks = SQLiteTaskRepository(database)
    approvals = SQLiteApprovalRepository(database)
    operations = SQLiteToolOperationRepository(database)
    for repository in (tasks, approvals, operations):
        repository.initialize()
    tools = MockToolExecutor()
    return SimpleNamespace(
        database=database,
        tasks=tasks,
        approvals=approvals,
        operations=operations,
        tools=tools,
        governance=ToolGovernanceService(
            approvals, operations, tasks, tool_executor=tools
        ),
        decisions=ApprovalDecisionService(approvals, operations, tasks),
    )


def new_call(env, tool_name="mock_echo", *, text="hello", status=TaskStatus.RUNNING):
    now = datetime.now(UTC)
    task = env.tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="demo_tool",
            status=status,
            input=DemoToolInput(tool_name=tool_name, text=text),
            created_at=now,
            updated_at=now,
        )
    )
    return build_tool_call(task.task_id, task.thread_id, task.input)


def decide(env, call, decision="APPROVED", actor="alice", reason=None):
    return env.decisions.decide_approval(
        approval_id_for(call.operation_id),
        ApprovalDecisionRequest(decision=decision, decision_by=actor, reason=reason),
    )


def changed(call, **changes):
    return ToolCall.model_validate({**call.model_dump(), **changes})


def test_stable_identifiers_match_spec_and_ignore_arguments():
    task_id = UUID("00000000-0000-0000-0000-000000000001")
    thread_id = UUID("00000000-0000-0000-0000-000000000002")
    call = build_tool_call(
        task_id, thread_id, DemoToolInput(tool_name="mock_notify", text="  中文  ")
    )
    assert call.operation_id == uuid5(
        NAMESPACE_URL, f"agentos:v1:operation:{task_id}:demo_tool_call"
    )
    assert approval_id_for(call.operation_id) == uuid5(
        NAMESPACE_URL, f"agentos:v1:approval:{call.operation_id}"
    )
    expected_json = '{"arguments":{"text":"中文"},"tool_name":"mock_notify"}'
    assert call.request_digest == hashlib.sha256(expected_json.encode()).hexdigest()
    assert call.arguments.text == "中文"
    other = build_tool_call(
        task_id, thread_id, DemoToolInput(tool_name="mock_echo", text="changed")
    )
    assert other.operation_id == call.operation_id
    assert other.request_digest != call.request_digest
    assert operation_id_for(uuid4()) != call.operation_id
    assert operation_id_for(task_id, "another_call") != call.operation_id


def test_canonical_digest_normalizes_whitespace_and_handles_json_escaping():
    raw = '  引号" \\ 换行\ntext  '
    input_data = DemoToolInput(tool_name="mock_echo", text=raw)
    canonical = json.dumps(
        {"tool_name": "mock_echo", "arguments": {"text": raw.strip()}},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    assert (
        request_digest_for(input_data)
        == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    )
    assert request_digest_for(input_data) == request_digest_for(
        DemoToolInput(tool_name="mock_echo", text=raw.strip())
    )


@pytest.mark.parametrize(
    ("tool", "policy"),
    [("mock_echo", "ALLOW"), ("mock_notify", "CONFIRM"), ("mock_blocked", "DENY")],
)
def test_evaluation_prepares_stable_records_without_invoking_tools(env, tool, policy):
    call = new_call(env, tool)
    first = env.governance.evaluate(call)
    second = env.governance.evaluate(call)
    assert first == second
    assert first.decision == policy
    assert env.tools.calls == ()
    assert env.operations.get(call.operation_id).status == ToolOperationStatus.PENDING
    if policy == "CONFIRM":
        assert first.approval_id == approval_id_for(call.operation_id)
        assert env.decisions.get_approval(first.approval_id).status == "PENDING"
        assert len(env.decisions.list_approvals()) == 1
    else:
        assert first.approval_id is None
        assert env.decisions.list_approvals() == []


def test_allow_executes_once_and_returns_saved_result_even_after_reopen(env):
    call = new_call(env)
    env.governance.evaluate(call)
    first = env.governance.execute(call)
    fresh_tools = MockToolExecutor()
    reopened = ToolGovernanceService(
        SQLiteApprovalRepository(env.database),
        SQLiteToolOperationRepository(env.database),
        SQLiteTaskRepository(env.database),
        tool_executor=fresh_tools,
    )
    reopened.evaluate(call)
    assert reopened.execute(call) == first
    assert first.executed and first.text == "hello"
    assert first.operation_id == call.operation_id
    assert env.tools.calls == (call,)
    assert fresh_tools.calls == ()


def test_deny_never_claims_or_invokes(env):
    call = new_call(env, "mock_blocked")
    env.governance.evaluate(call)
    for _ in range(2):
        result = env.governance.execute(call)
        assert not result.executed and result.reason
    assert env.tools.calls == ()
    assert env.operations.get(call.operation_id).status == "PENDING"


def test_confirm_requires_saved_decision_then_executes_once(env):
    call = new_call(env, "mock_notify")
    evaluation = env.governance.evaluate(call)
    for approval_id in (None, uuid4(), evaluation.approval_id):
        with pytest.raises(ApprovalConflictError):
            env.governance.execute(call, approval_id=approval_id)
    decided = decide(env, call)
    assert env.tools.calls == ()  # Deciding is not executing.
    assert env.operations.get(call.operation_id).status == "PENDING"
    assert env.governance.evaluate(call) == evaluation
    assert env.decisions.get_approval(evaluation.approval_id) == decided
    result = env.governance.execute(call, approval_id=evaluation.approval_id)
    assert result.executed
    assert env.governance.execute(call, approval_id=evaluation.approval_id) == result
    assert env.tools.calls == (call,)


def test_rejection_is_read_back_without_claiming_or_executing(env):
    call = new_call(env, "mock_notify")
    evaluation = env.governance.evaluate(call)
    decide(env, call, "REJECTED", reason="Owner declined")
    for _ in range(2):
        result = env.governance.execute(call, approval_id=evaluation.approval_id)
        assert not result.executed and result.reason == "Owner declined"
    assert env.tools.calls == ()
    assert env.operations.get(call.operation_id).status == "PENDING"


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
def test_decision_is_idempotent_and_opposite_conflicts(env, decision):
    call = new_call(env, "mock_notify")
    env.governance.evaluate(call)
    first = decide(env, call, decision, reason="first")
    assert decide(env, call, decision, actor="bob", reason="later") == first
    opposite = "REJECTED" if decision == "APPROVED" else "APPROVED"
    with pytest.raises(ApprovalConflictError):
        decide(env, call, opposite, reason="changed")
    assert env.tools.calls == ()


def test_approval_query_filters_and_missing_id(env):
    first = new_call(env, "mock_notify")
    second = new_call(env, "mock_notify")
    for call in (first, second):
        env.governance.evaluate(call)
    saved = decide(env, first)
    assert env.decisions.list_approvals(task_id=first.task_id) == [saved]
    assert env.decisions.list_approvals(status=ApprovalStatus.APPROVED) == [saved]
    assert (
        env.decisions.list_approvals(
            task_id=second.task_id, status=ApprovalStatus.APPROVED
        )
        == []
    )
    with pytest.raises(ApprovalNotFoundError):
        env.decisions.get_approval(uuid4())
    with pytest.raises(ApprovalNotFoundError):
        env.decisions.decide_approval(
            uuid4(), ApprovalDecisionRequest(decision="APPROVED", decision_by="alice")
        )
    assert env.tools.calls == ()


@pytest.mark.parametrize(
    "field,value",
    [
        ("task_id", uuid4()),
        ("thread_id", uuid4()),
        ("operation_id", uuid4()),
        ("call_key", "another_call"),
        ("tool_name", "mock_echo"),
        ("request_digest", "a" * 64),
        ("arguments", {"text": "changed"}),
    ],
)
def test_tampered_call_is_rejected_at_evaluation_and_execution(env, field, value):
    call = new_call(env, "mock_notify")
    evaluation = env.governance.evaluate(call)
    decide(env, call)
    forged = changed(call, **{field: value})
    with pytest.raises(ToolOperationConflictError):
        env.governance.evaluate(forged)
    with pytest.raises(ToolOperationConflictError):
        env.governance.execute(forged, approval_id=evaluation.approval_id)
    assert env.tools.calls == ()
    assert env.operations.get(call.operation_id).status == "PENDING"


@pytest.mark.parametrize("method", ["evaluate", "execute"])
def test_changed_arguments_with_recomputed_digest_cannot_replace_task_input(
    env, method
):
    call = new_call(env)
    env.governance.evaluate(call)
    forged = build_tool_call(
        call.task_id, call.thread_id, DemoToolInput(tool_name="mock_echo", text="other")
    )
    with pytest.raises(ToolOperationConflictError):
        getattr(env.governance, method)(forged)
    assert env.tools.calls == ()


def test_approval_for_another_task_cannot_authorize_call(env):
    first = new_call(env, "mock_notify")
    second = new_call(env, "mock_notify")
    for call in (first, second):
        env.governance.evaluate(call)
        decide(env, call)
    with pytest.raises(ApprovalConflictError):
        env.governance.execute(first, approval_id=approval_id_for(second.operation_id))
    assert env.tools.calls == ()


def test_approval_cannot_bypass_policy_for_allow_or_deny(env):
    for tool in ("mock_echo", "mock_blocked"):
        call = new_call(env, tool)
        env.governance.evaluate(call)
        with pytest.raises(ApprovalConflictError):
            env.governance.execute(call, approval_id=uuid4())
    assert env.tools.calls == ()


@pytest.mark.parametrize("status", [TaskStatus.CREATED, TaskStatus.WAITING_APPROVAL])
def test_pending_operation_cannot_execute_before_runtime_marks_running(env, status):
    call = new_call(env)
    env.governance.evaluate(call)
    env.tasks.update_state(
        call.task_id,
        expected_status=TaskStatus.RUNNING,
        status=status,
        updated_at=datetime.now(UTC),
    )
    with pytest.raises(ToolOperationConflictError):
        env.governance.execute(call)
    assert env.tools.calls == ()


def test_execute_never_repairs_a_missing_operation(env):
    call = new_call(env)
    with pytest.raises(ToolOperationConflictError):
        env.governance.execute(call)
    assert env.operations.get(call.operation_id) is None
    assert env.tools.calls == ()


def test_saved_approval_with_missing_operation_blocks_reentry_and_decision(env):
    call = new_call(env, "mock_notify")
    env.governance.evaluate(call)
    with sqlite3.connect(env.database) as connection:
        connection.execute("DELETE FROM tool_operations")
    with pytest.raises(ToolOperationConflictError):
        env.governance.evaluate(call)
    with pytest.raises(ToolOperationConflictError):
        decide(env, call)
    assert env.operations.get(call.operation_id) is None
    assert env.tools.calls == ()


def test_missing_approval_does_not_authorize_execution(env):
    call = new_call(env, "mock_notify")
    evaluation = env.governance.evaluate(call)
    with sqlite3.connect(env.database) as connection:
        connection.execute("DELETE FROM approvals")
    with pytest.raises(ApprovalNotFoundError):
        env.governance.execute(call, approval_id=evaluation.approval_id)
    assert env.tools.calls == ()


def test_persisted_approval_binding_is_rechecked_before_decision_and_execution(env):
    call = new_call(env, "mock_notify")
    evaluation = env.governance.evaluate(call)
    with sqlite3.connect(env.database) as connection:
        connection.execute("UPDATE approvals SET request_digest = ?", ("a" * 64,))
    with pytest.raises(ToolOperationConflictError):
        decide(env, call)
    with pytest.raises(ApprovalConflictError):
        env.governance.execute(call, approval_id=evaluation.approval_id)
    assert env.tools.calls == ()


def test_persisted_operation_binding_is_rechecked_before_execution(env):
    call = new_call(env)
    env.governance.evaluate(call)
    with sqlite3.connect(env.database) as connection:
        connection.execute("UPDATE tool_operations SET request_digest = ?", ("a" * 64,))
    with pytest.raises(ToolOperationConflictError):
        env.governance.execute(call)
    assert env.tools.calls == ()


def test_executing_operation_is_uncertain_and_never_replayed(env):
    call = new_call(env)
    env.governance.evaluate(call)
    env.operations.claim(call.operation_id, started_at=datetime.now(UTC))
    env.governance.evaluate(call)
    with pytest.raises(ToolOperationConflictError):
        env.governance.execute(call)
    assert env.tools.calls == ()


def test_failed_tool_is_saved_safely_and_not_retried(env):
    call = new_call(env)
    env.governance.evaluate(call)
    tool = Mock(side_effect=RuntimeError("secret token or provider details"))
    service = ToolGovernanceService(
        env.approvals, env.operations, env.tasks, tool_executor=tool
    )
    for _ in range(2):
        with pytest.raises(ToolExecutionError, match="^Tool execution failed\\.$"):
            service.execute(call)
    assert tool.call_count == 1
    saved = env.operations.get(call.operation_id)
    assert saved.status == "FAILED" and saved.result is None
    assert saved.error.model_dump() == {
        "code": "TOOL_EXECUTION_FAILED",
        "message": "Tool execution failed.",
    }


def test_invalid_tool_result_is_persisted_as_failure(env):
    call = new_call(env)
    env.governance.evaluate(call)
    tool = Mock(return_value={"unexpected": "value"})
    service = ToolGovernanceService(
        env.approvals, env.operations, env.tasks, tool_executor=tool
    )
    with pytest.raises(ToolExecutionError):
        service.execute(call)
    assert env.operations.get(call.operation_id).status == "FAILED"


@pytest.mark.parametrize("tool_fails", [False, True])
def test_outcome_storage_failure_leaves_executing_and_never_replays(
    env, monkeypatch, tool_fails
):
    call = new_call(env)
    env.governance.evaluate(call)
    tool = Mock(
        return_value=TaskResult(text="done"),
        side_effect=RuntimeError("provider secret") if tool_fails else None,
    )
    service = ToolGovernanceService(
        env.approvals, env.operations, env.tasks, tool_executor=tool
    )
    monkeypatch.setattr(
        env.operations, "finish", Mock(side_effect=TaskStorageError("save failed"))
    )
    with pytest.raises(TaskStorageError):
        service.execute(call)
    assert env.operations.get(call.operation_id).status == "EXECUTING"
    with pytest.raises(ToolOperationConflictError):
        service.execute(call)
    assert tool.call_count == 1


def test_claim_storage_failure_never_invokes_tool(env, monkeypatch):
    call = new_call(env)
    env.governance.evaluate(call)
    monkeypatch.setattr(
        env.operations, "claim", Mock(side_effect=TaskStorageError("claim failed"))
    )
    with pytest.raises(TaskStorageError):
        env.governance.execute(call)
    assert env.tools.calls == ()
    assert env.operations.get(call.operation_id).status == "PENDING"


def test_operation_disappearing_during_claim_is_business_conflict(env, monkeypatch):
    call = new_call(env)
    env.governance.evaluate(call)
    monkeypatch.setattr(
        env.operations, "claim", Mock(side_effect=ToolOperationNotFoundError("missing"))
    )
    with pytest.raises(ToolOperationConflictError):
        env.governance.execute(call)
    assert env.tools.calls == ()


@pytest.mark.parametrize("tool_name", ["mock_echo", "mock_notify"])
def test_concurrent_execution_across_service_instances_has_one_tool_effect(
    env, tool_name
):
    call = new_call(env, tool_name)
    evaluation = env.governance.evaluate(call)
    if tool_name == "mock_notify":
        decide(env, call)
    start = threading.Barrier(4)
    entered = threading.Event()
    release = threading.Event()
    tools = env.tools

    def blocked_tool(call):
        result = tools(call)
        entered.set()
        assert release.wait(timeout=10)
        return result

    def execute():
        service = ToolGovernanceService(
            SQLiteApprovalRepository(env.database),
            SQLiteToolOperationRepository(env.database),
            SQLiteTaskRepository(env.database),
            tool_executor=blocked_tool,
        )
        start.wait(timeout=10)
        try:
            return service.execute(call, approval_id=evaluation.approval_id)
        except ToolOperationConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(execute) for _ in range(4)]
        try:
            assert entered.wait(timeout=10)
            assert env.operations.get(call.operation_id).status == "EXECUTING"
        finally:
            release.set()
        outcomes = [future.result(timeout=10) for future in futures]
    successes = [outcome for outcome in outcomes if not isinstance(outcome, Exception)]
    assert successes and all(result.executed for result in successes)
    assert env.tools.calls == (call,)
    assert env.operations.get(call.operation_id).status == "SUCCEEDED"


def test_concurrent_evaluation_and_decisions_reuse_first_records(env):
    call = new_call(env, "mock_notify")
    start = threading.Barrier(4)

    def evaluate():
        start.wait(timeout=10)
        return env.governance.evaluate(call)

    with ThreadPoolExecutor(max_workers=4) as pool:
        evaluations = list(pool.map(lambda _: evaluate(), range(4)))
    assert all(item == evaluations[0] for item in evaluations)
    start = threading.Barrier(4)

    def approve(index):
        start.wait(timeout=10)
        return decide(env, call, actor=f"actor-{index}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        approvals = list(pool.map(approve, range(4)))
    assert all(item == approvals[0] for item in approvals)
    assert env.tools.calls == ()
    assert len(env.decisions.list_approvals()) == 1


def test_mock_tools_are_offline_and_refuse_blocked_tool(env):
    call = new_call(env, "mock_blocked")
    with pytest.raises(ValueError):
        env.tools(call)
    assert env.tools.calls == ()


def test_rejected_approval_survives_service_recreation(env):
    call = new_call(env, "mock_notify")
    evaluation = env.governance.evaluate(call)
    original = decide(env, call, "REJECTED", reason="Do not notify")
    approvals = SQLiteApprovalRepository(env.database)
    operations = SQLiteToolOperationRepository(env.database)
    tasks = SQLiteTaskRepository(env.database)
    decisions = ApprovalDecisionService(approvals, operations, tasks)
    tools = MockToolExecutor()
    governance = ToolGovernanceService(
        approvals, operations, tasks, tool_executor=tools
    )
    assert decisions.get_approval(evaluation.approval_id) == original
    result = governance.execute(call, approval_id=evaluation.approval_id)
    assert not result.executed and result.reason == original.reason
    assert tools.calls == ()


@pytest.mark.parametrize("phase", ["read", "prepare", "decide"])
def test_storage_errors_propagate_without_invocation(env, monkeypatch, phase):
    call = new_call(env, "mock_notify")
    evaluation = env.governance.evaluate(call)
    failure = TaskStorageError("storage unavailable")
    if phase == "read":
        monkeypatch.setattr(env.tasks, "get", Mock(side_effect=failure))
        action = partial(
            env.governance.execute, call, approval_id=evaluation.approval_id
        )
    elif phase == "prepare":
        monkeypatch.setattr(env.operations, "create_or_get", Mock(side_effect=failure))
        action = partial(env.governance.evaluate, call)
    else:
        monkeypatch.setattr(env.approvals, "decide", Mock(side_effect=failure))
        action = partial(decide, env, call)
    with pytest.raises(TaskStorageError) as caught:
        action()
    assert caught.value is failure
    assert env.tools.calls == ()


def test_approval_preparation_failure_can_be_retried_without_resetting_operation(
    env, monkeypatch
):
    call = new_call(env, "mock_notify")
    with monkeypatch.context() as patch:
        patch.setattr(
            env.approvals, "create_or_get", Mock(side_effect=TaskStorageError("fail"))
        )
        with pytest.raises(TaskStorageError):
            env.governance.evaluate(call)
    operation = env.operations.get(call.operation_id)
    assert operation.status == "PENDING"
    evaluation = env.governance.evaluate(call)
    assert env.operations.get(call.operation_id) == operation
    assert env.decisions.get_approval(evaluation.approval_id).status == "PENDING"
    assert env.tools.calls == ()


def test_terminal_task_cannot_prepare_or_execute_new_tool_effect(env):
    call = new_call(env)
    env.governance.evaluate(call)
    env.tasks.update_state(
        call.task_id,
        expected_status=TaskStatus.RUNNING,
        status=TaskStatus.FAILED,
        updated_at=datetime.now(UTC),
        error=TaskError(code="WORKFLOW_EXECUTION_FAILED", message="Failed safely."),
    )
    with pytest.raises(ToolOperationConflictError):
        env.governance.evaluate(call)
    with pytest.raises(ToolOperationConflictError):
        env.governance.execute(call)
    assert env.tools.calls == ()


def test_storage_error_inside_executor_remains_uncertain(env):
    call = new_call(env)
    env.governance.evaluate(call)
    failure = TaskStorageError("tool dependency storage unavailable")
    executor = Mock(side_effect=failure)
    service = ToolGovernanceService(
        env.approvals, env.operations, env.tasks, tool_executor=executor
    )
    with pytest.raises(TaskStorageError) as caught:
        service.execute(call)
    assert caught.value is failure
    assert env.operations.get(call.operation_id).status == "EXECUTING"
    with pytest.raises(ToolOperationConflictError):
        service.execute(call)
    assert executor.call_count == 1


@pytest.mark.parametrize("failed_transition", ["EXECUTING", "SUCCEEDED"])
def test_real_sqlite_write_failure_never_replays_tool(env, failed_transition):
    call = new_call(env)
    env.governance.evaluate(call)
    with sqlite3.connect(env.database) as connection:
        # Only two fixed test values are interpolated into this trigger definition.
        connection.execute(
            "CREATE TRIGGER fail_operation_update BEFORE UPDATE ON tool_operations "
            f"WHEN NEW.status = '{failed_transition}' "
            "BEGIN SELECT RAISE(ABORT, 'injected storage failure'); END"
        )
    with pytest.raises(TaskStorageError):
        env.governance.execute(call)
    operation = env.operations.get(call.operation_id)
    if failed_transition == "EXECUTING":
        assert operation.status == "PENDING"
        assert env.tools.calls == ()
    else:
        assert operation.status == "EXECUTING"
        assert env.tools.calls == (call,)
        with pytest.raises(ToolOperationConflictError):
            env.governance.execute(call)
        assert env.tools.calls == (call,)


@pytest.mark.parametrize("tool_name", ["mock_echo", "mock_notify"])
@pytest.mark.parametrize("winner_state", ["SUCCEEDED", "FAILED", "EXECUTING"])
def test_claim_loser_reads_outcome_committed_after_its_pending_read(
    env, monkeypatch, tool_name, winner_state
):
    call = new_call(env, tool_name)
    evaluation = env.governance.evaluate(call)
    if tool_name == "mock_notify":
        decide(env, call)
    winner_operations = SQLiteToolOperationRepository(env.database)

    def winner_tool(call):
        env.tools(call)
        if winner_state == "FAILED":
            raise RuntimeError("private provider failure")
        return TaskResult(text="saved winner result")

    winner = ToolGovernanceService(
        env.approvals, winner_operations, env.tasks, tool_executor=winner_tool
    )
    loser_tool = Mock(side_effect=AssertionError("Claim loser must not invoke a tool"))
    loser = ToolGovernanceService(
        env.approvals, env.operations, env.tasks, tool_executor=loser_tool
    )
    original_claim = env.operations.claim

    def finish_winner_before_loser_claim(operation_id, *, started_at):
        # The loser has already read PENDING. Commit the winner's state before
        # allowing the loser's real SQLite conditional claim to observe it.
        if winner_state == "EXECUTING":
            winner_operations.claim(operation_id, started_at=started_at)
        elif winner_state == "FAILED":
            with pytest.raises(ToolExecutionError):
                winner.execute(call, approval_id=evaluation.approval_id)
        else:
            winner.execute(call, approval_id=evaluation.approval_id)
        return original_claim(operation_id, started_at=started_at)

    claim = Mock(side_effect=finish_winner_before_loser_claim)
    monkeypatch.setattr(env.operations, "claim", claim)
    if winner_state == "SUCCEEDED":
        result = loser.execute(call, approval_id=evaluation.approval_id)
        assert result.executed and result.text == "saved winner result"
        assert result.operation_id == call.operation_id
    elif winner_state == "FAILED":
        with pytest.raises(ToolExecutionError) as caught:
            loser.execute(call, approval_id=evaluation.approval_id)
        assert str(caught.value) == env.operations.get(call.operation_id).error.message
    else:
        with pytest.raises(ToolOperationConflictError):
            loser.execute(call, approval_id=evaluation.approval_id)
    claim.assert_called_once()
    loser_tool.assert_not_called()
    assert env.tools.calls == (() if winner_state == "EXECUTING" else (call,))
    assert env.operations.get(call.operation_id).status == winner_state


@pytest.mark.parametrize(
    "reread_state", ["missing", "rebound", "storage_error", "pending"]
)
def test_claim_conflict_reread_never_repairs_or_retries(env, monkeypatch, reread_state):
    call = new_call(env)
    env.governance.evaluate(call)
    original_conflict = ToolOperationConflictError("claim lost")
    storage_failure = TaskStorageError("read failed")

    def lose_claim(operation_id, *, started_at):
        if reread_state == "storage_error":
            monkeypatch.setattr(
                env.operations, "get", Mock(side_effect=storage_failure)
            )
        elif reread_state != "pending":
            with sqlite3.connect(env.database) as connection:
                if reread_state == "missing":
                    connection.execute("DELETE FROM tool_operations")
                else:
                    connection.execute(
                        "UPDATE tool_operations SET request_digest = ?", ("a" * 64,)
                    )
        raise original_conflict

    claim = Mock(side_effect=lose_claim)
    monkeypatch.setattr(env.operations, "claim", claim)
    expected = (
        TaskStorageError
        if reread_state == "storage_error"
        else ToolOperationConflictError
    )
    with pytest.raises(expected) as caught:
        env.governance.execute(call)
    if reread_state == "pending":
        assert caught.value is original_conflict
    elif reread_state == "storage_error":
        assert caught.value is storage_failure
    claim.assert_called_once()
    assert env.tools.calls == ()
