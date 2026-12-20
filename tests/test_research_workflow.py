"""Real HTTP routes, LangGraph, SQLite and approval recovery; no network/fees."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.main import create_app
from agentos.research.contracts import ResearchFailure


def payload(**changes):
    return {
        "task_type": "paper_research",
        "input": {
            "subscription_id": "security",
            "recipient": "owner@example.org",
            "keywords": ["security"],
            "categories": ["cs.CR"],
            **changes,
        },
    }


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        research_mode="fake",
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
    )


def test_approve_restart_disabled_mode_and_duplicate_do_not_analyze_again(
    settings, monkeypatch
):
    with TestClient(create_app(settings)) as client:
        task = client.post("/api/v1/tasks", json=payload()).json()
        assert task["status"] == "WAITING_APPROVAL"
        task_id, thread_id = task["task_id"], task["thread_id"]
        approvals = client.get("/api/v1/approvals", params={"task_id": task_id}).json()
        approval_id = approvals[0]["approval_id"]
        before = client.get(f"/api/v1/tasks/{task_id}/research").json()
        assert len(before["model_calls"]) == 3
        assert all(
            c["provider"] == "fake" and c["status"] == "SUCCEEDED"
            for c in before["model_calls"]
        )
        preview = client.get(f"/api/v1/approvals/{approval_id}/preview").json()
        assert "Fake" in preview["arguments"]["body"]
        assert client.app.state.mail_executor.calls == ()
        again = client.post("/api/v1/tasks", json=payload()).json()
        assert again["result"]["status"] == "NO_NEW_ITEMS"
        assert (
            client.get(f"/api/v1/tasks/{again['task_id']}/research").json()[
                "model_calls"
            ]
            == []
        )
    disabled = settings.model_copy(update={"research_mode": "disabled"})
    with TestClient(create_app(disabled)) as client:
        service = client.app.state.research_service

        def forbidden(*args, **kwargs):
            raise AssertionError("Resume must not fetch or analyze")

        monkeypatch.setattr(service.source, "search", forbidden)
        monkeypatch.setattr(service.analyzer, "analyze", forbidden)
        assert client.post("/api/v1/tasks", json=payload()).status_code == 503
        assert (
            client.post(
                f"/api/v1/approvals/{approval_id}/decision",
                json={"decision": "APPROVED", "decision_by": "owner"},
            ).status_code
            == 200
        )
        assert (
            client.get(f"/api/v1/tasks/{task_id}").json()["status"]
            == "WAITING_APPROVAL"
        )
        response = client.post(
            f"/api/v1/tasks/{task_id}/resume", json={"approval_id": approval_id}
        )
        assert response.status_code == 200, response.text
        finished = response.json()
        assert finished["task_id"] == task_id and finished["thread_id"] == thread_id
        assert finished["result"]["status"] == "MOCK_SENT"
        assert finished["result"]["prepared"]["mail"] == preview["arguments"]
        assert client.get(f"/api/v1/tasks/{task_id}/research").json() == before
        assert len(client.app.state.mail_executor.calls) == 1
        assert (
            client.post(
                f"/api/v1/tasks/{task_id}/resume", json={"approval_id": approval_id}
            ).status_code
            == 409
        )
        assert len(client.app.state.mail_executor.calls) == 1


@pytest.mark.parametrize("mode", ["disabled", "online"])
def test_unavailable_new_task_does_not_persist_created_task(settings, mode):
    updated = settings.model_copy(update={"research_mode": mode, "model_api_key": None})
    with TestClient(create_app(updated)) as client:
        assert client.post("/api/v1/tasks", json=payload()).status_code == 503
    with closing(sqlite3.connect(settings.task_database_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_rejection_and_subscription_isolation(settings):
    with TestClient(create_app(settings)) as client:
        task = client.post("/api/v1/tasks", json=payload()).json()
        task_id = task["task_id"]
        approval = client.get("/api/v1/approvals", params={"task_id": task_id}).json()[
            0
        ]
        client.post(
            f"/api/v1/approvals/{approval['approval_id']}/decision",
            json={
                "decision": "REJECTED",
                "decision_by": "owner",
                "reason": "Not needed",
            },
        )
        finished = client.post(
            f"/api/v1/tasks/{task_id}/resume",
            json={"approval_id": approval["approval_id"]},
        ).json()
        assert finished["result"]["status"] == "REJECTED"
        assert not finished["result"]["executed"]
        assert not client.app.state.mail_executor.calls
        other = client.post(
            "/api/v1/tasks", json=payload(subscription_id="another-subscription")
        ).json()
        assert other["status"] == "WAITING_APPROVAL"
        assert (
            len(
                client.get(f"/api/v1/tasks/{other['task_id']}/research").json()[
                    "model_calls"
                ]
            )
            == 3
        )


def test_source_error_does_not_become_no_new_items(settings, monkeypatch):
    with TestClient(create_app(settings)) as client:

        def unavailable(*args, **kwargs):
            raise ResearchFailure("SOURCE_UNAVAILABLE")

        monkeypatch.setattr(
            client.app.state.research_service.source, "search", unavailable
        )
        task = client.post("/api/v1/tasks", json=payload()).json()
        assert task["status"] == "FAILED" and task["result"] is None
        assert not client.get(
            "/api/v1/approvals", params={"task_id": task["task_id"]}
        ).json()
        report = client.get(f"/api/v1/tasks/{task['task_id']}/research").json()
        assert report["records"] == [] and report["model_calls"] == []


def test_model_timeout_is_retained_and_never_replayed(settings, monkeypatch):
    with TestClient(create_app(settings)) as client:
        calls = []

        def uncertain(*args, **kwargs):
            calls.append(1)
            raise ResearchFailure("OUTCOME_UNKNOWN")

        monkeypatch.setattr(
            client.app.state.research_service.analyzer, "analyze", uncertain
        )
        task = client.post("/api/v1/tasks", json=payload()).json()
        assert task["status"] == "FAILED"
        report = client.get(f"/api/v1/tasks/{task['task_id']}/research").json()
        assert len(report["model_calls"]) == 1
        assert report["model_calls"][0]["status"] == "OUTCOME_UNKNOWN"
        assert report["model_calls"][0]["usage"] is None
        again = client.post("/api/v1/tasks", json=payload()).json()
        assert again["status"] == "FAILED"
        assert calls == [1]
        assert not client.app.state.mail_executor.calls


def test_daily_budget_denial_leaves_paper_available_for_a_new_task(
    settings, monkeypatch
):
    settings = settings.model_copy(update={"research_daily_call_limit": 1})
    with TestClient(create_app(settings)) as client:
        service = client.app.state.research_service
        # Exercise real-provider accounting with only the offline Fake implementation.
        monkeypatch.setattr(service.analyzer, "provider", "deepseek")
        first = client.post("/api/v1/tasks", json=payload(max_papers=1)).json()
        assert first["status"] == "WAITING_APPROVAL"
        denied = client.post("/api/v1/tasks", json=payload(max_papers=1)).json()
        assert denied["status"] == "FAILED"
        root = f"/api/v1/tasks/{denied['task_id']}"
        before = client.get(root + "/research").json()
        assert before["items"] == before["model_calls"] == []
        assert [f["reason_code"] for f in before["failures"]] == ["BUDGET_EXHAUSTED"]
        assert before["failures"][0]["call_id"] is None
        assert not client.get(
            "/api/v1/approvals", params={"task_id": denied["task_id"]}
        ).json()

        service.settings = settings.model_copy(update={"research_daily_call_limit": 2})
        later = client.post("/api/v1/tasks", json=payload(max_papers=1)).json()
        assert later["status"] == "WAITING_APPROVAL"
        later_report = client.get(f"/api/v1/tasks/{later['task_id']}/research").json()
        first_report = client.get(f"/api/v1/tasks/{first['task_id']}/research").json()
        assert len(later_report["model_calls"]) == 1
        assert (
            later_report["model_calls"][0]["paper_key"]
            != first_report["model_calls"][0]["paper_key"]
        )
        assert later_report["items"][0]["status"] == "PROCESSED"
        assert client.get(root).json()["status"] == "FAILED"
        assert client.get(root + "/research").json() == before
        assert not client.app.state.mail_executor.calls


def test_active_model_slot_denial_does_not_consume_another_subscriptions_paper(
    settings, monkeypatch
):
    # Admit both workflows so the inner model-call ledger must arbitrate.
    settings = settings.model_copy(update={"runtime_limits": {"paper_research": 2}})
    entered, release = Event(), Event()
    with TestClient(create_app(settings)) as client:
        service = client.app.state.research_service
        monkeypatch.setattr(service.analyzer, "provider", "deepseek")
        original = service.analyzer.analyze
        calls = []

        def held(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                assert release.wait(10), "Test must release the active model call"
            return original(*args, **kwargs)

        monkeypatch.setattr(service.analyzer, "analyze", held)
        with ThreadPoolExecutor(max_workers=1) as executor:
            active = executor.submit(
                client.post, "/api/v1/tasks", json=payload(max_papers=1)
            )
            try:
                assert entered.wait(10), "First task must reserve before second task"
                other = payload(subscription_id="another-subscription", max_papers=1)
                denied = client.post("/api/v1/tasks", json=other).json()
                assert denied["status"] == "FAILED"
                root = f"/api/v1/tasks/{denied['task_id']}"
                before = client.get(root + "/research").json()
                assert before["items"] == before["model_calls"] == []
                assert before["failures"][0]["reason_code"] == "BUDGET_EXHAUSTED"
                assert calls == [1]
            finally:
                release.set()
            assert active.result(timeout=10).json()["status"] == "WAITING_APPROVAL"
        later = client.post("/api/v1/tasks", json=other).json()
        assert later["status"] == "WAITING_APPROVAL"
        assert calls == [1, 1]
        report = client.get(f"/api/v1/tasks/{later['task_id']}/research").json()
        assert len(report["model_calls"]) == 1
        assert report["items"][0]["status"] == "PROCESSED"
        assert client.get(root).json()["status"] == "FAILED"
        assert client.get(root + "/research").json() == before


def test_real_trigger_slot_determines_relative_window(settings):
    with TestClient(create_app(settings)) as client:
        anchor = datetime.now(UTC) - timedelta(hours=4)
        schedule = client.post(
            "/api/v1/schedules",
            json={
                "task_request": payload(),
                "start_at": anchor.isoformat(),
                "interval_seconds": 3600,
                "enabled": True,
            },
        ).json()
        response = client.post(
            f"/api/v1/schedules/{schedule['schedule_id']}/fire",
            json={"scheduled_for": anchor.isoformat()},
        )
        assert response.status_code == 201, response.text
        task = response.json()["task"]
        manifest = client.get(
            f"/api/v1/tasks/{task['task_id']}/research/manifest"
        ).json()
        assert datetime.fromisoformat(manifest["end_at"]) == anchor
        assert datetime.fromisoformat(manifest["start_at"]) == anchor - timedelta(
            hours=24
        )
        duplicate = client.post(
            f"/api/v1/schedules/{schedule['schedule_id']}/fire",
            json={"scheduled_for": anchor.isoformat()},
        ).json()
        assert (
            duplicate["duplicate"] and duplicate["task"]["task_id"] == task["task_id"]
        )


def test_corrupt_checkpoint_cannot_change_approved_mail(settings, monkeypatch):
    from copy import deepcopy

    with TestClient(create_app(settings)) as client:
        task = client.post("/api/v1/tasks", json=payload()).json()
        approval = client.get(
            "/api/v1/approvals", params={"task_id": task["task_id"]}
        ).json()[0]
        client.post(
            f"/api/v1/approvals/{approval['approval_id']}/decision",
            json={"decision": "APPROVED", "decision_by": "owner"},
        )
        graph = client.app.state.runtime._adapter._graphs["paper_research"]
        original = graph.get_state

        def altered(config):
            snapshot = original(config)
            values = deepcopy(snapshot.values)
            values["prepared"]["mail"]["body"] = "Changed after approval"
            return snapshot._replace(values=values)

        monkeypatch.setattr(graph, "get_state", altered)
        response = client.post(
            f"/api/v1/tasks/{task['task_id']}/resume",
            json={"approval_id": approval["approval_id"]},
        )
        assert response.status_code == 409
        assert (
            client.get(f"/api/v1/tasks/{task['task_id']}").json()["status"]
            == "WAITING_APPROVAL"
        )
        assert not client.app.state.mail_executor.calls
