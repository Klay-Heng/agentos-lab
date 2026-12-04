"""Governance business services, independent of HTTP and LangGraph."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from agentos.contracts import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    ApprovalRepository,
    TaskRepository,
    TaskStorageError,
    ToolExecutionError,
    ToolOperationConflictError,
    ToolOperationNotFoundError,
    ToolOperationRepository,
)
from agentos.governance.bindings import (
    approval_id_for,
    build_tool_call,
    ensure_same_binding,
)
from agentos.governance.tools import MockToolExecutor
from agentos.models import (
    Approval,
    ApprovalDecisionRequest,
    ApprovalStatus,
    DemoToolInput,
    DemoToolResult,
    GovernanceDecision,
    GovernanceEvaluation,
    OperationBinding,
    Task,
    TaskResult,
    TaskStatus,
    ToolCall,
    ToolOperation,
    ToolOperationError,
    ToolOperationStatus,
)

logger = logging.getLogger(__name__)


def _policy(call: OperationBinding) -> GovernanceDecision:
    # This mapping is server-owned and cannot be overridden by a request.
    return {
        "mock_echo": GovernanceDecision.ALLOW,
        "mock_notify": GovernanceDecision.CONFIRM,
        "mock_blocked": GovernanceDecision.DENY,
    }[call.tool_name]


def _validate_task(repository: TaskRepository, binding: OperationBinding) -> Task:
    task = repository.get(binding.task_id)
    if task is None or not isinstance(task.input, DemoToolInput):
        raise ToolOperationConflictError("Tool call has no matching demo_tool task")
    expected = build_tool_call(task.task_id, task.thread_id, task.input)
    ensure_same_binding(expected, binding)
    if isinstance(binding, ToolCall) and binding.arguments != expected.arguments:
        raise ToolOperationConflictError("Tool arguments do not match the task")
    return task


def _get_operation(
    repository: ToolOperationRepository, binding: OperationBinding
) -> ToolOperation:
    operation = repository.get(binding.operation_id)
    if operation is None:
        raise ToolOperationConflictError("Expected tool operation is missing")
    ensure_same_binding(binding, operation)
    return operation


def _validate_approval(approval: Approval, binding: OperationBinding) -> None:
    if approval.approval_id != approval_id_for(binding.operation_id):
        raise ApprovalConflictError("Approval ID does not match the operation")
    try:
        ensure_same_binding(binding, approval)
    except ToolOperationConflictError as exc:
        raise ApprovalConflictError("Approval binding does not match") from exc
    if _policy(binding) is not GovernanceDecision.CONFIRM:
        raise ApprovalConflictError("This tool does not use approvals")


class ApprovalDecisionService:
    """Read approvals or persist one decision; never execute tools or resume graphs."""

    def __init__(
        self,
        approval_repository: ApprovalRepository,
        operation_repository: ToolOperationRepository,
        task_repository: TaskRepository,
    ) -> None:
        self._approvals = approval_repository
        self._operations = operation_repository
        self._tasks = task_repository

    def list_approvals(
        self, *, task_id: UUID | None = None, status: ApprovalStatus | None = None
    ) -> list[Approval]:
        return self._approvals.list(task_id=task_id, status=status)

    def get_approval(self, approval_id: UUID) -> Approval:
        approval = self._approvals.get(approval_id)
        if approval is None:
            raise ApprovalNotFoundError(approval_id)
        return approval

    def decide_approval(
        self, approval_id: UUID, request: ApprovalDecisionRequest
    ) -> Approval:
        approval = self.get_approval(approval_id)
        _validate_approval(approval, approval)
        _validate_task(self._tasks, approval)
        _get_operation(self._operations, approval)
        return self._approvals.decide(
            approval_id,
            decision=request,
            decided_at=max(datetime.now(UTC), approval.updated_at),
        )


class ToolGovernanceService:
    """Prepare calls, recheck authorization, then claim before any tool effect."""

    def __init__(
        self,
        approval_repository: ApprovalRepository,
        operation_repository: ToolOperationRepository,
        task_repository: TaskRepository,
        *,
        tool_executor: Callable[[ToolCall], TaskResult] | None = None,
    ) -> None:
        self._approvals = approval_repository
        self._operations = operation_repository
        self._tasks = task_repository
        self._execute_tool = (
            tool_executor if tool_executor is not None else MockToolExecutor()
        )

    def evaluate(self, call: ToolCall) -> GovernanceEvaluation:
        task = _validate_task(self._tasks, call)
        if task.status not in (TaskStatus.RUNNING, TaskStatus.WAITING_APPROVAL):
            raise ToolOperationConflictError("Task is not running or waiting")
        decision = _policy(call)
        approval_id = approval_id_for(call.operation_id)
        if decision is GovernanceDecision.CONFIRM:
            approval = self._approvals.get(approval_id)
            if approval is not None:
                _validate_approval(approval, call)
                # A saved approval is evidence of prior preparation. Do not repair
                # a missing operation on node reentry by making it executable again.
                _get_operation(self._operations, call)
        now = datetime.now(UTC)
        operation = self._operations.create_or_get(
            ToolOperation(
                **self._binding(call),
                status=ToolOperationStatus.PENDING,
                created_at=now,
                updated_at=now,
            )
        )
        ensure_same_binding(call, operation)
        if decision is GovernanceDecision.CONFIRM:
            approval = self._approvals.create_or_get(
                Approval(
                    **self._binding(call),
                    approval_id=approval_id,
                    status=ApprovalStatus.PENDING,
                    created_at=now,
                    updated_at=now,
                )
            )
            _validate_approval(approval, call)
        logger.info(
            "Tool policy task=%s thread=%s operation=%s decision=%s",
            call.task_id,
            call.thread_id,
            call.operation_id,
            decision,
        )
        return GovernanceEvaluation(
            decision=decision,
            reason={
                GovernanceDecision.ALLOW: "Tool is allowed by server policy.",
                GovernanceDecision.CONFIRM: "Tool requires human approval.",
                GovernanceDecision.DENY: "Tool is denied by server policy.",
            }[decision],
            approval_id=approval_id if decision is GovernanceDecision.CONFIRM else None,
        )

    def execute(
        self, call: ToolCall, *, approval_id: UUID | None = None
    ) -> DemoToolResult:
        task = _validate_task(self._tasks, call)
        operation = _get_operation(self._operations, call)
        decision = _policy(call)
        if decision is GovernanceDecision.CONFIRM:
            if approval_id != approval_id_for(call.operation_id):
                raise ApprovalConflictError("A matching saved approval is required")
            approval = self._approvals.get(approval_id)
            if approval is None:
                raise ApprovalNotFoundError(approval_id)
            _validate_approval(approval, call)
            if approval.status is ApprovalStatus.PENDING:
                raise ApprovalConflictError("Approval has not been decided")
            if approval.status is ApprovalStatus.REJECTED:
                return self._skipped(call, approval.reason)
        elif approval_id is not None:
            raise ApprovalConflictError("This tool does not use approvals")
        if decision is GovernanceDecision.DENY:
            return self._skipped(call, "Tool is denied by server policy.")
        saved = self._saved_outcome(call, operation)
        if saved is not None:
            return saved
        if task.status is not TaskStatus.RUNNING:
            raise ToolOperationConflictError(
                "Task must be RUNNING before tool execution"
            )
        try:
            claimed = self._operations.claim(
                call.operation_id,
                started_at=max(datetime.now(UTC), operation.updated_at),
            )
        except ToolOperationNotFoundError as exc:
            raise ToolOperationConflictError(
                "Expected tool operation is missing"
            ) from exc
        except ToolOperationConflictError:
            # Another claimant may have finished since our PENDING read. Recheck
            # the binding and use its saved outcome, without retrying the claim.
            latest = _get_operation(self._operations, call)
            saved = self._saved_outcome(call, latest)
            if saved is not None:
                return saved
            raise
        ensure_same_binding(call, claimed)
        try:
            result = self._execute_tool(call)
            # An invalid tool result is a tool failure, before outcome persistence.
            result = TaskResult.model_validate(result)
        except TaskStorageError:
            # Infrastructure failures are uncertain, not a known tool failure.
            raise
        except Exception as exc:
            error = ToolOperationError(
                code="TOOL_EXECUTION_FAILED", message="Tool execution failed."
            )
            self._finish(claimed, status=ToolOperationStatus.FAILED, error=error)
            raise ToolExecutionError(error.message) from exc
        finished = self._finish(
            claimed, status=ToolOperationStatus.SUCCEEDED, result=result
        )
        return self._completed(call, finished.result)

    def _saved_outcome(
        self, call: ToolCall, operation: ToolOperation
    ) -> DemoToolResult | None:
        if operation.status is ToolOperationStatus.SUCCEEDED:
            return self._completed(call, operation.result)
        if operation.status is ToolOperationStatus.FAILED:
            raise ToolExecutionError(operation.error.message)
        if operation.status is ToolOperationStatus.EXECUTING:
            raise ToolOperationConflictError(
                "Tool execution is in progress or uncertain"
            )
        return None

    def _finish(
        self,
        operation: ToolOperation,
        *,
        status: Literal[ToolOperationStatus.SUCCEEDED, ToolOperationStatus.FAILED],
        result: TaskResult | None = None,
        error: ToolOperationError | None = None,
    ) -> ToolOperation:
        try:
            return self._operations.finish(
                operation.operation_id,
                status=status,
                finished_at=max(datetime.now(UTC), operation.updated_at),
                result=result,
                error=error,
            )
        except ToolOperationNotFoundError as exc:
            raise ToolOperationConflictError(
                "Expected tool operation is missing"
            ) from exc

    @staticmethod
    def _binding(call: ToolCall) -> dict[str, object]:
        return call.model_dump(include=set(OperationBinding.model_fields))

    @staticmethod
    def _skipped(call: ToolCall, reason: str) -> DemoToolResult:
        return DemoToolResult(
            tool_name=call.tool_name,
            operation_id=call.operation_id,
            executed=False,
            text=call.arguments.text,
            reason=reason,
        )

    @staticmethod
    def _completed(call: ToolCall, result: TaskResult) -> DemoToolResult:
        return DemoToolResult(
            tool_name=call.tool_name,
            operation_id=call.operation_id,
            executed=True,
            text=result.text,
        )
