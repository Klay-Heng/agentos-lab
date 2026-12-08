"""Offline processing with durable, cross-task business deduplication."""

import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from uuid import UUID

from agentos.contracts import (
    ItemProcessingFailedError,
    MemoryRepository,
    TaskStorageError,
)
from agentos.memory.identity import normalize_paper
from agentos.models import (
    ItemProcessingError,
    MemoryItemOutcome,
    PaperInput,
    ProcessedItem,
    ProcessingStatus,
    TaskResult,
)

logger = logging.getLogger(__name__)


class MockPaperProcessor:
    def __init__(self) -> None:
        self._calls: list[PaperInput] = []
        self._lock = Lock()

    @property
    def calls(self) -> tuple[PaperInput, ...]:
        with self._lock:
            return tuple(self._calls)

    def __call__(self, item: PaperInput) -> TaskResult:
        with self._lock:
            self._calls.append(item)
        return TaskResult(text=item.title)


class PaperMemoryService:
    def __init__(
        self,
        repository: MemoryRepository,
        *,
        processor: Callable[[PaperInput], TaskResult] | None = None,
    ) -> None:
        self._repository = repository
        self._processor = processor if processor is not None else MockPaperProcessor()

    def process(self, item: PaperInput, *, task_id: UUID) -> MemoryItemOutcome:
        identity = normalize_paper(item)
        now = datetime.now(UTC)
        candidate = ProcessedItem(
            item_key=identity.item_key,
            identity_kind=identity.kind,
            normalized_identity=identity.normalized_identity,
            task_id=task_id,
            status=ProcessingStatus.PROCESSING,
            created_at=now,
            updated_at=now,
        )
        try:
            return self._process(item, candidate)
        except TaskStorageError:
            _log_observation(
                "STORAGE_UNCERTAIN",
                task_id,
                candidate.item_key,
                level=logging.WARNING,
            )
            raise

    def _process(self, item: PaperInput, candidate: ProcessedItem) -> MemoryItemOutcome:
        task_id = candidate.task_id
        claim = self._repository.claim(candidate)
        record = claim.record
        if not claim.acquired:
            if record.status is ProcessingStatus.FAILED:
                _log_observation(
                    "PREVIOUS_FAILURE",
                    task_id,
                    record.item_key,
                    record.task_id,
                    level=logging.WARNING,
                )
                raise ItemProcessingFailedError(record.error.message)
            status = (
                "DUPLICATE" if record.status is ProcessingStatus.PROCESSED else "BUSY"
            )
            _log_observation(status, task_id, record.item_key, record.task_id)
            return MemoryItemOutcome(
                item_key=record.item_key,
                task_id=record.task_id,
                status=status,
                result=record.result,
            )
        _log_observation("CLAIMED", task_id, record.item_key, record.task_id)
        try:
            result = TaskResult.model_validate(self._processor(item))
        except TaskStorageError:
            raise
        except Exception as exc:
            error = ItemProcessingError(
                code="ITEM_PROCESSING_FAILED", message="Paper processing failed."
            )
            self._repository.finish(
                "papers",
                record.item_key,
                task_id=task_id,
                status=ProcessingStatus.FAILED,
                updated_at=max(datetime.now(UTC), record.updated_at),
                error=error,
            )
            _log_observation(
                "FAILED",
                task_id,
                record.item_key,
                record.task_id,
                level=logging.WARNING,
            )
            raise ItemProcessingFailedError(error.message) from exc
        saved = self._repository.finish(
            "papers",
            record.item_key,
            task_id=task_id,
            status=ProcessingStatus.PROCESSED,
            updated_at=max(datetime.now(UTC), record.updated_at),
            result=result,
        )
        _log_observation("PROCESSED", task_id, saved.item_key, saved.task_id)
        return MemoryItemOutcome(
            item_key=saved.item_key,
            status="PROCESSED",
            task_id=saved.task_id,
            result=saved.result,
        )

    def list_items(
        self,
        *,
        item_key: str | None = None,
        status: ProcessingStatus | None = None,
        limit: int = 50,
    ) -> list[ProcessedItem]:
        return self._repository.list(item_key=item_key, status=status, limit=limit)


def _log_observation(
    event: str,
    task_id: UUID,
    item_key: str,
    owner_task_id: UUID | None = None,
    *,
    level: int = logging.INFO,
) -> None:
    # Keep observations correlatable without logging raw DOI/URL/title or errors.
    digest = hashlib.sha256(item_key.encode("utf-8")).hexdigest()
    logger.log(
        level,
        "Memory event=%s task=%s owner_task=%s item_sha256=%s",
        event,
        task_id,
        owner_task_id,
        digest,
        extra={
            "memory_event": event,
            "task_id": str(task_id),
            "owner_task_id": str(owner_task_id) if owner_task_id else None,
            "item_sha256": digest,
        },
    )
