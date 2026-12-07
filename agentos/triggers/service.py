"""Accept once, then execute through Runtime; duplicate events only read."""

import logging
from datetime import UTC, datetime
from uuid import UUID

from agentos.contracts import (
    TaskNotFoundError,
    TaskStorageError,
    TriggerConflictError,
    TriggeredTaskRuntime,
    TriggerNotFoundError,
    TriggerRepository,
)
from agentos.models import TriggerEvent, TriggerRecord, TriggerResponse
from agentos.triggers.identity import trigger_digest, trigger_id_for

logger = logging.getLogger(__name__)


class TriggerSubmissionService:
    def __init__(
        self, repository: TriggerRepository, runtime: TriggeredTaskRuntime
    ) -> None:
        self._repository = repository
        self._runtime = runtime

    def submit(self, event: TriggerEvent) -> TriggerResponse:
        trigger_id = trigger_id_for(event.schedule_id, event.scheduled_for)
        try:
            existing = self._repository.get(trigger_id)
            if existing is not None:
                if existing.request_digest != trigger_digest(event):
                    raise TriggerConflictError(
                        "Trigger identity has a different request"
                    )
                return self._response(existing, duplicate=True)
            task = self._runtime.prepare_task(event.task_request)
            accepted = self._repository.accept(
                event, task, received_at=datetime.now(UTC)
            )
            record = accepted.record
            logger.info(
                "Trigger accepted schedule=%s trigger=%s task=%s duplicate=%s",
                record.schedule_id,
                record.trigger_id,
                record.task_id,
                not accepted.created,
            )
            if not accepted.created:
                return self._response(record, duplicate=True)
            result = self._runtime.run_created(record.task_id)
            return TriggerResponse(
                trigger_id=record.trigger_id, duplicate=False, task=result
            )
        except TaskStorageError:
            logger.exception(
                "Trigger storage uncertain schedule=%s trigger=%s",
                event.schedule_id,
                trigger_id,
            )
            raise
        except TriggerConflictError:
            logger.warning(
                "Trigger rejected schedule=%s trigger=%s reason=binding_conflict",
                event.schedule_id,
                trigger_id,
            )
            raise

    def _response(self, record: TriggerRecord, *, duplicate: bool) -> TriggerResponse:
        try:
            task = self._runtime.get_task(record.task_id)
        except TaskNotFoundError as exc:
            raise TaskStorageError("Trigger references a missing task") from exc
        if (
            task.task_type != record.task_request.task_type
            or task.input != record.task_request.input
        ):
            raise TaskStorageError("Trigger task binding is inconsistent")
        logger.info(
            "Trigger reused schedule=%s trigger=%s task=%s status=%s",
            record.schedule_id,
            record.trigger_id,
            task.task_id,
            task.status,
        )
        return TriggerResponse(
            trigger_id=record.trigger_id, duplicate=duplicate, task=task
        )

    def get_trigger(self, trigger_id: UUID) -> TriggerRecord:
        record = self._repository.get(trigger_id)
        if record is None:
            raise TriggerNotFoundError(f"Trigger {trigger_id} was not found")
        return record

    def list_triggers(
        self,
        *,
        schedule_id: UUID | None = None,
        task_id: UUID | None = None,
        limit: int = 50,
    ) -> list[TriggerRecord]:
        return self._repository.list(
            schedule_id=schedule_id, task_id=task_id, limit=limit
        )
