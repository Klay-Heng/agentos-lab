"""Real-storage review regressions for useful briefings and truthful audit facts."""

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from agentos.audit import make_audit_event
from agentos.contracts import (
    ItemProcessingFailedError,
    MemoryConflictError,
    TaskStorageError,
)
from agentos.memory.briefing import summarize_paper
from agentos.memory.briefing_service import (
    BriefingMemoryService,
    BriefingService,
    MockSummaryProcessor,
)
from agentos.models import (
    AuditDetails,
    AuditEventType,
    PaperBriefingInput,
    PaperInput,
    PaperSummary,
    ProcessedItem,
    Task,
)
from agentos.storage import (
    SQLiteAuditRepository,
    SQLiteMemoryRepository,
    SQLiteTaskRepository,
)

SCOPE = "paper_briefing:v1"


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "business.sqlite3"
    tasks = SQLiteTaskRepository(path)
    tasks.initialize()
    repo = SQLiteMemoryRepository(path)
    repo.initialize()
    audit = SQLiteAuditRepository(path)
    audit.initialize()
    processor = Mock(side_effect=summarize_paper)
    memory = BriefingMemoryService(repo, tasks=tasks, audit=audit, processor=processor)
    return SimpleNamespace(
        path=path,
        tasks=tasks,
        repo=repo,
        audit=audit,
        processor=processor,
        memory=memory,
        service=BriefingService(memory, tasks=tasks, audit=audit),
    )


def make_task(env, **changes):
    request = PaperBriefingInput(**{"recipient": "owner@example.org", **changes})
    now = datetime.now(UTC)
    return env.tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="paper_briefing",
            status="RUNNING",
            input=request,
            created_at=now,
            updated_at=now,
        )
    )


def candidate(task):
    now = datetime.now(UTC)
    return ProcessedItem(
        scope=SCOPE,
        item_key="doi:10.1234/example",
        identity_kind="doi",
        normalized_identity="10.1234/example",
        task_id=task.task_id,
        status="PROCESSING",
        created_at=now,
        updated_at=now,
    )


def audit_event(task, item, kind, **changes):
    return make_audit_event(
        **{
            "event_key": f"test:{uuid4()}",
            "event_type": kind,
            "task_id": task.task_id,
            "thread_id": task.thread_id,
            "actor": "memory",
            "event_time": datetime.now(UTC),
            "details": AuditDetails(
                scope=item.scope,
                item_sha256=hashlib.sha256(item.item_key.encode()).hexdigest(),
                owner_task_id=item.task_id,
            ),
            **changes,
        }
    )


def test_small_briefing_budget_advances_to_unseen_papers_across_tasks(env):
    all_summaries = []
    for _ in range(4):
        task = make_task(env, max_papers=1)
        result = env.service.prepare(task.input, task_id=task.task_id)
        assert result.stats.processed == 1
        assert result.mail is not None
        all_summaries.extend(result.summaries)
        assert env.service.prepare(task.input, task_id=task.task_id) == result
    assert len({summary.item_key for summary in all_summaries}) == 4
    assert env.processor.call_count == 4
    final = make_task(env, max_papers=1)
    result = env.service.prepare(final.input, task_id=final.task_id)
    assert result.mail is None and result.stats.duplicates == 6
    assert env.processor.call_count == 4


def test_busy_paper_does_not_consume_the_new_summary_budget(env):
    owner = make_task(env)
    now = datetime.now(UTC)
    env.repo.claim(
        ProcessedItem(
            scope=SCOPE,
            item_key="doi:10.1234/zt.001",
            identity_kind="doi",
            normalized_identity="10.1234/zt.001",
            task_id=owner.task_id,
            status="PROCESSING",
            created_at=now,
            updated_at=now,
        )
    )
    observer = make_task(env, max_papers=1)
    result = env.service.prepare(observer.input, task_id=observer.task_id)
    assert result.stats.processed == result.stats.busy == 1
    assert len(result.summaries) == env.processor.call_count == 1
    assert (
        result.summaries[0].item_key == "url:https://papers.example.org/telemetry?id=7"
    )
    assert "Busy items: 1" in result.mail.body


def test_lifespan_summary_counter_and_restarted_business_dedup_are_independent(
    env, tmp_path
):
    from fastapi.testclient import TestClient

    from agentos.core.config import Settings
    from agentos.main import create_app

    settings = Settings(
        task_database_path=env.path,
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=False,
        _env_file=None,
    )
    first = make_task(env)
    app = create_app(settings)
    with TestClient(app):
        result = app.state.briefing_service.prepare(first.input, task_id=first.task_id)
        assert result.stats.processed == len(app.state.summary_processor.calls) == 4
        assert (
            app.state.briefing_service.prepare(first.input, task_id=first.task_id)
            == result
        )
        assert len(app.state.summary_processor.calls) == 4
        assert app.state.tool_executor.calls == ()
    assert not hasattr(app.state, "summary_processor")
    restarted = create_app(settings)
    with TestClient(restarted):
        other = make_task(env)
        result = restarted.state.briefing_service.prepare(
            other.input, task_id=other.task_id
        )
        assert result.mail is None and result.stats.duplicates == 6
        assert restarted.state.summary_processor.calls == ()
        assert restarted.state.tool_executor.calls == ()


@pytest.mark.parametrize("invalid", ["wrong_identity", "unvalidated_summary"])
def test_bad_processor_output_is_saved_as_failed_without_replay(env, invalid):
    task = make_task(env)
    item = PaperInput(title="Security", doi="10.1234/example")
    if invalid == "wrong_identity":
        result = PaperSummary(
            item_key="doi:10.1234/other", title="wrong", summary="wrong"
        )
    else:
        result = PaperSummary.model_construct(
            item_key="doi:10.1234/example", title="Security", summary=""
        )
    env.processor.side_effect = None
    env.processor.return_value = result
    with pytest.raises(ItemProcessingFailedError):
        env.memory.process(item, task_id=task.task_id)
    saved = env.repo.get(SCOPE, "doi:10.1234/example")
    assert saved.status == "FAILED"
    assert saved.result is None
    with pytest.raises(ItemProcessingFailedError):
        env.memory.process(item, task_id=task.task_id)
    assert env.processor.call_count == 1
    assert [
        event.event_type.value for event in env.audit.list_events(task.task_id)
    ] == [
        "item_claimed",
        "item_failed",
    ]


@pytest.mark.parametrize("mismatch", ["kind", "scope", "item", "owner", "task"])
@pytest.mark.parametrize("action", ["claim", "finish"])
def test_memory_facts_reject_mismatched_audit_before_commit(env, mismatch, action):
    task = make_task(env)
    item = candidate(task)
    kind = (
        AuditEventType.ITEM_CLAIMED
        if action == "claim"
        else AuditEventType.ITEM_PROCESSED
    )
    event = audit_event(task, item, kind)
    if mismatch == "kind":
        event = audit_event(task, item, AuditEventType.ITEM_BUSY)
    elif mismatch in ("scope", "item", "owner"):
        details = event.details.model_dump()
        details.update(
            {"scope": "papers"}
            if mismatch == "scope"
            else {"item_sha256": "0" * 64}
            if mismatch == "item"
            else {"owner_task_id": uuid4()}
        )
        event = audit_event(task, item, kind, details=details)
    else:
        other = make_task(env)
        event = audit_event(other, item, kind)
    if action == "finish":
        env.repo.claim(item)
    with pytest.raises(MemoryConflictError):
        if action == "claim":
            env.repo.claim(item, event=event)
        else:
            env.repo.finish(
                SCOPE,
                item.item_key,
                task_id=task.task_id,
                status="PROCESSED",
                updated_at=datetime.now(UTC),
                result=PaperSummary(
                    item_key=item.item_key, title="Security", summary="Safe"
                ),
                event=event,
            )
    assert env.repo.get(SCOPE, item.item_key) == (None if action == "claim" else item)
    with closing(sqlite3.connect(env.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"recipient": "other@example.org"},
        {"dataset": "security_empty"},
        {"max_papers": 1},
        {"keywords": ("astronomy",)},
    ],
)
def test_changed_preparation_request_is_rejected_before_processing(env, changes):
    task = make_task(env)
    different = PaperBriefingInput(**{**task.input.model_dump(), **changes})
    with pytest.raises(MemoryConflictError):
        env.service.prepare(different, task_id=task.task_id)
    assert env.processor.call_count == 0
    assert env.repo.list(scope=SCOPE) == []
    assert env.audit.list_events(task.task_id) == []


def test_same_batch_duplicates_are_explained_and_redacted(env):
    task = make_task(env)
    first = env.service.prepare(task.input, task_id=task.task_id)
    records = env.audit.list_events(task.task_id)
    duplicates = [
        event
        for event in records
        if event.event_type is AuditEventType.DUPLICATE_ITEM_SKIPPED
    ]
    assert len(duplicates) == first.stats.duplicates == 2
    assert all(
        event.details.reason_code == "SAME_BATCH_DUPLICATE" for event in duplicates
    )
    assert all(event.details.owner_task_id == task.task_id for event in duplicates)
    for event in records:
        assert "owner@example.org" not in event.model_dump_json()
        assert "papers.example.org" not in event.model_dump_json()
        assert "Zero Trust" not in event.model_dump_json()
    assert env.service.prepare(task.input, task_id=task.task_id) == first
    assert env.audit.list_events(task.task_id) == records
    assert env.processor.call_count == 4


def test_two_competing_briefings_never_summarize_the_same_paper_twice(env):
    ready, release = Event(), Event()
    processor = MockSummaryProcessor()

    def block_first(item):
        if item.doi == "10.1234/zt.001":
            ready.set()
            assert release.wait(timeout=10)
        return processor(item)

    memory = BriefingMemoryService(
        env.repo, tasks=env.tasks, audit=env.audit, processor=block_first
    )
    service = BriefingService(memory, tasks=env.tasks, audit=env.audit)
    first, second = make_task(env), make_task(env)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(service.prepare, first.input, task_id=first.task_id)
        try:
            assert ready.wait(timeout=10)
            other = service.prepare(second.input, task_id=second.task_id)
            assert other.stats.busy == 1 and other.stats.processed == 3
        finally:
            release.set()
        original = pending.result(timeout=10)
    assert original.stats.processed == 1
    assert set(item.item_key for item in original.summaries).isdisjoint(
        item.item_key for item in other.summaries
    )
    assert len(processor.calls) == 4
    assert len(env.repo.list(scope=SCOPE)) == 4


@pytest.mark.parametrize("phase", ["claim", "processed", "failed"])
@pytest.mark.parametrize("after_commit", [False, True])
def test_commit_fault_preserves_both_memory_and_audit_without_repeating_processor(
    env,
    monkeypatch,
    phase,
    after_commit,
):
    task = make_task(env)
    if phase == "failed":
        env.processor.side_effect = RuntimeError("private processor error")
    original = env.repo._open
    attempts = 0
    connections = []
    target = 1 if phase == "claim" else 2

    class Fault(sqlite3.Connection):
        def commit(self):
            nonlocal attempts
            attempts += 1
            if attempts == target:
                if after_commit:
                    super().commit()
                raise sqlite3.OperationalError("lost commit response")
            super().commit()

    def connect():
        connection = sqlite3.connect(env.path, isolation_level=None, factory=Fault)
        connections.append(connection)
        return connection

    monkeypatch.setattr(env.repo, "_open", connect)
    paper = PaperInput(title="Security", doi="10.1234/example")
    with pytest.raises(TaskStorageError):
        env.memory.process(paper, task_id=task.task_id)
    monkeypatch.setattr(env.repo, "_open", original)
    record = env.repo.get(SCOPE, "doi:10.1234/example")
    expected = (
        None
        if phase == "claim" and not after_commit
        else (phase.upper() if phase != "claim" and after_commit else "PROCESSING")
    )
    assert (record.status if record else None) == expected
    kinds = [event.event_type.value for event in env.audit.list_events(task.task_id)]
    assert kinds == (
        []
        if expected is None
        else ["item_claimed"]
        + ([f"item_{phase}"] if expected in ("PROCESSED", "FAILED") else [])
    )
    calls = env.processor.call_count
    if expected == "FAILED":
        with pytest.raises(ItemProcessingFailedError):
            env.memory.process(paper, task_id=task.task_id)
    elif expected is not None:
        result = env.memory.process(paper, task_id=task.task_id)
        assert result.status == ("PROCESSED" if expected == "PROCESSED" else "BUSY")
    assert env.processor.call_count == calls == (0 if phase == "claim" else 1)
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


@pytest.mark.parametrize("after_commit", [False, True])
def test_preparation_audit_ack_loss_reuses_summaries_without_reprocessing(
    env, monkeypatch, after_commit
):
    task = make_task(env)
    original = env.audit._open

    class Fault(sqlite3.Connection):
        def commit(self):
            kind = self.execute(
                "SELECT event_type FROM audit_events ORDER BY seq DESC LIMIT 1"
            ).fetchone()[0]
            if kind == "briefing_prepared":
                if after_commit:
                    super().commit()
                raise sqlite3.OperationalError("lost preparation acknowledgement")
            super().commit()

    monkeypatch.setattr(
        env.audit,
        "_open",
        lambda: sqlite3.connect(
            env.path,
            isolation_level=None,
            factory=Fault,
        ),
    )
    with pytest.raises(TaskStorageError):
        env.service.prepare(task.input, task_id=task.task_id)
    assert env.processor.call_count == 4
    assert len(env.repo.list(scope=SCOPE)) == 4
    monkeypatch.setattr(env.audit, "_open", original)
    records = env.audit.list_events(task.task_id)
    assert sum(
        event.event_type is AuditEventType.BRIEFING_PREPARED for event in records
    ) == int(after_commit)
    result = env.service.prepare(task.input, task_id=task.task_id)
    assert result.stats.processed == 4 and result.mail is not None
    assert env.processor.call_count == 4
    records = env.audit.list_events(task.task_id)
    assert (
        sum(event.event_type is AuditEventType.BRIEFING_PREPARED for event in records)
        == 1
    )
