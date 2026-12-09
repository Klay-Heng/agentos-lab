"""Deterministic paper selection, summarization and briefing preparation."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256

from agentos.memory.identity import normalize_paper
from agentos.models import (
    BriefingStats,
    MockMailArguments,
    PaperInput,
    PaperSummary,
    PreparedBriefing,
)

SUMMARY_MAX_LENGTH = 4000
_TRUNCATION_MARKER = "…"


def prepared_briefing_digest(prepared: PreparedBriefing) -> str:
    """Version 1 binds the entire frozen payload, independent of the renderer."""
    canonical = json.dumps(
        prepared.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return sha256(
        ("agentos:v1:prepared-briefing:" + canonical).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class PaperSelection:
    selected: tuple[PaperInput, ...]
    occurrences: tuple[int, ...]
    duplicates: int
    filtered: int


def select_papers(
    items: Iterable[PaperInput],
    keywords: Iterable[str],
    *,
    max_papers: int,
) -> PaperSelection:
    """Keep unique keyword matches in declared order, bounded by max_papers."""
    terms = tuple(term.strip().lower() for term in keywords)
    selected: list[PaperInput] = []
    selected_keys: dict[str, int] = {}
    occurrences: list[int] = []
    duplicates = 0
    filtered = 0
    for item in items:
        haystack = f"{item.title} {item.abstract or ''}".lower()
        if not any(term in haystack for term in terms):
            filtered += 1
            continue
        item_key = normalize_paper(item).item_key
        if item_key in selected_keys:
            duplicates += 1
            occurrences[selected_keys[item_key]] += 1
        elif len(selected) >= max_papers:
            filtered += 1
        else:
            selected_keys[item_key] = len(selected)
            selected.append(item)
            occurrences.append(1)
    return PaperSelection(
        selected=tuple(selected),
        occurrences=tuple(occurrences),
        duplicates=duplicates,
        filtered=filtered,
    )


def summarize_paper(paper: PaperInput) -> PaperSummary:
    """Build a deterministic summary from the paper's own content and template."""
    identity = normalize_paper(paper)
    title = " ".join(paper.title.split())
    if paper.abstract is None:
        text = (
            f"{title}. Offline record without an abstract; summary generated "
            "from the normalized title only."
        )
    else:
        abstract = " ".join(paper.abstract.split())
        text = f"{title}. Abstract: {abstract}"
    if len(text) > SUMMARY_MAX_LENGTH:
        text = text[: SUMMARY_MAX_LENGTH - 1] + _TRUNCATION_MARKER
    return PaperSummary(item_key=identity.item_key, title=title, summary=text)


def build_mail(
    recipient: str,
    summaries: tuple[PaperSummary, ...],
    stats: BriefingStats,
) -> MockMailArguments:
    """Render the frozen briefing mail; the same input always yields one body."""
    if not summaries:
        raise ValueError("A mail briefing requires at least one summary")
    subject = f"Daily security briefing: {stats.processed} new paper(s)"
    lines = [
        "AgentOS daily security briefing",
        f"New papers: {stats.processed}",
        f"Duplicate items: {stats.duplicates}",
        f"Busy items: {stats.busy}",
        "",
    ]
    for index, summary in enumerate(summaries, 1):
        lines.append(f"{index}. {summary.summary}")
        lines.append("")
    return MockMailArguments(
        recipient=recipient, subject=subject, body="\n".join(lines).strip()
    )
