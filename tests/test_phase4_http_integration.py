"""Phase 4 acceptance over HTTP with the real graph, scheduler and both stores.

tests/test_phase4_api.py covers routing and status mapping with contract doubles.
This module drives the P4-04 endpoints against the real lifespan, LangGraph
graphs, APScheduler, business database and checkpoint database, so it asserts
the HTTP contract together with persisted facts, audit timelines and the
independent summary/mail call records.
"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.main import create_app
from agentos.memory.samples import demo_memory_input
from agentos.models import ProcessedItem, Task, TaskStatus

ANCHOR = datetime(2026, 1, 1, tzinfo=UTC)
RECIPIENT = "owner@example.org"
DECIDER = "reviewer@example.org"


def settings_for(tmp_path, *, scheduler_enabled=False):
    return Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=scheduler_enabled,
        _env_file=None,
    )


@pytest.fixture
def settings(tmp_path):
    return settings_for(tmp_path)


@pytest.fixture
def env(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        yield SimpleNamespace(
            app=app, client=client, settings=settings, db=settings.task_database_path
        )
    assert not hasattr(app.state, "audit_service")
    assert not hasattr(app.state, "approval_preview_service")


def briefing_request(dataset="security_demo", **changes):
    return {
        "task_type": "paper_briefing",
        "input": {"recipient": RECIPIENT, "dataset": dataset, **changes},
    }


def create_briefing(env, dataset="security_demo", **changes):
    response = env.client.post(
        "/api/v1/tasks", json=briefing_request(dataset, **changes)
    )
    assert response.status_code == 201, response.text
    return response.json()


def memory_request():
    return {
        "task_type": "demo_memory",
        "input": demo_memory_input().model_dump(mode="json"),
    }


def approvals_for(env, task_id):
    response = env.client.get("/api/v1/approvals", params={"task_id": task_id})
    assert response.status_code == 200, response.text
    return response.json()


def preview_for(env, approval_id):
    return env.client.get(f"/api/v1/approvals/{approval_id}/preview")


def decide(env, approval_id, decision="APPROVED"):
    return env.client.post(
        f"/api/v1/approvals/{approval_id}/decision",
        json={
            "decision": decision,
            "decision_by": DECIDER,
            "reason": "Owner declined" if decision == "REJECTED" else None,
        },
    )


def resume(env, task_id, approval_id):
    return env.client.post(
        f"/api/v1/tasks/{task_id}/resume", json={"approval_id": approval_id}
    )


def timeline(env, task_id):
    """Read every event through the bounded HTTP pages, never the service."""
    items = []
    cursor = 0
    while True:
        page = env.client.get(
            f"/api/v1/tasks/{task_id}/events",
            params={"after_seq": str(cursor), "limit": "100"},
        )
        assert page.status_code == 200, page.text
        body = page.json()
        items.extend(body["items"])
        if not body["items"]:
            assert body["next_after_seq"] == cursor
            return items
        assert body["next_after_seq"] == body["items"][-1]["seq"]
        cursor = body["next_after_seq"]


def kinds(items):
    return [item["event_type"] for item in items]


def processed(env, **params):
    response = env.client.get("/api/v1/processed-items", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def counts(env, *tables):
    with closing(sqlite3.connect(env.db)) as connection:
        return tuple(
            connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        )


def fail_event(env, event_type):
    with closing(sqlite3.connect(env.db)) as connection:
        connection.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events "
            f"WHEN NEW.event_type = '{event_type}' "
            "BEGIN SELECT RAISE(ABORT, 'private audit failure'); END"
        )
        connection.commit()


def drop_triggers(env):
    with closing(sqlite3.connect(env.db)) as connection:
        for name in ("fail_audit", "fail_result"):
            connection.execute(f"DROP TRIGGER IF EXISTS {name}")
        connection.commit()


def raw_events(items):
    return " ".join(str(item) for item in items)


# --- Offline briefing main path -------------------------------------------


def test_waiting_timeline_explains_the_briefing_without_sending(env):
    waiting = create_briefing(env)
    task_id = waiting["task_id"]

    assert waiting["status"] == "WAITING_APPROVAL"
    assert waiting["result"] is None
    assert len(env.app.state.summary_processor.calls) == 4
    assert env.app.state.mail_executor.calls == ()

    items = timeline(env, task_id)
    assert kinds(items) == [
        "task_created",
        "task_started",
        "item_claimed",
        "item_processed",
        "duplicate_item_skipped",
        "item_claimed",
        "item_processed",
        "duplicate_item_skipped",
        "item_claimed",
        "item_processed",
        "item_claimed",
        "item_processed",
        "briefing_prepared",
        "tool_policy_confirmation_required",
        "approval_requested",
        "workflow_interrupted",
    ]
    assert [item["seq"] for item in items] == sorted({item["seq"] for item in items})
    assert all(item["task_id"] == task_id for item in items)
    assert all(item["thread_id"] == waiting["thread_id"] for item in items)

    prepared = next(item for item in items if item["event_type"] == "briefing_prepared")
    assert prepared["actor"] == "workflow"
    assert prepared["details"]["stats"] == {
        "fetched": 9,
        "matched": 6,
        "filtered": 3,
        "processed": 4,
        "duplicates": 2,
        "busy": 0,
    }
    assert prepared["details"]["prepared_digest"]

    claimed = [item for item in items if item["event_type"] == "item_claimed"]
    assert {item["details"]["scope"] for item in claimed} == {"paper_briefing:v1"}
    assert {item["details"]["owner_task_id"] for item in claimed} == {task_id}
    assert all(item["details"]["item_sha256"] for item in claimed)

    interrupted = items[-1]
    approval = approvals_for(env, task_id)[0]
    assert interrupted["approval_id"] == approval["approval_id"]
    assert interrupted["operation_id"] == approval["operation_id"]
    assert interrupted["details"]["next_status"] == "WAITING_APPROVAL"

    summaries = processed(env, scope="paper_briefing:v1")
    assert len(summaries) == 4
    assert {item["status"] for item in summaries} == {"PROCESSED"}
    assert {item["task_id"] for item in summaries} == {task_id}
    assert all(item["result"]["summary"] for item in summaries)

    # The frozen mail is readable only through the preview, before any decision.
    preview = preview_for(env, approval["approval_id"])
    assert preview.status_code == 200, preview.text
    arguments = preview.json()["arguments"]
    assert arguments["recipient"] == RECIPIENT
    assert arguments["subject"]
    assert all(summary["result"]["title"] in arguments["body"] for summary in summaries)
    assert preview.json()["request_digest"] == approval["request_digest"]

    text = raw_events(items)
    assert RECIPIENT not in text
    assert arguments["subject"] not in text
    assert arguments["body"] not in text


def test_reading_events_and_preview_never_changes_facts_or_appends_events(env):
    waiting = create_briefing(env)
    approval = approvals_for(env, waiting["task_id"])[0]
    before = timeline(env, waiting["task_id"])
    audit_rows = counts(env, "audit_events", "tool_operations", "approvals")

    for _ in range(3):
        assert timeline(env, waiting["task_id"]) == before
        assert preview_for(env, approval["approval_id"]).status_code == 200
        assert processed(env, scope="paper_briefing:v1")

    assert timeline(env, waiting["task_id"]) == before
    assert counts(env, "audit_events", "tool_operations", "approvals") == audit_rows
    assert env.client.get(f"/api/v1/tasks/{waiting['task_id']}").json() == waiting
    assert env.app.state.mail_executor.calls == ()
    assert len(env.app.state.summary_processor.calls) == 4


# --- Approval, resume and rejection --------------------------------------


def test_preview_matches_the_single_send_and_the_saved_result(env):
    waiting = create_briefing(env)
    approval = approvals_for(env, waiting["task_id"])[0]
    frozen = preview_for(env, approval["approval_id"]).json()["arguments"]

    # An undecided approval cannot send, and a decision alone does not send.
    assert resume(env, waiting["task_id"], approval["approval_id"]).status_code == 409
    assert decide(env, approval["approval_id"]).status_code == 200
    assert env.app.state.mail_executor.calls == ()

    finished = resume(env, waiting["task_id"], approval["approval_id"])
    assert finished.status_code == 200, finished.text
    body = finished.json()
    assert body["task_id"] == waiting["task_id"]
    assert body["thread_id"] == waiting["thread_id"]
    assert body["status"] == "SUCCEEDED"
    assert body["result"]["status"] == "MOCK_SENT"
    assert body["result"]["executed"] is True
    assert body["result"]["receipt"]["mock"] is True
    assert body["result"]["prepared"]["mail"] == frozen
    assert body["result"]["approval_id"] == approval["approval_id"]

    calls = env.app.state.mail_executor.calls
    assert len(calls) == 1
    assert calls[0].arguments.model_dump(mode="json") == frozen
    assert len(env.app.state.summary_processor.calls) == 4

    # The task detail and the preview keep returning the same frozen parameters.
    detail = env.client.get(f"/api/v1/tasks/{waiting['task_id']}").json()
    assert detail["result"]["prepared"]["mail"] == frozen
    assert preview_for(env, approval["approval_id"]).json()["arguments"] == frozen
    decided = approvals_for(env, waiting["task_id"])
    assert len(decided) == 1
    assert decided[0]["approval_id"] == approval["approval_id"]
    assert decided[0]["status"] == "APPROVED"
    assert decided[0]["decision_by"] == DECIDER
    assert "arguments" not in decided[0]

    items = timeline(env, waiting["task_id"])
    assert kinds(items).count("approval_approved") == 1
    assert kinds(items).count("tool_operation_started") == 1
    assert kinds(items).count("tool_operation_succeeded") == 1
    assert kinds(items).count("workflow_resumed") == 1
    assert kinds(items).count("task_succeeded") == 1
    assert "task_started" in kinds(items)
    succeeded = next(item for item in items if item["event_type"] == "task_succeeded")
    assert succeeded["details"]["previous_status"] == "RUNNING"
    resumed = next(item for item in items if item["event_type"] == "workflow_resumed")
    assert resumed["approval_id"] == approval["approval_id"]
    assert resumed["details"]["previous_status"] == "READY"

    # A repeated resume is refused and never sends again.
    assert resume(env, waiting["task_id"], approval["approval_id"]).status_code == 409
    assert len(env.app.state.mail_executor.calls) == 1
    assert timeline(env, waiting["task_id"]) == items

    text = raw_events(items)
    assert RECIPIENT not in text and DECIDER not in text
    assert frozen["subject"] not in text and frozen["body"] not in text


def test_rejection_keeps_summaries_and_never_sends(env):
    waiting = create_briefing(env, "security_rejected")
    approval = approvals_for(env, waiting["task_id"])[0]
    frozen = preview_for(env, approval["approval_id"]).json()["arguments"]

    assert decide(env, approval["approval_id"], "REJECTED").status_code == 200
    finished = resume(env, waiting["task_id"], approval["approval_id"])
    assert finished.status_code == 200, finished.text
    result = finished.json()["result"]
    assert result["status"] == "REJECTED"
    assert result["executed"] is False
    assert result["receipt"] is None
    assert result["reason"]
    assert result["prepared"]["mail"] == frozen
    assert env.app.state.mail_executor.calls == ()
    assert len(env.app.state.summary_processor.calls) == 3

    items = timeline(env, waiting["task_id"])
    assert kinds(items).count("approval_rejected") == 1
    assert kinds(items).count("task_succeeded") == 1
    assert not any(kind.startswith("tool_operation_") for kind in kinds(items))
    rejected = next(item for item in items if item["event_type"] == "approval_rejected")
    assert rejected["details"]["reason_code"] == "REJECTED"
    assert rejected["details"]["decision_by_sha256"]
    assert DECIDER not in raw_events(items)

    # PROCESSED means the summary was saved; a rejection never reverts or resends.
    assert len(processed(env, scope="paper_briefing:v1")) == 3
    again = create_briefing(env, "security_rejected")
    assert again["result"]["status"] == "NO_NEW_ITEMS"
    assert again["result"]["prepared"]["mail"] is None
    assert len(env.app.state.summary_processor.calls) == 3
    assert env.app.state.mail_executor.calls == ()


def test_no_new_items_explains_why_nothing_was_sent(env):
    first = create_briefing(env)
    assert first["status"] == "WAITING_APPROVAL"

    repeated = create_briefing(env)
    assert repeated["status"] == "SUCCEEDED"
    assert repeated["result"]["status"] == "NO_NEW_ITEMS"
    assert repeated["result"]["prepared"]["mail"] is None
    assert repeated["result"]["prepared"]["stats"]["duplicates"] == 6
    assert approvals_for(env, repeated["task_id"]) == []
    assert len(env.app.state.summary_processor.calls) == 4

    items = timeline(env, repeated["task_id"])
    assert kinds(items) == [
        "task_created",
        "task_started",
        "duplicate_item_skipped",
        "duplicate_item_skipped",
        "duplicate_item_skipped",
        "duplicate_item_skipped",
        "briefing_skipped",
        "task_succeeded",
    ]
    skipped = next(item for item in items if item["event_type"] == "briefing_skipped")
    assert skipped["details"]["reason_code"] == "NO_NEW_ITEMS"
    assert skipped["details"]["stats"]["processed"] == 0
    # Every duplicate points back to the task that actually summarized the paper.
    owners = {
        item["details"]["owner_task_id"]
        for item in items
        if item["event_type"] == "duplicate_item_skipped"
    }
    assert owners == {first["task_id"]}
    assert not any(kind.startswith("tool_") for kind in kinds(items))

    empty = create_briefing(env, "security_empty")
    assert empty["result"]["status"] == "NO_NEW_ITEMS"
    empty_events = timeline(env, empty["task_id"])
    assert kinds(empty_events) == [
        "task_created",
        "task_started",
        "briefing_skipped",
        "task_succeeded",
    ]
    reason = next(
        item["details"]["reason_code"]
        for item in empty_events
        if item["event_type"] == "briefing_skipped"
    )
    assert reason == "NO_MATCHES"
    assert len(env.app.state.summary_processor.calls) == 4
    assert env.app.state.mail_executor.calls == ()


def test_preview_reports_unknown_and_legacy_approvals_over_http(env):
    legacy = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "demo_tool",
            "input": {"tool_name": "mock_notify", "text": "hi"},
        },
    ).json()
    legacy_approval = approvals_for(env, legacy["task_id"])[0]

    unknown = preview_for(env, str(uuid4()))
    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "Approval not found"}

    refused = preview_for(env, legacy_approval["approval_id"])
    assert refused.status_code == 409
    assert refused.json() == {"detail": "This approval has no mail preview"}
    assert "arguments" not in approvals_for(env, legacy["task_id"])[0]

    assert preview_for(env, "not-a-uuid").status_code == 422
    assert env.app.state.tool_executor.calls == ()
    assert env.app.state.mail_executor.calls == ()


# --- Triggers, cross-task deduplication and scopes ------------------------


def test_slot_competition_and_cross_task_deduplication_keep_one_story(env):
    client = env.client
    plan = client.post(
        "/api/v1/schedules",
        json={
            "task_request": briefing_request(),
            "interval_seconds": 600,
            "start_at": ANCHOR.isoformat(),
            "enabled": True,
        },
    )
    assert plan.status_code == 201, plan.text
    schedule_id = plan.json()["schedule_id"]

    first = client.post(
        f"/api/v1/schedules/{schedule_id}/fire",
        json={"scheduled_for": ANCHOR.isoformat()},
    )
    same_slot = client.post(
        f"/api/v1/schedules/{schedule_id}/fire",
        json={"scheduled_for": ANCHOR.isoformat()},
    )
    next_slot = client.post(
        f"/api/v1/schedules/{schedule_id}/fire",
        json={"scheduled_for": (ANCHOR + timedelta(seconds=600)).isoformat()},
    )

    assert first.status_code == 201
    assert same_slot.status_code == 200 and same_slot.json()["duplicate"] is True
    assert next_slot.status_code == 201
    first_task = first.json()["task"]
    next_task = next_slot.json()["task"]
    assert same_slot.json()["task"]["task_id"] == first_task["task_id"]
    assert next_task["task_id"] != first_task["task_id"]
    assert first_task["status"] == "WAITING_APPROVAL"
    assert next_task["result"]["status"] == "NO_NEW_ITEMS"
    assert len(env.app.state.summary_processor.calls) == 4
    assert env.app.state.mail_executor.calls == ()

    first_events = timeline(env, first_task["task_id"])
    accepted = next(
        item for item in first_events if item["event_type"] == "trigger_accepted"
    )
    created = next(
        item for item in first_events if item["event_type"] == "task_created"
    )
    assert accepted["trigger_id"] == first.json()["trigger_id"]
    assert accepted["schedule_id"] == schedule_id
    assert accepted["details"]["source"] == "manual"
    assert created["trigger_id"] == accepted["trigger_id"]
    # Reading the same slot again never appends a second acceptance or task.
    assert kinds(first_events).count("trigger_accepted") == 1
    assert kinds(first_events).count("task_created") == 1
    assert counts(env, "tasks", "triggers") == (2, 2)

    next_events = timeline(env, next_task["task_id"])
    assert kinds(next_events).count("task_created") == 1
    owners = {
        item["details"]["owner_task_id"]
        for item in next_events
        if item["event_type"] == "duplicate_item_skipped"
    }
    assert owners == {first_task["task_id"]}
    assert len(processed(env, scope="paper_briefing:v1")) == 4


def test_memory_scopes_stay_isolated_and_queryable_over_http(env):
    papers = env.client.post("/api/v1/tasks", json=memory_request()).json()
    briefing = create_briefing(env)

    assert papers["result"]["processed"] == 4
    assert briefing["status"] == "WAITING_APPROVAL"
    assert len(env.app.state.paper_processor.calls) == 4
    assert len(env.app.state.summary_processor.calls) == 4

    legacy = processed(env)
    assert {item["scope"] for item in legacy} == {"papers"}
    assert {item["task_id"] for item in legacy} == {papers["task_id"]}
    assert all("text" in item["result"] for item in legacy)

    summaries = processed(env, scope="paper_briefing:v1")
    assert {item["scope"] for item in summaries} == {"paper_briefing:v1"}
    assert {item["task_id"] for item in summaries} == {briefing["task_id"]}
    assert all("summary" in item["result"] for item in summaries)

    # The two scopes are filtered independently, including by item_key and status.
    key = summaries[0]["item_key"]
    assert processed(env, scope="paper_briefing:v1", item_key=key) == [summaries[0]]
    assert processed(env, item_key=key) == []
    assert processed(env, scope="paper_briefing:v1", status="PROCESSING") == []
    assert processed(env, scope="paper_briefing:v1", status="FAILED") == []
    assert (
        env.client.get(
            "/api/v1/processed-items", params={"scope": "paper_briefing:v2"}
        ).status_code
        == 422
    )
    assert counts(env, "processed_items") == (8,)

    assert kinds(timeline(env, papers["task_id"])) == [
        "task_created",
        "task_started",
        "item_claimed",
        "item_processed",
        "duplicate_item_skipped",
        "item_claimed",
        "item_processed",
        "duplicate_item_skipped",
        "item_claimed",
        "item_processed",
        "duplicate_item_skipped",
        "item_claimed",
        "item_processed",
        "task_succeeded",
    ]
    assert {
        item["details"]["scope"]
        for item in timeline(env, papers["task_id"])
        if item["event_type"].startswith("item_")
    } == {"papers"}


def test_bounded_pages_and_filters_return_a_stable_timeline(env):
    waiting = create_briefing(env)
    task_id = waiting["task_id"]
    everything = timeline(env, task_id)
    assert len(everything) > 5

    collected = []
    cursor = 0
    pages = 0
    while True:
        page = env.client.get(
            f"/api/v1/tasks/{task_id}/events",
            params={"after_seq": str(cursor), "limit": "5"},
        ).json()
        pages += 1
        assert len(page["items"]) <= 5
        collected.extend(page["items"])
        if not page["items"]:
            break
        cursor = page["next_after_seq"]
    assert pages > 1
    assert collected == everything

    filtered = env.client.get(
        f"/api/v1/tasks/{task_id}/events",
        params={"event_type": "item_processed", "limit": "2"},
    ).json()
    assert [item["event_type"] for item in filtered["items"]] == [
        "item_processed",
        "item_processed",
    ]
    rest = env.client.get(
        f"/api/v1/tasks/{task_id}/events",
        params={
            "event_type": "item_processed",
            "after_seq": str(filtered["next_after_seq"]),
            "limit": "2",
        },
    ).json()
    assert [item["seq"] for item in rest["items"]] == [
        item["seq"] for item in everything if item["event_type"] == "item_processed"
    ][2:]

    # An exhausted cursor keeps its position instead of restarting the timeline.
    tail = env.client.get(
        f"/api/v1/tasks/{task_id}/events",
        params={"after_seq": str(everything[-1]["seq"])},
    ).json()
    assert tail == {"items": [], "next_after_seq": everything[-1]["seq"]}
    assert env.client.get(
        f"/api/v1/tasks/{task_id}/events", params={"after_seq": "999999"}
    ).json() == {"items": [], "next_after_seq": 999999}

    for params in (
        {"limit": "0"},
        {"limit": "101"},
        {"limit": "5.0"},
        {"after_seq": "-1"},
        {"after_seq": "1.5"},
        {"event_type": "task_deleted"},
    ):
        assert (
            env.client.get(f"/api/v1/tasks/{task_id}/events", params=params).status_code
            == 422
        )
    assert env.client.get(f"/api/v1/tasks/{uuid4()}/events").status_code == 404
    assert env.client.get("/api/v1/tasks/not-a-uuid/events").status_code == 422
    assert timeline(env, task_id) == everything


def test_real_timer_shares_the_entry_and_correlates_its_events(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, scheduler_enabled=True)
    app = create_app(settings)
    accepted = Event()
    created = []
    with TestClient(app) as client:
        original = app.state.runtime.run_created

        def track(task_id):
            task = original(task_id)
            created.append(task)
            accepted.set()
            return task

        monkeypatch.setattr(app.state.runtime, "run_created", track)
        plan = client.post(
            "/api/v1/schedules",
            json={
                "task_request": briefing_request(),
                "interval_seconds": 3600,
                "start_at": (datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
                "enabled": True,
            },
        )
        assert plan.status_code == 201, plan.text
        assert accepted.wait(10), "the real timer did not create a briefing task"
        app.state.scheduler.stop()

        assert app.state.runtime.scheduler.wait_idle()
        assert len(created) == 1
        task_id = str(created[0].task_id)
        records = client.get(
            "/api/v1/triggers", params={"schedule_id": plan.json()["schedule_id"]}
        ).json()
        assert len(records) == 1
        assert records[0]["source"] == "timer"
        assert records[0]["task_id"] == task_id
        assert client.get(f"/api/v1/tasks/{task_id}").json()["status"] == (
            "WAITING_APPROVAL"
        )

        items = timeline(SimpleNamespace(client=client), task_id)
        accepted_event = next(
            item for item in items if item["event_type"] == "trigger_accepted"
        )
        assert accepted_event["trigger_id"] == records[0]["trigger_id"]
        assert accepted_event["schedule_id"] == plan.json()["schedule_id"]
        assert accepted_event["details"]["source"] == "timer"
        assert kinds(items).count("trigger_accepted") == 1
        assert len(app.state.summary_processor.calls) == 4
        assert app.state.mail_executor.calls == ()
        assert not app.state.scheduler.running


# --- Restart, concurrency and fault boundaries ----------------------------


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
def test_restart_keeps_the_timeline_and_resumes_without_repreparing(tmp_path, decision):
    settings = settings_for(tmp_path)
    with TestClient(create_app(settings)) as client:
        waiting = create_briefing(SimpleNamespace(client=client))
        approval = approvals_for(SimpleNamespace(client=client), waiting["task_id"])[0]
        frozen = preview_for(
            SimpleNamespace(client=client), approval["approval_id"]
        ).json()
        before = timeline(SimpleNamespace(client=client), waiting["task_id"])

    restarted = create_app(settings)
    with TestClient(restarted) as client:
        env = SimpleNamespace(
            app=restarted, client=client, db=settings.task_database_path
        )
        assert timeline(env, waiting["task_id"]) == before
        assert preview_for(env, approval["approval_id"]).json() == frozen
        assert env.client.get(f"/api/v1/tasks/{waiting['task_id']}").json() == waiting
        assert env.app.state.summary_processor.calls == ()

        assert decide(env, approval["approval_id"], decision).status_code == 200
        finished = resume(env, waiting["task_id"], approval["approval_id"])
        assert finished.status_code == 200, finished.text
        assert finished.json()["result"]["status"] == (
            "MOCK_SENT" if decision == "APPROVED" else "REJECTED"
        )
        assert finished.json()["result"]["prepared"]["mail"] == frozen["arguments"]
        assert env.app.state.summary_processor.calls == ()
        assert len(env.app.state.mail_executor.calls) == int(decision == "APPROVED")

        after = timeline(env, waiting["task_id"])
        assert after[: len(before)] == before
        assert kinds(after)[len(before) :] == (
            [
                "approval_approved",
                "workflow_resumed",
                "tool_operation_started",
                "tool_operation_succeeded",
                "task_succeeded",
            ]
            if decision == "APPROVED"
            else ["approval_rejected", "workflow_resumed", "task_succeeded"]
        )


def test_concurrent_decisions_and_resumes_send_once_with_one_fact_set(env):
    waiting = create_briefing(env)
    approval = approvals_for(env, waiting["task_id"])[0]
    approval_id = approval["approval_id"]
    assert decide(env, approval_id).status_code == 200

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(
            pool.map(lambda _: resume(env, waiting["task_id"], approval_id), range(4))
        )

    assert sorted(response.status_code for response in responses) == [
        200,
        409,
        409,
        409,
    ]
    assert len(env.app.state.mail_executor.calls) == 1
    items = timeline(env, waiting["task_id"])
    for kind in (
        "approval_approved",
        "workflow_resumed",
        "tool_operation_started",
        "tool_operation_succeeded",
        "task_succeeded",
    ):
        assert kinds(items).count(kind) == 1
    assert counts(env, "tool_operations", "approvals") == (1, 1)


def test_audit_failure_never_leaves_a_false_success_over_http(env):
    fail_event(env, "briefing_prepared")
    failed = env.client.post("/api/v1/tasks", json=briefing_request())

    assert failed.status_code == 503
    assert failed.json() == {"detail": "Task storage is unavailable"}
    assert "private" not in failed.text
    assert env.app.state.mail_executor.calls == ()
    with closing(sqlite3.connect(env.db)) as connection:
        (task_id,) = connection.execute("SELECT task_id FROM tasks").fetchone()
    assert approvals_for(env, task_id) == []

    # Summaries that were already committed stay; the missing event stays missing.
    items = timeline(env, task_id)
    assert "briefing_prepared" not in kinds(items)
    assert "task_succeeded" not in kinds(items)
    assert kinds(items)[-1] == "item_processed"
    assert not any(kind.startswith("tool_") for kind in kinds(items))
    assert len(processed(env, scope="paper_briefing:v1")) == 4

    drop_triggers(env)
    again = create_briefing(env)
    assert again["result"]["status"] == "NO_NEW_ITEMS"
    assert len(env.app.state.summary_processor.calls) == 4
    assert env.app.state.mail_executor.calls == ()


def test_lost_task_result_after_sending_keeps_the_receipt_and_refuses_replay(env):
    waiting = create_briefing(env)
    approval = approvals_for(env, waiting["task_id"])[0]
    assert decide(env, approval["approval_id"]).status_code == 200
    with closing(sqlite3.connect(env.db)) as connection:
        connection.execute(
            "CREATE TRIGGER fail_result BEFORE UPDATE ON tasks "
            "WHEN NEW.status = 'SUCCEEDED' "
            "BEGIN SELECT RAISE(ABORT, 'private task failure'); END"
        )
        connection.commit()

    failed = resume(env, waiting["task_id"], approval["approval_id"])

    assert failed.status_code == 503
    assert "private" not in failed.text
    assert len(env.app.state.mail_executor.calls) == 1
    items = timeline(env, waiting["task_id"])
    assert kinds(items).count("tool_operation_succeeded") == 1
    assert "task_succeeded" not in kinds(items)
    assert env.client.get(f"/api/v1/tasks/{waiting['task_id']}").json()["status"] == (
        "RUNNING"
    )

    drop_triggers(env)
    assert resume(env, waiting["task_id"], approval["approval_id"]).status_code == 409
    assert len(env.app.state.mail_executor.calls) == 1
    assert timeline(env, waiting["task_id"]) == items
    assert len(processed(env, scope="paper_briefing:v1")) == 4


def test_tool_failure_is_audited_without_leaking_the_original_error(env, monkeypatch):
    from agentos.governance import MockMailExecutor

    waiting = create_briefing(env)
    approval = approvals_for(env, waiting["task_id"])[0]
    assert decide(env, approval["approval_id"]).status_code == 200
    original = MockMailExecutor.__call__

    def failing(self, call):
        original(self, call)
        raise RuntimeError("private provider details")

    monkeypatch.setattr(MockMailExecutor, "__call__", failing)
    failed = resume(env, waiting["task_id"], approval["approval_id"])

    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "FAILED"
    assert failed.json()["error"]["code"] == "WORKFLOW_EXECUTION_FAILED"
    assert "private" not in failed.text
    items = timeline(env, waiting["task_id"])
    assert kinds(items).count("tool_operation_failed") == 1
    assert "tool_operation_succeeded" not in kinds(items)
    failed_event = next(
        item for item in items if item["event_type"] == "tool_operation_failed"
    )
    assert failed_event["details"]["reason_code"] == "TOOL_EXECUTION_FAILED"
    assert failed_event["details"]["tool_name"] == "mock_send_mail"
    assert "private" not in raw_events(items)
    assert RECIPIENT not in raw_events(items)

    # A failed operation is never replayed, even after the fault is removed.
    monkeypatch.setattr(MockMailExecutor, "__call__", original)
    assert resume(env, waiting["task_id"], approval["approval_id"]).status_code == 409
    assert len(env.app.state.mail_executor.calls) == 1
    assert timeline(env, waiting["task_id"]) == items


# --- Upgrade and regression ----------------------------------------------


def test_phase_three_database_upgrades_without_fabricating_history(tmp_path):
    from agentos.storage.approvals import _SCHEMA as approval_schema
    from agentos.storage.memory import _SCHEMA as memory_schema
    from agentos.storage.operations import _SCHEMA as operation_schema
    from agentos.storage.tasks import _SCHEMA as task_schema
    from agentos.storage.tasks import _row_values

    settings = settings_for(tmp_path)
    now = datetime.now(UTC)
    legacy_id = uuid4()
    legacy = Task.model_validate(
        {
            "task_id": legacy_id,
            "thread_id": uuid4(),
            "task_type": "demo_memory",
            "status": TaskStatus.SUCCEEDED,
            "input": {"items": [{"title": "Legacy paper", "doi": "10.1234/legacy"}]},
            "result": {
                "items": [
                    {
                        "item_key": "doi:10.1234/legacy",
                        "status": "PROCESSED",
                        "task_id": legacy_id,
                        "result": {"text": "old processing"},
                    }
                ],
                "processed": 1,
                "duplicates": 0,
                "busy": 0,
            },
            "created_at": now,
            "updated_at": now,
        }
    )
    old_item = ProcessedItem(
        item_key="doi:10.1234/legacy",
        identity_kind="doi",
        normalized_identity="10.1234/legacy",
        task_id=legacy.task_id,
        status="PROCESSED",
        result={"text": "old processing"},
        created_at=now,
        updated_at=now,
        processed_at=now,
    )
    # Initialize actual phase 3 tables, without the new repository initializers:
    # no audit table and no tool operation snapshot column exist before startup.
    with closing(sqlite3.connect(settings.task_database_path)) as connection:
        connection.executescript(
            task_schema + ";" + approval_schema + operation_schema + memory_schema
        )
        connection.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", _row_values(legacy)
        )
        connection.execute(
            "INSERT INTO processed_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "papers",
                old_item.item_key,
                "doi",
                old_item.normalized_identity,
                1,
                str(legacy.task_id),
                "PROCESSED",
                old_item.result.model_dump_json(),
                None,
                now.isoformat(),
                now.isoformat(),
                now.isoformat(),
            ),
        )
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='audit_events'"
            ).fetchone()
            is None
        )
        assert "arguments_snapshot_json" not in {
            row[1] for row in connection.execute("PRAGMA table_info(tool_operations)")
        }
        connection.commit()

    with TestClient(create_app(settings)) as client:
        env = SimpleNamespace(client=client, db=settings.task_database_path)
        assert timeline(env, legacy.task_id) == []
        assert client.get(f"/api/v1/tasks/{legacy.task_id}").json()["status"] == (
            "SUCCEEDED"
        )
        assert processed(env) == [old_item.model_dump(mode="json")]
        assert processed(env, scope="paper_briefing:v1") == []

        fresh = create_briefing(env)
        assert fresh["status"] == "WAITING_APPROVAL"
        assert kinds(timeline(env, fresh["task_id"]))[0] == "task_created"
        assert timeline(env, legacy.task_id) == []


def test_earlier_phase_endpoints_keep_their_contract(env):
    client = env.client
    echo = client.post(
        "/api/v1/tasks", json={"task_type": "demo_echo", "input": {"text": "hello"}}
    )
    assert echo.status_code == 201
    assert echo.json()["result"] == {"text": "hello"}
    assert kinds(timeline(env, echo.json()["task_id"])) == [
        "task_created",
        "task_started",
        "task_succeeded",
    ]
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/api/v1/schedules").json() == []
    assert client.get("/api/v1/triggers").json() == []
    assert processed(env) == []

    paths = client.app.openapi()["paths"]
    for path in (
        "/api/v1/tasks",
        "/api/v1/tasks/{task_id}",
        "/api/v1/tasks/{task_id}/resume",
        "/api/v1/tasks/{task_id}/events",
        "/api/v1/approvals",
        "/api/v1/approvals/{approval_id}/decision",
        "/api/v1/approvals/{approval_id}/preview",
        "/api/v1/schedules",
        "/api/v1/triggers",
        "/api/v1/processed-items",
    ):
        assert path in paths


def test_audit_service_is_released_on_shutdown(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        assert app.state.audit_service is not None
        assert app.state.approval_preview_service is app.state.approval_service
        assert client.get(f"/api/v1/tasks/{uuid4()}/events").status_code == 404
    for attribute in ("audit_service", "approval_preview_service", "runtime"):
        assert not hasattr(app.state, attribute)
