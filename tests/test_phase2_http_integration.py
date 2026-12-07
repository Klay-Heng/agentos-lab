"""Phase 2 acceptance over HTTP with the real graph, storage and lifespan.

tests/test_resume.py verifies the same business rules through the Runtime and
governance services. This module drives them through the P2-05 endpoints and
asserts the HTTP contract, persisted state and tool side-effect counts.
"""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.adapters.langgraph import LangGraphWorkflowAdapter
from agentos.api.tasks import get_runtime
from agentos.contracts import TaskStorageError
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import ApprovalStatus, TaskStatus, ToolOperationStatus
from agentos.runtime.service import RuntimeService
from agentos.storage import SQLiteTaskRepository, SQLiteToolOperationRepository


def settings_for(tmp_path):
    return Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )


@pytest.fixture
def settings(tmp_path):
    return settings_for(tmp_path)


@pytest.fixture
def env(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, app


def create_tool_task(client, tool="mock_notify", text="hello"):
    response = client.post(
        "/api/v1/tasks",
        json={"task_type": "demo_tool", "input": {"tool_name": tool, "text": text}},
    )
    assert response.status_code == 201, response.text
    return response.json()


def list_approvals(client, **params):
    response = client.get("/api/v1/approvals", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def decide(client, approval_id, decision="APPROVED", **extra):
    payload = {"decision": decision, "decision_by": "owner", **extra}
    if decision == "REJECTED":
        payload.setdefault("reason", "Owner declined")
    return client.post(f"/api/v1/approvals/{approval_id}/decision", json=payload)


def resume(client, task_id, approval_id):
    return client.post(
        f"/api/v1/tasks/{task_id}/resume", json={"approval_id": str(approval_id)}
    )


def tool_calls(app):
    return len(app.state.tool_executor.calls)


def row_count(settings, table):
    with closing(sqlite3.connect(settings.task_database_path)) as connection:
        return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# --- ALLOW / DENY ---------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "executed"), [("mock_echo", True), ("mock_blocked", False)]
)
def test_direct_policy_completes_over_http_without_approval(env, tool, executed):
    client, app = env

    task = create_tool_task(client, tool)

    assert task["status"] == TaskStatus.SUCCEEDED
    assert task["result"]["executed"] is executed
    assert task["result"]["tool_name"] == tool
    assert task["error"] is None
    assert tool_calls(app) == int(executed)
    assert list_approvals(client, task_id=task["task_id"]) == []
    if not executed:
        assert task["result"]["reason"]


# --- CONFIRM, approval and resume ----------------------------------------


def test_confirm_waits_then_approved_resume_runs_tool_once_on_original_thread(env):
    client, app = env

    waiting = create_tool_task(client)
    assert waiting["status"] == TaskStatus.WAITING_APPROVAL
    assert waiting["result"] is None and waiting["error"] is None
    assert tool_calls(app) == 0

    approvals = list_approvals(client, task_id=waiting["task_id"])
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval["status"] == ApprovalStatus.PENDING
    assert approval["task_id"] == waiting["task_id"]
    assert approval["thread_id"] == waiting["thread_id"]
    assert approval["tool_name"] == "mock_notify"
    assert approval["decision_by"] is None and approval["decided_at"] is None

    decided = decide(client, approval["approval_id"])
    assert decided.status_code == 200
    assert decided.json()["status"] == ApprovalStatus.APPROVED
    assert decided.json()["decision_by"] == "owner"
    # Saving a decision must not execute the tool or resume the workflow.
    assert tool_calls(app) == 0
    still_waiting = client.get(f"/api/v1/tasks/{waiting['task_id']}").json()
    assert still_waiting["status"] == TaskStatus.WAITING_APPROVAL

    resumed = resume(client, waiting["task_id"], approval["approval_id"])
    assert resumed.status_code == 200, resumed.text
    finished = resumed.json()
    assert finished["status"] == TaskStatus.SUCCEEDED
    assert finished["task_id"] == waiting["task_id"]
    assert finished["thread_id"] == waiting["thread_id"]
    assert finished["input"] == waiting["input"]
    assert finished["result"]["executed"] is True
    assert finished["result"]["operation_id"] == approval["operation_id"]
    assert tool_calls(app) == 1

    # The saved task is what a later query returns.
    queried = client.get(f"/api/v1/tasks/{waiting['task_id']}")
    assert queried.status_code == 200
    assert queried.json() == finished


def test_rejected_decision_resumes_into_safe_completion_without_tool_call(env):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]

    decided = decide(client, approval["approval_id"], "REJECTED")
    assert decided.status_code == 200
    assert decided.json()["status"] == ApprovalStatus.REJECTED
    assert decided.json()["reason"] == "Owner declined"
    assert tool_calls(app) == 0

    resumed = resume(client, waiting["task_id"], approval["approval_id"])
    assert resumed.status_code == 200
    finished = resumed.json()
    assert finished["status"] == TaskStatus.SUCCEEDED
    assert finished["result"]["executed"] is False
    assert finished["result"]["reason"] == "Owner declined"
    assert finished["error"] is None
    assert tool_calls(app) == 0


# --- Restart --------------------------------------------------------------


def test_restart_keeps_waiting_task_and_resumes_on_original_ids(settings):
    first = create_app(settings)
    with TestClient(first) as client:
        waiting = create_tool_task(client)
        approval = list_approvals(client, task_id=waiting["task_id"])[0]
        assert tool_calls(first) == 0

    second = create_app(settings)
    with TestClient(second) as client:
        # Restart must not replay the waiting task on its own.
        assert tool_calls(second) == 0
        reread = client.get(f"/api/v1/tasks/{waiting['task_id']}")
        assert reread.status_code == 200
        assert reread.json() == waiting
        assert list_approvals(client, task_id=waiting["task_id"]) == [approval]

        assert decide(client, approval["approval_id"]).status_code == 200
        resumed = resume(client, waiting["task_id"], approval["approval_id"])
        assert resumed.status_code == 200
        finished = resumed.json()
        assert finished["status"] == TaskStatus.SUCCEEDED
        assert finished["task_id"] == waiting["task_id"]
        assert finished["thread_id"] == waiting["thread_id"]
        assert tool_calls(second) == 1
        # No second task or thread was created to "resume" the workflow.
        assert row_count(settings, "tasks") == 1


def test_decision_saved_before_restart_is_still_resumable(settings):
    first = create_app(settings)
    with TestClient(first) as client:
        waiting = create_tool_task(client)
        approval = list_approvals(client, task_id=waiting["task_id"])[0]
        assert decide(client, approval["approval_id"]).status_code == 200

    second = create_app(settings)
    with TestClient(second) as client:
        resumed = resume(client, waiting["task_id"], approval["approval_id"])
        assert resumed.status_code == 200
        assert resumed.json()["status"] == TaskStatus.SUCCEEDED
        assert resumed.json()["result"]["executed"] is True
        assert tool_calls(second) == 1


# --- Duplicate and concurrent requests -----------------------------------


def test_repeated_same_decision_is_idempotent_and_opposite_decision_conflicts(env):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]

    first = decide(client, approval["approval_id"], "APPROVED")
    repeat = decide(
        client, approval["approval_id"], "APPROVED", decision_by="someone-else"
    )
    assert first.status_code == 200
    assert repeat.status_code == 200
    # The original actor, reason and decision time survive a repeated decision.
    assert repeat.json() == first.json()

    opposite = decide(client, approval["approval_id"], "REJECTED")
    assert opposite.status_code == 409
    assert "detail" in opposite.json()
    assert list_approvals(client, task_id=waiting["task_id"])[0] == first.json()
    assert tool_calls(app) == 0


def test_repeated_resume_of_finished_task_conflicts_without_second_tool_call(env):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]
    decide(client, approval["approval_id"])
    first = resume(client, waiting["task_id"], approval["approval_id"])
    assert first.status_code == 200

    again = resume(client, waiting["task_id"], approval["approval_id"])
    assert again.status_code == 409
    assert again.json() == {"detail": "Task cannot resume from this approval"}
    assert tool_calls(app) == 1


def test_concurrent_http_resumes_claim_once_and_execute_tool_once(env, monkeypatch):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]
    decide(client, approval["approval_id"])

    adapter = app.state.runtime._adapter
    original = adapter.validate_resume
    barrier = threading.Barrier(4)

    def validate(task, saved_approval):
        original(task, saved_approval)
        if task.status == TaskStatus.WAITING_APPROVAL:
            barrier.wait(timeout=10)

    monkeypatch.setattr(adapter, "validate_resume", validate)

    def run(_):
        return resume(client, waiting["task_id"], approval["approval_id"]).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(run, range(4)))

    assert sorted(codes) == [200, 409, 409, 409]
    final = client.get(f"/api/v1/tasks/{waiting['task_id']}").json()
    assert final["status"] == TaskStatus.SUCCEEDED
    assert tool_calls(app) == 1


# --- Approval binding validation -----------------------------------------


def test_pending_approval_cannot_resume(env):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]

    response = resume(client, waiting["task_id"], approval["approval_id"])

    assert response.status_code == 409
    assert client.get(f"/api/v1/tasks/{waiting['task_id']}").json() == waiting
    assert tool_calls(app) == 0


def test_unknown_task_and_unknown_approval_return_404(env):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]
    decide(client, approval["approval_id"])

    missing_task = resume(client, uuid4(), approval["approval_id"])
    assert missing_task.status_code == 404
    assert missing_task.json() == {"detail": "Task or approval not found"}

    missing_approval = resume(client, waiting["task_id"], uuid4())
    assert missing_approval.status_code == 404
    assert missing_approval.json() == {"detail": "Task or approval not found"}
    assert tool_calls(app) == 0


def test_approval_from_another_task_cannot_resume_this_one(env):
    client, app = env

    mine = create_tool_task(client, text="mine")
    other = create_tool_task(client, text="other")
    other_approval = list_approvals(client, task_id=other["task_id"])[0]
    decide(client, other_approval["approval_id"])

    response = resume(client, mine["task_id"], other_approval["approval_id"])

    assert response.status_code == 409
    assert client.get(f"/api/v1/tasks/{mine['task_id']}").json() == mine
    assert tool_calls(app) == 0


def test_terminal_task_cannot_resume(env):
    client, app = env

    finished = create_tool_task(client, "mock_echo")
    assert finished["status"] == TaskStatus.SUCCEEDED

    response = resume(client, finished["task_id"], uuid4())

    assert response.status_code == 409
    assert tool_calls(app) == 1


def test_changed_persisted_binding_is_refused_before_execution(env, settings):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]
    decide(client, approval["approval_id"])
    # Simulate a tampered digest in the business database.
    with sqlite3.connect(settings.task_database_path) as connection:
        connection.execute(
            "UPDATE approvals SET request_digest = ? WHERE approval_id = ?",
            ("f" * 64, approval["approval_id"]),
        )

    response = resume(client, waiting["task_id"], approval["approval_id"])

    assert response.status_code == 409
    assert client.get(f"/api/v1/tasks/{waiting['task_id']}").json() == waiting
    assert tool_calls(app) == 0


def test_forged_permission_fields_are_rejected_by_validation(env):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]

    for payload in (
        {"approval_id": approval["approval_id"], "approved": True},
        {"approval_id": approval["approval_id"], "decision": "APPROVED"},
        {
            "approval_id": approval["approval_id"],
            "input": {"tool_name": "mock_echo", "text": "changed"},
        },
        {"approval_id": approval["approval_id"], "thread_id": str(uuid4())},
    ):
        response = client.post(
            f"/api/v1/tasks/{waiting['task_id']}/resume", json=payload
        )
        assert response.status_code == 422, payload

    assert client.get(f"/api/v1/tasks/{waiting['task_id']}").json() == waiting
    assert tool_calls(app) == 0


# --- Failure and uncertain windows ---------------------------------------


def test_tool_failure_saves_safe_failed_task_and_blocks_second_resume(env, monkeypatch):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]
    decide(client, approval["approval_id"])

    executor = app.state.tool_executor
    original = type(executor).__call__

    def fail(self, call):
        original(self, call)
        raise RuntimeError("private tool details")

    monkeypatch.setattr(type(executor), "__call__", fail)

    response = resume(client, waiting["task_id"], approval["approval_id"])

    assert response.status_code == 200
    failed = response.json()
    assert failed["status"] == TaskStatus.FAILED
    assert failed["result"] is None
    assert failed["error"]["code"] == "WORKFLOW_EXECUTION_FAILED"
    assert "private" not in response.text
    assert tool_calls(app) == 1

    monkeypatch.undo()
    again = resume(client, waiting["task_id"], approval["approval_id"])
    assert again.status_code == 409
    assert tool_calls(app) == 1


def test_storage_failure_during_resume_returns_503_and_keeps_waiting(env, monkeypatch):
    client, app = env

    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]
    decide(client, approval["approval_id"])

    repository = app.state.runtime._repository

    def fail(*args, **kwargs):
        raise TaskStorageError("private database path and SQL")

    monkeypatch.setattr(repository, "update_state", fail)

    response = resume(client, waiting["task_id"], approval["approval_id"])

    assert response.status_code == 503
    assert response.json() == {"detail": "Task storage is unavailable"}
    assert "private" not in response.text
    assert "Traceback" not in response.text
    monkeypatch.undo()
    assert client.get(f"/api/v1/tasks/{waiting['task_id']}").json() == waiting
    assert tool_calls(app) == 0


def test_approval_query_storage_failure_returns_safe_503(env, monkeypatch):
    client, app = env

    service = app.state.approval_service
    monkeypatch.setattr(
        service,
        "list_approvals",
        lambda **kwargs: (_ for _ in ()).throw(
            TaskStorageError("private database path and SQL")
        ),
    )

    response = client.get("/api/v1/approvals")

    assert response.status_code == 503
    assert response.json() == {"detail": "Approval storage is unavailable"}
    assert "private" not in response.text


@pytest.mark.parametrize("fault", ["missing", "changed_context"])
def test_checkpoint_inconsistency_returns_409_without_changing_task_or_executing(
    env, settings, fault
):
    client, app = env
    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]
    decided = decide(client, approval["approval_id"])
    assert decided.status_code == 200
    graph = app.state.runtime._adapter._graphs["demo_tool"]
    config = {"configurable": {"thread_id": waiting["thread_id"]}}
    if fault == "missing":
        graph.checkpointer.delete_thread(waiting["thread_id"])
        assert graph.get_state(config).values == {}
    else:
        graph.update_state(
            config, {"input": {"tool_name": "mock_notify", "text": "replaced"}}
        )

    for _ in range(2):
        response = resume(client, waiting["task_id"], approval["approval_id"])
        assert response.status_code == 409
        assert response.json() == {"detail": "Task cannot resume from this approval"}
        assert client.get(f"/api/v1/tasks/{waiting['task_id']}").json() == waiting
        assert list_approvals(client, task_id=waiting["task_id"]) == [decided.json()]
        assert tool_calls(app) == 0
    operation = SQLiteToolOperationRepository(settings.task_database_path).get(
        UUID(approval["operation_id"])
    )
    assert operation.status == ToolOperationStatus.PENDING
    assert row_count(settings, "tasks") == 1


@pytest.mark.parametrize(
    "fault", ["operation_result", "checkpoint_result", "task_result"]
)
def test_post_execution_save_failure_returns_503_and_never_grants_another_execution(
    env, settings, monkeypatch, fault
):
    client, app = env
    waiting = create_tool_task(client)
    approval = list_approvals(client, task_id=waiting["task_id"])[0]
    assert decide(client, approval["approval_id"]).status_code == 200
    assert tool_calls(app) == 0

    with monkeypatch.context() as patch:
        if fault == "checkpoint_result":
            saver = app.state.runtime._adapter._graphs["demo_tool"].checkpointer
            original = saver.put

            def put(config, checkpoint, metadata, new_versions):
                if "result" in checkpoint["channel_values"]:
                    raise sqlite3.OperationalError("private checkpoint failure")
                return original(config, checkpoint, metadata, new_versions)

            patch.setattr(saver, "put", put)
        else:
            # Both table names are fixed test parameters. Fail real SQL writes
            # after the tool has already produced its effect.
            table = "tool_operations" if fault == "operation_result" else "tasks"
            with closing(sqlite3.connect(settings.task_database_path)) as connection:
                connection.execute(
                    f"CREATE TRIGGER fail_final_save BEFORE UPDATE ON {table} "
                    "WHEN NEW.status = 'SUCCEEDED' "
                    "BEGIN SELECT RAISE(ABORT, 'private business failure'); END"
                )
                connection.commit()
        response = resume(client, waiting["task_id"], approval["approval_id"])

    # Remove the fault: a later conflict must come from durable execution state,
    # rather than from a test double that continues rejecting all requests.
    if fault != "checkpoint_result":
        with closing(sqlite3.connect(settings.task_database_path)) as connection:
            connection.execute("DROP TRIGGER fail_final_save")
            connection.commit()
    assert response.status_code == 503
    assert response.json() == {"detail": "Task storage is unavailable"}
    assert "private" not in response.text and "Traceback" not in response.text
    task = client.get(f"/api/v1/tasks/{waiting['task_id']}").json()
    assert task["status"] == TaskStatus.RUNNING
    assert task["task_id"] == waiting["task_id"]
    assert task["thread_id"] == waiting["thread_id"]
    assert task["result"] is None and task["error"] is None
    operation = SQLiteToolOperationRepository(settings.task_database_path).get(
        UUID(approval["operation_id"])
    )
    assert operation.status == (
        ToolOperationStatus.EXECUTING
        if fault == "operation_result"
        else ToolOperationStatus.SUCCEEDED
    )
    if operation.status == ToolOperationStatus.SUCCEEDED:
        assert operation.result.text == "hello"
    for _ in range(2):
        again = resume(client, waiting["task_id"], approval["approval_id"])
        assert again.status_code == 409
        assert again.json() == {"detail": "Task cannot resume from this approval"}
        assert tool_calls(app) == 1
        assert client.get(f"/api/v1/tasks/{waiting['task_id']}").json() == task
    assert row_count(settings, "tasks") == 1


# --- Approval query filters ----------------------------------------------


def test_approval_query_filters_by_task_and_status(env):
    client, app = env

    first = create_tool_task(client, text="first")
    second = create_tool_task(client, text="second")
    pending_first = list_approvals(client, task_id=first["task_id"])[0]
    assert pending_first["status"] == ApprovalStatus.PENDING
    decided = decide(client, pending_first["approval_id"]).json()

    assert len(list_approvals(client)) == 2
    # Filtering by task returns the current record, now carrying the decision.
    assert list_approvals(client, task_id=first["task_id"]) == [decided]
    assert decided["status"] == ApprovalStatus.APPROVED
    assert list_approvals(client, status="PENDING") == [
        list_approvals(client, task_id=second["task_id"])[0]
    ]
    approved = list_approvals(client, status="APPROVED")
    assert approved == [decided]
    assert list_approvals(client, task_id=second["task_id"], status="APPROVED") == []


def test_decision_for_unknown_approval_returns_404(env):
    client, app = env

    response = decide(client, uuid4())

    assert response.status_code == 404
    assert response.json() == {"detail": "Approval not found"}


# --- Phase 1 regression --------------------------------------------------


def test_phase_one_endpoints_and_health_still_work(env):
    client, app = env

    created = client.post(
        "/api/v1/tasks",
        json={"task_type": "demo_echo", "input": {"text": "  hello AgentOS\n"}},
    )
    assert created.status_code == 201
    task = created.json()
    assert task["status"] == TaskStatus.SUCCEEDED
    assert task["result"]["text"] == "hello AgentOS"
    assert task["task_id"] != task["thread_id"]

    queried = client.get(f"/api/v1/tasks/{task['task_id']}")
    assert queried.status_code == 200
    assert queried.json() == task

    assert client.get(f"/api/v1/tasks/{uuid4()}").status_code == 404
    assert client.get("/api/v1/tasks/not-a-uuid").status_code == 422

    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


def test_unregistered_workflow_still_returns_safe_503_without_task(tmp_path):
    settings = settings_for(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        with SqliteSaver.from_conn_string(
            str(settings.checkpoint_database_path)
        ) as saver:
            # An application assembled without governance registers only demo_echo.
            bare = RuntimeService(
                SQLiteTaskRepository(settings.task_database_path),
                LangGraphWorkflowAdapter(saver, graphs={}),
            )
            app.dependency_overrides[get_runtime] = lambda: bare
            response = client.post(
                "/api/v1/tasks",
                json={
                    "task_type": "demo_tool",
                    "input": {"tool_name": "mock_echo", "text": "hello"},
                },
            )
            assert response.status_code == 503
            assert response.json() == {"detail": "Workflow is unavailable"}
            assert row_count(settings, "tasks") == 0
