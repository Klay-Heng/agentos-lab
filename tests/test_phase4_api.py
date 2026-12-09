"""HTTP contract for task audit timelines, mail previews and memory scopes.

Dependencies are replaced with contract doubles, so these tests cover routing,
parameter validation and status mapping only. Real graph, storage, audit
transactions and lifespan behaviour is covered by
tests/test_phase4_http_integration.py.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from agentos.api.approvals import get_preview_service
from agentos.api.audit import get_audit_service
from agentos.api.memory import get_memory_service
from agentos.contracts import (
    ApprovalNotFoundError,
    ApprovalPreviewService,
    ApprovalPreviewUnavailableError,
    AuditService,
    MemoryService,
    TaskNotFoundError,
    TaskStorageError,
)
from agentos.core.config import Settings
from agentos.core.tool_identity import tool_request_digest
from agentos.main import create_app
from agentos.models import (
    ApprovalPreview,
    AuditDetails,
    AuditEvent,
    AuditEventPage,
    AuditEventType,
    MockMailArguments,
    PaperSummary,
    ProcessedItem,
    ProcessingStatus,
    StoredAuditEvent,
)

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
SECRET = "private database path and SQL must not leak"
RECIPIENT = "owner@example.org"
SUBJECT = "AgentOS security briefing"
BODY = "1. Deterministic summary of one security paper."


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        task_database_path=tmp_path / "tasks.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def audit():
    return Mock(spec=AuditService)


@pytest.fixture
def previews():
    return Mock(spec=ApprovalPreviewService)


@pytest.fixture
def memory():
    return Mock(spec=MemoryService)


@pytest.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as test_client,
    ):
        yield test_client


def override(app, *, audit=None, previews=None, memory=None):
    if audit is not None:
        app.dependency_overrides[get_audit_service] = lambda: audit
    if previews is not None:
        app.dependency_overrides[get_preview_service] = lambda: previews
    if memory is not None:
        app.dependency_overrides[get_memory_service] = lambda: memory


def stored_event(seq: int, *, task_id=None, event_type=AuditEventType.TASK_CREATED):
    task_id = task_id if task_id is not None else uuid4()
    event = AuditEvent(
        event_id=uuid4(),
        event_key=f"task:{task_id}:{event_type.value}",
        event_type=event_type,
        task_id=task_id,
        thread_id=uuid4(),
        event_time=NOW,
        actor="runtime",
        details=AuditDetails(),
    )
    return StoredAuditEvent(**event.model_dump(), seq=seq)


def event_page(*events: StoredAuditEvent, cursor: int | None = None) -> AuditEventPage:
    if not events:
        return AuditEventPage(items=(), next_after_seq=cursor or 0)
    return AuditEventPage(
        items=events, next_after_seq=cursor if cursor is not None else events[-1].seq
    )


def mail_preview(approval_id=None) -> ApprovalPreview:
    arguments = MockMailArguments(recipient=RECIPIENT, subject=SUBJECT, body=BODY)
    return ApprovalPreview(
        task_id=uuid4(),
        thread_id=uuid4(),
        operation_id=uuid4(),
        call_key="briefing_send",
        tool_name="mock_send_mail",
        request_digest=tool_request_digest(
            "mock_send_mail", arguments.model_dump(mode="json")
        ),
        approval_id=approval_id if approval_id is not None else uuid4(),
        arguments=arguments,
    )


def summary_item(scope="paper_briefing:v1") -> ProcessedItem:
    item_key = "doi:10.1234/demo"
    result = (
        PaperSummary(item_key=item_key, title="Security paper", summary="A summary.")
        if scope == "paper_briefing:v1"
        else {"text": "Security paper"}
    )
    return ProcessedItem.model_validate(
        {
            "scope": scope,
            "item_key": item_key,
            "identity_kind": "doi",
            "normalized_identity": "10.1234/demo",
            "task_id": uuid4(),
            "status": ProcessingStatus.PROCESSED,
            "result": result,
            "created_at": NOW,
            "updated_at": NOW,
            "processed_at": NOW,
        }
    )


# --- Task audit timeline ---------------------------------------------------


async def test_task_events_return_the_saved_page_with_its_cursor(app, client, audit):
    task_id = uuid4()
    events = (
        stored_event(3, task_id=task_id),
        stored_event(7, task_id=task_id, event_type=AuditEventType.TASK_STARTED),
    )
    audit.list_events.return_value = event_page(*events)
    override(app, audit=audit)

    response = await client.get(f"/api/v1/tasks/{task_id}/events")

    assert response.status_code == 200
    body = response.json()
    assert [item["seq"] for item in body["items"]] == [3, 7]
    assert body["next_after_seq"] == 7
    assert body == event_page(*events).model_dump(mode="json")
    audit.list_events.assert_called_once_with(
        task_id, event_type=None, after_seq=0, limit=50
    )


async def test_task_events_pass_filters_and_bounded_limit_to_the_service(
    app, client, audit
):
    task_id = uuid4()
    audit.list_events.return_value = event_page()
    override(app, audit=audit)

    response = await client.get(
        f"/api/v1/tasks/{task_id}/events",
        params={
            "event_type": "tool_operation_succeeded",
            "after_seq": "12",
            "limit": "5",
        },
    )

    assert response.status_code == 200
    audit.list_events.assert_called_once_with(
        task_id,
        event_type=AuditEventType.TOOL_OPERATION_SUCCEEDED,
        after_seq=12,
        limit=5,
    )


async def test_empty_page_keeps_the_requested_cursor(app, client, audit):
    task_id = uuid4()
    audit.list_events.return_value = event_page(cursor=42)
    override(app, audit=audit)

    response = await client.get(
        f"/api/v1/tasks/{task_id}/events", params={"after_seq": "42"}
    )

    assert response.status_code == 200
    assert response.json() == {"items": [], "next_after_seq": 42}


async def test_missing_task_returns_404_without_a_private_message(app, client, audit):
    task_id = uuid4()
    audit.list_events.side_effect = TaskNotFoundError(task_id)
    override(app, audit=audit)

    response = await client.get(f"/api/v1/tasks/{task_id}/events")

    assert response.status_code == 404
    assert response.json() == {"detail": "Task not found"}


async def test_audit_storage_failure_returns_a_safe_503(app, client, audit):
    task_id = uuid4()
    audit.list_events.side_effect = TaskStorageError(SECRET)
    override(app, audit=audit)

    response = await client.get(f"/api/v1/tasks/{task_id}/events")

    assert response.status_code == 503
    assert response.json() == {"detail": "Audit storage is unavailable"}
    assert SECRET not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": "5.0"},
        {"limit": "abc"},
        {"limit": ""},
        {"after_seq": -1},
        {"after_seq": "1.5"},
        {"after_seq": "9223372036854775808"},
        {"event_type": "task_deleted"},
        {"event_type": "TASK_CREATED"},
    ],
)
async def test_invalid_event_query_is_refused_before_the_service(
    app, client, audit, params
):
    override(app, audit=audit)

    response = await client.get(f"/api/v1/tasks/{uuid4()}/events", params=params)

    assert response.status_code == 422
    audit.list_events.assert_not_called()


@pytest.mark.parametrize("task_id", ["not-a-uuid", "0", "1234"])
async def test_malformed_task_identifier_is_refused_before_the_service(
    app, client, audit, task_id
):
    override(app, audit=audit)

    response = await client.get(f"/api/v1/tasks/{task_id}/events")

    assert response.status_code == 422
    audit.list_events.assert_not_called()


async def test_events_route_is_registered_and_documents_its_page(app, client):
    paths = app.openapi()["paths"]

    assert "/api/v1/tasks/{task_id}/events" in paths
    responses = paths["/api/v1/tasks/{task_id}/events"]["get"]["responses"]
    assert responses["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuditEventPage"
    }


# --- Approval mail preview -------------------------------------------------


async def test_preview_returns_the_frozen_mail_binding(app, client, previews):
    preview = mail_preview()
    previews.get_preview.return_value = preview
    override(app, previews=previews)

    response = await client.get(f"/api/v1/approvals/{preview.approval_id}/preview")

    assert response.status_code == 200
    body = response.json()
    assert body["arguments"] == {
        "recipient": RECIPIENT,
        "subject": SUBJECT,
        "body": BODY,
    }
    assert body["tool_name"] == "mock_send_mail"
    assert body["request_digest"] == preview.request_digest
    assert body == preview.model_dump(mode="json")
    previews.get_preview.assert_called_once_with(preview.approval_id)


async def test_unknown_approval_preview_returns_404(app, client, previews):
    approval_id = uuid4()
    previews.get_preview.side_effect = ApprovalNotFoundError(approval_id)
    override(app, previews=previews)

    response = await client.get(f"/api/v1/approvals/{approval_id}/preview")

    assert response.status_code == 404
    assert response.json() == {"detail": "Approval not found"}


async def test_legacy_tool_without_a_mail_snapshot_returns_409(app, client, previews):
    approval_id = uuid4()
    previews.get_preview.side_effect = ApprovalPreviewUnavailableError(SECRET)
    override(app, previews=previews)

    response = await client.get(f"/api/v1/approvals/{approval_id}/preview")

    assert response.status_code == 409
    assert response.json() == {"detail": "This approval has no mail preview"}
    assert SECRET not in response.text


async def test_inconsistent_snapshot_returns_a_safe_503(app, client, previews):
    approval_id = uuid4()
    previews.get_preview.side_effect = TaskStorageError(SECRET)
    override(app, previews=previews)

    response = await client.get(f"/api/v1/approvals/{approval_id}/preview")

    assert response.status_code == 503
    assert response.json() == {"detail": "Approval storage is unavailable"}
    assert SECRET not in response.text
    assert "Traceback" not in response.text


async def test_malformed_approval_identifier_is_refused_before_the_service(
    app, client, previews
):
    override(app, previews=previews)

    response = await client.get("/api/v1/approvals/not-a-uuid/preview")

    assert response.status_code == 422
    previews.get_preview.assert_not_called()


async def test_preview_route_does_not_change_the_approval_list_contract(app, client):
    paths = app.openapi()["paths"]

    assert "/api/v1/approvals/{approval_id}/preview" in paths
    listed = paths["/api/v1/approvals"]["get"]["responses"]["200"]
    assert listed["content"]["application/json"]["schema"]["items"] == {
        "$ref": "#/components/schemas/Approval"
    }
    assert (
        "arguments"
        not in app.openapi()["components"]["schemas"]["Approval"]["properties"]
    )


# --- Processed item scope --------------------------------------------------


async def test_processed_items_default_to_the_phase_three_scope(app, client, memory):
    memory.list_items.return_value = [summary_item("papers")]
    override(app, memory=memory)

    response = await client.get("/api/v1/processed-items")

    assert response.status_code == 200
    assert response.json()[0]["scope"] == "papers"
    memory.list_items.assert_called_once_with(
        scope="papers", item_key=None, status=None, limit=50
    )


async def test_processed_items_can_read_the_briefing_scope_with_filters(
    app, client, memory
):
    record = summary_item()
    memory.list_items.return_value = [record]
    override(app, memory=memory)

    response = await client.get(
        "/api/v1/processed-items",
        params={"scope": "paper_briefing:v1", "status": "PROCESSED", "limit": "5"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body[0]["scope"] == "paper_briefing:v1"
    assert body[0]["result"]["item_key"] == record.item_key
    memory.list_items.assert_called_once_with(
        scope="paper_briefing:v1",
        item_key=None,
        status=ProcessingStatus.PROCESSED,
        limit=5,
    )


@pytest.mark.parametrize(
    "scope", ["paper_briefing", "PAPERS", "paper_briefing:v2", "", "papers "]
)
async def test_unknown_scope_is_refused_before_the_service(app, client, memory, scope):
    override(app, memory=memory)

    response = await client.get("/api/v1/processed-items", params={"scope": scope})

    assert response.status_code == 422
    memory.list_items.assert_not_called()
