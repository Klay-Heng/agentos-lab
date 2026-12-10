"""Regression checks for core contract, recovery and database boundaries."""

import sqlite3
import tomllib
from contextlib import closing
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agentos import __version__
from agentos.contracts import TaskStorageError, WorkflowAdapter
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import (
    CreateTaskRequest,
    Task,
    TaskError,
    TaskInput,
    TaskResult,
    TaskStatus,
    WorkflowCompleted,
)
from agentos.runtime.service import RuntimeService
from agentos.storage import SQLiteTaskRepository


def settings_for(tmp_path):
    return Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )


def new_task(**updates):
    now = datetime.now(UTC)
    return Task(
        task_id=uuid4(),
        thread_id=uuid4(),
        task_type="demo_echo",
        status="CREATED",
        input={"text": "hello"},
        created_at=now,
        updated_at=now,
    ).model_copy(update=updates)


@pytest.mark.parametrize("outer", ["validated", "constructed", "dict"])
def test_invalid_nested_adapter_model_becomes_readable_safe_failure(tmp_path, outer):
    repository = SQLiteTaskRepository(tmp_path / "business.sqlite3")
    repository.initialize()
    adapter = Mock(spec=WorkflowAdapter)
    invalid = TaskResult.model_construct(text="")
    adapter.execute.return_value = {
        "validated": WorkflowCompleted(result=invalid),
        "constructed": WorkflowCompleted.model_construct(
            status="COMPLETED", result=invalid
        ),
        "dict": {"status": "COMPLETED", "result": invalid},
    }[outer]
    task = RuntimeService(repository, adapter).create_and_run(
        CreateTaskRequest(task_type="demo_echo", input={"text": "hello"})
    )
    assert task.status is TaskStatus.FAILED
    assert task.result is None
    assert task.error.message == "Workflow execution failed."
    assert repository.get(task.task_id) == task
    with closing(sqlite3.connect(tmp_path / "business.sqlite3")) as connection:
        assert connection.execute(
            "SELECT event_type FROM audit_events ORDER BY seq"
        ).fetchall() == [("task_created",), ("task_started",), ("task_failed",)]


@pytest.mark.parametrize("field", ["result", "error"])
def test_repository_rejects_invalid_nested_update_without_committing(tmp_path, field):
    repository = SQLiteTaskRepository(tmp_path / "business.sqlite3")
    repository.initialize()
    task = repository.create(new_task(status=TaskStatus.RUNNING))
    value = (
        TaskResult.model_construct(text="")
        if field == "result"
        else TaskError.model_construct(code="WORKFLOW_EXECUTION_FAILED", message="")
    )
    with pytest.raises(ValidationError):
        repository.update_state(
            task.task_id,
            expected_status=TaskStatus.RUNNING,
            status=TaskStatus.SUCCEEDED if field == "result" else TaskStatus.FAILED,
            updated_at=datetime.now(UTC),
            **{field: value},
        )
    assert repository.get(task.task_id) == task
    with closing(sqlite3.connect(tmp_path / "business.sqlite3")) as connection:
        assert connection.execute("SELECT COUNT(*) FROM audit_events").fetchone() == (
            0,
        )


def test_repository_rejects_invalid_import_before_inserting(tmp_path):
    repository = SQLiteTaskRepository(tmp_path / "business.sqlite3")
    repository.initialize()
    task = new_task(
        status=TaskStatus.SUCCEEDED, result=TaskResult.model_construct(text="")
    )
    with pytest.raises(ValidationError):
        repository.create(task)
    assert repository.get(task.task_id) is None


def test_repository_returns_the_canonical_snapshot_it_inserted(tmp_path):
    repository = SQLiteTaskRepository(tmp_path / "business.sqlite3")
    repository.initialize()
    task = repository.create(new_task(input=TaskInput.model_construct(text=" hello ")))
    assert task.input.text == "hello"
    assert repository.get(task.task_id) == task


def test_settings_reject_hard_links_to_one_database(tmp_path):
    first = tmp_path / "business.sqlite3"
    second = tmp_path / "checkpoints.sqlite3"
    first.touch()
    second.hardlink_to(first)
    with pytest.raises(ValidationError, match="must use separate files"):
        settings_for(tmp_path)


def test_startup_rechecks_aliases_before_acquiring_resources(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.task_database_path.touch()
    settings.checkpoint_database_path.hardlink_to(settings.task_database_path)
    initialize = Mock()
    monkeypatch.setattr(SQLiteTaskRepository, "initialize", initialize)
    app = create_app(settings)
    with pytest.raises(TaskStorageError, match="Could not initialize runtime"):
        with TestClient(app):
            pytest.fail("aliased databases must not start")
    initialize.assert_not_called()
    assert not hasattr(app.state, "runtime")
    assert settings.task_database_path.read_bytes() == b""


def test_package_and_openapi_share_installed_project_version(tmp_path):
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    app = create_app(settings_for(tmp_path))
    assert app.openapi()["info"]["version"] == __version__
    assert __version__ == version("agentos-lab") == project["project"]["version"]


@pytest.mark.parametrize("task_type", ["demo_tool", "paper_briefing"])
def test_missing_resume_graph_is_safe_503_and_can_resume_when_restored(
    tmp_path, task_type
):
    app = create_app(settings_for(tmp_path))
    with TestClient(app) as client:
        task, approval = waiting_and_decided(client, task_type)
        adapter = app.state.runtime._adapter
        graph = adapter._graphs.pop(task_type)
        response = client.post(
            f"/api/v1/tasks/{task['task_id']}/resume",
            json={"approval_id": approval["approval_id"]},
        )
        assert response.status_code == 503
        assert response.json() == {"detail": "Workflow is unavailable"}
        assert client.get(f"/api/v1/tasks/{task['task_id']}").json() == task
        assert app.state.mail_executor.calls == app.state.tool_executor.calls == ()
        adapter._graphs[task_type] = graph
        finished = client.post(
            f"/api/v1/tasks/{task['task_id']}/resume",
            json={"approval_id": approval["approval_id"]},
        ).json()
        assert finished["status"] == "SUCCEEDED"
        assert finished["thread_id"] == task["thread_id"]
        assert len(app.state.mail_executor.calls + app.state.tool_executor.calls) == 1


def waiting_and_decided(client, task_type):
    payload = (
        {"tool_name": "mock_notify", "text": "hello"}
        if task_type == "demo_tool"
        else {"recipient": "owner@example.org"}
    )
    response = client.post(
        "/api/v1/tasks", json={"task_type": task_type, "input": payload}
    )
    assert response.status_code == 201
    task = response.json()
    assert task["status"] == "WAITING_APPROVAL"
    approval = client.get(
        "/api/v1/approvals", params={"task_id": task["task_id"]}
    ).json()[0]
    assert (
        client.post(
            f"/api/v1/approvals/{approval['approval_id']}/decision",
            json={"decision": "APPROVED", "decision_by": "simulated-reviewer"},
        ).status_code
        == 200
    )
    return task, approval


@pytest.mark.parametrize("task_type", ["demo_tool", "paper_briefing"])
@pytest.mark.parametrize("column", ["checkpoint", "metadata"])
def test_corrupt_checkpoint_read_returns_safe_503_without_claim_or_effect(
    tmp_path, task_type, column
):
    settings = settings_for(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        task, approval = waiting_and_decided(client, task_type)
        event_url = f"/api/v1/tasks/{task['task_id']}/events"
        before = client.get(event_url).json()
        summaries = app.state.summary_processor.calls
        with closing(sqlite3.connect(settings.checkpoint_database_path)) as connection:
            # Test-only corruption of the actual persisted representation, rather
            # than substituting a graph exception that might hide a decode error.
            connection.execute(
                f"UPDATE checkpoints SET {column} = ? "
                "WHERE thread_id = ? AND checkpoint_id = "
                "(SELECT MAX(checkpoint_id) FROM checkpoints WHERE thread_id = ?)",
                (
                    b"\xc1" if column == "checkpoint" else b"{",
                    task["thread_id"],
                    task["thread_id"],
                ),
            )
            connection.commit()
        response = client.post(
            f"/api/v1/tasks/{task['task_id']}/resume",
            json={"approval_id": approval["approval_id"]},
        )
        assert response.status_code == 503
        assert response.json() == {"detail": "Task storage is unavailable"}
        assert client.get(f"/api/v1/tasks/{task['task_id']}").json() == task
        assert client.get(event_url).json() == before
        operation = app.state.runtime._operations.get(UUID(approval["operation_id"]))
        assert operation.status == "PENDING"
        assert app.state.mail_executor.calls == app.state.tool_executor.calls == ()
        assert app.state.summary_processor.calls == summaries
        if task_type == "paper_briefing":
            assert (
                client.get(
                    f"/api/v1/approvals/{approval['approval_id']}/preview"
                ).status_code
                == 200
            )


@pytest.mark.parametrize("task_type", ["demo_tool", "paper_briefing"])
def test_checkpoint_read_failure_after_claim_preserves_uncertain_running(
    tmp_path, monkeypatch, task_type
):
    app = create_app(settings_for(tmp_path))
    with TestClient(app) as client:
        task, approval = waiting_and_decided(client, task_type)
        graph = app.state.runtime._adapter._graphs[task_type]
        original = graph.get_state
        reads = 0

        def read(*args, **kwargs):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise ValueError("private checkpoint reconstruction detail")
            return original(*args, **kwargs)

        monkeypatch.setattr(graph, "get_state", read)
        response = client.post(
            f"/api/v1/tasks/{task['task_id']}/resume",
            json={"approval_id": approval["approval_id"]},
        )
        assert response.status_code == 503
        assert response.json() == {"detail": "Task storage is unavailable"}
        saved = client.get(f"/api/v1/tasks/{task['task_id']}").json()
        assert saved["status"] == "RUNNING" and saved["error"] is None
        events = client.get(f"/api/v1/tasks/{task['task_id']}/events").json()["items"]
        assert events[-1]["event_type"] == "workflow_resumed"
        assert all(event["event_type"] != "task_failed" for event in events)
        assert app.state.mail_executor.calls == app.state.tool_executor.calls == ()
        assert (
            client.post(
                f"/api/v1/tasks/{task['task_id']}/resume",
                json={"approval_id": approval["approval_id"]},
            ).status_code
            == 409
        )
