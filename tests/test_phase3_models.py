"""Validate the handoff schemas before Scheduler and Memory implementation."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agentos.models import (
    CreateScheduleRequest,
    CreateTaskRequest,
    DemoMemoryInput,
    DemoMemoryResult,
    FireScheduleRequest,
    MemoryItemOutcome,
    ProcessedItem,
    Schedule,
    SetScheduleEnabledRequest,
    Task,
    TriggerEvent,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def schedule_data(**changes):
    data = dict(
        task_request={"task_type": "demo_echo", "input": {"text": "hello"}},
        interval_seconds=10,
        start_at=NOW,
    )
    data.update(changes)
    return data


def item_data(**changes):
    data = dict(
        item_key="doi:10.1234/demo",
        identity_kind="doi",
        normalized_identity="10.1234/demo",
        task_id=uuid4(),
        status="PROCESSING",
        created_at=NOW,
        updated_at=NOW,
    )
    data.update(changes)
    return data


@pytest.mark.parametrize("interval", [0, -1, True, "10", 1.2, 31536001])
def test_interval_is_a_bounded_strict_positive_integer(interval):
    with pytest.raises(ValidationError):
        CreateScheduleRequest(**schedule_data(interval_seconds=interval))


def test_schedule_payloads_do_not_accept_server_ids_or_template_changes():
    request = CreateScheduleRequest(**schedule_data())
    assert not request.enabled
    assert (
        CreateScheduleRequest.model_validate_json(request.model_dump_json()) == request
    )
    for payload in [
        dict(enabled="true"),
        dict(enabled=True, interval_seconds=1),
        dict(enabled=True, task_request={}),
    ]:
        with pytest.raises(ValidationError):
            SetScheduleEnabledRequest.model_validate(payload)
    with pytest.raises(ValidationError):
        CreateScheduleRequest(**schedule_data(schedule_id=uuid4()))
    with pytest.raises(ValidationError):
        FireScheduleRequest(scheduled_for=NOW, task_request={})


def test_schedule_slots_use_fixed_anchor_and_aware_utc():
    local = NOW.astimezone(timezone(timedelta(hours=8)))
    schedule = Schedule(
        **schedule_data(start_at=local),
        schedule_id=uuid4(),
        created_at=NOW,
        updated_at=NOW,
        last_accepted_for=NOW,
        next_fire_at=NOW + timedelta(seconds=10),
    )
    assert schedule.start_at.tzinfo == UTC
    assert schedule.is_slot(NOW + timedelta(seconds=20))
    assert not schedule.is_slot(NOW + timedelta(microseconds=1))
    assert not schedule.is_slot(NOW - timedelta(seconds=10))
    for values in [
        dict(last_accepted_for=NOW + timedelta(seconds=1)),
        dict(last_accepted_for=NOW, next_fire_at=NOW),
        dict(revision=-1),
    ]:
        with pytest.raises(ValidationError):
            Schedule(
                **schedule_data(),
                schedule_id=uuid4(),
                created_at=NOW,
                updated_at=NOW,
                **values,
            )
    with pytest.raises(ValidationError):
        CreateScheduleRequest(**schedule_data(start_at=NOW.replace(tzinfo=None)))


def test_trigger_request_rejects_client_identity_and_normalizes_timezone():
    payload = dict(
        schedule_id=uuid4(),
        task_request=schedule_data()["task_request"],
        source="manual",
        scheduled_for=NOW,
    )
    assert TriggerEvent(**payload).scheduled_for.tzinfo == UTC
    for extra in ({"trigger_id": uuid4()}, {"task_id": uuid4()}, {"approved": True}):
        with pytest.raises(ValidationError):
            TriggerEvent(**payload, **extra)
    with pytest.raises(ValidationError):
        TriggerEvent(**{**payload, "source": "unknown"})


@pytest.mark.parametrize(
    "items",
    [
        [],
        [{"title": "x"}] * 101,
        [{"title": " "}],
        [{"title": "x", "url": "file:///tmp/x"}],
        [{"title": "x", "approved": True}],
    ],
)
def test_memory_input_is_bounded_and_strict(items):
    with pytest.raises(ValidationError):
        DemoMemoryInput(items=items)


def test_memory_task_payloads_are_typed_and_old_echo_remains_compatible():
    request = CreateTaskRequest(
        task_type="demo_memory",
        input={"items": [{"title": "  paper ", "doi": "10.1234/demo"}]},
    )
    assert request.input.items[0].title == "paper"
    assert isinstance(request.input.items, tuple)
    outcome = MemoryItemOutcome(
        item_key="doi:10.1234/demo",
        task_id=uuid4(),
        status="PROCESSED",
        result={"text": "summary"},
    )
    result = DemoMemoryResult(items=[outcome], processed=1, duplicates=0, busy=0)
    task = Task(
        task_id=uuid4(),
        thread_id=uuid4(),
        task_type=request.task_type,
        input=request.input,
        status="SUCCEEDED",
        result=result,
        created_at=NOW,
        updated_at=NOW,
    )
    assert Task.model_validate_json(task.model_dump_json()) == task
    assert CreateTaskRequest(
        task_type="demo_echo", input={"text": "hello"}
    ).input.model_dump() == {"text": "hello"}
    with pytest.raises(ValidationError):
        DemoMemoryResult(items=[outcome], processed=0, duplicates=1, busy=0)
    with pytest.raises(ValidationError):
        CreateTaskRequest(task_type="demo_memory", input={"text": "wrong"})
    with pytest.raises(ValidationError):
        Task.model_validate({**task.model_dump(), "result": {"text": "wrong result"}})
    with pytest.raises(ValidationError):
        MemoryItemOutcome(
            item_key="k",
            task_id=uuid4(),
            status="BUSY",
            result={"text": "not completed"},
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "PROCESSING", "result": {"text": "premature"}},
        {"status": "PROCESSED"},
        {"status": "PROCESSED", "result": {"text": "ok"}},
        {
            "status": "PROCESSED",
            "result": {"text": "ok"},
            "processed_at": NOW - timedelta(seconds=1),
        },
        {"status": "FAILED"},
        {"scope": "user-selected"},
        {"identity_version": 2},
    ],
)
def test_processing_state_cannot_claim_unfinished_items_are_complete(changes):
    with pytest.raises(ValidationError):
        ProcessedItem(**item_data(**changes))


@pytest.mark.parametrize("state", ["PROCESSING", "PROCESSED", "FAILED"])
def test_processing_snapshots_roundtrip(state):
    changes = {"status": state}
    if state == "PROCESSED":
        changes.update(result={"text": "done"}, processed_at=NOW)
    elif state == "FAILED":
        changes.update(
            error={"code": "ITEM_PROCESSING_FAILED", "message": "Safe failure"}
        )
    record = ProcessedItem(**item_data(**changes))
    assert ProcessedItem.model_validate_json(record.model_dump_json()) == record
    with pytest.raises(ValidationError):
        record.status = "PROCESSED"
