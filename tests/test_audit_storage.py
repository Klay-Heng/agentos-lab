"""Audit atomicity, stable identities, strict paging and legacy database behavior."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agentos.audit import make_audit_event
from agentos.audit.service import TaskAuditService
from agentos.contracts import AuditConflictError, TaskNotFoundError, TaskStorageError
from agentos.models import AuditDetails, AuditEventType, Task
from agentos.storage import SQLiteAuditRepository, SQLiteTaskRepository
from agentos.storage.tasks import insert_task


def task():
    now = datetime.now(UTC)
    return Task(
        task_id=uuid4(),
        thread_id=uuid4(),
        task_type="demo_echo",
        input={"text": "private input"},
        status="CREATED",
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "business.sqlite3"
    tasks = SQLiteTaskRepository(path)
    tasks.initialize()
    audit = SQLiteAuditRepository(path)
    audit.initialize()
    saved = tasks.create(task())
    return SimpleNamespace(
        path=path,
        tasks=tasks,
        audit=audit,
        task=saved,
        service=TaskAuditService(audit, tasks),
    )


def observation(env, key="item:one", **changes):
    return make_audit_event(
        **{
            "event_key": f"task:{env.task.task_id}:{key}",
            "event_type": AuditEventType.ITEM_BUSY,
            "task_id": env.task.task_id,
            "thread_id": env.task.thread_id,
            "actor": "memory",
            "event_time": datetime.now(UTC),
            "details": AuditDetails(
                scope="papers", item_sha256="a" * 64, owner_task_id=env.task.task_id
            ),
            **changes,
        }
    )


def test_append_requires_active_transaction_and_respects_caller_rollback(env):
    event = observation(env)
    with closing(sqlite3.connect(env.path, isolation_level=None)) as db:
        with pytest.raises(TaskStorageError, match="active"):
            env.audit.append_in_transaction(db, event)
        db.execute("BEGIN IMMEDIATE")
        stored = env.audit.append_in_transaction(db, event)
        assert stored.event_id == event.event_id
        assert db.in_transaction
        assert len(env.audit.list_events(env.task.task_id)) == 1
        db.rollback()
    assert len(env.audit.list_events(env.task.task_id)) == 1


def test_caller_insert_and_event_are_rolled_back_together(env):
    candidate = task()
    with closing(sqlite3.connect(env.path, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        insert_task(db, candidate)
        assert (
            db.execute(
                "SELECT COUNT(*) FROM audit_events WHERE task_id = ?",
                (str(candidate.task_id),),
            ).fetchone()[0]
            == 1
        )
        db.rollback()
    assert env.tasks.get(candidate.task_id) is None
    assert env.audit.list_events(candidate.task_id) == []


def test_duplicate_preserves_original_seq_and_first_event_time(env):
    original = observation(env)
    first = env.audit.append(original)
    retry = observation(env, event_time=original.event_time + timedelta(seconds=1))
    assert env.audit.append(retry) == first
    assert len(env.audit.list_events(env.task.task_id)) == 2
    changed = observation(
        env, details=AuditDetails(scope="papers", item_sha256="b" * 64)
    )
    with pytest.raises(AuditConflictError):
        env.audit.append(changed)
    assert env.audit.list_events(env.task.task_id)[-1] == first


def test_competing_appends_keep_one_observation(env):
    event = observation(env)
    ready = threading.Barrier(2)

    def append():
        ready.wait(timeout=5)
        return env.audit.append(event)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(append) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert results[0] == results[1]
    assert len(env.audit.list_events(env.task.task_id)) == 2


def test_binding_and_identity_mismatch_do_not_append(env):
    for event in (
        observation(env, thread_id=uuid4()),
        observation(env, task_id=uuid4()),
        observation(env).model_copy(update={"event_id": uuid4()}),
    ):
        with pytest.raises(AuditConflictError):
            env.audit.append(event)
    assert len(env.audit.list_events(env.task.task_id)) == 1


def test_page_filter_and_cursor_follow_commit_order_not_clock(env):
    first = env.audit.append(observation(env, key="first"))
    second = env.audit.append(
        observation(env, key="second", event_time=first.event_time - timedelta(days=1))
    )
    third = env.audit.append(observation(env, key="third", event_time=first.event_time))
    other = env.tasks.create(task())
    initial = env.service.list_events(
        env.task.task_id, event_type=AuditEventType.ITEM_BUSY, limit=2
    )
    assert [item.seq for item in initial.items] == [first.seq, second.seq]
    last = env.service.list_events(
        env.task.task_id,
        event_type=AuditEventType.ITEM_BUSY,
        after_seq=initial.next_after_seq,
    )
    assert last.items == (third,)
    empty = env.service.list_events(env.task.task_id, after_seq=last.next_after_seq)
    assert empty.items == () and empty.next_after_seq == third.seq
    assert all(item.task_id != other.task_id for item in initial.items)
    with pytest.raises(TaskNotFoundError):
        env.service.list_events(uuid4())


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"limit": "2"},
        {"limit": 2.0},
        {"after_seq": -1},
        {"after_seq": False},
        {"after_seq": "2"},
        {"after_seq": 9223372036854775808},
        {"event_type": "unknown"},
    ],
)
def test_repository_and_service_reject_invalid_query_values(env, params):
    for query in (env.audit.list_events, env.service.list_events):
        with pytest.raises(ValidationError):
            query(env.task.task_id, **params)


@pytest.mark.parametrize(
    "column,value",
    [
        ("payload_json", "{}"),
        ("event_key", "changed"),
        ("event_id", str(uuid4())),
        ("event_type", "item_processed"),
    ],
)
def test_corrupt_audit_rows_are_storage_errors(env, column, value):
    with closing(sqlite3.connect(env.path)) as db:
        db.execute(f"UPDATE audit_events SET {column} = ?", (value,))
        db.commit()
    with pytest.raises(TaskStorageError):
        env.audit.list_events(env.task.task_id)


@pytest.mark.parametrize("after_commit", [False, True])
def test_before_or_after_commit_failure_is_queryable_without_new_event(
    env, fail_sqlite_commit, after_commit
):
    # Each retry must inspect saved facts; the fixture verifies the connection closes.
    event = observation(env)
    fail_sqlite_commit(env.audit, env.path, after_commit=after_commit)
    with pytest.raises(TaskStorageError):
        env.audit.append(event)
    reopened = SQLiteAuditRepository(env.path)
    records = reopened.list_events(env.task.task_id)
    assert len(records) == (2 if after_commit else 1)
    saved = records[-1] if after_commit else reopened.append(event)
    assert saved.event_id == event.event_id
    assert reopened.append(event) == saved


def test_closed_transaction_connection_is_a_safe_storage_error(env):
    connection = sqlite3.connect(env.path)
    connection.close()
    with pytest.raises(TaskStorageError):
        env.audit.append_in_transaction(connection, observation(env))


def test_legacy_initialization_does_not_backfill_events_or_change_task(tmp_path):
    from agentos.storage.tasks import _SCHEMA, _row_values

    path = tmp_path / "legacy.sqlite3"
    legacy = task()
    with closing(sqlite3.connect(path)) as db:
        db.execute(_SCHEMA)
        db.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", _row_values(legacy)
        )
        db.commit()
    tasks = SQLiteTaskRepository(path)
    tasks.initialize()
    tasks.initialize()
    audit = SQLiteAuditRepository(path)
    audit.initialize()
    assert tasks.get(legacy.task_id) == legacy
    assert TaskAuditService(audit, tasks).list_events(legacy.task_id).items == ()
