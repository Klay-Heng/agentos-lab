"""Small HTTP client for the demo runner over the original FastAPI routes.

It deliberately uses only the standard library so the offline demo does not
depend on a dev-only client package. Every request shares one scenario
deadline; a request is never automatically retried, especially writes such as a
decision, resume or fire, because their uncertainty must stay visible.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from time import monotonic, sleep
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from agentos.demo.errors import DemoFailure

MAX_LIMIT = 100


def _error_detail(body: bytes) -> str:
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return ""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return f": {detail[:200]}" if isinstance(detail, str) else ""


class ApiClient:
    """Issue exactly one request per call within a shared deadline."""

    def __init__(self, base_url: str, *, deadline: float) -> None:
        self.base_url = base_url.rstrip("/")
        self._deadline = deadline
        # This client talks to the owned loopback service, never an environment
        # proxy. Offline demos must work even in a proxy-configured shell.
        self._opener = build_opener(ProxyHandler({}))

    def remaining(self) -> float:
        return self._deadline - monotonic()

    @staticmethod
    def with_query(path: str, **params: Any) -> str:
        query = urlencode(
            {key: str(value) for key, value in params.items() if value is not None}
        )
        return f"{path}?{query}" if query else path

    def request_with_status(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        expected: tuple[int, ...] = (200,),
    ) -> tuple[int, Any]:
        remaining = self.remaining()
        if remaining <= 0:
            raise DemoFailure(f"time budget exhausted before {method} {path}")
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with self._opener.open(request, timeout=remaining) as response:
                status = response.status
                body = response.read()
        except HTTPError as exc:
            with exc:
                status = exc.code
                body = exc.read()
        except (URLError, TimeoutError, OSError) as exc:
            raise DemoFailure(
                f"{method} {path} could not reach the service; the request outcome "
                "may be uncertain; see diagnostics.log"
            ) from exc
        if self.remaining() <= 0:
            raise DemoFailure(
                f"time budget exhausted after {method} {path}; outcome may be uncertain"
            )
        if status not in expected:
            raise DemoFailure(
                f"{method} {path} returned HTTP {status}{_error_detail(body)}"
            )
        if not body:
            return status, None
        try:
            return status, json.loads(body)
        except (ValueError, TypeError) as exc:
            raise DemoFailure(f"{method} {path} returned invalid JSON") from exc

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        expected: tuple[int, ...] = (200,),
    ) -> Any:
        _, body = self.request_with_status(method, path, payload, expected=expected)
        return body

    def poll(
        self,
        fetch: Callable[[], Any],
        predicate: Callable[[Any], bool],
        *,
        description: str,
        interval: float = 0.05,
    ) -> Any:
        """Wait on one read-only fact without resetting the scenario deadline."""
        while True:
            value = fetch()
            if predicate(value):
                return value
            remaining = self.remaining()
            if remaining <= 0:
                raise DemoFailure(f"timed out waiting for {description}")
            sleep(min(interval, remaining))

    # --- tasks ---------------------------------------------------------

    def create_task(self, task_type: str, input_data: dict[str, Any]) -> dict:
        return self.request(
            "POST",
            "/api/v1/tasks",
            {"task_type": task_type, "input": input_data},
            expected=(201,),
        )

    def get_task(self, task_id: str) -> dict:
        return self.request("GET", f"/api/v1/tasks/{task_id}")

    def resume(self, task_id: str, approval_id: str) -> dict:
        return self.request(
            "POST",
            f"/api/v1/tasks/{task_id}/resume",
            {"approval_id": approval_id},
        )

    def timeline(self, task_id: str, *, limit: int = MAX_LIMIT) -> list[dict]:
        """Read bounded pages until an empty page, checking cursor progress."""
        items: list[dict] = []
        cursor = 0
        while True:
            page = self.request(
                "GET",
                self.with_query(
                    f"/api/v1/tasks/{task_id}/events",
                    after_seq=cursor,
                    limit=limit,
                ),
            )
            page_items = page["items"]
            items.extend(page_items)
            next_cursor = page["next_after_seq"]
            if not page_items:
                if next_cursor != cursor:
                    raise DemoFailure("audit cursor changed on an empty page")
                return items
            if next_cursor <= cursor:
                raise DemoFailure("audit cursor did not advance")
            cursor = next_cursor

    # --- approvals -----------------------------------------------------

    def list_approvals(self, *, task_id: str | None = None) -> list[dict]:
        return self.request(
            "GET", self.with_query("/api/v1/approvals", task_id=task_id)
        )

    def preview(self, approval_id: str) -> dict:
        return self.request("GET", f"/api/v1/approvals/{approval_id}/preview")

    def decide(
        self,
        approval_id: str,
        *,
        decision: str,
        decision_by: str,
        reason: str | None = None,
    ) -> dict:
        payload: dict[str, Any] = {
            "decision": decision,
            "decision_by": decision_by,
        }
        if reason is not None:
            payload["reason"] = reason
        return self.request(
            "POST", f"/api/v1/approvals/{approval_id}/decision", payload
        )

    # --- schedules and triggers ---------------------------------------

    def create_schedule(self, payload: dict[str, Any]) -> dict:
        return self.request("POST", "/api/v1/schedules", payload, expected=(201,))

    def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> dict:
        return self.request(
            "PATCH",
            f"/api/v1/schedules/{schedule_id}",
            {"enabled": enabled},
        )

    def fire_schedule(self, schedule_id: str, scheduled_for: str) -> tuple[int, dict]:
        return self.request_with_status(
            "POST",
            f"/api/v1/schedules/{schedule_id}/fire",
            {"scheduled_for": scheduled_for},
            expected=(200, 201),
        )

    def list_triggers(
        self, *, schedule_id: str | None = None, limit: int = MAX_LIMIT
    ) -> list[dict]:
        return self.request(
            "GET",
            self.with_query("/api/v1/triggers", schedule_id=schedule_id, limit=limit),
        )

    # --- business memory ----------------------------------------------

    def list_processed_items(self, *, scope: str, limit: int = MAX_LIMIT) -> list[dict]:
        return self.request(
            "GET",
            self.with_query("/api/v1/processed-items", scope=scope, limit=limit),
        )
