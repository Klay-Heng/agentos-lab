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
        claim = self._repository.claim(
            ProcessedItem(
                item_key=identity.item_key,
                identity_kind=identity.kind,
                normalized_identity=identity.normalized_identity,
                task_id=task_id,
                status=ProcessingStatus.PROCESSING,
                created_at=now,
                updated_at=now,
            )
        )
        record = claim.record
        if not claim.acquired:
            if record.status is ProcessingStatus.FAILED:
                raise ItemProcessingFailedError(record.error.message)
            return MemoryItemOutcome(
                item_key=record.item_key,
                task_id=record.task_id,
                status="DUPLICATE"
                if record.status is ProcessingStatus.PROCESSED
                else "BUSY",
                result=record.result,
            )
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
            raise ItemProcessingFailedError(error.message) from exc
        saved = self._repository.finish(
            "papers",
            record.item_key,
            task_id=task_id,
            status=ProcessingStatus.PROCESSED,
            updated_at=max(datetime.now(UTC), record.updated_at),
            result=result,
        )
        logger.info(
            "Paper processed task=%s item_sha256=%s",
            task_id,
            hashlib.sha256(saved.item_key.encode("utf-8")).hexdigest(),
        )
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
