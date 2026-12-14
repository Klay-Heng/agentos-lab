"""Read-only diagnostics: real persisted facts, bad evidence and CLI boundaries."""

import copy
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from agentos.audit import audit_event_id
from agentos.contracts import TaskStorageError
from agentos.core.config import Settings
from agentos.demo.api import ApiClient
from agentos.demo.server import ManagedServer
from agentos.diagnostics import DiagnosticError, inspect_task, read_timeline
from agentos.diagnostics.cli import main
from agentos.diagnostics.http import ReadOnlyClient
from agentos.main import create_app
from agentos.storage import SQLiteApprovalRepository


@pytest.fixture
def env(tmp_path):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=False,
        _env_file=None,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield app, client, settings


def create(client, task_type="paper_briefing", input_data=None):
    response = client.post(
        "/api/v1/tasks",
        json={
            "task_type": task_type,
            "input": input_data or {"recipient": "private@example.org"},
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def get_from(client, paths=None):
    def get(path):
        if paths is not None:
            paths.append(path)
        response = client.get(path)
        if response.status_code != 200:
            raise DiagnosticError(f"HTTP_{response.status_code}")
        return response.json()

    return get


def snapshot(settings):
    # Tests inspect logical DB content, the inspector itself only uses GET.
    result = []
    for path in (settings.task_database_path, settings.checkpoint_database_path):
        with sqlite3.connect(path) as db:
            result.append(tuple(db.iterdump()))
    return result


def inspect(client, task, **kwargs):
    return inspect_task(
        "http://testserver", task["task_id"], get=get_from(client), **kwargs
    )


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
def test_frozen_preview_decision_resume_and_read_only(env, decision):
    app, client, settings = env
    task = create(client)
    paths = []
    before = snapshot(settings)
    counts = (
        len(app.state.summary_processor.calls),
        len(app.state.mail_executor.calls),
    )
    report = inspect_task(
        "http://testserver", task["task_id"], get=get_from(client, paths)
    )
    assert report["ok"], report
    assert report["tool_execution"]["conclusion"] == "PAUSED_WITH_FROZEN_ARGUMENTS"
    assert report["coverage"]["processed_items"]["complete"] is False
    assert snapshot(settings) == before
    assert counts == (
        len(app.state.summary_processor.calls),
        len(app.state.mail_executor.calls),
    )
    assert all(path.startswith("/api/v1/") for path in paths)
    assert "private@example.org" not in json.dumps(report)
    approval_id = report["correlations"]["approvals"][0]["approval_id"]
    response = client.post(
        f"/api/v1/approvals/{approval_id}/decision",
        json={
            "decision": decision,
            "decision_by": "private-reviewer@example.org",
            "reason": "private reason" if decision == "REJECTED" else None,
        },
    )
    assert response.status_code == 200
    decided = inspect(client, task)
    assert decided["ok"], decided
    assert decided["tool_execution"]["conclusion"] == "DECIDED_AWAITING_EXPLICIT_RESUME"
    response = client.post(
        f"/api/v1/tasks/{task['task_id']}/resume", json={"approval_id": approval_id}
    )
    assert response.status_code == 200
    before = snapshot(settings)
    completed = inspect(client, task)
    assert completed["ok"], completed
    assert completed["business_result"]["outcome"] == (
        "MOCK_SENT" if decision == "APPROVED" else "REJECTED"
    )
    assert completed["tool_execution"]["mock_call_count"] is None
    assert snapshot(settings) == before
    assert len(app.state.mail_executor.calls) == (decision == "APPROVED")
    repeated = create(client)
    no_new = inspect(client, repeated)
    assert no_new["ok"], no_new
    assert no_new["business_result"]["outcome"] == "NO_NEW_ITEMS"
    assert no_new["business_result"]["stats"]["duplicates"] == 6
    assert (
        sum(
            event["event_type"] == "duplicate_item_skipped"
            for event in no_new["correlations"]["audit"]
        )
        == 4
    )


@pytest.mark.parametrize("tool", ["mock_echo", "mock_notify", "mock_blocked"])
def test_legacy_tool_and_no_mail_preview(env, tool):
    _, client, _ = env
    task = create(client, "demo_tool", {"tool_name": tool, "text": "secret input"})
    report = inspect(client, task)
    assert report["ok"], report
    assert report["coverage"]["approval_previews"] == 0
    assert "secret input" not in json.dumps(report)


def test_memory_exact_keys_and_original_owner(env):
    _, client, _ = env
    data = {
        "items": [{"title": "Paper", "url": "https://example.org/p?token=secret"}] * 2
    }
    first = create(client, "demo_memory", data)
    second = create(client, "demo_memory", data)
    for task in (first, second):
        paths = []
        report = inspect_task(
            "http://testserver", task["task_id"], get=get_from(client, paths)
        )
        assert report["ok"], report
        assert report["coverage"]["processed_items"]["queried"] == 1
        assert (
            report["correlations"]["processed_items"][0]["owner_task_id"]
            == first["task_id"]
        )
        assert "secret" not in json.dumps(report)
        assert all("item_key=" in p for p in paths if "processed-items" in p)


def echo(status="SUCCEEDED"):
    now = datetime.now(UTC).isoformat()
    return {
        "task_id": str(uuid4()),
        "thread_id": str(uuid4()),
        "task_type": "demo_echo",
        "status": status,
        "input": {"text": "private"},
        "result": {"text": "private"} if status == "SUCCEEDED" else None,
        "error": {"code": "WORKFLOW_EXECUTION_FAILED", "message": "private SQL path"}
        if status == "FAILED"
        else None,
        "created_at": now,
        "updated_at": now,
    }


def fake_get(task):
    def get(path):
        if "/events?" in path:
            return {"items": [], "next_after_seq": 0}
        if path.startswith("/api/v1/tasks/"):
            return copy.deepcopy(task)
        return []

    return get


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "RUNNING", "CREATED"])
def test_legacy_empty_history_is_incomplete_not_corruption(status):
    task = echo(status)
    report = inspect_task("http://localhost:8000", task["task_id"], get=fake_get(task))
    assert report["ok"], report
    assert report["task"]["status"] == status
    assert report["coverage"]["audit"]["read_until_empty"]
    assert "private" not in json.dumps(report)
    assert report["unconfirmed"]


def event(task, seq):
    key = f"task:{task['task_id']}:test:{seq}"
    return {
        "seq": seq,
        "event_id": str(audit_event_id(key)),
        "event_key": key,
        "event_type": "task_created",
        "task_id": task["task_id"],
        "thread_id": task["thread_id"],
        "event_time": task["created_at"],
        "actor": "runtime",
        "details": {},
    }


def test_pagination_reads_all_pages_including_empty_and_allows_global_gaps():
    task = echo()
    pages = [
        {"items": [event(task, 2)], "next_after_seq": 2},
        {"items": [event(task, 9)], "next_after_seq": 9},
        {"items": [], "next_after_seq": 9},
    ]
    paths = []

    def get(path):
        paths.append(path)
        return pages.pop(0)

    assert len(read_timeline(get, UUID(task["task_id"]), limit=1)) == 2
    assert len(paths) == 3
    assert "after_seq=9" in paths[-1]


@pytest.mark.parametrize(
    "fault",
    [
        "empty_cursor",
        "backwards",
        "repeated",
        "foreign_task",
        "foreign_thread",
        "bad_id",
        "bad_last_cursor",
        "duplicate_event",
    ],
)
def test_invalid_cross_page_evidence(fault):
    task = echo()
    first, second = event(task, 2), event(task, 9)
    page = {"items": [second], "next_after_seq": 9}
    if fault == "empty_cursor":
        page = {"items": [], "next_after_seq": 99}
    elif fault in {"backwards", "repeated"}:
        second["seq"] = 1 if fault == "backwards" else 2
        page["next_after_seq"] = second["seq"]
    elif fault in {"foreign_task", "foreign_thread"}:
        second["task_id" if fault == "foreign_task" else "thread_id"] = str(uuid4())
    elif fault == "bad_id":
        second["event_id"] = str(uuid4())
    elif fault == "duplicate_event":
        second["event_id"], second["event_key"] = first["event_id"], first["event_key"]
    else:
        page["next_after_seq"] = 10
    pages = [{"items": [first], "next_after_seq": 2}, page]
    with pytest.raises(DiagnosticError):
        read_timeline(lambda path: pages.pop(0), UUID(task["task_id"]))


@pytest.mark.parametrize(
    "fault",
    [
        "approval_thread",
        "approval_digest",
        "preview_digest",
        "operation",
        "event_digest",
        "trigger_digest",
        "missing_memory",
    ],
)
def test_positive_evidence_conflicts_fail(env, fault):
    _, client, _ = env
    task = create(client)
    if fault == "trigger_digest":
        schedule = client.post(
            "/api/v1/schedules",
            json={
                "task_request": {"task_type": "demo_echo", "input": {"text": "a"}},
                "interval_seconds": 60,
                "start_at": datetime.now(UTC).isoformat(),
                "enabled": True,
            },
        ).json()
        task = client.post(
            f"/api/v1/schedules/{schedule['schedule_id']}/fire",
            json={"scheduled_for": schedule["start_at"]},
        ).json()["task"]
    if fault == "missing_memory":
        task = create(client, "demo_memory", {"items": [{"title": "one"}]})

    def get(path):
        data = get_from(client)(path)
        if path.startswith("/api/v1/approvals?") and data:
            if fault == "approval_thread":
                data[0]["thread_id"] = str(uuid4())
            if fault == "approval_digest":
                data[0]["request_digest"] = "0" * 64
            if fault == "operation":
                data[0]["operation_id"] = str(uuid4())
        if "/preview" in path and fault == "preview_digest":
            data["arguments"]["body"] += "tampered"
        if "/events?" in path and fault == "event_digest":
            for item in data["items"]:
                if item["details"].get("request_digest"):
                    item["details"]["request_digest"] = "0" * 64
        if path.startswith("/api/v1/triggers?") and fault == "trigger_digest":
            data[0]["request_digest"] = "0" * 64
        if "processed-items" in path and fault == "missing_memory":
            return []
        return data

    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert not report["ok"], report
    assert report["error"]["code"] in {"EVIDENCE_CONFLICT", "INVALID_RESPONSE"}


def test_live_transition_during_reads_is_not_false_conflict(env):
    _, client, _ = env
    task = create(client)
    transitioned = False

    def get(path):
        nonlocal transitioned
        if "/events?" in path and not transitioned:
            transitioned = True
            approval = client.get(
                f"/api/v1/approvals?task_id={task['task_id']}"
            ).json()[0]
            client.post(
                f"/api/v1/approvals/{approval['approval_id']}/decision",
                json={"decision": "APPROVED", "decision_by": "reviewer"},
            )
            client.post(
                f"/api/v1/tasks/{task['task_id']}/resume",
                json={"approval_id": approval["approval_id"]},
            )
        return get_from(client)(path)

    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert report["ok"], report
    assert report["coverage"]["stable_observations"] is False
    assert report["tool_execution"]["conclusion"] == "CHANGING_OBSERVATIONS"


def test_shared_deadline_applies_to_injected_reads(monkeypatch):
    task = echo()
    clock = [0.0]
    monkeypatch.setattr("agentos.diagnostics.service.monotonic", lambda: clock[0])
    calls = []

    def get(path):
        calls.append(path)
        clock[0] += 0.4
        return fake_get(task)(path)

    report = inspect_task("http://localhost", task["task_id"], timeout=1, get=get)
    assert not report["ok"] and report["error"]["code"] == "TIMEOUT"
    assert len(calls) == 3


@pytest.mark.parametrize(
    "failure",
    [
        DiagnosticError("HTTP_503"),
        DiagnosticError("private SQL /path someone@example.org"),
        RuntimeError("secret"),
    ],
)
def test_errors_are_redacted_and_partial_identity_retained(failure):
    task = echo()

    def get(path):
        if path == f"/api/v1/tasks/{task['task_id']}":
            return task
        raise failure

    report = inspect_task("http://localhost", task["task_id"], get=get)
    assert not report["ok"]
    assert report["task"]["thread_id"] == task["thread_id"]
    assert "private" not in json.dumps(report) and "secret" not in json.dumps(report)


@pytest.mark.parametrize(
    "extra",
    [
        ["--timeout", "nan"],
        ["--timeout", "inf"],
        ["--timeout", "0"],
        ["--timeout", "-1"],
        ["--task-id", "bad"],
        ["--base-url", "http://user:secret@example.org"],
    ],
)
def test_cli_usage_error_has_no_machine_output_or_credentials(capsys, extra):
    assert (
        main(
            [
                "--base-url",
                "http://localhost",
                "--task-id",
                str(uuid4()),
                "--json",
                *extra,
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "secret" not in captured.err


def test_real_cli_over_http_failed_diagnosis_and_unavailable(tmp_path):
    server = ManagedServer(tmp_path)
    deadline = monotonic() + 40
    script = Path(__file__).resolve().parents[1] / "scripts" / "inspect_task.py"
    try:
        server.start(deadline=deadline)
        client = ApiClient(server.base_url, deadline=deadline)
        task = client.create_task("demo_echo", {"text": "read only"})
        before = client.timeline(task["task_id"])
        counts = server.counts()
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                "--base-url",
                server.base_url,
                "--task-id",
                task["task_id"],
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr + result.stdout
        report = json.loads(result.stdout)
        assert report["ok"] and report["schema_version"] == 1
        assert client.timeline(task["task_id"]) == before
        assert server.counts() == counts
    finally:
        server.stop(deadline=deadline)
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--base-url",
            server.base_url,
            "--task-id",
            task["task_id"],
            "--json",
            "--timeout",
            "1",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert not json.loads(result.stdout)["ok"]


@pytest.mark.parametrize("damage", ["missing_table", "corrupt_event"])
def test_real_storage_failure_is_not_repaired_by_diagnosis(env, damage):
    app, client, settings = env
    task = create(client, "demo_echo", {"text": "test"})
    with sqlite3.connect(settings.task_database_path) as db:
        if damage == "missing_table":
            db.execute("DROP TABLE audit_events")
        else:
            db.execute("UPDATE audit_events SET payload_json = 'private broken JSON'")
    before = snapshot(settings)
    report = inspect(client, task)
    assert not report["ok"] and report["error"]["code"] == "HTTP_503"
    assert "private" not in json.dumps(report)
    assert snapshot(settings) == before
    assert app.state.mail_executor.calls == ()


def test_failed_execution_is_a_successful_diagnosis_without_replay(
    env, monkeypatch, capsys
):
    app, client, settings = env
    executor = type(app.state.tool_executor)
    original = executor.__call__

    def fail_after_effect(self, call):
        original(self, call)
        raise RuntimeError("private failure after effect")

    monkeypatch.setattr(executor, "__call__", fail_after_effect)
    task = create(client, "demo_tool", {"tool_name": "mock_echo", "text": "secret"})
    assert task["status"] == "FAILED"
    before = snapshot(settings)
    report = inspect(client, task)
    assert report["ok"], report
    assert report["business_result"]["outcome"] == "FAILED"
    assert report["tool_execution"]["conclusion"] == "UNCONFIRMED"
    assert (
        report["tool_execution"]["observed_execution_events"]["tool_operation_failed"]
        == 1
    )
    assert len(app.state.tool_executor.calls) == 1
    assert snapshot(settings) == before
    monkeypatch.setattr("agentos.diagnostics.cli.inspect_task", lambda *a, **kw: report)
    assert (
        main(["--base-url", "http://localhost", "--task-id", task["task_id"], "--json"])
        == 0
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out)["task"]["status"] == "FAILED"
    assert captured.err == ""


@pytest.mark.parametrize("body", [b"not json private@example.org", b'{"secret":'])
def test_transport_invalid_json_and_shared_remaining_budget(body, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    clock = [5.0]
    monkeypatch.setattr("agentos.diagnostics.http.monotonic", lambda: clock[0])
    client = ReadOnlyClient("http://localhost", deadline=10)
    calls = []

    @contextmanager
    def open_request(request, *, timeout):
        calls.append((request.get_method(), timeout))
        yield SimpleNamespace(read=lambda: body)

    monkeypatch.setattr(client._opener, "open", open_request)
    with pytest.raises(DiagnosticError, match="^INVALID_JSON$"):
        client.get("/api/v1/tasks/test")
    clock[0] = 8
    with pytest.raises(DiagnosticError, match="^INVALID_JSON$"):
        client.get("/api/v1/tasks/test")
    assert calls == [("GET", 5.0), ("GET", 2.0)]


def test_redirects_and_http_bodies_are_not_followed_or_leaked(monkeypatch):
    from io import BytesIO
    from urllib.error import HTTPError

    client = ReadOnlyClient("http://localhost", deadline=monotonic() + 10)

    def error(*args, **kwargs):
        raise HTTPError(
            "http://localhost", 302, "private SQL", {}, BytesIO(b"private@example.org")
        )

    monkeypatch.setattr(client._opener, "open", error)
    with pytest.raises(DiagnosticError, match="^HTTP_302$"):
        client.get("/api/v1/tasks/test")
    from agentos.diagnostics.http import _NoRedirect

    assert (
        _NoRedirect().redirect_request(None, None, 302, "", {}, "https://foreign")
        is None
    )


@pytest.mark.parametrize(
    "fault",
    ["prepared_digest", "execution_order", "terminal_changed", "decision_changed"],
)
def test_completed_facts_cannot_change_or_contradict_frozen_evidence(env, fault):
    _, client, _ = env
    task = create(client)
    approval = client.get(f"/api/v1/approvals?task_id={task['task_id']}").json()[0]
    client.post(
        f"/api/v1/approvals/{approval['approval_id']}/decision",
        json={"decision": "APPROVED", "decision_by": "first"},
    )
    client.post(
        f"/api/v1/tasks/{task['task_id']}/resume",
        json={"approval_id": approval["approval_id"]},
    )
    reads = {"task": 0, "approvals": 0}

    def get(path):
        data = get_from(client)(path)
        if path == f"/api/v1/tasks/{task['task_id']}":
            reads["task"] += 1
            if fault == "terminal_changed" and reads["task"] > 1:
                data["updated_at"] = datetime.now(UTC).isoformat()
        if path.startswith("/api/v1/approvals?"):
            reads["approvals"] += 1
            if fault == "decision_changed" and reads["approvals"] > 1:
                data[0]["decision_by"] = "second"
        if "/events?" in path:
            for item in data["items"]:
                if fault == "prepared_digest" and item["details"].get(
                    "prepared_digest"
                ):
                    item["details"]["prepared_digest"] = "0" * 64
                if fault == "execution_order":
                    if item["event_type"] == "tool_operation_started":
                        item["event_type"] = "tool_operation_succeeded"
                    elif item["event_type"] == "tool_operation_succeeded":
                        item["event_type"] = "tool_operation_started"
        return data

    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert not report["ok"] and report["error"]["code"] == "EVIDENCE_CONFLICT", report


@pytest.mark.parametrize("task_type", ["demo_tool", "paper_briefing"])
def test_approval_write_failure_is_unconfirmed_policy_not_conflict(
    env, monkeypatch, task_type
):
    app, client, settings = env
    attempts = []

    def fail(self, approval):
        attempts.append(approval)
        raise TaskStorageError("private approval write failure")

    monkeypatch.setattr(SQLiteApprovalRepository, "create_or_get", fail)
    response = client.post(
        "/api/v1/tasks",
        json={
            "task_type": task_type,
            "input": {"tool_name": "mock_notify", "text": "test"}
            if task_type == "demo_tool"
            else {"recipient": "private@example.org"},
        },
    )
    assert response.status_code == 503
    task_id = str(attempts[0].task_id)
    task = client.get(f"/api/v1/tasks/{task_id}").json()
    assert task["status"] == "RUNNING"
    assert client.get(f"/api/v1/approvals?task_id={task_id}").json() == []
    before = snapshot(settings)
    calls = (app.state.tool_executor.calls, app.state.mail_executor.calls)
    report = inspect(client, task)
    assert report["ok"], report
    assert (
        report["tool_execution"]["conclusion"]
        == "APPROVAL_REQUIRED_PERSISTENCE_UNCONFIRMED"
    )
    assert report["correlations"]["approvals"] == []
    assert report["correlations"]["unconfirmed_approval_ids"] == [
        str(attempts[0].approval_id)
    ]
    assert report["coverage"]["approval_previews"] == 0
    assert snapshot(settings) == before
    assert (
        (app.state.tool_executor.calls, app.state.mail_executor.calls)
        == calls
        == ((), ())
    )
    assert "private" not in json.dumps(report)

    # Only policy is an observation before persistence. Committed approval or
    # execution facts that refer to a missing approval must still fail.
    for kind in (
        "approval_requested",
        "approval_approved",
        "tool_operation_started",
        "tool_operation_succeeded",
    ):

        def forged_get(path, kind=kind):
            data = get_from(client)(path)
            if "/events?" in path:
                for item in data["items"]:
                    if item["event_type"] == "tool_policy_confirmation_required":
                        item["event_type"] = kind
            return data

        invalid = inspect_task("http://testserver", task_id, get=forged_get)
        assert not invalid["ok"] and invalid["error"]["code"] == "EVIDENCE_CONFLICT", (
            invalid
        )


@pytest.mark.parametrize("phase", ["headers", "body", "chunked"])
def test_total_deadline_limits_trickling_http_response(phase, capsys):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    stop = Event()
    received = []
    # Exercise the response deadline, rather than a sub-second CLI startup
    # race. A 10-second trickle cannot finish within the 2-second total budget
    # or the broad elapsed-time guard, while socket inactivity never times out.
    budget = 2.0
    chunks = 100
    interval = 0.1

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append(self.command)
            try:
                if phase == "headers":
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                    for _ in range(chunks):
                        if stop.wait(interval):
                            return
                        self.wfile.write(b"x")
                        self.wfile.flush()
                    self.wfile.write(b"\r\nContent-Length: 0\r\n\r\n")
                    self.wfile.flush()
                    return
                self.send_response(200)
                if phase == "body":
                    self.send_header("Content-Length", str(chunks))
                else:
                    self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for _ in range(chunks):
                    if stop.wait(interval):
                        return
                    self.wfile.write(b"x" if phase == "body" else b"1\r\nx\r\n")
                    self.wfile.flush()
                if phase == "chunked":
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serving.start()
    started = monotonic()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        if phase == "body":
            assert (
                main(
                    [
                        "--base-url",
                        base_url,
                        "--task-id",
                        str(uuid4()),
                        "--timeout",
                        str(budget),
                        "--json",
                    ]
                )
                == 1
            )
            output = capsys.readouterr()
            assert json.loads(output.out)["error"]["code"] == "TIMEOUT"
            assert "TIMEOUT" in output.err
        else:
            client = ReadOnlyClient(base_url, deadline=started + budget)
            with pytest.raises(DiagnosticError, match="^TIMEOUT$"):
                client.get("/api/v1/tasks/test")
        # A socket inactivity timeout would never fire against this response.
        assert monotonic() - started < budget * 3 < chunks * interval
        assert received == ["GET"]
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)
        assert not serving.is_alive()
