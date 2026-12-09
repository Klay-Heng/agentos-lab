"""Fault injection against real SQLite transactions."""

import sqlite3

import pytest


@pytest.fixture
def fail_sqlite_commit(monkeypatch):
    """Simulate failure before commit or loss of acknowledgement after commit."""
    opened = []

    def inject(repository, database_path, *, after_commit=False):
        failure = sqlite3.OperationalError("injected commit failure")

        class FailingCommitConnection(sqlite3.Connection):
            commit_attempted = False

            def commit(self):
                self.commit_attempted = True
                if after_commit:
                    super().commit()
                raise failure

        def connect():
            # HTTP performs the injected operation in a worker; teardown checks
            # its closed connection in the test thread. Production is unchanged.
            connection = sqlite3.connect(
                database_path,
                isolation_level=None,
                factory=FailingCommitConnection,
                check_same_thread=False,
            )
            opened.append(connection)
            return connection

        monkeypatch.setattr(repository, "_open", connect)
        return failure

    yield inject

    assert opened and any(connection.commit_attempted for connection in opened)
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
