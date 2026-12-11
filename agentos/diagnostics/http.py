"""GET-only transport. All reads share a deadline and errors exclude payloads."""

import json
import math
from functools import partial
from http.client import HTTPConnection, HTTPResponse, HTTPSConnection
from io import BufferedReader, RawIOBase
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)


class DiagnosticError(RuntimeError):
    """A fixed, safe diagnostic code, never a server error body."""


def validate_timeout(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be finite and positive")
    return value


def validate_base_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        valid = (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and parts.port != 0
            and parts.username is None
            and parts.password is None
            and not parts.query
            and not parts.fragment
            and parts.path in {"", "/"}
            and not any(char.isspace() or ord(char) < 32 for char in value)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("base URL must be an HTTP(S) origin without credentials")
    return value.rstrip("/")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not leak task IDs or query strings to a redirected origin.
        return None


def _remaining(deadline: float) -> float:
    value = deadline - monotonic()
    if value <= 0:
        raise DiagnosticError("TIMEOUT")
    return value


class _DeadlineReader(RawIOBase):
    """Budget each socket read, including headers and chunk framing.

    Wrapping an already buffered reader would be too late: its read() can do
    many socket reads internally. SocketIO is unbuffered, so each readinto here
    is one underlying read with the remaining *total* budget.
    """

    def __init__(self, raw, sock, deadline):
        self.raw, self.sock, self.deadline = raw, sock, deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(_remaining(self.deadline))
        count = self.raw.readinto(buffer)
        _remaining(self.deadline)
        return count

    def close(self):
        try:
            self.raw.close()
        finally:
            super().close()


class _ResponseSocket:
    def __init__(self, sock, deadline):
        self.sock, self.deadline = sock, deadline

    def makefile(self, mode):
        raw = self.sock.makefile(mode, buffering=0)
        return BufferedReader(_DeadlineReader(raw, self.sock, self.deadline))


class _DeadlineResponse(HTTPResponse):
    def __init__(self, sock, *, deadline, **kwargs):
        super().__init__(_ResponseSocket(sock, deadline), **kwargs)


class _DeadlineConnection(HTTPConnection):
    def __init__(self, host, *, deadline, **kwargs):
        self.deadline = deadline
        kwargs["timeout"] = _remaining(deadline)
        super().__init__(host, **kwargs)
        self.response_class = partial(_DeadlineResponse, deadline=deadline)

    def connect(self):
        self.timeout = _remaining(self.deadline)
        super().connect()
        self.sock.settimeout(_remaining(self.deadline))

    def send(self, data):
        if self.sock is None:
            self.connect()
        self.sock.settimeout(_remaining(self.deadline))
        super().send(data)


class _DeadlineTLSConnection(_DeadlineConnection, HTTPSConnection):
    def connect(self):
        self.timeout = _remaining(self.deadline)
        HTTPConnection.connect(self)
        self.sock.settimeout(_remaining(self.deadline))
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=self._tunnel_host or self.host
        )
        _remaining(self.deadline)


class _DeadlineHTTPHandler(HTTPHandler):
    def __init__(self, deadline):
        super().__init__()
        self.deadline = deadline

    def http_open(self, req):
        return self.do_open(partial(_DeadlineConnection, deadline=self.deadline), req)


class _DeadlineHTTPSHandler(HTTPSHandler):
    def __init__(self, deadline):
        super().__init__()
        self.deadline = deadline

    def https_open(self, req):
        return self.do_open(
            partial(_DeadlineTLSConnection, deadline=self.deadline),
            req,
            context=self._context,
        )


class ReadOnlyClient:
    def __init__(self, base_url: str, *, deadline: float):
        self.base_url = validate_base_url(base_url)
        self.deadline = deadline
        self._opener = build_opener(
            ProxyHandler({}),
            _NoRedirect(),
            _DeadlineHTTPHandler(deadline),
            _DeadlineHTTPSHandler(deadline),
        )

    def get(self, path: str):
        remaining = _remaining(self.deadline)
        request = Request(
            self.base_url + path, headers={"Accept": "application/json"}, method="GET"
        )
        try:
            with self._opener.open(request, timeout=remaining) as response:
                body = response.read()
        except HTTPError as exc:
            with exc:
                code = exc.code
            raise DiagnosticError(f"HTTP_{code}") from None
        except TimeoutError:
            raise DiagnosticError("TIMEOUT") from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise DiagnosticError("TIMEOUT") from None
            raise DiagnosticError("SERVICE_UNAVAILABLE") from None
        except OSError:
            raise DiagnosticError("SERVICE_UNAVAILABLE") from None
        if monotonic() >= self.deadline:
            raise DiagnosticError("TIMEOUT")
        try:
            return json.loads(body)
        except (ValueError, UnicodeError):
            raise DiagnosticError("INVALID_JSON") from None
