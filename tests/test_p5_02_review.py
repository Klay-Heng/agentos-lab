"""Review regressions: process ownership, late effects and retained evidence."""

import json
import multiprocessing
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from time import monotonic, sleep

import pytest

from agentos.demo import runner
from agentos.demo import server as server_module
from agentos.demo.api import ApiClient
from agentos.demo.errors import DemoFailure
from agentos.demo.scenarios import ScenarioContext
from agentos.demo.server import ManagedServer, _serve_process


def _hung_process(channel, run_dir, scheduler_enabled):
    """Test-only process that owns a port but ignores orderly stop requests."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        channel.send(
            {
                "kind": "started",
                "base_url": f"http://127.0.0.1:{listener.getsockname()[1]}",
            }
        )
        sleep(60)


def _slow_mail_process(entered, release, channel, run_dir, scheduler_enabled):
    """Inject only inside this test child; production exposes no fault switch."""
    from agentos.governance.tools import MockMailExecutor

    original = MockMailExecutor.__call__

    def delayed(self, call):
        entered.set()
        if not release.wait(15):
            raise RuntimeError("test did not release mail execution")
        return original(self, call)

    MockMailExecutor.__call__ = delayed
    _serve_process(channel, run_dir, scheduler_enabled)


def test_shutdown_releases_only_the_owned_hung_process(tmp_path, monkeypatch):
    monkeypatch.setattr(server_module, "_serve_process", _hung_process)
    monkeypatch.setattr(server_module, "SHUTDOWN_TIMEOUT", 0.2)
    service = ManagedServer(tmp_path)
    with socket.socket() as unrelated:
        unrelated.bind(("127.0.0.1", 0))
        unrelated.listen(5)
        try:
            service.start(deadline=monotonic() + 15)
            assert service.pid != os.getpid()
            port = int(service.base_url.rsplit(":", 1)[1])
            with pytest.raises(DemoFailure):
                service.stop(deadline=monotonic() - 1)
            assert service.forced_shutdown
            assert not service.running
            assert service.counts_snapshot is None
            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=1)
            with socket.create_connection(unrelated.getsockname(), timeout=1):
                pass
        finally:
            service.stop(deadline=monotonic())


def test_final_counts_include_an_effect_that_finishes_while_shutdown_drains(
    tmp_path, monkeypatch
):
    context = multiprocessing.get_context("spawn")
    entered, release = context.Event(), context.Event()
    monkeypatch.setattr(
        server_module, "_serve_process", partial(_slow_mail_process, entered, release)
    )
    service = ManagedServer(tmp_path)
    try:
        service.start(deadline=monotonic() + 30)
        client = ApiClient(service.base_url, deadline=monotonic() + 30)
        task = client.create_task("paper_briefing", {"recipient": "owner@example.org"})
        approval = client.list_approvals(task_id=task["task_id"])[0]
        client.decide(approval["approval_id"], decision="APPROVED", decision_by="test")
        with ThreadPoolExecutor(max_workers=2) as pool:
            request = pool.submit(
                client.resume, task["task_id"], approval["approval_id"]
            )
            try:
                assert entered.wait(10)
                assert service.counts()["mail_executor"] == 0
                closing = pool.submit(service.stop, deadline=monotonic() - 1)
                try:
                    # Wait until Uvicorn has stopped listening while the
                    # in-flight executor is still blocked. This proves cleanup
                    # began before the effect, rather than depending on the
                    # thread scheduling of stop() versus release.set().
                    port = int(service.base_url.rsplit(":", 1)[1])
                    deadline = monotonic() + 5
                    while True:
                        try:
                            with socket.create_connection(
                                ("127.0.0.1", port), timeout=0.1
                            ):
                                pass
                        except OSError:
                            break
                        assert monotonic() < deadline, (
                            "shutdown did not close the listener"
                        )
                        sleep(0.02)
                    assert not closing.done()
                finally:
                    release.set()
                assert request.result(timeout=15)["result"]["status"] == "MOCK_SENT"
                closing.result(timeout=15)
            finally:
                release.set()
        assert not service.running
        assert service.counts_snapshot == {"summary_processor": 4, "mail_executor": 1}
    finally:
        release.set()
        service.stop(deadline=monotonic())


def test_slow_start_and_proxy_environment_do_not_break_the_first_timer_slot(
    tmp_path, monkeypatch, capsys
):
    original = ManagedServer.start

    def delayed(self, *, deadline):
        sleep(1.1)
        original(self, deadline=deadline)

    monkeypatch.setattr(ManagedServer, "start", delayed)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    code = runner.main(["--scenario", "timer", "--run-dir", str(tmp_path / "timer")])
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result["ok"]
    assert result["mock_calls"][0]["pid"] != os.getpid()
    assert any(
        item["name"] == "timer fires the intended first slot"
        for item in result["assertions"]
    )
    assert json.loads(Path(result["result_file"]).read_text(encoding="utf-8")) == result


def test_interruption_keeps_ids_and_does_not_start_later_scenarios(
    tmp_path, monkeypatch, capsys
):
    original = ScenarioContext.check
    children_before = {process.pid for process in multiprocessing.active_children()}

    def interrupt(self, name, expected, observed):
        if name == "task waits for approval":
            raise KeyboardInterrupt
        original(self, name, expected, observed)

    monkeypatch.setattr(ScenarioContext, "check", interrupt)
    code = runner.main(["--scenario", "all", "--run-dir", str(tmp_path / "all")])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert code == 1 and not result["ok"]
    assert len(result["scenarios"]) == 1
    child = result["scenarios"][0]
    assert child["error"]["type"] == "Interrupted"
    assert child["ids"]["task_id"]
    assert child["mock_calls"][0]["mail_executor"] == 0
    assert not (tmp_path / "all" / "reject").exists()
    assert {
        process.pid for process in multiprocessing.active_children()
    } == children_before
    assert "Traceback" not in captured.err
    assert json.loads(Path(result["result_file"]).read_text(encoding="utf-8")) == result


@pytest.mark.parametrize("stage", ["directory", "diagnostics"])
def test_setup_storage_errors_return_safe_json_and_exit_one(
    tmp_path, monkeypatch, capsys, stage
):
    def fail(*args, **kwargs):
        raise PermissionError("private filesystem detail")

    monkeypatch.setattr(
        runner,
        "_create_session_dir" if stage == "directory" else "_attach_diagnostics",
        fail,
    )
    assert runner.main(["--run-dir", str(tmp_path / "run")]) == 1
    captured = capsys.readouterr()
    assert not json.loads(captured.out)["ok"]
    assert "private filesystem detail" not in captured.out + captured.err


def test_failure_to_save_evidence_is_not_reported_as_success(
    tmp_path, monkeypatch, capsys
):
    def scenario(ctx):
        ctx.remember(task_id="known-task")

    def fail(*args, **kwargs):
        raise OSError("private disk error")

    monkeypatch.setattr(runner, "run_scenario", scenario)
    monkeypatch.setattr(runner, "_save_result", fail)
    assert (
        runner.main(["--scenario", "approve", "--run-dir", str(tmp_path / "run")]) == 1
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert not result["ok"] and result["result_file"] is None
    assert result["ids"]["task_id"] == "known-task"
    assert "private disk error" not in captured.out + captured.err
    assert "private disk error" in (tmp_path / "run" / "diagnostics.log").read_text(
        encoding="utf-8"
    )
