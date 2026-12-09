"""Deterministic summaries, mail content and briefing preparation semantics."""

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentos.contracts import TaskStorageError
from agentos.memory.briefing import build_mail, select_papers, summarize_paper
from agentos.memory.briefing_service import BriefingMemoryService, BriefingService
from agentos.memory.identity import normalize_paper
from agentos.memory.paper_samples import load_briefing_dataset
from agentos.models import (
    BriefingStats,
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


def stats(**changes):
    values = dict(fetched=1, matched=1, filtered=0, processed=1, duplicates=0, busy=0)
    values.update(changes)
    return BriefingStats(**values)


def test_summary_uses_title_and_abstract_not_title_alone():
    paper = PaperInput(title="Security A", abstract="Controls and review.")
    summary = summarize_paper(paper)
    assert summary == PaperSummary(
        item_key=normalize_paper(paper).item_key,
        title="Security A",
        summary="Security A. Abstract: Controls and review.",
    )


def test_summary_normalizes_whitespace_deterministically():
    paper = PaperInput(title="  Security   A  ", abstract="Controls\n\tand   review.  ")
    assert summarize_paper(paper).summary == (
        "Security A. Abstract: Controls and review."
    )


def test_summary_without_abstract_is_explicit_about_offline_generation():
    summary = summarize_paper(PaperInput(title="Offline Security Note"))
    assert "Offline record without an abstract" in summary.summary
    assert summary.summary.startswith("Offline Security Note.")


def test_summary_truncates_to_the_declared_bound_with_a_visible_marker():
    paper = PaperInput(title="T" * 1990, abstract="x" * 2000)
    summary = summarize_paper(paper)
    assert len(summary.summary) == 4000
    assert summary.summary.endswith("…")


def test_mail_contains_every_prepared_summary_once_and_stays_within_bounds():
    papers = [
        PaperInput(
            title=f"Security {index} " + "t" * 1985,
            abstract="y" * 2000,
        )
        for index in range(20)
    ]
    summaries = tuple(summarize_paper(paper) for paper in papers)
    mail = build_mail(
        "owner@example.org",
        summaries,
        stats(fetched=20, matched=20, processed=20),
    )
    assert mail.subject == "Daily security briefing: 20 new paper(s)"
    assert mail.recipient == "owner@example.org"
    assert len(mail.body) <= 100000
    for index, summary in enumerate(summaries, 1):
        assert mail.body.count(summary.summary) == 1
        assert f"{index}. " in mail.body
    assert "New papers: 20" in mail.body


def test_mail_rejects_an_empty_summary_list():
    with pytest.raises(ValueError, match="summary"):
        build_mail(
            "owner@example.org",
            (),
            stats(fetched=0, matched=0, processed=0),
        )


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "business.sqlite3"
    tasks = SQLiteTaskRepository(path)
    tasks.initialize()
    audit = SQLiteAuditRepository(path)
    audit.initialize()
    repository = SQLiteMemoryRepository(path)
    repository.initialize()
    memory = BriefingMemoryService(repository, tasks=tasks, audit=audit)
    return SimpleNamespace(
        path=path,
        tasks=tasks,
        audit=audit,
        repository=repository,
        memory=memory,
        service=BriefingService(memory, tasks=tasks, audit=audit),
    )


def make_task(env, **changes):
    now = datetime.now(UTC)
    return env.tasks.create(
        Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type="paper_briefing",
            status="RUNNING",
            input=demo_request(**changes),
            created_at=now,
            updated_at=now,
        )
    )


def demo_request(**changes):
    return PaperBriefingInput(**{"recipient": "owner@example.org", **changes})


def test_first_demo_preparation_freezes_four_summaries_and_one_mail(env):
    task = make_task(env)
    prepared = env.service.prepare(demo_request(), task_id=task.task_id)
    assert prepared.stats == BriefingStats(
        fetched=9, matched=6, filtered=3, processed=4, duplicates=2, busy=0
    )
    assert len(prepared.summaries) == 4
    assert len({summary.item_key for summary in prepared.summaries}) == 4
    assert prepared.mail is not None
    assert prepared.mail.recipient == "owner@example.org"
    assert prepared.mail.subject == "Daily security briefing: 4 new paper(s)"
    for summary in prepared.summaries:
        assert prepared.mail.body.count(summary.summary) == 1
    events = env.audit.list_events(task.task_id)
    assert [event.event_type.value for event in events].count("item_processed") == 4
    assert events[-1].event_type.value == "briefing_prepared"
    assert events[-1].details.stats == prepared.stats


def test_second_task_sees_only_duplicates_and_prepares_no_mail(env):
    first = make_task(env)
    env.service.prepare(demo_request(), task_id=first.task_id)
    observer = make_task(env)
    prepared = env.service.prepare(demo_request(), task_id=observer.task_id)
    assert prepared.stats == BriefingStats(
        fetched=9, matched=6, filtered=3, processed=0, duplicates=6, busy=0
    )
    assert prepared.summaries == ()
    assert prepared.mail is None
    events = env.audit.list_events(observer.task_id)
    types = [event.event_type.value for event in events]
    assert types.count("duplicate_item_skipped") == 4
    assert types[-1] == "briefing_skipped"
    assert events[-1].details.reason_code == "NO_NEW_ITEMS"


def test_empty_dataset_reports_no_matches_without_mail(env):
    task = make_task(env, dataset="security_empty")
    prepared = env.service.prepare(
        demo_request(dataset="security_empty"), task_id=task.task_id
    )
    assert prepared.stats == BriefingStats(
        fetched=2, matched=0, filtered=2, processed=0, duplicates=0, busy=0
    )
    assert prepared.mail is None
    events = env.audit.list_events(task.task_id)
    assert events[-1].event_type.value == "briefing_skipped"
    assert events[-1].details.reason_code == "NO_MATCHES"


def test_busy_items_are_counted_and_only_busy_skips_the_briefing(env):
    owner = make_task(env)
    now = datetime.now(UTC)
    selection = select_papers(
        load_briefing_dataset("security_demo"),
        ("security", "cybersecurity", "privacy"),
        max_papers=10,
    )
    for item in selection.selected:
        identity = normalize_paper(item)
        env.repository.claim(
            ProcessedItem(
                scope="paper_briefing:v1",
                item_key=identity.item_key,
                identity_kind=identity.kind,
                normalized_identity=identity.normalized_identity,
                task_id=owner.task_id,
                status="PROCESSING",
                created_at=now,
                updated_at=now,
            )
        )
    observer = make_task(env)
    prepared = env.service.prepare(demo_request(), task_id=observer.task_id)
    assert prepared.stats == BriefingStats(
        fetched=9, matched=6, filtered=3, processed=0, duplicates=2, busy=4
    )
    assert prepared.mail is None
    events = env.audit.list_events(observer.task_id)
    assert [event.event_type.value for event in events].count("item_busy") == 4
    assert events[-1].details.reason_code == "BUSY"


def test_partial_busy_briefing_keeps_only_processed_summaries(env):
    owner = make_task(env)
    now = datetime.now(UTC)
    env.repository.claim(
        ProcessedItem(
            scope="paper_briefing:v1",
            item_key="doi:10.1234/zt.001",
            identity_kind="doi",
            normalized_identity="10.1234/zt.001",
            task_id=owner.task_id,
            status="PROCESSING",
            created_at=now,
            updated_at=now,
        )
    )
    task = make_task(env)
    prepared = env.service.prepare(demo_request(), task_id=task.task_id)
    assert prepared.stats == BriefingStats(
        fetched=9, matched=6, filtered=3, processed=3, duplicates=2, busy=1
    )
    assert len(prepared.summaries) == 3
    assert prepared.mail is not None
    assert "Busy items: 1" in prepared.mail.body


def test_same_task_reentry_reuses_prepared_summaries_with_one_event(env):
    task = make_task(env)
    first = env.service.prepare(demo_request(), task_id=task.task_id)
    second = env.service.prepare(demo_request(), task_id=task.task_id)
    assert second.stats == first.stats
    assert second.summaries == first.summaries
    assert second.mail == first.mail
    types = [event.event_type.value for event in env.audit.list_events(task.task_id)]
    assert types.count("briefing_prepared") == 1
    assert types.count("item_processed") == 4


def test_briefing_audit_failure_propagates_without_faking_mail(env):
    memory_without_audit = BriefingMemoryService(env.repository, tasks=env.tasks)
    service = BriefingService(memory_without_audit, tasks=env.tasks, audit=env.audit)
    with sqlite3.connect(env.path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END;"
        )
        connection.commit()
    task = make_task(env)
    with pytest.raises(TaskStorageError):
        service.prepare(demo_request(), task_id=task.task_id)
    assert len(env.repository.list(scope="paper_briefing:v1")) == 4
    assert env.audit.list_events(task.task_id) == []
