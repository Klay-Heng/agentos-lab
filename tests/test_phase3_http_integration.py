"""Phase 3 acceptance over HTTP with the real graph, scheduler and both stores.

tests/test_schedules.py, tests/test_triggers.py and tests/test_memory_workflow.py
verify each business module through its own service. This module drives the
P3-04 endpoints, so it asserts the HTTP contract together with persisted state,
task execution counts and the independent processor/tool call records.
"""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from threading import Event

import pytest
from fastapi.testclient import TestClient

from agentos.contracts import TaskStorageError
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.memory.samples import demo_memory_input
from agentos.models import TaskStatus

ANCHOR = datetime(2026, 1, 1, tzinfo=UTC)


def settings_for(tmp_path, *, scheduler_enabled=False):
    return Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=scheduler_enabled,
        _env_file=None,
    )


@pytest.fixture
def settings(tmp_path):
    return settings_for(tmp_path)


@pytest.fixture
def env(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, app


@pytest.fixture
def commit_fault(monkeypatch):
    """Fail one repository's commit before it, or lose its acknowledgement after.

    HTTP requests run on a worker thread, so unlike tests/conftest.py this
    helper does not assert on the closed connections from the main thread.
    """

    attempts = []

    def inject(repository, database_path, *, after_commit=False):
        failure = sqlite3.OperationalError("injected commit failure")

        class FailingCommitConnection(sqlite3.Connection):
            def commit(self):
                attempts.append(after_commit)
                if after_commit:
                    super().commit()
                raise failure

        def connect():
            return sqlite3.connect(
                database_path, isolation_level=None, factory=FailingCommitConnection
            )

        monkeypatch.setattr(repository, "_open", connect)
        return attempts

    return inject


def echo_request(text="hello"):
    return {"task_type": "demo_echo", "input": {"text": text}}


def memory_request(items=None):
    return {
        "task_type": "demo_memory",
        "input": demo_memory_input().model_dump(mode="json")
        if items is None
        else {"items": items},
    }


def schedule_body(request, *, interval_seconds=600, start_at=ANCHOR, enabled=False):
    return {
        "task_request": request,
        "interval_seconds": interval_seconds,
        "start_at": start_at.isoformat(),
        "enabled": enabled,
    }


def create_schedule(client, request=None, **changes):
    response = client.post(
        "/api/v1/schedules", json=schedule_body(request or echo_request(), **changes)
    )
    assert response.status_code == 201, response.text
    return response.json()


def fire(client, schedule_id, slot):
    return client.post(
        f"/api/v1/schedules/{schedule_id}/fire",
        json={"scheduled_for": slot.isoformat()},
    )


def counts(settings, *tables):
    with closing(sqlite3.connect(settings.task_database_path)) as connection:
        return tuple(
            connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        )


def tasks_for(settings, task_id):
    with closing(sqlite3.connect(settings.task_database_path)) as connection:
        return connection.execute(
            "SELECT status FROM tasks WHERE task_id = ?", (str(task_id),)
        ).fetchone()


# --- Schedule lifecycle over HTTP ----------------------------------------


def test_plan_is_created_listed_and_read_back_without_starting_a_timer(env):
    client, app = env

    created = create_schedule(client, enabled=False)

    assert created["enabled"] is False
    assert created["next_fire_at"] is None
    assert created["revision"] == 0
    assert created["task_request"] == echo_request()
    listed = client.get("/api/v1/schedules")
    assert listed.status_code == 200
    assert listed.json() == [created]
    fetched = client.get(f"/api/v1/schedules/{created['schedule_id']}")
    assert fetched.status_code == 200
    assert fetched.json() == created
    assert not hasattr(app.state, "scheduler")
    assert counts(app.state.settings, "triggers", "tasks") == (0, 0)


def test_patch_only_toggles_enabled_and_keeps_the_template_immutable(env):
    client, _ = env
    created = create_schedule(client, enabled=False)

    enabled = client.patch(
        f"/api/v1/schedules/{created['schedule_id']}", json={"enabled": True}
    )
    disabled = client.patch(
        f"/api/v1/schedules/{created['schedule_id']}", json={"enabled": False}
    )

    assert enabled.status_code == disabled.status_code == 200
    assert enabled.json()["enabled"] is True
    assert disabled.json()["enabled"] is False
    assert disabled.json()["revision"] == created["revision"] + 2
    for field in ("task_request", "interval_seconds", "start_at", "schedule_id"):
        assert disabled.json()[field] == created[field]
    rejected = client.patch(
        f"/api/v1/schedules/{created['schedule_id']}",
        json={"enabled": True, "interval_seconds": 30},
    )
    assert rejected.status_code == 422
    assert (
        client.get(f"/api/v1/schedules/{created['schedule_id']}").json()["enabled"]
        is False
    )


def test_unknown_plan_and_malformed_identifiers_are_refused(env):
    client, _ = env

    assert client.get("/api/v1/schedules/not-a-uuid").status_code == 422
    assert (
        client.get("/api/v1/schedules/00000000-0000-0000-0000-000000000000").status_code
        == 404
    )
    assert (
        client.patch(
            "/api/v1/schedules/00000000-0000-0000-0000-000000000000",
            json={"enabled": True},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/schedules/00000000-0000-0000-0000-000000000000/fire",
            json={"scheduled_for": ANCHOR.isoformat()},
        ).status_code
        == 404
    )
    assert client.get("/api/v1/triggers/not-a-uuid").status_code == 422
    assert (
        client.get("/api/v1/triggers/00000000-0000-0000-0000-000000000000").status_code
        == 404
    )


def test_unregistered_workflow_is_refused_before_a_plan_is_saved(tmp_path, monkeypatch):
    from agentos.adapters.langgraph import LangGraphWorkflowAdapter

    settings = settings_for(tmp_path)
    original = LangGraphWorkflowAdapter.__init__

    def without_memory(self, saver, *, governance=None, memory=None, **kwargs):
        original(self, saver, governance=governance, **kwargs)

    monkeypatch.setattr(LangGraphWorkflowAdapter, "__init__", without_memory)
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/schedules", json=schedule_body(memory_request())
        )

        assert response.status_code == 503
        assert response.json() == {"detail": "Workflow is unavailable"}
        assert counts(settings, "schedules", "triggers", "tasks") == (0, 0, 0)


# --- Trigger identity over HTTP ------------------------------------------


def test_manual_fire_creates_one_task_and_reentry_only_reads_it(env, settings):
    client, app = env
    created = create_schedule(client, enabled=True)

    first = fire(client, created["schedule_id"], ANCHOR)
    second = fire(client, created["schedule_id"], ANCHOR)

    assert first.status_code == 201
    assert first.json()["duplicate"] is False
    assert first.json()["task"]["status"] == "SUCCEEDED"
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["trigger_id"] == first.json()["trigger_id"]
    assert second.json()["task"] == first.json()["task"]
    assert counts(settings, "triggers", "tasks") == (1, 1)
    record = client.get(f"/api/v1/triggers/{first.json()['trigger_id']}")
    assert record.status_code == 200
    assert record.json()["task_id"] == first.json()["task"]["task_id"]
    assert record.json()["source"] == "manual"


def test_disabled_plan_refuses_to_fire_and_stays_disabled(env, settings):
    client, _ = env
    created = create_schedule(client, enabled=False)

    response = fire(client, created["schedule_id"], ANCHOR)

    assert response.status_code == 409
    assert counts(settings, "triggers", "tasks") == (0, 0)
    assert (
        client.get(f"/api/v1/schedules/{created['schedule_id']}").json()["enabled"]
        is False
    )


@pytest.mark.parametrize(
    "slot",
    [
        ANCHOR + timedelta(seconds=1),
        ANCHOR - timedelta(seconds=600),
        ANCHOR + timedelta(microseconds=1),
    ],
)
def test_unaligned_slots_are_refused_without_a_task(env, settings, slot):
    client, _ = env
    created = create_schedule(client, enabled=True)

    response = fire(client, created["schedule_id"], slot)

    assert response.status_code == 422
    assert counts(settings, "triggers", "tasks") == (0, 0)


def test_future_slot_is_refused_without_a_task(env, settings):
    client, _ = env
    start = datetime.now(UTC) + timedelta(days=1)
    created = create_schedule(client, enabled=True, start_at=start)

    response = fire(client, created["schedule_id"], start)

    assert response.status_code == 422
    assert counts(settings, "triggers", "tasks") == (0, 0)


def test_equivalent_slots_in_another_timezone_share_one_identity(env, settings):
    client, _ = env
    created = create_schedule(client, enabled=True)
    elsewhere = ANCHOR.astimezone(timezone(timedelta(hours=8)))

    first = fire(client, created["schedule_id"], ANCHOR)
    second = fire(client, created["schedule_id"], elsewhere)

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["trigger_id"] == first.json()["trigger_id"]
    assert counts(settings, "triggers", "tasks") == (1, 1)


def test_two_legal_slots_create_two_tasks_with_separate_records(env, settings):
    client, _ = env
    created = create_schedule(client, enabled=True)
    later = ANCHOR + timedelta(seconds=600)

    first = fire(client, created["schedule_id"], ANCHOR)
    second = fire(client, created["schedule_id"], later)

    assert first.status_code == second.status_code == 201
    assert first.json()["trigger_id"] != second.json()["trigger_id"]
    assert first.json()["task"]["task_id"] != second.json()["task"]["task_id"]
    assert counts(settings, "triggers", "tasks") == (2, 2)
    progress = client.get(f"/api/v1/schedules/{created['schedule_id']}").json()
    assert progress["last_accepted_for"] == later.isoformat().replace("+00:00", "Z")
    assert progress["next_fire_at"] == (
        later + timedelta(seconds=600)
    ).isoformat().replace("+00:00", "Z")


def test_trigger_query_filters_by_plan_and_task(env):
    client, _ = env
    first_plan = create_schedule(client, enabled=True)
    second_plan = create_schedule(client, enabled=True)
    first = fire(client, first_plan["schedule_id"], ANCHOR).json()
    second = fire(client, second_plan["schedule_id"], ANCHOR).json()

    everything = client.get("/api/v1/triggers").json()
    by_plan = client.get(
        "/api/v1/triggers", params={"schedule_id": first_plan["schedule_id"]}
    ).json()
    by_task = client.get(
        "/api/v1/triggers", params={"task_id": second["task"]["task_id"]}
    ).json()
    both = client.get(
        "/api/v1/triggers",
        params={
            "schedule_id": first_plan["schedule_id"],
            "task_id": second["task"]["task_id"],
        },
    ).json()

    assert len(everything) == 2
    assert [record["trigger_id"] for record in by_plan] == [first["trigger_id"]]
    assert [record["trigger_id"] for record in by_task] == [second["trigger_id"]]
    assert both == []


def test_trigger_list_keeps_a_bounded_limit_and_stable_order(env):
    client, _ = env
    created = create_schedule(client, enabled=True)
    slots = [ANCHOR + timedelta(seconds=600 * index) for index in range(3)]
    for slot in slots:
        assert fire(client, created["schedule_id"], slot).status_code == 201

    limited = client.get("/api/v1/triggers", params={"limit": 2}).json()
    everything = client.get("/api/v1/triggers").json()

    assert [record["scheduled_for"] for record in limited] == [
        slot.isoformat().replace("+00:00", "Z") for slot in slots[:2]
    ]
    assert [record["trigger_id"] for record in everything] == [
        record["trigger_id"] for record in limited
    ] + [everything[-1]["trigger_id"]]
    assert client.get("/api/v1/triggers", params={"limit": 0}).status_code == 422
    assert client.get("/api/v1/triggers", params={"limit": 101}).status_code == 422


def test_concurrent_http_fires_accept_one_slot_once(env, settings, monkeypatch):
    client, app = env
    created = create_schedule(client, enabled=True)
    trigger_service = app.state.trigger_service
    runtime = app.state.runtime
    original_submit = trigger_service.submit
    original_run_created = runtime.run_created
    barrier = threading.Barrier(4)
    executions = []

    def synchronized(event):
        barrier.wait(timeout=10)
        return original_submit(event)

    def track(task_id):
        executions.append(task_id)
        return original_run_created(task_id)

    monkeypatch.setattr(trigger_service, "submit", synchronized)
    monkeypatch.setattr(runtime, "run_created", track)

    def run(_):
        return fire(client, created["schedule_id"], ANCHOR).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(run, range(4)))

    assert sorted(codes) == [200, 200, 200, 201]
    assert len(executions) == 1
    assert counts(settings, "triggers", "tasks") == (1, 1)
    body = client.get("/api/v1/triggers").json()
    assert len(body) == 1
    assert body[0]["task_id"] == str(executions[0])
    assert tasks_for(settings, executions[0]) == ("SUCCEEDED",)


# --- Memory records over HTTP --------------------------------------------


def test_processed_items_explain_processed_and_duplicate_outcomes(env, settings):
    client, app = env
    first = client.post("/api/v1/tasks", json=memory_request())
    assert first.status_code == 201
    assert (
        first.json()["result"]["processed"],
        first.json()["result"]["duplicates"],
        first.json()["result"]["busy"],
    ) == (4, 3, 0)
    second = client.post("/api/v1/tasks", json=memory_request()).json()
    assert second["result"]["processed"] == 0
    assert second["result"]["duplicates"] == 7
    assert len(app.state.paper_processor.calls) == 4

    records = client.get("/api/v1/processed-items")
    assert records.status_code == 200
    items = records.json()
    assert len(items) == 4
    assert {item["scope"] for item in items} == {"papers"}
    assert {item["identity_version"] for item in items} == {1}
    assert {item["status"] for item in items} == {"PROCESSED"}
    assert {item["task_id"] for item in items} == {first.json()["task_id"]}
    assert {item["identity_kind"] for item in items} == {"doi", "url", "content"}
    for item in items:
        assert (
            item["item_key"] == f"{item['identity_kind']}:{item['normalized_identity']}"
        )
        assert item["result"]["text"]
        assert item["processed_at"] is not None

    by_key = client.get(
        "/api/v1/processed-items", params={"item_key": items[0]["item_key"]}
    ).json()
    assert by_key == [items[0]]
    by_status = client.get(
        "/api/v1/processed-items", params={"status": "PROCESSED"}
    ).json()
    assert len(by_status) == 4
    assert (
        client.get(
            "/api/v1/processed-items",
            params={"item_key": items[0]["item_key"], "status": "FAILED"},
        ).json()
        == []
    )
    assert counts(settings, "processed_items") == (4,)


def test_memory_deduplication_is_independent_of_trigger_deduplication(env):
    client, app = env
    plan = create_schedule(client, memory_request(), enabled=True)

    first = fire(client, plan["schedule_id"], ANCHOR)
    same_slot = fire(client, plan["schedule_id"], ANCHOR)
    next_slot = fire(client, plan["schedule_id"], ANCHOR + timedelta(seconds=600))

    assert first.status_code == 201
    assert same_slot.status_code == 200
    assert next_slot.status_code == 201
    assert first.json()["task"]["result"]["processed"] == 4
    assert next_slot.json()["task"]["result"]["duplicates"] == 7
    assert next_slot.json()["task"]["task_id"] != first.json()["task"]["task_id"]
    assert len(app.state.paper_processor.calls) == 4
    owners = {item["task_id"] for item in client.get("/api/v1/processed-items").json()}
    assert owners == {first.json()["task"]["task_id"]}


def test_busy_record_is_reported_without_claiming_or_processing(env):
    client, app = env
    processor = app.state.paper_processor
    entered, release = Event(), Event()

    def blocked(item):
        result = processor(item)
        entered.set()
        assert release.wait(10)
        return result

    app.state.memory_service._processor = blocked
    request = memory_request([{"title": "one paper"}])
    with ThreadPoolExecutor(max_workers=1) as pool:
        winner = pool.submit(client.post, "/api/v1/tasks", json=request)
        try:
            assert entered.wait(5)
            busy = client.post("/api/v1/tasks", json=request).json()
            assert busy["result"]["busy"] == 1
            assert busy["result"]["processed"] == busy["result"]["duplicates"] == 0
            records = client.get(
                "/api/v1/processed-items", params={"status": "PROCESSING"}
            ).json()
            assert len(records) == 1
            assert records[0]["status"] == "PROCESSING"
            assert records[0]["result"] is None
            assert records[0]["processed_at"] is None
            assert records[0]["task_id"] == busy["result"]["items"][0]["task_id"]
        finally:
            release.set()
        assert winner.result(timeout=10).status_code == 201

    assert len(processor.calls) == 1
    assert (
        client.get("/api/v1/processed-items", params={"status": "PROCESSING"}).json()
        == []
    )


def test_failed_item_is_kept_and_never_retried_by_a_later_task(env):
    client, app = env
    processor = app.state.paper_processor

    def failing(item):
        processor(item)
        raise RuntimeError("private provider details")

    app.state.memory_service._processor = failing
    first = client.post("/api/v1/tasks", json=memory_request([{"title": "bad paper"}]))

    assert first.status_code == 201
    assert first.json()["status"] == "FAILED"
    assert first.json()["error"]["code"] == "WORKFLOW_EXECUTION_FAILED"
    assert "private" not in first.text
    failed = client.get("/api/v1/processed-items", params={"status": "FAILED"}).json()
    assert len(failed) == 1
    assert failed[0]["error"]["code"] == "ITEM_PROCESSING_FAILED"
    assert "private" not in str(failed)
    assert failed[0]["result"] is None

    app.state.memory_service._processor = processor
    second = client.post("/api/v1/tasks", json=memory_request([{"title": "bad paper"}]))
    assert second.status_code == 201
    assert second.json()["status"] == "FAILED"
    assert len(processor.calls) == 1
    assert len(client.get("/api/v1/processed-items").json()) == 1


# --- Real timer over HTTP ------------------------------------------------


def test_real_timer_creates_tasks_through_the_http_trigger_query(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, scheduler_enabled=True)
    app = create_app(settings)
    completed = Event()
    finished = []
    with TestClient(app) as client:
        scheduler = app.state.scheduler
        original = app.state.runtime.run_created

        def track(task_id):
            task = original(task_id)
            finished.append(task)
            if len(finished) >= 2:
                completed.set()
            return task

        monkeypatch.setattr(app.state.runtime, "run_created", track)
        created = create_schedule(
            client,
            echo_request("timer"),
            interval_seconds=1,
            start_at=datetime.now(UTC) + timedelta(seconds=1),
            enabled=True,
        )

        assert completed.wait(60), "the real scheduler did not submit two tasks"
        scheduler.stop()
        assert app.state.runtime.scheduler.wait_idle()

        records = client.get(
            "/api/v1/triggers", params={"schedule_id": created["schedule_id"]}
        ).json()
        assert len(records) >= 2
        assert {record["source"] for record in records} == {"timer"}
        assert {record["task_id"] for record in records} == {
            str(task.task_id) for task in finished
        }
        for record in records:
            located = client.get(f"/api/v1/triggers/{record['trigger_id']}")
            assert located.status_code == 200
            assert located.json()["task_id"] == record["task_id"]
            assert (
                client.get(f"/api/v1/tasks/{record['task_id']}").json()["status"]
                == "SUCCEEDED"
            )
        plan = client.get(f"/api/v1/schedules/{created['schedule_id']}").json()
        assert plan["last_accepted_for"] == records[-1]["scheduled_for"]
        assert not scheduler.running
        assert scheduler.job_ids() == []


def test_disabled_plan_stops_creating_tasks_and_records_survive_restart(
    tmp_path, monkeypatch
):
    settings = settings_for(tmp_path, scheduler_enabled=True)
    app = create_app(settings)
    with TestClient(app) as client:
        completed = Event()
        release = Event()
        original = app.state.schedule_service.fire

        def track(*args, **kwargs):
            result = original(*args, **kwargs)
            completed.set()
            # Hold the completed callback until the client disables the plan.
            # max_instances=1 then prevents a second slot racing the snapshot.
            assert release.wait(60), "client did not release the timer callback"
            return result

        monkeypatch.setattr(app.state.schedule_service, "fire", track)
        try:
            # A short interval remains observable if slow registration skips
            # the first slot; do not rely on a 100 ms registration window.
            created = create_schedule(
                client,
                echo_request("restart"),
                interval_seconds=1,
                start_at=datetime.now(UTC) + timedelta(seconds=1),
                enabled=True,
            )
            assert completed.wait(60), "the real timer did not finish its callback"
            accepted = client.get(
                "/api/v1/triggers", params={"schedule_id": created["schedule_id"]}
            ).json()
            assert accepted
            disabled = client.patch(
                f"/api/v1/schedules/{created['schedule_id']}", json={"enabled": False}
            )
            assert disabled.status_code == 200
            assert disabled.json()["enabled"] is False
            assert app.state.scheduler.running
            assert app.state.scheduler.job_ids() == []
        finally:
            release.set()
        # A callback queued before disabling must also recheck the saved flag.
        from uuid import UUID

        app.state.scheduler.run_due(UUID(created["schedule_id"]))
        assert counts(settings, "triggers") == (len(accepted),)

    restarted = create_app(settings)
    with TestClient(restarted) as client:
        preserved = client.get(
            "/api/v1/triggers", params={"schedule_id": created["schedule_id"]}
        ).json()
        assert [record["trigger_id"] for record in preserved] == [
            record["trigger_id"] for record in accepted
        ]
        assert (
            client.get(f"/api/v1/schedules/{created['schedule_id']}").json()["enabled"]
            is False
        )
        assert restarted.state.scheduler.job_ids() == []
        assert counts(settings, "triggers") == (len(accepted),)


# --- Failure and uncertainty over HTTP -----------------------------------


def test_enabled_plan_rebuilds_future_job_without_replaying_old_slots(tmp_path):
    settings = settings_for(tmp_path)
    anchor = datetime.now(UTC) - timedelta(days=1)
    with TestClient(create_app(settings)) as client:
        plan = create_schedule(
            client, interval_seconds=31536000, start_at=anchor, enabled=True
        )
        first = fire(client, plan["schedule_id"], anchor)
        assert first.status_code == 201
    restarted_settings = settings.model_copy(update={"scheduler_enabled": True})
    restarted = create_app(restarted_settings)
    with TestClient(restarted) as client:
        scheduler = restarted.state.scheduler
        assert scheduler.job_ids() == [f"schedule:{plan['schedule_id']}"]
        job = scheduler._scheduler.get_job(scheduler.job_ids()[0])
        assert job.next_run_time == anchor + timedelta(seconds=31536000)
        assert job.next_run_time > datetime.now(UTC)
        records = client.get(
            "/api/v1/triggers", params={"schedule_id": plan["schedule_id"]}
        ).json()
        assert len(records) == 1
        assert records[0]["task_id"] == first.json()["task"]["task_id"]
        assert counts(settings, "tasks", "triggers") == (1, 1)


@pytest.mark.parametrize("fault", ["checkpoint", "task"])
def test_fire_after_business_success_and_cross_store_failure_never_reprocesses(
    env, settings, monkeypatch, fault
):
    client, app = env
    plan = create_schedule(
        client, memory_request([{"title": "one paper"}]), enabled=True
    )
    with monkeypatch.context() as patch:
        if fault == "checkpoint":
            saver = app.state.runtime._adapter._graphs["demo_memory"].checkpointer
            original = saver.put

            def put(config, checkpoint, metadata, new_versions):
                if "result" in checkpoint["channel_values"]:
                    raise sqlite3.OperationalError("private checkpoint failure")
                return original(config, checkpoint, metadata, new_versions)

            patch.setattr(saver, "put", put)
        else:
            with closing(sqlite3.connect(settings.task_database_path)) as connection:
                connection.execute(
                    "CREATE TRIGGER reject_completed_task BEFORE UPDATE ON tasks "
                    "WHEN NEW.status = 'SUCCEEDED' "
                    "BEGIN SELECT RAISE(ABORT, 'private task failure'); END"
                )
                connection.commit()
        response = fire(client, plan["schedule_id"], ANCHOR)
        assert response.status_code == 503
        assert "private" not in response.text
    with closing(sqlite3.connect(settings.task_database_path)) as connection:
        connection.execute("DROP TRIGGER IF EXISTS reject_completed_task")
        connection.commit()
    records = client.get("/api/v1/processed-items").json()
    assert len(records) == 1 and records[0]["status"] == "PROCESSED"
    assert len(app.state.paper_processor.calls) == 1
    repeated = fire(client, plan["schedule_id"], ANCHOR)
    assert repeated.status_code == 200
    assert repeated.json()["task"]["status"] == "RUNNING"
    assert repeated.json()["task"]["task_id"] == records[0]["task_id"]
    later = fire(client, plan["schedule_id"], ANCHOR + timedelta(seconds=600))
    assert later.status_code == 201
    assert later.json()["task"]["result"]["duplicates"] == 1
    assert len(app.state.paper_processor.calls) == 1
    assert counts(settings, "tasks", "triggers", "processed_items") == (2, 2, 1)


@pytest.mark.parametrize("after_commit", [False, True])
def test_commit_failure_over_http_never_leaves_half_a_relation(
    settings, monkeypatch, commit_fault, after_commit
):
    app = create_app(settings)
    with TestClient(app) as client:
        created = create_schedule(client, enabled=True)
        repository = app.state.trigger_service._repository
        original_open = repository._open
        attempts = commit_fault(
            repository, settings.task_database_path, after_commit=after_commit
        )

        failed = fire(client, created["schedule_id"], ANCHOR)

        assert failed.status_code == 503
        assert failed.json() == {"detail": "Task storage is unavailable"}
        assert "Traceback" not in failed.text
        assert attempts, "the injected commit failure was never reached"
        monkeypatch.setattr(repository, "_open", original_open)
        assert counts(settings, "triggers", "tasks") == (
            (1, 1) if after_commit else (0, 0)
        )

        replay = fire(client, created["schedule_id"], ANCHOR)

        assert replay.status_code == (200 if after_commit else 201)
        assert replay.json()["duplicate"] is after_commit
        assert replay.json()["task"]["status"] == (
            "CREATED" if after_commit else "SUCCEEDED"
        )
        assert counts(settings, "triggers", "tasks") == (1, 1)
        again = fire(client, created["schedule_id"], ANCHOR)
        assert again.status_code == 200
        assert again.json()["task"] == replay.json()["task"]


def test_lost_acknowledgement_after_execution_is_read_not_replayed(
    settings, monkeypatch
):
    app = create_app(settings)
    with TestClient(app) as client:
        created = create_schedule(client, enabled=True)
        runtime = app.state.runtime
        adapter = runtime._adapter
        original_execute = adapter.execute
        executions = []

        def execute_then_lose(task_type, input_data, thread_id, *, task_id):
            original_execute(task_type, input_data, thread_id, task_id=task_id)
            executions.append(task_id)
            raise TaskStorageError("injected after execution")

        monkeypatch.setattr(adapter, "execute", execute_then_lose)
        failed = fire(client, created["schedule_id"], ANCHOR)

        assert failed.status_code == 503
        assert len(executions) == 1
        monkeypatch.setattr(adapter, "execute", original_execute)
        replay = fire(client, created["schedule_id"], ANCHOR)

        assert replay.status_code == 200
        assert replay.json()["duplicate"] is True
        assert replay.json()["task"]["status"] == "RUNNING"
        assert counts(settings, "triggers", "tasks") == (1, 1)
        assert len(executions) == 1


def test_trigger_and_task_rows_roll_back_together_on_an_insert_failure(
    settings, monkeypatch
):
    app = create_app(settings)
    with TestClient(app) as client:
        created = create_schedule(client, enabled=True)
        with closing(sqlite3.connect(settings.task_database_path)) as connection:
            connection.execute(
                "CREATE TRIGGER reject_task BEFORE INSERT ON tasks "
                "BEGIN SELECT RAISE(ABORT, 'injected'); END"
            )
            connection.commit()

        failed = fire(client, created["schedule_id"], ANCHOR)

        assert failed.status_code == 503
        assert counts(settings, "triggers", "tasks") == (0, 0)
        assert client.get("/api/v1/triggers").json() == []
        with closing(sqlite3.connect(settings.task_database_path)) as connection:
            connection.execute("DROP TRIGGER reject_task")
            connection.commit()
        assert fire(client, created["schedule_id"], ANCHOR).status_code == 201
        assert counts(settings, "triggers", "tasks") == (1, 1)


@pytest.mark.parametrize("after_commit", [False, True])
def test_memory_result_save_failure_over_http_never_processes_twice(
    settings, monkeypatch, commit_fault, after_commit
):
    app = create_app(settings)
    with TestClient(app) as client:
        processor = app.state.paper_processor
        repository = app.state.memory_service._repository
        original_open = repository._open
        attempts = []

        def process_then_lose(item):
            nonlocal attempts
            result = processor(item)
            # The claim has committed; fail only the outcome transaction.
            attempts = commit_fault(
                repository, settings.task_database_path, after_commit=after_commit
            )
            return result

        app.state.memory_service._processor = process_then_lose
        failed = client.post(
            "/api/v1/tasks", json=memory_request([{"title": "one paper"}])
        )

        assert failed.status_code == 503
        assert failed.json() == {"detail": "Task storage is unavailable"}
        assert attempts, "the injected commit failure was never reached"
        monkeypatch.setattr(repository, "_open", original_open)
        assert len(processor.calls) == 1
        records = client.get("/api/v1/processed-items").json()
        assert len(records) == 1
        assert records[0]["status"] == ("PROCESSED" if after_commit else "PROCESSING")

        app.state.memory_service._processor = processor
        second = client.post(
            "/api/v1/tasks", json=memory_request([{"title": "one paper"}])
        )
        assert second.status_code == 201
        assert second.json()["result"]["duplicates" if after_commit else "busy"] == 1
        assert len(processor.calls) == 1


# --- Regression of earlier phases ----------------------------------------


def test_scheduled_tool_task_still_resumes_through_the_original_approval(env, settings):
    client, app = env
    created = create_schedule(
        client,
        {"task_type": "demo_tool", "input": {"tool_name": "mock_notify", "text": "hi"}},
        enabled=True,
    )

    waiting = fire(client, created["schedule_id"], ANCHOR)

    assert waiting.status_code == 201
    assert waiting.json()["task"]["status"] == TaskStatus.WAITING_APPROVAL
    task_id = waiting.json()["task"]["task_id"]
    approvals = client.get("/api/v1/approvals", params={"task_id": task_id}).json()
    assert len(approvals) == 1
    assert len(app.state.tool_executor.calls) == 0

    repeat = fire(client, created["schedule_id"], ANCHOR)
    assert repeat.status_code == 200
    assert repeat.json()["task"]["status"] == TaskStatus.WAITING_APPROVAL
    assert len(app.state.tool_executor.calls) == 0

    decided = client.post(
        f"/api/v1/approvals/{approvals[0]['approval_id']}/decision",
        json={"decision": "APPROVED", "decision_by": "owner"},
    )
    assert decided.status_code == 200
    resumed = client.post(
        f"/api/v1/tasks/{task_id}/resume",
        json={"approval_id": approvals[0]["approval_id"]},
    )
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "SUCCEEDED"
    assert resumed.json()["result"]["executed"] is True
    assert len(app.state.tool_executor.calls) == 1
    assert counts(settings, "triggers", "tasks") == (1, 1)

    after = fire(client, created["schedule_id"], ANCHOR)
    assert after.status_code == 200
    assert after.json()["task"]["status"] == "SUCCEEDED"
    assert len(app.state.tool_executor.calls) == 1


def test_phase_one_and_two_endpoints_keep_their_contract(env):
    client, _ = env

    health = client.get("/api/v1/health")
    created = client.post("/api/v1/tasks", json=echo_request("  regression\n"))
    queried = client.get(f"/api/v1/tasks/{created.json()['task_id']}")
    missing = client.get("/api/v1/tasks/00000000-0000-0000-0000-000000000000")
    approvals = client.get("/api/v1/approvals")

    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert created.status_code == 201
    assert created.json()["status"] == "SUCCEEDED"
    assert created.json()["result"]["text"] == "regression"
    assert queried.status_code == 200
    assert queried.json() == created.json()
    assert missing.status_code == 404
    assert approvals.status_code == 200
    assert approvals.json() == []
