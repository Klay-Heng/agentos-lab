"""Phase 4 boundaries shared by independently implemented paper and mail modules."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agentos.audit import make_audit_event
from agentos.core.tool_identity import tool_request_digest
from agentos.models import (
    ApprovalPreview,
    AuditDetails,
    AuditEventType,
    BriefingStats,
    ContractModel,
    CreateTaskRequest,
    DemoToolInput,
    MockMailArguments,
    MockMailResult,
    PaperBriefingInput,
    PaperBriefingResult,
    PaperSummary,
    PreparedBriefing,
    ProcessedItem,
    Task,
    TaskStatus,
    ToolCall,
    ToolOperation,
)


def mail(**changes):
    return MockMailArguments(
        **{
            "recipient": "owner@example.org",
            "subject": "Security briefing",
            "body": "A" * 3000,
            **changes,
        }
    )


def summary():
    return PaperSummary(
        item_key="doi:10.1234/example", title="Security", summary="Safe summary"
    )


def prepared(nonempty=True):
    count = int(nonempty)
    return PreparedBriefing(
        stats=BriefingStats(
            fetched=count,
            matched=count,
            filtered=0,
            processed=count,
            duplicates=0,
            busy=0,
        ),
        summaries=(summary(),) if nonempty else (),
        mail=mail() if nonempty else None,
    )


def binding():
    arguments = mail()
    return dict(
        task_id=uuid4(),
        thread_id=uuid4(),
        operation_id=uuid4(),
        call_key="briefing_send",
        tool_name="mock_send_mail",
        request_digest=tool_request_digest("mock_send_mail", arguments.model_dump()),
    )


def test_briefing_request_is_typed_frozen_and_cannot_select_policy():
    request = CreateTaskRequest(
        task_type="paper_briefing", input={"recipient": "owner@example.org"}
    )
    assert isinstance(request.input, PaperBriefingInput)
    assert request.input.max_papers == 10
    with pytest.raises(ValidationError):
        request.input.max_papers = 5
    with pytest.raises(ValidationError):
        CreateTaskRequest(
            task_type="paper_briefing",
            input={"recipient": "owner@example.org", "approved": True},
        )
    with pytest.raises(ValidationError):
        DemoToolInput(tool_name="mock_send_mail", text="bypass")


@pytest.mark.parametrize(
    "changes",
    [
        {"dataset": "https://untrusted.example"},
        {"max_papers": True},
        {"max_papers": 21},
        {"keywords": []},
        {"keywords": [" "]},
        {"recipient": "missing-at"},
        {"recipient": "owner@example.org\r\nBcc: attacker@example.org"},
    ],
)
def test_briefing_input_rejects_invalid_or_unbounded_fields(changes):
    with pytest.raises(ValidationError):
        PaperBriefingInput(**{"recipient": "owner@example.org", **changes})


@pytest.mark.parametrize(
    "changes", [{"subject": "a\nb"}, {"body": " "}, {"body": "x" * 100001}]
)
def test_mail_rejects_invalid_subject_or_body(changes):
    with pytest.raises(ValidationError):
        mail(**changes)


def test_full_mail_snapshot_is_bound_to_digest_and_legacy_operation_stays_valid():
    data = binding()
    arguments = mail()
    now = datetime.now(UTC)
    operation = ToolOperation(
        **data,
        arguments_snapshot=arguments,
        status="PENDING",
        created_at=now,
        updated_at=now,
    )
    assert operation.arguments_snapshot.body == "A" * 3000
    assert ToolCall(**data, arguments=arguments).arguments == arguments
    for field in ("recipient", "subject", "body"):
        changes = {field: "other@example.org" if field == "recipient" else "changed"}
        changed = mail(**changes)
        assert (
            tool_request_digest("mock_send_mail", changed.model_dump())
            != data["request_digest"]
        )
        with pytest.raises(ValidationError):
            ToolOperation(
                **data,
                arguments_snapshot=changed,
                status="PENDING",
                created_at=now,
                updated_at=now,
            )
    with pytest.raises(ValidationError):
        ToolOperation(**data, status="PENDING", created_at=now, updated_at=now)
    legacy = {**data, "tool_name": "mock_notify"}
    assert (
        ToolOperation(
            **legacy, status="PENDING", created_at=now, updated_at=now
        ).arguments_snapshot
        is None
    )


def test_mail_preview_and_receipt_are_explicit_contracts():
    preview = ApprovalPreview(**binding(), approval_id=uuid4(), arguments=mail())
    assert preview.arguments.body == "A" * 3000
    assert MockMailResult(message_id=uuid4()).mock is True
    assert issubclass(ApprovalPreview, ContractModel)
    with pytest.raises(ValidationError):
        ApprovalPreview(
            **binding(), approval_id=uuid4(), arguments=mail(body="changed")
        )


@pytest.mark.parametrize("status", ["MOCK_SENT", "REJECTED", "NO_NEW_ITEMS"])
def test_result_distinguishes_execution_rejection_and_no_new_items(status):
    data = dict(
        status=status,
        prepared=prepared(status != "NO_NEW_ITEMS"),
        executed=status == "MOCK_SENT",
    )
    if status != "NO_NEW_ITEMS":
        data.update(approval_id=uuid4(), operation_id=uuid4())
    if status == "MOCK_SENT":
        data["receipt"] = MockMailResult(message_id=uuid4())
    if status == "REJECTED":
        data["reason"] = "Owner rejected"
    result = PaperBriefingResult(**data)
    now = datetime.now(UTC)
    task = Task(
        task_id=uuid4(),
        thread_id=uuid4(),
        task_type="paper_briefing",
        status="SUCCEEDED",
        input={"recipient": "owner@example.org"},
        result=result,
        created_at=now,
        updated_at=now,
    )
    assert Task.model_validate_json(task.model_dump_json()) == task
    with pytest.raises(ValidationError):
        PaperBriefingResult(**{**data, "executed": not data["executed"]})


def test_preparation_rejects_double_inclusion_and_inconsistent_counts():
    with pytest.raises(ValidationError):
        BriefingStats(
            fetched=1, matched=1, filtered=0, processed=0, duplicates=0, busy=0
        )
    with pytest.raises(ValidationError):
        PreparedBriefing(
            stats=BriefingStats(
                fetched=2, matched=2, filtered=0, processed=2, duplicates=0, busy=0
            ),
            summaries=(summary(), summary()),
            mail=mail(),
        )
    with pytest.raises(ValidationError):
        PreparedBriefing(stats=prepared(False).stats, mail=mail())


def test_memory_scope_requires_its_own_result_type_and_identity():
    now = datetime.now(UTC)
    values = dict(
        scope="paper_briefing:v1",
        item_key=summary().item_key,
        identity_kind="doi",
        normalized_identity="10.1234/example",
        task_id=uuid4(),
        status="PROCESSED",
        result=summary(),
        processed_at=now,
        created_at=now,
        updated_at=now,
    )
    assert ProcessedItem(**values).result == summary()
    for changes in (
        {"scope": "papers"},
        {"result": {"text": "old title"}},
        {"item_key": "doi:10.1234/different"},
    ):
        with pytest.raises(ValidationError):
            ProcessedItem(**{**values, **changes})


@pytest.mark.parametrize(
    "details",
    [
        {"body": "private mail"},
        {"recipient": "private@example.org"},
        {"reason_code": "raw exception: secret"},
        {"source": "manual"},
    ],
)
def test_audit_details_reject_leaks_and_wrong_event_payload(details):
    with pytest.raises(ValidationError):
        make_audit_event(
            event_key="safe:key",
            event_type=AuditEventType.TASK_CREATED,
            task_id=uuid4(),
            thread_id=uuid4(),
            event_time=datetime.now(UTC),
            actor="runtime",
            details=details,
        )


def test_transition_audit_details_are_typed():
    assert (
        AuditDetails(previous_status="CREATED", next_status="RUNNING").next_status
        is TaskStatus.RUNNING
    )


def test_registered_briefing_adapter_uses_typed_original_context():
    from unittest.mock import Mock

    from agentos.adapters.langgraph import LangGraphWorkflowAdapter

    result = PaperBriefingResult(
        status="NO_NEW_ITEMS",
        prepared=prepared(False),
        executed=False,
    )
    graph = Mock()
    graph.invoke.return_value = {"result": result.model_dump(mode="json")}
    adapter = LangGraphWorkflowAdapter(Mock(), graphs={"paper_briefing": graph})
    task_id, thread_id = uuid4(), uuid4()
    input_data = PaperBriefingInput(recipient="owner@example.org")
    outcome = adapter.execute("paper_briefing", input_data, thread_id, task_id=task_id)
    assert outcome.result == result
    graph.invoke.assert_called_once_with(
        {
            "task_id": str(task_id),
            "thread_id": str(thread_id),
            "input": input_data.model_dump(mode="json"),
        },
        {
            "configurable": {"thread_id": str(thread_id)},
            "metadata": {"task_id": str(task_id)},
        },
    )
