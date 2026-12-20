"""Manage Task state around workflow execution without owning its resources."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

from pydantic import TypeAdapter

from agentos.contracts import (
    ApprovalNotFoundError,
    ApprovalRepository,
    BusinessConflictError,
    ResumableWorkflowAdapter,
    TaskNotFoundError,
    TaskRepository,
    TaskResumeConflictError,
    TaskStateConflictError,
    TaskStorageError,
    ToolOperationRepository,
    WorkflowAdapter,
    WorkflowConfigurationError,
)
from agentos.governance import approval_id_for
from agentos.governance.bindings import ensure_same_binding, operation_id_for
from agentos.models import (
    Approval,
    ApprovalStatus,
    CreateTaskRequest,
    ResumeTaskRequest,
    Task,
    TaskAuditContext,
    TaskError,
    TaskStatus,
    ToolOperationStatus,
    WorkflowCompleted,
    WorkflowInterrupted,
    WorkflowOutcome,
    WorkflowResult,
)

logger = logging.getLogger(__name__)

_TRANSITIONS = {
    # Queue transitions require a matching ticket and are owned by ReadyQueue.
    TaskStatus.READY: frozenset(),
    TaskStatus.WAITING_RESOURCE: frozenset(),
    TaskStatus.CREATED: frozenset({TaskStatus.RUNNING}),
    TaskStatus.RUNNING: frozenset(
        {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.WAITING_APPROVAL}
    ),
    TaskStatus.WAITING_APPROVAL: frozenset({TaskStatus.RUNNING}),
    TaskStatus.SUCCEEDED: frozenset(),
    TaskStatus.FAILED: frozenset(),
}

_OUTCOME = TypeAdapter(WorkflowOutcome)


class InvalidTaskTransitionError(ValueError):
    """Runtime rejected a transition before attempting a storage write."""


class RuntimeService:
    def __init__(
        self,
        repository: TaskRepository,
        adapter: WorkflowAdapter,
        *,
        approval_repository: ApprovalRepository | None = None,
        operation_repository: ToolOperationRepository | None = None,
    ) -> None:
        self._repository = repository
        self._adapter = adapter
        self._approvals = approval_repository
        self._operations = operation_repository

    def create_and_run(self, request: CreateTaskRequest) -> Task:
        task = self._repository.create(self.prepare_task(request))
        self._log_state(task)
        return self._execute_created(task)

    def prepare_task(self, request: CreateTaskRequest) -> Task:
        """Allocate only; TriggerRepository owns the atomic business transaction."""
        # Configuration errors must not create a task or become a node failure.
        validate = getattr(
            self._adapter, "validate_new_task", self._adapter.validate_task_type
        )
        validate(request.task_type)
        now = datetime.now(UTC)
        return Task(
            task_id=uuid4(),
            thread_id=uuid4(),
            task_type=request.task_type,
            status=TaskStatus.CREATED,
            input=request.input,
            created_at=now,
            updated_at=now,
        )

    def run_created(self, task_id: UUID) -> Task:
        """Internal entry for a newly accepted task, never an automatic retry API."""
        task = self.get_task(task_id)
        if task.status is not TaskStatus.CREATED:
            raise TaskStateConflictError("Only a newly created task may start")
        self._adapter.validate_task_type(task.task_type)
        return self._execute_created(task)

    def _execute_created(self, task: Task) -> Task:
        task = self._transition(task, TaskStatus.RUNNING)
        return self.execute_running(task)

    def execute_running(self, task: Task, approval_id: UUID | None = None) -> Task:
        if task.status is not TaskStatus.RUNNING:
            raise TaskStateConflictError("Task is not running")
        if approval_id:
            approval = self.check_approval(task, approval_id)
            adapter = cast(ResumableWorkflowAdapter, self._adapter)
            return self._run(task, lambda: adapter.resume(task, approval))
        return self._run(
            task,
            lambda: self._adapter.execute(
                task.task_type, task.input, task.thread_id, task_id=task.task_id
            ),
        )

    def resume_task(self, task_id: UUID, request: ResumeTaskRequest) -> Task:
        task = self.get_task(task_id)
        if task.status is not TaskStatus.WAITING_APPROVAL:
            raise TaskResumeConflictError("Only waiting tasks may resume")
        approval = self.check_approval(task, request.approval_id)
        return self._resume_approved(task, approval)

    def check_approval(self, task: Task, approval_id: UUID) -> Approval:
        if self._approvals is None or self._operations is None:
            raise TaskResumeConflictError("Resume services are not configured")
        approval = self._approvals.get(approval_id)
        if approval is None:
            raise ApprovalNotFoundError(approval_id)
        operation = self._operations.get(approval.operation_id)
        if (
            approval.approval_id != approval_id_for(approval.operation_id)
            or approval.task_id != task.task_id
            or approval.thread_id != task.thread_id
            or approval.status is ApprovalStatus.PENDING
            or operation is None
            or operation.status is not ToolOperationStatus.PENDING
            or operation.operation_id
            != operation_id_for(task.task_id, operation.call_key)
        ):
            raise TaskResumeConflictError("Approval/operation is not ready to resume")
        try:
            ensure_same_binding(approval, operation)
        except BusinessConflictError as exc:
            raise TaskResumeConflictError("Resume binding does not match") from exc
        adapter = cast(ResumableWorkflowAdapter, self._adapter)
        adapter.validate_resume(task, approval)
        return approval

    def _resume_approved(self, task: Task, approval: Approval) -> Task:
        adapter = cast(ResumableWorkflowAdapter, self._adapter)

        try:
            task = self._transition(
                task,
                TaskStatus.RUNNING,
                audit_context=TaskAuditContext(
                    approval_id=approval.approval_id,
                    operation_id=approval.operation_id,
                ),
            )
        except TaskStateConflictError as exc:
            raise TaskResumeConflictError("Another request claimed this task") from exc
        logger.info(
            "Workflow resumed task=%s thread=%s approval=%s operation=%s",
            task.task_id,
            task.thread_id,
            approval.approval_id,
            approval.operation_id,
        )
        return self._run(task, lambda: adapter.resume(task, approval))

    def _run(self, task: Task, action: Callable[[], WorkflowOutcome]) -> Task:
        try:
            outcome = _OUTCOME.validate_python(action())
            # Pydantic trusts existing model fields by default. Revalidate the
            # complete payload, including nested results from adapter plugins.
            outcome = _OUTCOME.validate_python(outcome.model_dump())
            if isinstance(outcome, WorkflowCompleted):
                # Validate type/tool agreement before leaving the node-error boundary.
                Task.model_validate(
                    {
                        **task.model_dump(),
                        "status": TaskStatus.SUCCEEDED,
                        "result": outcome.result,
                    }
                )
        except TaskStorageError:
            # Preserve the last committed state; storage errors are not workflow errors.
            logger.exception(
                "Storage failure task=%s thread=%s", task.task_id, task.thread_id
            )
            raise
        except (WorkflowConfigurationError, BusinessConflictError):
            # Conflicts/configuration are not ordinary workflow-node failures.
            raise
        except Exception:
            logger.exception(
                "Workflow failure task=%s thread=%s", task.task_id, task.thread_id
            )
            return self._transition(
                task,
                TaskStatus.FAILED,
                error=TaskError(
                    code="WORKFLOW_EXECUTION_FAILED",
                    message="Workflow execution failed.",
                ),
            )
        # Persistence errors here must propagate, never fall into the workflow catch.
        if isinstance(outcome, WorkflowInterrupted):
            logger.info(
                "Workflow interrupted task=%s thread=%s approval=%s operation=%s",
                task.task_id,
                task.thread_id,
                outcome.approval_id,
                outcome.operation_id,
            )
            return self._transition(
                task,
                TaskStatus.WAITING_APPROVAL,
                audit_context=TaskAuditContext(
                    approval_id=outcome.approval_id,
                    operation_id=outcome.operation_id,
                ),
            )
        return self._transition(task, TaskStatus.SUCCEEDED, result=outcome.result)

    def get_task(self, task_id: UUID) -> Task:
        task = self._repository.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return task

    def _transition(
        self,
        task: Task,
        status: TaskStatus,
        *,
        result: WorkflowResult | None = None,
        error: TaskError | None = None,
        audit_context: TaskAuditContext | None = None,
    ) -> Task:
        if status not in _TRANSITIONS[task.status]:
            raise InvalidTaskTransitionError(
                f"Illegal transition: {task.status} -> {status}"
            )
        snapshot = self._repository.update_state(
            task.task_id,
            expected_status=task.status,
            status=status,
            updated_at=max(datetime.now(UTC), task.updated_at),
            result=result,
            error=error,
            audit_context=audit_context,
        )
        self._log_state(snapshot)
        return snapshot

    @staticmethod
    def _log_state(task: Task) -> None:
        logger.info(
            "Task task=%s thread=%s status=%s",
            task.task_id,
            task.thread_id,
            task.status,
            extra={
                "task_id": str(task.task_id),
                "thread_id": str(task.thread_id),
                "status": task.status.value,
            },
        )
