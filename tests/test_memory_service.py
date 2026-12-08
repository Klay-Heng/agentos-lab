"""Cross-task processing rules and independent evidence of processing effects."""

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
from agentos.models import PaperInput, Task
from agentos.storage import SQLiteMemoryRepository, SQLiteTaskRepository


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
