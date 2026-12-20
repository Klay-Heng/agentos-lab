from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.main import create_app
from scripts.workbench import classroom

URL = "/api/v1/workbench"


def test_empty_workbench_is_read_only(tmp_path):
    settings = Settings(
        _env_file=None,
        task_database_path=tmp_path / "tasks.db",
        checkpoint_database_path=tmp_path / "checkpoints.db",
    )
    with TestClient(create_app(settings)) as client:
        assert "/workbench/app.js" in client.get("/").text
        for asset in ("app.js", "ui.js", "task.js", "overview.js", "style.css"):
            assert client.get("/workbench/" + asset).status_code == 200
        assert client.get(URL).json()["total"] == 0
        assert client.get(URL, params={"limit": 101}).status_code == 422
        assert client.get(URL, params={"status": "invalid"}).status_code == 422


def test_classroom_query_and_restart(tmp_path):
    with TestClient(classroom(tmp_path)) as client:
        snapshot = client.get(URL).json()
        assert snapshot["pending"] == snapshot["counts"]["WAITING_APPROVAL"] == 2
        assert snapshot["total"] == 8
        assert "input" not in snapshot["tasks"][0]
        assert (
            client.get(URL + "?limit=1&offset=1").json()["tasks"]
            == snapshot["tasks"][1:2]
        )
        assert snapshot["events"][0]["seq"] > snapshot["events"][1]["seq"]
        (task,) = client.get(URL + "?search=paper_briefing").json()["tasks"]
        task_id = task["task_id"]
        (approval,) = client.get("/api/v1/approvals?task_id=" + task_id).json()
        path = "/api/v1/approvals/" + approval["approval_id"]
        assert (
            client.get(path + "/preview").json()["request_digest"]
            == approval["request_digest"]
        )
        assert client.post(
            path + "/decision",
            json={"decision": "APPROVED", "decision_by": "workbench"},
        ).is_success
        assert client.get(URL).json()["pending"] == 1
        assert client.get(URL + "?status=WAITING_APPROVAL").json()["total"] == 2
        assert not client.app.state.mail_executor.calls

    with TestClient(classroom(tmp_path)) as client:
        assert client.get(URL).json()["total"] == 8
        response = client.post(
            f"/api/v1/tasks/{task_id}/resume",
            json={"approval_id": approval["approval_id"]},
        )
        assert response.json()["thread_id"] == task["thread_id"]
        assert len(client.app.state.mail_executor.calls) == 1
        query = client.get(URL, params={"search": task["thread_id"]}).json()
        assert query["tasks"][0]["status"] == "SUCCEEDED"
        assert query["events"][0]["event_type"] == "task_succeeded"


def test_manual_slot_reuses_original_task_in_overview(tmp_path):
    with TestClient(classroom(tmp_path)) as client:
        plan = client.post(
            "/api/v1/schedules",
            json={
                "task_request": {"task_type": "demo_echo", "input": {"text": "OS"}},
                "interval_seconds": 300,
                "start_at": "2025-01-01T00:00:00Z",
                "enabled": True,
            },
        ).json()
        path = f"/api/v1/schedules/{plan['schedule_id']}/fire"
        slot = {"scheduled_for": plan["start_at"]}
        first = client.post(path, json=slot).json()
        second = client.post(path, json=slot).json()
        assert not first["duplicate"] and second["duplicate"]
        snapshot = client.get(URL).json()
        assert snapshot["total"] == 9
        task = snapshot["tasks"][0]
        assert task["source"] == "manual"
        assert task["task_id"] == first["task"]["task_id"] == second["task"]["task_id"]
