"""Review regressions for positive contradictions and partial diagnostics."""

from uuid import UUID

import pytest
from test_p5_03_diagnostics import create, get_from
from test_p5_03_diagnostics import env as env

from agentos.diagnostics import DiagnosticError, inspect_task, read_timeline


@pytest.mark.parametrize("task_type", ["demo_tool", "paper_briefing"])
@pytest.mark.parametrize(
    "kind,status",
    [
        ("task_succeeded", "WAITING_APPROVAL"),
        ("tool_operation_started", "WAITING_APPROVAL"),
        ("tool_operation_started", "RUNNING"),
    ],
)
def test_stable_task_cannot_confirm_terminal_or_unauthorized_execution(
    env, task_type, kind, status
):
    app, client, _ = env
    task = create(
        client,
        task_type,
        {"tool_name": "mock_notify", "text": "sample"}
        if task_type == "demo_tool"
        else None,
    )

    def get(path):
        data = get_from(client)(path)
        if path == f"/api/v1/tasks/{task['task_id']}":
            data["status"] = status
        if "/events?" in path:
            for item in data["items"]:
                if item["event_type"] == (
                    "task_started"
                    if kind == "task_succeeded"
                    else "tool_policy_confirmation_required"
                ):
                    item["event_type"] = kind
                    if kind == "task_succeeded":
                        item["details"] = {
                            "previous_status": "RUNNING",
                            "next_status": "SUCCEEDED",
                        }
        return data

    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert not report["ok"] and report["error"]["code"] == "EVIDENCE_CONFLICT"
    assert client.get(f"/api/v1/tasks/{task['task_id']}").json() == task
    assert app.state.mail_executor.calls == app.state.tool_executor.calls == ()


@pytest.mark.parametrize("status", ["CREATED", "RUNNING"])
@pytest.mark.parametrize("changing", [False, True])
def test_task_snapshots_cannot_contradict_committed_terminal_events(
    env, status, changing
):
    _, client, _ = env
    task = create(client, "demo_echo", {"text": "hello"})
    reads = 0

    def get(path):
        nonlocal reads
        data = get_from(client)(path)
        if path == f"/api/v1/tasks/{task['task_id']}":
            reads += 1
            if not changing or reads == 1:
                data.update(status=status, result=None)
        if changing and "/events?" in path:
            for item in data["items"]:
                if item["event_type"] == "task_succeeded":
                    item["event_type"] = "task_failed"
                    item["details"] = {
                        "previous_status": "RUNNING",
                        "next_status": "FAILED",
                    }
        return data

    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert not report["ok"] and report["error"]["code"] == "EVIDENCE_CONFLICT"


def test_missing_audit_history_does_not_excuse_missing_required_saved_approval(env):
    _, client, _ = env
    task = create(client, "demo_tool", {"tool_name": "mock_notify", "text": "sample"})
    approval = client.get(f"/api/v1/approvals?task_id={task['task_id']}").json()[0]
    client.post(
        f"/api/v1/approvals/{approval['approval_id']}/decision",
        json={"decision": "APPROVED", "decision_by": "reviewer"},
    )
    client.post(
        f"/api/v1/tasks/{task['task_id']}/resume",
        json={"approval_id": approval["approval_id"]},
    )
    hide_approval = False

    def get(path):
        if "/events?" in path:
            return {"items": [], "next_after_seq": 0}
        if hide_approval and path.startswith("/api/v1/approvals?"):
            return []
        return get_from(client)(path)

    assert inspect_task("http://testserver", task["task_id"], get=get)["ok"]
    hide_approval = True
    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert not report["ok"] and report["error"]["code"] == "EVIDENCE_CONFLICT"


def test_opposite_terminal_facts_conflict_even_during_changing_reads(env):
    _, client, _ = env
    task = create(client, "demo_echo", {"text": "hello"})
    reads = 0

    def get(path):
        nonlocal reads
        data = get_from(client)(path)
        if path == f"/api/v1/tasks/{task['task_id']}":
            reads += 1
            if reads == 1:
                data.update(status="RUNNING", result=None)
        if "/events?" in path:
            for item in data["items"]:
                if item["event_type"] == "task_started":
                    item["event_type"] = "task_failed"
                    item["details"] = {
                        "previous_status": "RUNNING",
                        "next_status": "FAILED",
                    }
        return data

    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert not report["ok"] and report["error"]["code"] == "EVIDENCE_CONFLICT"


def test_approval_changes_cannot_excuse_a_conflicting_immutable_terminal_task(env):
    _, client, _ = env
    task = create(client, "demo_tool", {"tool_name": "mock_notify", "text": "sample"})
    approval = client.get(f"/api/v1/approvals?task_id={task['task_id']}").json()[0]
    client.post(
        f"/api/v1/approvals/{approval['approval_id']}/decision",
        json={"decision": "APPROVED", "decision_by": "reviewer"},
    )
    client.post(
        f"/api/v1/tasks/{task['task_id']}/resume",
        json={"approval_id": approval["approval_id"]},
    )
    reads = 0

    def get(path):
        nonlocal reads
        data = get_from(client)(path)
        if path.startswith("/api/v1/approvals?"):
            reads += 1
            if reads == 1:
                data[0].update(
                    status="PENDING",
                    decided_at=None,
                    decision_by=None,
                    reason=None,
                    updated_at=data[0]["created_at"],
                )
        if "/events?" in path:
            for item in data["items"]:
                if item["event_type"] == "task_succeeded":
                    item["event_type"] = "task_failed"
                    item["details"] = {
                        "previous_status": "RUNNING",
                        "next_status": "FAILED",
                    }
        return data

    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert not report["ok"] and report["error"]["code"] == "EVIDENCE_CONFLICT"


@pytest.mark.parametrize("failure_path", ["preview", "events"])
def test_late_query_failure_retains_known_approval_ids_as_partial_facts(
    env, failure_path
):
    _, client, _ = env
    task = create(client)
    approval = client.get(f"/api/v1/approvals?task_id={task['task_id']}").json()[0]

    def get(path):
        if (failure_path == "preview" and path.endswith("/preview")) or (
            failure_path == "events" and "/events?" in path
        ):
            raise DiagnosticError("HTTP_503")
        return get_from(client)(path)

    report = inspect_task("http://testserver", task["task_id"], get=get)
    assert not report["ok"] and report["error"]["code"] == "HTTP_503"
    assert report["correlations"]["partial"]
    observed = report["correlations"]["approvals"][0]
    assert observed["approval_id"] == approval["approval_id"]
    assert observed["operation_id"] == approval["operation_id"]
    assert not observed["preview_digest_verified"]
    assert report["tool_execution"] is None


@pytest.mark.parametrize("limit", [1.0, 1.5, "3"])
def test_shared_paginator_rejects_noninteger_limits_before_query(limit):
    calls = []

    def get(path):
        calls.append(path)
        return {"items": [], "next_after_seq": 0}

    with pytest.raises(ValueError, match="limit"):
        read_timeline(get, UUID(int=1), limit=limit)
    assert not calls
