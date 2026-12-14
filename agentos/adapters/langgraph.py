"""LangGraph adapter implementing the synchronous WorkflowAdapter contract.

LangGraph types, graph configuration, and checkpointer access stay inside this
module and the workflow modules; the Runtime and API layers only see the
contract types. The adapter never owns the checkpointer lifecycle: it receives
an already-open saver from the application composition root and must not close
it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from agentos.contracts import (
    BriefingService,
    BusinessConflictError,
    MemoryService,
    TaskResumeConflictError,
    TaskStorageError,
    ToolGovernance,
    ToolOperationRepository,
    WorkflowConfigurationError,
)
from agentos.governance import approval_id_for, build_tool_call
from agentos.governance.bindings import build_mail_call, ensure_same_binding
from agentos.models import (
    Approval,
    ApprovalStatus,
    DemoMemoryResult,
    DemoToolInput,
    DemoToolResult,
    PaperBriefingInput,
    PaperBriefingResult,
    PaperResearchInput,
    PaperResearchResult,
    PreparedBriefing,
    ResearchPreparation,
    Task,
    TaskResult,
    TaskStatus,
    TaskType,
    WorkflowCompleted,
    WorkflowInput,
    WorkflowInterrupted,
    WorkflowOutcome,
)
from agentos.workflows.briefing import (
    BriefingSnapshotValidator,
    build_paper_briefing_graph,
)
from agentos.workflows.demo import build_demo_echo_graph
from agentos.workflows.memory import build_demo_memory_graph
from agentos.workflows.research import build_paper_research_graph
from agentos.workflows.tool import build_demo_tool_graph


class LangGraphWorkflowAdapter:
    """Execute real LangGraph workflows behind the WorkflowAdapter contract."""

    def __init__(
        self,
        checkpointer: BaseCheckpointSaver,
        graphs: Mapping[str, CompiledStateGraph] | None = None,
        *,
        governance: ToolGovernance | None = None,
        memory: MemoryService | None = None,
        briefing: BriefingService | None = None,
        operations: ToolOperationRepository | None = None,
        briefing_validator: BriefingSnapshotValidator | None = None,
        research=None,
    ) -> None:
        """Bind task types to graphs compiled on the shared checkpointer.

        ``graphs`` allows tests to substitute graphs (for example failing
        nodes); production callers pass only the checkpointer.
        """
        if graphs is None:
            graphs = {"demo_echo": build_demo_echo_graph(checkpointer)}
            if governance is not None:
                graphs["demo_tool"] = build_demo_tool_graph(checkpointer, governance)
            if memory is not None:
                graphs["demo_memory"] = build_demo_memory_graph(checkpointer, memory)
            if all(
                dep is not None
                for dep in (briefing, governance, operations, briefing_validator)
            ):
                graphs["paper_briefing"] = build_paper_briefing_graph(
                    checkpointer, briefing, governance, briefing_validator
                )
            if (
                research is not None
                and governance is not None
                and operations is not None
            ):
                graphs["paper_research"] = build_paper_research_graph(
                    checkpointer, research, governance
                )
        self._operations = operations
        self._briefing_validator = briefing_validator
        self._research = research
        self._graphs: dict[str, CompiledStateGraph] = dict(graphs)

    def validate_task_type(self, task_type: TaskType) -> None:
        """Check the actual registry without invoking the graph or writing data."""
        if task_type not in self._graphs:
            raise WorkflowConfigurationError(f"Unsupported task type: {task_type!r}")

    def execute(
        self,
        task_type: TaskType,
        input_data: WorkflowInput,
        thread_id: UUID,
        *,
        task_id: UUID,
    ) -> WorkflowOutcome:
        """Run a registered graph under the caller-provided thread_id.

        Uses ``str(thread_id)`` verbatim in the graph config so checkpoints
        land on the Runtime-assigned execution context. Node exceptions
        propagate unchanged; checkpoint I/O failures surface as
        TaskStorageError. Classification boundary: any ``sqlite3.Error``
        raised during invoke is treated as checkpoint I/O failure — safe
        here because business repositories wrap their SQLite errors and governed
        tool failures become ToolExecutionError before leaving the node.
        """
        self.validate_task_type(task_type)
        graph = self._graphs[task_type]
        config = {
            "configurable": {"thread_id": str(thread_id)},
            "metadata": {"task_id": str(task_id)},
        }
        try:
            initial = (
                {
                    "task_id": str(task_id),
                    "thread_id": str(thread_id),
                    "input": input_data.model_dump(mode="json"),
                }
                if task_type
                in ("demo_tool", "demo_memory", "paper_briefing", "paper_research")
                else {"text": input_data.text}
            )
            final_state = graph.invoke(initial, config)
        except sqlite3.Error as exc:
            raise TaskStorageError(
                f"Checkpoint persistence failed for thread {thread_id}"
            ) from exc
        return self._outcome(task_type, final_state)

    @staticmethod
    def _outcome(task_type: TaskType, state: dict) -> WorkflowOutcome:
        interruptions = state.get("__interrupt__", ())
        if interruptions:
            if len(interruptions) != 1:
                raise TaskResumeConflictError("Expected one approval interrupt")
            return WorkflowInterrupted.model_validate(interruptions[0].value)
        if task_type == "paper_research":
            result = PaperResearchResult.model_validate(state["result"])
        elif task_type == "paper_briefing":
            result = PaperBriefingResult.model_validate(state["result"])
        elif task_type == "demo_memory":
            result = DemoMemoryResult.model_validate(state["result"])
        elif task_type == "demo_tool":
            result = DemoToolResult.model_validate(state["result"])
        else:
            result = TaskResult.model_validate(state)
        return WorkflowCompleted(result=result)

    def validate_new_task(self, task_type: TaskType) -> None:
        self.validate_task_type(task_type)
        if task_type == "paper_research":
            if self._research is None:
                raise WorkflowConfigurationError("Research services are unavailable")
            self._research.validate_new_task()

    def validate_resume(self, task: Task, approval: Approval) -> None:
        """Read public snapshot APIs; never parse checkpoint tables or invoke nodes."""
        if task.status not in (TaskStatus.WAITING_APPROVAL, TaskStatus.RUNNING):
            raise TaskResumeConflictError("Task is not resumable")
        self.validate_task_type(task.task_type)
        try:
            snapshot = self._graphs[task.task_type].get_state(
                {"configurable": {"thread_id": str(task.thread_id)}}
            )
        except Exception as exc:
            # This call only reads/reconstructs saved state; JSON/msgpack and
            # snapshot reconstruction failures are persistence failures too.
            # Keep this boundary separate from invoke(), where node errors
            # must still reach Runtime's ordinary workflow-failure handling.
            raise TaskStorageError("Could not read resume checkpoint") from exc
        expected = {
            "task_id": str(task.task_id),
            "thread_id": str(task.thread_id),
            "input": task.input.model_dump(mode="json"),
        }
        node = "tool"
        if task.task_type == "demo_tool" and isinstance(task.input, DemoToolInput):
            call = build_tool_call(task.task_id, task.thread_id, task.input)
        elif task.task_type == "paper_briefing" and isinstance(
            task.input, PaperBriefingInput
        ):
            if self._operations is None or self._briefing_validator is None:
                raise TaskResumeConflictError(
                    "Briefing resume services are unavailable"
                )
            try:
                prepared = PreparedBriefing.model_validate(
                    snapshot.values.get("prepared")
                )
                self._briefing_validator(task.task_id, task.input, prepared)
                if prepared.mail is None:
                    raise TaskResumeConflictError("No mail in the checkpoint")
                call = build_mail_call(task.task_id, task.thread_id, prepared.mail)
                operation = self._operations.get(call.operation_id)
                if (
                    operation is None
                    or operation.arguments_snapshot != prepared.mail
                    or operation.status != "PENDING"
                ):
                    raise TaskResumeConflictError(
                        "Mail snapshot does not match the operation"
                    )
                ensure_same_binding(call, operation)
            except (ValueError, BusinessConflictError) as exc:
                raise TaskResumeConflictError(
                    "Invalid frozen briefing checkpoint"
                ) from exc
            expected["prepared"] = prepared.model_dump(mode="json")
            node = "send"
        elif task.task_type == "paper_research" and isinstance(
            task.input, PaperResearchInput
        ):
            if self._research is None or self._operations is None:
                raise TaskResumeConflictError(
                    "Research resume services are unavailable"
                )
            try:
                prepared = ResearchPreparation.model_validate(
                    snapshot.values.get("prepared")
                )
                self._research.validate_preparation(task.task_id, task.input, prepared)
                if prepared.mail is None:
                    raise TaskResumeConflictError("No frozen research mail")
                call = build_mail_call(task.task_id, task.thread_id, prepared.mail)
                operation = self._operations.get(call.operation_id)
                if (
                    operation is None
                    or operation.arguments_snapshot != prepared.mail
                    or operation.status != "PENDING"
                ):
                    raise TaskResumeConflictError("Research operation does not match")
                ensure_same_binding(call, operation)
            except (ValueError, BusinessConflictError) as exc:
                raise TaskResumeConflictError("Invalid research checkpoint") from exc
            expected.update(
                {
                    "manifest_id": str(prepared.manifest_id),
                    "batch_id": str(task.task_id),
                    "prepared": prepared.model_dump(mode="json"),
                }
            )
            node = "send"
        else:
            raise TaskResumeConflictError("Workflow has no approval resume support")
        if (
            approval.approval_id != approval_id_for(call.operation_id)
            or approval.status == ApprovalStatus.PENDING
            or any(
                getattr(call, field) != getattr(approval, field)
                for field in (
                    "task_id",
                    "thread_id",
                    "operation_id",
                    "call_key",
                    "tool_name",
                    "request_digest",
                )
            )
        ):
            raise TaskResumeConflictError("Approval does not match original context")
        payload = {
            "approval_id": str(approval.approval_id),
            "operation_id": str(approval.operation_id),
        }
        if (
            snapshot.next != (node,)
            or len(snapshot.interrupts) != 1
            or snapshot.interrupts[0].value != payload
            or snapshot.values != expected
        ):
            raise TaskResumeConflictError("Checkpoint does not match waiting task")

    def resume(self, task: Task, approval: Approval) -> WorkflowOutcome:
        if task.status is not TaskStatus.RUNNING:
            raise TaskResumeConflictError("Runtime must claim the task before resume")
        self.validate_resume(task, approval)
        try:
            state = self._graphs[task.task_type].invoke(
                Command(resume={"approval_id": str(approval.approval_id)}),
                {
                    "configurable": {"thread_id": str(task.thread_id)},
                    "metadata": {"task_id": str(task.task_id)},
                },
            )
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not persist resumed workflow") from exc
        return self._outcome(task.task_type, state)
