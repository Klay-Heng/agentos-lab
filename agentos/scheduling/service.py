"""Schedule business service shared by HTTP routes and the timer callback.

The service never executes a graph. It reads the immutable template, validates
the requested slot, and delegates to the same TriggerService used by manual
submissions, so a slot has one identity regardless of transport.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID, uuid4

from agentos.contracts import (
    ScheduleConflictError,
    ScheduleNotFoundError,
    ScheduleRepository,
    ScheduleSlotError,
    TaskStorageError,
    TriggerNotFoundError,
    TriggerService,
)
from agentos.models import (
    CreateScheduleRequest,
    FireScheduleRequest,
    Schedule,
    SetScheduleEnabledRequest,
    TaskType,
    TriggerEvent,
    TriggerResponse,
)
from agentos.scheduling.slots import next_slot_at_or_after
from agentos.triggers.identity import trigger_digest, trigger_id_for

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ScheduleChangeSink(Protocol):
    """In-memory scheduler reaction; it owns no business state."""

    def sync(self, schedule: Schedule) -> None: ...


class ScheduleService:
    def __init__(
        self,
        repository: ScheduleRepository,
        trigger_service: TriggerService,
        *,
        clock: Callable[[], datetime] = _utcnow,
        validate_task_type: Callable[[TaskType], None] | None = None,
    ) -> None:
        self._repository = repository
        self._triggers = trigger_service
        self._clock = clock
        self._validate_task_type = validate_task_type
        self._sink: ScheduleChangeSink | None = None

    def bind_scheduler(self, sink: ScheduleChangeSink) -> None:
        """Attach the optional timer engine; disabling it keeps manual fire."""
        self._sink = sink

    def create(self, request: CreateScheduleRequest) -> Schedule:
        if self._validate_task_type is not None:
            self._validate_task_type(request.task_request.task_type)
        now = self._clock()
        schedule = Schedule(
            **request.model_dump(),
            schedule_id=uuid4(),
            revision=0,
            last_accepted_for=None,
            next_fire_at=(
                next_slot_at_or_after(request.start_at, request.interval_seconds, now)
                if request.enabled
                else None
            ),
            created_at=now,
            updated_at=now,
        )
        saved = self._repository.create(schedule)
        logger.info(
            "Schedule created schedule=%s interval=%s enabled=%s",
            saved.schedule_id,
            saved.interval_seconds,
            saved.enabled,
        )
        self._notify(saved)
        return saved

    def list(self, *, limit: int = 50) -> list[Schedule]:
        return self._repository.list(limit=limit)

    def get(self, schedule_id: UUID) -> Schedule:
        schedule = self._repository.get(schedule_id)
        if schedule is None:
            raise ScheduleNotFoundError(f"Schedule {schedule_id} was not found")
        return schedule

    def set_enabled(
        self, schedule_id: UUID, request: SetScheduleEnabledRequest
    ) -> Schedule:
        schedule = self.get(schedule_id)
        updated = self._repository.set_enabled(
            schedule_id,
            expected_revision=schedule.revision,
            enabled=request.enabled,
            updated_at=max(self._clock(), schedule.updated_at),
        )
        logger.info(
            "Schedule enabled schedule=%s enabled=%s revision=%s",
            updated.schedule_id,
            updated.enabled,
            updated.revision,
        )
        self._notify(updated)
        return updated

    def fire(
        self,
        schedule_id: UUID,
        request: FireScheduleRequest,
        *,
        source: Literal["timer", "manual"] = "manual",
    ) -> TriggerResponse:
        if source not in ("manual", "timer"):
            raise ValueError("Schedule source must be timer or manual")
        schedule = self.get(schedule_id)
        if not schedule.enabled:
            raise ScheduleConflictError(f"Schedule {schedule_id} is disabled")
        slot = request.scheduled_for
        if not schedule.is_slot(slot):
            raise ScheduleSlotError(
                f"{slot.isoformat()} is not an anchored slot for {schedule_id}"
            )
        now = self._clock()
        if slot > now:
            raise ScheduleSlotError(
                f"{slot.isoformat()} is in the future for {schedule_id}"
            )
        event = TriggerEvent(
            schedule_id=schedule_id,
            scheduled_for=slot,
            source=source,
            task_request=schedule.task_request,
        )
        if source == "timer":
            self._repository.reserve_timer_slot(schedule_id, slot)
        response = self._triggers.submit(event)
        self._record_progress(schedule_id, slot, now)
        if source == "timer":
            self._repository.clear_timer_slot(schedule_id, slot)
        logger.info(
            "Schedule fired schedule=%s trigger=%s task=%s source=%s duplicate=%s",
            schedule_id,
            response.trigger_id,
            response.task.task_id,
            source,
            response.duplicate,
        )
        return response

    def reconcile_timer(self, schedule_id: UUID) -> None:
        """Query the durable attempt before advancing to another timer slot.

        Never submit a missing historical event or execute its CREATED Task.
        A failed query/progress write keeps the attempt for the next callback,
        including after application restart.
        """
        slot = self._repository.get_pending_timer_slot(schedule_id)
        if slot is None:
            return
        schedule = self.get(schedule_id)
        if not schedule.is_slot(slot):
            raise TaskStorageError("Stored timer slot is not anchored")
        trigger_id = trigger_id_for(schedule_id, slot)
        try:
            record = self._triggers.get_trigger(trigger_id)
        except TriggerNotFoundError:
            logger.warning(
                "Timer attempt not accepted; skipped schedule=%s trigger=%s slot=%s",
                schedule_id,
                trigger_id,
                slot.isoformat(),
            )
        else:
            event = TriggerEvent(
                schedule_id=schedule_id,
                scheduled_for=slot,
                source="timer",
                task_request=schedule.task_request,
            )
            if record.request_digest != trigger_digest(event):
                raise TaskStorageError("Pending timer trigger binding is inconsistent")
            self._record_progress(schedule_id, slot, self._clock())
            logger.info(
                "Timer attempt confirmed schedule=%s trigger=%s task=%s slot=%s",
                schedule_id,
                trigger_id,
                record.task_id,
                slot.isoformat(),
            )
        self._repository.clear_timer_slot(schedule_id, slot)

    def _record_progress(
        self, schedule_id: UUID, slot: datetime, now: datetime
    ) -> Schedule:
        """Persist the accepted slot; retry revision races on the same identity."""
        for _ in range(5):
            current = self._repository.get(schedule_id)
            if current is None:
                raise ScheduleNotFoundError(f"Schedule {schedule_id} was not found")
            last = current.last_accepted_for
            if last is not None and slot <= last:
                return current
            try:
                return self._repository.update_progress(
                    schedule_id,
                    expected_revision=current.revision,
                    last_accepted_for=slot,
                    next_fire_at=(
                        slot + timedelta(seconds=current.interval_seconds)
                        if current.enabled
                        else None
                    ),
                    updated_at=max(now, current.updated_at),
                )
            except ScheduleConflictError:
                continue
        raise TaskStorageError(
            f"Could not record accepted slot for schedule {schedule_id}"
        )

    def _notify(self, schedule: Schedule) -> None:
        if self._sink is not None:
            self._sink.sync(schedule)
