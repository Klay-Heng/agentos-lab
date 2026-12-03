"""Phase 1 end-to-end acceptance across HTTP, Runtime, storage and LangGraph."""

import sqlite3
from collections.abc import AsyncIterator
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.adapters.langgraph import LangGraphWorkflowAdapter
from agentos.api.tasks import get_runtime
from agentos.contracts import WorkflowAdapter
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import Task, TaskStatus
from agentos.runtime.service import RuntimeService
from agentos.storage.tasks import SQLiteTaskRepository
from agentos.workflows.demo import build_demo_echo_graph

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
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as test_client,
    ):
        yield test_client


def request_payload(text):
    return {"task_type": "demo_echo", "input": {"text": text}}


async def test_http_tasks_and_checkpoints_survive_restart_without_replay(
    app, settings, monkeypatch
):
    original_execute = LangGraphWorkflowAdapter.execute
    execute_spy = Mock()

    def execute(adapter, task_type, input_data, thread_id, *, task_id):
        execute_spy(task_type, input_data, thread_id)
        return original_execute(
            adapter, task_type, input_data, thread_id, task_id=task_id
        )

    monkeypatch.setattr(LangGraphWorkflowAdapter, "execute", execute)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        responses = [
            await client.post("/api/v1/tasks", json=request_payload(text))
            for text in ["first persisted task", "second persisted task"]
        ]
        assert [response.status_code for response in responses] == [201, 201]
        tasks = [Task.model_validate(response.json()) for response in responses]
        assert all(task.status == TaskStatus.SUCCEEDED for task in tasks)
        assert len({task.task_id for task in tasks}) == 2
        assert len({task.thread_id for task in tasks}) == 2
        assert execute_spy.call_count == 2

    # Rebuild application resources, then read through HTTP without executing a graph.
    execute_spy.reset_mock()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as restarted_client,
    ):
        for task, response in zip(tasks, responses, strict=True):
            queried = await restarted_client.get(f"/api/v1/tasks/{task.task_id}")
            assert queried.status_code == 200
            assert queried.json() == response.json()
        execute_spy.assert_not_called()

    # Read each original thread through the Checkpointer's public graph interface.
    with SqliteSaver.from_conn_string(settings.checkpoint_database_path) as saver:
        graph = build_demo_echo_graph(saver)
        for task in tasks:
            state = graph.get_state(
                {"configurable": {"thread_id": str(task.thread_id)}}
            )
            assert state.values == {"text": task.input.text}
            assert state.next == ()


async def test_controlled_adapter_failure_persists_failed_task(app, client, settings):
    adapter = Mock(spec=WorkflowAdapter)
    adapter.execute.side_effect = RuntimeError("sensitive node detail")
    runtime = RuntimeService(SQLiteTaskRepository(settings.task_database_path), adapter)
    app.dependency_overrides[get_runtime] = lambda: runtime

    response = await client.post("/api/v1/tasks", json=request_payload("will fail"))

    assert response.status_code == 201
    task = Task.model_validate(response.json())
    assert task.status == TaskStatus.FAILED
    assert task.result is None
    assert task.error.code == "WORKFLOW_EXECUTION_FAILED"
    assert task.error.message == "Workflow execution failed."
    assert "sensitive node detail" not in response.text
    assert runtime.get_task(task.task_id) == task
    adapter.execute.assert_called_once_with(
        task.task_type, task.input, task.thread_id, task_id=task.task_id
    )


async def test_real_unavailable_storage_maps_to_safe_503(
    app, client, settings, tmp_path
):
    repository = SQLiteTaskRepository(tmp_path / "missing" / "tasks.sqlite3")
    runtime = RuntimeService(repository, Mock(spec=WorkflowAdapter))
    app.dependency_overrides[get_runtime] = lambda: runtime

    created = await client.post("/api/v1/tasks", json=request_payload("unavailable"))
    queried = await client.get(f"/api/v1/tasks/{uuid4()}")

    for response in [created, queried]:
        assert response.status_code == 503
        assert response.json() == {"detail": "Task storage is unavailable"}
        assert "Traceback" not in response.text
    runtime._adapter.execute.assert_not_called()

    with sqlite3.connect(settings.task_database_path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()
    assert count == (0,)
