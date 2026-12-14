"""Bounded direct HTTP with no redirects, no ambient proxy, and no retries."""

from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from io import BufferedReader, RawIOBase
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)


class TransportFailure(RuntimeError):
    def __init__(
        self, code: str, *, status: int | None = None, retry_after: str | None = None
    ):
        self.code, self.status, self.retry_after = code, status, retry_after
        super().__init__(code)


def remaining(deadline: float) -> float:
    value = deadline - monotonic()
    if value <= 0:
        raise TransportFailure("TIMEOUT")
    return value


class _Reader(RawIOBase):
    def __init__(self, raw, sock, deadline):
        self.raw, self.sock, self.deadline = raw, sock, deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(remaining(self.deadline))
        count = self.raw.readinto(buffer)
        remaining(self.deadline)
        return count

    def close(self):
        try:
            self.raw.close()
        finally:
            super().close()


class _Socket:
    def __init__(self, sock, deadline):
        self.sock, self.deadline = sock, deadline

    def makefile(self, mode):
        return BufferedReader(
            _Reader(self.sock.makefile(mode, buffering=0), self.sock, self.deadline)
        )


class _Response(HTTPResponse):
    def __init__(self, sock, *, deadline, **kwargs):
        super().__init__(_Socket(sock, deadline), **kwargs)


class _Connection(HTTPConnection):
    def __init__(self, host, *, deadline, **kwargs):
        self.deadline = deadline
        kwargs["timeout"] = remaining(deadline)
        super().__init__(host, **kwargs)
        self.response_class = partial(_Response, deadline=deadline)

    def connect(self):
        self.timeout = remaining(self.deadline)
        super().connect()
        self.sock.settimeout(remaining(self.deadline))

    def send(self, data):
        if self.sock is None:
            self.connect()
        self.sock.settimeout(remaining(self.deadline))
        super().send(data)


class _TLSConnection(_Connection, HTTPSConnection):
    def connect(self):
        self.timeout = remaining(self.deadline)
        HTTPConnection.connect(self)
        self.sock.settimeout(remaining(self.deadline))
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=self._tunnel_host or self.host
        )
        remaining(self.deadline)


class _HTTPHandler(HTTPHandler):
    def __init__(self, deadline):
        super().__init__()
        self.deadline = deadline

    def http_open(self, req):
        return self.do_open(partial(_Connection, deadline=self.deadline), req)


class _HTTPSHandler(HTTPSHandler):
    def __init__(self, deadline):
        super().__init__()
        self.deadline = deadline

    def https_open(self, req):
        return self.do_open(
            partial(_TLSConnection, deadline=self.deadline), req, context=self._context
        )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_bytes(
    method: str,
    url: str,
    *,
    deadline: float,
    headers=None,
    body: bytes | None = None,
    max_bytes=2_000_000,
) -> bytes:
    opener = build_opener(
        ProxyHandler({}), _NoRedirect(), _HTTPHandler(deadline), _HTTPSHandler(deadline)
    )
    request = Request(url, data=body, headers=headers or {}, method=method)
    try:
        with opener.open(request, timeout=remaining(deadline)) as response:
            data = response.read(max_bytes + 1)
        remaining(deadline)
        if len(data) > max_bytes:
            raise TransportFailure("RESPONSE_TOO_LARGE")
        return data
    except HTTPError as exc:
        with exc:
            status = exc.code
            retry_after = exc.headers.get("Retry-After")
        raise TransportFailure(
            "HTTP_ERROR", status=status, retry_after=retry_after
        ) from None
    except TimeoutError:
        raise TransportFailure("TIMEOUT") from None
    except (URLError, OSError, HTTPException):
        raise TransportFailure("CONNECTION_ERROR") from None
