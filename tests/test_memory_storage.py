"""Real SQLite claims, ownership, compatibility, corruption and commit failures."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agentos.audit import make_audit_event
from agentos.contracts import MemoryConflictError, TaskStorageError
from agentos.models import (
    AuditDetails,
    AuditEventType,
    ItemProcessingError,
    PaperSummary,
    ProcessedItem,
    ProcessingStatus,
    Task,
    TaskResult,
)
from agentos.storage import SQLiteMemoryRepository, SQLiteTaskRepository


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "business.sqlite3"
    tasks = SQLiteTaskRepository(path)
    tasks.initialize()
    repository = SQLiteMemoryRepository(path)
    repository.initialize()
    return SimpleNamespace(path=path, tasks=tasks, repository=repository)


def candidate(env, *, key="10.1234/demo", **changes):
    now = datetime.now(UTC)
    task = env.tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="demo_memory",
            status="RUNNING",
            input={"items": [{"title": "Paper", "doi": key}]},
            created_at=now,
            updated_at=now,
        )
    )
    values = dict(
        item_key=f"doi:{key}",
        identity_kind="doi",
        normalized_identity=key,
        task_id=task.task_id,
        status="PROCESSING",
        created_at=now,
        updated_at=now,
    )
    values.update(changes)
    return ProcessedItem.model_validate(values)


def finish(env, record, **changes):
    values = dict(
        task_id=record.task_id,
        status=ProcessingStatus.PROCESSED,
        result=TaskResult(text="done"),
        updated_at=datetime.now(UTC),
    )
    values.update(changes)
    return env.repository.finish("papers", record.item_key, **values)


def test_initialize_is_repeatable_and_does_not_change_old_tasks(env):
    now = datetime.now(UTC)
    old = env.tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="demo_echo",
            status="SUCCEEDED",
            input={"text": "old"},
            result={"text": "old"},
            created_at=now,
            updated_at=now,
        )
    )
    env.repository.initialize()
    assert env.tasks.get(old.task_id) == old
    assert env.repository.get("papers", "unknown") is None


def test_claim_preserves_first_owner_and_never_reacquires_even_same_task(env):
    record = candidate(env)
    acquired = env.repository.claim(record)
    assert acquired.acquired and acquired.record == record
    assert not env.repository.claim(record).acquired
    other = candidate(env)
    reused = env.repository.claim(other)
    assert not reused.acquired and reused.record == record
    assert env.repository.get("papers", record.item_key) == record
    assert env.repository.list() == [record]


def test_cannot_claim_completed_snapshot_or_rebind_identity(env):
    record = candidate(env)
    env.repository.claim(record)
    wrong = ProcessedItem.model_validate(
        {**record.model_dump(), "normalized_identity": "10.1234/other"}
    )
    with pytest.raises(MemoryConflictError):
        env.repository.claim(wrong)
    saved = finish(env, record)
    with pytest.raises(MemoryConflictError):
        env.repository.claim(saved)
    assert env.repository.claim(record).record == saved


def test_new_claim_requires_persisted_owner(env):
    record = candidate(env, task_id=uuid4())
    with pytest.raises(MemoryConflictError):
        env.repository.claim(record)
    assert env.repository.list() == []


@pytest.mark.parametrize("status", ["PROCESSED", "FAILED"])
def test_finish_roundtrips_and_survives_reopen(env, status):
    record = candidate(env)
    env.repository.claim(record)
    local = datetime.now(UTC).astimezone(timezone(timedelta(hours=8)))
    changes = {"status": status, "updated_at": local}
    if status == "FAILED":
        changes.update(
            result=None,
            error=ItemProcessingError(
                code="ITEM_PROCESSING_FAILED", message="Safe failure."
            ),
        )
    saved = finish(env, record, **changes)
    reopened = SQLiteMemoryRepository(env.path)
    reopened.initialize()
    assert reopened.get("papers", record.item_key) == saved
    assert saved.task_id == record.task_id and saved.created_at == record.created_at
    assert saved.updated_at.tzinfo == UTC
    assert (saved.processed_at is not None) == (status == "PROCESSED")
    assert not reopened.claim(candidate(env)).acquired
    with pytest.raises(MemoryConflictError):
        finish(env, record)


def test_finish_requires_original_owner_and_existing_processing_row(env):
    record = candidate(env)
    with pytest.raises(MemoryConflictError):
        finish(env, record)
    env.repository.claim(record)
    with pytest.raises(MemoryConflictError):
        finish(env, record, task_id=uuid4())
    with pytest.raises(MemoryConflictError):
        finish(env, record, status=ProcessingStatus.PROCESSING)
    with pytest.raises(ValidationError):
        finish(env, record, result=None)
    assert env.repository.get("papers", record.item_key) == record


@pytest.mark.parametrize("limit", [0, 101, True, "1"])
def test_list_enforces_strict_bounded_limit(env, limit):
    with pytest.raises(ValidationError):
        env.repository.list(limit=limit)


def test_list_filters_are_intersected_and_order_is_stable(env):
    first, second = candidate(env, key="10.1234/a"), candidate(env, key="10.1234/b")
    for record in (first, second):
        env.repository.claim(record)
    completed = finish(env, first)
    assert env.repository.list(limit=1) == [completed]
    assert env.repository.list(status=ProcessingStatus.PROCESSING) == [second]
    assert env.repository.list(item_key=first.item_key) == [completed]
    assert (
        env.repository.list(item_key=first.item_key, status=ProcessingStatus.FAILED)
        == []
    )


def test_concurrent_claims_have_one_winner_with_independent_connections(env):
    records = [candidate(env) for _ in range(4)]
    barrier = threading.Barrier(4)

    def claim(record):
        barrier.wait(timeout=10)
        return SQLiteMemoryRepository(env.path).claim(record)

    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(claim, records))
    assert sum(claim.acquired for claim in claims) == 1
    assert all(claim.record == claims[0].record for claim in claims)


@pytest.mark.parametrize(
    "column,value",
    [
        ("status", "invalid"),
        ("created_at", "bad time"),
        ("result_json", "{"),
        ("identity_version", 2),
        ("normalized_identity", "wrong"),
    ],
)
def test_corrupt_records_are_storage_errors_for_every_read_path(env, column, value):
    record = candidate(env)
    env.repository.claim(record)
    with sqlite3.connect(env.path) as connection:
        connection.execute(f"UPDATE processed_items SET {column} = ?", (value,))
    for action in (
        lambda: env.repository.get("papers", record.item_key),
        lambda: env.repository.list(),
        lambda: env.repository.claim(record),
        lambda: finish(env, record),
    ):
        with pytest.raises(TaskStorageError):
            action()


def test_uninitialized_or_unavailable_database_wraps_sqlite_errors(tmp_path, env):
    record = candidate(env)
    repo = SQLiteMemoryRepository(tmp_path / "missing" / "db.sqlite3")
    for action in (
        lambda: repo.claim(record),
        lambda: repo.get("papers", record.item_key),
        lambda: repo.list(),
        lambda: repo.finish(
            "papers",
            record.item_key,
            task_id=record.task_id,
            status=ProcessingStatus.PROCESSED,
            updated_at=datetime.now(UTC),
            result=TaskResult(text="done"),
        ),
    ):
        with pytest.raises(TaskStorageError):
            action()


@pytest.mark.parametrize("phase", ["claim", "finish"])
def test_commit_failure_rolls_back_and_closes_connection(env, monkeypatch, phase):
    record = candidate(env)
    if phase == "finish":
        env.repository.claim(record)
    connections = []

    class CommitFailure(sqlite3.Connection):
        def commit(self):
            raise sqlite3.OperationalError("injected commit failure")

    def fail_open():
        connection = sqlite3.connect(
            env.path, isolation_level=None, factory=CommitFailure
        )
        connections.append(connection)
        return connection

    with monkeypatch.context() as patch:
        patch.setattr(env.repository, "_open", fail_open)
        with pytest.raises(TaskStorageError):
            env.repository.claim(record) if phase == "claim" else finish(env, record)
    assert env.repository.get("papers", record.item_key) == (
        None if phase == "claim" else record
    )
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_unique_constraint_is_enforced_by_database_itself(env):
    record = candidate(env)
    env.repository.claim(record)
    with sqlite3.connect(env.path) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO processed_items SELECT * FROM processed_items"
            )


def test_concurrent_finish_has_one_terminal_winner(env):
    record = candidate(env)
    env.repository.claim(record)
    barrier = threading.Barrier(2)

    def complete(status):
        repository = SQLiteMemoryRepository(env.path)
        barrier.wait(timeout=10)
        try:
            return repository.finish(
                "papers",
                record.item_key,
                task_id=record.task_id,
                status=status,
                updated_at=datetime.now(UTC),
                result=TaskResult(text="done") if status == "PROCESSED" else None,
                error=ItemProcessingError(
                    code="ITEM_PROCESSING_FAILED", message="Safe failure."
                )
                if status == "FAILED"
                else None,
            )
        except MemoryConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(complete, [ProcessingStatus.PROCESSED, ProcessingStatus.FAILED])
        )
    winners = [result for result in results if isinstance(result, ProcessedItem)]
    assert len(winners) == 1
    assert sum(isinstance(result, MemoryConflictError) for result in results) == 1
    assert env.repository.get("papers", record.item_key) == winners[0]


def briefing_task(env, *, key="10.1234/zt.001"):
    now = datetime.now(UTC)
    return env.tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="paper_briefing",
            status="RUNNING",
            input={"recipient": "owner@example.org"},
            created_at=now,
            updated_at=now,
        )
    )


def briefing_candidate(env, *, key="10.1234/zt.001", task=None, **changes):
    now = datetime.now(UTC)
    task = task or briefing_task(env, key=key)
    values = dict(
        scope="paper_briefing:v1",
        item_key=f"doi:{key}",
        identity_kind="doi",
        normalized_identity=key,
        task_id=task.task_id,
        status="PROCESSING",
        created_at=now,
        updated_at=now,
    )
    values.update(changes)
    return ProcessedItem.model_validate(values)


def paper_summary(record, *, title="Security", summary="Safe summary"):
    return PaperSummary(item_key=record.item_key, title=title, summary=summary)


def claim_event(record, thread_id):
    digest = sha256(record.item_key.encode()).hexdigest()
    return make_audit_event(
        event_key=f"item:{record.task_id}:paper_briefing_v1:{digest}:claimed",
        event_type=AuditEventType.ITEM_CLAIMED,
        task_id=record.task_id,
        thread_id=thread_id,
        actor="memory",
        event_time=datetime.now(UTC),
        details=AuditDetails(
            scope="paper_briefing:v1",
            item_sha256=digest,
            owner_task_id=record.task_id,
        ),
    )


def test_new_scope_roundtrips_typed_summary_and_isolates_from_papers(env):
    briefing = briefing_candidate(env)
    assert env.repository.claim(briefing).acquired is True
    saved = env.repository.finish(
        "paper_briefing:v1",
        briefing.item_key,
        task_id=briefing.task_id,
        status=ProcessingStatus.PROCESSED,
        updated_at=datetime.now(UTC),
        result=paper_summary(briefing),
    )
    assert saved.result == paper_summary(briefing)

    legacy = candidate(env, key="10.1234/demo")
    env.repository.claim(legacy)
    env.repository.finish(
        "papers",
        legacy.item_key,
        task_id=legacy.task_id,
        status=ProcessingStatus.PROCESSED,
        updated_at=datetime.now(UTC),
        result=TaskResult(text="legacy"),
    )

    assert env.repository.get("paper_briefing:v1", briefing.item_key).result == (
        paper_summary(briefing)
    )
    assert env.repository.get("papers", legacy.item_key).result == TaskResult(
        text="legacy"
    )
    assert env.repository.list(scope="paper_briefing:v1") == [saved]
    assert [item.scope for item in env.repository.list()] == ["papers"]


def test_new_scope_requires_a_matching_summary_result(env):
    briefing = briefing_candidate(env)
    env.repository.claim(briefing)
    with pytest.raises(MemoryConflictError, match="scope"):
        env.repository.finish(
            "paper_briefing:v1",
            briefing.item_key,
            task_id=briefing.task_id,
            status=ProcessingStatus.PROCESSED,
            updated_at=datetime.now(UTC),
            result=TaskResult(text="wrong type"),
        )
    with sqlite3.connect(env.path) as connection:
        assert connection.execute(
            "SELECT status FROM processed_items WHERE scope = ?",
            ("paper_briefing:v1",),
        ).fetchone() == ("PROCESSING",)


def test_papers_scope_rejects_the_new_scope_result(env):
    record = candidate(env)
    env.repository.claim(record)
    with pytest.raises(MemoryConflictError, match="scope"):
        env.repository.finish(
            "papers",
            record.item_key,
            task_id=record.task_id,
            status=ProcessingStatus.PROCESSED,
            updated_at=datetime.now(UTC),
            result=paper_summary(record),
        )


def test_claim_event_is_committed_with_the_claim_only(env):
    record = briefing_candidate(env)
    task = env.tasks.get(record.task_id)
    event = claim_event(record, task.thread_id)
    env.repository.claim(record, event=event)
    with sqlite3.connect(env.path) as connection:
        assert connection.execute(
            "SELECT event_type FROM audit_events WHERE event_key = ?",
            (event.event_key,),
        ).fetchone() == ("item_claimed",)
    with sqlite3.connect(env.path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END;"
        )
        connection.commit()
    competing = briefing_candidate(env, key="10.1234/other")
    competing_task = env.tasks.get(competing.task_id)
    with pytest.raises(TaskStorageError):
        env.repository.claim(
            competing, event=claim_event(competing, competing_task.thread_id)
        )
    assert env.repository.get("paper_briefing:v1", competing.item_key) is None


def test_finish_event_rolls_back_with_the_terminal_update(env):
    record = briefing_candidate(env)
    task = env.tasks.get(record.task_id)
    env.repository.claim(record)
    digest = sha256(record.item_key.encode()).hexdigest()
    event = make_audit_event(
        event_key=f"item:{record.task_id}:paper_briefing_v1:{digest}:processed",
        event_type=AuditEventType.ITEM_PROCESSED,
        task_id=record.task_id,
        thread_id=task.thread_id,
        actor="memory",
        event_time=datetime.now(UTC),
        details=AuditDetails(
            scope="paper_briefing:v1",
            item_sha256=digest,
            owner_task_id=record.task_id,
        ),
    )
    with sqlite3.connect(env.path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END;"
        )
        connection.commit()
    with pytest.raises(TaskStorageError):
        env.repository.finish(
            "paper_briefing:v1",
            record.item_key,
            task_id=record.task_id,
            status=ProcessingStatus.PROCESSED,
            updated_at=datetime.now(UTC),
            result=paper_summary(record),
            event=event,
        )
    with sqlite3.connect(env.path) as connection:
        assert connection.execute(
            "SELECT status, result_json FROM processed_items WHERE scope = ?",
            ("paper_briefing:v1",),
        ).fetchone() == ("PROCESSING", None)
