"""Shared query parameter types that reject coerced values before storage.

Repositories validate their own arguments with strict Pydantic types and raise
ValidationError for anything else, which would surface as a 500. Declaring the
same bounds here turns those inputs into a 422 at the HTTP boundary.
"""

import re
from typing import Annotated

from fastapi import Query
from pydantic import BeforeValidator

_DIGITS = re.compile(r"[0-9]+")


def _reject_coercion(value: object) -> object:
    # Query values always arrive as text; only plain decimal integers are accepted.
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("limit must be an integer")
    if isinstance(value, str) and not _DIGITS.fullmatch(value):
        raise ValueError("limit must be an integer")
    return value


ListLimit = Annotated[
    int,
    Query(ge=1, le=100, description="Maximum number of records, 1 to 100."),
    BeforeValidator(_reject_coercion),
]
