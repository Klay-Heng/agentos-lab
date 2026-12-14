"""Own one local service process and observe its Mock counters over a pipe.

Business requests still use the original HTTP API. The private pipe exposes
only lifecycle and observations, never approval or workflow execution.
"""

from __future__ import annotations

import logging
import multiprocessing
import sys
import traceback
from multiprocessing.connection import Connection
from pathlib import Path
from threading import Thread
from time import monotonic
from typing import Any

import uvicorn

from agentos.core.config import Settings
from agentos.demo.errors import DemoFailure
from agentos.main import create_app

logger = logging.getLogger("agentos.demo")
SHUTDOWN_TIMEOUT = 15.0


def _serve_process(
    channel: Connection,
    run_dir: Path,
    scheduler_enabled: bool,
    research_options: dict | None = None,
) -> None:
    """Spawn target: keep logs local and drain the real lifespan before replying."""
    with (run_dir / "diagnostics.log").open("a", encoding="utf-8") as diagnostics:
        sys.stdout = sys.stderr = diagnostics
        logging.basicConfig(level=logging.WARNING, stream=diagnostics, force=True)
        server = None
        thread = None
        try:
            settings = Settings(
                task_database_path=run_dir / "business.sqlite3",
                checkpoint_database_path=run_dir / "checkpoints.sqlite3",
                scheduler_enabled=scheduler_enabled,
                log_level="WARNING",
                _env_file=".env"
                if (research_options or {}).get("research_mode") == "online"
                else None,
                **(research_options or {"research_mode": "disabled"}),
            )
            app = create_app(settings)
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port=0,
                    log_config=None,
                    access_log=False,
                    lifespan="on",
                )
            )
            failures: list[BaseException] = []

            def serve() -> None:
                try:
                    server.run()
                except BaseException as exc:
                    failures.append(exc)
                    traceback.print_exc(file=diagnostics)

            thread = Thread(target=serve, name="agentos-demo-http")
            thread.start()
            while not server.started:
                if not thread.is_alive():
                    raise RuntimeError("service exited during startup")
                if channel.poll(0.02):
                    if channel.recv() == "stop":
                        server.should_exit = True
                        thread.join()
                        channel.send({"kind": "stopped", "counts": None})
                        return
            port = server.servers[0].sockets[0].getsockname()[1]
            # Keep observation references until all requests/callbacks drain;
            # lifespan deliberately removes app.state references on shutdown.
            summary = app.state.summary_processor
            mail = app.state.mail_executor
            scheduler = getattr(app.state, "scheduler", None)

            def counts() -> dict[str, int]:
                return {
                    "summary_processor": len(summary.calls),
                    "mail_executor": len(mail.calls),
                }

            channel.send({"kind": "started", "base_url": f"http://127.0.0.1:{port}"})
            while True:
                command = channel.recv()
                if command == "stop":
                    server.should_exit = True
                    thread.join()
                    if (
                        failures
                        or hasattr(app.state, "runtime")
                        or (scheduler is not None and scheduler.running)
                    ):
                        raise RuntimeError("service did not complete its lifespan")
                    channel.send({"kind": "stopped", "counts": counts()})
                    return
                if command == "counts":
                    value = counts()
                elif command == "mail_arguments":
                    value = [
                        call.arguments.model_dump(mode="json") for call in mail.calls
                    ]
                elif command == "scheduler_running":
                    value = scheduler is not None and scheduler.running
                else:
                    raise RuntimeError("unknown observation command")
                channel.send({"kind": "observation", "value": value})
        except BaseException:
            traceback.print_exc(file=diagnostics)
            try:
                channel.send({"kind": "error"})
            except (OSError, EOFError):
                pass
        finally:
            if server is not None:
                server.should_exit = True
            if thread is not None:
                # The parent enforces the independent cleanup budget and can
                # terminate only this owned process if orderly draining hangs.
                thread.join()
            channel.close()


class ManagedServer:
    """Spawn a real service process, with bounded cleanup even after timeout."""

    def __init__(
        self,
        run_dir: Path,
        *,
        scheduler_enabled: bool = False,
        research_options: dict | None = None,
    ) -> None:
        self.run_dir = run_dir
        self._scheduler_enabled = scheduler_enabled
        self._research_options = research_options
        self._process = None
        self._channel: Connection | None = None
        self._counts: dict[str, int] | None = None
        self._deadline = 0.0
        self._stopped = False
        self.base_url: str | None = None
        self.forced_shutdown = False

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def _receive(self, deadline: float) -> dict:
        assert self._channel is not None
        while monotonic() < deadline:
            if self._channel.poll(min(0.05, max(0.0, deadline - monotonic()))):
                try:
                    message = self._channel.recv()
                except (EOFError, OSError) as exc:
                    raise DemoFailure("the service observation channel closed") from exc
                if message.get("kind") == "error":
                    raise DemoFailure("the local service failed; see diagnostics.log")
                return message
            if not self.running:
                raise DemoFailure("the local service exited; see diagnostics.log")
        raise DemoFailure("the local service exceeded its time budget")

    def start(self, *, deadline: float) -> None:
        if self._process is not None:
            raise RuntimeError("The managed service can only start once")
        self._deadline = deadline
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        self._channel = parent
        self._process = context.Process(
            target=_serve_process,
            args=(child, self.run_dir, self._scheduler_enabled)
            + ((self._research_options,) if self._research_options is not None else ()),
            name="agentos-demo-service",
        )
        try:
            self._process.start()
        finally:
            child.close()
        message = self._receive(deadline)
        if message.get("kind") != "started":
            raise DemoFailure("the local service did not confirm startup")
        self.base_url = message["base_url"]
        logger.info("Demo service pid=%s listening at %s", self.pid, self.base_url)

    @property
    def running(self) -> bool:
        return (
            not self._stopped and self._process is not None and self._process.is_alive()
        )

    def _observe(self, command: str) -> Any:
        if not self.running or self._channel is None:
            raise DemoFailure("the service is unavailable for observation")
        try:
            self._channel.send(command)
        except OSError as exc:
            raise DemoFailure("could not request a service observation") from exc
        message = self._receive(self._deadline)
        if message.get("kind") != "observation":
            raise DemoFailure("the service returned an invalid observation")
        return message["value"]

    def counts(self) -> dict[str, int]:
        if self._counts is not None:
            return dict(self._counts)
        return self._observe("counts")

    def mail_arguments(self) -> list[dict[str, Any]]:
        return self._observe("mail_arguments")

    @property
    def scheduler_running(self) -> bool:
        return self._observe("scheduler_running")

    @property
    def counts_snapshot(self) -> dict[str, int] | None:
        return dict(self._counts) if self._counts is not None else None

    def stop(self, *, deadline: float) -> None:
        if self._stopped:
            return
        process = self._process
        if process is None or process.pid is None:
            if self._channel is not None:
                self._channel.close()
            self._stopped = True
            return
        # A request timeout must not consume the time needed for shutdown.
        cleanup_deadline = monotonic() + SHUTDOWN_TIMEOUT
        try:
            if not self.running:
                raise DemoFailure("the local service exited before orderly shutdown")
            assert self._channel is not None
            self._channel.send("stop")
            # Ignore a late observation/startup reply left by an expired call.
            while True:
                message = self._receive(cleanup_deadline)
                if message.get("kind") == "stopped":
                    self._counts = message["counts"]
                    break
            process.join(max(0.0, cleanup_deadline - monotonic()))
            if process.is_alive() or process.exitcode != 0:
                raise DemoFailure("the service did not exit after shutdown")
        finally:
            if process.is_alive():
                self.forced_shutdown = True
                self._counts = None
                process.terminate()
                process.join(5)
                if process.is_alive():
                    process.kill()
                    process.join(5)
            self._stopped = not process.is_alive()
            if self._channel is not None:
                self._channel.close()
        if self.forced_shutdown:
            raise DemoFailure(
                "owned service terminated; final execution facts are uncertain"
            )
        logger.info("Demo service pid=%s stopped", self.pid)
