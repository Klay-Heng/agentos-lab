"""Command-line orchestration for the phase 5 offline demo (P5-02).

Machine-readable results go to stdout and human logs to stderr. A scenario
failure still emits the IDs and checks gathered so far and exits 1; command
parameter errors exit 2. Raw tracebacks stay in the run directory's local
``diagnostics.log``.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

from agentos import __version__
from agentos.demo.errors import DemoFailure, DemoUsageError
from agentos.demo.scenarios import (
    SCENARIO_ORDER,
    ScenarioContext,
    run_scenario,
)

logger = logging.getLogger("agentos.demo")
diag_logger = logging.getLogger("agentos.demo.diagnostics")
diag_logger.propagate = False

COMMON_UNCONFIRMED = (
    "HTTP reads are not an atomic snapshot; task state may change between calls.",
    "The base URL is only where this run listened; the service is stopped before "
    "the script exits.",
    "Mock call counts are in-process observations, not proof of exactly-once "
    "delivery to a real external service.",
    "Approval decisions come from a simulated approval client, not an "
    "authenticated person.",
)

_SCENARIO_UNCONFIRMED = {
    "restart": (
        "Mock call counters describe two separate service processes; they do not "
        "prove exactly-once delivery.",
    ),
    "timer": (
        "Timer firing depends on real wall-clock scheduling; the recorded slot may "
        "be observed slightly after its anchor.",
    ),
    "dedup": (
        "Trigger and audit records describe accepted facts, not proof of "
        "exactly-once external side effects.",
    ),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="demo_phase5.py",
        description="Run one or all offline AgentOS phase 5 demo scenarios.",
    )
    parser.add_argument(
        "--scenario",
        choices=(*SCENARIO_ORDER, "all"),
        default="all",
        help="Scenario to run (default: all).",
    )
    parser.add_argument(
        "--run-dir",
        type=Path,
        default=None,
        help=(
            "New run directory; it must not exist. Defaults to a fresh directory "
            "under .runs/phase5/."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Positive finite seconds shared by startup, requests and polling.",
    )
    return parser


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _configure_logging() -> None:
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for existing in list(logger.handlers):
        if getattr(existing, "_agentos_demo", False):
            logger.removeHandler(existing)
            existing.close()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    handler._agentos_demo = True
    logger.addHandler(handler)


def _attach_diagnostics(path: Path) -> logging.Handler:
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    handler.setLevel(logging.DEBUG)
    diag_logger.addHandler(handler)
    diag_logger.setLevel(logging.DEBUG)
    return handler


def _detach_diagnostics(handler: logging.Handler) -> None:
    diag_logger.removeHandler(handler)
    handler.close()


def _create_session_dir(requested: Path | None, repo_root: Path) -> Path:
    if requested is not None:
        path = requested.expanduser().resolve()
        try:
            path.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise DemoUsageError(f"run directory already exists: {path}") from exc
        except OSError as exc:
            raise DemoFailure("could not create the run directory") from exc
        return path

    base = (repo_root / ".runs" / "phase5").resolve()
    base.mkdir(parents=True, exist_ok=True)
    for _ in range(10):
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        candidate = base / f"{stamp}-{uuid4().hex[:8]}"
        try:
            candidate.mkdir(exist_ok=False)
        except FileExistsError:
            continue
        return candidate
    raise DemoFailure("could not allocate a unique demo run directory")


def _result(ctx: ScenarioContext) -> dict:
    unconfirmed = [*COMMON_UNCONFIRMED, *_SCENARIO_UNCONFIRMED.get(ctx.scenario, ())]
    unconfirmed.extend(ctx.unconfirmed)
    return {
        "schema_version": 1,
        "scenario": ctx.scenario,
        "ok": ctx.error is None,
        "package_version": ctx.package_version,
        "observed_at": _utcnow_iso(),
        "run_dir": str(ctx.run_dir),
        "base_url": ctx.base_urls[-1] if ctx.base_urls else None,
        "base_urls": list(ctx.base_urls),
        "databases": {
            "business": str(ctx.run_dir / "business.sqlite3"),
            "checkpoints": str(ctx.run_dir / "checkpoints.sqlite3"),
        },
        "approval_client": "simulated",
        "decision_resume": "two separate HTTP requests: decision, then resume",
        "ids": dict(ctx.ids),
        "related_ids": dict(ctx.related_ids),
        "expected": dict(ctx.expected),
        "observed": dict(ctx.observed),
        "assertions": list(ctx.assertions),
        "mock_calls": list(ctx.mock_calls),
        "unconfirmed": unconfirmed,
        "error": ctx.error,
    }


def _run_one(scenario: str, run_dir: Path, timeout: float, *, create_dir: bool) -> dict:
    ctx = ScenarioContext(
        scenario=scenario,
        run_dir=run_dir.resolve(),
        deadline=monotonic() + timeout,
        package_version=__version__,
    )
    try:
        if create_dir:
            run_dir.mkdir(parents=True, exist_ok=False)
        run_scenario(ctx)
    except KeyboardInterrupt:
        ctx.error = {"type": "Interrupted", "message": "interrupted by the user"}
        logger.error("scenario %s interrupted; retained facts are incomplete", scenario)
    except DemoFailure as exc:
        ctx.error = {"type": "DemoFailure", "message": str(exc)}
        diag_logger.exception("scenario %s failed", scenario)
        logger.error("scenario %s failed: %s", scenario, exc)
    except Exception:
        ctx.error = {
            "type": "UnexpectedError",
            "message": "unexpected failure; see diagnostics.log",
        }
        diag_logger.exception("scenario %s crashed", scenario)
        logger.error("scenario %s crashed; see diagnostics.log", scenario)
    return _result(ctx)


def _run_all(session_dir: Path, timeout: float) -> dict:
    children = []
    for scenario in SCENARIO_ORDER:
        child = _run_one(
            scenario,
            session_dir / scenario,
            timeout,
            create_dir=True,
        )
        children.append(child)
        if child["error"] is not None and child["error"]["type"] == "Interrupted":
            break
    ok = all(child["ok"] for child in children)
    return {
        "schema_version": 1,
        "scenario": "all",
        "ok": ok,
        "package_version": __version__,
        "observed_at": _utcnow_iso(),
        "run_dir": str(session_dir.resolve()),
        "approval_client": "simulated",
        "decision_resume": "two separate HTTP requests: decision, then resume",
        "scenarios": children,
        "unconfirmed": list(COMMON_UNCONFIRMED),
        "error": None
        if ok
        else {
            "type": "DemoFailure",
            "message": "one or more scenarios failed",
        },
    }


def _save_result(path: Path, result: dict) -> None:
    """Keep IDs/evidence beside the databases even when stdout is not captured."""
    temporary = path.with_suffix(".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as output:
            output.write(
                json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
            )
            output.write("\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None, *, repo_root: Path | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print(
            "error: --timeout must be a positive finite number of seconds",
            file=sys.stderr,
        )
        return 2

    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[2]
    session_dir = None
    try:
        session_dir = _create_session_dir(args.run_dir, root)
    except DemoUsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (OSError, DemoFailure):
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "scenario": args.scenario,
                    "ok": False,
                    "run_dir": None,
                    "error": {
                        "type": "DemoFailure",
                        "message": "could not prepare the run directory",
                    },
                }
            )
        )
        print("error: could not prepare the run directory", file=sys.stderr)
        return 1
    _configure_logging()
    try:
        handler = _attach_diagnostics(session_dir / "diagnostics.log")
    except OSError:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "scenario": args.scenario,
                    "ok": False,
                    "run_dir": str(session_dir),
                    "error": {
                        "type": "DemoFailure",
                        "message": "could not open diagnostics.log",
                    },
                }
            )
        )
        print("error: could not open diagnostics.log", file=sys.stderr)
        return 1
    try:
        if args.scenario == "all":
            result = _run_all(session_dir, args.timeout)
        else:
            result = _run_one(
                args.scenario, session_dir, args.timeout, create_dir=False
            )
        result["result_file"] = str(session_dir / "result.json")
        try:
            _save_result(session_dir / "result.json", result)
        except OSError:
            diag_logger.exception("could not save result.json")
            result["ok"] = False
            result["result_file"] = None
            result["error"] = {
                "type": "DemoFailure",
                "message": "could not save result.json; stdout retains the known facts",
            }
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    finally:
        _detach_diagnostics(handler)
