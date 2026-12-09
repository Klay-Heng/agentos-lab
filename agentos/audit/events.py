"""Stable identities shared by transaction writers and observation services."""

from uuid import NAMESPACE_URL, UUID, uuid5

from agentos.models import AuditEvent


def audit_event_id(event_key: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"agentos:v1:audit:{event_key}")


def make_audit_event(*, event_key: str, **fields) -> AuditEvent:
    return AuditEvent(event_id=audit_event_id(event_key), event_key=event_key, **fields)
