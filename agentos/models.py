"""Shared validated task, approval, operation, and workflow payloads."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

TaskType = Literal["demo_echo", "demo_tool"]
ToolName = Literal["mock_echo", "mock_notify", "mock_blocked"]
Text = Annotated[
    str,
    StringConstraints(
        strict=True, strip_whitespace=True, min_length=1, max_length=2000
    ),
]
RequestDigest = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")
]
CallKey = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[a-z][a-z0-9_]{0,63}$")
]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TimedRecord(ContractModel):
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def normalize_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_times(self) -> Self:
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot precede created_at")
        return self


class TaskStatus(StrEnum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class GovernanceDecision(StrEnum):
    ALLOW = "ALLOW"
    CONFIRM = "CONFIRM"
    DENY = "DENY"


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ApprovalDecision(StrEnum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ToolOperationStatus(StrEnum):
    PENDING = "PENDING"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class TaskInput(ContractModel):
    text: Text


class TaskResult(ContractModel):
    text: Text


class DemoToolInput(ContractModel):
    """Tool selection is public; its policy is server owned."""

    tool_name: ToolName
    text: Text


class DemoToolResult(ContractModel):
    tool_name: ToolName
    operation_id: UUID
    executed: StrictBool
    text: Text
    reason: Text | None = None

    @model_validator(mode="after")
    def validate_execution(self) -> Self:
        if not self.executed and self.reason is None:
            raise ValueError("A skipped tool requires a reason")
        if self.executed and self.reason is not None:
            raise ValueError("An executed tool cannot contain a rejection reason")
        return self


WorkflowInput = TaskInput | DemoToolInput
WorkflowResult = TaskResult | DemoToolResult


class CreateTaskRequest(ContractModel):
    task_type: TaskType
    input: WorkflowInput

    @model_validator(mode="after")
    def validate_input_type(self) -> Self:
        expected = TaskInput if self.task_type == "demo_echo" else DemoToolInput
        if not isinstance(self.input, expected):
            raise ValueError("input does not match task_type")
        return self


class TaskError(ContractModel):
    """Runtime supplies a safe summary, never the raw exception traceback."""

    code: Literal["WORKFLOW_EXECUTION_FAILED"]
    message: Annotated[str, StringConstraints(strict=True, min_length=1)]


class Task(TimedRecord):
    """Validated snapshot; Runtime constructs a new snapshot for each update."""

    task_id: UUID
    thread_id: UUID
    task_type: TaskType
    status: TaskStatus
    input: WorkflowInput
    result: WorkflowResult | None = None
    error: TaskError | None = None

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        if self.task_id == self.thread_id:
            raise ValueError("task_id and thread_id must be distinct")
        expected_input = TaskInput if self.task_type == "demo_echo" else DemoToolInput
        if not isinstance(self.input, expected_input):
            raise ValueError("input does not match task_type")
        if self.status == TaskStatus.SUCCEEDED:
            expected_result = (
                TaskResult if self.task_type == "demo_echo" else DemoToolResult
            )
            if not isinstance(self.result, expected_result) or self.error is not None:
                raise ValueError("SUCCEEDED requires matching result and no error")
            if isinstance(self.input, DemoToolInput) and isinstance(
                self.result, DemoToolResult
            ):
                if self.input.tool_name != self.result.tool_name:
                    raise ValueError("result tool must match input tool")
        elif self.status == TaskStatus.FAILED:
            if self.error is None or self.result is not None:
                raise ValueError("FAILED requires error and no result")
        elif self.result is not None or self.error is not None:
            raise ValueError("Nonterminal tasks cannot contain result or error")
        return self


class OperationBinding(ContractModel):
    """Persist and recheck the complete binding, not merely an approval ID."""

    task_id: UUID
    thread_id: UUID
    operation_id: UUID
    call_key: CallKey
    tool_name: ToolName
    request_digest: RequestDigest

    @model_validator(mode="after")
    def validate_context(self) -> Self:
        if self.task_id == self.thread_id:
            raise ValueError("task_id and thread_id must be distinct")
        return self


class ToolCall(OperationBinding):
    """C constructs stable IDs/digest and verifies against persisted bindings."""

    arguments: TaskInput


class Approval(OperationBinding, TimedRecord):
    approval_id: UUID
    status: ApprovalStatus
    decision_by: Text | None = None
    reason: Text | None = None
    decided_at: AwareDatetime | None = None

    @field_validator("decided_at")
    @classmethod
    def normalize_decided_at(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        if self.status == ApprovalStatus.PENDING:
            if any(
                value is not None
                for value in (self.decision_by, self.reason, self.decided_at)
            ):
                raise ValueError("PENDING cannot contain a decision")
        else:
            if self.decision_by is None or self.decided_at is None:
                raise ValueError("A decision requires decision_by and decided_at")
            if not self.created_at <= self.decided_at <= self.updated_at:
                raise ValueError("decided_at must be within the record lifetime")
            if self.status == ApprovalStatus.REJECTED and self.reason is None:
                raise ValueError("REJECTED requires a reason")
        return self


class ApprovalDecisionRequest(ContractModel):
    decision: ApprovalDecision
    decision_by: Text
    reason: Text | None = None

    @model_validator(mode="after")
    def validate_rejection(self) -> Self:
        if self.decision == ApprovalDecision.REJECTED and self.reason is None:
            raise ValueError("REJECTED requires a reason")
        return self


class ResumeTaskRequest(ContractModel):
    """Only reference saved approval, never client-provided permission."""

    approval_id: UUID


class ToolOperationError(ContractModel):
    code: Literal["TOOL_EXECUTION_FAILED"]
    message: Text


class ToolOperation(OperationBinding, TimedRecord):
    status: ToolOperationStatus
    result: TaskResult | None = None
    error: ToolOperationError | None = None
    started_at: AwareDatetime | None = None
    finished_at: AwareDatetime | None = None

    @field_validator("started_at", "finished_at")
    @classmethod
    def normalize_execution_time(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def validate_execution(self) -> Self:
        if self.status == ToolOperationStatus.PENDING:
            if any(
                value is not None
                for value in (
                    self.result,
                    self.error,
                    self.started_at,
                    self.finished_at,
                )
            ):
                raise ValueError("PENDING cannot contain execution data")
            return self
        if self.started_at is None:
            raise ValueError("Claimed operations require started_at")
        if not self.created_at <= self.started_at <= self.updated_at:
            raise ValueError("started_at must be within the record lifetime")
        if self.status == ToolOperationStatus.EXECUTING:
            if any(
                value is not None
                for value in (self.result, self.error, self.finished_at)
            ):
                raise ValueError("EXECUTING cannot contain terminal execution data")
            return self
        if self.finished_at is None:
            raise ValueError("Terminal operations require finished_at")
        if not self.started_at <= self.finished_at <= self.updated_at:
            raise ValueError("finished_at must follow started_at within the lifetime")
        if self.status == ToolOperationStatus.SUCCEEDED:
            if self.result is None or self.error is not None:
                raise ValueError("SUCCEEDED requires result and no error")
        elif self.error is None or self.result is not None:
            raise ValueError("FAILED requires error and no result")
        return self


class GovernanceEvaluation(ContractModel):
    decision: GovernanceDecision
    reason: Text
    approval_id: UUID | None = None

    @model_validator(mode="after")
    def validate_approval(self) -> Self:
        if (self.decision == GovernanceDecision.CONFIRM) != (
            self.approval_id is not None
        ):
            raise ValueError("Only CONFIRM requires a persisted approval_id")
        return self


class WorkflowCompleted(ContractModel):
    status: Literal["COMPLETED"] = "COMPLETED"
    result: WorkflowResult


class WorkflowInterrupted(ContractModel):
    status: Literal["WAITING_APPROVAL"] = "WAITING_APPROVAL"
    approval_id: UUID
    operation_id: UUID


WorkflowOutcome = Annotated[
    WorkflowCompleted | WorkflowInterrupted, Field(discriminator="status")
]

# Storage snapshots and API responses share one validated field definition.
TaskResponse = Task
