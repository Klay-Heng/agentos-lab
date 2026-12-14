"""Research nodes persist facts before the next boundary; only send interrupts."""

from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agentos.contracts import TaskResumeConflictError
from agentos.governance.bindings import build_mail_call
from agentos.models import (
    GovernanceDecision,
    MailExecutionResult,
    PaperResearchInput,
    PaperResearchResult,
    ResearchPreparation,
)


class ResearchState(TypedDict):
    task_id: str
    thread_id: str
    input: dict
    manifest_id: str
    batch_id: str
    prepared: dict
    result: dict


def build_paper_research_graph(checkpointer, service, governance):
    def collect(state):
        manifest = service.collect(
            UUID(state["task_id"]), PaperResearchInput.model_validate(state["input"])
        )
        return {"manifest_id": str(manifest.manifest_id)}

    def analyze(state):
        batch = service.analyze(
            UUID(state["task_id"]), PaperResearchInput.model_validate(state["input"])
        )
        if str(batch.manifest_id) != state["manifest_id"]:
            raise TaskResumeConflictError("Research graph manifest changed")
        return {"batch_id": str(batch.task_id)}

    def prepare(state):
        task_id = UUID(state["task_id"])
        if state["batch_id"] != str(task_id):
            raise TaskResumeConflictError("Research graph batch changed")
        request = PaperResearchInput.model_validate(state["input"])
        prepared = service.prepare(task_id, request)
        service.validate_preparation(task_id, request, prepared)
        update = {"prepared": prepared.model_dump(mode="json")}
        if prepared.mail is None:
            update["result"] = PaperResearchResult(
                status="NO_NEW_ITEMS", prepared=prepared, executed=False
            ).model_dump(mode="json")
        return update

    def send(state):
        request = PaperResearchInput.model_validate(state["input"])
        prepared = ResearchPreparation.model_validate(state["prepared"])
        service.validate_preparation(UUID(state["task_id"]), request, prepared)
        if prepared.mail is None:
            raise TaskResumeConflictError("No research mail to send")
        call = build_mail_call(
            UUID(state["task_id"]), UUID(state["thread_id"]), prepared.mail
        )
        evaluation = governance.evaluate(call)
        if evaluation.decision is not GovernanceDecision.CONFIRM:
            raise TaskResumeConflictError("Research mail requires approval")
        interrupt(
            {
                "approval_id": str(evaluation.approval_id),
                "operation_id": str(call.operation_id),
            }
        )
        delivered = governance.execute(call, approval_id=evaluation.approval_id)
        if not isinstance(delivered, MailExecutionResult):
            raise ValueError("Invalid research mail outcome")
        result = PaperResearchResult(
            status="MOCK_SENT" if delivered.executed else "REJECTED",
            prepared=prepared,
            executed=delivered.executed,
            approval_id=evaluation.approval_id,
            operation_id=call.operation_id,
            receipt=delivered.result,
            reason=delivered.reason,
        )
        return {"result": result.model_dump(mode="json")}

    graph = StateGraph(ResearchState)
    for name, node in (
        ("collect", collect),
        ("analyze", analyze),
        ("prepare", prepare),
        ("send", send),
    ):
        graph.add_node(name, node)
    graph.add_edge(START, "collect")
    graph.add_edge("collect", "analyze")
    graph.add_edge("analyze", "prepare")
    graph.add_conditional_edges(
        "prepare", lambda state: END if state.get("result") else "send"
    )
    graph.add_edge("send", END)
    return graph.compile(checkpointer=checkpointer)
