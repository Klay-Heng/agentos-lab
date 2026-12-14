"""Real transaction failures and concurrent budget claims preserve saved facts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentos.contracts import TaskResumeConflictError, TaskStorageError
from agentos.models import (
    PaperResearchInput,
    ResearchModelCall,
    RetrievalManifest,
    Task,
)
from agentos.research.contracts import ResearchFailure, digest
from agentos.research.service import research_id
from agentos.research.sources import FakePaperSource
from agentos.research.storage import ResearchRepository
from agentos.storage import SQLiteAuditRepository, SQLiteTaskRepository


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "business.sqlite3"
    tasks = SQLiteTaskRepository(path)
    tasks.initialize()
    audit = SQLiteAuditRepository(path)
    audit.initialize()
    repository = ResearchRepository(path)
    repository.initialize()
    request = PaperResearchInput(
        subscription_id="demo", recipient="owner@example.org", keywords=["security"]
    )

    def make_task():
        now = datetime.now(UTC)
        return tasks.create(
            Task(
                task_id=uuid4(),
                thread_id=uuid4(),
                task_type="paper_research",
                input=request,
                status="RUNNING",
                created_at=now,
                updated_at=now,
            )
        )

    return SimpleNamespace(
        path=path,
        tasks=tasks,
        audit=audit,
        repository=repository,
        request=request,
        make_task=make_task,
    )


def call_for(task, *, provider="deepseek"):
    key = "arxiv:2601.00001"
    return ResearchModelCall(
        call_id=research_id(task.task_id, "analysis:" + key),
        task_id=task.task_id,
        paper_key=key,
        input_digest=digest("abstract"),
        config_digest=digest("config"),
        provider=provider,
        model="test-model",
        status="STARTED",
        created_at=datetime.now(UTC),
    )


def test_daily_budget_is_reserved_atomically_under_concurrent_submissions(env):
    tasks = [env.make_task(), env.make_task()]

    def reserve(task):
        try:
            env.repository.start_call(call_for(task), daily_limit=1, task_limit=1)
            return "ACQUIRED"
        except ResearchFailure as failure:
            return failure.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(reserve, tasks))
    assert sorted(outcomes) == ["ACQUIRED", "BUDGET_EXHAUSTED"]
    with closing(env.repository._open()) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM research_model_calls").fetchone()[
                0
            ]
            == 1
        )


def test_unknown_call_keeps_budget_and_cannot_be_reserved_again(env):
    task = env.make_task()
    call = call_for(task)
    env.repository.start_call(call, daily_limit=1, task_limit=1)
    env.repository.fail(
        task.task_id, call.paper_key, ResearchFailure("OUTCOME_UNKNOWN"), call.call_id
    )
    report = env.repository.report(task.task_id)
    assert report["model_calls"][0]["status"] == "OUTCOME_UNKNOWN"
    assert report["model_calls"][0]["usage"] is None
    assert report["failures"][0]["reason_code"] == "OUTCOME_UNKNOWN"
    with pytest.raises(ResearchFailure, match="ITEM_BLOCKED"):
        env.repository.start_call(call, daily_limit=1, task_limit=1)
    with pytest.raises(ResearchFailure, match="BUDGET_EXHAUSTED"):
        env.repository.start_call(
            call_for(env.make_task()), daily_limit=1, task_limit=1
        )


def test_simulation_cannot_consume_real_subscription_claims(env):
    first, second = env.make_task(), env.make_task()
    assert (
        env.repository.claim(
            env.request, "arxiv:2601.00001", first.task_id, simulation=True
        )
        == "ACQUIRED"
    )
    assert (
        env.repository.claim(
            env.request, "arxiv:2601.00001", second.task_id, simulation=False
        )
        == "ACQUIRED"
    )


@pytest.mark.parametrize("after_commit", [False, True])
def test_manifest_and_audit_have_one_commit_boundary(
    env, fail_sqlite_commit, after_commit
):
    task = env.make_task()
    now = datetime.now(UTC)
    query, papers, total = FakePaperSource().search(
        env.request, now - timedelta(days=1), now, deadline=float("inf")
    )
    manifest = RetrievalManifest(
        manifest_id=research_id(task.task_id, "manifest"),
        task_id=task.task_id,
        source="fake",
        request_digest=digest(env.request),
        start_at=now - timedelta(days=1),
        end_at=now,
        retrieved_at=now,
        deadline_at=now + timedelta(seconds=120),
        query=query,
        papers=papers,
        total_results=total,
        truncated=False,
    )
    original = env.repository._open
    failure = fail_sqlite_commit(env.repository, env.path, after_commit=after_commit)
    with pytest.raises(TaskStorageError):
        env.repository.save("manifest", manifest.manifest_id, task.task_id, manifest)
    # Read using a normal connection after the uncertain commit acknowledgement.
    env.repository._open = original
    saved = env.repository.get("manifest", manifest.manifest_id)
    events = env.audit.list_events(task.task_id, event_type="research_manifest_saved")
    assert (saved is not None) == after_commit
    assert len(events) == int(after_commit)
    if saved:
        assert saved == manifest and events[0].details.research_digest == digest(saved)
    assert failure is not None


def test_schema_initialization_is_repeatable_and_preserves_existing_rows(env):
    task = env.make_task()
    env.repository.start_call(call_for(task), daily_limit=1, task_limit=1)
    before = env.repository.report(task.task_id)
    env.repository.initialize()
    env.repository.initialize()
    assert env.repository.report(task.task_id) == before


@pytest.mark.parametrize("after_commit", [False, True])
def test_claim_budget_and_audit_share_one_commit_boundary(
    env, fail_sqlite_commit, after_commit
):
    task = env.make_task()
    call = call_for(task)
    original = env.repository._open
    fail_sqlite_commit(env.repository, env.path, after_commit=after_commit)
    with pytest.raises(TaskStorageError):
        env.repository.claim_and_start(
            env.request,
            call.paper_key,
            task.task_id,
            call,
            daily_limit=1,
            task_limit=1,
        )
    env.repository._open = original
    report = env.repository.report(task.task_id)
    assert len(report["items"]) == len(report["model_calls"]) == int(after_commit)
    assert len(env.audit.list_events(task.task_id)) == 2 * int(after_commit)
    if after_commit:
        assert report["items"][0]["status"] == "PROCESSING"
        assert report["model_calls"][0]["status"] == "STARTED"

    # An unacknowledged successful commit stays blocked, never reset/replayed.
    later = env.make_task()
    if after_commit:
        with pytest.raises(ResearchFailure, match="ITEM_BLOCKED"):
            env.repository.claim_and_start(
                env.request,
                call.paper_key,
                later.task_id,
                call_for(later),
                daily_limit=2,
                task_limit=1,
            )
    else:
        assert (
            env.repository.claim_and_start(
                env.request,
                call.paper_key,
                later.task_id,
                call_for(later),
                daily_limit=1,
                task_limit=1,
            )
            == "ACQUIRED"
        )


@pytest.mark.parametrize("mismatch", ["task_id", "paper_key", "simulation"])
def test_atomic_reservation_rejects_mismatched_call_before_writes(env, mismatch):
    task = env.make_task()
    call = call_for(task)
    changes = {"task_id": uuid4(), "paper_key": "arxiv:2601.00002"}
    if mismatch in changes:
        call = call.model_copy(update={mismatch: changes[mismatch]})
    with pytest.raises(TaskResumeConflictError):
        env.repository.claim_and_start(
            env.request,
            "arxiv:2601.00001",
            task.task_id,
            call,
            daily_limit=1,
            task_limit=1,
            simulation=mismatch == "simulation",
        )
    report = env.repository.report(task.task_id)
    assert report["items"] == report["model_calls"] == []
    assert env.audit.list_events(task.task_id) == []


@pytest.mark.parametrize("limit", ["daily", "task", "active"])
def test_budget_denial_rolls_back_claim_and_its_audit(env, limit):
    previous = env.make_task()
    existing = call_for(previous)
    env.repository.start_call(existing, daily_limit=1, task_limit=1)
    if limit != "active":
        env.repository.fail(
            previous.task_id,
            existing.paper_key,
            ResearchFailure("MODEL_UNAVAILABLE"),
            existing.call_id,
        )
    task = previous if limit == "task" else env.make_task()
    key = "arxiv:2601.00002"
    call = call_for(task).model_copy(update={"call_id": uuid4(), "paper_key": key})
    before = env.repository.report(task.task_id)
    events = env.audit.list_events(task.task_id)
    with pytest.raises(ResearchFailure, match="BUDGET_EXHAUSTED"):
        env.repository.claim_and_start(
            env.request,
            key,
            task.task_id,
            call,
            daily_limit=1 if limit == "daily" else 2,
            task_limit=1,
        )
    assert env.repository.report(task.task_id) == before
    assert env.audit.list_events(task.task_id) == events
