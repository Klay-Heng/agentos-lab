"""HTTP contract for approval query, decision and task resume.

Dependencies are replaced with contract doubles, so these tests cover routing,
status mapping and request validation only. Real graph, storage and lifespan
behaviour is covered by tests/test_phase2_http_integration.py.
"""

import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from agentos.api.approvals import get_approval_service
from agentos.api.tasks import get_runtime
from agentos.contracts import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    ApprovalService,
    BusinessConflictError,
    ResumableTaskRuntime,
    TaskNotFoundError,
    TaskResumeConflictError,
    TaskStorageError,
)
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import (
    Approval,
    ApprovalStatus,
    Task,
    TaskStatus,
)

pytestmark = pytest.mark.anyio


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
def runtime():
    return Mock(spec=ResumableTaskRuntime)


@pytest.fixture
def approvals():
    return Mock(spec=ApprovalService)


@pytest.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as test_client,
    ):
        yield test_client


def approval_snapshot(status=ApprovalStatus.PENDING):
    now = datetime.now(UTC)
    task_id, thread_id = uuid4(), uuid4()
    values = {
        "approval_id": uuid4(),
        "task_id": task_id,
        "thread_id": thread_id,
        "operation_id": uuid4(),
        "call_key": "demo_tool_call",
        "tool_name": "mock_notify",
        "request_digest": "0" * 64,
        "status": status,
        "created_at": now,
        "updated_at": now,
    }
    if status is not ApprovalStatus.PENDING:
        values["decision_by"] = "owner"
        values["decided_at"] = now
    if status is ApprovalStatus.REJECTED:
        values["reason"] = "Owner declined"
    return Approval.model_validate(values)


def waiting_task():
    now = datetime.now(UTC)
    return Task.model_validate(
        {
            "task_id": uuid4(),
            "thread_id": uuid4(),
            "task_type": "demo_tool",
            "status": TaskStatus.WAITING_APPROVAL,
            "input": {"tool_name": "mock_notify", "text": "hello"},
            "created_at": now,
            "updated_at": now,
        }
    )


def succeeded_task(waiting: Task):
    """The same task after an approved resume executed the tool once."""
    now = datetime.now(UTC)
    return Task.model_validate(
        {
            **waiting.model_dump(),
            "status": TaskStatus.SUCCEEDED,
            "result": {
                "tool_name": "mock_notify",
                "operation_id": uuid4(),
                "executed": True,
                "text": waiting.input.text,
            },
            "updated_at": now,
        }
    )


def override(app, runtime=None, approvals=None):
    if runtime is not None:
        app.dependency_overrides[get_runtime] = lambda: runtime
    if approvals is not None:
        app.dependency_overrides[get_approval_service] = lambda: approvals


def decision_payload(decision="APPROVED", **extra):
    payload = {"decision": decision, "decision_by": "owner"}
    if decision == "REJECTED":
        payload["reason"] = "Owner declined"
    return {**payload, **extra}


# --- Approval query -------------------------------------------------------


async def test_list_approvals_passes_both_filters_and_returns_records(
    app, client, approvals
):
    first, second = approval_snapshot(), approval_snapshot()
    approvals.list_approvals.return_value = [first, second]
    override(app, approvals=approvals)

    response = await client.get("/api/v1/approvals")

    assert response.status_code == 200
    assert response.json() == [
        first.model_dump(mode="json"),
        second.model_dump(mode="json"),
    ]
    approvals.list_approvals.assert_called_once_with(task_id=None, status=None)


async def test_list_approvals_forwards_task_and_status_filters(app, client, approvals):
    task_id = uuid4()
    approvals.list_approvals.return_value = []
    override(app, approvals=approvals)

    response = await client.get(
        "/api/v1/approvals",
        params={"task_id": str(task_id), "status": "PENDING"},
    )

    assert response.status_code == 200
    assert response.json() == []
    approvals.list_approvals.assert_called_once_with(
        task_id=task_id, status=ApprovalStatus.PENDING
    )


async def test_list_approvals_storage_failure_returns_safe_503(app, client, approvals):
    secret = "private database path and SQL must not leak"
    approvals.list_approvals.side_effect = TaskStorageError(secret)
    override(app, approvals=approvals)

    response = await client.get("/api/v1/approvals")

    assert response.status_code == 503
    assert response.json() == {"detail": "Approval storage is unavailable"}
    assert secret not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    "params",
    [
        {"task_id": "not-a-uuid"},
        {"status": "APPROVED_MAYBE"},
        {"status": ""},
    ],
)
async def test_invalid_list_filters_return_422_without_query(
    app, client, approvals, params
):
    override(app, approvals=approvals)

    response = await client.get("/api/v1/approvals", params=params)

    assert response.status_code == 422
    approvals.list_approvals.assert_not_called()


# --- Approval decision ----------------------------------------------------


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
async def test_decision_is_saved_and_returned(app, client, approvals, decision):
    approval_id = uuid4()
    decided = approval_snapshot(ApprovalStatus(decision))
    approvals.decide_approval.return_value = decided
    override(app, approvals=approvals)

    response = await client.post(
        f"/api/v1/approvals/{approval_id}/decision",
        json=decision_payload(decision),
    )

    assert response.status_code == 200
    assert response.json() == decided.model_dump(mode="json")
    assert response.json()["status"] == decision
    approvals.decide_approval.assert_called_once()
    called_id, called_request = approvals.decide_approval.call_args.args
    assert called_id == approval_id
    assert called_request.decision == decision
    assert called_request.decision_by == "owner"


async def test_missing_approval_decision_returns_404(app, client, approvals):
    approval_id = uuid4()
    approvals.decide_approval.side_effect = ApprovalNotFoundError(approval_id)
    override(app, approvals=approvals)

    response = await client.post(
        f"/api/v1/approvals/{approval_id}/decision", json=decision_payload()
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Approval not found"}


async def test_conflicting_decision_returns_safe_409(app, client, approvals):
    secret = "saved decision by another actor must not leak"
    approvals.decide_approval.side_effect = ApprovalConflictError(secret)
    override(app, approvals=approvals)

    response = await client.post(
        f"/api/v1/approvals/{uuid4()}/decision", json=decision_payload()
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Approval decision conflicts with the saved record"
    }
    assert secret not in response.text
    assert "Traceback" not in response.text


async def test_decision_storage_failure_returns_safe_503(app, client, approvals):
    secret = "private database path and SQL must not leak"
    approvals.decide_approval.side_effect = TaskStorageError(secret)
    override(app, approvals=approvals)

    response = await client.post(
        f"/api/v1/approvals/{uuid4()}/decision", json=decision_payload()
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "Approval storage is unavailable"}
    assert secret not in response.text


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"decision": "APPROVED"},
        {"decision": "APPROVED", "decision_by": ""},
        {"decision": "APPROVED", "decision_by": "   "},
        {"decision": "APPROVED", "decision_by": "x" * 2001},
        {"decision": "REJECTED", "decision_by": "owner"},
        {"decision": "PENDING", "decision_by": "owner"},
        {"decision": "approved", "decision_by": "owner"},
        {"decision": "APPROVED", "decision_by": 123},
        {"decision": "APPROVED", "decision_by": "owner", "approved": True},
        {"decision": "APPROVED", "decision_by": "owner", "task_id": str(uuid4())},
    ],
)
async def test_invalid_decision_returns_422_without_saving(
    app, client, approvals, payload
):
    override(app, approvals=approvals)

    response = await client.post(f"/api/v1/approvals/{uuid4()}/decision", json=payload)

    assert response.status_code == 422
    approvals.decide_approval.assert_not_called()


async def test_invalid_approval_uuid_returns_422_without_saving(app, client, approvals):
    override(app, approvals=approvals)

    response = await client.post(
        "/api/v1/approvals/not-a-uuid/decision", json=decision_payload()
    )

    assert response.status_code == 422
    approvals.decide_approval.assert_not_called()


# --- Task resume ----------------------------------------------------------


async def test_resume_returns_latest_task_for_saved_approval(app, client, runtime):
    task = waiting_task()
    resumed = succeeded_task(task)
    runtime.resume_task.return_value = resumed
    override(app, runtime=runtime)
    approval_id = uuid4()

    response = await client.post(
        f"/api/v1/tasks/{task.task_id}/resume", json={"approval_id": str(approval_id)}
    )

    assert response.status_code == 200
    assert response.json() == resumed.model_dump(mode="json")
    called_id, called_request = runtime.resume_task.call_args.args
    assert called_id == task.task_id
    assert called_request.approval_id == approval_id


@pytest.mark.parametrize("error_type", [TaskNotFoundError, ApprovalNotFoundError])
async def test_resume_missing_records_return_404(app, client, runtime, error_type):
    runtime.resume_task.side_effect = error_type(uuid4())
    override(app, runtime=runtime)

    response = await client.post(
        f"/api/v1/tasks/{uuid4()}/resume", json={"approval_id": str(uuid4())}
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Task or approval not found"}


@pytest.mark.parametrize(
    "error_type",
    [
        TaskResumeConflictError,
        ApprovalConflictError,
        BusinessConflictError,
    ],
)
async def test_resume_conflicts_return_safe_409(app, client, runtime, error_type):
    secret = "checkpoint and binding detail must not leak"
    runtime.resume_task.side_effect = error_type(secret)
    override(app, runtime=runtime)

    response = await client.post(
        f"/api/v1/tasks/{uuid4()}/resume", json={"approval_id": str(uuid4())}
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Task cannot resume from this approval"}
    assert secret not in response.text
    assert "Traceback" not in response.text


async def test_resume_storage_failure_returns_safe_503(app, client, runtime):
    secret = "private database path and SQL must not leak"
    runtime.resume_task.side_effect = TaskStorageError(secret)
    override(app, runtime=runtime)

    response = await client.post(
        f"/api/v1/tasks/{uuid4()}/resume", json={"approval_id": str(uuid4())}
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "Task storage is unavailable"}
    assert secret not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"approval_id": "not-a-uuid"},
        {"approval_id": None},
        {"approval_id": str(uuid4()), "decision": "APPROVED"},
        {"approval_id": str(uuid4()), "decision_by": "owner"},
        {"approval_id": str(uuid4()), "input": {"tool_name": "mock_echo", "text": "x"}},
        {"approval_id": str(uuid4()), "thread_id": str(uuid4())},
        {"approval_id": str(uuid4()), "approved": True},
        {"approval_id": str(uuid4()), "status": "APPROVED"},
    ],
)
async def test_resume_rejects_client_permission_fields_with_422(
    app, client, runtime, payload
):
    override(app, runtime=runtime)

    response = await client.post(f"/api/v1/tasks/{uuid4()}/resume", json=payload)

    assert response.status_code == 422
    runtime.resume_task.assert_not_called()


async def test_invalid_task_uuid_returns_422_without_resume(app, client, runtime):
    override(app, runtime=runtime)

    response = await client.post(
        "/api/v1/tasks/not-a-uuid/resume", json={"approval_id": str(uuid4())}
    )

    assert response.status_code == 422
    runtime.resume_task.assert_not_called()


# --- Regression: existing endpoints stay unchanged ------------------------


async def test_existing_task_endpoints_still_work_with_real_lifespan(client):
    created = await client.post(
        "/api/v1/tasks",
        json={"task_type": "demo_echo", "input": {"text": "hello AgentOS"}},
    )
    assert created.status_code == 201
    assert created.json()["status"] == "SUCCEEDED"

    queried = await client.get(f"/api/v1/tasks/{created.json()['task_id']}")
    assert queried.status_code == 200
    assert queried.json() == created.json()

    health = await client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


async def test_approval_query_without_service_override_uses_lifespan_state(
    app, client, settings
):
    # No waiting task exists yet, so the real service must return an empty list.
    response = await client.get("/api/v1/approvals")

    assert response.status_code == 200
    assert response.json() == []
    with sqlite3.connect(settings.task_database_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"tasks", "approvals", "tool_operations"} <= tables
