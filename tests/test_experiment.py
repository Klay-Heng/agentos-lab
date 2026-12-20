from fastapi.testclient import TestClient

from agentos.core.config import Settings
from agentos.main import create_app


def test_live_comparison(tmp_path):
    app = create_app(
        Settings(
            _env_file=None,
            task_database_path=tmp_path / "tasks.db",
            checkpoint_database_path=tmp_path / "graph.db",
            scheduler_enabled=False,
        )
    )
    with TestClient(app) as client:
        url = "/api/v1/experiment"
        for data in [{"workers": 0}, {"workers": 13}, {"policy": "bad"}]:
            assert client.post(url, json=data).status_code == 422
        assert (
            client.post(
                url, json={"workers": 8, "compare": True, "limit_echo": True}
            ).status_code
            == 202
        )
        assert client.post(url, json={}).status_code == 409
        app.state.lab.thread.join(240)
        report = client.get(url).json()
        assert not report["busy"]
        assert report["current"]["phase"] == "done"
        priority, fcfs = report["history"]
        assert priority["batch"] == fcfs["batch"]
        for run, first in [(priority, "R01"), (fcfs, "T001")]:
            jobs = run["items"]
            assert len(jobs) == 170
            assert all(j["status"] == "SUCCEEDED" for j in jobs)
            assert any(j["blocks"] for j in jobs)
            assert min(jobs, key=lambda j: j["spans"][0][1])["label"] == first
            for n in range(1, 9):
                spans = sorted((s, e) for j in jobs for w, s, e in j["spans"] if w == n)
                assert spans
                assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:], strict=False))
        assert client.get("/api/v1/workbench").json()["total"] == 0
