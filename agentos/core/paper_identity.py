"""Pure identity-v1 rules shared by request validation and Memory processing."""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

PAPER_ITEM_KEY_MAX_LENGTH = 4096
_TRACKING = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "gclid",
        "fbclid",
    }
)


@dataclass(frozen=True)
class PaperIdentity:
    kind: Literal["doi", "url", "content"]
    normalized_identity: str

    @property
    def item_key(self) -> str:
        value = f"{self.kind}:{self.normalized_identity}"
        if len(value) > PAPER_ITEM_KEY_MAX_LENGTH:
            raise ValueError("Paper identity exceeds the supported length")
        return value


def normalize_paper_identity(
    *, title: str, abstract: str | None, doi: str | None, url: str | None
) -> PaperIdentity:
    # Validate every supplied identifier, even when a higher-priority one wins.
    normalized_url = _normalize_url(url) if url is not None else None
    if doi is not None:
        doi = doi.strip()
        # urlsplit silently removes CR/LF/TAB; rejecting before parsing prevents
        # malformed identifiers from becoming another paper's valid identity.
        _reject_doi_controls(doi)
        if re.match(r"^https?://(?:dx\.)?doi\.org/", doi, flags=re.IGNORECASE):
            doi = unquote(urlsplit(doi).path[1:], errors="strict")
        else:
            doi = re.sub(r"^doi:\s*", "", doi, flags=re.IGNORECASE)
        _reject_doi_controls(doi)
        doi = doi.strip().lower()
        if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
            raise ValueError("Invalid DOI identity")
        identity = PaperIdentity("doi", doi)
    elif normalized_url is not None:
        identity = PaperIdentity("url", normalized_url)
    else:
        content = {
            "title": _normalize_text(title),
            "abstract": _normalize_text(abstract or ""),
        }
        canonical = json.dumps(
            content,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        identity = PaperIdentity(
            "content", hashlib.sha256(canonical.encode()).hexdigest()
        )
    _ = identity.item_key
    return identity


def _normalize_url(url: str) -> str:
    # AnyHttpUrl has already normalized scheme, IDNA host and default port.
    parts = urlsplit(url)
    if "@" in parts.netloc:
        raise ValueError("Paper URL must not contain user information")
    try:
        query = urlencode(
            [
                (key, value)
                for key, value in parse_qsl(
                    parts.query, keep_blank_values=True, errors="strict"
                )
                if key.lower() not in _TRACKING
            ]
        )
    except UnicodeDecodeError as exc:
        raise ValueError("Paper URL query must contain valid UTF-8") from exc
    normalized = urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
    _ = PaperIdentity("url", normalized).item_key
    return normalized


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


def _reject_doi_controls(value: str) -> None:
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError("DOI identity must not contain control characters")
