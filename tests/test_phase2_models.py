"""Validate phase 2 trust boundaries and persistent snapshot invariants."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from agentos.models import (
    Approval,
    ApprovalDecisionRequest,
    CreateTaskRequest,
    DemoToolInput,
    DemoToolResult,
    GovernanceEvaluation,
    ResumeTaskRequest,
    Task,
    TaskInput,
    TaskResult,
    ToolCall,
    ToolOperation,
    WorkflowCompleted,
    WorkflowInterrupted,
    WorkflowOutcome,
)

NOW = datetime(2026, 12, 3, tzinfo=UTC)


def binding():
    return dict(
        task_id=uuid4(),
        thread_id=uuid4(),
        operation_id=uuid4(),
        call_key="demo_tool_call",
        tool_name="mock_notify",
        request_digest="a" * 64,
    )


def approval_data(**changes):
    values = dict(
        **binding(),
        approval_id=uuid4(),
        status="PENDING",
        created_at=NOW,
        updated_at=NOW,
    )
    values.update(changes)
    return values


def operation_data(**changes):
    values = dict(**binding(), status="PENDING", created_at=NOW, updated_at=NOW)
    values.update(changes)
    return values


def tool_task(**changes):
    values = dict(
        task_id=uuid4(),
        thread_id=uuid4(),
        task_type="demo_tool",
        status="WAITING_APPROVAL",
        input={"tool_name": "mock_notify", "text": "  hello  "},
        created_at=NOW,
        updated_at=NOW,
    )
    values.update(changes)
    return Task.model_validate(values)


@pytest.mark.parametrize("tool_name", ["mock_echo", "mock_notify", "mock_blocked"])
def test_tool_request_roundtrip_and_no_policy_field(tool_name):
    payload = {
        "task_type": "demo_tool",
        "input": {"tool_name": tool_name, "text": "  hello  "},
    }
    request = CreateTaskRequest.model_validate(payload)
    assert isinstance(request.input, DemoToolInput)
    assert request.input.text == "hello"
    assert CreateTaskRequest.model_validate_json(request.model_dump_json()) == request
    for key, value in {"decision": "ALLOW", "approved": True}.items():
        with pytest.raises(ValidationError):
            CreateTaskRequest.model_validate(
                {**payload, "input": {**payload["input"], key: value}}
            )


@pytest.mark.parametrize(
    ("task_type", "input_data"),
    [
        ("demo_tool", {"text": "hello"}),
        ("demo_echo", {"tool_name": "mock_notify", "text": "hello"}),
        ("demo_tool", {"tool_name": "unknown", "text": "hello"}),
        ("demo_tool", {"tool_name": "mock_echo", "text": 12}),
    ],
)
def test_workflow_payload_must_match_declared_type(task_type, input_data):
    with pytest.raises(ValidationError):
        CreateTaskRequest(task_type=task_type, input=input_data)


def test_waiting_task_has_no_terminal_payload_and_keeps_distinct_ids():
    task = tool_task()
    assert task.result is None and task.error is None
    assert Task.model_validate_json(task.model_dump_json()) == task
    for changes in [
        {"result": {"text": "premature success"}},
        {"error": {"code": "WORKFLOW_EXECUTION_FAILED", "message": "wrong"}},
        {"thread_id": task.task_id, "task_id": task.task_id},
    ]:
        with pytest.raises(ValidationError):
            tool_task(**changes)


def test_tool_task_success_matches_workflow_and_tool():
    result = DemoToolResult(
        tool_name="mock_notify",
        operation_id=uuid4(),
        executed=False,
        text="Skipped",
        reason="Rejected by owner",
    )
    task = tool_task(status="SUCCEEDED", result=result)
    assert Task.model_validate_json(task.model_dump_json()) == task
    with pytest.raises(ValidationError):
        tool_task(status="SUCCEEDED", result=TaskResult(text="wrong workflow"))
    with pytest.raises(ValidationError):
        tool_task(
            status="SUCCEEDED", result={**result.model_dump(), "tool_name": "mock_echo"}
        )
    for changes in [{"reason": None}, {"executed": True}, {"executed": "false"}]:
        with pytest.raises(ValidationError):
            DemoToolResult.model_validate({**result.model_dump(), **changes})


@pytest.mark.parametrize("status", ["PENDING", "APPROVED", "REJECTED"])
def test_approval_roundtrip_with_complete_binding_and_utc(status):
    local_time = NOW.astimezone(timezone(timedelta(hours=8)))
    changes = {"created_at": local_time, "updated_at": local_time, "status": status}
    if status != "PENDING":
        changes.update(decision_by="owner", decided_at=local_time, reason="reviewed")
    approval = Approval.model_validate(approval_data(**changes))
    assert approval.created_at.tzinfo == UTC
    if approval.decided_at:
        assert approval.decided_at.tzinfo == UTC
    assert Approval.model_validate_json(approval.model_dump_json()) == approval
    with pytest.raises(ValidationError):
        approval.status = "REJECTED"


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "PENDING", "decision_by": "owner"},
        {"status": "PENDING", "reason": "no decision"},
        {"status": "PENDING", "decided_at": NOW},
        {"status": "APPROVED"},
        {"status": "APPROVED", "decision_by": "owner"},
        {"status": "REJECTED", "decision_by": "owner", "decided_at": NOW},
        {
            "status": "APPROVED",
            "decision_by": "owner",
            "decided_at": NOW - timedelta(seconds=1),
        },
        {
            "status": "APPROVED",
            "decision_by": "owner",
            "decided_at": NOW + timedelta(seconds=1),
        },
        {"created_at": NOW.replace(tzinfo=None)},
        {"updated_at": NOW - timedelta(seconds=1)},
        {"request_digest": "A" * 64},
        {"request_digest": "a" * 63},
        {"request_digest": "g" * 64},
        {"request_digest": "a" * 64 + "\n"},
        {"call_key": "unstable call"},
        {"call_key": "x" * 65},
        {"tool_name": "unknown"},
    ],
)
def test_approval_rejects_inconsistent_or_unbound_data(changes):
    with pytest.raises(ValidationError):
        Approval.model_validate(approval_data(**changes))


@pytest.mark.parametrize(
    "payload",
    [
        {"decision": "PENDING", "decision_by": "owner"},
        {"decision": "ALLOW", "decision_by": "owner"},
        {"decision": "APPROVED", "decision_by": " "},
        {"decision": "REJECTED", "decision_by": "owner"},
        {"decision": "APPROVED", "decision_by": "owner", "task_id": str(uuid4())},
    ],
)
def test_client_cannot_set_approval_state_or_binding(payload):
    with pytest.raises(ValidationError):
        ApprovalDecisionRequest.model_validate(payload)


def test_resume_only_references_saved_approval():
    approval_id = uuid4()
    assert ResumeTaskRequest(approval_id=str(approval_id)).approval_id == approval_id
    for extra in [
        {"approved": True},
        {"input": {"text": "changed"}},
        {"thread_id": str(uuid4())},
    ]:
        with pytest.raises(ValidationError):
            ResumeTaskRequest.model_validate({"approval_id": approval_id, **extra})
    with pytest.raises(ValidationError):
        ResumeTaskRequest(approval_id="invalid")


@pytest.mark.parametrize("status", ["PENDING", "EXECUTING", "SUCCEEDED", "FAILED"])
def test_operation_roundtrip_and_execution_lifetime(status):
    changes = {"status": status}
    if status != "PENDING":
        changes["started_at"] = NOW
    if status in {"SUCCEEDED", "FAILED"}:
        changes["finished_at"] = NOW
        changes.update(
            {"result": {"text": "done"}}
            if status == "SUCCEEDED"
            else {"error": {"code": "TOOL_EXECUTION_FAILED", "message": "Tool failed."}}
        )
    operation = ToolOperation.model_validate(operation_data(**changes))
    assert ToolOperation.model_validate_json(operation.model_dump_json()) == operation


@pytest.mark.parametrize(
    "changes",
    [
        {"started_at": NOW},
        {"result": {"text": "done"}},
        {"status": "EXECUTING"},
        {"status": "EXECUTING", "started_at": NOW, "finished_at": NOW},
        {"status": "EXECUTING", "started_at": NOW, "result": {"text": "done"}},
        {"status": "SUCCEEDED", "started_at": NOW, "finished_at": NOW},
        {"status": "FAILED", "started_at": NOW, "finished_at": NOW},
        {"status": "SUCCEEDED", "started_at": NOW, "result": {"text": "done"}},
        {"status": "EXECUTING", "started_at": NOW - timedelta(seconds=1)},
    ],
)
def test_operation_cannot_claim_or_finish_with_inconsistent_data(changes):
    with pytest.raises(ValidationError):
        ToolOperation.model_validate(operation_data(**changes))


def test_typed_outcome_distinguishes_waiting_from_completion():
    codec = TypeAdapter(WorkflowOutcome)
    for outcome in [
        WorkflowCompleted(result=TaskResult(text="echo")),
        WorkflowInterrupted(approval_id=uuid4(), operation_id=uuid4()),
    ]:
        assert codec.validate_json(outcome.model_dump_json()) == outcome
    for payload in [
        {"status": "WAITING_APPROVAL"},
        {"status": "COMPLETED"},
        {
            "status": "WAITING_APPROVAL",
            "approval_id": str(uuid4()),
            "operation_id": str(uuid4()),
            "result": {"text": "wrong"},
        },
    ]:
        with pytest.raises(ValidationError):
            codec.validate_python(payload)


def test_confirmation_must_reference_approval_but_allow_deny_cannot():
    assert GovernanceEvaluation(
        decision="CONFIRM", reason="Review", approval_id=uuid4()
    )
    for decision in ["ALLOW", "DENY"]:
        assert GovernanceEvaluation(decision=decision, reason="Policy")
        with pytest.raises(ValidationError):
            GovernanceEvaluation(
                decision=decision, reason="Policy", approval_id=uuid4()
            )
    with pytest.raises(ValidationError):
        GovernanceEvaluation(decision="CONFIRM", reason="Review")


def test_tool_call_uses_validated_arguments_and_cannot_mutate_them():
    call = ToolCall(**binding(), arguments=TaskInput(text="hello"))
    assert ToolCall.model_validate_json(call.model_dump_json()) == call
    with pytest.raises(ValidationError):
        call.arguments.text = "changed"
