"""Low-level SQLite helpers shared by the phase 2 business repositories."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from agentos.contracts import TaskStorageError


def connect(database_path: str | Path) -> sqlite3.Connection:
    """Open a short-lived autocommit connection for one repository operation."""
    return sqlite3.connect(database_path, timeout=5.0, isolation_level=None)


def initialize(database_path: str | Path, schema: str) -> None:
    """Create the parent directory and schema; safe to repeat."""
    try:
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(connect(database_path)) as connection:
            connection.executescript(schema)
            connection.commit()
    except (OSError, sqlite3.Error) as exc:
        raise TaskStorageError(
            f"Could not initialize business database at {database_path}"
        ) from exc


def rollback(connection: sqlite3.Connection) -> None:
    """Best-effort rollback; the original failure must stay authoritative."""
    try:
        connection.rollback()
    except sqlite3.Error:
        pass


def format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)
