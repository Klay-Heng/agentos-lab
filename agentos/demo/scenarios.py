"""Offline demo scenarios over the real HTTP, graph and storage stack.

Each scenario owns its run directory and its own managed service. Checks use
only public HTTP facts plus the demo process's independent Mock counters; the
runner never writes business rows or parses checkpoint tables directly.
"""

from __future__ import annotations

import logging
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agentos.demo.api import ApiClient
from agentos.demo.errors import DemoFailure
from agentos.demo.server import ManagedServer
from agentos.diagnostics import inspect_task

logger = logging.getLogger("agentos.demo")
diag = logging.getLogger("agentos.demo.diagnostics")

RECIPIENT = "owner@example.org"
DECIDER = "reviewer@example.org"
BRIEFING_SCOPE = "paper_briefing:v1"


@dataclass
class ScenarioContext:
    """Incrementally recorded evidence so failures keep the known IDs."""

    scenario: str
    run_dir: Path
    deadline: float
    package_version: str
    ids: dict[str, str] = field(default_factory=dict)
    related_ids: dict[str, str] = field(default_factory=dict)
    assertions: list[dict[str, Any]] = field(default_factory=list)
    mock_calls: list[dict[str, Any]] = field(default_factory=list)
    base_urls: list[str] = field(default_factory=list)
    expected: dict[str, Any] = field(default_factory=dict)
    observed: dict[str, Any] = field(default_factory=dict)
    unconfirmed: list[str] = field(default_factory=list)
    error: dict[str, str] | None = None

    def check(self, name: str, expected: Any, observed: Any) -> None:
        ok = expected == observed
        self.assertions.append(
            {"name": name, "expected": expected, "observed": observed, "ok": ok}
        )
        if not ok:
            raise DemoFailure(f"check failed: {name}")

    def is_true(self, name: str, observed: Any) -> None:
        self.check(name, True, bool(observed))

    def remember(self, **values: Any) -> None:
        self.ids.update(
            {key: str(value) for key, value in values.items() if value is not None}
        )

    def remember_related(self, **values: Any) -> None:
        self.related_ids.update(
            {key: str(value) for key, value in values.items() if value is not None}
        )


@contextmanager
def managed(
    process_name: str, ctx: ScenarioContext, *, scheduler_enabled: bool = False
):
    """Start one service and always stop it while recording its counters."""
    server = ManagedServer(ctx.run_dir, scheduler_enabled=scheduler_enabled)
    started = False
    try:
        server.start(deadline=ctx.deadline)
        started = True
        assert server.base_url is not None
        ctx.base_urls.append(server.base_url)
        yield server
        if "task_id" in ctx.ids:
            client = ApiClient(server.base_url, deadline=ctx.deadline)
            evidence = inspect_task(
                server.base_url,
                ctx.ids["task_id"],
                deadline=ctx.deadline,
                get=lambda path: client.request("GET", path),
            )
            ctx.observed.setdefault("diagnostics", []).append(evidence)
            ctx.is_true("shared read-only evidence verification", evidence["ok"])
    finally:
        active_error = sys.exc_info()[0] is not None
        try:
            server.stop(deadline=ctx.deadline)
        except DemoFailure:
            diag.exception("could not stop the %s service", process_name)
            if not active_error:
                raise
        finally:
            snapshot = server.counts_snapshot
            if server.forced_shutdown:
                ctx.unconfirmed.append(
                    "The owned service required forced termination; final Mock counts "
                    "and in-flight write outcomes are unavailable. Inspect the "
                    "retained databases without replaying uncertain work."
                )
            if server.pid is not None:
                if snapshot is None:
                    ctx.unconfirmed.append(
                        f"Final Mock counters for service pid={server.pid} "
                        "are unavailable."
                    )
                ctx.mock_calls.append(
                    {
                        "process": process_name,
                        "pid": server.pid,
                        "base_url": server.base_url,
                        "started": started,
                        "summary_processor": None,
                        "mail_executor": None,
                        **(snapshot or {}),
                    }
                )


def _briefing_input(dataset: str) -> dict[str, Any]:
    return {"dataset": dataset, "recipient": RECIPIENT}


def _briefing_request(dataset: str) -> dict[str, Any]:
    return {"task_type": "paper_briefing", "input": _briefing_input(dataset)}


def _single_pending_approval(
    ctx: ScenarioContext, client: ApiClient, task: dict
) -> dict:
    approvals = client.list_approvals(task_id=task["task_id"])
    ctx.check("one approval recorded", 1, len(approvals))
    approval = approvals[0]
    ctx.check("approval is pending", "PENDING", approval["status"])
    ctx.check(
        "approval belongs to the original task", task["task_id"], approval["task_id"]
    )
    ctx.check(
        "approval belongs to the original thread",
        task["thread_id"],
        approval["thread_id"],
    )
    ctx.remember(
        approval_id=approval["approval_id"],
        operation_id=approval["operation_id"],
    )
    return approval


def _event_counts(events: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in events:
        event_type = event["event_type"]
        counts[event_type] = counts.get(event_type, 0) + 1
    return counts


def _event_index(events: list[dict], event_type: str) -> int:
    for index, event in enumerate(events):
        if event["event_type"] == event_type:
            return index
    raise DemoFailure(f"missing {event_type} audit event")


def run_approve(ctx: ScenarioContext) -> None:
    ctx.expected = {
        "decision_sent_mail": 0,
        "result_status": "MOCK_SENT",
        "mail_executor_calls": 1,
        "summary_processor_calls": 4,
    }
    with managed("demo", ctx) as server:
        client = ApiClient(server.base_url, deadline=ctx.deadline)
        task = client.create_task("paper_briefing", _briefing_input("security_demo"))
        ctx.remember(task_id=task["task_id"], thread_id=task["thread_id"])
        ctx.check("task waits for approval", "WAITING_APPROVAL", task["status"])
        ctx.check(
            "summary processor ran once per new paper",
            4,
            server.counts()["summary_processor"],
        )

        approval = _single_pending_approval(ctx, client, task)
        preview = client.preview(approval["approval_id"])
        frozen = preview["arguments"]
        ctx.check(
            "preview binds the original task", task["task_id"], preview["task_id"]
        )
        ctx.check("preview recipient matches the task", RECIPIENT, frozen["recipient"])
        ctx.check("preview has not sent", 0, server.counts()["mail_executor"])

        decided = client.decide(
            approval["approval_id"], decision="APPROVED", decision_by=DECIDER
        )
        ctx.check("approval decision persisted", "APPROVED", decided["status"])
        ctx.check("decision alone sends nothing", 0, server.counts()["mail_executor"])

        finished = client.resume(task["task_id"], approval["approval_id"])
        ctx.check("task succeeds after resume", "SUCCEEDED", finished["status"])
        result = finished["result"]
        ctx.check("result reports a mock send", "MOCK_SENT", result["status"])
        ctx.check("mail executed", True, result["executed"])
        mail_calls = server.mail_arguments()
        ctx.check("exactly one mail execution", 1, len(mail_calls))
        ctx.check("executed mail equals frozen preview", True, mail_calls[0] == frozen)
        ctx.check(
            "summary is not recomputed on resume",
            4,
            server.counts()["summary_processor"],
        )
        ctx.check(
            "task detail keeps the same result",
            True,
            client.get_task(task["task_id"])["result"] == result,
        )

        repeated = client.request(
            "POST",
            f"/api/v1/tasks/{task['task_id']}/resume",
            {"approval_id": approval["approval_id"]},
            expected=(409,),
        )
        ctx.is_true("duplicate resume is refused", bool(repeated.get("detail")))
        ctx.check(
            "duplicate resume does not send again", 1, len(server.mail_arguments())
        )

        events = client.timeline(task["task_id"])
        counts = _event_counts(events)
        ctx.check("approval recorded once", 1, counts.get("approval_approved", 0))
        ctx.check("workflow resumed once", 1, counts.get("workflow_resumed", 0))
        ctx.check(
            "tool operation started once", 1, counts.get("tool_operation_started", 0)
        )
        ctx.check("task success recorded once", 1, counts.get("task_succeeded", 0))
        ctx.is_true(
            "approval decision precedes resume",
            _event_index(events, "approval_approved")
            < _event_index(events, "workflow_resumed"),
        )
        ctx.observed = {
            "status": finished["status"],
            "result_status": result["status"],
            "executed": result["executed"],
            "decision_sent_mail": 0,
            "mail_executor_calls": len(mail_calls),
        }


def run_reject(ctx: ScenarioContext) -> None:
    ctx.expected = {
        "result_status": "REJECTED",
        "executed": False,
        "mail_executor_calls": 0,
        "summary_processor_calls": 3,
    }
    with managed("demo", ctx) as server:
        client = ApiClient(server.base_url, deadline=ctx.deadline)
        task = client.create_task(
            "paper_briefing", _briefing_input("security_rejected")
        )
        ctx.remember(task_id=task["task_id"], thread_id=task["thread_id"])
        ctx.check("task waits for approval", "WAITING_APPROVAL", task["status"])
        ctx.check(
            "summary processor ran once per new paper",
            3,
            server.counts()["summary_processor"],
        )

        approval = _single_pending_approval(ctx, client, task)
        frozen = client.preview(approval["approval_id"])["arguments"]
        ctx.is_true("a rejection still has a frozen mail", bool(frozen["subject"]))

        decided = client.decide(
            approval["approval_id"],
            decision="REJECTED",
            decision_by=DECIDER,
            reason="Owner declined the briefing.",
        )
        ctx.check("rejection persisted", "REJECTED", decided["status"])
        finished = client.resume(task["task_id"], approval["approval_id"])
        ctx.check("task succeeds after rejection", "SUCCEEDED", finished["status"])
        result = finished["result"]
        ctx.check("result reports a rejection", "REJECTED", result["status"])
        ctx.check("mail not executed", False, result["executed"])
        ctx.check("rejection sends nothing", 0, len(server.mail_arguments()))
        ctx.check(
            "summaries are not recomputed by rejection",
            3,
            server.counts()["summary_processor"],
        )

        stored = client.list_processed_items(scope=BRIEFING_SCOPE)
        ctx.check("rejection keeps the saved summaries", 3, len(stored))

        events = client.timeline(task["task_id"])
        counts = _event_counts(events)
        ctx.check("rejection recorded once", 1, counts.get("approval_rejected", 0))
        ctx.check("task success recorded once", 1, counts.get("task_succeeded", 0))
        ctx.check(
            "rejection never starts the tool executor",
            0,
            sum(
                count
                for kind, count in counts.items()
                if kind.startswith("tool_operation_")
            ),
        )
        ctx.observed = {
            "status": finished["status"],
            "result_status": result["status"],
            "executed": result["executed"],
            "mail_executor_calls": 0,
        }


def run_restart(ctx: ScenarioContext) -> None:
    ctx.expected = {
        "task_id_preserved": True,
        "result_status": "MOCK_SENT",
        "summary_processor_calls_after_restart": 0,
        "mail_executor_calls_after_restart": 1,
    }
    with managed("before_restart", ctx) as server:
        client = ApiClient(server.base_url, deadline=ctx.deadline)
        task = client.create_task("paper_briefing", _briefing_input("security_demo"))
        ctx.remember(task_id=task["task_id"], thread_id=task["thread_id"])
        ctx.check("task waits for approval", "WAITING_APPROVAL", task["status"])
        approval = _single_pending_approval(ctx, client, task)
        frozen = client.preview(approval["approval_id"])["arguments"]
        ctx.check(
            "first process summarized four papers",
            4,
            server.counts()["summary_processor"],
        )
        ctx.check("first process sent nothing", 0, server.counts()["mail_executor"])
        before_events = client.timeline(task["task_id"])

    with managed("after_restart", ctx) as server:
        client = ApiClient(server.base_url, deadline=ctx.deadline)
        restored = client.get_task(task["task_id"])
        ctx.check("restart reads the same task", True, restored == task)
        ctx.check(
            "restart does not re-summarize",
            0,
            server.counts()["summary_processor"],
        )
        ctx.check("restart has not sent", 0, server.counts()["mail_executor"])
        ctx.check(
            "history is preserved",
            True,
            client.timeline(task["task_id"]) == before_events,
        )
        ctx.check(
            "frozen preview survives restart",
            True,
            client.preview(approval["approval_id"])["arguments"] == frozen,
        )

        decided = client.decide(
            approval["approval_id"], decision="APPROVED", decision_by=DECIDER
        )
        ctx.check("approval decision persisted", "APPROVED", decided["status"])
        finished = client.resume(task["task_id"], approval["approval_id"])
        ctx.check("task succeeds after restart", "SUCCEEDED", finished["status"])
        result = finished["result"]
        ctx.check("result reports a mock send", "MOCK_SENT", result["status"])
        ctx.check(
            "restart preserves the original thread",
            task["thread_id"],
            finished["thread_id"],
        )
        ctx.check(
            "restart sends the frozen mail", True, server.mail_arguments() == [frozen]
        )
        ctx.check(
            "restart result keeps the frozen mail",
            True,
            result["prepared"]["mail"] == frozen,
        )
        ctx.check(
            "restart process sends exactly once",
            1,
            server.counts()["mail_executor"],
        )
        ctx.check(
            "restart process does not re-summarize",
            0,
            server.counts()["summary_processor"],
        )
        after_events = client.timeline(task["task_id"])
        ctx.check(
            "restart appends only new facts",
            True,
            after_events[: len(before_events)] == before_events,
        )
        ctx.observed = {
            **ctx.observed,
            "status": finished["status"],
            "result_status": result["status"],
            "executed": result["executed"],
            "task_id_preserved": restored["task_id"] == task["task_id"],
            "summary_processor_calls_after_restart": 0,
            "mail_executor_calls_after_restart": 1,
        }


def run_dedup(ctx: ScenarioContext) -> None:
    ctx.expected = {
        "same_slot_reused_task": True,
        "second_result_status": "NO_NEW_ITEMS",
        "trigger_records": 2,
        "processed_items": 4,
        "summary_processor_calls": 4,
        "mail_executor_calls": 0,
    }
    anchor = datetime(2020, 1, 1, tzinfo=UTC)
    interval = 600
    with managed("demo", ctx) as server:
        client = ApiClient(server.base_url, deadline=ctx.deadline)
        schedule = client.create_schedule(
            {
                "task_request": _briefing_request("security_demo"),
                "interval_seconds": interval,
                "start_at": anchor.isoformat(),
                "enabled": True,
            }
        )
        schedule_id = schedule["schedule_id"]
        ctx.remember(schedule_id=schedule_id)

        first_status, first = client.fire_schedule(schedule_id, anchor.isoformat())
        ctx.check("first slot accepted", 201, first_status)
        ctx.check("first slot is not a duplicate", False, first["duplicate"])
        first_task = first["task"]
        ctx.remember(
            task_id=first_task["task_id"],
            thread_id=first_task["thread_id"],
            trigger_id=first["trigger_id"],
        )
        ctx.check(
            "first task waits for approval",
            "WAITING_APPROVAL",
            first_task["status"],
        )
        _single_pending_approval(ctx, client, first_task)

        same_status, same = client.fire_schedule(schedule_id, anchor.isoformat())
        ctx.check("same slot reentry returns HTTP 200", 200, same_status)
        ctx.check("same slot is marked duplicate", True, same["duplicate"])
        ctx.check(
            "same slot reuses the original task",
            first_task["task_id"],
            same["task"]["task_id"],
        )

        second_slot = anchor + timedelta(seconds=interval)
        second_status, second = client.fire_schedule(
            schedule_id, second_slot.isoformat()
        )
        ctx.check("next slot accepted", 201, second_status)
        second_task = second["task"]
        ctx.remember_related(
            duplicate_task_id=second_task["task_id"],
            duplicate_trigger_id=second["trigger_id"],
        )
        ctx.check(
            "next slot creates a different task",
            True,
            second_task["task_id"] != first_task["task_id"],
        )
        second_result = second_task["result"] or {}
        ctx.check(
            "cross-task briefing finds no new items",
            "NO_NEW_ITEMS",
            second_result.get("status"),
        )

        triggers = client.list_triggers(schedule_id=schedule_id)
        ctx.check("two slots produced two triggers", 2, len(triggers))
        ctx.check(
            "duplicate reentry added no trigger",
            2,
            len({record["trigger_id"] for record in triggers}),
        )
        ctx.check(
            "trigger slots stay unique",
            2,
            len({record["scheduled_for"] for record in triggers}),
        )

        stored = client.list_processed_items(scope=BRIEFING_SCOPE)
        ctx.check("papers are stored once", 4, len(stored))
        ctx.check(
            "cross-task duplicates are not re-summarized",
            4,
            server.counts()["summary_processor"],
        )
        ctx.check("dedup never sends", 0, server.counts()["mail_executor"])

        second_events = client.timeline(second_task["task_id"])
        duplicates = [
            event
            for event in second_events
            if event["event_type"] == "duplicate_item_skipped"
        ]
        ctx.check("cross-task duplicate observations recorded", 4, len(duplicates))
        ctx.check(
            "duplicate observations point to the first task",
            [first_task["task_id"]],
            sorted({event["details"]["owner_task_id"] for event in duplicates}),
        )
        ctx.check(
            "second task needs no approval",
            0,
            len(client.list_approvals(task_id=second_task["task_id"])),
        )

        ctx.observed = {
            "first_task_status": first_task["status"],
            "second_task_status": second_task["status"],
            "second_result_status": second_result.get("status"),
            "same_slot_reused_task": True,
            "trigger_records": len(triggers),
            "processed_items": len(stored),
            "summary_processor_calls": server.counts()["summary_processor"],
            "mail_executor_calls": len(server.mail_arguments()),
        }


def run_timer(ctx: ScenarioContext) -> None:
    ctx.expected = {
        "trigger_source": "timer",
        "task_status": "WAITING_APPROVAL",
        "schedule_disabled": True,
        "summary_processor_calls": 4,
        "mail_executor_calls": 0,
    }
    with managed("demo", ctx, scheduler_enabled=True) as server:
        client = ApiClient(server.base_url, deadline=ctx.deadline)
        # Startup may take seconds on a cold interpreter; anchor only after
        # the real scheduler and HTTP service have confirmed readiness.
        start_at = datetime.now(UTC) + timedelta(seconds=1)
        schedule = client.create_schedule(
            {
                "task_request": _briefing_request("security_demo"),
                "interval_seconds": 3600,
                "start_at": start_at.isoformat(),
                "enabled": True,
            }
        )
        schedule_id = schedule["schedule_id"]
        ctx.remember(schedule_id=schedule_id)

        records = client.poll(
            lambda: client.list_triggers(schedule_id=schedule_id),
            lambda value: len(value) >= 1,
            description="the real APScheduler timer trigger",
        )
        record = records[0]
        ctx.remember(trigger_id=record["trigger_id"])
        ctx.check("timer records its source", "timer", record["source"])
        ctx.check(
            "timer fires the intended first slot",
            True,
            datetime.fromisoformat(record["scheduled_for"]) == start_at,
        )

        task = client.poll(
            lambda: client.get_task(record["task_id"]),
            lambda value: (
                value["status"] in ("WAITING_APPROVAL", "SUCCEEDED", "FAILED")
            ),
            description="the timer task to reach a stable state",
        )
        ctx.remember(task_id=task["task_id"], thread_id=task["thread_id"])
        ctx.check("timer task waits for approval", "WAITING_APPROVAL", task["status"])

        _single_pending_approval(ctx, client, task)
        ctx.check(
            "timer preprocessing summarized once",
            4,
            server.counts()["summary_processor"],
        )
        ctx.check("timer did not send", 0, server.counts()["mail_executor"])

        events = client.timeline(task["task_id"])
        accepted = next(
            (event for event in events if event["event_type"] == "trigger_accepted"),
            None,
        )
        ctx.check("timer acceptance is audited", True, accepted is not None)
        assert accepted is not None
        ctx.check(
            "audit binds the trigger", record["trigger_id"], accepted["trigger_id"]
        )
        ctx.check("audit binds the schedule", schedule_id, accepted["schedule_id"])
        ctx.check("audit source is timer", "timer", accepted["details"]["source"])

        ctx.is_true(
            "scheduler is running before shutdown",
            server.scheduler_running,
        )
        disabled = client.set_schedule_enabled(schedule_id, False)
        ctx.check("schedule disabled", False, disabled["enabled"])
        ctx.observed = {
            "trigger_source": record["source"],
            "task_status": task["status"],
            "schedule_disabled": disabled["enabled"] is False,
            "summary_processor_calls": server.counts()["summary_processor"],
            "mail_executor_calls": len(server.mail_arguments()),
        }
    ctx.is_true(
        "scheduler process released on shutdown",
        not server.running,
    )


SCENARIO_RUNNERS = {
    "approve": run_approve,
    "reject": run_reject,
    "restart": run_restart,
    "dedup": run_dedup,
    "timer": run_timer,
}
SCENARIO_ORDER = ("approve", "reject", "restart", "dedup", "timer")


def run_scenario(ctx: ScenarioContext) -> None:
    SCENARIO_RUNNERS[ctx.scenario](ctx)
