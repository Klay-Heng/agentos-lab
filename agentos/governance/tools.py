"""Offline tools; call records are observations, never execution authorization."""

from threading import Lock

from agentos.models import TaskResult, ToolCall


class MockToolExecutor:
    """Echo or simulate notification without network, email, or filesystem I/O."""

    def __init__(self) -> None:
        self._calls: list[ToolCall] = []
        self._lock = Lock()

    @property
    def calls(self) -> tuple[ToolCall, ...]:
        with self._lock:
            return tuple(self._calls)

    def __call__(self, call: ToolCall) -> TaskResult:
        if call.tool_name not in ("mock_echo", "mock_notify"):
            raise ValueError("Tool is not executable")
        with self._lock:
            self._calls.append(call)
        return TaskResult(text=call.arguments.text)
