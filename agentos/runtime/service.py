"""Manage Task state around workflow execution without owning its resources."""

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import TypeAdapter

from agentos.contracts import (
    BusinessConflictError,
    TaskNotFoundError,
    TaskRepository,
    TaskStorageError,
    WorkflowAdapter,
    WorkflowConfigurationError,
)
from agentos.models import (
    CreateTaskRequest,
    Task,
    TaskError,
    TaskStatus,
    WorkflowCompleted,
    WorkflowInterrupted,
    WorkflowOutcome,
    WorkflowResult,
)

logger = logging.getLogger(__name__)

_TRANSITIONS = {
    TaskStatus.CREATED: frozenset({TaskStatus.RUNNING}),
    TaskStatus.RUNNING: frozenset(
        {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.WAITING_APPROVAL}
    ),
    # P2-04 adds validated resume orchestration before enabling RUNNING here.
    TaskStatus.WAITING_APPROVAL: frozenset(),
    TaskStatus.SUCCEEDED: frozenset(),
    TaskStatus.FAILED: frozenset(),
}

_OUTCOME = TypeAdapter(WorkflowOutcome)


class InvalidTaskTransitionError(ValueError):
    """Runtime rejected a transition before attempting a storage write."""


class RuntimeService:
    def __init__(self, repository: TaskRepository, adapter: WorkflowAdapter) -> None:
        self._repository = repository
        self._adapter = adapter

    def create_and_run(self, request: CreateTaskRequest) -> Task:
        # Configuration errors must not create a task or become a node failure.
        self._adapter.validate_task_type(request.task_type)
        now = datetime.now(UTC)
        task = self._repository.create(
            Task(
                task_id=uuid4(),
                thread_id=uuid4(),
                task_type=request.task_type,
                status=TaskStatus.CREATED,
                input=request.input,
                created_at=now,
                updated_at=now,
            )
        )
        self._log_state(task)
        task = self._transition(task, TaskStatus.RUNNING)
        try:
            outcome = _OUTCOME.validate_python(
                self._adapter.execute(
                    task.task_type, task.input, task.thread_id, task_id=task.task_id
                )
            )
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
            return self._transition(task, TaskStatus.WAITING_APPROVAL)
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
