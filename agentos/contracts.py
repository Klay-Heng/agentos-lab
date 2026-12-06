"""Synchronous ports for implementations and test doubles.

These protocols contain no storage, workflow, or task execution implementation.
"""

from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from agentos.models import (
    Approval,
    ApprovalDecisionRequest,
    ApprovalStatus,
    CreateTaskRequest,
    DemoToolResult,
    GovernanceEvaluation,
    ResumeTaskRequest,
    Task,
    TaskError,
    TaskResponse,
    TaskResult,
    TaskStatus,
    TaskType,
    ToolCall,
    ToolOperation,
    ToolOperationError,
    ToolOperationStatus,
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


class ApprovalConflictError(BusinessConflictError):
    """Opposite decision or changed binding; do not overwrite saved approval."""


class ToolOperationConflictError(BusinessConflictError):
    """Changed binding, lost claim, or uncertain execution; never blindly replay."""


class TaskResumeConflictError(BusinessConflictError):
    """Task/approval/checkpoint is not in a matching resumable state."""


class WorkflowConfigurationError(ValueError):
    """Declared task type has no graph; reject before CREATED (safe API 503)."""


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
    def create_and_run(self, request: CreateTaskRequest) -> TaskResponse:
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
        result: TaskResult | None = None,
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
    ) -> DemoToolResult:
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
    def resume_task(self, task_id: UUID, request: ResumeTaskRequest) -> TaskResponse:
        """P2-04: load approval; check task/thread/operation/digest/checkpoint.

        Only WAITING_APPROVAL -> RUNNING via CAS; no new input/permission accepted.
        CAS contention -> TaskResumeConflictError (409); missing task/approval -> 404;
        pending/terminal/mismatch -> 409; I/O -> 503. Never auto-replay RUNNING or
        EXECUTING after restart. Application lifespan owns all shared resources.
        """
        ...
