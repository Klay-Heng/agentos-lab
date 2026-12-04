"""Phase 2 task persistence: waiting approvals and tool results."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from agentos.models import (
    DemoToolInput,
    DemoToolResult,
    Task,
    TaskStatus,
)
from agentos.storage.tasks import SQLiteTaskRepository


def make_tool_task(**changes: object) -> Task:
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "task_id": uuid4(),
        "thread_id": uuid4(),
        "task_type": "demo_tool",
        "status": TaskStatus.RUNNING,
        "input": DemoToolInput(tool_name="mock_notify", text="hello"),
        "created_at": now,
        "updated_at": now,
    }
    values.update(changes)
    return Task.model_validate(values)


def test_waiting_approval_task_round_trips_and_survives_reopen(
    tmp_path: Path,
) -> None:
    database = tmp_path / "tasks.sqlite3"
    repository = SQLiteTaskRepository(database)
    repository.initialize()
    task = make_tool_task(status=TaskStatus.WAITING_APPROVAL)

    repository.create(task)

    reopened = SQLiteTaskRepository(database)
    reopened.initialize()
    loaded = reopened.get(task.task_id)
    assert loaded == task
    assert loaded is not None
    assert loaded.status == TaskStatus.WAITING_APPROVAL
    assert loaded.result is None
    assert loaded.error is None


def test_running_task_transitions_to_waiting_approval(
    tmp_path: Path,
) -> None:
    repository = SQLiteTaskRepository(tmp_path / "tasks.sqlite3")
    repository.initialize()
    task = make_tool_task()
    repository.create(task)

    waiting = repository.update_state(
        task.task_id,
        expected_status=TaskStatus.RUNNING,
        status=TaskStatus.WAITING_APPROVAL,
        updated_at=task.updated_at + timedelta(seconds=1),
    )

    assert waiting.status == TaskStatus.WAITING_APPROVAL
    assert waiting.result is None
    assert waiting.error is None
    assert waiting.input == task.input
    assert waiting.created_at == task.created_at
    assert repository.get(task.task_id) == waiting


def test_successful_tool_result_round_trips(tmp_path: Path) -> None:
    repository = SQLiteTaskRepository(tmp_path / "tasks.sqlite3")
    repository.initialize()
    task = make_tool_task()
    repository.create(task)
    result = DemoToolResult(
        tool_name="mock_notify",
        operation_id=uuid4(),
        executed=True,
        text="delivered",
    )

    succeeded = repository.update_state(
        task.task_id,
        expected_status=TaskStatus.RUNNING,
        status=TaskStatus.SUCCEEDED,
        updated_at=task.updated_at + timedelta(seconds=1),
        result=result,
    )

    assert succeeded.result == result
    assert repository.get(task.task_id) == succeeded
