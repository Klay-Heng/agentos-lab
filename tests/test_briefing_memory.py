"""Scope-aware briefing memory, re-entry reuse and safe audit observations."""

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from agentos.contracts import ItemProcessingFailedError, TaskStorageError
from agentos.memory.briefing_service import BriefingMemoryService
from agentos.models import (
    ItemProcessingError,
    PaperInput,
    PaperSummary,
    ProcessedItem,
    Task,
    TaskResult,
)
from agentos.storage import (
    SQLiteAuditRepository,
    SQLiteMemoryRepository,
    SQLiteTaskRepository,
)

SCOPE = "paper_briefing:v1"


class SummaryProcessor:
    def __init__(self, *, failure=None):
        self.calls = []
        self._failure = failure

    def __call__(self, item):
        self.calls.append(item)
        if self._failure is not None:
            raise self._failure
        return PaperSummary(
            item_key=self._key(item), title=item.title, summary=f"{item.title} summary"
        )

    @staticmethod
    def _key(item):
        from agentos.memory.identity import normalize_paper

        return normalize_paper(item).item_key


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "business.sqlite3"
    tasks = SQLiteTaskRepository(path)
    tasks.initialize()
    audit = SQLiteAuditRepository(path)
    audit.initialize()
    repository = SQLiteMemoryRepository(path)
    repository.initialize()
    processor = SummaryProcessor()
    service = BriefingMemoryService(
        repository, tasks=tasks, processor=processor, audit=audit
    )
    return SimpleNamespace(
        path=path,
        tasks=tasks,
        audit=audit,
        repository=repository,
        processor=processor,
        service=service,
    )


def make_task(env, *, task_type="paper_briefing"):
    now = datetime.now(UTC)
    input_data = (
        {"recipient": "owner@example.org"}
        if task_type == "paper_briefing"
        else {"items": [{"title": "Shared"}]}
    )
    return env.tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type=task_type,
            status="RUNNING",
            input=input_data,
            created_at=now,
            updated_at=now,
        )
    )


def paper():
    return PaperInput(title="Security A", abstract="Controls.", doi="10.1234/a.001")


def event_types(env, task_id):
    return [event.event_type.value for event in env.audit.list_events(task_id)]


def test_new_item_is_processed_once_with_summary_and_audit_facts(env):
    task = make_task(env)
    outcome = env.service.process(paper(), task_id=task.task_id)
    assert outcome.status == "PROCESSED"
    assert outcome.task_id == task.task_id
    assert outcome.result.title == "Security A"
    saved = env.repository.get(SCOPE, outcome.item_key)
    assert saved.status.value == "PROCESSED"
    assert saved.result == outcome.result
    assert env.repository.get("papers", outcome.item_key) is None
    assert event_types(env, task.task_id) == ["item_claimed", "item_processed"]
    assert len(env.processor.calls) == 1


def test_same_task_reentry_reuses_summary_as_processed_without_duplicate_events(env):
    task = make_task(env)
    first = env.service.process(paper(), task_id=task.task_id)
    second = env.service.process(paper(), task_id=task.task_id)
    assert second.status == "PROCESSED"
    assert second.result == first.result
    assert len(env.processor.calls) == 1
    assert event_types(env, task.task_id) == ["item_claimed", "item_processed"]


def test_other_task_observes_duplicate_and_keeps_its_own_event(env):
    original = make_task(env)
    first = env.service.process(paper(), task_id=original.task_id)
    observer = make_task(env)
    outcome = env.service.process(paper(), task_id=observer.task_id)
    assert outcome.status == "DUPLICATE"
    assert outcome.task_id == original.task_id
    assert outcome.result == first.result
    events = env.audit.list_events(observer.task_id)
    assert [event.event_type.value for event in events] == ["duplicate_item_skipped"]
    assert events[0].details.owner_task_id == original.task_id
    assert events[0].details.scope == SCOPE


def test_processing_owner_is_busy_and_does_not_run_the_processor(env):
    owner = make_task(env)
    now = datetime.now(UTC)
    env.repository.claim(
        ProcessedItem(
            scope=SCOPE,
            item_key="doi:10.1234/a.001",
            identity_kind="doi",
            normalized_identity="10.1234/a.001",
            task_id=owner.task_id,
            status="PROCESSING",
            created_at=now,
            updated_at=now,
        )
    )
    observer = make_task(env)
    outcome = env.service.process(paper(), task_id=observer.task_id)
    assert outcome.status == "BUSY"
    assert outcome.result is None
    assert env.processor.calls == []
    assert event_types(env, observer.task_id) == ["item_busy"]


def test_prior_failure_remains_safe_and_is_never_retried(env):
    owner = make_task(env)
    now = datetime.now(UTC)
    env.repository.claim(
        ProcessedItem(
            scope=SCOPE,
            item_key="doi:10.1234/a.001",
            identity_kind="doi",
            normalized_identity="10.1234/a.001",
            task_id=owner.task_id,
            status="PROCESSING",
            created_at=now,
            updated_at=now,
        )
    )
    env.repository.finish(
        SCOPE,
        "doi:10.1234/a.001",
        task_id=owner.task_id,
        status="FAILED",
        updated_at=now,
        error=ItemProcessingError(
            code="ITEM_PROCESSING_FAILED", message="Safe failure."
        ),
    )
    observer = make_task(env)
    with pytest.raises(ItemProcessingFailedError, match="Safe failure"):
        env.service.process(paper(), task_id=observer.task_id)
    assert env.processor.calls == []
    assert event_types(env, observer.task_id) == []


def test_processor_failure_is_saved_as_failed_with_a_safe_event(env):
    service = BriefingMemoryService(
        env.repository,
        tasks=env.tasks,
        processor=SummaryProcessor(failure=RuntimeError("raw secret")),
        audit=env.audit,
    )
    task = make_task(env)
    with pytest.raises(ItemProcessingFailedError):
        service.process(paper(), task_id=task.task_id)
    saved = env.repository.get(SCOPE, "doi:10.1234/a.001")
    assert saved.status.value == "FAILED"
    assert saved.result is None
    assert saved.error.message == "Paper processing failed."
    events = env.audit.list_events(task.task_id)
    assert [event.event_type.value for event in events] == [
        "item_claimed",
        "item_failed",
    ]
    assert "raw secret" not in events[-1].model_dump_json()


def test_observation_audit_failure_is_a_storage_error(env):
    original = make_task(env)
    env.service.process(paper(), task_id=original.task_id)
    with sqlite3.connect(env.path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END;"
        )
        connection.commit()
    observer = make_task(env)
    with pytest.raises(TaskStorageError):
        env.service.process(paper(), task_id=observer.task_id)
    assert env.audit.list_events(observer.task_id) == []


def test_claim_event_failure_rolls_back_the_claim(env):
    with sqlite3.connect(env.path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END;"
        )
        connection.commit()
    task = make_task(env)
    with pytest.raises(TaskStorageError):
        env.service.process(paper(), task_id=task.task_id)
    assert env.repository.get(SCOPE, "doi:10.1234/a.001") is None
    assert env.processor.calls == []


def test_briefing_service_never_touches_the_legacy_scope(env):
    task = make_task(env)
    env.service.process(paper(), task_id=task.task_id)
    assert env.repository.list(scope="papers") == []
    assert len(env.repository.list(scope=SCOPE)) == 1
    assert isinstance(env.repository.list(scope=SCOPE)[0].result, PaperSummary)
    assert UUID(str(task.task_id)) == task.task_id


def test_same_item_key_can_live_in_both_scopes(env):
    key = "10.1234/shared.001"
    now = datetime.now(UTC)
    legacy_task = make_task(env, task_type="demo_memory")
    env.repository.claim(
        ProcessedItem(
            scope="papers",
            item_key=f"doi:{key}",
            identity_kind="doi",
            normalized_identity=key,
            task_id=legacy_task.task_id,
            status="PROCESSING",
            created_at=now,
            updated_at=now,
        )
    )
    env.repository.finish(
        "papers",
        f"doi:{key}",
        task_id=legacy_task.task_id,
        status="PROCESSED",
        updated_at=now,
        result=TaskResult(text="legacy"),
    )
    briefing_task = make_task(env)
    outcome = env.service.process(
        PaperInput(title="Shared", doi=key), task_id=briefing_task.task_id
    )
    assert outcome.status == "PROCESSED"
    assert env.repository.get("papers", f"doi:{key}").result == TaskResult(
        text="legacy"
    )
    assert env.repository.get("paper_briefing:v1", f"doi:{key}").result == (
        outcome.result
    )


def test_new_scope_deduplicates_across_service_recreation(env):
    original = make_task(env)
    first = env.service.process(paper(), task_id=original.task_id)
    reopened = BriefingMemoryService(
        SQLiteMemoryRepository(env.path), tasks=env.tasks, audit=env.audit
    )
    observer = make_task(env)
    outcome = reopened.process(paper(), task_id=observer.task_id)
    assert outcome.status == "DUPLICATE"
    assert outcome.task_id == original.task_id
    assert outcome.result == first.result


@pytest.mark.parametrize("fail_commit", [1, 2])
def test_commit_acknowledgement_loss_never_reprocesses(env, monkeypatch, fail_commit):
    attempts = []
    failure = sqlite3.OperationalError("injected commit failure")

    class FailOnCommit(sqlite3.Connection):
        def commit(self):
            attempts.append(1)
            if len(attempts) == fail_commit:
                super().commit()
                raise failure
            super().commit()

    def connect():
        return sqlite3.connect(env.path, isolation_level=None, factory=FailOnCommit)

    monkeypatch.setattr(env.repository, "_open", connect)
    owner = make_task(env)
    with pytest.raises(TaskStorageError):
        env.service.process(paper(), task_id=owner.task_id)

    saved = env.repository.get(SCOPE, "doi:10.1234/a.001")
    if fail_commit == 1:
        assert saved.status.value == "PROCESSING"
        assert env.processor.calls == []
        observer = make_task(env)
        assert env.service.process(paper(), task_id=observer.task_id).status == "BUSY"
        assert env.processor.calls == []
    else:
        assert saved.status.value == "PROCESSED"
        assert len(env.processor.calls) == 1
        outcome = env.service.process(paper(), task_id=owner.task_id)
        assert outcome.status == "PROCESSED"
        assert outcome.result == saved.result
        assert len(env.processor.calls) == 1
