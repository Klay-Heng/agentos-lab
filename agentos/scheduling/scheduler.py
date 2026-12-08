"""APScheduler 3.x lifecycle over persisted schedules.

The in-memory job store is intentionally disposable: persisted schedules are
the source of truth, so startup rebuilds jobs and skipped downtime slots are
not replayed. Timer callbacks use the same ScheduleService as HTTP.

Coalescing and ``max_instances=1`` bound one schedule to one execution: a
backlog is merged into the newest due slot instead of creating every missed
slot.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from threading import RLock
from uuid import UUID

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.background import BackgroundScheduler

from agentos.contracts import (
    ScheduleConflictError,
    ScheduleNotFoundError,
    ScheduleRepository,
    ScheduleSlotError,
    TaskStorageError,
)
from agentos.models import FireScheduleRequest, Schedule
from agentos.scheduling.service import ScheduleService
from agentos.scheduling.slots import latest_due_slot, next_slot_at_or_after

logger = logging.getLogger(__name__)

MAX_INSTANCES = 1
COALESCE = True


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ScheduleScheduler:
    def __init__(
        self,
        repository: ScheduleRepository,
        service: ScheduleService,
        *,
        clock: Callable[[], datetime] = _utcnow,
        misfire_grace_seconds: int = 60,
    ) -> None:
        if misfire_grace_seconds < 1:
            raise ValueError("misfire_grace_seconds must be positive")
        self._repository = repository
        self._service = service
        self._clock = clock
        self._misfire_grace_seconds = misfire_grace_seconds
        self._scheduler = BackgroundScheduler(timezone=UTC)
        self._pending: dict[UUID, Schedule] = {}
        self._lock = RLock()
        self._stopping = False

    @property
    def running(self) -> bool:
        return self._scheduler.running

    def job_ids(self) -> list[str]:
        with self._lock:
            ids = {
                ScheduleScheduler.job_id_for(schedule_id)
                for schedule_id in self._pending
            }
            ids.update(job.id for job in self._scheduler.get_jobs())
            return sorted(ids)

    @staticmethod
    def job_id_for(schedule_id: UUID) -> str:
        return f"schedule:{schedule_id}"

    def start(self) -> None:
        """Rebuild jobs from the durable schedules, then start the worker."""
        with self._lock:
            self._stopping = False
            self._pending.clear()
            for schedule in self._repository.list_enabled():
                self._remember(schedule)
            started = not self._scheduler.running
            if started:
                self._scheduler.start()
            for schedule in self._pending.values():
                self._apply(schedule)
            self._pending.clear()
        if started:
            logger.info("Scheduler started")

    def stop(self) -> None:
        """Stop accepting timer work and wait for an in-flight callback."""
        with self._lock:
            self._stopping = True
            self._pending.clear()
        # A draining callback may need sync() to reconcile a concurrent disable.
        # Do not hold our lock while waiting for that callback to finish.
        if self._scheduler.running:
            self._scheduler.shutdown(wait=True)
            logger.info("Scheduler stopped")

    def sync(self, schedule: Schedule) -> None:
        """Create, replace, or remove exactly one stable job for a schedule."""
        with self._lock:
            if self._stopping:
                return
            # Notifications may arrive out of commit order. Re-read under the
            # same lock that applies jobs rather than trusting their snapshots.
            current = self._repository.get(schedule.schedule_id)
            if current is None:
                self._pending.pop(schedule.schedule_id, None)
                self._remove(self.job_id_for(schedule.schedule_id))
                return
            if not self._scheduler.running:
                # APScheduler queues add_job calls until start, without applying
                # replace_existing, so buffer by schedule ID to stay stable.
                self._remember(current)
                return
            self._apply(current)

    def _refresh(self, schedule_id: UUID) -> None:
        """A callback must not remove a job from an obsolete disabled snapshot."""
        try:
            with self._lock:
                if self._stopping:
                    return
                current = self._repository.get(schedule_id)
                if current is None:
                    self._pending.pop(schedule_id, None)
                    self._remove(self.job_id_for(schedule_id))
                else:
                    self.sync(current)
        except TaskStorageError:
            logger.exception("Could not refresh timer job schedule=%s", schedule_id)

    def _remember(self, schedule: Schedule) -> None:
        if schedule.enabled:
            self._pending[schedule.schedule_id] = schedule
        else:
            self._pending.pop(schedule.schedule_id, None)

    def _apply(self, schedule: Schedule) -> None:
        job_id = self.job_id_for(schedule.schedule_id)
        if not schedule.enabled:
            self._remove(job_id)
            return
        start = next_slot_at_or_after(
            schedule.start_at,
            schedule.interval_seconds,
            self._clock(),
        )
        if schedule.next_fire_at is not None and start > schedule.next_fire_at:
            logger.info(
                "Timer skipped downtime slots schedule=%s recorded=%s next=%s",
                schedule.schedule_id,
                schedule.next_fire_at.isoformat(),
                start.isoformat(),
            )
        self._scheduler.add_job(
            self.run_due,
            "interval",
            seconds=schedule.interval_seconds,
            start_date=start,
            id=job_id,
            replace_existing=True,
            max_instances=MAX_INSTANCES,
            coalesce=COALESCE,
            misfire_grace_time=self._misfire_grace_seconds,
            args=[schedule.schedule_id],
        )
        logger.info(
            "Scheduled job schedule=%s next=%s interval=%s",
            schedule.schedule_id,
            start.isoformat(),
            schedule.interval_seconds,
        )

    def run_due(self, schedule_id: UUID) -> None:
        """Fire the newest due slot; failures are logged, never fatal.

        Coordinate a durable uncertain attempt before selecting a newer slot.
        Restart recovery queries old attempts but never replays missing events.
        """
        try:
            schedule = self._repository.get(schedule_id)
            if schedule is None:
                self._refresh(schedule_id)
                logger.warning("Timer schedule missing schedule=%s", schedule_id)
                return
            if not schedule.enabled:
                self._refresh(schedule_id)
                logger.info("Timer schedule disabled schedule=%s", schedule_id)
                return
            self._service.reconcile_timer(schedule_id)
            schedule = self._service.get(schedule_id)
            now = self._clock()
            slot = latest_due_slot(schedule.start_at, schedule.interval_seconds, now)
            if slot is None:
                return
            if (
                schedule.last_accepted_for is not None
                and slot <= schedule.last_accepted_for
            ):
                return
            if schedule.next_fire_at is not None and slot > schedule.next_fire_at:
                logger.info(
                    "Timer coalesced backlog schedule=%s recorded=%s due=%s",
                    schedule_id,
                    schedule.next_fire_at.isoformat(),
                    slot.isoformat(),
                )
            response = self._service.fire(
                schedule_id,
                FireScheduleRequest(scheduled_for=slot),
                source="timer",
            )
            logger.info(
                "Timer fired schedule=%s trigger=%s task=%s slot=%s duplicate=%s",
                schedule_id,
                response.trigger_id,
                response.task.task_id,
                slot.isoformat(),
                response.duplicate,
            )
        except ScheduleNotFoundError:
            self._refresh(schedule_id)
            logger.warning("Timer schedule not found schedule=%s", schedule_id)
        except ScheduleSlotError as exc:
            logger.warning("Timer rejected schedule=%s reason=%s", schedule_id, exc)
        except ScheduleConflictError as exc:
            self._refresh(schedule_id)
            logger.warning("Timer conflict schedule=%s reason=%s", schedule_id, exc)
        except TaskStorageError:
            logger.exception(
                "Timer storage uncertain schedule=%s; slot identity is preserved",
                schedule_id,
            )
        except Exception:
            logger.exception("Timer callback failed schedule=%s", schedule_id)

    def _remove(self, job_id: str) -> None:
        try:
            self._scheduler.remove_job(job_id)
        except JobLookupError:
            pass
