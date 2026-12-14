"""Managed real-HTTP research demo; online inference is explicitly selected."""

import argparse
import json
import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import uuid4

from agentos.demo.api import ApiClient
from agentos.demo.errors import DemoFailure
from agentos.demo.server import ManagedServer
from agentos.diagnostics.service import inspect_task


def _check(condition, label, result):
    if not condition:
        raise DemoFailure("Research assertion failed: " + label)
    result["assertions"].append(label)


def run_demo(
    run_dir: Path,
    *,
    mode: str,
    keywords: list[str],
    categories: list[str],
    max_papers: int,
    hours: int,
    timeout: float,
    replay_file: Path | None = None,
):
    result = {
        "schema_version": 1,
        "ok": False,
        "mode": mode,
        "run_dir": str(run_dir.resolve()),
        "ids": {},
        "assertions": [],
        "diagnostics": [],
        "processes": [],
        "mock_counts": [],
        "model_call_limit": max_papers,
        "error": None,
        "meaning": (
            "Source/model modes are explicit; email delivery is Mock "
            "and approval client is simulated."
        ),
    }
    deadline = monotonic() + timeout
    servers = []
    try:
        server = ManagedServer(
            run_dir,
            research_options={
                "research_mode": mode,
                "research_daily_call_limit": max_papers,
                "research_replay_file": str(replay_file.resolve())
                if replay_file
                else None,
            },
        )
        servers.append(server)
        server.start(deadline=deadline)
        result["processes"].append(server.pid)
        api = ApiClient(server.base_url, deadline=deadline)
        anchor = datetime.now(UTC) - timedelta(seconds=2)
        request = {
            "task_type": "paper_research",
            "input": {
                "subscription_id": "phase6-demo",
                "recipient": "owner@example.org",
                "keywords": keywords,
                "categories": categories,
                "window": {"kind": "relative", "hours": hours},
                "max_papers": max_papers,
            },
        }
        schedule = api.request(
            "POST",
            "/api/v1/schedules",
            {
                "task_request": request,
                "interval_seconds": 86400,
                "start_at": anchor.isoformat(),
                "enabled": True,
            },
            expected=(201,),
        )
        result["ids"]["schedule_id"] = schedule["schedule_id"]
        path = f"/api/v1/schedules/{schedule['schedule_id']}/fire"
        slot = {"scheduled_for": anchor.isoformat()}
        trigger = api.request("POST", path, slot, expected=(201,))
        task = trigger["task"]
        task_id = task["task_id"]
        result["ids"].update(
            task_id=task_id,
            thread_id=task["thread_id"],
            trigger_id=trigger["trigger_id"],
        )
        _check(
            task["status"] in {"WAITING_APPROVAL", "SUCCEEDED"},
            "task reached approval or an empty result",
            result,
        )
        before = api.request("GET", f"/api/v1/tasks/{task_id}/research")
        _check(
            len(before["model_calls"]) <= max_papers,
            "model call count stayed within the explicit limit",
            result,
        )
        _check(
            all(
                (c["provider"] == "fake") == (mode != "online")
                for c in before["model_calls"]
            ),
            "analysis mode is labelled",
            result,
        )
        duplicate = api.request("POST", path, slot, expected=(200,))
        _check(
            duplicate["duplicate"] and duplicate["task"]["task_id"] == task_id,
            "same slot reused the original task",
            result,
        )
        _check(
            api.request("GET", f"/api/v1/tasks/{task_id}/research") == before,
            "duplicate trigger did not recollect or analyze",
            result,
        )
        diagnostic = inspect_task(
            server.base_url,
            task_id,
            get=lambda p: api.request("GET", p),
            deadline=deadline,
        )
        result["diagnostics"].append(diagnostic)
        _check(diagnostic["ok"], "waiting research evidence verified", result)
        if task["status"] == "WAITING_APPROVAL":
            approvals = api.request("GET", f"/api/v1/approvals?task_id={task_id}")
            _check(len(approvals) == 1, "one approval binds the original task", result)
            approval_id = approvals[0]["approval_id"]
            result["ids"]["approval_id"] = approval_id
            preview = api.request("GET", f"/api/v1/approvals/{approval_id}/preview")
            server.stop(deadline=deadline)
            result["mock_counts"].append(server.counts_snapshot)
            _check(
                not server.forced_shutdown, "first service stopped gracefully", result
            )
            resumed = ManagedServer(
                run_dir, research_options={"research_mode": "disabled"}
            )
            servers.append(resumed)
            resumed.start(deadline=deadline)
            result["processes"].append(resumed.pid)
            api = ApiClient(resumed.base_url, deadline=deadline)
            saved = api.request("GET", f"/api/v1/tasks/{task_id}")
            _check(
                saved["thread_id"] == task["thread_id"]
                and saved["status"] == "WAITING_APPROVAL",
                "restart retained the original waiting thread",
                result,
            )
            api.request(
                "POST",
                f"/api/v1/approvals/{approval_id}/decision",
                {"decision": "APPROVED", "decision_by": "phase6-demo"},
            )
            _check(
                api.request("GET", f"/api/v1/tasks/{task_id}")["status"]
                == "WAITING_APPROVAL",
                "decision alone did not resume execution",
                result,
            )
            finished = api.request(
                "POST", f"/api/v1/tasks/{task_id}/resume", {"approval_id": approval_id}
            )
            _check(
                finished["result"]["status"] == "MOCK_SENT"
                and finished["thread_id"] == task["thread_id"],
                "original task completed Mock delivery",
                result,
            )
            _check(
                finished["result"]["prepared"]["mail"] == preview["arguments"],
                "delivery used the frozen preview",
                result,
            )
            _check(
                api.request("GET", f"/api/v1/tasks/{task_id}/research") == before,
                "resume did not recollect or invoke the model",
                result,
            )
            diagnostic = inspect_task(
                resumed.base_url,
                task_id,
                get=lambda p: api.request("GET", p),
                deadline=deadline,
            )
            result["diagnostics"].append(diagnostic)
            _check(diagnostic["ok"], "finished research evidence verified", result)
        else:
            _check(
                task["result"]["status"] == "NO_NEW_ITEMS",
                "empty research did not request delivery",
                result,
            )
        result["ok"] = True
    except (Exception, KeyboardInterrupt):
        result["error"] = (
            "RESEARCH_DEMO_FAILED; inspect retained databases and diagnostics.log "
            "before any new submission."
        )
    finally:
        for server in servers:
            try:
                server.stop(deadline=deadline)
                if server.forced_shutdown:
                    result["ok"] = False
                    result["error"] = "SERVICE_SHUTDOWN_UNCERTAIN"
            except Exception:
                result["ok"] = False
                result["error"] = "SERVICE_SHUTDOWN_UNCERTAIN"
        if servers:
            last = servers[-1].counts_snapshot
            if not result["mock_counts"] or len(servers) > 1:
                result["mock_counts"].append(last)
        result["services_closed"] = all(not server.running for server in servers)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Research demo: explicit fake, source-only or online inference mode"
    )
    parser.add_argument("--mode", choices=("fake", "source", "online"), default="fake")
    parser.add_argument("--keyword", action="append")
    parser.add_argument("--category", action="append")
    parser.add_argument("--max-papers", type=int)
    parser.add_argument("--lookback-hours", type=int, default=720)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument(
        "--replay-file",
        type=Path,
        help="Saved real-paper snapshot; use with source or online mode",
    )
    args = parser.parse_args(argv)
    if args.replay_file is not None and args.mode == "fake":
        parser.error("Replay files require source or online mode")
    limit = (
        args.max_papers
        if args.max_papers is not None
        else (3 if args.mode == "fake" else 1)
    )
    if (
        not math.isfinite(args.timeout)
        or args.timeout <= 0
        or not 1 <= limit <= 5
        or not 1 <= args.lookback_hours <= 8784
    ):
        parser.error(
            "Use finite positive timeout, 1..5 papers, and 1..8784 lookback hours"
        )
    run_dir = args.run_dir or Path(".runs/phase6") / (
        datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    )
    try:
        run_dir = run_dir.resolve()
        run_dir.mkdir(parents=True, exist_ok=False)
    except OSError:
        print("Cannot create a fresh run directory.", file=sys.stderr)
        return 2
    result = run_demo(
        run_dir,
        mode=args.mode,
        keywords=args.keyword or ["security"],
        categories=args.category or ["cs.CR"],
        max_papers=limit,
        hours=args.lookback_hours,
        timeout=args.timeout,
        replay_file=args.replay_file,
    )
    result["result_file"] = str(run_dir / "result.json")
    try:
        temporary = run_dir / "result.tmp"
        temporary.write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(run_dir / "result.json")
    except OSError:
        result["ok"] = False
        result["error"] = "RESULT_PERSISTENCE_FAILED"
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["ok"] else 1
