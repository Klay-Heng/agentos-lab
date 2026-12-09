"""HTTP contract for schedule management, manual fire, triggers and memory.

Dependencies are replaced with contract doubles, so these tests cover routing,
parameter validation and status mapping only. Real scheduler, graph, storage
and lifespan behaviour is covered by tests/test_phase3_http_integration.py.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from agentos.api.memory import get_memory_service
from agentos.api.schedules import get_schedule_service
from agentos.api.triggers import get_trigger_service
from agentos.contracts import (
    BusinessConflictError,
    MemoryService,
    ScheduleConflictError,
    ScheduleNotFoundError,
    ScheduleService,
    ScheduleSlotError,
    TaskStorageError,
    TriggerConflictError,
    TriggerNotFoundError,
    TriggerService,
    WorkflowConfigurationError,
)
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import (
    ProcessingStatus,
    Schedule,
    Task,
    TaskStatus,
    TriggerRecord,
    TriggerResponse,
)

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
SECRET = "private database path and SQL must not leak"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        task_database_path=tmp_path / "tasks.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def schedules():
    return Mock(spec=ScheduleService)


@pytest.fixture
def triggers():
    return Mock(spec=TriggerService)


@pytest.fixture
def memory():
    return Mock(spec=MemoryService)


@pytest.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as test_client,
    ):
        yield test_client


def override(app, *, schedules=None, triggers=None, memory=None):
    if schedules is not None:
        app.dependency_overrides[get_schedule_service] = lambda: schedules
    if triggers is not None:
        app.dependency_overrides[get_trigger_service] = lambda: triggers
    if memory is not None:
        app.dependency_overrides[get_memory_service] = lambda: memory


def schedule_request(**changes):
    payload = {
        "task_request": {"task_type": "demo_echo", "input": {"text": "hello"}},
        "interval_seconds": 600,
        "start_at": NOW.isoformat(),
        "enabled": False,
    }
    return {**payload, **changes}


def schedule_snapshot(**changes):
    return Schedule.model_validate(
        {
            **schedule_request(),
            "schedule_id": uuid4(),
            "revision": 0,
            "created_at": NOW,
            "updated_at": NOW,
            **changes,
        }
    )


def task_snapshot(status=TaskStatus.SUCCEEDED):
    values = {
        "task_id": uuid4(),
        "thread_id": uuid4(),
        "task_type": "demo_echo",
        "status": status,
        "input": {"text": "hello"},
        "created_at": NOW,
        "updated_at": NOW,
    }
    if status is TaskStatus.SUCCEEDED:
        values["result"] = {"text": "hello"}
    return Task.model_validate(values)


def trigger_response(*, duplicate: bool) -> TriggerResponse:
    return TriggerResponse(
        trigger_id=uuid4(), duplicate=duplicate, task=task_snapshot()
    )


def trigger_record() -> TriggerRecord:
    return TriggerRecord.model_validate(
        {
            "schedule_id": uuid4(),
            "scheduled_for": NOW,
            "source": "manual",
            "task_request": {"task_type": "demo_echo", "input": {"text": "hello"}},
            "trigger_id": uuid4(),
            "request_digest": "0" * 64,
            "task_id": uuid4(),
            "received_at": NOW,
        }
    )


def processed_item(status=ProcessingStatus.PROCESSED):
    values = {
        "item_key": "doi:10.1234/demo",
        "identity_kind": "doi",
        "normalized_identity": "10.1234/demo",
        "task_id": uuid4(),
        "status": status,
        "created_at": NOW,
        "updated_at": NOW,
    }
    if status is ProcessingStatus.PROCESSED:
        values["result"] = {"text": "Security paper"}
        values["processed_at"] = NOW
    if status is ProcessingStatus.FAILED:
        values["error"] = {
            "code": "ITEM_PROCESSING_FAILED",
            "message": "Paper processing failed.",
        }
    from agentos.models import ProcessedItem

    return ProcessedItem.model_validate(values)


# --- Schedule creation and query ------------------------------------------


async def test_create_schedule_returns_201_with_saved_plan(app, client, schedules):
    saved = schedule_snapshot()
    schedules.create.return_value = saved
    override(app, schedules=schedules)

    response = await client.post("/api/v1/schedules", json=schedule_request())

    assert response.status_code == 201
    assert response.json() == saved.model_dump(mode="json")
    schedules.create.assert_called_once()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"task_request": {"task_type": "demo_echo", "input": {"text": "hi"}}},
        schedule_request(interval_seconds=0),
        schedule_request(interval_seconds=31536001),
        schedule_request(interval_seconds="600"),
        schedule_request(interval_seconds=600.0),
        schedule_request(start_at="2026-01-01T12:00:00"),
        schedule_request(enabled="true"),
        schedule_request(enabled=1),
        schedule_request(schedule_id=str(uuid4())),
        schedule_request(job={"id": "schedule:1"}),
        schedule_request(task_request={"task_type": "demo_echo", "input": {}}),
    ],
)
async def test_invalid_schedule_request_returns_422_without_saving(
    app, client, schedules, payload
):
    override(app, schedules=schedules)

    response = await client.post("/api/v1/schedules", json=payload)

    assert response.status_code == 422
    schedules.create.assert_not_called()


async def test_unregistered_workflow_is_refused_before_saving(app, client, schedules):
    schedules.create.side_effect = WorkflowConfigurationError(SECRET)
    override(app, schedules=schedules)

    response = await client.post("/api/v1/schedules", json=schedule_request())

    assert response.status_code == 503
    assert response.json() == {"detail": "Workflow is unavailable"}
    assert SECRET not in response.text


@pytest.mark.parametrize(
    "error_type", [TaskStorageError, ScheduleConflictError, BusinessConflictError]
)
async def test_create_schedule_failures_map_to_safe_status(
    app, client, schedules, error_type
):
    schedules.create.side_effect = error_type(SECRET)
    override(app, schedules=schedules)

    response = await client.post("/api/v1/schedules", json=schedule_request())

    expected = 409 if issubclass(error_type, BusinessConflictError) else 503
    assert response.status_code == expected
    assert SECRET not in response.text
    assert "Traceback" not in response.text


async def test_list_schedules_forwards_limit_and_returns_records(
    app, client, schedules
):
    first, second = schedule_snapshot(), schedule_snapshot()
    schedules.list.return_value = [first, second]
    override(app, schedules=schedules)

    response = await client.get("/api/v1/schedules", params={"limit": 10})

    assert response.status_code == 200
    assert response.json() == [
        first.model_dump(mode="json"),
        second.model_dump(mode="json"),
    ]
    schedules.list.assert_called_once_with(limit=10)


async def test_list_schedules_defaults_to_bounded_limit(app, client, schedules):
    schedules.list.return_value = []
    override(app, schedules=schedules)

    response = await client.get("/api/v1/schedules")

    assert response.status_code == 200
    assert response.json() == []
    schedules.list.assert_called_once_with(limit=50)


async def test_list_schedules_storage_failure_returns_safe_503(app, client, schedules):
    schedules.list.side_effect = TaskStorageError(SECRET)
    override(app, schedules=schedules)

    response = await client.get("/api/v1/schedules")

    assert response.status_code == 503
    assert response.json() == {"detail": "Schedule storage is unavailable"}
    assert SECRET not in response.text


async def test_get_schedule_returns_saved_plan(app, client, schedules):
    saved = schedule_snapshot()
    schedules.get.return_value = saved
    override(app, schedules=schedules)

    response = await client.get(f"/api/v1/schedules/{saved.schedule_id}")

    assert response.status_code == 200
    assert response.json() == saved.model_dump(mode="json")
    schedules.get.assert_called_once_with(saved.schedule_id)


async def test_unknown_schedule_returns_404(app, client, schedules):
    schedule_id = uuid4()
    schedules.get.side_effect = ScheduleNotFoundError(SECRET)
    override(app, schedules=schedules)

    response = await client.get(f"/api/v1/schedules/{schedule_id}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Schedule not found"}
    assert SECRET not in response.text


async def test_invalid_schedule_uuid_returns_422_without_query(app, client, schedules):
    override(app, schedules=schedules)

    response = await client.get("/api/v1/schedules/not-a-uuid")

    assert response.status_code == 422
    schedules.get.assert_not_called()


# --- Enable and disable ---------------------------------------------------


async def test_patch_schedule_saves_enabled_flag(app, client, schedules):
    updated = schedule_snapshot(enabled=True)
    schedules.set_enabled.return_value = updated
    override(app, schedules=schedules)

    response = await client.patch(
        f"/api/v1/schedules/{updated.schedule_id}", json={"enabled": True}
    )

    assert response.status_code == 200
    assert response.json() == updated.model_dump(mode="json")
    schedules.set_enabled.assert_called_once()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"enabled": "true"},
        {"enabled": 1},
        {"enabled": None},
        {"enabled": True, "interval_seconds": 60},
        {"enabled": True, "start_at": NOW.isoformat()},
        {"enabled": True, "task_request": {"task_type": "demo_echo"}},
        {"enabled": True, "revision": 3},
    ],
)
async def test_patch_accepts_only_enabled_and_rejects_the_rest(
    app, client, schedules, payload
):
    override(app, schedules=schedules)

    response = await client.patch(f"/api/v1/schedules/{uuid4()}", json=payload)

    assert response.status_code == 422
    schedules.set_enabled.assert_not_called()


async def test_patch_unknown_schedule_returns_404(app, client, schedules):
    schedules.set_enabled.side_effect = ScheduleNotFoundError(SECRET)
    override(app, schedules=schedules)

    response = await client.patch(
        f"/api/v1/schedules/{uuid4()}", json={"enabled": True}
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Schedule not found"}


@pytest.mark.parametrize(
    "error_type,expected",
    [
        (ScheduleConflictError, 409),
        (BusinessConflictError, 409),
        (TaskStorageError, 503),
    ],
)
async def test_patch_failures_map_to_safe_status(
    app, client, schedules, error_type, expected
):
    schedules.set_enabled.side_effect = error_type(SECRET)
    override(app, schedules=schedules)

    response = await client.patch(
        f"/api/v1/schedules/{uuid4()}", json={"enabled": True}
    )

    assert response.status_code == expected
    assert SECRET not in response.text
    assert "Traceback" not in response.text


# --- Manual fire ----------------------------------------------------------


async def test_first_fire_returns_201_and_duplicate_returns_200(app, client, schedules):
    accepted = trigger_response(duplicate=False)
    repeated = trigger_response(duplicate=True)
    schedules.fire.side_effect = [accepted, repeated]
    override(app, schedules=schedules)
    schedule_id = uuid4()
    body = {"scheduled_for": NOW.isoformat()}

    first = await client.post(f"/api/v1/schedules/{schedule_id}/fire", json=body)
    second = await client.post(f"/api/v1/schedules/{schedule_id}/fire", json=body)

    assert first.status_code == 201
    assert first.json() == accepted.model_dump(mode="json")
    assert second.status_code == 200
    assert second.json() == repeated.model_dump(mode="json")


async def test_fire_never_accepts_a_client_supplied_source(app, client, schedules):
    schedules.fire.return_value = trigger_response(duplicate=False)
    override(app, schedules=schedules)

    response = await client.post(
        f"/api/v1/schedules/{uuid4()}/fire",
        json={"scheduled_for": NOW.isoformat(), "source": "timer"},
    )

    assert response.status_code == 422
    schedules.fire.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"scheduled_for": "2026-01-01T12:00:00"},
        {"scheduled_for": "not-a-time"},
        {"scheduled_for": NOW.isoformat(), "task_request": {"task_type": "demo_echo"}},
        {"scheduled_for": NOW.isoformat(), "trigger_id": str(uuid4())},
        {"scheduled_for": NOW.isoformat(), "task_id": str(uuid4())},
    ],
)
async def test_invalid_fire_request_returns_422_without_submitting(
    app, client, schedules, payload
):
    override(app, schedules=schedules)

    response = await client.post(f"/api/v1/schedules/{uuid4()}/fire", json=payload)

    assert response.status_code == 422
    schedules.fire.assert_not_called()


async def test_fire_unknown_schedule_returns_404(app, client, schedules):
    schedules.fire.side_effect = ScheduleNotFoundError(SECRET)
    override(app, schedules=schedules)

    response = await client.post(
        f"/api/v1/schedules/{uuid4()}/fire", json={"scheduled_for": NOW.isoformat()}
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Schedule not found"}
    assert SECRET not in response.text


async def test_fire_missing_trigger_returns_404(app, client, schedules):
    schedules.fire.side_effect = TriggerNotFoundError(SECRET)
    override(app, schedules=schedules)

    response = await client.post(
        f"/api/v1/schedules/{uuid4()}/fire", json={"scheduled_for": NOW.isoformat()}
    )

    assert response.status_code == 404
    assert SECRET not in response.text


@pytest.mark.parametrize("offset", [timedelta(seconds=1), timedelta(minutes=10)])
async def test_unaligned_or_future_slot_returns_422(app, client, schedules, offset):
    schedules.fire.side_effect = ScheduleSlotError(SECRET)
    override(app, schedules=schedules)

    response = await client.post(
        f"/api/v1/schedules/{uuid4()}/fire",
        json={"scheduled_for": (NOW + offset).isoformat()},
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "Requested time is not a valid schedule slot"}
    assert SECRET not in response.text


@pytest.mark.parametrize(
    "error_type,expected",
    [
        (ScheduleConflictError, 409),
        (TriggerConflictError, 409),
        (BusinessConflictError, 409),
        (WorkflowConfigurationError, 503),
        (TaskStorageError, 503),
    ],
)
async def test_fire_failures_map_to_safe_status(
    app, client, schedules, error_type, expected
):
    schedules.fire.side_effect = error_type(SECRET)
    override(app, schedules=schedules)

    response = await client.post(
        f"/api/v1/schedules/{uuid4()}/fire", json={"scheduled_for": NOW.isoformat()}
    )

    assert response.status_code == expected
    assert SECRET not in response.text
    assert "Traceback" not in response.text


# --- Trigger records ------------------------------------------------------


async def test_list_triggers_passes_both_filters(app, client, triggers):
    record = trigger_record()
    schedule_id, task_id = uuid4(), uuid4()
    triggers.list_triggers.return_value = [record]
    override(app, triggers=triggers)

    response = await client.get(
        "/api/v1/triggers",
        params={"schedule_id": str(schedule_id), "task_id": str(task_id), "limit": 5},
    )

    assert response.status_code == 200
    assert response.json() == [record.model_dump(mode="json")]
    triggers.list_triggers.assert_called_once_with(
        schedule_id=schedule_id, task_id=task_id, limit=5
    )


async def test_list_triggers_defaults_to_no_filters(app, client, triggers):
    triggers.list_triggers.return_value = []
    override(app, triggers=triggers)

    response = await client.get("/api/v1/triggers")

    assert response.status_code == 200
    assert response.json() == []
    triggers.list_triggers.assert_called_once_with(
        schedule_id=None, task_id=None, limit=50
    )


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": "5.0"},
        {"limit": "abc"},
        {"limit": -1},
        {"schedule_id": "not-a-uuid"},
        {"task_id": "not-a-uuid"},
    ],
)
async def test_invalid_trigger_filters_return_422_without_query(
    app, client, triggers, params
):
    override(app, triggers=triggers)

    response = await client.get("/api/v1/triggers", params=params)

    assert response.status_code == 422
    triggers.list_triggers.assert_not_called()


async def test_list_triggers_storage_failure_returns_safe_503(app, client, triggers):
    triggers.list_triggers.side_effect = TaskStorageError(SECRET)
    override(app, triggers=triggers)

    response = await client.get("/api/v1/triggers")

    assert response.status_code == 503
    assert response.json() == {"detail": "Trigger storage is unavailable"}
    assert SECRET not in response.text


async def test_get_trigger_locates_original_task(app, client, triggers):
    record = trigger_record()
    triggers.get_trigger.return_value = record
    override(app, triggers=triggers)

    response = await client.get(f"/api/v1/triggers/{record.trigger_id}")

    assert response.status_code == 200
    assert response.json() == record.model_dump(mode="json")
    triggers.get_trigger.assert_called_once_with(record.trigger_id)


async def test_unknown_trigger_returns_404(app, client, triggers):
    triggers.get_trigger.side_effect = TriggerNotFoundError(SECRET)
    override(app, triggers=triggers)

    response = await client.get(f"/api/v1/triggers/{uuid4()}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Trigger not found"}
    assert SECRET not in response.text


# --- Processed items ------------------------------------------------------


async def test_list_processed_items_passes_both_filters(app, client, memory):
    record = processed_item()
    memory.list_items.return_value = [record]
    override(app, memory=memory)

    response = await client.get(
        "/api/v1/processed-items",
        params={"item_key": record.item_key, "status": "PROCESSED", "limit": 5},
    )

    assert response.status_code == 200
    assert response.json() == [record.model_dump(mode="json")]
    memory.list_items.assert_called_once_with(
        scope="papers",
        item_key=record.item_key,
        status=ProcessingStatus.PROCESSED,
        limit=5,
    )


async def test_list_processed_items_defaults_to_no_filters(app, client, memory):
    memory.list_items.return_value = []
    override(app, memory=memory)

    response = await client.get("/api/v1/processed-items")

    assert response.status_code == 200
    assert response.json() == []
    memory.list_items.assert_called_once_with(
        scope="papers", item_key=None, status=None, limit=50
    )


@pytest.mark.parametrize(
    "params",
    [
        {"item_key": ""},
        {"item_key": "x" * 4097},
        {"status": "DONE"},
        {"status": "processed"},
        {"limit": 0},
        {"limit": 101},
        {"limit": "5.0"},
    ],
)
async def test_invalid_memory_filters_return_422_without_query(
    app, client, memory, params
):
    override(app, memory=memory)

    response = await client.get("/api/v1/processed-items", params=params)

    assert response.status_code == 422
    memory.list_items.assert_not_called()


async def test_busy_and_failed_records_stay_readable(app, client, memory):
    busy = processed_item(ProcessingStatus.PROCESSING)
    failed = processed_item(ProcessingStatus.FAILED)
    memory.list_items.return_value = [busy, failed]
    override(app, memory=memory)

    response = await client.get("/api/v1/processed-items")

    assert response.status_code == 200
    body = response.json()
    assert [item["status"] for item in body] == ["PROCESSING", "FAILED"]
    assert body[0]["result"] is None and body[0]["processed_at"] is None
    assert body[1]["error"]["code"] == "ITEM_PROCESSING_FAILED"


async def test_memory_query_storage_failure_returns_safe_503(app, client, memory):
    memory.list_items.side_effect = TaskStorageError(SECRET)
    override(app, memory=memory)

    response = await client.get("/api/v1/processed-items")

    assert response.status_code == 503
    assert response.json() == {"detail": "Memory storage is unavailable"}
    assert SECRET not in response.text
    assert "Traceback" not in response.text


async def test_phase_two_endpoints_remain_registered(app, client):
    paths = app.openapi()["paths"]

    assert "/api/v1/tasks" in paths
    assert "/api/v1/tasks/{task_id}/resume" in paths
    assert "/api/v1/approvals" in paths
    assert "/api/v1/schedules" in paths
    assert "/api/v1/triggers" in paths
    assert "/api/v1/processed-items" in paths


async def test_openapi_fire_documents_both_first_and_duplicate_acceptance(app, client):
    responses = app.openapi()["paths"]["/api/v1/schedules/{schedule_id}/fire"]["post"][
        "responses"
    ]
    for code in ("200", "201"):
        assert responses[code]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/TriggerResponse"
        }
