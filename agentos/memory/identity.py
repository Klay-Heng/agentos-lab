"""Typed Memory entry point for the shared identity-v1 normalization rules."""

from agentos.core.paper_identity import PaperIdentity, normalize_paper_identity
from agentos.models import PaperInput


def normalize_paper(item: PaperInput) -> PaperIdentity:
    return normalize_paper_identity(
        title=item.title,
        abstract=item.abstract,
        doi=item.doi,
        url=str(item.url) if item.url is not None else None,
    )
