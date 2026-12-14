"""Shared source throttling and total-response deadlines under slow headers."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic

import pytest

import agentos.research.sources as sources
from agentos.research.http import TransportFailure, request_bytes


def test_source_limiter_shares_one_three_second_interval_between_calls(monkeypatch):
    clock = [0.0]
    observed = []
    monkeypatch.setattr(sources, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        sources, "_wait", lambda delay: clock.__setitem__(0, clock[0] + delay)
    )

    def transport(*args, **kwargs):
        observed.append(clock[0])
        return b"response"

    limiter = sources.ArxivRateLimiter()
    deadline = monotonic() + 60
    limiter.get("https://example.org", deadline=deadline, transport=transport)
    clock[0] = 1.0
    limiter.get("https://example.org", deadline=deadline, transport=transport)
    limiter.get("https://example.org", deadline=deadline, transport=transport)
    assert observed == [0.0, 3.0, 6.0]


def test_response_header_drip_cannot_extend_the_total_budget():
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                for byte in b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}":
                    if stop.wait(0.03):
                        return
                    self.connection.sendall(bytes([byte]))
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        with pytest.raises(TransportFailure):
            request_bytes(
                "GET",
                f"http://127.0.0.1:{server.server_port}",
                deadline=monotonic() + 0.15,
            )
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
