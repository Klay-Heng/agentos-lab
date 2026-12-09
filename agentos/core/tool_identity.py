"""Canonical tool payload hashing, independent of governance and shared models."""

import hashlib
import json


def tool_request_digest(tool_name: str, arguments: dict) -> str:
    payload = {"tool_name": tool_name, "arguments": arguments}
    encoded = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
