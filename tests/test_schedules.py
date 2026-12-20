"""Schedule persistence, manual/timer identity sharing and scheduler lifecycle."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.contracts import (
    ScheduleConflictError,
    ScheduleNotFoundError,
    ScheduleSlotError,
    TaskStorageError,
    WorkflowConfigurationError,
)
from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import (
    CreateScheduleRequest,
    CreateTaskRequest,
    FireScheduleRequest,
    SetScheduleEnabledRequest,
    TaskStatus,
    TriggerEvent,
)
from agentos.scheduling import (
    ScheduleScheduler,
    latest_due_slot,
    next_slot_at_or_after,
)
from agentos.storage import SQLiteScheduleRepository

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def schedule_request(**changes):
    data = dict(
        task_request={"task_type": "demo_echo", "input": {"text": "hello"}},
        interval_seconds=10,
        start_at=NOW,
        enabled=True,
    )
    data.update(changes)
    return CreateScheduleRequest.model_validate(data)


def manual(slot):
    return FireScheduleRequest(scheduled_for=slot)


def counts(db):
    with closing(sqlite3.connect(db)) as connection:
        return tuple(
            connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("tasks", "triggers", "schedules")
        )


@pytest.fixture
def env(tmp_path, monkeypatch):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )
    app = create_app(settings)
    with TestClient(app):
        runtime = app.state.runtime
        execution = Mock(wraps=runtime._adapter.execute)
        monkeypatch.setattr(runtime._adapter, "execute", execution)
        yield SimpleNamespace(
            app=app,
            runtime=runtime,
            service=app.state.schedule_service,
            trigger_service=app.state.trigger_service,
            repo=app.state.schedule_service._repository,
            trigger_repo=app.state.trigger_service._repository,
            db=settings.task_database_path,
            settings=settings,
            execution=execution,
        )
    assert not hasattr(app.state, "schedule_service")


def test_slots_are_anchored_with_integer_microseconds():
    assert latest_due_slot(NOW, 10, NOW - timedelta(microseconds=1)) is None
    assert latest_due_slot(NOW, 10, NOW) == NOW
    assert (
        latest_due_slot(NOW, 10, NOW + timedelta(seconds=9, microseconds=999999)) == NOW
    )
    assert latest_due_slot(NOW, 10, NOW + timedelta(seconds=10)) == NOW + timedelta(
        seconds=10
    )
    assert next_slot_at_or_after(NOW, 10, NOW) == NOW
    assert next_slot_at_or_after(NOW, 10, NOW + timedelta(microseconds=1)) == (
        NOW + timedelta(seconds=10)
    )
    local = NOW.astimezone(timezone(timedelta(hours=8)))
    assert next_slot_at_or_after(local, 10, local + timedelta(seconds=15)) == (
        NOW + timedelta(seconds=20)
    )


def test_create_persists_immutable_template_and_lifecycle_progress(env):
    created = env.service.create(schedule_request(enabled=False))
    assert created.enabled is False
    assert created.next_fire_at is None
    assert created.revision == 0
    assert env.service.get(created.schedule_id) == created
    assert env.service.list() == [created]

    enabled = env.service.set_enabled(
        created.schedule_id, SetScheduleEnabledRequest(enabled=True)
    )
    assert enabled.revision == 1 and enabled.enabled
    assert enabled.next_fire_at is not None and enabled.is_slot(enabled.next_fire_at)
    assert enabled.task_request == created.task_request
    assert enabled.start_at == created.start_at
    assert enabled.interval_seconds == created.interval_seconds

    again = env.service.set_enabled(
        created.schedule_id, SetScheduleEnabledRequest(enabled=True)
    )
    assert again.revision == 1

    disabled = env.service.set_enabled(
        created.schedule_id, SetScheduleEnabledRequest(enabled=False)
    )
    assert disabled.revision == 2 and disabled.next_fire_at is None
    assert disabled.task_request == created.task_request

    with pytest.raises(ScheduleConflictError):
        env.repo.set_enabled(
            created.schedule_id,
            expected_revision=0,
            enabled=True,
            updated_at=NOW,
        )
    with pytest.raises(ScheduleNotFoundError):
        env.service.get(uuid4())
    with pytest.raises(ValueError):
        env.service.list(limit=0)


def test_create_rejects_unregistered_task_type_before_any_write(env):
    # Keep testing preflight failure after P3-03 makes this graph available.
    env.runtime._adapter._graphs.pop("demo_memory")
    with pytest.raises(WorkflowConfigurationError):
        env.service.create(
            schedule_request(
                task_request={
                    "task_type": "demo_memory",
                    "input": {"items": [{"title": "paper"}]},
                }
            )
        )
    assert counts(env.db) == (0, 0, 0)
    env.execution.assert_not_called()


def test_manual_fire_is_idempotent_per_slot_and_records_progress(env):
    schedule = env.service.create(schedule_request())
    first = env.service.fire(schedule.schedule_id, manual(NOW))
    assert first.duplicate is False
    assert first.task.status == TaskStatus.SUCCEEDED
    record = env.trigger_service.get_trigger(first.trigger_id)
    assert record.source == "manual" and record.scheduled_for == NOW

    duplicate = env.service.fire(schedule.schedule_id, manual(NOW))
    assert duplicate.duplicate is True
    assert duplicate.task.task_id == first.task.task_id
    assert env.execution.call_count == 1 and counts(env.db) == (1, 1, 1)

    later = env.service.fire(schedule.schedule_id, manual(NOW + timedelta(seconds=10)))
    assert later.task.task_id != first.task.task_id
    progress = env.service.get(schedule.schedule_id)
    assert progress.last_accepted_for == NOW + timedelta(seconds=10)
    assert progress.next_fire_at == NOW + timedelta(seconds=20)
    assert progress.is_slot(progress.next_fire_at)
    assert counts(env.db) == (2, 2, 1)


def test_manual_fire_rejects_disabled_unaligned_and_future_slots(env):
    disabled = env.service.create(schedule_request(enabled=False))
    with pytest.raises(ScheduleConflictError):
        env.service.fire(disabled.schedule_id, manual(NOW))

    schedule = env.service.create(schedule_request(enabled=True))
    with pytest.raises(ScheduleSlotError):
        env.service.fire(schedule.schedule_id, manual(NOW + timedelta(seconds=1)))
    future = next_slot_at_or_after(
        schedule.start_at,
        schedule.interval_seconds,
        datetime.now(UTC) + timedelta(hours=1),
    )
    with pytest.raises(ScheduleSlotError):
        env.service.fire(schedule.schedule_id, manual(future))
    assert counts(env.db) == (0, 0, 2)
    env.execution.assert_not_called()


def test_acknowledgement_loss_keeps_slot_identity_and_does_not_duplicate(env):
    schedule = env.service.create(schedule_request())
    original = env.trigger_service.submit

    def commit_then_fail(event):
        original(event)
        raise TaskStorageError("lost acknowledgement")

    env.trigger_service.submit = commit_then_fail
    with pytest.raises(TaskStorageError):
        env.service.fire(schedule.schedule_id, manual(NOW))
    assert env.service.get(schedule.schedule_id).last_accepted_for is None

    env.trigger_service.submit = original
    retried = env.service.fire(schedule.schedule_id, manual(NOW))
    assert retried.duplicate is True
    assert env.service.get(schedule.schedule_id).last_accepted_for == NOW
    assert env.execution.call_count == 1 and counts(env.db) == (1, 1, 1)


def test_scheduler_fires_latest_due_slot_once_and_coalesces(env):
    schedule = env.service.create(schedule_request())
    fake_now = NOW + timedelta(seconds=55)
    scheduler = ScheduleScheduler(env.repo, env.service, clock=lambda: fake_now)

    scheduler.run_due(schedule.schedule_id)
    scheduler.run_due(schedule.schedule_id)

    records = env.trigger_service.list_triggers(schedule_id=schedule.schedule_id)
    assert len(records) == 1
    assert env.runtime.scheduler.wait_idle()
    assert records[0].scheduled_for == NOW + timedelta(seconds=50)
    assert records[0].source == "timer"
    assert env.execution.call_count == 1
    progress = env.service.get(schedule.schedule_id)
    assert progress.last_accepted_for == NOW + timedelta(seconds=50)
    assert progress.next_fire_at == NOW + timedelta(seconds=60)


def test_scheduler_buffers_one_job_before_start_and_skips_downtime(env):
    schedule = env.service.create(schedule_request())
    fake_now = NOW + timedelta(hours=1)
    scheduler = ScheduleScheduler(env.repo, env.service, clock=lambda: fake_now)

    scheduler.sync(schedule)
    scheduler.sync(schedule)
    job_id = ScheduleScheduler.job_id_for(schedule.schedule_id)
    assert scheduler.job_ids() == [job_id]

    scheduler.run_due(schedule.schedule_id)
    records = env.trigger_service.list_triggers(schedule_id=schedule.schedule_id)
    assert env.runtime.scheduler.wait_idle()
    assert [record.scheduled_for for record in records] == [fake_now]
    assert env.execution.call_count == 1

    current = env.service.get(schedule.schedule_id)
    disabled = env.repo.set_enabled(
        schedule.schedule_id,
        expected_revision=current.revision,
        enabled=False,
        updated_at=fake_now,
    )
    scheduler.sync(disabled)
    assert scheduler.job_ids() == []


def test_start_rebuilds_jobs_with_concurrency_and_misfire_options(env):
    schedule = env.service.create(schedule_request())
    fake_now = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
    scheduler = ScheduleScheduler(
        env.repo,
        env.service,
        clock=lambda: fake_now,
        misfire_grace_seconds=90,
    )
    scheduler.start()
    try:
        job_id = ScheduleScheduler.job_id_for(schedule.schedule_id)
        assert scheduler.job_ids() == [job_id]
        scheduler.sync(schedule)
        scheduler.sync(schedule)
        assert scheduler.job_ids() == [job_id]
        job = scheduler._scheduler.get_job(job_id)
        assert job.next_run_time == next_slot_at_or_after(
            schedule.start_at, schedule.interval_seconds, fake_now
        )
        assert job.max_instances == 1
        assert job.coalesce is True
        assert job.misfire_grace_time == 90
    finally:
        scheduler.stop()


def test_scheduler_survives_failure_without_advancing_progress(env):
    schedule = env.service.create(schedule_request())
    original = env.service.fire
    calls = {"count": 0}

    def flaky(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise TaskStorageError("uncertain")
        return original(*args, **kwargs)

    env.service.fire = flaky
    scheduler = ScheduleScheduler(
        env.repo, env.service, clock=lambda: NOW + timedelta(seconds=5)
    )
    scheduler.run_due(schedule.schedule_id)
    assert env.service.get(schedule.schedule_id).last_accepted_for is None

    scheduler.run_due(schedule.schedule_id)
    assert env.service.get(schedule.schedule_id).last_accepted_for == NOW
    assert env.runtime.scheduler.wait_idle()
    assert env.execution.call_count == 1


def test_enabling_and_disabling_reconfigures_the_bound_scheduler(env):
    schedule = env.service.create(schedule_request(enabled=False))
    scheduler = ScheduleScheduler(env.repo, env.service, clock=lambda: NOW)
    env.service.bind_scheduler(scheduler)

    assert scheduler.job_ids() == []
    env.service.set_enabled(
        schedule.schedule_id, SetScheduleEnabledRequest(enabled=True)
    )
    assert scheduler.job_ids() == [ScheduleScheduler.job_id_for(schedule.schedule_id)]
    env.service.set_enabled(
        schedule.schedule_id, SetScheduleEnabledRequest(enabled=True)
    )
    assert scheduler.job_ids() == [ScheduleScheduler.job_id_for(schedule.schedule_id)]
    env.service.set_enabled(
        schedule.schedule_id, SetScheduleEnabledRequest(enabled=False)
    )
    assert scheduler.job_ids() == []


def test_progress_cannot_move_backwards_and_storage_is_validated(env):
    schedule = env.service.create(schedule_request())
    env.service.fire(schedule.schedule_id, manual(NOW + timedelta(seconds=10)))
    current = env.service.get(schedule.schedule_id)
    with pytest.raises(ScheduleConflictError):
        env.repo.update_progress(
            schedule.schedule_id,
            expected_revision=current.revision,
            last_accepted_for=NOW,
            next_fire_at=NOW + timedelta(seconds=10),
            updated_at=NOW,
        )
    with pytest.raises(ScheduleNotFoundError):
        env.repo.update_progress(
            uuid4(),
            expected_revision=0,
            last_accepted_for=NOW,
            next_fire_at=NOW + timedelta(seconds=10),
            updated_at=NOW,
        )
    with closing(sqlite3.connect(env.db)) as connection:
        connection.execute("UPDATE schedules SET task_request = ?", ("{}",))
        connection.commit()
    with pytest.raises(TaskStorageError):
        env.repo.get(schedule.schedule_id)


def test_duplicate_schedule_id_is_a_storage_error(env):
    schedule = env.service.create(schedule_request(enabled=False))
    with pytest.raises(TaskStorageError):
        env.repo.create(schedule)


def test_progress_save_failure_retries_the_same_slot_without_new_task(env):
    schedule = env.service.create(schedule_request())
    original = env.repo.update_progress
    calls = {"count": 0}

    def fail_once(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise TaskStorageError("progress unavailable")
        return original(*args, **kwargs)

    env.repo.update_progress = fail_once
    with pytest.raises(TaskStorageError):
        env.service.fire(schedule.schedule_id, manual(NOW))
    assert env.service.get(schedule.schedule_id).last_accepted_for is None

    env.repo.update_progress = original
    retried = env.service.fire(schedule.schedule_id, manual(NOW))
    assert retried.duplicate is True
    assert env.service.get(schedule.schedule_id).last_accepted_for == NOW
    assert env.execution.call_count == 1 and counts(env.db) == (1, 1, 1)


def test_timer_does_not_resume_or_repeat_waiting_approval(env):
    schedule = env.service.create(
        schedule_request(
            task_request={
                "task_type": "demo_tool",
                "input": {"tool_name": "mock_notify", "text": "hello"},
            }
        )
    )
    scheduler = ScheduleScheduler(
        env.repo, env.service, clock=lambda: NOW + timedelta(seconds=5)
    )
    scheduler.run_due(schedule.schedule_id)
    records = env.trigger_service.list_triggers(schedule_id=schedule.schedule_id)
    assert len(records) == 1 and records[0].source == "timer"
    assert env.runtime.scheduler.wait_idle()
    waiting = env.runtime.get_task(records[0].task_id)
    assert waiting.status == TaskStatus.WAITING_APPROVAL

    scheduler.run_due(schedule.schedule_id)
    assert len(env.trigger_service.list_triggers(schedule_id=schedule.schedule_id)) == 1
    assert env.runtime.get_task(waiting.task_id) == waiting
    assert env.app.state.tool_executor.calls == ()


def test_scheduler_start_failure_releases_the_checkpointer(tmp_path, monkeypatch):
    connections = []
    original = SqliteSaver.from_conn_string

    @contextmanager
    def track(connection_string):
        with original(connection_string) as saver:
            connections.append(saver.conn)
            yield saver

    failure = RuntimeError("scheduler failed")

    def fail(self):
        raise failure

    monkeypatch.setattr(SqliteSaver, "from_conn_string", track)
    monkeypatch.setattr(ScheduleScheduler, "start", fail)
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=True,
        _env_file=None,
    )
    app = create_app(settings)
    with pytest.raises(
        TaskStorageError, match="Could not initialize runtime"
    ) as caught:
        with TestClient(app):
            pytest.fail("startup should fail")
    assert caught.value.__cause__ is failure
    assert not hasattr(app.state, "runtime")
    assert not hasattr(app.state, "schedule_service")
    assert not hasattr(app.state, "scheduler")
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_real_timer_creates_one_task_and_stops_cleanly(tmp_path, monkeypatch):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=True,
        _env_file=None,
    )
    app = create_app(settings)
    with TestClient(app):
        scheduler = app.state.scheduler
        assert scheduler.running
        service = app.state.schedule_service
        completed = Event()
        run_created = app.state.runtime.run_created

        def track_completion(task_id):
            task = run_created(task_id)
            completed.set()
            return task

        monkeypatch.setattr(app.state.runtime, "run_created", track_completion)
        schedule = service.create(
            schedule_request(
                task_request=CreateTaskRequest(
                    task_type="demo_echo", input={"text": "timer"}
                ).model_dump(),
                interval_seconds=1,
                start_at=datetime.now(UTC),
            )
        )
        assert completed.wait(60), (
            "the real scheduler did not complete within the timeout"
        )
        assert app.state.runtime.scheduler.wait_idle()
        records = app.state.trigger_service.list_triggers(
            schedule_id=schedule.schedule_id
        )
        assert records
        assert records[0].source == "timer"
        assert (
            app.state.runtime.get_task(records[0].task_id).status
            == TaskStatus.SUCCEEDED
        )
    assert not scheduler.running
    assert scheduler.job_ids() == []
    assert not hasattr(app.state, "schedule_service")
    assert not hasattr(app.state, "scheduler")


@pytest.mark.parametrize(
    "point", ["before_accept", "after_accept", "after_execution", "progress", "clear"]
)
def test_timer_coordinates_original_slot_before_advancing(env, monkeypatch, point):
    schedule = env.service.create(schedule_request())
    clock = [NOW + timedelta(seconds=5)]
    scheduler = ScheduleScheduler(env.repo, env.service, clock=lambda: clock[0])
    submit = env.trigger_service.submit

    def fail(*args, **kwargs):
        raise TaskStorageError("injected uncertainty")

    def execute_then_fail(event):
        submit(event)
        fail()

    with monkeypatch.context() as fault:
        if point == "before_accept":
            fault.setattr(env.trigger_service, "submit", fail)
        elif point == "after_accept":
            fault.setattr(env.runtime, "run_created", fail)
        elif point == "after_execution":
            fault.setattr(env.trigger_service, "submit", execute_then_fail)
        else:
            method = "update_progress" if point == "progress" else "clear_timer_slot"
            fault.setattr(env.repo, method, fail)
        scheduler.run_due(schedule.schedule_id)
    assert env.repo.get_pending_timer_slot(schedule.schedule_id) == NOW
    original = env.trigger_service.list_triggers(schedule_id=schedule.schedule_id)
    assert len(original) == (0 if point == "before_accept" else 1)

    # The next callback must query the original identity before submitting a new one.
    observed = []
    get_trigger = env.trigger_service.get_trigger

    def query(trigger_id):
        observed.append("query")
        return get_trigger(trigger_id)

    def new_submit(event):
        observed.append("submit")
        return submit(event)

    monkeypatch.setattr(env.trigger_service, "get_trigger", query)
    monkeypatch.setattr(env.trigger_service, "submit", new_submit)
    clock[0] += timedelta(seconds=10)
    scheduler.run_due(schedule.schedule_id)
    assert env.runtime.scheduler.wait_idle()
    assert observed == ["query", "submit"]
    records = env.trigger_service.list_triggers(schedule_id=schedule.schedule_id)
    assert [r.scheduled_for for r in records] == (
        [NOW + timedelta(seconds=10)]
        if point == "before_accept"
        else [NOW, NOW + timedelta(seconds=10)]
    )
    if original:
        assert records[0] == original[0]
        original_task = env.runtime.get_task(original[0].task_id)
        assert original_task.status == (
            TaskStatus.CREATED if point == "after_accept" else TaskStatus.SUCCEEDED
        )
    assert env.execution.call_count == (
        1 if point in ("before_accept", "after_accept") else 2
    )
    assert env.repo.get_pending_timer_slot(schedule.schedule_id) is None


@pytest.mark.parametrize("failure", ["query", "progress"])
def test_failed_coordination_blocks_new_timer_slots(env, monkeypatch, failure):
    schedule = env.service.create(schedule_request())
    env.repo.reserve_timer_slot(schedule.schedule_id, NOW)
    env.trigger_service.submit(
        # Simulate a committed trigger whose schedule progress was not acknowledged.
        TriggerEvent(
            schedule_id=schedule.schedule_id,
            scheduled_for=NOW,
            source="timer",
            task_request=schedule.task_request,
        )
    )
    scheduler = ScheduleScheduler(
        env.repo, env.service, clock=lambda: NOW + timedelta(seconds=15)
    )

    def fail(*args, **kwargs):
        raise TaskStorageError("coordination unavailable")

    with monkeypatch.context() as fault:
        if failure == "query":
            fault.setattr(env.trigger_service, "get_trigger", fail)
        else:
            fault.setattr(env.repo, "update_progress", fail)
        scheduler.run_due(schedule.schedule_id)
    assert counts(env.db) == (1, 1, 1)
    assert env.repo.get_pending_timer_slot(schedule.schedule_id) == NOW
    assert env.runtime.scheduler.wait_idle()
    assert env.execution.call_count == 1
    scheduler.run_due(schedule.schedule_id)
    assert env.runtime.scheduler.wait_idle()
    assert counts(env.db) == (2, 2, 1)
    assert env.execution.call_count == 2


@pytest.mark.parametrize("accepted", [False, True])
def test_pending_attempt_survives_application_restart(tmp_path, monkeypatch, accepted):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        _env_file=None,
    )
    app = create_app(settings)
    with TestClient(app):
        service = app.state.schedule_service
        schedule = service.create(schedule_request())
        service._repository.reserve_timer_slot(schedule.schedule_id, NOW)
        if accepted:

            def fail(*args, **kwargs):
                raise TaskStorageError("process ended before execution")

            with monkeypatch.context() as fault:
                fault.setattr(app.state.runtime, "run_created", fail)
                with pytest.raises(TaskStorageError):
                    service.fire(schedule.schedule_id, manual(NOW), source="timer")
    rebuilt = create_app(settings)
    with TestClient(rebuilt):
        service = rebuilt.state.schedule_service
        execution = Mock(wraps=rebuilt.state.runtime._adapter.execute)
        monkeypatch.setattr(rebuilt.state.runtime._adapter, "execute", execution)
        scheduler = ScheduleScheduler(
            service._repository, service, clock=lambda: NOW + timedelta(seconds=15)
        )
        scheduler.run_due(schedule.schedule_id)
        records = rebuilt.state.trigger_service.list_triggers(
            schedule_id=schedule.schedule_id
        )
        assert len(records) == (2 if accepted else 1)
        if accepted:
            assert (
                rebuilt.state.runtime.get_task(records[0].task_id).status
                == TaskStatus.CREATED
            )
        assert records[-1].scheduled_for == NOW + timedelta(seconds=10)
        assert rebuilt.state.runtime.scheduler.wait_idle()
        assert execution.call_count == 1


def test_start_restores_every_enabled_plan_beyond_public_limit(env):
    for _ in range(101):
        env.service.create(schedule_request(enabled=False))
    enabled = [env.service.create(schedule_request()) for _ in range(102)]
    # The HTTP-facing list keeps its original bound.
    assert len(env.service.list(limit=100)) == 100
    scheduler = ScheduleScheduler(
        env.repo, env.service, clock=lambda: datetime.now(UTC) + timedelta(days=1)
    )
    scheduler.start()
    try:
        assert set(scheduler.job_ids()) == {
            scheduler.job_id_for(s.schedule_id) for s in enabled
        }
        assert counts(env.db) == (0, 0, 203)
    finally:
        scheduler.stop()


def test_reordered_disable_notification_cannot_remove_reenabled_job(env):
    schedule = env.service.create(schedule_request())
    scheduler = ScheduleScheduler(
        env.repo, env.service, clock=lambda: datetime.now(UTC) + timedelta(days=1)
    )
    entered, release = Event(), Event()

    class DelayedSink:
        def sync(self, snapshot):
            if not snapshot.enabled:
                entered.set()
                assert release.wait(5)
            scheduler.sync(snapshot)

    scheduler.start()
    env.service.bind_scheduler(DelayedSink())
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(
                env.service.set_enabled,
                schedule.schedule_id,
                SetScheduleEnabledRequest(enabled=False),
            )
            try:
                assert entered.wait(5)
                env.service.set_enabled(
                    schedule.schedule_id, SetScheduleEnabledRequest(enabled=True)
                )
            finally:
                release.set()
            pending.result(timeout=5)
        assert env.service.get(schedule.schedule_id).enabled
        assert scheduler.job_ids() == [scheduler.job_id_for(schedule.schedule_id)]
    finally:
        release.set()
        scheduler.stop()


def test_stale_enable_notification_cannot_restore_disabled_job(env):
    enabled = env.service.create(schedule_request())
    scheduler = ScheduleScheduler(env.repo, env.service)
    env.service.set_enabled(
        enabled.schedule_id, SetScheduleEnabledRequest(enabled=False)
    )
    scheduler.sync(enabled)
    assert scheduler.job_ids() == []


def test_callback_disabled_snapshot_cannot_remove_reenabled_job(env, monkeypatch):
    enabled = env.service.create(schedule_request())
    disabled = env.service.set_enabled(
        enabled.schedule_id, SetScheduleEnabledRequest(enabled=False)
    )
    current = env.service.set_enabled(
        enabled.schedule_id, SetScheduleEnabledRequest(enabled=True)
    )
    scheduler = ScheduleScheduler(env.repo, env.service)
    scheduler.sync(current)
    get = env.repo.get
    snapshots = iter([disabled])
    monkeypatch.setattr(env.repo, "get", lambda sid: next(snapshots, None) or get(sid))
    scheduler.run_due(enabled.schedule_id)
    assert scheduler.job_ids() == [scheduler.job_id_for(enabled.schedule_id)]


@pytest.mark.parametrize("after_commit", [False, True])
def test_timer_reservation_commit_failure_never_creates_task(
    env, monkeypatch, fail_sqlite_commit, after_commit
):
    schedule = env.service.create(schedule_request())
    original_open = env.repo._open
    fail_sqlite_commit(env.repo, env.db, after_commit=after_commit)
    with pytest.raises(TaskStorageError):
        env.service.fire(schedule.schedule_id, manual(NOW), source="timer")
    monkeypatch.setattr(env.repo, "_open", original_open)
    assert counts(env.db) == (0, 0, 1)
    assert env.repo.get_pending_timer_slot(schedule.schedule_id) == (
        NOW if after_commit else None
    )
    env.execution.assert_not_called()


def test_reservation_preserves_original_slot_and_conditional_clear(env):
    schedule = env.service.create(schedule_request())
    env.repo.reserve_timer_slot(schedule.schedule_id, NOW)
    with pytest.raises(ScheduleConflictError):
        env.repo.reserve_timer_slot(schedule.schedule_id, NOW + timedelta(seconds=10))
    env.repo.clear_timer_slot(schedule.schedule_id, NOW + timedelta(seconds=10))
    assert env.repo.get_pending_timer_slot(schedule.schedule_id) == NOW
    rebuilt = SQLiteScheduleRepository(env.db)
    rebuilt.initialize()
    assert rebuilt.get_pending_timer_slot(schedule.schedule_id) == NOW


@pytest.mark.parametrize("conflict", [False, True])
def test_shutdown_drains_real_callback_before_closing_checkpointer(
    tmp_path, monkeypatch, conflict
):
    settings = Settings(
        task_database_path=tmp_path / "business.sqlite3",
        checkpoint_database_path=tmp_path / "checkpoints.sqlite3",
        scheduler_enabled=True,
        _env_file=None,
    )
    connections = []
    from_conn_string = SqliteSaver.from_conn_string

    @contextmanager
    def track(connection_string):
        with from_conn_string(connection_string) as saver:
            connections.append(saver.conn)
            yield saver

    monkeypatch.setattr(SqliteSaver, "from_conn_string", track)
    app = create_app(settings)
    entered, release, closing, closed = Event(), Event(), Event(), Event()
    client = TestClient(app)
    client.__enter__()
    service = app.state.schedule_service
    scheduler = app.state.scheduler
    original = service.fire

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        if conflict:
            raise ScheduleConflictError("disabled concurrently")
        return original(*args, **kwargs)

    def close():
        closing.set()
        client.__exit__(None, None, None)
        closed.set()

    monkeypatch.setattr(service, "fire", blocked)
    try:
        service.create(
            schedule_request(
                interval_seconds=1,
                start_at=datetime.now(UTC) + timedelta(milliseconds=100),
            )
        )
        assert entered.wait(5), "real scheduler callback did not start"
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(close)
            try:
                assert closing.wait(5)
                assert not closed.wait(0.2), "shutdown did not wait for callback"
                assert connections[0].execute("SELECT 1").fetchone() == (1,)
            finally:
                release.set()
            future.result(timeout=10)
        assert not scheduler.running
        assert scheduler.job_ids() == []
        with pytest.raises(sqlite3.ProgrammingError):
            connections[0].execute("SELECT 1")
        assert counts(settings.task_database_path) == (
            (0, 0, 1) if conflict else (1, 1, 1)
        )
    finally:
        release.set()
        if not closed.is_set():
            client.__exit__(None, None, None)
