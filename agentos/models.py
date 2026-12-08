"""Shared validated task, approval, operation, and workflow payloads."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AnyHttpUrl,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from agentos.core.paper_identity import (
    PAPER_ITEM_KEY_MAX_LENGTH,
    normalize_paper_identity,
)

TaskType = Literal["demo_echo", "demo_tool", "demo_memory"]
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


class PaperInput(ContractModel):
    title: Text
    abstract: Text | None = None
    doi: Text | None = None
    url: AnyHttpUrl | None = None

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        normalize_paper_identity(
            title=self.title,
            abstract=self.abstract,
            doi=self.doi,
            url=str(self.url) if self.url is not None else None,
        )
        return self


class DemoMemoryInput(ContractModel):
    items: Annotated[tuple[PaperInput, ...], Field(min_length=1, max_length=100)]


ItemKey = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=PAPER_ITEM_KEY_MAX_LENGTH),
]
ListLimit = Annotated[int, Field(strict=True, ge=1, le=100)]


class MemoryItemOutcome(ContractModel):
    item_key: ItemKey
    status: Literal["PROCESSED", "DUPLICATE", "BUSY"]
    task_id: UUID
    result: TaskResult | None = None

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if (self.status == "BUSY") != (self.result is None):
            raise ValueError("Only BUSY has no completed result")
        return self


class DemoMemoryResult(ContractModel):
    items: Annotated[tuple[MemoryItemOutcome, ...], Field(min_length=1, max_length=100)]
    processed: Annotated[int, Field(strict=True, ge=0)]
    duplicates: Annotated[int, Field(strict=True, ge=0)]
    busy: Annotated[int, Field(strict=True, ge=0)]

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        for field, status in (
            ("processed", "PROCESSED"),
            ("duplicates", "DUPLICATE"),
            ("busy", "BUSY"),
        ):
            if getattr(self, field) != sum(
                item.status == status for item in self.items
            ):
                raise ValueError("Memory counts must match item outcomes")
        return self


WorkflowInput = TaskInput | DemoToolInput | DemoMemoryInput
WorkflowResult = TaskResult | DemoToolResult | DemoMemoryResult
_INPUT_MODELS = {
    "demo_echo": TaskInput,
    "demo_tool": DemoToolInput,
    "demo_memory": DemoMemoryInput,
}
_RESULT_MODELS = {
    "demo_echo": TaskResult,
    "demo_tool": DemoToolResult,
    "demo_memory": DemoMemoryResult,
}


class CreateTaskRequest(ContractModel):
    task_type: TaskType
    input: WorkflowInput

    @model_validator(mode="after")
    def validate_input_type(self) -> Self:
        expected = _INPUT_MODELS[self.task_type]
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
        expected_input = _INPUT_MODELS[self.task_type]
        if not isinstance(self.input, expected_input):
            raise ValueError("input does not match task_type")
        if self.status == TaskStatus.SUCCEEDED:
            expected_result = _RESULT_MODELS[self.task_type]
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


class CreateScheduleRequest(ContractModel):
    task_request: CreateTaskRequest
    interval_seconds: Annotated[int, Field(strict=True, ge=1, le=31536000)]
    start_at: AwareDatetime
    enabled: StrictBool = False

    @field_validator("start_at")
    @classmethod
    def normalize_start(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class Schedule(CreateScheduleRequest, TimedRecord):
    schedule_id: UUID
    revision: Annotated[int, Field(strict=True, ge=0)] = 0
    last_accepted_for: AwareDatetime | None = None
    next_fire_at: AwareDatetime | None = None

    @field_validator("last_accepted_for", "next_fire_at")
    @classmethod
    def normalize_slots(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value else None

    def is_slot(self, value: datetime) -> bool:
        delta = value - self.start_at
        microseconds = (
            delta.days * 86400 + delta.seconds
        ) * 1000000 + delta.microseconds
        return (
            microseconds >= 0 and microseconds % (self.interval_seconds * 1000000) == 0
        )

    @model_validator(mode="after")
    def validate_slots(self) -> Self:
        for slot in (self.last_accepted_for, self.next_fire_at):
            if slot is not None and not self.is_slot(slot):
                raise ValueError("Schedule progress must use an anchored time slot")
        if (
            self.last_accepted_for is not None
            and self.next_fire_at is not None
            and self.next_fire_at <= self.last_accepted_for
        ):
            raise ValueError("next_fire_at must follow last_accepted_for")
        return self


class SetScheduleEnabledRequest(ContractModel):
    enabled: StrictBool


class FireScheduleRequest(ContractModel):
    scheduled_for: AwareDatetime

    @field_validator("scheduled_for")
    @classmethod
    def normalize_slot(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class TriggerEvent(FireScheduleRequest):
    schedule_id: UUID
    source: Literal["timer", "manual"]
    task_request: CreateTaskRequest


class TriggerRecord(TriggerEvent):
    trigger_id: UUID
    request_digest: RequestDigest
    task_id: UUID
    received_at: AwareDatetime

    @field_validator("received_at")
    @classmethod
    def normalize_received(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class TriggerAcceptance(ContractModel):
    record: TriggerRecord
    created: StrictBool


class TriggerResponse(ContractModel):
    trigger_id: UUID
    duplicate: StrictBool
    task: TaskResponse


class ProcessingStatus(StrEnum):
    PROCESSING = "PROCESSING"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"


class ItemProcessingError(ContractModel):
    code: Literal["ITEM_PROCESSING_FAILED"]
    message: Text


class ProcessedItem(TimedRecord):
    scope: Literal["papers"] = "papers"
    item_key: ItemKey
    identity_kind: Literal["doi", "url", "content"]
    normalized_identity: ItemKey
    identity_version: Literal[1] = 1
    task_id: UUID
    status: ProcessingStatus
    result: TaskResult | None = None
    error: ItemProcessingError | None = None
    processed_at: AwareDatetime | None = None

    @field_validator("processed_at")
    @classmethod
    def normalize_processed(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value else None

    @model_validator(mode="after")
    def validate_processing(self) -> Self:
        if self.status == ProcessingStatus.PROCESSING:
            if any(
                value is not None
                for value in (self.result, self.error, self.processed_at)
            ):
                raise ValueError("PROCESSING cannot contain an outcome")
        elif self.status == ProcessingStatus.PROCESSED:
            if (
                self.result is None
                or self.error is not None
                or self.processed_at is None
            ):
                raise ValueError("PROCESSED requires result and processed_at only")
            if not self.created_at <= self.processed_at <= self.updated_at:
                raise ValueError("processed_at must be within the record lifetime")
        elif (
            self.error is None
            or self.result is not None
            or self.processed_at is not None
        ):
            raise ValueError("FAILED requires only a safe error")
        return self


class MemoryClaim(ContractModel):
    record: ProcessedItem
    acquired: StrictBool
