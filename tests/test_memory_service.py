"""Cross-task processing rules and independent evidence of processing effects."""

import hashlib
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from agentos.contracts import ItemProcessingFailedError, TaskStorageError
from agentos.memory import MockPaperProcessor, PaperMemoryService, normalize_paper
from agentos.models import PaperInput, PaperSummary, ProcessedItem, Task
from agentos.storage import (
    SQLiteAuditRepository,
    SQLiteMemoryRepository,
    SQLiteTaskRepository,
)


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "business.sqlite3"
    tasks, repository = SQLiteTaskRepository(path), SQLiteMemoryRepository(path)
    tasks.initialize()
    repository.initialize()
    processor = MockPaperProcessor()
    return SimpleNamespace(
        path=path,
        tasks=tasks,
        repository=repository,
        processor=processor,
        service=PaperMemoryService(repository, processor=processor),
    )


def task_id(env):
    now = datetime.now(UTC)
    return env.tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="demo_memory",
            status="RUNNING",
            input={"items": [{"title": "Paper"}]},
            created_at=now,
            updated_at=now,
        )
    ).task_id


def test_processed_duplicate_and_original_owner_survive_service_recreation(env):
    item = PaperInput(title="Paper", doi="10.1234/demo")
    original_owner = task_id(env)
    first = env.service.process(item, task_id=original_owner)
    assert first.status == "PROCESSED" and first.result.text == "Paper"
    assert env.service.process(item, task_id=original_owner).status == "DUPLICATE"
    processor = MockPaperProcessor()
    reopened = PaperMemoryService(SQLiteMemoryRepository(env.path), processor=processor)
    duplicate = reopened.process(item, task_id=task_id(env))
    assert duplicate.status == "DUPLICATE" and duplicate.task_id == original_owner
    assert duplicate.result == first.result
    assert env.processor.calls == (item,) and processor.calls == ()
    assert reopened.list_items(item_key=first.item_key) == env.service.list_items()


def test_processing_claim_is_busy_even_for_original_owner_and_never_reprocessed(env):
    owner = task_id(env)
    item = PaperInput(title="Paper")
    executor = Mock(side_effect=TaskStorageError("dependency storage unavailable"))
    service = PaperMemoryService(env.repository, processor=executor)
    with pytest.raises(TaskStorageError):
        service.process(item, task_id=owner)
    for caller in (owner, task_id(env)):
        outcome = env.service.process(item, task_id=caller)
        assert outcome.status == "BUSY" and outcome.result is None
        assert outcome.task_id == owner
    assert executor.call_count == 1 and env.processor.calls == ()


@pytest.mark.parametrize("failure", [RuntimeError("private provider token"), None])
def test_failure_or_invalid_result_is_saved_safely_and_never_retried(env, failure):
    item = PaperInput(title="Paper")
    executor = Mock(side_effect=failure, return_value={"invalid": "result"})
    service = PaperMemoryService(env.repository, processor=executor)
    for caller in (task_id(env), task_id(env)):
        with pytest.raises(
            ItemProcessingFailedError, match="^Paper processing failed\\.$"
        ):
            service.process(item, task_id=caller)
    assert executor.call_count == 1
    saved = env.service.list_items()[0]
    assert saved.status == "FAILED" and saved.processed_at is None
    assert saved.error.model_dump() == {
        "code": "ITEM_PROCESSING_FAILED",
        "message": "Paper processing failed.",
    }


@pytest.mark.parametrize("phase", ["claim", "success", "failure"])
def test_real_storage_write_failure_preserves_uncertainty_without_replay(env, phase):
    item = PaperInput(title="Paper")
    with sqlite3.connect(env.path) as connection:
        if phase == "claim":
            connection.execute(
                "CREATE TRIGGER fail BEFORE INSERT ON processed_items "
                "BEGIN SELECT RAISE(ABORT, 'private SQL details'); END"
            )
        else:
            connection.execute(
                "CREATE TRIGGER fail BEFORE UPDATE ON processed_items "
                "BEGIN SELECT RAISE(ABORT, 'private SQL details'); END"
            )

    def process(item):
        result = env.processor(item)
        if phase == "failure":
            raise RuntimeError("private processor failure")
        return result

    service = PaperMemoryService(env.repository, processor=process)
    with pytest.raises(TaskStorageError):
        service.process(item, task_id=task_id(env))
    if phase == "claim":
        assert env.processor.calls == () and service.list_items() == []
    else:
        assert env.processor.calls == (item,)
        assert service.list_items()[0].status == "PROCESSING"
        assert service.process(item, task_id=task_id(env)).status == "BUSY"
        assert env.processor.calls == (item,)


def test_commit_acknowledgement_loss_reads_saved_success_without_reprocessing(
    env, monkeypatch
):
    item = PaperInput(title="Paper")
    original_finish = env.repository.finish

    def lose_ack(*args, **kwargs):
        original_finish(*args, **kwargs)
        raise TaskStorageError("result acknowledgement lost")

    with monkeypatch.context() as patch:
        patch.setattr(env.repository, "finish", lose_ack)
        with pytest.raises(TaskStorageError):
            env.service.process(item, task_id=task_id(env))
    assert env.service.process(item, task_id=task_id(env)).status == "DUPLICATE"
    assert env.processor.calls == (item,)


def test_concurrent_tasks_observe_busy_then_duplicate_with_one_processing_effect(env):
    item = PaperInput(title="Paper")
    owners = [task_id(env) for _ in range(4)]
    entered, release = threading.Event(), threading.Event()

    def processor(item):
        result = env.processor(item)
        entered.set()
        assert release.wait(timeout=10)
        return result

    def service():
        return PaperMemoryService(SQLiteMemoryRepository(env.path), processor=processor)

    with ThreadPoolExecutor(max_workers=4) as pool:
        winner = pool.submit(service().process, item, task_id=owners[0])
        try:
            assert entered.wait(timeout=10)
            others = [
                pool.submit(service().process, item, task_id=owner)
                for owner in owners[1:]
            ]
            busy = [future.result(timeout=10) for future in others]
            assert all(outcome.status == "BUSY" for outcome in busy)
            assert all(outcome.task_id == owners[0] for outcome in busy)
        finally:
            release.set()
        assert winner.result(timeout=10).status == "PROCESSED"
    duplicate = env.service.process(item, task_id=owners[1])
    assert duplicate.status == "DUPLICATE" and duplicate.task_id == owners[0]
    assert env.processor.calls == (item,)


def test_claim_is_committed_before_processor_runs(env):
    item = PaperInput(title="Paper")

    def processor(item):
        observed = SQLiteMemoryRepository(env.path).get(
            "papers", normalize_paper(item).item_key
        )
        assert observed.status == "PROCESSING"
        return env.processor(item)

    assert (
        PaperMemoryService(env.repository, processor=processor)
        .process(item, task_id=task_id(env))
        .status
        == "PROCESSED"
    )


def test_claim_commit_acknowledgement_loss_never_authorizes_processing(
    env, monkeypatch
):
    item = PaperInput(title="Paper")

    class LostAcknowledgement(sqlite3.Connection):
        def commit(self):
            super().commit()
            raise sqlite3.OperationalError("claim acknowledgement lost")

    with monkeypatch.context() as patch:
        patch.setattr(
            env.repository,
            "_open",
            lambda: sqlite3.connect(
                env.path, isolation_level=None, factory=LostAcknowledgement
            ),
        )
        with pytest.raises(TaskStorageError):
            env.service.process(item, task_id=task_id(env))
    assert env.processor.calls == ()
    assert env.service.process(item, task_id=task_id(env)).status == "BUSY"
    assert env.processor.calls == ()


def test_processing_log_uses_digest_instead_of_url_path_or_query(env, caplog):
    import hashlib
    import logging

    item = PaperInput(
        title="Paper", url="https://example.org/private-path?token=private-token"
    )
    with caplog.at_level(logging.INFO, logger="agentos.memory.service"):
        outcome = env.service.process(item, task_id=task_id(env))
    expected = hashlib.sha256(outcome.item_key.encode("utf-8")).hexdigest()
    assert f"item_sha256={expected}" in caplog.text
    assert "private-token" not in caplog.text
    assert "private-path" not in caplog.text
    assert "https://example.org" not in caplog.text


def test_observation_logs_explain_reuse_busy_and_failure_with_original_owner(
    env, caplog
):
    item = PaperInput(
        title="private title", url="https://example.org/path?token=secret"
    )
    owner, follower = task_id(env), task_id(env)
    with caplog.at_level(logging.INFO, logger="agentos.memory.service"):
        first = env.service.process(item, task_id=owner)
        env.service.process(item, task_id=follower)
        busy_item = PaperInput(title="private busy title")
        uncertain = PaperMemoryService(
            env.repository,
            processor=Mock(side_effect=TaskStorageError("private error")),
        )
        with pytest.raises(TaskStorageError):
            uncertain.process(busy_item, task_id=owner)
        env.service.process(busy_item, task_id=follower)
        failed_item = PaperInput(title="private failed title")
        failing = PaperMemoryService(
            env.repository, processor=Mock(side_effect=RuntimeError("private error"))
        )
        with pytest.raises(ItemProcessingFailedError):
            failing.process(failed_item, task_id=owner)
        with pytest.raises(ItemProcessingFailedError):
            env.service.process(failed_item, task_id=follower)
    observations = [r for r in caplog.records if r.name == "agentos.memory.service"]
    assert [r.memory_event for r in observations] == [
        "CLAIMED",
        "PROCESSED",
        "DUPLICATE",
        "CLAIMED",
        "STORAGE_UNCERTAIN",
        "BUSY",
        "CLAIMED",
        "FAILED",
        "PREVIOUS_FAILURE",
    ]
    for record in observations:
        assert record.task_id in (str(owner), str(follower))
        assert len(record.item_sha256) == 64
        if record.memory_event in ("DUPLICATE", "BUSY", "PREVIOUS_FAILURE"):
            assert record.task_id == str(follower)
            assert record.owner_task_id == str(owner)
    duplicate = next(r for r in observations if r.memory_event == "DUPLICATE")
    assert duplicate.item_sha256 == hashlib.sha256(first.item_key.encode()).hexdigest()
    assert "secret" not in caplog.text
    assert "https://" not in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize("stage", ["claim", "processor", "finish"])
def test_storage_uncertainty_is_logged_without_claiming_processing_success(
    env, caplog, monkeypatch, stage
):
    item = PaperInput(title="private title")
    caller = task_id(env)

    def fail(*args, **kwargs):
        raise TaskStorageError("private dependency details")

    if stage == "processor":
        monkeypatch.setattr(env.service, "_processor", fail)
    else:
        monkeypatch.setattr(env.repository, stage, fail)
    with caplog.at_level(logging.INFO, logger="agentos.memory.service"):
        with pytest.raises(TaskStorageError):
            env.service.process(item, task_id=caller)
    observations = [r for r in caplog.records if r.name == "agentos.memory.service"]
    assert observations[-1].memory_event == "STORAGE_UNCERTAIN"
    assert observations[-1].task_id == str(caller)
    assert observations[-1].owner_task_id is None
    assert observations[-1].levelno == logging.WARNING
    assert all(r.memory_event != "PROCESSED" for r in observations)
    assert "private" not in caplog.text


@pytest.mark.parametrize("phase", ["claim", "success", "failure"])
@pytest.mark.parametrize("after_commit", [False, True])
def test_real_commit_faults_preserve_observed_state_without_replaying_processor(
    env, monkeypatch, fail_sqlite_commit, phase, after_commit
):
    item = PaperInput(title="Paper")
    owner, follower = task_id(env), task_id(env)
    original_open = env.repository._open

    def processor(item):
        result = env.processor(item)
        # The claim has committed. Fail only the subsequent outcome transaction.
        fail_sqlite_commit(env.repository, env.path, after_commit=after_commit)
        if phase == "failure":
            raise RuntimeError("private provider details")
        return result

    if phase == "claim":
        fail_sqlite_commit(env.repository, env.path, after_commit=after_commit)
    service = PaperMemoryService(env.repository, processor=processor)
    with pytest.raises(TaskStorageError):
        service.process(item, task_id=owner)
    monkeypatch.setattr(env.repository, "_open", original_open)
    record = env.repository.get("papers", normalize_paper(item).item_key)
    if phase == "claim":
        assert env.processor.calls == ()
        if not after_commit:
            assert record is None
            assert env.service.process(item, task_id=follower).status == "PROCESSED"
            assert env.processor.calls == (item,)
        else:
            assert record.status == "PROCESSING"
            assert env.service.process(item, task_id=follower).status == "BUSY"
            assert env.processor.calls == ()
        return
    assert env.processor.calls == (item,)
    if not after_commit:
        assert record.status == "PROCESSING"
        assert env.service.process(item, task_id=follower).status == "BUSY"
    elif phase == "success":
        assert record.status == "PROCESSED"
        assert env.service.process(item, task_id=follower).status == "DUPLICATE"
    else:
        assert record.status == "FAILED"
        with pytest.raises(ItemProcessingFailedError):
            env.service.process(item, task_id=follower)
    assert env.processor.calls == (item,)


def test_paper_scope_events_use_its_own_identity_when_audit_is_wired(env):
    audit = SQLiteAuditRepository(env.path)
    audit.initialize()
    service = PaperMemoryService(
        SQLiteMemoryRepository(env.path),
        tasks=env.tasks,
        processor=MockPaperProcessor(),
        audit=audit,
    )
    owner = task_id(env)
    service.process(PaperInput(title="Paper", doi="10.1234/demo"), task_id=owner)
    observer = task_id(env)
    service.process(PaperInput(title="Paper", doi="10.1234/demo"), task_id=observer)
    owner_events = audit.list_events(owner)
    assert [event.event_type.value for event in owner_events] == [
        "item_claimed",
        "item_processed",
    ]
    assert all(event.details.scope == "papers" for event in owner_events)
    observer_events = audit.list_events(observer)
    assert [event.event_type.value for event in observer_events] == [
        "duplicate_item_skipped"
    ]
    assert observer_events[0].details.owner_task_id == owner


def test_list_items_can_query_the_briefing_scope(env):
    owner = task_id(env)
    now = datetime.now(UTC)
    record = ProcessedItem(
        scope="paper_briefing:v1",
        item_key="doi:10.1234/zt.001",
        identity_kind="doi",
        normalized_identity="10.1234/zt.001",
        task_id=owner,
        status="PROCESSING",
        created_at=now,
        updated_at=now,
    )
    env.repository.claim(record)
    env.repository.finish(
        "paper_briefing:v1",
        record.item_key,
        task_id=owner,
        status="PROCESSED",
        updated_at=now,
        result=PaperSummary(
            item_key=record.item_key, title="Security", summary="Safe summary"
        ),
    )
    assert [
        item.item_key for item in env.service.list_items(scope="paper_briefing:v1")
    ] == [record.item_key]
    assert env.service.list_items() == []
