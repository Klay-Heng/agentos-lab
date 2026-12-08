"""SQLite persistence for schedules and their timer progress.

The repository owns atomic revision checks only. Business rules (which slots
are legal, when a trigger may be submitted) stay in the scheduling service.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from agentos.contracts import (
    ScheduleConflictError,
    ScheduleNotFoundError,
    TaskStorageError,
)
from agentos.models import FireScheduleRequest, ListLimit, Schedule
from agentos.scheduling.slots import next_slot_at_or_after
from agentos.storage import _sqlite

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS schedules (
    schedule_id TEXT PRIMARY KEY,
    task_request TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL,
    start_at TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    last_accepted_for TEXT,
    next_fire_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_schedules_created
    ON schedules (created_at, schedule_id);
CREATE TABLE IF NOT EXISTS pending_timer_slots (
    schedule_id TEXT PRIMARY KEY REFERENCES schedules(schedule_id),
    scheduled_for TEXT NOT NULL
);
"""

_FIELDS: Final = (
    "schedule_id",
    "task_request",
    "interval_seconds",
    "start_at",
    "enabled",
    "revision",
    "last_accepted_for",
    "next_fire_at",
    "created_at",
    "updated_at",
)
_COLUMNS: Final = ", ".join(_FIELDS)
_INSERT: Final = (
    f"INSERT INTO schedules ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_LIMIT: Final = TypeAdapter(ListLimit)


class SQLiteScheduleRepository:
    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)

    def initialize(self) -> None:
        _sqlite.initialize(self._database_path, _SCHEMA)

    def create(self, schedule: Schedule) -> Schedule:
        try:
            with closing(self._open()) as connection:
                connection.execute(_INSERT, _row_values(schedule))
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise TaskStorageError(
                f"Schedule {schedule.schedule_id} already exists"
            ) from exc
        except sqlite3.Error as exc:
            raise TaskStorageError(
                f"Could not store schedule {schedule.schedule_id}"
            ) from exc
        return schedule

    def get(self, schedule_id: UUID) -> Schedule | None:
        try:
            with closing(self._open()) as connection:
                row = connection.execute(
                    f"SELECT {_COLUMNS} FROM schedules WHERE schedule_id = ?",
                    (str(schedule_id),),
                ).fetchone()
        except sqlite3.Error as exc:
            raise TaskStorageError(f"Could not read schedule {schedule_id}") from exc
        return _load(row) if row is not None else None

    def list(self, *, limit: int = 50) -> list[Schedule]:
        limit = _LIMIT.validate_python(limit)
        try:
            with closing(self._open()) as connection:
                rows = connection.execute(
                    f"SELECT {_COLUMNS} FROM schedules "
                    "ORDER BY created_at, schedule_id LIMIT ?",
                    (limit,),
                ).fetchall()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not list schedules") from exc
        return [_load(row) for row in rows]

    def list_enabled(self) -> list[Schedule]:
        try:
            with closing(self._open()) as connection:
                rows = connection.execute(
                    f"SELECT {_COLUMNS} FROM schedules WHERE enabled = 1 "
                    "ORDER BY created_at, schedule_id"
                ).fetchall()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not restore enabled schedules") from exc
        return [_load(row) for row in rows]

    def get_pending_timer_slot(self, schedule_id: UUID) -> datetime | None:
        try:
            with closing(self._open()) as connection:
                row = connection.execute(
                    "SELECT scheduled_for FROM pending_timer_slots "
                    "WHERE schedule_id = ?",
                    (str(schedule_id),),
                ).fetchone()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not read pending timer slot") from exc
        if row is None:
            return None
        try:
            return FireScheduleRequest(scheduled_for=row[0]).scheduled_for
        except (TypeError, ValueError) as exc:
            raise TaskStorageError("Stored timer slot is invalid") from exc

    def reserve_timer_slot(self, schedule_id: UUID, slot: datetime) -> None:
        connection = self._open_for_update(schedule_id)
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_current(connection, schedule_id)
            if not current.enabled:
                raise ScheduleConflictError(f"Schedule {schedule_id} is disabled")
            if not current.is_slot(slot):
                raise ScheduleConflictError("Timer slot is not anchored")
            connection.execute(
                "INSERT INTO pending_timer_slots (schedule_id, scheduled_for) "
                "VALUES (?, ?) ON CONFLICT(schedule_id) DO NOTHING",
                (str(schedule_id), _sqlite.format_time(slot)),
            )
            stored = connection.execute(
                "SELECT scheduled_for FROM pending_timer_slots WHERE schedule_id = ?",
                (str(schedule_id),),
            ).fetchone()[0]
            if stored != _sqlite.format_time(slot):
                raise ScheduleConflictError("An earlier timer slot needs coordination")
            connection.commit()
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError("Could not reserve timer slot") from exc
            raise
        finally:
            connection.close()

    def clear_timer_slot(self, schedule_id: UUID, slot: datetime) -> None:
        try:
            with closing(self._open()) as connection:
                connection.execute(
                    "DELETE FROM pending_timer_slots "
                    "WHERE schedule_id = ? AND scheduled_for = ?",
                    (str(schedule_id), _sqlite.format_time(slot)),
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise TaskStorageError("Could not clear coordinated timer slot") from exc

    def set_enabled(
        self,
        schedule_id: UUID,
        *,
        expected_revision: int,
        enabled: bool,
        updated_at: datetime,
    ) -> Schedule:
        """CAS revision + 1; the template, anchor, interval and history stay put."""
        connection = self._open_for_update(schedule_id)
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_current(connection, schedule_id)
            _require_revision(current, expected_revision)
            if current.enabled == enabled:
                connection.rollback()
                return current
            snapshot = Schedule.model_validate(
                {
                    **current.model_dump(),
                    "enabled": enabled,
                    "revision": current.revision + 1,
                    "next_fire_at": _next_fire_at(current, enabled, updated_at),
                    "updated_at": max(updated_at, current.updated_at),
                }
            )
            cursor = connection.execute(
                "UPDATE schedules SET enabled = ?, revision = ?, next_fire_at = ?, "
                "updated_at = ? WHERE schedule_id = ? AND revision = ?",
                (
                    int(snapshot.enabled),
                    snapshot.revision,
                    _optional_time(snapshot.next_fire_at),
                    _sqlite.format_time(snapshot.updated_at),
                    str(schedule_id),
                    expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise ScheduleConflictError(
                    f"Schedule {schedule_id} changed while updating"
                )
            connection.commit()
            return snapshot
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError(
                    f"Could not update schedule {schedule_id}"
                ) from exc
            raise
        finally:
            connection.close()

    def update_progress(
        self,
        schedule_id: UUID,
        *,
        expected_revision: int,
        last_accepted_for: datetime | None,
        next_fire_at: datetime | None,
        updated_at: datetime,
    ) -> Schedule:
        """CAS revision + 1; record only durably accepted trigger slots."""
        connection = self._open_for_update(schedule_id)
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_current(connection, schedule_id)
            _require_revision(current, expected_revision)
            if (
                current.last_accepted_for is not None
                and last_accepted_for is not None
                and last_accepted_for < current.last_accepted_for
            ):
                raise ScheduleConflictError(
                    f"Schedule {schedule_id} progress cannot move backwards"
                )
            snapshot = Schedule.model_validate(
                {
                    **current.model_dump(),
                    "revision": current.revision + 1,
                    "last_accepted_for": last_accepted_for,
                    "next_fire_at": next_fire_at,
                    "updated_at": max(updated_at, current.updated_at),
                }
            )
            cursor = connection.execute(
                "UPDATE schedules SET revision = ?, last_accepted_for = ?, "
                "next_fire_at = ?, updated_at = ? "
                "WHERE schedule_id = ? AND revision = ?",
                (
                    snapshot.revision,
                    _optional_time(snapshot.last_accepted_for),
                    _optional_time(snapshot.next_fire_at),
                    _sqlite.format_time(snapshot.updated_at),
                    str(schedule_id),
                    expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise ScheduleConflictError(
                    f"Schedule {schedule_id} changed while recording progress"
                )
            connection.commit()
            return snapshot
        except BaseException as exc:
            _sqlite.rollback(connection)
            if isinstance(exc, sqlite3.Error):
                raise TaskStorageError(
                    f"Could not record schedule progress for {schedule_id}"
                ) from exc
            raise
        finally:
            connection.close()

    def _open(self) -> sqlite3.Connection:
        return _sqlite.connect(self._database_path)

    def _open_for_update(self, schedule_id: UUID) -> sqlite3.Connection:
        try:
            return self._open()
        except sqlite3.Error as exc:
            raise TaskStorageError(f"Could not update schedule {schedule_id}") from exc

    @staticmethod
    def _read_current(connection: sqlite3.Connection, schedule_id: UUID) -> Schedule:
        row = connection.execute(
            f"SELECT {_COLUMNS} FROM schedules WHERE schedule_id = ?",
            (str(schedule_id),),
        ).fetchone()
        if row is None:
            raise ScheduleNotFoundError(f"Schedule {schedule_id} was not found")
        return _load(row)


def _require_revision(schedule: Schedule, expected_revision: int) -> None:
    if schedule.revision != expected_revision:
        raise ScheduleConflictError(
            f"Schedule {schedule.schedule_id} revision {schedule.revision} "
            f"does not match expected {expected_revision}"
        )


def _next_fire_at(
    schedule: Schedule, enabled: bool, updated_at: datetime
) -> datetime | None:
    if not enabled:
        return None
    candidate = next_slot_at_or_after(
        schedule.start_at, schedule.interval_seconds, updated_at
    )
    last = schedule.last_accepted_for
    if last is not None and candidate <= last:
        candidate = next_slot_at_or_after(
            schedule.start_at,
            schedule.interval_seconds,
            last + timedelta(microseconds=1),
        )
    return candidate


def _row_values(schedule: Schedule) -> tuple[object, ...]:
    return (
        str(schedule.schedule_id),
        schedule.task_request.model_dump_json(),
        schedule.interval_seconds,
        _sqlite.format_time(schedule.start_at),
        int(schedule.enabled),
        schedule.revision,
        _optional_time(schedule.last_accepted_for),
        _optional_time(schedule.next_fire_at),
        _sqlite.format_time(schedule.created_at),
        _sqlite.format_time(schedule.updated_at),
    )


def _load(row: tuple[object, ...]) -> Schedule:
    try:
        data = dict(zip(_FIELDS, row, strict=True))
        data["task_request"] = json.loads(data["task_request"])
        data["enabled"] = bool(data["enabled"])
        for field in (
            "start_at",
            "last_accepted_for",
            "next_fire_at",
            "created_at",
            "updated_at",
        ):
            data[field] = _optional_parsed_time(data[field])
        return Schedule.model_validate(data)
    except (TypeError, ValueError) as exc:
        raise TaskStorageError("Stored schedule is invalid") from exc


def _optional_time(value: datetime | None) -> str | None:
    return _sqlite.format_time(value) if value is not None else None


def _optional_parsed_time(value: object) -> datetime | None:
    return _sqlite.parse_time(value) if value is not None else None
