"""Behavior of the phase 2 SQLite Approval repository."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from agentos.contracts import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    TaskStorageError,
)
from agentos.models import (
    Approval,
    ApprovalDecisionRequest,
    ApprovalStatus,
    DemoToolInput,
    Task,
    TaskStatus,
)
from agentos.storage.approvals import SQLiteApprovalRepository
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
) -> SQLiteApprovalRepository:
    repo = SQLiteApprovalRepository(database_path)
    repo.initialize()
    return repo


def make_task(task_repository: SQLiteTaskRepository, **changes: object) -> Task:
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "task_id": uuid4(),
        "thread_id": uuid4(),
        "task_type": "demo_tool",
        "status": TaskStatus.WAITING_APPROVAL,
        "input": DemoToolInput(tool_name="mock_notify", text="hello"),
        "created_at": now,
        "updated_at": now,
    }
    values.update(changes)
    task = Task.model_validate(values)
    return task_repository.create(task)


def make_approval(**changes: object) -> Approval:
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "approval_id": uuid4(),
        "task_id": uuid4(),
        "thread_id": uuid4(),
        "operation_id": uuid4(),
        "call_key": "demo_tool_call",
        "tool_name": "mock_notify",
        "request_digest": DIGEST,
        "status": ApprovalStatus.PENDING,
        "created_at": now,
        "updated_at": now,
    }
    values.update(changes)
    return Approval.model_validate(values)


def bound_approval(task: Task, **changes: object) -> Approval:
    return make_approval(task_id=task.task_id, thread_id=task.thread_id, **changes)


def approval_for_ids(task_id: UUID, thread_id: UUID, **changes: object) -> Approval:
    return make_approval(task_id=task_id, thread_id=thread_id, **changes)


def approval_count(database_path: Path) -> int:
    with sqlite3.connect(database_path) as connection:
        return connection.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]


def test_initialize_creates_approvals_table_alongside_tasks(
    database_path: Path, task_repository: SQLiteTaskRepository
) -> None:
    repo = SQLiteApprovalRepository(database_path)

    repo.initialize()
    repo.initialize()

    with sqlite3.connect(database_path) as connection:
        tables = {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"tasks", "approvals"} <= tables


def test_initialize_keeps_existing_phase_one_tasks(
    database_path: Path, task_repository: SQLiteTaskRepository
) -> None:
    task = make_task(task_repository)

    SQLiteApprovalRepository(database_path).initialize()

    assert task_repository.get(task.task_id) == task


def test_get_unknown_approval_returns_none(
    repository: SQLiteApprovalRepository,
) -> None:
    assert repository.get(uuid4()) is None


def test_create_or_get_inserts_pending_and_round_trips(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)

    created = repository.create_or_get(approval)

    assert created == approval
    assert repository.get(approval.approval_id) == approval
    assert approval_count(database_path) == 1


def test_snapshot_survives_reopen(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)

    reopened = SQLiteApprovalRepository(database_path)
    reopened.initialize()

    assert reopened.get(approval.approval_id) == approval


def test_snapshot_preserves_binding_and_utc_times(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    local = datetime.now(UTC).astimezone(timezone(timedelta(hours=8)))
    approval = bound_approval(task, created_at=local, updated_at=local)

    repository.create_or_get(approval)
    loaded = repository.get(approval.approval_id)

    assert loaded is not None
    assert loaded.created_at.tzinfo == UTC
    assert loaded.task_id == task.task_id
    assert loaded.thread_id == task.thread_id
    assert loaded.operation_id == approval.operation_id
    assert loaded.call_key == approval.call_key
    assert loaded.tool_name == approval.tool_name
    assert loaded.request_digest == approval.request_digest


def test_create_or_get_returns_existing_pending_for_same_binding(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    first = repository.create_or_get(approval)

    second = repository.create_or_get(approval)

    assert second == first
    assert approval_count(database_path) == 1


def test_create_or_get_returns_decided_existing_without_resetting(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)
    decided = repository.decide(
        approval.approval_id,
        decision=ApprovalDecisionRequest(decision="APPROVED", decision_by="alice"),
        decided_at=approval.updated_at + timedelta(seconds=1),
    )

    again = repository.create_or_get(approval)

    assert again == decided
    assert again.status == ApprovalStatus.APPROVED
    assert approval_count(database_path) == 1


def test_create_or_get_rejects_non_pending_insert(
    repository: SQLiteApprovalRepository,
) -> None:
    now = datetime.now(UTC)
    approval = make_approval(
        status=ApprovalStatus.APPROVED,
        decision_by="alice",
        decided_at=now,
        created_at=now,
        updated_at=now,
    )

    with pytest.raises(ApprovalConflictError):
        repository.create_or_get(approval)

    assert repository.get(approval.approval_id) is None


def test_create_or_get_requires_persisted_task(
    repository: SQLiteApprovalRepository,
) -> None:
    approval = make_approval()

    with pytest.raises(ApprovalConflictError):
        repository.create_or_get(approval)

    assert repository.get(approval.approval_id) is None


def test_create_or_get_rejects_thread_not_matching_task(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    approval = approval_for_ids(task.task_id, uuid4())

    with pytest.raises(ApprovalConflictError):
        repository.create_or_get(approval)

    assert repository.get(approval.approval_id) is None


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
def test_create_or_get_conflicts_on_changed_binding_for_same_approval(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
    changes: dict[str, object],
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)

    with pytest.raises(ApprovalConflictError):
        repository.create_or_get(
            Approval.model_validate({**approval.model_dump(), **changes})
        )

    assert repository.get(approval.approval_id) == approval
    assert approval_count(database_path) == 1


def test_create_or_get_conflicts_on_reused_operation_id(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
    database_path: Path,
) -> None:
    task = make_task(task_repository)
    first = bound_approval(task)
    repository.create_or_get(first)
    second = bound_approval(task, operation_id=first.operation_id)

    with pytest.raises(ApprovalConflictError):
        repository.create_or_get(second)

    assert repository.get(second.approval_id) is None
    assert approval_count(database_path) == 1


def test_create_or_get_conflicts_when_approval_and_operation_identify_different_rows(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    first = bound_approval(task)
    second = bound_approval(task)
    repository.create_or_get(first)
    repository.create_or_get(second)

    # Reuse the first approval ID but point at the second operation ID.
    with pytest.raises(ApprovalConflictError):
        repository.create_or_get(
            Approval.model_validate(
                {
                    **first.model_dump(),
                    "operation_id": second.operation_id,
                }
            )
        )


def test_list_filters_and_orders_by_created_at_then_id(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    first_task = make_task(task_repository)
    second_task = make_task(task_repository)
    start = datetime.now(UTC)
    pending_a = bound_approval(first_task, created_at=start, updated_at=start)
    rejected_b = bound_approval(
        first_task,
        created_at=start + timedelta(seconds=1),
        updated_at=start + timedelta(seconds=1),
    )
    pending_c = bound_approval(
        second_task,
        created_at=start + timedelta(seconds=2),
        updated_at=start + timedelta(seconds=2),
    )
    for approval in (pending_a, rejected_b, pending_c):
        repository.create_or_get(approval)
    repository.decide(
        rejected_b.approval_id,
        decision=ApprovalDecisionRequest(
            decision="REJECTED", decision_by="alice", reason="not allowed"
        ),
        decided_at=start + timedelta(seconds=3),
    )

    assert repository.list() == [
        pending_a,
        repository.get(rejected_b.approval_id),
        pending_c,
    ]
    assert repository.list(task_id=first_task.task_id) == [
        pending_a,
        repository.get(rejected_b.approval_id),
    ]
    assert repository.list(status=ApprovalStatus.PENDING) == [
        pending_a,
        pending_c,
    ]
    assert repository.list(
        task_id=first_task.task_id, status=ApprovalStatus.PENDING
    ) == [pending_a]


def test_decide_approval_persists_decision_metadata(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)
    decided_at = approval.updated_at + timedelta(seconds=1)

    decided = repository.decide(
        approval.approval_id,
        decision=ApprovalDecisionRequest(decision="APPROVED", decision_by="alice"),
        decided_at=decided_at,
    )

    assert decided.status == ApprovalStatus.APPROVED
    assert decided.decision_by == "alice"
    assert decided.reason is None
    assert decided.decided_at == decided_at
    assert decided.updated_at == decided_at
    assert repository.get(approval.approval_id) == decided


def test_decide_rejection_persists_reason(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)

    decided = repository.decide(
        approval.approval_id,
        decision=ApprovalDecisionRequest(
            decision="REJECTED", decision_by="alice", reason="not allowed"
        ),
        decided_at=approval.updated_at + timedelta(seconds=1),
    )

    assert decided.status == ApprovalStatus.REJECTED
    assert decided.reason == "not allowed"


def test_decide_is_idempotent_and_preserves_first_decision(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)
    first = repository.decide(
        approval.approval_id,
        decision=ApprovalDecisionRequest(decision="APPROVED", decision_by="alice"),
        decided_at=approval.updated_at + timedelta(seconds=1),
    )

    second = repository.decide(
        approval.approval_id,
        decision=ApprovalDecisionRequest(
            decision="APPROVED", decision_by="bob", reason="late note"
        ),
        decided_at=approval.updated_at + timedelta(seconds=5),
    )

    assert second == first
    assert second.decision_by == "alice"
    assert second.reason is None
    assert second.decided_at == first.decided_at
    assert repository.get(approval.approval_id) == first


def test_decide_opposite_decision_conflicts_without_overwrite(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)
    first = repository.decide(
        approval.approval_id,
        decision=ApprovalDecisionRequest(decision="APPROVED", decision_by="alice"),
        decided_at=approval.updated_at + timedelta(seconds=1),
    )

    with pytest.raises(ApprovalConflictError):
        repository.decide(
            approval.approval_id,
            decision=ApprovalDecisionRequest(
                decision="REJECTED", decision_by="bob", reason="changed mind"
            ),
            decided_at=approval.updated_at + timedelta(seconds=2),
        )

    assert repository.get(approval.approval_id) == first


def test_decide_missing_approval_raises_not_found(
    repository: SQLiteApprovalRepository,
) -> None:
    missing = uuid4()

    with pytest.raises(ApprovalNotFoundError) as caught:
        repository.decide(
            missing,
            decision=ApprovalDecisionRequest(decision="APPROVED", decision_by="alice"),
            decided_at=datetime.now(UTC),
        )

    assert caught.value.approval_id == missing


def test_decide_is_atomic_for_concurrent_identical_decisions(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)
    barrier = threading.Barrier(4)

    def decide(actor: str) -> Approval:
        barrier.wait(timeout=10)
        return repository.decide(
            approval.approval_id,
            decision=ApprovalDecisionRequest(decision="APPROVED", decision_by=actor),
            decided_at=approval.updated_at + timedelta(seconds=1),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [
            future.result(timeout=10)
            for future in [pool.submit(decide, f"actor-{index}") for index in range(4)]
        ]

    assert len({result.decision_by for result in results}) == 1
    assert all(result.status == ApprovalStatus.APPROVED for result in results)
    assert repository.get(approval.approval_id) == results[0]


def test_decide_is_atomic_for_concurrent_opposite_decisions(
    repository: SQLiteApprovalRepository,
    task_repository: SQLiteTaskRepository,
) -> None:
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)
    barrier = threading.Barrier(2)

    def decide(request: ApprovalDecisionRequest) -> object:
        barrier.wait(timeout=10)
        try:
            return repository.decide(
                approval.approval_id,
                decision=request,
                decided_at=approval.updated_at + timedelta(seconds=1),
            )
        except ApprovalConflictError as exc:
            return exc

    approve = ApprovalDecisionRequest(decision="APPROVED", decision_by="alice")
    reject = ApprovalDecisionRequest(
        decision="REJECTED", decision_by="bob", reason="denied"
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [
            future.result(timeout=10)
            for future in (pool.submit(decide, approve), pool.submit(decide, reject))
        ]

    winners = [item for item in outcomes if isinstance(item, Approval)]
    conflicts = [item for item in outcomes if isinstance(item, ApprovalConflictError)]
    assert len(winners) == 1
    assert len(conflicts) == 1
    assert repository.get(approval.approval_id) == winners[0]


def test_uninitialized_database_raises_storage_error(tmp_path: Path) -> None:
    repo = SQLiteApprovalRepository(tmp_path / "missing" / "agentos.sqlite3")

    with pytest.raises(TaskStorageError):
        repo.get(uuid4())
    with pytest.raises(TaskStorageError):
        repo.create_or_get(make_approval())
    with pytest.raises(TaskStorageError):
        repo.list()
    with pytest.raises(TaskStorageError):
        repo.decide(
            uuid4(),
            decision=ApprovalDecisionRequest(decision="APPROVED", decision_by="alice"),
            decided_at=datetime.now(UTC),
        )


def test_corrupt_stored_row_raises_storage_error(
    repository: SQLiteApprovalRepository, database_path: Path
) -> None:
    approval_id = uuid4()
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(approval_id),
                str(uuid4()),
                str(uuid4()),
                str(uuid4()),
                "demo_tool_call",
                "mock_notify",
                DIGEST,
                "PENDING",
                None,
                None,
                None,
                "not-a-time",
                "not-a-time",
            ),
        )

    with pytest.raises(TaskStorageError):
        repository.get(approval_id)


@pytest.mark.parametrize("after_commit", [False, True])
def test_create_commit_failure_can_be_reconciled_without_duplicate(
    repository, task_repository, database_path, fail_sqlite_commit, after_commit
):
    task = make_task(task_repository)
    approval = bound_approval(task)
    failure = fail_sqlite_commit(repository, database_path, after_commit=after_commit)

    with pytest.raises(TaskStorageError) as caught:
        repository.create_or_get(approval)
    assert caught.value.__cause__ is failure

    reopened = SQLiteApprovalRepository(database_path)
    assert reopened.get(approval.approval_id) == (approval if after_commit else None)
    assert reopened.create_or_get(approval) == approval
    assert reopened.list(task_id=task.task_id) == [approval]


@pytest.mark.parametrize("after_commit", [False, True])
def test_decision_commit_failure_preserves_durable_state_and_first_decision(
    repository, task_repository, database_path, fail_sqlite_commit, after_commit
):
    task = make_task(task_repository)
    approval = bound_approval(task)
    repository.create_or_get(approval)
    request = ApprovalDecisionRequest(decision="APPROVED", decision_by="first")
    decided_at = approval.updated_at + timedelta(seconds=1)
    failure = fail_sqlite_commit(repository, database_path, after_commit=after_commit)

    with pytest.raises(TaskStorageError) as caught:
        repository.decide(approval.approval_id, decision=request, decided_at=decided_at)
    assert caught.value.__cause__ is failure

    reopened = SQLiteApprovalRepository(database_path)
    saved = reopened.get(approval.approval_id)
    if after_commit:
        assert saved.status == ApprovalStatus.APPROVED
        assert saved.decision_by == "first"
        assert saved.decided_at == decided_at
        assert (
            reopened.decide(
                approval.approval_id,
                decision=ApprovalDecisionRequest(
                    decision="APPROVED", decision_by="retry"
                ),
                decided_at=decided_at + timedelta(seconds=1),
            )
            == saved
        )
        with pytest.raises(ApprovalConflictError):
            reopened.decide(
                approval.approval_id,
                decision=ApprovalDecisionRequest(
                    decision="REJECTED", decision_by="other", reason="opposite"
                ),
                decided_at=decided_at + timedelta(seconds=1),
            )
        assert reopened.get(approval.approval_id) == saved
    else:
        assert saved == approval
        decided = reopened.decide(
            approval.approval_id, decision=request, decided_at=decided_at
        )
        assert decided.status == ApprovalStatus.APPROVED
