"""Shared query parameter types that reject coerced values before storage.

Repositories validate their own arguments with strict Pydantic types and raise
ValidationError for anything else, which would surface as a 500. Declaring the
same bounds here turns those inputs into a 422 at the HTTP boundary.
"""

import re
from functools import partial
from typing import Annotated

from fastapi import Query
from pydantic import BeforeValidator

_DIGITS = re.compile(r"[0-9]+")


def reject_coercion(value: object, *, name: str) -> object:
    # Query values always arrive as text; only plain decimal integers are accepted.
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, str) and not _DIGITS.fullmatch(value):
        raise ValueError(f"{name} must be an integer")
    return value


ListLimit = Annotated[
    int,
    Query(ge=1, le=100, description="Maximum number of records, 1 to 100."),
    BeforeValidator(partial(reject_coercion, name="limit")),
]

AuditAfterSeq = Annotated[
    int,
    Query(
        ge=0,
        le=9223372036854775807,
        description=(
            "Cursor from the previous page's next_after_seq; 0 starts at the beginning."
        ),
    ),
    BeforeValidator(partial(reject_coercion, name="after_seq")),
]
