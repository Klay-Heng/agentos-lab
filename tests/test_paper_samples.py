"""Offline briefing datasets and deterministic selection rules."""

import pytest

from agentos.memory.briefing import select_papers
from agentos.memory.identity import normalize_paper
from agentos.memory.paper_samples import load_briefing_dataset
from agentos.models import PaperInput

DEFAULT_KEYWORDS = ("security", "cybersecurity", "privacy")


def keys(items):
    return tuple(normalize_paper(item).item_key for item in items)


def test_datasets_are_fixed_and_bounded():
    assert len(load_briefing_dataset("security_demo")) == 9
    assert len(load_briefing_dataset("security_rejected")) == 3
    assert len(load_briefing_dataset("security_empty")) == 2
    with pytest.raises(ValueError, match="dataset"):
        load_briefing_dataset("unknown")


def test_demo_dataset_covers_doi_url_and_content_identities():
    items = load_briefing_dataset("security_demo")
    kinds = [normalize_paper(item).kind for item in items]
    assert {"doi", "url", "content"} <= set(kinds)
    assert len({normalize_paper(item).item_key for item in items}) == 7


def test_selection_uses_keywords_case_insensitively_and_dedupes_by_identity():
    items = load_briefing_dataset("security_demo")
    selection = select_papers(items, DEFAULT_KEYWORDS, max_papers=10)
    assert len(selection.selected) == 4
    assert selection.duplicates == 2
    assert selection.filtered == 3
    assert keys(selection.selected) == (
        "doi:10.1234/zt.001",
        "url:https://papers.example.org/telemetry?id=7",
        "content:" + normalize_paper(items[4]).normalized_identity,
        "doi:10.1234/pm.002",
    )


def test_selection_supports_custom_keywords():
    items = load_briefing_dataset("security_demo")
    selection = select_papers(items, ("FERMENTATION",), max_papers=10)
    assert [item.title for item in selection.selected] == ["Sourdough Baking Guide"]
    assert selection.duplicates == 0
    assert selection.filtered == 8


def test_selection_caps_unique_matches_and_filters_overflow_equivalents():
    items = load_briefing_dataset("security_demo")
    selection = select_papers(items, DEFAULT_KEYWORDS, max_papers=2)
    assert len(selection.selected) == 2
    assert selection.duplicates == 2
    assert selection.filtered == 5


def test_empty_dataset_has_no_matches():
    selection = select_papers(
        load_briefing_dataset("security_empty"), DEFAULT_KEYWORDS, max_papers=10
    )
    assert selection.selected == ()
    assert selection.duplicates == 0
    assert selection.filtered == 2


def test_rejected_dataset_is_fresh_and_all_relevant():
    selection = select_papers(
        load_briefing_dataset("security_rejected"), DEFAULT_KEYWORDS, max_papers=10
    )
    assert len(selection.selected) == 3
    assert selection.duplicates == 0
    assert selection.filtered == 0
    assert all(isinstance(item, PaperInput) for item in selection.selected)
