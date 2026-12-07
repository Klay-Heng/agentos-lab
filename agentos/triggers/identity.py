"""Canonical identity excludes arrival time and timer/manual transport source."""

import hashlib
import json
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from agentos.models import TriggerEvent


def slot_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Trigger slot must include a timezone")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def trigger_id_for(schedule_id: UUID, scheduled_for: datetime) -> UUID:
    return uuid5(
        NAMESPACE_URL, f"agentos:v1:trigger:{schedule_id}:{slot_text(scheduled_for)}"
    )


def trigger_digest(event: TriggerEvent) -> str:
    payload = {
        "schedule_id": str(event.schedule_id),
        "scheduled_for": slot_text(event.scheduled_for),
        "task_request": event.task_request.model_dump(mode="json"),
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
