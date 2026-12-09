"""Safe, stable tool/approval facts shared by governance and transaction writers."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from agentos.audit import make_audit_event
from agentos.models import (
    Approval,
    AuditDetails,
    AuditEvent,
    AuditEventType,
    OperationBinding,
)


def tool_event(
    binding: OperationBinding,
    event_type: AuditEventType,
    *,
    approval_id: UUID | None = None,
    event_time: datetime | None = None,
    reason_code: str | None = None,
) -> AuditEvent:
    if isinstance(binding, Approval):
        approval_id = binding.approval_id
    decided = event_type in (
        AuditEventType.APPROVAL_APPROVED,
        AuditEventType.APPROVAL_REJECTED,
    )
    return make_audit_event(
        event_key=f"tool:{binding.operation_id}:{event_type.value}",
        event_type=event_type,
        task_id=binding.task_id,
        thread_id=binding.thread_id,
        operation_id=binding.operation_id,
        approval_id=approval_id,
        actor="approval_client" if decided else "governance",
        event_time=event_time if event_time is not None else datetime.now(UTC),
        details=AuditDetails(
            tool_name=binding.tool_name,
            request_digest=binding.request_digest,
            reason_code=reason_code,
            decision_by_sha256=sha256(binding.decision_by.encode()).hexdigest()
            if decided and isinstance(binding, Approval)
            else None,
        ),
    )
