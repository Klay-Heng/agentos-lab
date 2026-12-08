"""Frozen identity-v1 equivalences and meaningful differences, without network."""

import hashlib
import json

import pytest
from pydantic import ValidationError

from agentos.memory import normalize_paper
from agentos.models import CreateScheduleRequest, CreateTaskRequest, PaperInput


@pytest.mark.parametrize(
    "doi",
    [
        "10.1234/Example",
        " DOI: 10.1234/EXAMPLE ",
        "https://doi.org/10.1234/Example",
        "HTTP://DX.DOI.ORG/10.1234/EXAMPLE",
        "https://doi.org/10.1234/%45xample",
        "https://doi.org/10.1234/EXAMPLE?utm_source=demo#abstract",
    ],
)
def test_equivalent_doi_prefixes_and_case(doi):
    identity = normalize_paper(PaperInput(title="title", doi=doi))
    assert identity.kind == "doi"
    assert identity.normalized_identity == "10.1234/example"
    assert identity.item_key == "doi:10.1234/example"


@pytest.mark.parametrize("doi", ["invalid", "10.123/demo", "10.1234/has space", "doi:"])
def test_invalid_supplied_doi_does_not_silently_fall_back_to_url(doi):
    with pytest.raises(ValueError):
        normalize_paper(PaperInput(title="title", doi=doi, url="https://example.org"))


@pytest.mark.parametrize(
    "doi",
    [
        "https://doi.org/10.1234/foo\nbar",
        "https://doi.org/10.1234/foo\rbar",
        "https://doi.org/10.1234/foo\tbar",
        "10.1234/foo\x00bar",
        "https://doi.org/10.1234/foo%00bar",
        "https://doi.org/10.1234/foo%0Abar",
    ],
)
def test_doi_control_characters_cannot_be_silently_removed_or_decoded(doi):
    with pytest.raises(ValidationError, match="control characters"):
        PaperInput(title="title", doi=doi, url="https://example.org/valid")


def test_identity_priority_and_no_cross_kind_entity_merge():
    first = normalize_paper(
        PaperInput(title="A", doi="10.1234/a", url="https://example.org/a")
    )
    assert first.item_key == "doi:10.1234/a"
    assert normalize_paper(PaperInput(title="B", doi="10.1234/a")) == first
    assert normalize_paper(PaperInput(title="A", url="https://example.org/a")) != first


@pytest.mark.parametrize(
    "url",
    [
        "HTTPS://EXAMPLE.ORG:443/paper?id=7#abstract",
        "https://example.org/paper?utm_source=demo&id=7&fbclid=tracker",
        "https://example.org/paper?id=7&UTM_MEDIUM=email&gclid=x",
        "https://example.org/paper?id=7&utm_campaign=x&utm_term=y&utm_content=z",
    ],
)
def test_url_normalization_removes_only_documented_tracking(url):
    identity = normalize_paper(PaperInput(title="A", url=url))
    assert identity.item_key == "url:https://example.org/paper?id=7"
    assert identity.normalized_identity == "https://example.org/paper?id=7"


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/paper?id=7",
        "https://example.org/Paper?id=7",
        "https://example.org/paper?id=8",
        "https://example.org/paper/?id=7",
        "https://example.org/paper?id=7&version=2",
        "https://example.org/paper?id=7&utm_id=9",
        "https://example.org:444/paper?id=7",
    ],
)
def test_url_preserves_meaningful_scheme_path_and_query(url):
    base = normalize_paper(PaperInput(title="A", url="https://example.org/paper?id=7"))
    assert normalize_paper(PaperInput(title="A", url=url)) != base


def test_query_repetition_order_blanks_and_ipv6_are_retained():
    identity = normalize_paper(
        PaperInput(title="A", url="https://[::1]:8443/p?a=2&a=1&blank=&utm_source=x")
    )
    assert identity.normalized_identity == "https://[::1]:8443/p?a=2&a=1&blank="


def test_content_uses_nfc_unicode_collapsed_whitespace_and_canonical_json():
    a = normalize_paper(PaperInput(title="Cafe\u0301  论文", abstract="one\n two"))
    b = normalize_paper(PaperInput(title="Café\t论文", abstract="one two"))
    canonical = json.dumps(
        {"title": "Café 论文", "abstract": "one two"},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert a == b
    assert a.item_key == f"content:{expected}"
    assert a.kind == "content" and a.normalized_identity == expected
    assert normalize_paper(PaperInput(title="Café 论文", abstract="changed")) != a
    assert normalize_paper(PaperInput(title="café 论文", abstract="one two")) != a


def test_missing_abstract_equals_empty_canonical_abstract():
    identity = normalize_paper(PaperInput(title="A"))
    canonical = '{"abstract":"","title":"A"}'
    assert (
        identity.normalized_identity == hashlib.sha256(canonical.encode()).hexdigest()
    )


def test_overlong_normalized_url_is_rejected_before_storage():
    with pytest.raises(ValidationError):
        normalize_paper(PaperInput(title="A", url="https://example.org/" + "a" * 4096))


@pytest.mark.parametrize("query", ["%FF", "%FE"])
def test_invalid_utf8_query_is_rejected_instead_of_lossy_identity_merge(query):
    with pytest.raises(ValueError):
        normalize_paper(PaperInput(title="A", url=f"https://example.org/?id={query}"))


@pytest.mark.parametrize(
    "url",
    [
        "https://reader:private-password@example.org/paper",
        "https://reader@example.org/paper",
        "https://:private-password@example.org/paper",
        "https://%72eader:private-password@example.org/paper",
    ],
)
@pytest.mark.parametrize("doi", [None, "10.1234/valid"])
def test_url_user_information_is_rejected_even_when_doi_has_priority(url, doi):
    with pytest.raises(ValidationError, match="must not contain user information"):
        PaperInput(title="A", url=url, doi=doi)


@pytest.mark.parametrize(
    "invalid",
    [
        {"title": "bad", "doi": "invalid"},
        {"title": "bad", "doi": "https://doi.org/10.1234/foo\nbar"},
        {"title": "bad", "url": "https://example.org/?id=%FF"},
        {"title": "bad", "doi": "10.1234/valid", "url": "https://example.org/?id=%FF"},
        {"title": "bad", "url": "https://example.org/" + "a" * 4096},
        {"title": "bad", "url": "https://reader:private-password@example.org/paper"},
    ],
)
def test_task_and_schedule_templates_share_whole_batch_identity_validation(invalid):
    from datetime import UTC, datetime

    task_request = {
        "task_type": "demo_memory",
        "input": {"items": [{"title": "valid"}, invalid]},
    }
    with pytest.raises(ValidationError):
        CreateTaskRequest.model_validate(task_request)
    with pytest.raises(ValidationError):
        CreateScheduleRequest(
            task_request=task_request,
            interval_seconds=10,
            start_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
