"""Stable identities and canonical request bindings for governed calls."""

from uuid import NAMESPACE_URL, UUID, uuid5

from agentos.contracts import ToolOperationConflictError
from agentos.core.tool_identity import tool_request_digest
from agentos.models import (
    DemoToolInput,
    MockMailArguments,
    OperationBinding,
    TaskInput,
    ToolCall,
)

DEMO_TOOL_CALL_KEY = "demo_tool_call"
BRIEFING_SEND_KEY = "briefing_send"


def build_mail_call(
    task_id: UUID, thread_id: UUID, arguments: MockMailArguments
) -> ToolCall:
    return ToolCall(
        task_id=task_id,
        thread_id=thread_id,
        operation_id=operation_id_for(task_id, BRIEFING_SEND_KEY),
        call_key=BRIEFING_SEND_KEY,
        tool_name="mock_send_mail",
        request_digest=tool_request_digest(
            "mock_send_mail", arguments.model_dump(mode="json")
        ),
        arguments=arguments,
    )


def operation_id_for(task_id: UUID, call_key: str = DEMO_TOOL_CALL_KEY) -> UUID:
    return uuid5(NAMESPACE_URL, f"agentos:v1:operation:{task_id}:{call_key}")


def approval_id_for(operation_id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"agentos:v1:approval:{operation_id}")


def request_digest_for(input_data: DemoToolInput) -> str:
    return tool_request_digest(input_data.tool_name, {"text": input_data.text})


def build_tool_call(
    task_id: UUID, thread_id: UUID, input_data: DemoToolInput
) -> ToolCall:
    """Build the demo's one logical call from the original task input and IDs."""
    return ToolCall(
        task_id=task_id,
        thread_id=thread_id,
        operation_id=operation_id_for(task_id),
        call_key=DEMO_TOOL_CALL_KEY,
        tool_name=input_data.tool_name,
        request_digest=request_digest_for(input_data),
        arguments=TaskInput(text=input_data.text),
    )


def ensure_same_binding(expected: OperationBinding, actual: OperationBinding) -> None:
    if any(
        getattr(expected, field) != getattr(actual, field)
        for field in OperationBinding.model_fields
    ):
        raise ToolOperationConflictError("Tool operation binding does not match")
