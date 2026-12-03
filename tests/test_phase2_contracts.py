"""Exercise the phase 2 contract through the existing Runtime and real storage."""

import sqlite3
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.adapters.langgraph import LangGraphWorkflowAdapter
from agentos.contracts import (
    ApprovalConflictError,
    TaskResumeConflictError,
    TaskStorageError,
    ToolOperationConflictError,
    WorkflowAdapter,
    WorkflowConfigurationError,
)
from agentos.models import (
    CreateTaskRequest,
    DemoToolResult,
    Task,
    TaskStatus,
    WorkflowCompleted,
    WorkflowInterrupted,
)
from agentos.runtime.service import RuntimeService
from agentos.storage.tasks import SQLiteTaskRepository


@pytest.fixture
def repository(tmp_path):
    repository = SQLiteTaskRepository(tmp_path / "tasks.sqlite3")
    repository.initialize()
    return repository


def tool_request():
    return CreateTaskRequest(
        task_type="demo_tool", input={"tool_name": "mock_notify", "text": "hello"}
    )


def row_count(tmp_path):
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        return connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


@pytest.mark.parametrize("task_type", ["demo_echo", "demo_tool"])
def test_missing_registration_fails_before_created(repository, tmp_path, task_type):
    with SqliteSaver.from_conn_string(tmp_path / "checkpoints.sqlite3") as saver:
        # A declared type need not be runnable until its graph has been connected.
        adapter = LangGraphWorkflowAdapter(saver, graphs={})
        request = (
            tool_request()
            if task_type == "demo_tool"
            else CreateTaskRequest(task_type="demo_echo", input={"text": "hello"})
        )
        with pytest.raises(WorkflowConfigurationError):
            RuntimeService(repository, adapter).create_and_run(request)
        assert row_count(tmp_path) == 0
        assert saver.get_tuple({"configurable": {"thread_id": str(uuid4())}}) is None


def test_preflight_runs_before_any_repository_write():
    repository = Mock()
    adapter = Mock(spec=WorkflowAdapter)
    adapter.validate_task_type.side_effect = WorkflowConfigurationError("unregistered")
    with pytest.raises(WorkflowConfigurationError):
        RuntimeService(repository, adapter).create_and_run(tool_request())
    repository.create.assert_not_called()
    repository.update_state.assert_not_called()
    adapter.execute.assert_not_called()


def test_typed_interruption_persists_waiting_not_failure(repository, tmp_path):
    adapter = Mock(spec=WorkflowAdapter)
    adapter.execute.return_value = WorkflowInterrupted(
        approval_id=uuid4(), operation_id=uuid4()
    )
    task = RuntimeService(repository, adapter).create_and_run(tool_request())
    assert task.status == TaskStatus.WAITING_APPROVAL
    assert task.result is None and task.error is None
    assert SQLiteTaskRepository(tmp_path / "tasks.sqlite3").get(task.task_id) == task
    adapter.validate_task_type.assert_called_once_with("demo_tool")
    adapter.execute.assert_called_once_with(
        "demo_tool", task.input, task.thread_id, task_id=task.task_id
    )


def test_typed_tool_completion_roundtrips_without_changing_db_schema(
    repository, tmp_path
):
    adapter = Mock(spec=WorkflowAdapter)
    adapter.execute.return_value = WorkflowCompleted(
        result=DemoToolResult(
            tool_name="mock_notify",
            operation_id=uuid4(),
            executed=False,
            text="Skipped",
            reason="Rejected by owner",
        )
    )
    task = RuntimeService(repository, adapter).create_and_run(tool_request())
    assert task.status == TaskStatus.SUCCEEDED
    assert task.result.executed is False
    assert SQLiteTaskRepository(tmp_path / "tasks.sqlite3").get(task.task_id) == task


@pytest.mark.parametrize(
    "error_type",
    [
        WorkflowConfigurationError,
        ApprovalConflictError,
        ToolOperationConflictError,
        TaskResumeConflictError,
        TaskStorageError,
    ],
)
def test_business_config_and_storage_failures_are_not_node_failures(
    repository, tmp_path, error_type
):
    adapter = Mock(spec=WorkflowAdapter)
    failure = error_type("safe boundary")
    adapter.execute.side_effect = failure
    with pytest.raises(error_type) as caught:
        RuntimeService(repository, adapter).create_and_run(tool_request())
    assert caught.value is failure
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        assert connection.execute(
            "SELECT status, error_json FROM tasks"
        ).fetchall() == [("RUNNING", None)]


def test_stage_one_snapshot_is_still_readable_after_initialize(repository, tmp_path):
    now = datetime.now(UTC)
    task_id, thread_id = uuid4(), uuid4()
    # Insert the original phase 1 representation without any phase 2 fields.
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        connection.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(task_id),
                str(thread_id),
                "demo_echo",
                "SUCCEEDED",
                '{"text":"old input"}',
                '{"text":"old result"}',
                None,
                now.isoformat(),
                now.isoformat(),
            ),
        )
    repository.initialize()
    task = repository.get(task_id)
    assert isinstance(task, Task)
    assert task.thread_id == thread_id
    assert task.result.model_dump() == {"text": "old result"}


@pytest.mark.parametrize(
    "outcome",
    [
        {"text": "legacy unwrapped result"},
        WorkflowCompleted(result={"text": "wrong workflow result"}),
        WorkflowCompleted(
            result=DemoToolResult(
                tool_name="mock_echo",
                operation_id=uuid4(),
                executed=True,
                text="wrong tool",
            )
        ),
    ],
)
def test_invalid_or_mismatched_adapter_result_is_safe_failed_task(repository, outcome):
    adapter = Mock(spec=WorkflowAdapter)
    adapter.execute.return_value = outcome
    task = RuntimeService(repository, adapter).create_and_run(tool_request())
    assert task.status == TaskStatus.FAILED
    assert task.result is None
    assert task.error.message == "Workflow execution failed."
    assert repository.get(task.task_id) == task
