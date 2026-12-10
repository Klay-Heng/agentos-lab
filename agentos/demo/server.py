"""One managed local Uvicorn service for a demo scenario.

The server runs the real application lifespan (real graphs, both SQLite
databases, optional APScheduler) on an ephemeral loopback port. Shutdown is
always coordinated through the lifespan so the scheduler drains before the
checkpointer closes and no background thread is left behind.
"""

from __future__ import annotations

import logging
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from typing import Any

import uvicorn

from agentos.core.config import Settings
from agentos.demo.errors import DemoFailure
from agentos.main import create_app

logger = logging.getLogger("agentos.demo")


class ManagedServer:
    """Own one app/checkpointer/scheduler lifecycle for the caller."""

    def __init__(self, run_dir: Path, *, scheduler_enabled: bool = False) -> None:
        self.run_dir = run_dir
        self.settings = Settings(
            task_database_path=(run_dir / "business.sqlite3").resolve(),
            checkpoint_database_path=(run_dir / "checkpoints.sqlite3").resolve(),
            scheduler_enabled=scheduler_enabled,
            log_level="WARNING",
            _env_file=None,
        )
        self.app = create_app(self.settings)
        self._config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        self._server = uvicorn.Server(self._config)
        self._thread: Thread | None = None
        self._error: BaseException | None = None
        self._counts: dict[str, int] | None = None
        self._stopped = False
        self.base_url: str | None = None

    def start(self, *, deadline: float) -> None:
        if self._thread is not None:
            raise RuntimeError("The managed service can only start once")

        def serve() -> None:
            try:
                self._server.run()
            except BaseException as exc:  # surface startup failures to the caller
                self._error = exc

        self._thread = Thread(target=serve, name="agentos-demo-server", daemon=True)
        self._thread.start()
        while not self._server.started:
            if self._error is not None:
                raise DemoFailure(
                    "the local service failed during startup"
                ) from self._error
            if monotonic() >= deadline:
                raise DemoFailure("the local service did not start within the timeout")
            if not self._thread.is_alive():
                raise DemoFailure("the local service stopped before it started")
            sleep(0.02)
        sockets = self._server.servers[0].sockets
        port = sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        logger.info("Demo service listening at %s", self.base_url)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def counts(self) -> dict[str, int]:
        """Read this process's independent Mock call counters."""
        if self._counts is not None:
            return dict(self._counts)
        state = self.app.state
        return {
            "summary_processor": len(state.summary_processor.calls),
            "mail_executor": len(state.mail_executor.calls),
        }

    def mail_arguments(self) -> list[dict[str, Any]]:
        return [
            call.arguments.model_dump(mode="json")
            for call in self.app.state.mail_executor.calls
        ]

    @property
    def counts_snapshot(self) -> dict[str, int] | None:
        return dict(self._counts) if self._counts is not None else None

    def stop(self, *, deadline: float) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._thread is None:
            return
        try:
            # Capture counters while the lifespan resources are still alive.
            self._counts = self.counts()
        except AttributeError:
            self._counts = None
        if self._thread.is_alive():
            self._server.should_exit = True
            self._thread.join(max(0.5, deadline - monotonic()))
        if self._thread.is_alive():
            raise DemoFailure("the local service did not stop within the timeout")
        if self._error is not None:
            raise DemoFailure("the local service stopped with an error") from (
                self._error
            )
        logger.info("Demo service stopped")
