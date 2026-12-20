"""Audit follows committed Task/Trigger facts across HTTP, restart and faults."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.contracts import TaskStorageError
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import AuditEventType, CreateTaskRequest, TriggerEvent
from agentos.storage import SQLiteAuditRepository


@pytest.fixture
def env(tmp_path):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield SimpleNamespace(
            app=app, client=client, settings=settings, db=settings.task_database_path
        )
    assert not hasattr(app.state, "audit_service")


def events(env, task_id):
    return env.app.state.audit_service.list_events(task_id).items


def fail_event(env, kind):
    with closing(sqlite3.connect(env.db)) as db:
        db.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events "
            f"WHEN NEW.event_type = '{kind}' "
            "BEGIN SELECT RAISE(ABORT, 'private audit failure'); END"
        )
        db.commit()


def test_http_echo_events_are_committed_safe_and_read_only(env):
    task = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "demo_echo",
            "input": {"text": "secret@example.org body secret"},
        },
    ).json()
    from uuid import UUID

    task_id = UUID(task["task_id"])
    page = events(env, task_id)
    assert [item.event_type.value for item in page] == [
        "task_created",
        "task_started",
        "task_succeeded",
    ]
    assert all(str(item.thread_id) == task["thread_id"] for item in page)
    assert all("secret" not in item.model_dump_json() for item in page)
    assert env.client.get(f"/api/v1/tasks/{task_id}").status_code == 200
    assert events(env, task_id) == page


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
def test_restart_keeps_approval_correlations_and_distinct_resume_event(
    tmp_path, decision
):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )
    original = create_app(settings)
    with TestClient(original):
        first = original.state.runtime.create_and_run(
            CreateTaskRequest(
                task_type="demo_tool",
                input={"tool_name": "mock_notify", "text": "review"},
            )
        )
        approval = original.state.approval_service.list_approvals(
            task_id=first.task_id
        )[0]
        pending = original.state.audit_service.list_events(first.task_id).items
    assert not hasattr(original.state, "audit_service")
    assert [event.event_type.value for event in pending] == [
        "task_created",
        "task_started",
        "tool_policy_confirmation_required",
        "approval_requested",
        "workflow_interrupted",
    ]
    assert pending[-1].approval_id == approval.approval_id
    assert pending[-1].operation_id == approval.operation_id
    restarted = create_app(settings)
    with TestClient(restarted) as client:
        assert restarted.state.audit_service.list_events(first.task_id).items == pending
        response = client.post(
            f"/api/v1/approvals/{approval.approval_id}/decision",
            json={
                "decision": decision,
                "decision_by": "owner",
                "reason": "reviewed",
            },
        )
        assert response.status_code == 200
        assert restarted.state.tool_executor.calls == ()
        result = client.post(
            f"/api/v1/tasks/{first.task_id}/resume",
            json={"approval_id": str(approval.approval_id)},
        )
        assert result.status_code == 200
        assert result.json()["thread_id"] == str(first.thread_id)
        assert len(restarted.state.tool_executor.calls) == int(decision == "APPROVED")
        records = restarted.state.audit_service.list_events(first.task_id).items
        assert [
            record.event_type.value for record in records if record.actor == "runtime"
        ] == [
            "task_created",
            "task_started",
            "workflow_interrupted",
            "workflow_resumed",
            "task_succeeded",
        ]
        resumed = next(
            record
            for record in records
            if record.event_type == AuditEventType.WORKFLOW_RESUMED
        )
        assert resumed.approval_id == approval.approval_id
        assert resumed.operation_id == approval.operation_id
        assert resumed.event_key != records[1].event_key
        assert (
            client.post(
                f"/api/v1/tasks/{first.task_id}/resume",
                json={"approval_id": str(approval.approval_id)},
            ).status_code
            == 409
        )
        assert restarted.state.audit_service.list_events(first.task_id).items == records


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("task_created", []),
        ("task_started", ["task_created"]),
        ("task_succeeded", ["task_created", "task_started"]),
    ],
)
def test_task_audit_failure_rolls_back_matching_state_and_does_not_reexecute(
    env, monkeypatch, kind, expected
):
    adapter = env.app.state.runtime._adapter
    execute = Mock(wraps=adapter.execute)
    monkeypatch.setattr(adapter, "execute", execute)
    fail_event(env, kind)
    response = env.client.post(
        "/api/v1/tasks", json={"task_type": "demo_echo", "input": {"text": "hi"}}
    )
    assert response.status_code == 503
    assert "private" not in response.text
    assert execute.call_count == int(kind == "task_succeeded")
    with closing(sqlite3.connect(env.db)) as db:
        tasks = db.execute("SELECT task_id, status FROM tasks").fetchall()
        recorded = db.execute(
            "SELECT event_type FROM audit_events ORDER BY seq"
        ).fetchall()
        db.execute("DROP TRIGGER fail_audit")
        db.commit()
    assert [row[0] for row in recorded] == expected
    if kind == "task_created":
        assert tasks == []
    else:
        assert tasks[0][1] == ("READY" if kind == "task_started" else "RUNNING")
        if kind == "task_started":
            assert (
                env.client.get("/api/v1/workbench").json()["runtime"]["queue"][0][
                    "issue"
                ]
                == "CLAIM_ERROR"
            )
        assert env.client.get(f"/api/v1/tasks/{tasks[0][0]}").status_code == 200
    assert execute.call_count == int(kind == "task_succeeded")


@pytest.mark.parametrize("kind", ["workflow_interrupted", "workflow_resumed"])
def test_wait_or_resume_audit_failure_does_not_authorize_tool(env, kind):
    if kind == "workflow_interrupted":
        fail_event(env, kind)
    response = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "demo_tool",
            "input": {"tool_name": "mock_notify", "text": "hi"},
        },
    )
    if kind == "workflow_resumed":
        assert response.status_code == 201
        task_id = response.json()["task_id"]
        approvals = env.client.get(
            "/api/v1/approvals", params={"task_id": task_id}
        ).json()
        approval_id = approvals[0]["approval_id"]
        assert (
            env.client.post(
                f"/api/v1/approvals/{approval_id}/decision",
                json={
                    "decision": "APPROVED",
                    "decision_by": "owner",
                },
            ).status_code
            == 200
        )
        fail_event(env, kind)
        response = env.client.post(
            f"/api/v1/tasks/{task_id}/resume", json={"approval_id": approval_id}
        )
    assert response.status_code == 503
    assert env.app.state.tool_executor.calls == ()
    with closing(sqlite3.connect(env.db)) as db:
        assert db.execute("SELECT status FROM tasks").fetchone()[0] == (
            "RUNNING" if kind == "workflow_interrupted" else "READY"
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM audit_events WHERE event_type = ?", (kind,)
            ).fetchone()[0]
            == 0
        )


def trigger():
    return TriggerEvent(
        schedule_id=uuid4(),
        scheduled_for=datetime(2026, 1, 1, tzinfo=UTC),
        source="manual",
        task_request={"task_type": "demo_echo", "input": {"text": "hi"}},
    )


def test_trigger_acceptance_keeps_correlations_and_duplicates_do_not_append(env):
    request = trigger()
    first = env.app.state.trigger_service.submit(request)
    second = env.app.state.trigger_service.submit(request)
    assert second.duplicate and second.task == first.task
    records = events(env, first.task.task_id)
    assert [record.event_type.value for record in records] == [
        "task_created",
        "trigger_accepted",
        "task_started",
        "task_succeeded",
    ]
    for record in records[:2]:
        assert record.trigger_id == first.trigger_id
        assert record.schedule_id == request.schedule_id


@pytest.mark.parametrize("kind", ["task_created", "trigger_accepted"])
def test_trigger_event_failure_rolls_back_task_trigger_and_all_events(env, kind):
    fail_event(env, kind)
    with pytest.raises(TaskStorageError):
        env.app.state.trigger_service.submit(trigger())
    with closing(sqlite3.connect(env.db)) as db:
        for table in ("tasks", "triggers", "audit_events"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize("after_commit", [False, True])
def test_trigger_commit_uncertainty_never_replays_and_audit_matches_commit(
    env, monkeypatch, after_commit
):
    repository = env.app.state.trigger_service._repository
    request = trigger()
    original = repository._open

    class Fault(sqlite3.Connection):
        def commit(self):
            if after_commit:
                super().commit()
            raise sqlite3.OperationalError("lost commit response")

    def connect():
        return sqlite3.connect(env.db, isolation_level=None, factory=Fault)

    monkeypatch.setattr(repository, "_open", connect)
    with pytest.raises(TaskStorageError):
        env.app.state.trigger_service.submit(request)
    monkeypatch.setattr(repository, "_open", original)
    with closing(sqlite3.connect(env.db)) as db:
        assert db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == (
            2 if after_commit else 0
        )
    retry = env.app.state.trigger_service.submit(request)
    assert retry.duplicate is after_commit
    assert retry.task.status == ("CREATED" if after_commit else "SUCCEEDED")
    assert len(events(env, retry.task.task_id)) == (2 if after_commit else 4)


def test_node_failure_records_safe_failed_fact_but_audit_failure_remains_storage(
    env, monkeypatch
):
    monkeypatch.setattr(
        env.app.state.runtime._adapter,
        "execute",
        Mock(side_effect=RuntimeError("private error")),
    )
    request = {"task_type": "demo_echo", "input": {"text": "hi"}}
    response = env.client.post("/api/v1/tasks", json=request)
    assert response.json()["status"] == "FAILED"
    from uuid import UUID

    failed = events(env, UUID(response.json()["task_id"]))[-1]
    assert failed.event_type is AuditEventType.TASK_FAILED
    assert failed.details.reason_code == "WORKFLOW_EXECUTION_FAILED"
    assert "private" not in failed.model_dump_json()
    fail_event(env, "task_failed")
    assert env.client.post("/api/v1/tasks", json=request).status_code == 503
    with closing(sqlite3.connect(env.db)) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM tasks WHERE status = 'RUNNING'"
            ).fetchone()[0]
            == 1
        )


def test_unregistered_briefing_is_configuration_error_before_any_task_or_audit(env):
    env.app.state.runtime._adapter._graphs.pop("paper_briefing")
    response = env.client.post(
        "/api/v1/tasks",
        json={
            "task_type": "paper_briefing",
            "input": {"recipient": "owner@example.org"},
        },
    )
    assert response.status_code == 503
    with closing(sqlite3.connect(env.db)) as db:
        assert db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_audit_startup_failure_prevents_checkpoint_and_scheduler_start(
    tmp_path, monkeypatch
):
    failure = TaskStorageError("audit unavailable")
    monkeypatch.setattr(SQLiteAuditRepository, "initialize", Mock(side_effect=failure))
    saver = Mock()
    monkeypatch.setattr(SqliteSaver, "from_conn_string", saver)
    settings = Settings(
        task_database_path=tmp_path / "tasks.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=True,
        _env_file=None,
    )
    app = create_app(settings)
    with pytest.raises(TaskStorageError) as caught:
        with TestClient(app):
            pytest.fail("startup should fail")
    assert caught.value.__cause__ is failure
    saver.assert_not_called()
    assert not hasattr(app.state, "runtime")
    assert not hasattr(app.state, "audit_service")


@pytest.mark.parametrize("after_commit", [False, True])
def test_start_commit_uncertainty_preserves_audit_without_invoking_graph(
    env,
    monkeypatch,
    after_commit,
):
    runtime = env.app.state.runtime
    repository = runtime._repository
    candidate = repository.create(
        runtime.prepare_task(
            CreateTaskRequest(
                task_type="demo_echo",
                input={"text": "hi"},
            )
        )
    )
    opened = []

    class Fault(sqlite3.Connection):
        def commit(self):
            # Inject only at worker claim, after the durable READY admission.
            state = self.execute("SELECT status FROM tasks").fetchone()[0]
            if state != "RUNNING":
                return super().commit()
            if after_commit:
                super().commit()
            raise sqlite3.OperationalError("lost state acknowledgement")

    def connect():
        connection = sqlite3.connect(
            env.db, isolation_level=None, factory=Fault, check_same_thread=False
        )
        opened.append(connection)
        return connection

    execute = Mock()
    monkeypatch.setattr(runtime._adapter, "execute", execute)
    monkeypatch.setattr(repository, "_connect", connect)
    with pytest.raises(TaskStorageError):
        runtime.run_created(candidate.task_id)
    execute.assert_not_called()
    saved = repository.get(candidate.task_id)
    assert saved.status == ("RUNNING" if after_commit else "READY")
    records = SQLiteAuditRepository(env.db).list_events(candidate.task_id)
    assert len(records) == (2 if after_commit else 1)
    monkeypatch.undo()
    assert runtime.scheduler.wait_idle()
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
