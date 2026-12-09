"""Offline tools; call records are observations, never execution authorization."""

from threading import Lock
from uuid import NAMESPACE_URL, uuid5

from agentos.models import MockMailArguments, MockMailResult, TaskResult, ToolCall


class MockMailExecutor:
    """No SMTP: retain immutable received parameters as independent send evidence."""

    def __init__(self) -> None:
        self._calls: list[ToolCall] = []
        self._lock = Lock()

    @property
    def calls(self) -> tuple[ToolCall, ...]:
        with self._lock:
            return tuple(self._calls)

    def __call__(self, call: ToolCall) -> MockMailResult:
        if call.tool_name != "mock_send_mail" or not isinstance(
            call.arguments, MockMailArguments
        ):
            raise ValueError("Not a mail call")
        with self._lock:
            self._calls.append(call)
        return MockMailResult(
            message_id=uuid5(NAMESPACE_URL, f"agentos:v1:mock-mail:{call.operation_id}")
        )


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
