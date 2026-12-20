"""Synchronous ports for implementations and test doubles.

These protocols contain no storage, workflow, or task execution implementation.
"""

from datetime import datetime
from sqlite3 import Connection
from typing import Literal, Protocol
from uuid import UUID

from agentos.models import (
    Approval,
    ApprovalDecisionRequest,
    ApprovalPreview,
    ApprovalStatus,
    AuditEvent,
    AuditEventPage,
    AuditEventType,
    BriefingMemoryOutcome,
    CreateScheduleRequest,
    CreateTaskRequest,
    DemoToolResult,
    FireScheduleRequest,
    GovernanceEvaluation,
    ItemProcessingError,
    MailExecutionResult,
    MemoryClaim,
    MemoryItemOutcome,
    MemoryScope,
    MockMailResult,
    PaperBriefingInput,
    PaperInput,
    PaperSummary,
    PreparedBriefing,
    ProcessedItem,
    ProcessingStatus,
    ResumeTaskRequest,
    Schedule,
    SetScheduleEnabledRequest,
    StoredAuditEvent,
    Task,
    TaskAuditContext,
    TaskError,
    TaskResponse,
    TaskResult,
    TaskStatus,
    TaskType,
    ToolCall,
    ToolOperation,
    ToolOperationError,
    ToolOperationStatus,
    TriggerAcceptance,
    TriggerEvent,
    TriggerRecord,
    TriggerResponse,
    WorkflowInput,
    WorkflowOutcome,
    WorkflowResult,
)


class TaskNotFoundError(LookupError):
    """Runtime or an update could not find a task; API maps this to 404."""

    def __init__(self, task_id: UUID) -> None:
        self.task_id = task_id
        super().__init__(f"Task {task_id} was not found")


class TaskStorageError(RuntimeError):
    """Business or checkpoint persistence failed; API maps this to safe 503."""


class TaskStateConflictError(TaskStorageError):
    """Task CAS failed; legacy create/get retain 503 for compatibility.

    Resume translates expected contention into TaskResumeConflictError (409).
    """


class ApprovalNotFoundError(LookupError):
    """Approval lookup failed; API maps this to safe 404."""

    def __init__(self, approval_id: UUID) -> None:
        self.approval_id = approval_id
        super().__init__(f"Approval {approval_id} was not found")


class ToolOperationNotFoundError(LookupError):
    """An internal operation lookup failed; never execute to repair it."""


class BusinessConflictError(RuntimeError):
    """Invalid business state or binding mismatch; phase 2 API returns safe 409."""


class AuditConflictError(BusinessConflictError):
    """An immutable event key was reused with a different binding or payload."""


class ApprovalPreviewUnavailableError(BusinessConflictError):
    """The original tool does not provide a mail preview; safe API 409."""


class ApprovalConflictError(BusinessConflictError):
    """Opposite decision or changed binding; do not overwrite saved approval."""


class ToolOperationConflictError(BusinessConflictError):
    """Changed binding, lost claim, or uncertain execution; never blindly replay."""


class TaskResumeConflictError(BusinessConflictError):
    """Task/approval/checkpoint is not in a matching resumable state."""


class WorkflowConfigurationError(ValueError):
    """Declared task type has no graph; reject before CREATED (safe API 503)."""


class TriggerConflictError(BusinessConflictError):
    """A stable trigger identity was rebound or its saved task is inconsistent."""


class ScheduleConflictError(BusinessConflictError):
    """Disabled schedule or lost schedule revision; phase 3 API maps to 409."""


class ScheduleSlotError(ValueError):
    """Future or unaligned schedule slot; phase 3 API maps to safe 422."""


class ScheduleNotFoundError(LookupError):
    """Missing schedule; phase 3 API maps to safe 404."""


class TriggerNotFoundError(LookupError):
    """Missing trigger; never manufacture a replacement task; API maps to 404."""


class MemoryConflictError(BusinessConflictError):
    """Identity/ownership mismatch; no stealing or resetting a processing claim."""


class ItemProcessingFailedError(RuntimeError):
    """Saved safe business failure; Runtime saves FAILED without automatic retry."""


class ToolExecutionError(RuntimeError):
    """Tool failed; C saves safe ToolOperationError then raises for Runtime FAILED.

    Reentering a persisted FAILED operation raises the recorded safe failure again,
    without another invocation. Failure to save the outcome is TaskStorageError,
    leaving the operation EXECUTING/uncertain; never retry to repair persistence.
    """


class TaskRepository(Protocol):
    def create(self, task: Task) -> Task:
        """Commit and return the snapshot; duplicate IDs raise TaskStorageError."""
        ...

    def get(self, task_id: UUID) -> Task | None:
        """Return a persisted snapshot or None; I/O errors raise TaskStorageError."""
        ...

    def update_state(
        self,
        task_id: UUID,
        *,
        expected_status: TaskStatus,
        status: TaskStatus,
        updated_at: datetime,
        result: WorkflowResult | None = None,
        error: TaskError | None = None,
        audit_context: TaskAuditContext | None = None,
    ) -> Task:
        """Commit a validated snapshot with an atomic expected-status check.

        Missing ID raises TaskNotFoundError; mismatch raises TaskStateConflictError.
        Runtime owns legal transition rules; Repository preserves IDs/input/created_at.
        """
        ...


class WorkflowAdapter(Protocol):
    def validate_task_type(self, task_type: TaskType) -> None:
        """No invocation/writes; missing graph -> WorkflowConfigurationError.

        Runtime calls before CREATED, outside the node-failure handler.
        """
        ...

    def execute(
        self,
        task_type: TaskType,
        input_data: WorkflowInput,
        thread_id: UUID,
        *,
        task_id: UUID,
    ) -> WorkflowOutcome:
        """Use original IDs; return typed completion/interruption, not graph data.

        Persist approval before interruption; no external side effect before it.
        I/O -> TaskStorageError; configuration/business conflicts propagate;
        ordinary node exceptions go to Runtime. Application owns shared resources.
        """
        ...


class TaskRuntime(Protocol):
    def create_and_run(
        self, request: CreateTaskRequest, *, wait: bool = True
    ) -> TaskResponse:
        """Preflight, then run; return saved terminal or WAITING_APPROVAL Task.

        Caller injects a Repository and Adapter into the concrete Runtime.
        """
        ...

    def get_task(self, task_id: UUID) -> TaskResponse:
        """Read without executing; raise TaskNotFoundError or TaskStorageError."""
        ...


class ApprovalRepository(Protocol):
    def create_or_get(self, approval: Approval) -> Approval:
        """Atomically insert PENDING or return existing matching immutable binding.

        Unique approval_id AND operation_id. Changed binding/ID for the same
        operation -> ApprovalConflictError. Validate persisted task/thread link.
        All repository I/O errors -> TaskStorageError.
        """
        ...

    def get(self, approval_id: UUID) -> Approval | None: ...

    def list(
        self, *, task_id: UUID | None = None, status: ApprovalStatus | None = None
    ) -> list[Approval]:
        """AND filters; ascending (created_at, approval_id) order."""
        ...

    def decide(
        self,
        approval_id: UUID,
        *,
        decision: ApprovalDecisionRequest,
        decided_at: datetime,
    ) -> Approval:
        """CAS PENDING -> APPROVED/REJECTED and commit; never execute a tool.

        Same decision returns original record, actor/time/reason included. Opposite
        -> ApprovalConflictError; missing -> ApprovalNotFoundError; I/O -> 503.
        """
        ...


class ToolOperationRepository(Protocol):
    def create_or_get(self, operation: ToolOperation) -> ToolOperation:
        """Insert PENDING or return matching binding; never reset execution state.

        Unique operation_id AND (task_id, call_key). Validate task/thread link;
        changed immutable fields -> ToolOperationConflictError. I/O -> TaskStorageError.
        """
        ...

    def get(self, operation_id: UUID) -> ToolOperation | None: ...

    def claim(self, operation_id: UUID, *, started_at: datetime) -> ToolOperation:
        """CAS PENDING -> EXECUTING, commit BEFORE side effects; one winner only.

        Other states -> ToolOperationConflictError;
        missing -> ToolOperationNotFoundError.
        C reuses SUCCEEDED before claiming; EXECUTING/FAILED never get a new claim.
        """
        ...

    def finish(
        self,
        operation_id: UUID,
        *,
        status: Literal[ToolOperationStatus.SUCCEEDED, ToolOperationStatus.FAILED],
        finished_at: datetime,
        result: TaskResult | MockMailResult | None = None,
        error: ToolOperationError | None = None,
    ) -> ToolOperation:
        """CAS EXECUTING -> terminal; commit validated snapshot, no replay.

        Failed result save leaves EXECUTING/uncertain. Missing/conflict follow claim
        errors; I/O -> TaskStorageError. Caller must never rerun the tool to repair it.
        """
        ...


class ApprovalService(Protocol):
    def list_approvals(
        self, *, task_id: UUID | None = None, status: ApprovalStatus | None = None
    ) -> list[Approval]: ...

    def get_approval(self, approval_id: UUID) -> Approval:
        """Read or raise ApprovalNotFoundError; never execute or resume."""
        ...

    def decide_approval(
        self, approval_id: UUID, request: ApprovalDecisionRequest
    ) -> Approval:
        """Save only; identical decisions are idempotent, opposite ones conflict."""
        ...


class ToolGovernance(Protocol):
    def evaluate(self, call: ToolCall) -> GovernanceEvaluation:
        """Server policy; CONFIRM persists/reuses approval before returning its ID.

        Validate stable IDs/digest and saved binding every time; no side effects.
        mock_echo/notify/blocked map to ALLOW/CONFIRM/DENY.
        """
        ...

    def execute(
        self, call: ToolCall, *, approval_id: UUID | None = None
    ) -> DemoToolResult | MailExecutionResult:
        """Recheck policy, saved binding/decision; claim then execute or reuse result.

        Pending approval conflicts; DENY or persisted rejection returns executed=False
        with reason and no claim. EXECUTING conflicts; FAILED raises ToolExecutionError
        using its saved safe error, without retrying. Missing operation is a conflict.
        Never trust a caller-provided status/boolean. I/O stays TaskStorageError.
        """
        ...


class ResumableWorkflowAdapter(WorkflowAdapter, Protocol):
    def validate_resume(self, task: Task, approval: Approval) -> None:
        """Check the waiting snapshot before Task CAS, without invoking the graph."""
        ...

    def resume(self, task: Task, approval: Approval) -> WorkflowOutcome:
        """P2-04: verify original thread's pending checkpoint and full binding.

        Runtime checks WAITING_APPROVAL, then claims RUNNING before this call.
        Recheck the checkpoint using the claimed Task. Use saved
        decision/original context, never start a new invocation. Missing/mismatched
        interrupt -> TaskResumeConflictError. Graph rechecks before execution.
        """
        ...


class ResumableTaskRuntime(TaskRuntime, Protocol):
    def resume_task(
        self, task_id: UUID, request: ResumeTaskRequest, *, wait: bool = True
    ) -> TaskResponse:
        """P2-04: load approval; check task/thread/operation/digest/checkpoint.

        Queue WAITING_APPROVAL -> READY via CAS; never accept new permissions.
        CAS contention -> TaskResumeConflictError (409); missing task/approval -> 404;
        pending/terminal/mismatch -> 409; I/O -> 503. Never auto-replay RUNNING or
        EXECUTING after restart. Application lifespan owns all shared resources.
        """
        ...


class TriggeredTaskRuntime(TaskRuntime, Protocol):
    def prepare_task(self, request: CreateTaskRequest) -> Task:
        """Validate graph registration and allocate a CREATED snapshot; no writes."""
        ...

    def run_created(self, task_id: UUID) -> TaskResponse:
        """Internal only: read saved Task, CAS CREATED -> RUNNING, then execute.

        Never create, resume, or retry a non-CREATED task. Lost CAS raises
        TaskStateConflictError. Trigger duplicates MUST NOT call this method.
        """
        ...


class TriggerRepository(Protocol):
    def accept(
        self, event: TriggerEvent, task: Task, *, received_at: datetime
    ) -> TriggerAcceptance:
        """Atomically insert trigger AND CREATED Task, or return existing binding.

        Unique trigger_id and (schedule_id, UTC slot). Changed request conflicts.
        Source/received_at are first-writer metadata, not identity. No graph calls
        within transaction. I/O/corrupt rows -> TaskStorageError.
        """
        ...

    def get(self, trigger_id: UUID) -> TriggerRecord | None: ...

    def list(
        self,
        *,
        schedule_id: UUID | None = None,
        task_id: UUID | None = None,
        limit: int = 50,
    ) -> list[TriggerRecord]:
        """AND filters, limit 1..100; ascending received_at/trigger_id order."""
        ...


class TriggerService(Protocol):
    def submit(self, event: TriggerEvent) -> TriggerResponse:
        """Trusted ScheduleService event; only new acceptance invokes run_created.

        Reentry reads original Task regardless of status. Do not execute after an
        uncertain commit/acknowledgement. No automatic repair or replay.
        """
        ...

    def get_trigger(self, trigger_id: UUID) -> TriggerRecord: ...

    def list_triggers(
        self,
        *,
        schedule_id: UUID | None = None,
        task_id: UUID | None = None,
        limit: int = 50,
    ) -> list[TriggerRecord]: ...


class ScheduleRepository(Protocol):
    def create(self, schedule: Schedule) -> Schedule: ...
    def get(self, schedule_id: UUID) -> Schedule | None: ...
    def list_enabled(self) -> list[Schedule]:
        """Internal startup recovery: all enabled plans, without API list limits."""
        ...

    def list(self, *, limit: int = 50) -> list[Schedule]: ...

    def get_pending_timer_slot(self, schedule_id: UUID) -> datetime | None: ...
    def reserve_timer_slot(self, schedule_id: UUID, slot: datetime) -> None:
        """Durably retain one attempted slot; never overwrite a different one."""
        ...

    def clear_timer_slot(self, schedule_id: UUID, slot: datetime) -> None:
        """Clear only the coordinated slot, preserving any different attempt."""
        ...

    def set_enabled(
        self,
        schedule_id: UUID,
        *,
        expected_revision: int,
        enabled: bool,
        updated_at: datetime,
    ) -> Schedule:
        """CAS revision + 1; preserve immutable template/anchor/interval/history."""
        ...

    def update_progress(
        self,
        schedule_id: UUID,
        *,
        expected_revision: int,
        last_accepted_for: datetime | None,
        next_fire_at: datetime | None,
        updated_at: datetime,
    ) -> Schedule:
        """CAS revision + 1; only mark accepted after durable trigger confirmation.

        Startup skipped slots must not be recorded as accepted triggers.
        """
        ...


class ScheduleService(Protocol):
    def create(self, request: CreateScheduleRequest) -> Schedule: ...
    def list(self, *, limit: int = 50) -> list[Schedule]: ...
    def get(self, schedule_id: UUID) -> Schedule: ...
    def set_enabled(
        self, schedule_id: UUID, request: SetScheduleEnabledRequest
    ) -> Schedule: ...
    def fire(
        self,
        schedule_id: UUID,
        request: FireScheduleRequest,
        *,
        source: Literal["timer", "manual"] = "manual",
    ) -> TriggerResponse:
        """Read immutable template; reject disabled(409)/unaligned or future(422).

        Build event server-side and use TriggerService, never execute a graph.
        Source defaults to manual for HTTP, not accepted from its request body.
        """
        ...


class MemoryRepository(Protocol):
    def claim(
        self, candidate: ProcessedItem, *, event: AuditEvent | None = None
    ) -> MemoryClaim:
        """Insert PROCESSING with UNIQUE(scope,item_key), return existing otherwise.

        First owner and identity immutable; another Task can observe but not steal.
        Identity-version/kind/normalized-value mismatch -> MemoryConflictError.
        An event is appended inside the same transaction when provided.
        """
        ...

    def get(self, scope: MemoryScope, item_key: str) -> ProcessedItem | None: ...
    def finish(
        self,
        scope: MemoryScope,
        item_key: str,
        *,
        task_id: UUID,
        status: Literal[ProcessingStatus.PROCESSED, ProcessingStatus.FAILED],
        updated_at: datetime,
        result: TaskResult | PaperSummary | None = None,
        error: ItemProcessingError | None = None,
        event: AuditEvent | None = None,
    ) -> ProcessedItem:
        """CAS PROCESSING + original owner; commit outcome before reporting completion.

        PROCESSED sets processed_at=updated_at; FAILED leaves processed_at empty.
        The stored result type must match the scope, and an event is appended in
        the same transaction when provided.

        Missing/mismatched state -> MemoryConflictError. I/O -> TaskStorageError;
        uncertain result save must not authorize processing again.
        """
        ...

    def list(
        self,
        *,
        scope: MemoryScope = "papers",
        item_key: str | None = None,
        status: ProcessingStatus | None = None,
        limit: int = 50,
    ) -> list[ProcessedItem]: ...


class MemoryService(Protocol):
    def process(self, item: PaperInput, *, task_id: UUID) -> MemoryItemOutcome:
        """P3-03: normalize, claim, process once, persist, or observe existing outcome.

        PROCESSING returns BUSY; prior FAILED raises ItemProcessingFailedError;
        PROCESSED returns DUPLICATE. TaskStorageError remains infrastructure error.
        """
        ...

    def list_items(
        self,
        *,
        scope: MemoryScope = "papers",
        item_key: str | None = None,
        status: ProcessingStatus | None = None,
        limit: int = 50,
    ) -> list[ProcessedItem]: ...


class BriefingMemoryService(Protocol):
    def process(self, item: PaperInput, *, task_id: UUID) -> BriefingMemoryOutcome:
        """Use paper_briefing:v1; duplicate observations reuse the saved summary."""
        ...

    def observe_batch_duplicate(
        self, outcome: BriefingMemoryOutcome, *, task_id: UUID
    ) -> None:
        """Audit an equivalent input skipped within the batch, without processing."""
        ...


class BriefingService(Protocol):
    def prepare(
        self, input_data: PaperBriefingInput, *, task_id: UUID
    ) -> PreparedBriefing:
        """Prepare deterministic frozen mail, without policy, sending or Task writes."""
        ...


class ApprovalPreviewService(Protocol):
    def get_preview(self, approval_id: UUID) -> ApprovalPreview:
        """Saved mail snapshot only; absent 404, legacy 409, corrupt/storage 503."""
        ...


class AuditRepository(Protocol):
    def append(self, event: AuditEvent) -> StoredAuditEvent:
        """Commit once or return original; changed payload raises AuditConflictError."""
        ...

    def append_in_transaction(
        self, connection: Connection, event: AuditEvent
    ) -> StoredAuditEvent:
        """Use caller's active transaction; never commit or open a connection."""
        ...

    def list_events(
        self,
        task_id: UUID,
        *,
        event_type: AuditEventType | None = None,
        after_seq: int = 0,
        limit: int = 50,
    ) -> list[StoredAuditEvent]:
        """Intersection filters, strict integers; stable seq order, no execution."""
        ...


class AuditService(Protocol):
    def append(self, event: AuditEvent) -> StoredAuditEvent: ...

    def list_events(
        self,
        task_id: UUID,
        *,
        event_type: AuditEventType | None = None,
        after_seq: int = 0,
        limit: int = 50,
    ) -> AuditEventPage:
        """Return empty for no events; missing task raises TaskNotFoundError."""
        ...
