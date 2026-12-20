"""Real lifespan, graph, HTTP tasks, schedule/trigger and both SQLite stores."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from fastapi.testclient import TestClient

from agentos.contracts import TaskStorageError, WorkflowConfigurationError
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.memory.samples import demo_memory_input
from agentos.models import (
    CreateScheduleRequest,
    CreateTaskRequest,
    DemoMemoryResult,
    FireScheduleRequest,
)
from agentos.storage import SQLiteMemoryRepository


@pytest.fixture
def settings(tmp_path):
    return Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=False,
        _env_file=None,
    )


def payload(items=None):
    return {
        "task_type": "demo_memory",
        "input": demo_memory_input().model_dump(mode="json")
        if items is None
        else {"items": items},
    }


def test_same_batch_cross_task_and_restart_deduplicate_in_real_application(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.post("/api/v1/tasks", json=payload())
        assert response.status_code == 201
        first = response.json()
        assert first["status"] == "SUCCEEDED"
        assert (
            first["result"]["processed"],
            first["result"]["duplicates"],
            first["result"]["busy"],
        ) == (4, 3, 0)
        assert len(app.state.paper_processor.calls) == 4
        second = client.post("/api/v1/tasks", json=payload()).json()
        assert second["task_id"] != first["task_id"]
        assert second["thread_id"] != first["thread_id"]
        assert (
            second["result"]["processed"] == 0 and second["result"]["duplicates"] == 7
        )
        assert all(
            item["task_id"] == first["task_id"] for item in second["result"]["items"]
        )
        assert len(app.state.paper_processor.calls) == 4
        graph = app.state.runtime._adapter._graphs["demo_memory"]
        snapshot = graph.get_state({"configurable": {"thread_id": first["thread_id"]}})
        assert snapshot.next == ()
        assert DemoMemoryResult.model_validate(
            snapshot.values["result"]
        ) == DemoMemoryResult.model_validate(first["result"])
        assert client.get(f"/api/v1/tasks/{first['task_id']}").json() == first
    assert not hasattr(app.state, "memory_service")
    assert not hasattr(app.state, "paper_processor")
    with TestClient(create_app(settings)) as restarted:
        assert restarted.get(f"/api/v1/tasks/{first['task_id']}").json() == first
        next_task = restarted.post("/api/v1/tasks", json=payload()).json()
        assert (
            next_task["status"] == "SUCCEEDED"
            and next_task["result"]["duplicates"] == 7
        )
        assert restarted.app.state.paper_processor.calls == ()
        assert len(restarted.app.state.memory_service.list_items()) == 4


def test_graph_node_reentry_reuses_durable_claims(settings):
    app = create_app(settings)
    with TestClient(app):
        task = app.state.runtime.create_and_run(
            CreateTaskRequest.model_validate(payload())
        )
        graph = app.state.runtime._adapter._graphs["demo_memory"]
        reentered = graph.invoke(
            {
                "task_id": str(task.task_id),
                "thread_id": str(task.thread_id),
                "input": task.input.model_dump(mode="json"),
            },
            {"configurable": {"thread_id": str(task.thread_id)}},
        )
        assert reentered["result"]["duplicates"] == 7
        assert len(app.state.paper_processor.calls) == 4


def test_cross_schedule_and_time_slot_memory_is_independent_of_trigger_dedup(settings):
    app = create_app(settings)
    with TestClient(app):
        service = app.state.schedule_service
        start = datetime(2026, 1, 1, tzinfo=UTC)
        request = CreateScheduleRequest(
            task_request=payload(), interval_seconds=10, start_at=start, enabled=True
        )
        first_schedule, other_schedule = (
            service.create(request),
            service.create(request),
        )
        first = service.fire(
            first_schedule.schedule_id, FireScheduleRequest(scheduled_for=start)
        )
        same = service.fire(
            first_schedule.schedule_id, FireScheduleRequest(scheduled_for=start)
        )
        later = service.fire(
            first_schedule.schedule_id,
            FireScheduleRequest(scheduled_for=start + timedelta(seconds=10)),
        )
        other = service.fire(
            other_schedule.schedule_id, FireScheduleRequest(scheduled_for=start)
        )
        assert same.duplicate and same.task == first.task
        assert len({first.task.task_id, later.task.task_id, other.task.task_id}) == 3
        assert first.task.result.processed == 4
        assert later.task.result.duplicates == other.task.result.duplicates == 7
        assert len(app.state.paper_processor.calls) == 4


def test_batch_failure_keeps_earlier_success_and_never_retries_failed_item(settings):
    app = create_app(settings)
    items = [{"title": "good"}, {"title": "bad"}, {"title": "not reached"}]
    with TestClient(app) as client:
        original = app.state.paper_processor

        def fail_bad(item):
            result = original(item)
            if item.title == "bad":
                raise RuntimeError("private processing details")
            return result

        app.state.memory_service._processor = fail_bad
        for _ in range(2):
            response = client.post("/api/v1/tasks", json=payload(items))
            assert response.status_code == 201
            assert response.json()["status"] == "FAILED"
            assert response.json()["result"] is None
            assert "private" not in response.text
        records = app.state.memory_service.list_items()
        assert [record.status for record in records] == ["PROCESSED", "FAILED"]
        assert len(original.calls) == 2
        assert records[1].processed_at is None


@pytest.mark.parametrize("fault", ["memory_result", "checkpoint_result", "task_result"])
def test_post_processing_save_failure_is_503_and_next_task_never_reprocesses(
    settings, monkeypatch, fault
):
    app = create_app(settings)
    items = [{"title": "one paper"}]
    with TestClient(app) as client:
        with monkeypatch.context() as patch:
            if fault == "checkpoint_result":
                saver = app.state.runtime._adapter._graphs["demo_memory"].checkpointer
                original = saver.put

                def put(config, checkpoint, metadata, new_versions):
                    if "result" in checkpoint["channel_values"]:
                        raise sqlite3.OperationalError("private checkpoint path")
                    return original(config, checkpoint, metadata, new_versions)

                patch.setattr(saver, "put", put)
            else:
                table = "processed_items" if fault == "memory_result" else "tasks"
                status = "PROCESSED" if fault == "memory_result" else "SUCCEEDED"
                with sqlite3.connect(settings.task_database_path) as connection:
                    connection.execute(
                        f"CREATE TRIGGER fail_result BEFORE UPDATE ON {table} "
                        f"WHEN NEW.status = '{status}' "
                        "BEGIN SELECT RAISE(ABORT, 'private SQL details'); END"
                    )
            response = client.post("/api/v1/tasks", json=payload(items))
            assert response.status_code == 503
            assert "private" not in response.text
        with sqlite3.connect(settings.task_database_path) as connection:
            connection.execute("DROP TRIGGER IF EXISTS fail_result")
            assert (
                connection.execute("SELECT status FROM tasks").fetchone()[0]
                == "RUNNING"
            )
        record = app.state.memory_service.list_items()[0]
        assert record.status == (
            "PROCESSING" if fault == "memory_result" else "PROCESSED"
        )
        assert len(app.state.paper_processor.calls) == 1
        following = client.post("/api/v1/tasks", json=payload(items)).json()
        assert following["status"] == "SUCCEEDED"
        assert (
            following["result"]["busy" if fault == "memory_result" else "duplicates"]
            == 1
        )
        assert following["result"]["processed"] == 0
        assert len(app.state.paper_processor.calls) == 1


def test_processing_uncertainty_survives_restart_without_automatic_replay(settings):
    app = create_app(settings)
    items = [{"title": "one paper"}]
    with TestClient(app) as client:

        def uncertain(item):
            app.state.paper_processor(item)
            raise TaskStorageError("private dependency storage")

        app.state.memory_service._processor = uncertain
        assert client.post("/api/v1/tasks", json=payload(items)).status_code == 503
        original = app.state.memory_service.list_items()[0]
    with TestClient(create_app(settings)) as client:
        assert client.app.state.paper_processor.calls == ()
        assert client.app.state.memory_service.list_items() == [original]
        result = client.post("/api/v1/tasks", json=payload(items)).json()["result"]
        assert (result["processed"], result["duplicates"], result["busy"]) == (0, 0, 1)
        assert client.app.state.paper_processor.calls == ()


def test_absent_memory_dependency_still_rejects_before_task_write(settings):
    from langgraph.checkpoint.sqlite import SqliteSaver

    from agentos.adapters.langgraph import LangGraphWorkflowAdapter
    from agentos.runtime.service import RuntimeService
    from agentos.storage import SQLiteTaskRepository

    with TestClient(create_app(settings)):
        with SqliteSaver.from_conn_string(
            str(settings.checkpoint_database_path)
        ) as saver:
            runtime = RuntimeService(
                SQLiteTaskRepository(settings.task_database_path),
                LangGraphWorkflowAdapter(saver),
            )
            with pytest.raises(WorkflowConfigurationError):
                runtime.create_and_run(CreateTaskRequest.model_validate(payload()))
        assert SQLiteMemoryRepository(settings.task_database_path).list() == []


def test_memory_initialization_failure_is_safe_and_publishes_no_resources(
    settings, monkeypatch
):
    def fail(self):
        raise sqlite3.OperationalError("private startup path")

    monkeypatch.setattr(SQLiteMemoryRepository, "initialize", fail)
    app = create_app(settings)
    with pytest.raises(TaskStorageError, match="Could not initialize runtime"):
        with TestClient(app):
            pytest.fail("Startup should fail")
    assert not hasattr(app.state, "memory_service")
    assert not hasattr(app.state, "runtime")


@pytest.mark.parametrize(
    "invalid",
    [
        {"title": "bad", "doi": "invalid"},
        {"title": "bad", "doi": "https://doi.org/10.1234/foo%00bar"},
        {"title": "bad", "url": "https://example.org/?id=%FF"},
        {"title": "bad", "doi": "10.1234/valid", "url": "https://example.org/?id=%FF"},
        {"title": "bad", "url": "https://reader:private-password@example.org/paper"},
        {
            "title": "bad",
            "doi": "10.1234/valid",
            "url": "https://reader:private-password@example.org/paper",
        },
        {"title": "bad", "url": "https://example.org/" + "a" * 4096},
    ],
)
def test_invalid_second_item_returns_422_before_any_task_or_memory_write(
    settings, invalid
):
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/tasks", json=payload([{"title": "valid first paper"}, invalid])
        )
        assert response.status_code == 422
        assert app.state.paper_processor.calls == ()
        assert app.state.memory_service.list_items() == []
        with sqlite3.connect(settings.task_database_path) as connection:
            assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
            assert (
                connection.execute("SELECT COUNT(*) FROM triggers").fetchone()[0] == 0
            )


def test_concurrent_http_tasks_report_busy_then_duplicate_without_reprocessing(
    settings,
):
    app = create_app(settings)
    entered, release = Event(), Event()
    with TestClient(app) as client:
        processor = app.state.paper_processor

        def blocked(item):
            result = processor(item)
            entered.set()
            assert release.wait(10)
            return result

        app.state.memory_service._processor = blocked
        request = payload([{"title": "one paper"}])
        with ThreadPoolExecutor(max_workers=1) as pool:
            winner = pool.submit(client.post, "/api/v1/tasks", json=request)
            try:
                assert entered.wait(5)
                claimed = app.state.memory_service.list_items()[0]
                busy_response = client.post("/api/v1/tasks", json=request)
                assert busy_response.status_code == 201
                busy = busy_response.json()
                assert busy["status"] == "SUCCEEDED"
                assert busy["result"]["processed"] == busy["result"]["duplicates"] == 0
                assert busy["result"]["busy"] == 1
                assert busy["result"]["items"][0]["task_id"] == str(claimed.task_id)
                assert len(processor.calls) == 1
            finally:
                release.set()
            processed_response = winner.result(timeout=10)
        assert processed_response.status_code == 201
        processed = processed_response.json()
        assert processed["task_id"] == str(claimed.task_id)
        assert processed["result"]["processed"] == 1
        duplicate_response = client.post("/api/v1/tasks", json=request)
        assert duplicate_response.status_code == 201
        duplicate = duplicate_response.json()
        assert duplicate["result"]["duplicates"] == 1
        assert duplicate["result"]["items"][0]["task_id"] == processed["task_id"]
        assert len({busy["task_id"], processed["task_id"], duplicate["task_id"]}) == 3
        assert (
            len({busy["thread_id"], processed["thread_id"], duplicate["thread_id"]})
            == 3
        )
        assert len(processor.calls) == 1


def test_real_timer_memory_batches_share_dedup_records(tmp_path, monkeypatch):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=True,
        _env_file=None,
    )
    app = create_app(settings)
    completed = Event()
    tasks = []
    with TestClient(app):
        original = app.state.runtime.run_created

        def track(task_id):
            task = original(task_id)
            tasks.append(task)
            if len(tasks) >= 2:
                completed.set()
            return task

        monkeypatch.setattr(app.state.runtime, "run_created", track)
        schedule = app.state.schedule_service.create(
            CreateScheduleRequest(
                task_request=payload(),
                interval_seconds=1,
                start_at=datetime.now(UTC) + timedelta(seconds=1),
                enabled=True,
            )
        )
        # This is an eventual-completion/dedup test, not an I/O latency test.
        # Slow Windows runners can take over eight seconds for the first real
        # graph batch alone. Keep a bounded wait for both committed batches;
        # the business and trigger invariants below remain platform independent.
        assert completed.wait(60), "real timer did not finish two Memory batches"
        # Drain the real callback before checking committed schedule progress.
        app.state.scheduler.stop()
        assert app.state.runtime.scheduler.wait_idle()
        tasks = [app.state.runtime.get_task(t.task_id) for t in tasks]
        assert len(tasks) >= 2
        assert len({task.task_id for task in tasks}) == len(tasks)
        assert len({task.thread_id for task in tasks}) == len(tasks)
        assert all(task.status == "SUCCEEDED" for task in tasks)
        assert (tasks[0].result.processed, tasks[0].result.duplicates) == (4, 3)
        assert all(
            (task.result.processed, task.result.duplicates) == (0, 7)
            for task in tasks[1:]
        )
        assert len(app.state.paper_processor.calls) == 4
        triggers = app.state.trigger_service.list_triggers(
            schedule_id=schedule.schedule_id
        )
        assert len(triggers) == len(tasks)
        assert all(r.source == "timer" for r in triggers)
        assert {r.task_id for r in triggers} == {t.task_id for t in tasks}
        assert (
            triggers[1].scheduled_for - triggers[0].scheduled_for
        ).total_seconds() >= 1
        assert (
            app.state.schedule_service.get(schedule.schedule_id).last_accepted_for
            == triggers[-1].scheduled_for
        )
        assert (
            app.state.schedule_service._repository.get_pending_timer_slot(
                schedule.schedule_id
            )
            is None
        )
        with closing(sqlite3.connect(settings.task_database_path)) as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM processed_items").fetchone()[0]
                == 4
            )
