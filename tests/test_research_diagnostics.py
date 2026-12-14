"""Public research diagnostics verify correlations and redact paper contents."""

import json

import pytest
from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.diagnostics.service import inspect_task
from agentos.main import create_app
from agentos.research.contracts import ResearchFailure


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        _env_file=None,
        research_mode="fake",
        task_database_path=tmp_path / "tasks.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
    )
    with TestClient(create_app(settings)) as client:
        yield client


def create(client):
    return client.post(
        "/api/v1/tasks",
        json={
            "task_type": "paper_research",
            "input": {
                "subscription_id": "demo",
                "recipient": "owner@example.org",
                "keywords": ["security"],
            },
        },
    ).json()


def inspect(client, task_id, *, change=None):
    def get(path):
        response = client.get(path)
        assert response.status_code == 200, response.text
        value = response.json()
        return change(path, value) if change else value

    return inspect_task("http://testserver", task_id, get=get)


def test_waiting_and_completed_research_diagnostics_are_read_only_and_redacted(client):
    task = create(client)
    before = client.get(f"/api/v1/tasks/{task['task_id']}/research").json()
    report = inspect(client, task["task_id"])
    assert report["ok"], report["error"]
    assert report["research"]["source"] == "fake"
    assert len(report["research"]["model_calls"]) == 3
    assert report["research"]["uncertain_calls"] == 0
    encoded = json.dumps(report)
    assert "owner@example.org" not in encoded
    assert "synthetic offline fixture" not in encoded
    assert client.get(f"/api/v1/tasks/{task['task_id']}/research").json() == before
    approval = client.get(
        "/api/v1/approvals", params={"task_id": task["task_id"]}
    ).json()[0]
    client.post(
        f"/api/v1/approvals/{approval['approval_id']}/decision",
        json={"decision": "APPROVED", "decision_by": "owner"},
    )
    response = client.post(
        f"/api/v1/tasks/{task['task_id']}/resume",
        json={"approval_id": approval["approval_id"]},
    )
    assert response.status_code == 200
    finished = inspect(client, task["task_id"])
    assert finished["ok"], finished["error"]
    assert finished["tool_execution"]["conclusion"] == "MOCK_SENT"


def test_unknown_model_result_remains_unknown_in_diagnostics(client, monkeypatch):
    def uncertain(*args, **kwargs):
        raise ResearchFailure("OUTCOME_UNKNOWN")

    monkeypatch.setattr(
        client.app.state.research_service.analyzer, "analyze", uncertain
    )
    task = create(client)
    report = inspect(client, task["task_id"])
    assert report["ok"], report["error"]
    assert report["business_result"]["outcome"] == "FAILED"
    assert report["research"]["uncertain_calls"] == 1
    assert report["research"]["usage_unknown_calls"] == 1
    assert report["research"]["model_calls"][0]["usage"] is None


@pytest.mark.parametrize("kind", ["manifest", "call", "analysis", "preparation"])
def test_inconsistent_research_evidence_is_rejected(client, kind):
    task = create(client)

    def change(path, value):
        if kind == "manifest" and path.endswith("/manifest"):
            value["papers"][0]["title"] = "Changed source"
        if kind == "call" and path.endswith("/research"):
            value["model_calls"][0]["usage"]["input_tokens"] += 1
        if kind == "analysis" and "/analyses/" in path:
            value["input_text"] = "Other source text"
        if kind == "preparation" and path.endswith("/preparation"):
            value["mail"]["recipient"] = "another@example.org"
        return value

    report = inspect(client, task["task_id"], change=change)
    assert not report["ok"] and report["error"]


def test_source_failure_has_a_safe_reason_and_can_be_diagnosed(client, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ResearchFailure("SOURCE_UNAVAILABLE")

    monkeypatch.setattr(client.app.state.research_service.source, "search", unavailable)
    task = create(client)
    report = inspect(client, task["task_id"])
    assert report["ok"], report["error"]
    assert report["research"]["source"] is None
    assert report["research"]["failures"][0]["reason_code"] == "SOURCE_UNAVAILABLE"
