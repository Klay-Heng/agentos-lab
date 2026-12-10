"""Phase 5 demo runner acceptance over a real local HTTP service.

Each scenario starts its own Uvicorn process on an ephemeral loopback
port, talks to the original FastAPI routes, and verifies persisted facts plus
the independent in-process Mock call counters. Tests always use a fresh
``tmp_path`` run directory so the developer's data is never touched.
"""

import json
import socket
from pathlib import Path

import pytest

from agentos import __version__
from agentos.demo.api import ApiClient
from agentos.demo.runner import main

SCENARIOS = ("approve", "reject", "restart", "dedup", "timer")


def run_cli(capsys, args):
    """Run the CLI in-process and return (exit_code, parsed stdout JSON)."""
    code = main(args)
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def base_args(tmp_path, scenario, *extra):
    return [
        "--scenario",
        scenario,
        "--run-dir",
        str(tmp_path / scenario),
        "--timeout",
        "30",
        *extra,
    ]


def assert_common_result(result, scenario):
    assert result["schema_version"] == 1
    assert result["scenario"] == scenario
    assert result["ok"] is True
    assert result["error"] is None
    assert result["package_version"] == __version__
    assert result["observed_at"]
    assert result["approval_client"] == "simulated"
    assert result["base_url"].startswith("http://127.0.0.1:")
    assert result["assertions"]
    assert all(item["ok"] for item in result["assertions"])
    assert result["unconfirmed"]
    business = Path(result["databases"]["business"])
    checkpoints = Path(result["databases"]["checkpoints"])
    assert business.is_absolute() and business.name == "business.sqlite3"
    assert checkpoints.is_absolute() and checkpoints.name == "checkpoints.sqlite3"
    assert business.exists() and checkpoints.exists()


def processes(result):
    return {item["process"]: item for item in result["mock_calls"]}


@pytest.mark.parametrize("timeout", ["0", "-1", "nan", "inf"])
def test_cli_rejects_timeout_that_is_not_positive_and_finite(tmp_path, capsys, timeout):
    code = main(
        [
            "--scenario",
            "approve",
            "--run-dir",
            str(tmp_path / "run"),
            "--timeout",
            timeout,
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert not (tmp_path / "run").exists()


def test_cli_rejects_an_existing_run_directory(tmp_path, capsys):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    code = main(["--scenario", "approve", "--run-dir", str(run_dir)])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""


def test_approve_scenario_sends_once_after_the_separate_decision(tmp_path, capsys):
    code, result = run_cli(capsys, base_args(tmp_path, "approve"))
    assert code == 0
    assert_common_result(result, "approve")

    ids = result["ids"]
    assert {"task_id", "thread_id", "approval_id", "operation_id"} <= set(ids)
    assert result["expected"]["result_status"] == "MOCK_SENT"
    assert result["observed"]["status"] == "SUCCEEDED"
    assert result["observed"]["result_status"] == "MOCK_SENT"
    assert result["observed"]["executed"] is True
    assert result["observed"]["decision_sent_mail"] == 0
    counts = processes(result)["demo"]
    assert counts["summary_processor"] == 4
    assert counts["mail_executor"] == 1


def test_reject_scenario_keeps_summaries_and_never_sends(tmp_path, capsys):
    code, result = run_cli(capsys, base_args(tmp_path, "reject"))
    assert code == 0
    assert_common_result(result, "reject")

    assert result["observed"]["status"] == "SUCCEEDED"
    assert result["observed"]["result_status"] == "REJECTED"
    assert result["observed"]["executed"] is False
    counts = processes(result)["demo"]
    assert counts["summary_processor"] == 3
    assert counts["mail_executor"] == 0


def test_restart_reuses_the_original_task_without_re_summarizing(tmp_path, capsys):
    code, result = run_cli(capsys, base_args(tmp_path, "restart"))
    assert code == 0
    assert_common_result(result, "restart")

    assert result["observed"]["task_id_preserved"] is True
    assert result["observed"]["result_status"] == "MOCK_SENT"
    counts = processes(result)
    assert counts["before_restart"]["summary_processor"] == 4
    assert counts["before_restart"]["mail_executor"] == 0
    assert counts["after_restart"]["summary_processor"] == 0
    assert counts["after_restart"]["mail_executor"] == 1
    assert len(result["base_urls"]) == 2
    assert counts["before_restart"]["pid"] != counts["after_restart"]["pid"]
    diagnostics = result["observed"]["diagnostics"]
    assert [report["task"]["status"] for report in diagnostics] == [
        "WAITING_APPROVAL",
        "SUCCEEDED",
    ]
    assert all(report["ok"] for report in diagnostics)
    assert {report["task"]["task_id"] for report in diagnostics} == {
        result["ids"]["task_id"]
    }


def test_dedup_reuses_slot_and_skips_cross_task_papers(tmp_path, capsys):
    code, result = run_cli(capsys, base_args(tmp_path, "dedup"))
    assert code == 0
    assert_common_result(result, "dedup")

    assert {"task_id", "trigger_id", "schedule_id", "approval_id"} <= set(result["ids"])
    assert result["observed"]["same_slot_reused_task"] is True
    assert result["observed"]["second_result_status"] == "NO_NEW_ITEMS"
    assert result["observed"]["trigger_records"] == 2
    assert result["observed"]["processed_items"] == 4
    counts = processes(result)["demo"]
    assert counts["summary_processor"] == 4
    assert counts["mail_executor"] == 0


def test_timer_scenario_fires_through_the_real_scheduler(tmp_path, capsys):
    code, result = run_cli(capsys, base_args(tmp_path, "timer"))
    assert code == 0
    assert_common_result(result, "timer")

    assert {"task_id", "trigger_id", "schedule_id"} <= set(result["ids"])
    assert result["observed"]["trigger_source"] == "timer"
    assert result["observed"]["task_status"] == "WAITING_APPROVAL"
    assert result["observed"]["schedule_disabled"] is True
    counts = processes(result)["demo"]
    assert counts["summary_processor"] == 4
    assert counts["mail_executor"] == 0


def test_all_scenarios_use_isolated_databases(tmp_path, capsys):
    code, result = run_cli(capsys, base_args(tmp_path, "all"))
    assert code == 0
    assert result["scenario"] == "all"
    assert result["ok"] is True
    children = result["scenarios"]
    assert [child["scenario"] for child in children] == list(SCENARIOS)
    assert all(child["ok"] for child in children)

    root = tmp_path / "all"
    assert {Path(child["run_dir"]) for child in children} == {
        root / scenario for scenario in SCENARIOS
    }
    assert len({child["databases"]["business"] for child in children}) == 5
    assert len({child["databases"]["checkpoints"] for child in children}) == 5


def test_approve_scenario_is_repeatable_in_a_new_run_directory(tmp_path, capsys):
    for name in ("first", "second"):
        run_dir = tmp_path / name
        code, result = run_cli(
            capsys,
            [
                "--scenario",
                "approve",
                "--run-dir",
                str(run_dir),
                "--timeout",
                "30",
            ],
        )
        assert code == 0
        assert result["ok"] is True
        assert result["run_dir"] == str(run_dir)
        assert processes(result)["demo"]["mail_executor"] == 1


def test_failed_check_exits_one_keeps_ids_and_releases_the_service(
    tmp_path, capsys, monkeypatch
):
    original = ApiClient.create_task

    def tampered_create_task(self, task_type, input_data):
        task = original(self, task_type, input_data)
        task["status"] = "SUCCEEDED"
        return task

    monkeypatch.setattr(ApiClient, "create_task", tampered_create_task)
    code, result = run_cli(capsys, base_args(tmp_path, "approve"))
    assert code == 1
    assert result["ok"] is False
    assert result["error"]["type"] == "DemoFailure"
    assert result["ids"]["task_id"]
    assert result["mock_calls"]
    assert result["observed"] == {}

    # The failed run keeps the evidence local and never reports success.
    diagnostics = Path(result["run_dir"]) / "diagnostics.log"
    assert diagnostics.exists()
    assert "DemoFailure" in diagnostics.read_text(encoding="utf-8")

    # The service owned by this run is stopped before the CLI returns.
    port = int(result["base_url"].rsplit(":", 1)[1])
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
