"""Real-paper snapshot protocol: explicit replay, local filters, file-free resume."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import ResearchPaper, ResearchSourceSnapshot


@pytest.fixture
def replay(tmp_path):
    now = datetime.now(UTC)
    paper = ResearchPaper(
        arxiv_id="2612.00001v1",
        title="Test security research",
        abstract="This security method uses explicit human approval.",
        authors=["Test author"],
        categories=["cs.CR"],
        published_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )
    snapshot = ResearchSourceSnapshot(
        query="cat:cs.CR",
        captured_at=now - timedelta(hours=1),
        total_results=1,
        papers=[paper],
    )
    path = tmp_path / "snapshot.json"
    path.write_text(snapshot.model_dump_json(), encoding="utf-8")
    settings = Settings(
        _env_file=None,
        research_mode="source",
        research_replay_file=path,
        task_database_path=tmp_path / "tasks.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
    )
    return settings, path, snapshot


def payload(**changes):
    return {
        "task_type": "paper_research",
        "input": {
            "subscription_id": "replay",
            "recipient": "owner@example.org",
            "keywords": ["security"],
            "categories": ["cs.CR"],
            **changes,
        },
    }


def test_replay_discloses_capture_time_and_applies_local_conditions(
    replay, monkeypatch
):
    settings, _, snapshot = replay

    def forbidden(*args, **kwargs):
        raise AssertionError("Replay must not use the network")

    monkeypatch.setattr("agentos.research.sources.request_bytes", forbidden)
    with TestClient(create_app(settings)) as client:
        task = client.post("/api/v1/tasks", json=payload()).json()
        assert task["status"] == "WAITING_APPROVAL"
        manifest = client.get(
            f"/api/v1/tasks/{task['task_id']}/research/manifest"
        ).json()
        assert manifest["source"] == "arxiv" and manifest["retrieval_mode"] == "replay"
        assert (
            datetime.fromisoformat(manifest["source_captured_at"])
            == snapshot.captured_at
        )
        assert manifest["query"] == "cat:cs.CR"
        preparation = client.get(
            f"/api/v1/tasks/{task['task_id']}/research/preparation"
        ).json()
        assert "replay" in preparation["mail"]["body"]
        assert "原始快照采集时间" in preparation["mail"]["body"]
        assert preparation["analyses"][0]["provider"] == "fake"
        filtered = client.post(
            "/api/v1/tasks",
            json=payload(subscription_id="unmatched", keywords=["unmatched-literal"]),
        ).json()
        assert filtered["result"]["status"] == "NO_NEW_ITEMS"
        assert (
            client.get(f"/api/v1/tasks/{filtered['task_id']}/research").json()[
                "model_calls"
            ]
            == []
        )


def test_original_approval_can_resume_when_the_replay_file_is_gone(replay):
    settings, path, _ = replay
    with TestClient(create_app(settings)) as client:
        task = client.post("/api/v1/tasks", json=payload()).json()
        task_id = task["task_id"]
        approval = client.get("/api/v1/approvals", params={"task_id": task_id}).json()[
            0
        ]
        before = client.get(f"/api/v1/tasks/{task_id}/research").json()
    path.unlink()
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/v1/tasks", json=payload()).status_code == 503
        client.post(
            f"/api/v1/approvals/{approval['approval_id']}/decision",
            json={"decision": "APPROVED", "decision_by": "owner"},
        )
        response = client.post(
            f"/api/v1/tasks/{task_id}/resume",
            json={"approval_id": approval["approval_id"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"]["status"] == "MOCK_SENT"
        assert client.get(f"/api/v1/tasks/{task_id}/research").json() == before


@pytest.mark.parametrize("content", ["{}", '{"schema_version":99}', "x" * 2_000_001])
def test_invalid_replay_is_configuration_failure_before_task_creation(replay, content):
    settings, path, _ = replay
    path.write_text(content, encoding="utf-8")
    with TestClient(create_app(settings)) as client:
        response = client.post("/api/v1/tasks", json=payload())
        assert response.status_code == 503
    with closing(sqlite3.connect(settings.task_database_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
