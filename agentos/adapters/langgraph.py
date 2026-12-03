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

from agentos.contracts import TaskStorageError, WorkflowConfigurationError
from agentos.models import (
    TaskResult,
    TaskType,
    WorkflowCompleted,
    WorkflowInput,
)
from agentos.workflows.demo import build_demo_echo_graph


class LangGraphWorkflowAdapter:
    """Execute real LangGraph workflows behind the WorkflowAdapter contract."""

    def __init__(
        self,
        checkpointer: BaseCheckpointSaver,
        graphs: Mapping[str, CompiledStateGraph] | None = None,
    ) -> None:
        """Bind task types to graphs compiled on the shared checkpointer.

        ``graphs`` allows tests to substitute graphs (for example failing
        nodes); production callers pass only the checkpointer.
        """
        if graphs is None:
            graphs = {"demo_echo": build_demo_echo_graph(checkpointer)}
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
    ) -> WorkflowCompleted:
        """Run the current demo_echo graph under the caller-provided thread_id.

        Uses ``str(thread_id)`` verbatim in the graph config so checkpoints
        land on the Runtime-assigned execution context. Node exceptions
        propagate unchanged; checkpoint I/O failures surface as
        TaskStorageError. Classification boundary: any ``sqlite3.Error``
        raised during invoke is treated as checkpoint I/O failure — safe
        here because demo_echo nodes perform no SQLite access of their own.
        """
        self.validate_task_type(task_type)
        graph = self._graphs[task_type]
        config = {
            "configurable": {"thread_id": str(thread_id)},
            "metadata": {"task_id": str(task_id)},
        }
        try:
            final_state = graph.invoke({"text": input_data.text}, config)
        except sqlite3.Error as exc:
            raise TaskStorageError(
                f"Checkpoint persistence failed for thread {thread_id}"
            ) from exc
        return WorkflowCompleted(result=TaskResult.model_validate(final_state))
