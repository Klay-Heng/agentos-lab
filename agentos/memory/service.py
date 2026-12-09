"""Offline processing with durable, cross-task business deduplication."""

import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from uuid import UUID

from agentos.audit.events import make_audit_event
from agentos.contracts import (
    AuditRepository,
    ItemProcessingFailedError,
    MemoryRepository,
    TaskNotFoundError,
    TaskRepository,
    TaskStorageError,
)
from agentos.memory.identity import normalize_paper
from agentos.models import (
    AuditDetails,
    AuditEvent,
    AuditEventType,
    ItemProcessingError,
    MemoryItemOutcome,
    MemoryScope,
    PaperInput,
    ProcessedItem,
    ProcessingStatus,
    TaskResult,
)

logger = logging.getLogger(__name__)
_PAPERS_SCOPE = "papers"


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
        tasks: TaskRepository | None = None,
        audit: AuditRepository | None = None,
    ) -> None:
        if audit is not None and tasks is None:
            raise ValueError("Audit events require the task repository")
        self._repository = repository
        self._processor = processor if processor is not None else MockPaperProcessor()
        self._tasks = tasks
        self._audit = audit

    def process(self, item: PaperInput, *, task_id: UUID) -> MemoryItemOutcome:
        identity = normalize_paper(item)
        digest = _item_digest(identity.item_key)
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
            return self._process(item, candidate, digest)
        except TaskStorageError:
            _log_observation(
                "STORAGE_UNCERTAIN",
                task_id,
                candidate.item_key,
                level=logging.WARNING,
            )
            raise

    def _process(
        self, item: PaperInput, candidate: ProcessedItem, digest: str
    ) -> MemoryItemOutcome:
        task_id = candidate.task_id
        claim = self._repository.claim(
            candidate,
            event=self._transactional_event(
                task_id, digest, AuditEventType.ITEM_CLAIMED, "claimed", task_id
            ),
        )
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
            self._observe(
                task_id,
                digest,
                AuditEventType.DUPLICATE_ITEM_SKIPPED
                if status == "DUPLICATE"
                else AuditEventType.ITEM_BUSY,
                status.lower(),
                record.task_id,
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
                _PAPERS_SCOPE,
                record.item_key,
                task_id=task_id,
                status=ProcessingStatus.FAILED,
                updated_at=max(datetime.now(UTC), record.updated_at),
                error=error,
                event=self._transactional_event(
                    task_id, digest, AuditEventType.ITEM_FAILED, "failed", task_id
                ),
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
            _PAPERS_SCOPE,
            record.item_key,
            task_id=task_id,
            status=ProcessingStatus.PROCESSED,
            updated_at=max(datetime.now(UTC), record.updated_at),
            result=result,
            event=self._transactional_event(
                task_id, digest, AuditEventType.ITEM_PROCESSED, "processed", task_id
            ),
        )
        _log_observation("PROCESSED", task_id, saved.item_key, saved.task_id)
        return MemoryItemOutcome(
            item_key=saved.item_key,
            status="PROCESSED",
            task_id=saved.task_id,
            result=saved.result,
        )

    def _observe(
        self,
        task_id: UUID,
        digest: str,
        event_type: AuditEventType,
        step: str,
        owner_task_id: UUID,
    ) -> None:
        if self._audit is None:
            return
        self._audit.append(
            self._event(
                task_id,
                digest,
                event_type,
                f"{step}:{owner_task_id}",
                owner_task_id,
            )
        )

    def _transactional_event(
        self,
        task_id: UUID,
        digest: str,
        event_type: AuditEventType,
        step: str,
        owner_task_id: UUID,
    ) -> AuditEvent | None:
        if self._audit is None:
            return None
        return self._event(task_id, digest, event_type, step, owner_task_id)

    def _event(
        self,
        task_id: UUID,
        digest: str,
        event_type: AuditEventType,
        step: str,
        owner_task_id: UUID,
    ) -> AuditEvent:
        assert self._tasks is not None
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return make_audit_event(
            event_key=f"item:{task_id}:{_PAPERS_SCOPE}:{digest}:{step}",
            event_type=event_type,
            task_id=task_id,
            thread_id=task.thread_id,
            actor="memory",
            event_time=datetime.now(UTC),
            details=AuditDetails(
                scope=_PAPERS_SCOPE,
                item_sha256=digest,
                owner_task_id=owner_task_id,
            ),
        )

    def list_items(
        self,
        *,
        scope: MemoryScope = "papers",
        item_key: str | None = None,
        status: ProcessingStatus | None = None,
        limit: int = 50,
    ) -> list[ProcessedItem]:
        return self._repository.list(
            scope=scope, item_key=item_key, status=status, limit=limit
        )


def _item_digest(item_key: str) -> str:
    return hashlib.sha256(item_key.encode("utf-8")).hexdigest()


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
