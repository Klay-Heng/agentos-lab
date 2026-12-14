"""An explicitly bounded arXiv source and clearly labelled synthetic fixtures."""

import math
import threading
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from time import monotonic
from urllib.parse import urlencode, urlsplit

from agentos.models import ResearchPaper, ResearchSourceSnapshot
from agentos.research.analyzers import strict_json
from agentos.research.contracts import ResearchFailure
from agentos.research.http import TransportFailure, remaining, request_bytes

_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV = "{http://arxiv.org/schemas/atom}"
_SEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"


def _wait(seconds):
    threading.Event().wait(seconds)


def build_query(request, start_at, end_at):
    keywords = " OR ".join(f'all:"{value}"' for value in request.keywords)
    categories = " OR ".join(f"cat:{value}" for value in request.categories)
    clauses = [f"({keywords})"]
    if categories:
        clauses.append(f"({categories})")
    clauses.append(f"submittedDate:[{start_at:%Y%m%d%H%M} TO {end_at:%Y%m%d%H%M}]")
    return " AND ".join(clauses)


class ArxivRateLimiter:
    """One in-flight connection; retries share the same process-wide limiter."""

    def __init__(self):
        self._lock = threading.Lock()
        self._last = -math.inf

    def get(self, url, *, deadline, transport):
        if not self._lock.acquire(timeout=remaining(deadline)):
            raise TransportFailure("TIMEOUT")
        try:
            delay = 3 - (monotonic() - self._last)
            if delay > 0:
                if delay >= remaining(deadline):
                    raise TransportFailure("TIMEOUT")
                _wait(delay)
            remaining(deadline)
            self._last = monotonic()
            return transport(
                "GET",
                url,
                deadline=deadline,
                headers={
                    "Accept": "application/atom+xml",
                    "User-Agent": "AgentOS/0.1 paper-research",
                },
            )
        finally:
            self._lock.release()


_LIMITER = ArxivRateLimiter()


class ArxivPaperSource:
    name = "arxiv"
    retrieval_mode = "live"

    def __init__(
        self,
        *,
        transport=request_bytes,
        limiter=None,
        request_timeout=30,
        max_candidates=20,
    ):
        self.transport = transport
        self.limiter = limiter if limiter is not None else _LIMITER
        self.request_timeout = request_timeout
        self.max_candidates = max_candidates

    def search(self, request, start_at, end_at, *, deadline):
        query = build_query(request, start_at, end_at)
        url = "https://export.arxiv.org/api/query?" + urlencode(
            {
                "search_query": query,
                "start": 0,
                "max_results": self.max_candidates,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            }
        )
        for attempt in range(3):
            try:
                body = self.limiter.get(
                    url,
                    deadline=min(deadline, monotonic() + self.request_timeout),
                    transport=self.transport,
                )
                return query, *self.parse(body, limit=self.max_candidates)
            except TransportFailure as exc:
                retryable = exc.status in {429, 500, 502, 503, 504} or exc.code in {
                    "TIMEOUT",
                    "CONNECTION_ERROR",
                }
                if attempt == 2 or not retryable:
                    raise ResearchFailure("SOURCE_UNAVAILABLE") from None
                delay = 3.0 * (attempt + 1)
                if exc.retry_after:
                    try:
                        delay = max(delay, float(exc.retry_after))
                    except ValueError:
                        try:
                            delay = max(
                                delay,
                                (
                                    parsedate_to_datetime(exc.retry_after)
                                    - datetime.now(UTC)
                                ).total_seconds(),
                            )
                        except (ValueError, TypeError, OverflowError):
                            raise ResearchFailure("SOURCE_UNAVAILABLE") from None
                try:
                    budget = remaining(deadline)
                except TransportFailure:
                    raise ResearchFailure("SOURCE_UNAVAILABLE") from None
                if not math.isfinite(delay) or delay >= budget:
                    raise ResearchFailure("SOURCE_UNAVAILABLE") from None
                _wait(delay)
        raise ResearchFailure("SOURCE_UNAVAILABLE")

    @staticmethod
    def parse(body, *, limit=20):
        try:
            if (
                len(body) > 2_000_000
                or b"<!DOCTYPE" in body.upper()
                or b"<!ENTITY" in body.upper()
            ):
                raise ValueError("Unsafe XML")
            root = ET.fromstring(body)
            if root.tag != _ATOM + "feed":
                raise ValueError("Not an Atom feed")
            total = int(root.findtext(_SEARCH + "totalResults"))
            entries = root.findall(_ATOM + "entry")
            if not 1 <= limit <= 50 or len(entries) > limit or total < len(entries):
                raise ValueError("Invalid result count")
            papers = []
            for entry in entries:
                identifier = urlsplit(entry.findtext(_ATOM + "id", ""))
                if identifier.hostname not in {
                    "arxiv.org",
                    "www.arxiv.org",
                } or not identifier.path.startswith("/abs/"):
                    raise ValueError("Invalid arXiv identifier")

                def text(name, item=entry):
                    return " ".join(item.findtext(_ATOM + name, "").split())

                papers.append(
                    ResearchPaper(
                        arxiv_id=identifier.path[5:],
                        title=text("title"),
                        abstract=text("summary") or None,
                        authors=tuple(
                            " ".join(author.findtext(_ATOM + "name", "").split())
                            for author in entry.findall(_ATOM + "author")
                        ),
                        categories=tuple(
                            cat.attrib["term"]
                            for cat in entry.findall(_ATOM + "category")
                        ),
                        published_at=text("published"),
                        updated_at=text("updated"),
                        doi=entry.findtext(_ARXIV + "doi"),
                    )
                )
            # A first-page response with too few entries must not silently hide a
            # partial response; every request has an explicit candidate bound.
            if len(entries) != min(total, limit):
                raise ValueError("Incomplete first page")
            return tuple(papers), total
        except (ValueError, TypeError, KeyError, ET.ParseError):
            raise ResearchFailure("SOURCE_INVALID") from None


class FakePaperSource:
    name = "fake"
    retrieval_mode = "synthetic"

    def search(self, request, start_at, end_at, *, deadline):
        remaining(deadline)
        query = build_query(request, start_at, end_at)
        published = start_at + (end_at - start_at) / 2
        papers = tuple(
            ResearchPaper(
                source="fake",
                arxiv_id=f"2601.0000{index}v1",
                title=f"[FAKE] Synthetic research sample {index}",
                abstract=(
                    "This synthetic offline fixture studies "
                    f"{' '.join(request.keywords)}. The method uses explicit "
                    "approval and persistent checkpoints. "
                    "No experimental findings are provided."
                ),
                authors=("Synthetic fixture",),
                categories=request.categories or ("cs.CR",),
                published_at=published,
                updated_at=published + timedelta(seconds=1),
            )
            for index in range(1, 4)
        )
        return query, papers, len(papers)


class ReplayPaperSource:
    """Load one immutable source asset lazily; resume never needs the file."""

    name = "arxiv"
    retrieval_mode = "replay"

    def __init__(self, path):
        from pathlib import Path

        self.path = Path(path)
        self._snapshot = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._snapshot is None:
                try:
                    with self.path.open("rb") as stream:
                        raw = stream.read(2_000_001)
                    if len(raw) > 2_000_000:
                        raise ValueError("Snapshot exceeds the size limit")
                    self._snapshot = ResearchSourceSnapshot.model_validate(
                        strict_json(raw)
                    )
                except (OSError, ValueError, TypeError):
                    raise ResearchFailure("SOURCE_INVALID") from None
            return self._snapshot

    @property
    def captured_at(self):
        return self._load().captured_at

    def validate_new_task(self):
        from agentos.contracts import WorkflowConfigurationError

        try:
            self._load()
        except ResearchFailure:
            raise WorkflowConfigurationError(
                "Research replay source is unavailable"
            ) from None

    def search(self, request, start_at, end_at, *, deadline):
        remaining(deadline)
        snapshot = self._load()
        remaining(deadline)
        # This is the ORIGINAL source query, not a fabricated live request.
        # The research service applies the current task's conditions locally.
        return snapshot.query, snapshot.papers, snapshot.total_results
