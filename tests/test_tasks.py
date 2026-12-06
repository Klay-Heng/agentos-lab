"""HTTP contract for task creation and query, including controlled failures."""

import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from agentos.api.tasks import get_runtime
from agentos.contracts import (
    TaskNotFoundError,
    TaskRuntime,
    TaskStateConflictError,
    TaskStorageError,
)
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import Task, TaskStatus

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
    return Mock(spec=TaskRuntime)


@pytest.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as test_client,
    ):
        yield test_client


def request_payload(text="hello AgentOS"):
    return {"task_type": "demo_echo", "input": {"text": text}}


def task_snapshot(status=TaskStatus.SUCCEEDED):
    now = datetime.now(UTC)
    values = {
        "task_id": uuid4(),
        "thread_id": uuid4(),
        "task_type": "demo_echo",
        "status": status,
        "input": {"text": "hello AgentOS"},
        "created_at": now,
        "updated_at": now,
    }
    if status == TaskStatus.SUCCEEDED:
        values["result"] = {"text": "hello AgentOS"}
    if status == TaskStatus.FAILED:
        values["error"] = {
            "code": "WORKFLOW_EXECUTION_FAILED",
            "message": "Workflow execution failed.",
        }
    return Task.model_validate(values)


async def test_create_and_query_real_tasks_without_changing_health(client):
    first = await client.post("/api/v1/tasks", json=request_payload("  first task\n"))
    second = await client.post("/api/v1/tasks", json=request_payload("second task"))

    assert first.status_code == 201
    assert second.status_code == 201
    first_task = Task.model_validate(first.json())
    second_task = Task.model_validate(second.json())
    assert first_task.status == TaskStatus.SUCCEEDED
    assert first_task.input.text == "first task"
    assert first_task.result.text == "first task"
    assert first_task.error is None
    assert first_task.task_id != first_task.thread_id
    assert second_task.task_id not in {first_task.task_id, first_task.thread_id}
    assert second_task.thread_id not in {first_task.task_id, first_task.thread_id}

    queried = await client.get(f"/api/v1/tasks/{first_task.task_id}")
    assert queried.status_code == 200
    assert queried.json() == first.json()

    health = await client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


async def test_saved_workflow_failure_is_still_http_201(app, client, runtime):
    failed = task_snapshot(TaskStatus.FAILED)
    runtime.create_and_run.return_value = failed
    app.dependency_overrides[get_runtime] = lambda: runtime

    response = await client.post("/api/v1/tasks", json=request_payload())

    assert response.status_code == 201
    assert response.json() == failed.model_dump(mode="json")
    assert response.json()["error"]["code"] == "WORKFLOW_EXECUTION_FAILED"
    runtime.create_and_run.assert_called_once()


async def test_missing_task_returns_404(app, client, runtime):
    task_id = uuid4()
    runtime.get_task.side_effect = TaskNotFoundError(task_id)
    app.dependency_overrides[get_runtime] = lambda: runtime

    response = await client.get(f"/api/v1/tasks/{task_id}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Task not found"}
    runtime.get_task.assert_called_once_with(task_id)


@pytest.mark.parametrize("error_type", [TaskStorageError, TaskStateConflictError])
@pytest.mark.parametrize("operation", ["create", "get"])
async def test_storage_failures_return_safe_503(
    app, client, runtime, operation, error_type
):
    task_id = uuid4()
    secret = "private database path and SQL must not leak"
    error = error_type(secret)
    app.dependency_overrides[get_runtime] = lambda: runtime
    if operation == "create":
        runtime.create_and_run.side_effect = error
        response = await client.post("/api/v1/tasks", json=request_payload())
    else:
        runtime.get_task.side_effect = error
        response = await client.get(f"/api/v1/tasks/{task_id}")

    assert response.status_code == 503
    assert response.json() == {"detail": "Task storage is unavailable"}
    assert secret not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"task_type": "demo_echo"},
        {"task_type": "demo_echo", "input": {}},
        request_payload(""),
        request_payload(" \t\n"),
        request_payload("x" * 2001),
        request_payload(123),
        {"task_type": "unknown", "input": {"text": "hello"}},
        {**request_payload(), "task_id": str(uuid4())},
        {
            "task_type": "demo_echo",
            "input": {"text": "hello", "force_fail": True},
        },
    ],
)
async def test_invalid_creation_returns_422_without_execution(
    app, client, runtime, settings, payload
):
    app.dependency_overrides[get_runtime] = lambda: runtime

    response = await client.post("/api/v1/tasks", json=payload)

    assert response.status_code == 422
    runtime.create_and_run.assert_not_called()
    with sqlite3.connect(settings.task_database_path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()
    assert count == (0,)


async def test_invalid_task_uuid_returns_422_without_query(app, client, runtime):
    app.dependency_overrides[get_runtime] = lambda: runtime

    response = await client.get("/api/v1/tasks/not-a-uuid")

    assert response.status_code == 422
    runtime.get_task.assert_not_called()


async def test_registered_tool_workflow_returns_persisted_wait(client, app, settings):
    response = await client.post(
        "/api/v1/tasks",
        json={
            "task_type": "demo_tool",
            "input": {"tool_name": "mock_notify", "text": "hello"},
        },
    )
    assert response.status_code == 201
    assert response.json()["status"] == "WAITING_APPROVAL"
    assert app.state.tool_executor.calls == ()
    with sqlite3.connect(settings.task_database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone() == (1,)


async def test_workflow_input_mismatch_returns_422_without_execution(
    app, client, runtime
):
    app.dependency_overrides[get_runtime] = lambda: runtime
    response = await client.post(
        "/api/v1/tasks", json={"task_type": "demo_tool", "input": {"text": "hello"}}
    )
    assert response.status_code == 422
    runtime.create_and_run.assert_not_called()
