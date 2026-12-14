"""Research contracts reject ambiguous inputs and unsupported evidence."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from agentos.core.config import Settings
from agentos.models import (
    AbsoluteResearchWindow,
    CreateTaskRequest,
    PaperResearchInput,
    ResearchAnalysis,
    ResearchClaim,
    ResearchDraft,
)
from agentos.research.analyzers import locate_evidence
from agentos.research.contracts import ResearchFailure, digest
from agentos.research.sources import FakePaperSource


def research_request(**changes):
    return PaperResearchInput(
        **{
            "subscription_id": "security",
            "recipient": "owner@example.org",
            "keywords": ("security",),
            **changes,
        }
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"keywords": []},
        {"keywords": ["security", "SECURITY"]},
        {"keywords": ['security" OR all:*']},
        {"keywords": ["a\nb"]},
        {"categories": ["cs.CR OR all:*"]},
        {"max_papers": True},
        {"max_papers": 6},
        {"subscription_id": "x/y"},
        {"recipient": "x\ny@example.org"},
        {"window": {"kind": "relative", "hours": 0}},
        {
            "window": {
                "kind": "absolute",
                "start_at": "2026-01-02T00:00:00Z",
                "end_at": "2026-01-01T00:00:00Z",
            }
        },
        {
            "window": {
                "kind": "absolute",
                "start_at": "2026-01-01",
                "end_at": "2026-01-02",
            }
        },
        {"api_key": "never-in-task-input"},
        {"model": "caller-chosen"},
    ],
)
def test_invalid_research_inputs(changes):
    with pytest.raises(ValidationError):
        research_request(**changes)


def test_explicit_window_normalizes_utc_and_new_type_is_registered():
    window = AbsoluteResearchWindow(
        kind="absolute",
        start_at="2026-01-01T08:00:00+08:00",
        end_at="2026-01-02T08:00:00+08:00",
    )
    request = CreateTaskRequest(
        task_type="paper_research", input=research_request(window=window)
    )
    assert request.input.window.start_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert request.input.window.end_at == datetime(2026, 1, 2, tzinfo=UTC)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@example.org",
        "https://example.org?key=secret",
        "file:///tmp/x",
        "http://example.org",
        "https://example.org/../v1",
        "https://example.org/%2e/v1",
        "https://example.org\n",
        "https://example.org:0",
    ],
)
def test_model_endpoint_rejects_credentials_and_unsafe_values(url):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, model_base_url=url)


def test_config_hides_key_and_accepts_explicit_local_compatible_endpoint():
    settings = Settings(
        _env_file=None,
        model_api_key="private-test-key",
        model_base_url="http://127.0.0.1:1234/v1/",
    )
    assert settings.model_base_url == "http://127.0.0.1:1234/v1"
    assert "private-test-key" not in repr(settings)
    assert "private-test-key" not in settings.model_dump_json()


def test_every_claim_requires_a_locatable_quote():
    claim = ResearchClaim(text="有依据的结论", quote="known phrase")
    draft = ResearchDraft(overview=claim, relevance=claim)
    evidence = locate_evidence(draft, "A known phrase.")
    assert all(item.start == 2 and item.end == 14 for item in evidence)
    with pytest.raises(ResearchFailure, match="INVALID_EVIDENCE"):
        locate_evidence(draft, "A different text.")


def test_identity_is_stable_across_revision_and_doi_enrichment():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    _, papers, _ = FakePaperSource().search(
        research_request(), now, now.replace(day=2), deadline=float("inf")
    )
    first = papers[0]
    second = first.model_copy(
        update={"arxiv_id": first.arxiv_id[:-1] + "2", "doi": "10.1000/test"}
    )
    assert first.paper_key == second.paper_key
    assert digest(first) != digest(second)
    assert first.paper_key.startswith("fake:")


def test_existing_analysis_instances_do_not_bypass_evidence_validation():
    # A mutated nested claim must fail a full dictionary round trip.
    from uuid import uuid4

    claim = ResearchClaim(text="结论", quote="known")
    draft = ResearchDraft(overview=claim, relevance=claim)
    analysis = ResearchAnalysis(
        analysis_id=uuid4(),
        task_id=uuid4(),
        paper_key="arxiv:2601.00001",
        content_digest="a" * 64,
        provider="fake",
        model="fake",
        input_text="known phrase",
        draft=draft,
        evidence=locate_evidence(draft, "known phrase"),
        created_at=datetime.now(UTC),
    )
    altered = analysis.model_copy(update={"input_text": "other phrase"})
    with pytest.raises(ValidationError):
        ResearchAnalysis.model_validate(altered.model_dump())
