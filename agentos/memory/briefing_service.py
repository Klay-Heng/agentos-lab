"""Briefing memory and preparation services.

The pure selection and template helpers stay in ``agentos.memory.briefing``.
These classes own durable facts, audit events and the frozen preparation result.
"""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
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
from agentos.memory.briefing import build_mail, select_papers, summarize_paper
from agentos.memory.identity import normalize_paper
from agentos.memory.paper_samples import load_briefing_dataset
from agentos.models import (
    AuditDetails,
    AuditEvent,
    AuditEventType,
    BriefingMemoryOutcome,
    BriefingStats,
    ItemProcessingError,
    PaperBriefingInput,
    PaperInput,
    PaperSummary,
    PreparedBriefing,
    ProcessedItem,
    ProcessingStatus,
)

BRIEFING_SCOPE = "paper_briefing:v1"
_SCOPE_SLUG = "paper_briefing_v1"


class BriefingMemoryService:
    """Process papers in the versioned briefing scope with typed summaries."""

    def __init__(
        self,
        repository: MemoryRepository,
        *,
        tasks: TaskRepository | None = None,
        processor: Callable[[PaperInput], PaperSummary] | None = None,
        audit: AuditRepository | None = None,
    ) -> None:
        if audit is not None and tasks is None:
            raise ValueError("Audit events require the task repository")
        self._repository = repository
        self._tasks = tasks
        self._processor = processor if processor is not None else summarize_paper
        self._audit = audit

    def process(self, item: PaperInput, *, task_id: UUID) -> BriefingMemoryOutcome:
        identity = normalize_paper(item)
        digest = _item_digest(identity.item_key)
        now = datetime.now(UTC)
        candidate = ProcessedItem(
            scope=BRIEFING_SCOPE,
            item_key=identity.item_key,
            identity_kind=identity.kind,
            normalized_identity=identity.normalized_identity,
            task_id=task_id,
            status=ProcessingStatus.PROCESSING,
            created_at=now,
            updated_at=now,
        )
        claim = self._repository.claim(
            candidate,
            event=self._transactional_event(
                task_id,
                digest,
                AuditEventType.ITEM_CLAIMED,
                "claimed",
                owner_task_id=task_id,
            ),
        )
        record = claim.record
        if not claim.acquired:
            return self._observe_existing(record, task_id=task_id, digest=digest)
        return self._process_claim(item, record, digest=digest)

    def _process_claim(
        self, item: PaperInput, record: ProcessedItem, *, digest: str
    ) -> BriefingMemoryOutcome:
        task_id = record.task_id
        try:
            result = PaperSummary.model_validate(self._processor(item))
        except TaskStorageError:
            raise
        except Exception as exc:
            error = ItemProcessingError(
                code="ITEM_PROCESSING_FAILED", message="Paper processing failed."
            )
            self._repository.finish(
                BRIEFING_SCOPE,
                record.item_key,
                task_id=task_id,
                status=ProcessingStatus.FAILED,
                updated_at=max(datetime.now(UTC), record.updated_at),
                error=error,
                event=self._transactional_event(
                    task_id,
                    digest,
                    AuditEventType.ITEM_FAILED,
                    "failed",
                    owner_task_id=task_id,
                ),
            )
            raise ItemProcessingFailedError(error.message) from exc
        saved = self._repository.finish(
            BRIEFING_SCOPE,
            record.item_key,
            task_id=task_id,
            status=ProcessingStatus.PROCESSED,
            updated_at=max(datetime.now(UTC), record.updated_at),
            result=result,
            event=self._transactional_event(
                task_id,
                digest,
                AuditEventType.ITEM_PROCESSED,
                "processed",
                owner_task_id=task_id,
            ),
        )
        return BriefingMemoryOutcome(
            item_key=saved.item_key,
            status="PROCESSED",
            task_id=saved.task_id,
            result=saved.result,
        )

    def _observe_existing(
        self, record: ProcessedItem, *, task_id: UUID, digest: str
    ) -> BriefingMemoryOutcome:
        if record.status is ProcessingStatus.FAILED:
            raise ItemProcessingFailedError(record.error.message)
        if record.status is ProcessingStatus.PROCESSED:
            if record.task_id == task_id:
                return BriefingMemoryOutcome(
                    item_key=record.item_key,
                    status="PROCESSED",
                    task_id=task_id,
                    result=record.result,
                )
            self._observe(
                task_id,
                digest,
                AuditEventType.DUPLICATE_ITEM_SKIPPED,
                owner_task_id=record.task_id,
            )
            return BriefingMemoryOutcome(
                item_key=record.item_key,
                status="DUPLICATE",
                task_id=record.task_id,
                result=record.result,
            )
        self._observe(
            task_id, digest, AuditEventType.ITEM_BUSY, owner_task_id=record.task_id
        )
        return BriefingMemoryOutcome(
            item_key=record.item_key, status="BUSY", task_id=record.task_id
        )

    def _observe(
        self,
        task_id: UUID,
        digest: str,
        event_type: AuditEventType,
        *,
        owner_task_id: UUID,
    ) -> None:
        if self._audit is None:
            return
        step = (
            "duplicate"
            if event_type is AuditEventType.DUPLICATE_ITEM_SKIPPED
            else "busy"
        )
        event = self._build_event(
            task_id,
            digest,
            event_type,
            f"{step}:{owner_task_id}",
            owner_task_id=owner_task_id,
        )
        self._audit.append(event)

    def _transactional_event(
        self,
        task_id: UUID,
        digest: str,
        event_type: AuditEventType,
        step: str,
        *,
        owner_task_id: UUID,
    ) -> AuditEvent | None:
        if self._audit is None:
            return None
        return self._build_event(
            task_id, digest, event_type, step, owner_task_id=owner_task_id
        )

    def _build_event(
        self,
        task_id: UUID,
        digest: str,
        event_type: AuditEventType,
        step: str,
        *,
        owner_task_id: UUID,
    ) -> AuditEvent:
        assert self._tasks is not None
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return make_audit_event(
            event_key=f"item:{task_id}:{_SCOPE_SLUG}:{digest}:{step}",
            event_type=event_type,
            task_id=task_id,
            thread_id=task.thread_id,
            actor="memory",
            event_time=datetime.now(UTC),
            details=AuditDetails(
                scope=BRIEFING_SCOPE,
                item_sha256=digest,
                owner_task_id=owner_task_id,
            ),
        )

    def list_items(
        self,
        *,
        item_key: str | None = None,
        status: ProcessingStatus | None = None,
        limit: int = 50,
    ) -> list[ProcessedItem]:
        return self._repository.list(
            scope=BRIEFING_SCOPE, item_key=item_key, status=status, limit=limit
        )


def _item_digest(item_key: str) -> str:
    return hashlib.sha256(item_key.encode("utf-8")).hexdigest()


class BriefingService:
    """Prepare one frozen briefing from a fixed dataset; never sends or approves."""

    def __init__(
        self,
        memory: BriefingMemoryService,
        *,
        tasks: TaskRepository | None = None,
        audit: AuditRepository | None = None,
    ) -> None:
        if audit is not None and tasks is None:
            raise ValueError("Audit events require the task repository")
        self._memory = memory
        self._tasks = tasks
        self._audit = audit

    def prepare(
        self, input_data: PaperBriefingInput, *, task_id: UUID
    ) -> PreparedBriefing:
        items = load_briefing_dataset(input_data.dataset)
        selection = select_papers(
            items, input_data.keywords, max_papers=input_data.max_papers
        )
        summaries: list[PaperSummary] = []
        processed = 0
        duplicates = selection.duplicates
        busy = 0
        for paper in selection.selected:
            outcome = self._memory.process(paper, task_id=task_id)
            if outcome.status == "PROCESSED":
                if outcome.result is not None:
                    summaries.append(outcome.result)
                processed += 1
            elif outcome.status == "DUPLICATE":
                duplicates += 1
            else:
                busy += 1
        stats = BriefingStats(
            fetched=len(items),
            matched=processed + duplicates + busy,
            filtered=selection.filtered,
            processed=processed,
            duplicates=duplicates,
            busy=busy,
        )
        frozen = tuple(summaries)
        mail = build_mail(input_data.recipient, frozen, stats) if frozen else None
        prepared = PreparedBriefing(stats=stats, summaries=frozen, mail=mail)
        self._audit_preparation(task_id, prepared)
        return prepared

    def _audit_preparation(self, task_id: UUID, prepared: PreparedBriefing) -> None:
        if self._audit is None:
            return
        assert self._tasks is not None
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if prepared.summaries:
            event_type = AuditEventType.BRIEFING_PREPARED
            step = "prepared"
            details = AuditDetails(stats=prepared.stats)
        else:
            reason = _skip_reason(prepared.stats)
            event_type = AuditEventType.BRIEFING_SKIPPED
            step = f"skipped:{reason}"
            details = AuditDetails(stats=prepared.stats, reason_code=reason)
        self._audit.append(
            make_audit_event(
                event_key=f"briefing:{task_id}:{step}",
                event_type=event_type,
                task_id=task_id,
                thread_id=task.thread_id,
                actor="workflow",
                event_time=datetime.now(UTC),
                details=details,
            )
        )


def _skip_reason(stats: BriefingStats) -> str:
    if stats.matched == 0:
        return "NO_MATCHES"
    if stats.busy:
        return "BUSY"
    return "NO_NEW_ITEMS"
