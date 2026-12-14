"""Provider-independent research capabilities; no SDK types cross these ports."""

import hashlib
import json
from datetime import datetime
from typing import Protocol, get_args

from agentos.models import (
    ModelUsage,
    PaperResearchInput,
    ResearchDraft,
    ResearchPaper,
    ResearchReason,
)


class ResearchFailure(RuntimeError):
    """Only an allowlisted safe reason is exposed, never provider error payloads."""

    CODES = frozenset(get_args(ResearchReason))

    def __init__(self, code: str, *, usage=None):
        if code not in self.CODES:
            raise ValueError("Invalid research failure code")
        self.code = code
        self.usage = usage
        super().__init__(code)


def digest(value) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


class PaperSource(Protocol):
    name: str
    retrieval_mode: str

    def search(
        self,
        request: PaperResearchInput,
        start_at: datetime,
        end_at: datetime,
        *,
        deadline: float,
    ) -> tuple[str, tuple[ResearchPaper, ...], int]: ...


class PaperAnalyzer(Protocol):
    provider: str
    model: str

    def analyze(
        self,
        paper: ResearchPaper,
        text: str,
        keywords: tuple[str, ...],
        *,
        deadline: float,
    ) -> tuple[ResearchDraft, ModelUsage | None, str | None]: ...
