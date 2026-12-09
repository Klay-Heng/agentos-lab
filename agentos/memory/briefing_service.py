"""Briefing memory and preparation services.

The pure selection and template helpers stay in ``agentos.memory.briefing``.
These classes own durable facts, audit events and the frozen preparation result.
"""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from uuid import UUID

from agentos.audit.events import make_audit_event
from agentos.contracts import (
    AuditRepository,
    ItemProcessingFailedError,
    MemoryConflictError,
    MemoryRepository,
    TaskNotFoundError,
    TaskRepository,
    TaskStorageError,
)
from agentos.contracts import (
    BriefingMemoryService as BriefingMemoryPort,
)
from agentos.memory.briefing import (
    build_mail,
    prepared_briefing_digest,
    select_papers,
    summarize_paper,
)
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


class MockSummaryProcessor:
    """Deterministic offline summaries with independent thread-safe observations."""

    def __init__(self) -> None:
        self._calls: list[PaperInput] = []
        self._lock = Lock()

    @property
    def calls(self) -> tuple[PaperInput, ...]:
        with self._lock:
            return tuple(self._calls)

    def __call__(self, item: PaperInput) -> PaperSummary:
        with self._lock:
            self._calls.append(item)
        return summarize_paper(item)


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
        self._processor = processor if processor is not None else MockSummaryProcessor()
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
            raw = self._processor(item)
            result = PaperSummary.model_validate(
                raw.model_dump() if isinstance(raw, PaperSummary) else raw
            )
            if result.item_key != record.item_key:
                raise ValueError("Summary identity does not match the claimed paper")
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
        batch_duplicate: bool = False,
    ) -> None:
        if self._audit is None:
            return
        step = (
            "batch_duplicate"
            if batch_duplicate
            else (
                "duplicate"
                if event_type is AuditEventType.DUPLICATE_ITEM_SKIPPED
                else "busy"
            )
        )
        event = self._build_event(
            task_id,
            digest,
            event_type,
            f"{step}:{owner_task_id}",
            owner_task_id=owner_task_id,
            batch_duplicate=batch_duplicate,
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
        batch_duplicate: bool = False,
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
                reason_code="SAME_BATCH_DUPLICATE"
                if batch_duplicate
                else (
                    "ITEM_PROCESSING_FAILED"
                    if event_type is AuditEventType.ITEM_FAILED
                    else None
                ),
            ),
        )

    def observe_batch_duplicate(
        self, outcome: BriefingMemoryOutcome, *, task_id: UUID
    ) -> None:
        """Record an input mirror skip without calling the summary processor again."""
        if outcome.status != "DUPLICATE":
            self._observe(
                task_id,
                _item_digest(outcome.item_key),
                AuditEventType.DUPLICATE_ITEM_SKIPPED,
                owner_task_id=outcome.task_id,
                batch_duplicate=True,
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
        memory: BriefingMemoryPort,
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
        if self._tasks is not None:
            task = self._tasks.get(task_id)
            if task is None:
                raise TaskNotFoundError(task_id)
            if task.task_type != "paper_briefing" or task.input != input_data:
                raise MemoryConflictError(
                    "Briefing input does not match the saved task"
                )
        items = load_briefing_dataset(input_data.dataset)
        selection = select_papers(items, input_data.keywords, max_papers=len(items))
        summaries: list[PaperSummary] = []
        processed = 0
        duplicates = 0
        busy = 0
        filtered = selection.filtered
        for paper, occurrences in zip(
            selection.selected, selection.occurrences, strict=True
        ):
            # Bound new summaries, not the duplicate/busy records preceding them.
            if processed >= input_data.max_papers:
                filtered += occurrences
                continue
            outcome = self._memory.process(paper, task_id=task_id)
            duplicates += occurrences - 1
            if occurrences > 1:
                self._memory.observe_batch_duplicate(outcome, task_id=task_id)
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
            filtered=filtered,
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
            details = AuditDetails(
                stats=prepared.stats, prepared_digest=prepared_briefing_digest(prepared)
            )
        else:
            reason = _skip_reason(prepared.stats)
            event_type = AuditEventType.BRIEFING_SKIPPED
            step = f"skipped:{reason}"
            details = AuditDetails(
                stats=prepared.stats,
                reason_code=reason,
                prepared_digest=prepared_briefing_digest(prepared),
            )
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
