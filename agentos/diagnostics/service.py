"""Inspect saved public facts without authorizing, resuming or replaying work."""

from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from agentos.audit import audit_event_id
from agentos.diagnostics.http import (
    DiagnosticError,
    ReadOnlyClient,
    validate_base_url,
    validate_timeout,
)
from agentos.diagnostics.query import Get, query, read_timeline, require
from agentos.governance.bindings import (
    BRIEFING_SEND_KEY,
    DEMO_TOOL_CALL_KEY,
    approval_id_for,
    build_mail_call,
    build_tool_call,
    operation_id_for,
)
from agentos.memory.briefing import prepared_briefing_digest
from agentos.memory.identity import normalize_paper
from agentos.models import (
    Approval,
    ApprovalPreview,
    DemoMemoryInput,
    DemoMemoryResult,
    DemoToolInput,
    DemoToolResult,
    OperationBinding,
    PaperBriefingResult,
    PaperResearchResult,
    ProcessedItem,
    Schedule,
    StoredAuditEvent,
    Task,
    TriggerRecord,
)
from agentos.triggers.identity import trigger_digest, trigger_id_for

LIMITATIONS = [
    "Multiple GETs are not an atomic snapshot; concurrent changes may be unobserved.",
    "ToolOperation rows, Checkpoint health and independent Mock call counts are "
    "not exposed by these HTTP APIs. Audit counts do not prove exactly-once effects.",
    "decision_by is a caller declaration, not authenticated identity.",
    "Missing historical events do not prove corruption or absence of side effects.",
]


def _hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _same_binding(left: OperationBinding, right: OperationBinding) -> None:
    require(
        all(
            getattr(left, field) == getattr(right, field)
            for field in OperationBinding.model_fields
        )
    )


def _approval_summaries(
    approvals: list[Approval], previews: list[ApprovalPreview]
) -> list[dict]:
    preview_ids = {item.approval_id for item in previews}
    return [
        {
            "approval_id": str(item.approval_id),
            "operation_id": str(item.operation_id),
            "status": item.status.value,
            "request_digest": item.request_digest,
            "tool_name": item.tool_name,
            "call_key": item.call_key,
            "preview_digest_verified": item.approval_id in preview_ids,
        }
        for item in approvals
    ]


def verify_evidence(
    task: Task,
    approvals: list[Approval],
    previews: list[ApprovalPreview],
    events: list[StoredAuditEvent],
    triggers: list[TriggerRecord],
    *,
    stable: bool = True,
) -> None:
    """Verify positive correlations, without requiring legacy audit completeness.

    Callers inject validated shared models. ``stable=False`` means observations
    changed during reads; current decisions/results must not be compared as if
    they came from a transaction. Immutable bindings are always checked.
    """
    expected = None
    if isinstance(task.input, DemoToolInput):
        expected = build_tool_call(task.task_id, task.thread_id, task.input)
    result = task.result
    if isinstance(result, PaperBriefingResult) and result.prepared.mail is not None:
        expected = build_mail_call(task.task_id, task.thread_id, result.prepared.mail)
    by_approval = {item.approval_id: item for item in approvals}
    require(len(by_approval) == len(approvals))
    require(len({item.approval_id for item in previews}) == len(previews))
    for preview in previews:
        require(preview.approval_id in by_approval)
        _same_binding(by_approval[preview.approval_id], preview)
        require(preview.arguments.recipient == task.input.recipient)
        if expected is None:
            expected = build_mail_call(task.task_id, task.thread_id, preview.arguments)
        _same_binding(expected, preview)
    for approval in approvals:
        require(
            approval.task_id == task.task_id and approval.thread_id == task.thread_id
        )
        require(
            approval.operation_id == operation_id_for(task.task_id, approval.call_key)
        )
        require(approval.approval_id == approval_id_for(approval.operation_id))
        require(expected is not None)
        _same_binding(expected, approval)
    by_trigger = {item.trigger_id: item for item in triggers}
    require(len(by_trigger) == len(triggers))
    for trigger in triggers:
        require(trigger.task_id == task.task_id)
        require(
            trigger.trigger_id
            == trigger_id_for(trigger.schedule_id, trigger.scheduled_for)
        )
        require(trigger.request_digest == trigger_digest(trigger))
        require(trigger.task_request.task_type == task.task_type)
        require(trigger.task_request.input == task.input)
    outcomes: dict[UUID, set[str]] = {}
    require([item.seq for item in events] == sorted({item.seq for item in events}))
    require(len({item.event_id for item in events}) == len(events))
    for event in events:
        require(event.event_id == audit_event_id(event.event_key))
        require(event.task_id == task.task_id and event.thread_id == task.thread_id)
        if event.trigger_id is not None:
            require(event.trigger_id in by_trigger)
            require(by_trigger[event.trigger_id].schedule_id == event.schedule_id)
        # Policy observation commits before approval creation. Only this event
        # may reference an approval whose persistence has not been confirmed.
        policy_only = (
            event.event_type == "tool_policy_confirmation_required"
            and event.approval_id not in by_approval
        )
        if policy_only:
            call_key = (
                BRIEFING_SEND_KEY
                if task.task_type in {"paper_briefing", "paper_research"}
                else DEMO_TOOL_CALL_KEY
            )
            require(task.task_type in {"demo_tool", "paper_briefing", "paper_research"})
            require(event.operation_id == operation_id_for(task.task_id, call_key))
            require(event.approval_id == approval_id_for(event.operation_id))
            require(event.details.request_digest is not None)
            require(
                event.details.tool_name
                == (
                    "mock_send_mail"
                    if task.task_type in {"paper_briefing", "paper_research"}
                    else "mock_notify"
                )
            )
        unverifiable_mail_policy = policy_only and expected is None
        if event.operation_id is not None:
            require(
                unverifiable_mail_policy
                or expected is not None
                and event.operation_id == expected.operation_id
            )
        if event.approval_id is not None:
            if not policy_only:
                require(event.approval_id in by_approval)
                require(
                    event.operation_id == by_approval[event.approval_id].operation_id
                )
        details = event.details
        if details.request_digest is not None:
            require(
                unverifiable_mail_policy
                or expected is not None
                and details.request_digest == expected.request_digest
            )
        if details.tool_name is not None:
            require(
                unverifiable_mail_policy
                or expected is not None
                and details.tool_name == expected.tool_name
            )
        kind = event.event_type.value
        if kind in {
            "tool_operation_succeeded",
            "tool_operation_failed",
            "tool_operation_started",
        }:
            require(event.operation_id is not None)
            outcomes.setdefault(event.operation_id, set()).add(kind)
        if kind in {"approval_approved", "approval_rejected"}:
            require(event.approval_id in by_approval)
            approval = by_approval[event.approval_id]
            if stable:
                require(approval.status == kind.removeprefix("approval_").upper())
                if details.decision_by_sha256 is not None:
                    require(details.decision_by_sha256 == _hash(approval.decision_by))
        if (
            isinstance(result, PaperBriefingResult)
            and details.prepared_digest is not None
        ):
            require(
                details.prepared_digest == prepared_briefing_digest(result.prepared)
            )
            require(details.stats == result.prepared.stats)
    for kinds in outcomes.values():
        require(not {"tool_operation_succeeded", "tool_operation_failed"} <= kinds)
    # Compare only positive facts; absent legacy steps are not invented.
    steps: dict[tuple[UUID, str], int] = {}
    for event in events:
        if event.operation_id is not None:
            kind = event.event_type.value
            if kind in {
                "tool_operation_started",
                "tool_operation_succeeded",
                "tool_operation_failed",
                "approval_requested",
                "approval_approved",
                "approval_rejected",
                "tool_policy_denied",
            }:
                key = (event.operation_id, kind)
                require(key not in steps)
                steps[key] = event.seq
    for operation_id in outcomes:
        for earlier, later in (
            ("approval_requested", "approval_approved"),
            ("approval_requested", "approval_rejected"),
            ("approval_approved", "tool_operation_started"),
            ("tool_operation_started", "tool_operation_succeeded"),
            ("tool_operation_started", "tool_operation_failed"),
        ):
            a, b = steps.get((operation_id, earlier)), steps.get((operation_id, later))
            if a is not None and b is not None:
                require(a < b)
        require((operation_id, "tool_policy_denied") not in steps)
        require((operation_id, "approval_rejected") not in steps)
        require(
            all(
                item.status != "REJECTED"
                for item in approvals
                if item.operation_id == operation_id
            )
        )
    kinds = {event.event_type.value for event in events}
    # Opposite immutable terminal facts cannot be explained by concurrent reads.
    require(not {"task_succeeded", "task_failed"} <= kinds)
    for event_type, status in (
        ("task_succeeded", "SUCCEEDED"),
        ("task_failed", "FAILED"),
    ):
        if event_type in kinds and (stable or task.status in {"SUCCEEDED", "FAILED"}):
            require(task.status == status)
    if not stable:
        return
    if task.status == "CREATED":
        require(
            not kinds & {"task_started", "workflow_interrupted", "workflow_resumed"}
        )
        require(not outcomes)
    if task.status == "WAITING_APPROVAL":
        require(not outcomes)
    # Current CONFIRM tools require a saved approval even when audit history is
    # absent. Never infer authorization from an empty set of approval records.
    if expected is not None and expected.tool_name in {"mock_notify", "mock_send_mail"}:
        executed_result = (
            isinstance(result, (PaperBriefingResult, DemoToolResult))
            and result.executed
        )
        if expected.operation_id in outcomes or executed_result:
            approval = by_approval.get(approval_id_for(expected.operation_id))
            require(approval is not None and approval.status == "APPROVED")
    if isinstance(result, (PaperBriefingResult, DemoToolResult)):
        if result.operation_id is not None:
            require(
                expected is not None and result.operation_id == expected.operation_id
            )
        if isinstance(result, PaperBriefingResult) and result.approval_id is not None:
            require(result.approval_id in by_approval)
        if result.executed:
            require("tool_operation_failed" not in kinds)
            require("tool_policy_denied" not in kinds)
            require(all(item.status == "APPROVED" for item in approvals))
        else:
            require("tool_operation_started" not in kinds)
            require("tool_operation_succeeded" not in kinds)
        if isinstance(result, PaperBriefingResult) and result.status == "REJECTED":
            require(by_approval[result.approval_id].status == "REJECTED")
    for approval in approvals:
        if approval.status == "REJECTED":
            require(approval.operation_id not in outcomes)


def _business(task: Task) -> dict:
    result = task.result
    value = {"task_status": task.status.value, "outcome": "NOT_SAVED"}
    if task.error:
        value.update(outcome="FAILED", error_code=task.error.code)
    elif isinstance(result, PaperBriefingResult):
        value.update(outcome=result.status, stats=result.prepared.stats.model_dump())
    elif isinstance(result, DemoMemoryResult):
        value.update(
            outcome="MEMORY_COMPLETED",
            processed=result.processed,
            duplicates=result.duplicates,
            busy=result.busy,
            meaning="Saved processing summaries do not imply email delivery.",
        )
    elif result is not None:
        value["outcome"] = "COMPLETED"
    return value


def _execution(
    task: Task, approvals: list[Approval], events: list[StoredAuditEvent]
) -> dict:
    result = task.result
    value = {
        "conclusion": "UNCONFIRMED",
        "operation_row_status": None,
        "mock_call_count": None,
    }
    if isinstance(result, PaperBriefingResult):
        value["conclusion"] = result.status
        value["message_id"] = str(result.receipt.message_id) if result.receipt else None
        value["meaning"] = "Saved Mock receipt is not proof of real email delivery."
    elif isinstance(result, DemoToolResult):
        value["conclusion"] = (
            "SAVED_TOOL_COMPLETION" if result.executed else "NOT_EXECUTED"
        )
    elif task.task_type in {"demo_echo", "demo_memory"}:
        value["conclusion"] = "NOT_APPLICABLE"
    elif task.status == "WAITING_APPROVAL":
        value["conclusion"] = (
            "PAUSED_WITH_FROZEN_ARGUMENTS"
            if approvals
            else "WAITING_APPROVAL_EVIDENCE_MISSING"
        )
        if any(item.status != "PENDING" for item in approvals):
            value["conclusion"] = "DECIDED_AWAITING_EXPLICIT_RESUME"
    if any(
        event.event_type == "tool_policy_confirmation_required"
        and event.approval_id not in {item.approval_id for item in approvals}
        for event in events
    ):
        value["conclusion"] = "APPROVAL_REQUIRED_PERSISTENCE_UNCONFIRMED"
    value["observed_execution_events"] = dict(
        Counter(
            event.event_type.value
            for event in events
            if event.event_type.value.startswith("tool_operation_")
        )
    )
    return value


def inspect_task(
    base_url: str,
    task_id: UUID | str,
    *,
    timeout: float = 60,
    get: Get | None = None,
    deadline: float | None = None,
) -> dict:
    """Return a safe report, including on failure; ``ok`` determines CLI exit.

    B/D can inject a GET callable and an existing monotonic deadline. Even with
    injection every query and page shares the same budget. Never retries writes.
    """
    base_url = validate_base_url(base_url)
    task_id = UUID(str(task_id))
    deadline = (
        min(deadline, monotonic() + validate_timeout(timeout))
        if deadline is not None
        else monotonic() + validate_timeout(timeout)
    )
    transport = (
        get if get is not None else ReadOnlyClient(base_url, deadline=deadline).get
    )
    report = {
        "schema_version": 1,
        "base_url": base_url,
        "observed_at": datetime.now(UTC).isoformat(),
        "ok": False,
        "task": {"task_id": str(task_id)},
        "correlations": {"partial": True},
        "business_result": None,
        "tool_execution": None,
        "coverage": {
            "audit": "NOT_READ",
            "processed_items": "NOT_READ",
            "triggers": "NOT_READ",
        },
        "unconfirmed": list(LIMITATIONS),
        "error": None,
    }

    def read(path):
        require(monotonic() < deadline, "TIMEOUT")
        data = transport(path)
        require(monotonic() < deadline, "TIMEOUT")
        return data

    try:
        task = Task.model_validate(read(f"/api/v1/tasks/{task_id}"))
        require(task.task_id == task_id)
        report["task"] = {
            "task_id": str(task_id),
            "thread_id": str(task.thread_id),
            "task_type": task.task_type,
            "status": task.status.value,
        }
        approvals_path = query("/api/v1/approvals", task_id=task_id)
        approvals = TypeAdapter(list[Approval]).validate_python(read(approvals_path))
        require(
            all(
                item.task_id == task.task_id and item.thread_id == task.thread_id
                for item in approvals
            )
        )
        # Retain scoped, parsed identities before a later preview/page can fail.
        # They remain partial observations, not a completed evidence check.
        report["correlations"].update(
            approvals=_approval_summaries(approvals, []),
            operation_ids=sorted({str(item.operation_id) for item in approvals}),
        )
        previews = [
            ApprovalPreview.model_validate(
                read(f"/api/v1/approvals/{item.approval_id}/preview")
            )
            for item in approvals
            if item.tool_name == "mock_send_mail"
        ]
        for item, preview in zip(
            (item for item in approvals if item.tool_name == "mock_send_mail"),
            previews,
            strict=True,
        ):
            require(item.approval_id == preview.approval_id)
        triggers = TypeAdapter(list[TriggerRecord]).validate_python(
            read(query("/api/v1/triggers", task_id=task_id, limit=100))
        )
        require(len(triggers) <= 100)
        events = read_timeline(read, task_id, thread_id=task.thread_id)
        report["coverage"]["audit"] = {
            "read_until_empty": True,
            "events": len(events),
            "last_seq": events[-1].seq if events else 0,
            "historical_completeness": "UNKNOWN",
        }
        known = {item.trigger_id for item in triggers}
        for event in events:
            if event.trigger_id is not None and event.trigger_id not in known:
                trigger = TriggerRecord.model_validate(
                    read(f"/api/v1/triggers/{event.trigger_id}")
                )
                require(trigger.trigger_id == event.trigger_id)
                triggers.append(trigger)
                known.add(trigger.trigger_id)
        for trigger in triggers:
            schedule = Schedule.model_validate(
                read(f"/api/v1/schedules/{trigger.schedule_id}")
            )
            require(schedule.schedule_id == trigger.schedule_id)
            require(
                schedule.task_request == trigger.task_request
                and schedule.is_slot(trigger.scheduled_for)
            )
        report["coverage"]["triggers"] = {
            "listing_limit": 100,
            "complete": False,
            "audit_references_resolved": True,
        }
        scope = "papers" if task.task_type == "demo_memory" else "paper_briefing:v1"
        keys = set()
        if isinstance(task.input, DemoMemoryInput):
            keys = {normalize_paper(item).item_key for item in task.input.items}
        if isinstance(task.result, PaperBriefingResult) and not isinstance(
            task.result, PaperResearchResult
        ):
            keys = {item.item_key for item in task.result.prepared.summaries}
        records = []
        if keys:
            for key in sorted(keys):
                batch = TypeAdapter(list[ProcessedItem]).validate_python(
                    read(
                        query(
                            "/api/v1/processed-items",
                            scope=scope,
                            item_key=key,
                            limit=100,
                        )
                    )
                )
                require(len(batch) <= 1)
                require(
                    all(item.item_key == key and item.scope == scope for item in batch)
                )
                records.extend(batch)
            report["coverage"]["processed_items"] = {
                "mode": "EXACT_KNOWN_KEYS",
                "queried": len(keys),
                "found": len(records),
                "entire_task_input_known": task.task_type == "demo_memory",
            }
        elif task.task_type in {"demo_memory", "paper_briefing"}:
            # No task filter/cursor exists. Never prepare or infer dataset items.
            records = TypeAdapter(list[ProcessedItem]).validate_python(
                read(query("/api/v1/processed-items", scope=scope, limit=100))
            )
            require(
                len(records) <= 100 and all(item.scope == scope for item in records)
            )
            report["coverage"]["processed_items"] = {
                "mode": "BOUNDED_SCOPE_SAMPLE",
                "limit": 100,
                "complete": False,
            }
            report["unconfirmed"].append(
                "Scope listing is a bounded sample, not all records for this task; "
                "unknown paper keys were not inferred."
            )
        else:
            report["coverage"]["processed_items"] = "NOT_APPLICABLE"
        # Resolve exact result claims against saved business records.
        by_key = {item.item_key: item for item in records}
        require(len(by_key) == len(records))
        by_hash = {_hash(item.item_key): item for item in records}
        for event in events:
            details = event.details
            record = by_hash.get(details.item_sha256)
            if record is not None:
                require(details.scope == record.scope)
                if details.owner_task_id is not None:
                    require(details.owner_task_id == record.task_id)
        if isinstance(task.result, DemoMemoryResult):
            require(
                [item.item_key for item in task.result.items]
                == [normalize_paper(item).item_key for item in task.input.items]
            )
            for outcome in task.result.items:
                record = by_key.get(outcome.item_key)
                require(record is not None and record.task_id == outcome.task_id)
                if outcome.status != "BUSY":
                    require(
                        record.status == "PROCESSED" and record.result == outcome.result
                    )
                if outcome.status == "PROCESSED":
                    require(record.task_id == task.task_id)
        if isinstance(task.result, PaperBriefingResult) and not isinstance(
            task.result, PaperResearchResult
        ):
            for summary in task.result.prepared.summaries:
                record = by_key.get(summary.item_key)
                require(record is not None and record.task_id == task.task_id)
                require(record.status == "PROCESSED" and record.result == summary)
        if task.task_type == "paper_research":
            from agentos.research.diagnostics import inspect_research

            report["research"] = inspect_research(read, task, events, previews)
            report["coverage"]["research"] = "SAVED_PUBLIC_FACTS"
        final = Task.model_validate(read(f"/api/v1/tasks/{task_id}"))
        if task.status in {"SUCCEEDED", "FAILED"}:
            require(final == task)
        if task.status in {"RUNNING", "WAITING_APPROVAL"}:
            require(final.status != "CREATED")
        require(
            (
                final.task_id,
                final.thread_id,
                final.task_type,
                final.input,
                final.created_at,
            )
            == (
                task.task_id,
                task.thread_id,
                task.task_type,
                task.input,
                task.created_at,
            )
        )
        final_approvals = TypeAdapter(list[Approval]).validate_python(
            read(approvals_path)
        )
        stable = final == task and final_approvals == approvals
        final_by_id = {item.approval_id: item for item in final_approvals}
        for approval in approvals:
            require(approval.approval_id in final_by_id)
            latest = final_by_id[approval.approval_id]
            _same_binding(approval, latest)
            require(approval.created_at == latest.created_at)
            if approval.status != "PENDING" or latest.status == "PENDING":
                require(approval == latest)
        preview_ids = {item.approval_id for item in previews}
        for approval in final_approvals:
            if (
                approval.tool_name == "mock_send_mail"
                and approval.approval_id not in preview_ids
            ):
                preview = ApprovalPreview.model_validate(
                    read(f"/api/v1/approvals/{approval.approval_id}/preview")
                )
                require(preview.approval_id == approval.approval_id)
                previews.append(preview)
        approvals = final_approvals
        verify_evidence(task, approvals, previews, events, triggers, stable=stable)
        if not stable:
            # The last snapshot may already be terminal even if the first was
            # running. Its immutable facts must agree with the observed audit;
            # only changing mutable state is exempt from static comparison.
            verify_evidence(final, approvals, previews, events, triggers, stable=False)
            report["unconfirmed"].append(
                "Task or approvals changed during reads; the task shown is the "
                "first snapshot, not a verified current terminal state. "
                "Run the read-only query again."
            )
        report["coverage"]["stable_observations"] = stable
        report["coverage"]["approval_previews"] = len(previews)
        unconfirmed_approval_ids = sorted(
            {
                str(event.approval_id)
                for event in events
                if event.event_type == "tool_policy_confirmation_required"
                and event.approval_id not in {item.approval_id for item in approvals}
            }
        )
        if unconfirmed_approval_ids:
            report["unconfirmed"].append(
                "Approval-required policy was observed, but approval persistence "
                "is unconfirmed. This is not a saved decision or execution proof; "
                "frozen mail arguments cannot be verified without a saved preview."
            )
        report["correlations"] = {
            "partial": False,
            "unconfirmed_approval_ids": unconfirmed_approval_ids,
            "approvals": _approval_summaries(approvals, previews),
            "operation_ids": sorted(
                {str(event.operation_id) for event in events if event.operation_id}
                | {str(item.operation_id) for item in approvals}
                | (
                    {str(task.result.operation_id)}
                    if isinstance(task.result, (DemoToolResult, PaperBriefingResult))
                    and task.result.operation_id
                    else set()
                )
            ),
            "triggers": [
                {
                    "trigger_id": str(item.trigger_id),
                    "schedule_id": str(item.schedule_id),
                    "request_digest": item.request_digest,
                }
                for item in triggers
            ],
            "processed_items": [
                {
                    "scope": item.scope,
                    "item_sha256": _hash(item.item_key),
                    "owner_task_id": str(item.task_id),
                    "status": item.status.value,
                }
                for item in records
            ],
            "audit": [
                {
                    "seq": event.seq,
                    "event_id": str(event.event_id),
                    "event_type": event.event_type.value,
                    "event_time": event.event_time.isoformat(),
                    "approval_id": str(event.approval_id)
                    if event.approval_id
                    else None,
                    "operation_id": str(event.operation_id)
                    if event.operation_id
                    else None,
                    "trigger_id": str(event.trigger_id) if event.trigger_id else None,
                    "schedule_id": str(event.schedule_id)
                    if event.schedule_id
                    else None,
                    "details": event.details.model_dump(mode="json", exclude_none=True),
                }
                for event in events
            ],
        }
        report["business_result"] = _business(task)
        report["tool_execution"] = _execution(task, approvals, events)
        if not stable:
            report["tool_execution"]["conclusion"] = "CHANGING_OBSERVATIONS"
        if task.status in {"RUNNING", "FAILED"}:
            report["unconfirmed"].append(
                "Execution or persistence may be uncertain; do not replay work "
                "based on a missing success event."
            )
        if not events:
            report["unconfirmed"].append(
                "No audit history is available; current saved facts cannot "
                "reconstruct prior steps."
            )
        report["ok"] = True
    except DiagnosticError as exc:
        report["error"] = {
            "code": str(exc)
            if str(exc)
            in {
                "TIMEOUT",
                "SERVICE_UNAVAILABLE",
                "INVALID_JSON",
                "INVALID_AUDIT_PAGE",
                "INVALID_AUDIT_CURSOR",
                "EVIDENCE_CONFLICT",
                *(f"HTTP_{code}" for code in range(100, 600)),
            }
            else "QUERY_FAILED",
            "action": "Check service health and retained storage; "
            "do not automatically resume or replay uncertain work.",
        }
    except ValidationError:
        report["error"] = {
            "code": "INVALID_RESPONSE",
            "action": "Check the public API schema and stored records.",
        }
    except Exception:
        # Injected transports must not leak URLs, SQL, addresses or exceptions.
        report["error"] = {
            "code": "QUERY_FAILED",
            "action": "Check service availability and API compatibility.",
        }
    report["observed_at"] = datetime.now(UTC).isoformat()
    return report
