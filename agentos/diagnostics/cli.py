"""Argument parsing and rendering for the read-only inspector."""

import argparse
import json
import sys
from uuid import UUID

from agentos.diagnostics.http import validate_base_url, validate_timeout
from agentos.diagnostics.service import inspect_task


class _UsageError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default includes the supplied value (possibly credentials).
        raise _UsageError


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description="Inspect saved task evidence (GET only)")
    parser.add_argument("--base-url", required=True, type=validate_base_url)
    parser.add_argument("--task-id", required=True, type=UUID)
    parser.add_argument("--timeout", default=60, type=float)
    parser.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
        validate_timeout(args.timeout)
    except SystemExit as exc:
        return int(exc.code)
    except ValueError:
        print(
            "Invalid arguments: check URL, UUID and finite positive timeout; "
            "use --help for usage.",
            file=sys.stderr,
        )
        return 2
    report = inspect_task(args.base_url, args.task_id, timeout=args.timeout)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    else:
        print(f"Task: {report['task']['task_id']}")
        print(f"Diagnostic completed: {report['ok']} (does not mean task succeeded)")
        # Text output retains exactly the same redaction and evidence scope.
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    if report["error"]:
        print(f"Diagnostic failed: {report['error']['code']}", file=sys.stderr)
    return 0 if report["ok"] else 1
