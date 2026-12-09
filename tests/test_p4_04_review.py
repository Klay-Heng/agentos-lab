"""Public queries remain useful without checkpoints and under damaged storage."""

import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_phase4_http_integration import approvals_for, create_briefing, timeline
from test_phase4_http_integration import env as env
from test_phase4_http_integration import settings as settings


def test_read_endpoints_do_not_depend_on_workflow_or_checkpoint_availability(
    env, monkeypatch
):
    task = create_briefing(env)
    saved = approvals_for(env, task["task_id"])[0]
    before = timeline(env, task["task_id"])
    blocked = Mock(side_effect=AssertionError("Queries must not access workflow state"))
    graph = env.app.state.runtime._adapter._graphs["paper_briefing"]
    for name in ("get_state", "invoke"):
        monkeypatch.setattr(graph, name, blocked)
    monkeypatch.setattr(env.app.state.briefing_service, "prepare", blocked)
    assert (
        env.client.get(f"/api/v1/approvals/{saved['approval_id']}/preview").status_code
        == 200
    )
    assert timeline(env, task["task_id"]) == before
    response = env.client.get(
        "/api/v1/processed-items", params={"scope": "paper_briefing:v1"}
    )
    assert response.status_code == 200 and len(response.json()) == 4
    blocked.assert_not_called()
    assert env.app.state.mail_executor.calls == ()
    assert len(env.app.state.summary_processor.calls) == 4


@pytest.mark.parametrize("damage", ["missing", "invalid_json", "changed_body"])
def test_preview_reports_actual_snapshot_corruption_without_repair_or_execution(
    env, damage
):
    task = create_briefing(env)
    saved = approvals_for(env, task["task_id"])[0]
    url = f"/api/v1/approvals/{saved['approval_id']}/preview"
    original = env.client.get(url).json()
    before = timeline(env, task["task_id"])
    with closing(sqlite3.connect(env.db)) as db:
        (raw,) = db.execute(
            "SELECT arguments_snapshot_json FROM tool_operations"
        ).fetchone()
        if damage == "missing":
            damaged = None
        elif damage == "invalid_json":
            damaged = "private invalid database value {"
        else:
            value = json.loads(raw)
            value["body"] = "private changed mail"
            damaged = json.dumps(value)
        db.execute("UPDATE tool_operations SET arguments_snapshot_json=?", (damaged,))
        db.commit()
    response = env.client.get(url)
    assert response.status_code == 503
    assert response.json() == {"detail": "Approval storage is unavailable"}
    assert "private" not in response.text
    assert timeline(env, task["task_id"]) == before
    with closing(sqlite3.connect(env.db)) as db:
        assert (
            db.execute(
                "SELECT arguments_snapshot_json FROM tool_operations"
            ).fetchone()[0]
            == damaged
        )
        db.execute("UPDATE tool_operations SET arguments_snapshot_json=?", (raw,))
        db.commit()
    assert env.client.get(url).json() == original
    assert env.app.state.mail_executor.calls == ()


@pytest.mark.parametrize("damage", ["invalid_json", "wrong_thread"])
def test_corrupt_audit_page_is_a_safe_503_and_does_not_block_business_preview(
    env, damage
):
    task = create_briefing(env)
    saved = approvals_for(env, task["task_id"])[0]
    before = timeline(env, task["task_id"])
    with closing(sqlite3.connect(env.db)) as db:
        seq, raw = db.execute(
            "SELECT seq, payload_json FROM audit_events ORDER BY seq LIMIT 1"
        ).fetchone()
        value = json.loads(raw)
        value["thread_id"] = str(uuid4())
        changed = (
            "private corrupted audit {"
            if damage == "invalid_json"
            else json.dumps(value)
        )
        db.execute("UPDATE audit_events SET payload_json=? WHERE seq=?", (changed, seq))
        db.commit()
    response = env.client.get(f"/api/v1/tasks/{task['task_id']}/events")
    assert response.status_code == 503
    assert response.json() == {"detail": "Audit storage is unavailable"}
    assert "private" not in response.text
    assert (
        env.client.get(f"/api/v1/approvals/{saved['approval_id']}/preview").status_code
        == 200
    )
    with closing(sqlite3.connect(env.db)) as db:
        assert (
            db.execute(
                "SELECT payload_json FROM audit_events WHERE seq=?", (seq,)
            ).fetchone()[0]
            == changed
        )
        db.execute("UPDATE audit_events SET payload_json=? WHERE seq=?", (raw, seq))
        db.commit()
    assert timeline(env, task["task_id"]) == before
    assert env.app.state.mail_executor.calls == ()


def test_full_audit_page_checks_task_owner_once_and_keeps_cursor_semantics(
    env, monkeypatch
):
    task = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "demo_memory",
            "input": {"items": [{"title": f"Paper {index}"} for index in range(100)]},
        },
    ).json()
    assert task["status"] == "SUCCEEDED"
    repository = env.app.state.audit_service._repository
    original = repository._open
    statements = []

    def traced():
        db = original()
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(repository, "_open", traced)
    url = f"/api/v1/tasks/{task['task_id']}/events"
    response = env.client.get(url, params={"limit": "100"})
    assert response.status_code == 200
    page = response.json()
    assert len(page["items"]) == 100
    owner_reads = [
        sql for sql in statements if sql.startswith("SELECT thread_id FROM tasks")
    ]
    assert len(owner_reads) == 1
    assert all(item["thread_id"] == task["thread_id"] for item in page["items"])
    remainder = env.client.get(
        url, params={"after_seq": str(page["next_after_seq"]), "limit": "100"}
    ).json()
    assert len(remainder["items"]) == 100
    assert remainder["items"][0]["seq"] > page["next_after_seq"]
    edge = env.client.get(url, params={"after_seq": "9223372036854775807"})
    assert edge.status_code == 200
    assert edge.json() == {"items": [], "next_after_seq": 9223372036854775807}
    assert len(env.app.state.paper_processor.calls) == 100
