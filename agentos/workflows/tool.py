"""Offline governed call; reentry before interrupt has no external side effects."""

from typing import TypedDict
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from agentos.contracts import ToolGovernance
from agentos.governance import build_tool_call
from agentos.models import DemoToolInput, GovernanceDecision


class DemoToolState(TypedDict):
    task_id: str
    thread_id: str
    input: dict[str, str]
    result: dict


def build_demo_tool_graph(
    checkpointer: BaseCheckpointSaver, governance: ToolGovernance
) -> CompiledStateGraph:
    def tool(state: DemoToolState) -> dict:
        call = build_tool_call(
            UUID(state["task_id"]),
            UUID(state["thread_id"]),
            DemoToolInput.model_validate(state["input"]),
        )
        evaluation = governance.evaluate(call)
        if evaluation.decision is GovernanceDecision.CONFIRM:
            # On resume this node starts again. Preparation reuses stable records;
            # the resume value itself never grants permission to execute.
            interrupt(
                {
                    "approval_id": str(evaluation.approval_id),
                    "operation_id": str(call.operation_id),
                }
            )
        result = governance.execute(call, approval_id=evaluation.approval_id)
        return {"result": result.model_dump(mode="json")}

    builder = StateGraph(DemoToolState)
    builder.add_node("tool", tool)
    builder.add_edge(START, "tool")
    builder.add_edge("tool", END)
    return builder.compile(checkpointer=checkpointer)
