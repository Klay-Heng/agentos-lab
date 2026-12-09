"""Frozen preparation and separately interruptible governed mail delivery."""

from typing import TypedDict
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from agentos.contracts import (
    AuditRepository,
    BriefingService,
    MemoryRepository,
    TaskRepository,
    TaskResumeConflictError,
    ToolGovernance,
)
from agentos.governance.bindings import build_mail_call
from agentos.memory.briefing import build_mail, prepared_briefing_digest
from agentos.models import (
    AuditEventType,
    GovernanceDecision,
    MailExecutionResult,
    PaperBriefingInput,
    PaperBriefingResult,
    PreparedBriefing,
)


class BriefingSnapshotValidator:
    """Read facts only: never recollect, summarize, or rebuild the preparation."""

    def __init__(
        self, tasks: TaskRepository, memory: MemoryRepository, audit: AuditRepository
    ):
        self._tasks, self._memory, self._audit = tasks, memory, audit

    def __call__(
        self, task_id: UUID, input_data: PaperBriefingInput, prepared: PreparedBriefing
    ) -> None:
        task = self._tasks.get(task_id)
        if (
            task is None
            or task.task_type != "paper_briefing"
            or task.input != input_data
        ):
            raise TaskResumeConflictError("Briefing input does not match the task")
        event_type = (
            AuditEventType.BRIEFING_PREPARED
            if prepared.mail is not None
            else AuditEventType.BRIEFING_SKIPPED
        )
        events = self._audit.list_events(task_id, event_type=event_type, limit=100)
        if len(events) != 1 or events[0].details.stats != prepared.stats:
            raise TaskResumeConflictError(
                "Briefing statistics do not match saved preparation"
            )
        if events[0].details.prepared_digest != prepared_briefing_digest(prepared):
            raise TaskResumeConflictError(
                "Frozen mail or preparation does not match its saved proof"
            )
        for summary in prepared.summaries:
            record = self._memory.get("paper_briefing:v1", summary.item_key)
            if (
                record is None
                or record.task_id != task_id
                or record.status != "PROCESSED"
                or record.result != summary
            ):
                raise TaskResumeConflictError(
                    "Briefing summaries do not match saved facts"
                )
        if (
            prepared.mail is not None
            and prepared.mail.recipient != input_data.recipient
        ):
            raise TaskResumeConflictError("Briefing recipient does not match the task")

    def validate_preparation(
        self, task_id: UUID, input_data: PaperBriefingInput, prepared: PreparedBriefing
    ) -> None:
        """Only a new preparation must agree with the currently deployed renderer."""
        self(task_id, input_data, prepared)
        if prepared.mail is not None and prepared.mail != build_mail(
            input_data.recipient, prepared.summaries, prepared.stats
        ):
            raise TaskResumeConflictError(
                "Frozen mail does not match its prepared summaries"
            )


class BriefingState(TypedDict):
    task_id: str
    thread_id: str
    input: dict
    prepared: dict
    result: dict


def build_paper_briefing_graph(
    checkpointer: BaseCheckpointSaver,
    briefing: BriefingService,
    governance: ToolGovernance,
    validate: BriefingSnapshotValidator,
) -> CompiledStateGraph:
    def prepare(state: BriefingState) -> dict:
        input_data = PaperBriefingInput.model_validate(state["input"])
        prepared = briefing.prepare(input_data, task_id=UUID(state["task_id"]))
        validate.validate_preparation(UUID(state["task_id"]), input_data, prepared)
        update = {"prepared": prepared.model_dump(mode="json")}
        if prepared.mail is None:
            update["result"] = PaperBriefingResult(
                status="NO_NEW_ITEMS",
                prepared=prepared,
                executed=False,
            ).model_dump(mode="json")
        return update

    def send(state: BriefingState) -> dict:
        input_data = PaperBriefingInput.model_validate(state["input"])
        prepared = PreparedBriefing.model_validate(state["prepared"])
        validate(UUID(state["task_id"]), input_data, prepared)
        if prepared.mail is None:
            raise TaskResumeConflictError("There is no frozen mail to send")
        call = build_mail_call(
            UUID(state["task_id"]), UUID(state["thread_id"]), prepared.mail
        )
        evaluation = governance.evaluate(call)
        if evaluation.decision is not GovernanceDecision.CONFIRM:
            raise TaskResumeConflictError("Mail must require approval")
        interrupt(
            {
                "approval_id": str(evaluation.approval_id),
                "operation_id": str(call.operation_id),
            }
        )
        delivered = governance.execute(call, approval_id=evaluation.approval_id)
        if not isinstance(delivered, MailExecutionResult):
            raise ValueError("Unexpected mail outcome")
        result = PaperBriefingResult(
            status="MOCK_SENT" if delivered.executed else "REJECTED",
            prepared=prepared,
            executed=delivered.executed,
            approval_id=evaluation.approval_id,
            operation_id=call.operation_id,
            receipt=delivered.result,
            reason=delivered.reason,
        )
        return {"result": result.model_dump(mode="json")}

    builder = StateGraph(BriefingState)
    builder.add_node("prepare", prepare)
    builder.add_node("send", send)
    builder.add_edge(START, "prepare")
    builder.add_conditional_edges(
        "prepare", lambda state: END if state.get("result") else "send"
    )
    builder.add_edge("send", END)
    return builder.compile(checkpointer=checkpointer)
