"""Behavior of the phase 2 SQLite ToolOperation repository."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agentos.contracts import (
    TaskStorageError,
    ToolOperationConflictError,
    ToolOperationNotFoundError,
)
from agentos.models import (
    DemoToolInput,
    Task,
    TaskResult,
    TaskStatus,
    ToolOperation,
    ToolOperationError,
    ToolOperationStatus,
)
from agentos.storage.operations import SQLiteToolOperationRepository
from agentos.storage.tasks import SQLiteTaskRepository

DIGEST = "a" * 64


@pytest.fixture
def database_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "agentos.sqlite3"


@pytest.fixture
def task_repository(database_path: Path) -> SQLiteTaskRepository:
    repository = SQLiteTaskRepository(database_path)
    repository.initialize()
    return repository


@pytest.fixture
def repository(
    database_path: Path, task_repository: SQLiteTaskRepository
) -> SQLiteToolOperationRepository:
    repo = SQLiteToolOperationRepository(database_path)
    repo.initialize()
    return repo


def make_task(task_repository: SQLiteTaskRepository, **changes: object) -> Task:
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
    task = Task.model_validate(values)
    return task_repository.create(task)


def make_operation(**changes: object) -> ToolOperation:
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "operation_id": uuid4(),
        "task_id": uuid4(),
        "thread_id": uuid4(),
        "call_key": "demo_tool_call",
        "tool_name": "mock_notify",
        "request_digest": DIGEST,
        "status": ToolOperationStatus.PENDING,
        "created_at": now,
        "updated_at": now,
    }
    values.update(changes)
    return ToolOperation.model_validate(values)


def bound_operation(task: Task, **changes: object) -> ToolOperation:
    return make_operation(task_id=task.task_id, thread_id=task.thread_id, **changes)


def operation_count(database_path: Path) -> int:
    with sqlite3.connect(database_path) as connection:
        return connection.execute("SELECT COUNT(*) FROM tool_operations").fetchone()[0]


def claimed_operation(
    repository: SQLiteToolOperationRepository, operation: ToolOperation
) -> ToolOperation:
    repository.create_or_get(operation)
    return repository.claim(
        operation.operation_id,
        started_at=operation.updated_at + timedelta(seconds=1),
    )


def test_initialize_creates_tool_operations_table_alongside_tasks(
    database_path: Path, task_repository: SQLiteTaskRepository
) -> None:
    repo = SQLiteToolOperationRepository(database_path)

    repo.initialize()
    repo.initialize()

    with sqlite3.connect(database_path) as connection:
        tables = {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"tasks", "tool_operations"} <= tables


def test_get_unknown_operation_returns_none(
    repository: SQLiteToolOperationRepository,
) -> None:
    assert repository.get(uuid4()) is None


def test_create_or_get_inserts_pending_and_round_trips(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)

    created = repository.create_or_get(operation)

    assert created == operation
    assert repository.get(operation.operation_id) == operation
    assert operation_count(database_path) == 1


def test_snapshot_survives_reopen(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    repository.create_or_get(operation)

    reopened = SQLiteToolOperationRepository(database_path)
    reopened.initialize()

    assert reopened.get(operation.operation_id) == operation


def test_create_or_get_returns_existing_pending_for_same_binding(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    first = repository.create_or_get(operation)

    second = repository.create_or_get(operation)

    assert second == first
    assert operation_count(database_path) == 1


def test_create_or_get_never_resets_executing_state(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    executing = claimed_operation(repository, operation)

    again = repository.create_or_get(operation)

    assert again == executing
    assert again.status == ToolOperationStatus.EXECUTING
    assert operation_count(database_path) == 1


def test_create_or_get_rejects_non_pending_insert(
    repository: SQLiteToolOperationRepository,
) -> None:
    now = datetime.now(UTC)
    operation = make_operation(
        status=ToolOperationStatus.EXECUTING,
        started_at=now,
        created_at=now,
        updated_at=now,
    )

    with pytest.raises(ToolOperationConflictError):
        repository.create_or_get(operation)

    assert repository.get(operation.operation_id) is None


def test_create_or_get_requires_persisted_task(
    repository: SQLiteToolOperationRepository,
) -> None:
    operation = make_operation()

    with pytest.raises(ToolOperationConflictError):
        repository.create_or_get(operation)

    assert repository.get(operation.operation_id) is None


def test_create_or_get_rejects_thread_not_matching_task(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    operation = make_operation(task_id=task.task_id, thread_id=uuid4())

    with pytest.raises(ToolOperationConflictError):
        repository.create_or_get(operation)

    assert repository.get(operation.operation_id) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"operation_id": uuid4()},
        {"task_id": uuid4()},
        {"call_key": "another_call"},
        {"tool_name": "mock_echo"},
        {"request_digest": "b" * 64},
    ],
)
def test_create_or_get_conflicts_on_changed_binding_for_same_operation(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
    changes: dict[str, object],
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    repository.create_or_get(operation)

    with pytest.raises(ToolOperationConflictError):
        repository.create_or_get(
            ToolOperation.model_validate({**operation.model_dump(), **changes})
        )

    assert repository.get(operation.operation_id) == operation
    assert operation_count(database_path) == 1


def test_create_or_get_conflicts_on_reused_task_and_call_key(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    first = bound_operation(task)
    repository.create_or_get(first)
    second = bound_operation(task)

    with pytest.raises(ToolOperationConflictError):
        repository.create_or_get(second)

    assert repository.get(second.operation_id) is None
    assert operation_count(database_path) == 1


def test_claim_commits_executing_state_before_execution(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    repository.create_or_get(operation)
    started_at = operation.updated_at + timedelta(seconds=1)

    claimed = repository.claim(operation.operation_id, started_at=started_at)

    assert claimed.status == ToolOperationStatus.EXECUTING
    assert claimed.started_at == started_at
    assert claimed.updated_at == started_at
    assert claimed.result is None
    assert claimed.error is None
    assert claimed.finished_at is None
    assert repository.get(operation.operation_id) == claimed


def test_claim_missing_operation_raises_not_found(
    repository: SQLiteToolOperationRepository,
) -> None:
    missing = uuid4()

    with pytest.raises(ToolOperationNotFoundError):
        repository.claim(missing, started_at=datetime.now(UTC))


@pytest.mark.parametrize("state", ["EXECUTING", "SUCCEEDED", "FAILED"])
def test_claim_only_accepts_pending(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
    state: str,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    claimed = claimed_operation(repository, operation)
    if state == "SUCCEEDED":
        repository.finish(
            claimed.operation_id,
            status=ToolOperationStatus.SUCCEEDED,
            finished_at=claimed.updated_at + timedelta(seconds=1),
            result=TaskResult(text="done"),
        )
    elif state == "FAILED":
        repository.finish(
            claimed.operation_id,
            status=ToolOperationStatus.FAILED,
            finished_at=claimed.updated_at + timedelta(seconds=1),
            error=ToolOperationError(
                code="TOOL_EXECUTION_FAILED", message="Tool failed."
            ),
        )

    with pytest.raises(ToolOperationConflictError):
        repository.claim(
            operation.operation_id,
            started_at=operation.updated_at + timedelta(seconds=5),
        )


def test_claim_is_atomic_under_concurrent_requests(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    repository.create_or_get(operation)
    started_at = operation.updated_at + timedelta(seconds=1)
    barrier = threading.Barrier(4)

    def claim() -> object:
        barrier.wait(timeout=10)
        try:
            return repository.claim(operation.operation_id, started_at=started_at)
        except ToolOperationConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = [
            future.result(timeout=10)
            for future in [pool.submit(claim) for _ in range(4)]
        ]

    winners = [item for item in outcomes if isinstance(item, ToolOperation)]
    conflicts = [
        item for item in outcomes if isinstance(item, ToolOperationConflictError)
    ]
    assert len(winners) == 1
    assert len(conflicts) == 3
    assert repository.get(operation.operation_id) == winners[0]


def test_finish_success_persists_result(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    claimed = claimed_operation(repository, operation)
    finished_at = claimed.updated_at + timedelta(seconds=1)
    result = TaskResult(text="delivered")

    finished = repository.finish(
        operation.operation_id,
        status=ToolOperationStatus.SUCCEEDED,
        finished_at=finished_at,
        result=result,
    )

    assert finished.status == ToolOperationStatus.SUCCEEDED
    assert finished.result == result
    assert finished.error is None
    assert finished.finished_at == finished_at
    assert finished.updated_at == finished_at
    assert repository.get(operation.operation_id) == finished


def test_finish_failure_persists_safe_error(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    claimed = claimed_operation(repository, operation)
    error = ToolOperationError(code="TOOL_EXECUTION_FAILED", message="Tool failed.")

    finished = repository.finish(
        operation.operation_id,
        status=ToolOperationStatus.FAILED,
        finished_at=claimed.updated_at + timedelta(seconds=1),
        error=error,
    )

    assert finished.status == ToolOperationStatus.FAILED
    assert finished.error == error
    assert finished.result is None
    assert repository.get(operation.operation_id) == finished


@pytest.mark.parametrize("state", ["PENDING", "SUCCEEDED", "FAILED"])
def test_finish_only_accepts_executing(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
    state: str,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    repository.create_or_get(operation)
    if state != "PENDING":
        claimed = repository.claim(
            operation.operation_id,
            started_at=operation.updated_at + timedelta(seconds=1),
        )
        repository.finish(
            claimed.operation_id,
            status=ToolOperationStatus.SUCCEEDED
            if state == "SUCCEEDED"
            else ToolOperationStatus.FAILED,
            finished_at=claimed.updated_at + timedelta(seconds=1),
            result=TaskResult(text="done") if state == "SUCCEEDED" else None,
            error=None
            if state == "SUCCEEDED"
            else ToolOperationError(
                code="TOOL_EXECUTION_FAILED", message="Tool failed."
            ),
        )

    with pytest.raises(ToolOperationConflictError):
        repository.finish(
            operation.operation_id,
            status=ToolOperationStatus.SUCCEEDED,
            finished_at=operation.updated_at + timedelta(seconds=5),
            result=TaskResult(text="late"),
        )


def test_finish_missing_operation_raises_not_found(
    repository: SQLiteToolOperationRepository,
) -> None:
    missing = uuid4()

    with pytest.raises(ToolOperationNotFoundError):
        repository.finish(
            missing,
            status=ToolOperationStatus.SUCCEEDED,
            finished_at=datetime.now(UTC),
            result=TaskResult(text="done"),
        )


def test_finish_rejects_invalid_snapshot_and_keeps_executing(
    repository: SQLiteToolOperationRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    operation = bound_operation(task)
    claimed = claimed_operation(repository, operation)

    with pytest.raises(ValidationError):
        repository.finish(
            operation.operation_id,
            status=ToolOperationStatus.SUCCEEDED,
            finished_at=claimed.updated_at + timedelta(seconds=1),
        )

    assert repository.get(operation.operation_id) == claimed


def test_uninitialized_database_raises_storage_error(tmp_path: Path) -> None:
    repo = SQLiteToolOperationRepository(tmp_path / "missing" / "agentos.sqlite3")

    with pytest.raises(TaskStorageError):
        repo.get(uuid4())
    with pytest.raises(TaskStorageError):
        repo.create_or_get(make_operation())
    with pytest.raises(TaskStorageError):
        repo.claim(uuid4(), started_at=datetime.now(UTC))
    with pytest.raises(TaskStorageError):
        repo.finish(
            uuid4(),
            status=ToolOperationStatus.SUCCEEDED,
            finished_at=datetime.now(UTC),
            result=TaskResult(text="done"),
        )


def test_corrupt_stored_row_raises_storage_error(
    repository: SQLiteToolOperationRepository, database_path: Path
) -> None:
    operation_id = uuid4()
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "INSERT INTO tool_operations (operation_id, task_id, thread_id, call_key, "
            "tool_name, request_digest, status, result_json, error_json, started_at, "
            "finished_at, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(operation_id),
                str(uuid4()),
                str(uuid4()),
                "demo_tool_call",
                "mock_notify",
                DIGEST,
                "PENDING",
                None,
                None,
                None,
                None,
                "not-a-time",
                "not-a-time",
            ),
        )

    with pytest.raises(TaskStorageError):
        repository.get(operation_id)


@pytest.mark.parametrize("after_commit", [False, True])
def test_create_commit_failure_can_be_reconciled_without_resetting_state(
    repository, task_repository, database_path, fail_sqlite_commit, after_commit
):
    task = make_task(task_repository)
    operation = bound_operation(task)
    failure = fail_sqlite_commit(repository, database_path, after_commit=after_commit)

    with pytest.raises(TaskStorageError) as caught:
        repository.create_or_get(operation)
    assert caught.value.__cause__ is failure

    reopened = SQLiteToolOperationRepository(database_path)
    assert reopened.get(operation.operation_id) == (operation if after_commit else None)
    assert reopened.create_or_get(operation) == operation
    claimed = reopened.claim(
        operation.operation_id, started_at=operation.updated_at + timedelta(seconds=1)
    )
    assert reopened.create_or_get(operation) == claimed


@pytest.mark.parametrize("after_commit", [False, True])
def test_claim_commit_failure_does_not_return_execution_permission(
    repository, task_repository, database_path, fail_sqlite_commit, after_commit
):
    task = make_task(task_repository)
    operation = bound_operation(task)
    repository.create_or_get(operation)
    started_at = operation.updated_at + timedelta(seconds=1)
    failure = fail_sqlite_commit(repository, database_path, after_commit=after_commit)

    with pytest.raises(TaskStorageError) as caught:
        repository.claim(operation.operation_id, started_at=started_at)
    assert caught.value.__cause__ is failure

    reopened = SQLiteToolOperationRepository(database_path)
    saved = reopened.get(operation.operation_id)
    if after_commit:
        assert saved.status == ToolOperationStatus.EXECUTING
        assert saved.started_at == started_at
        with pytest.raises(ToolOperationConflictError):
            reopened.claim(operation.operation_id, started_at=started_at)
        assert reopened.create_or_get(operation) == saved
    else:
        assert saved == operation
        assert (
            reopened.claim(operation.operation_id, started_at=started_at).status
            == ToolOperationStatus.EXECUTING
        )


@pytest.mark.parametrize("after_commit", [False, True])
@pytest.mark.parametrize(
    "status", [ToolOperationStatus.SUCCEEDED, ToolOperationStatus.FAILED]
)
def test_finish_commit_failure_never_reopens_execution(
    repository, task_repository, database_path, fail_sqlite_commit, after_commit, status
):
    task = make_task(task_repository)
    operation = bound_operation(task)
    claimed = claimed_operation(repository, operation)
    finished_at = claimed.updated_at + timedelta(seconds=1)
    result = (
        TaskResult(text="delivered")
        if status == ToolOperationStatus.SUCCEEDED
        else None
    )
    error = (
        ToolOperationError(code="TOOL_EXECUTION_FAILED", message="Tool failed.")
        if status == ToolOperationStatus.FAILED
        else None
    )
    failure = fail_sqlite_commit(repository, database_path, after_commit=after_commit)

    with pytest.raises(TaskStorageError) as caught:
        repository.finish(
            operation.operation_id,
            status=status,
            finished_at=finished_at,
            result=result,
            error=error,
        )
    assert caught.value.__cause__ is failure

    reopened = SQLiteToolOperationRepository(database_path)
    saved = reopened.get(operation.operation_id)
    if after_commit:
        assert saved.status == status
        assert saved.result == result and saved.error == error
        assert saved.finished_at == finished_at
    else:
        assert saved == claimed
    # Reentry must reuse durable state; neither a failed save nor an uncertain
    # acknowledgement authorizes a second tool invocation.
    assert reopened.create_or_get(operation) == saved
    with pytest.raises(ToolOperationConflictError):
        reopened.claim(operation.operation_id, started_at=finished_at)
    assert reopened.get(operation.operation_id) == saved
