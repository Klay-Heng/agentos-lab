"""Integer-microsecond schedule slot arithmetic.

Slots are anchored to ``start_at`` and counted in whole intervals. Using
microseconds avoids float rounding: the same computation backs model
validation, manual fires, and timer callbacks.
"""

from datetime import UTC, datetime, timedelta

_MICROSECONDS_PER_SECOND = 1_000_000


def _normalized(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Schedule time must include a timezone")
    return value.astimezone(UTC)


def _offset_microseconds(start: datetime, value: datetime) -> int:
    delta = value - start
    return (
        delta.days * 86400 + delta.seconds
    ) * _MICROSECONDS_PER_SECOND + delta.microseconds


def latest_due_slot(
    start_at: datetime, interval_seconds: int, now: datetime
) -> datetime | None:
    """Return the newest anchored slot at or before ``now``, or None if none."""
    start = _normalized(start_at)
    current = _normalized(now)
    if current < start:
        return None
    step = interval_seconds * _MICROSECONDS_PER_SECOND
    periods = _offset_microseconds(start, current) // step
    return start + timedelta(microseconds=periods * step)


def next_slot_at_or_after(
    start_at: datetime, interval_seconds: int, now: datetime
) -> datetime:
    """Return the first anchored slot at or after ``now``."""
    start = _normalized(start_at)
    current = _normalized(now)
    if current <= start:
        return start
    step = interval_seconds * _MICROSECONDS_PER_SECOND
    offset = _offset_microseconds(start, current)
    periods = (offset + step - 1) // step
    return start + timedelta(microseconds=periods * step)
