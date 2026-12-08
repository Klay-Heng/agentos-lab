"""Real deterministic LangGraph batch; every node entry uses durable memory."""

from typing import TypedDict
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from agentos.contracts import MemoryService
from agentos.models import DemoMemoryInput, DemoMemoryResult


class DemoMemoryState(TypedDict):
    task_id: str
    thread_id: str
    input: dict
    result: dict


def build_demo_memory_graph(
    checkpointer: BaseCheckpointSaver, memory: MemoryService
) -> CompiledStateGraph:
    def process(state: DemoMemoryState) -> dict:
        request = DemoMemoryInput.model_validate(state["input"])
        outcomes = tuple(
            memory.process(item, task_id=UUID(state["task_id"]))
            for item in request.items
        )
        result = DemoMemoryResult(
            items=outcomes,
            processed=sum(item.status == "PROCESSED" for item in outcomes),
            duplicates=sum(item.status == "DUPLICATE" for item in outcomes),
            busy=sum(item.status == "BUSY" for item in outcomes),
        )
        return {"result": result.model_dump(mode="json")}

    builder = StateGraph(DemoMemoryState)
    builder.add_node("memory", process)
    builder.add_edge(START, "memory")
    builder.add_edge("memory", END)
    return builder.compile(checkpointer=checkpointer)
