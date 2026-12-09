"""Real offline preparation, persisted approvals and original-thread mail resume."""

import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import MockMailArguments


@pytest.fixture
def settings(tmp_path):
    return Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=False,
        _env_file=None,
    )


@pytest.fixture
def env(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        yield SimpleNamespace(
            app=app, client=client, settings=settings, db=settings.task_database_path
        )


def create(env, dataset="security_demo"):
    response = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "paper_briefing",
            "input": {"recipient": "owner@example.org", "dataset": dataset},
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def approval(env, task):
    rows = env.app.state.approval_service.list_approvals(task_id=UUID(task["task_id"]))
    assert len(rows) == 1
    return rows[0]


def decide(env, saved, decision="APPROVED"):
    response = env.client.post(
        f"/api/v1/approvals/{saved.approval_id}/decision",
        json={
            "decision": decision,
            "decision_by": "reviewer@example.org",
            "reason": "Owner declined" if decision == "REJECTED" else None,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def resume(env, task, saved):
    return env.client.post(
        f"/api/v1/tasks/{task['task_id']}/resume",
        json={"approval_id": str(saved.approval_id)},
    )


def events(env, task):
    return env.app.state.audit_service.list_events(
        UUID(task["task_id"]), limit=100
    ).items


def test_approve_previews_frozen_mail_then_resumes_once(env):
    waiting = create(env)
    assert waiting["status"] == "WAITING_APPROVAL"
    saved = approval(env, waiting)
    preview = env.app.state.approval_preview_service.get_preview(saved.approval_id)
    assert preview.arguments.recipient == "owner@example.org"
    assert len(env.app.state.summary_processor.calls) == 4
    assert env.app.state.mail_executor.calls == ()
    decide(env, saved)
    assert env.app.state.mail_executor.calls == ()
    response = resume(env, waiting, saved)
    assert response.status_code == 200, response.text
    finished = response.json()
    assert (
        finished["task_id"] == waiting["task_id"]
        and finished["thread_id"] == waiting["thread_id"]
    )
    assert (
        finished["status"] == "SUCCEEDED"
        and finished["result"]["status"] == "MOCK_SENT"
    )
    assert len(env.app.state.mail_executor.calls) == 1
    assert env.app.state.mail_executor.calls[0].arguments == preview.arguments
    assert len(env.app.state.summary_processor.calls) == 4
    assert resume(env, waiting, saved).status_code == 409
    assert len(env.app.state.mail_executor.calls) == 1
    types = [event.event_type.value for event in events(env, waiting)]
    for kind in (
        "briefing_prepared",
        "approval_requested",
        "approval_approved",
        "tool_operation_started",
        "tool_operation_succeeded",
        "task_succeeded",
    ):
        assert types.count(kind) == 1
    raw = " ".join(event.model_dump_json() for event in events(env, waiting))
    assert "owner@example.org" not in raw and "reviewer@example.org" not in raw
    assert preview.arguments.body not in raw


def test_reject_finishes_without_sending_and_does_not_revert_summaries(env):
    waiting = create(env, "security_rejected")
    saved = approval(env, waiting)
    decide(env, saved, "REJECTED")
    response = resume(env, waiting, saved)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["status"] == "REJECTED"
    assert not response.json()["result"]["executed"]
    assert env.app.state.mail_executor.calls == ()
    again = create(env, "security_rejected")
    assert again["result"]["status"] == "NO_NEW_ITEMS"
    assert len(env.app.state.summary_processor.calls) == 3


@pytest.mark.parametrize("dataset", ["security_empty", "security_demo"])
def test_no_new_items_does_not_create_mail_operation_or_approval(env, dataset):
    if dataset == "security_demo":
        create(env, dataset)
    task = create(env, dataset)
    assert task["status"] == "SUCCEEDED" and task["result"]["status"] == "NO_NEW_ITEMS"
    assert (
        env.app.state.approval_service.list_approvals(task_id=UUID(task["task_id"]))
        == []
    )
    with sqlite3.connect(env.db) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM tool_operations WHERE task_id = ?",
                (task["task_id"],),
            ).fetchone()[0]
            == 0
        )
    assert env.app.state.mail_executor.calls == ()


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
def test_restart_uses_original_snapshot_without_repreparing(settings, decision):
    app = create_app(settings)
    with TestClient(app) as client:
        env = SimpleNamespace(app=app, client=client)
        waiting = create(env)
        saved = approval(env, waiting)
        preview = app.state.approval_service.get_preview(saved.approval_id)
    with TestClient(create_app(settings)) as client:
        app = client.app
        env = SimpleNamespace(app=app, client=client)
        assert app.state.approval_service.get_preview(saved.approval_id) == preview
        decide(env, saved, decision)
        response = resume(env, waiting, saved)
        assert response.status_code == 200, response.text
        assert response.json()["result"]["status"] == (
            "MOCK_SENT" if decision == "APPROVED" else "REJECTED"
        )
        assert app.state.summary_processor.calls == ()
        assert len(app.state.mail_executor.calls) == int(decision == "APPROVED")
    assert not hasattr(app, "mail_executor")
    assert not hasattr(app, "approval_preview_service")


@pytest.mark.parametrize("field", ["subject", "body"])
@pytest.mark.parametrize("decided_before_restart", [False, True])
def test_template_update_does_not_change_or_block_frozen_delivery(
    settings, monkeypatch, field, decided_before_restart
):
    from agentos.memory import briefing as renderer
    from agentos.memory import briefing_service
    from agentos.workflows import briefing as workflow

    with TestClient(create_app(settings)) as client:
        old_env = SimpleNamespace(app=client.app, client=client)
        waiting = create(old_env)
        saved = approval(old_env, waiting)
        original_preview = client.app.state.approval_service.get_preview(
            saved.approval_id
        )
        if decided_before_restart:
            decide(old_env, saved)
        assert client.app.state.mail_executor.calls == ()

    original_render = renderer.build_mail

    def updated_render(*args, **kwargs):
        mail = original_render(*args, **kwargs)
        return MockMailArguments.model_validate(
            {**mail.model_dump(), field: "Template v2: " + getattr(mail, field)}
        )

    render = Mock(side_effect=updated_render)
    # Model a deployment: all imports now refer to the new template function.
    for module in (renderer, briefing_service, workflow):
        monkeypatch.setattr(module, "build_mail", render)
    with TestClient(create_app(settings)) as client:
        app = client.app
        current_env = SimpleNamespace(app=app, client=client)
        prepare = Mock(wraps=app.state.briefing_service.prepare)
        monkeypatch.setattr(app.state.briefing_service, "prepare", prepare)
        assert (
            app.state.approval_service.get_preview(saved.approval_id)
            == original_preview
        )
        if not decided_before_restart:
            decide(current_env, saved)
        response = resume(current_env, waiting, saved)
        assert response.status_code == 200, response.text
        finished = response.json()
        assert finished["result"]["status"] == "MOCK_SENT"
        assert finished["task_id"] == waiting["task_id"]
        assert finished["thread_id"] == waiting["thread_id"]
        assert app.state.mail_executor.calls[0].arguments == original_preview.arguments
        assert app.state.summary_processor.calls == ()
        prepare.assert_not_called()
        render.assert_not_called()
        assert resume(current_env, waiting, saved).status_code == 409
        assert len(app.state.mail_executor.calls) == 1

        # A fresh task uses the new renderer, rather than globally disabling it.
        new_task = create(current_env, "security_rejected")
        new_approval = approval(current_env, new_task)
        new_preview = app.state.approval_service.get_preview(new_approval.approval_id)
        assert getattr(new_preview.arguments, field).startswith("Template v2: ")
        assert render.called


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
def test_task_details_and_preview_have_explicit_frozen_mail_contract(env, decision):
    task = create(env)
    saved = approval(env, task)
    preview = env.app.state.approval_service.get_preview(saved.approval_id)
    pending = env.client.get(f"/api/v1/tasks/{task['task_id']}").json()
    assert pending["result"] is None
    decide(env, saved, decision)
    response = resume(env, task, saved)
    assert response.status_code == 200
    finished = response.json()
    queried = env.client.get(f"/api/v1/tasks/{task['task_id']}").json()
    assert queried == finished
    assert queried["result"]["prepared"]["mail"] == preview.arguments.model_dump(
        mode="json"
    )
    assert env.app.state.approval_service.get_preview(saved.approval_id) == preview
    assert (
        env.client.get("/api/v1/approvals", params={"task_id": task["task_id"]})
        .json()[0]
        .get("arguments")
        is None
    )
    raw_events = " ".join(event.model_dump_json() for event in events(env, task))
    assert preview.arguments.body not in raw_events
    assert preview.arguments.recipient not in raw_events
