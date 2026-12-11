"""Canonical JSON for adapter responses, approval payloads, and the trace."""

import json
from datetime import date
from typing import Any


def encode_date(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"Cannot encode {type(value).__name__}.")


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=encode_date,
                      allow_nan=False)


def json_object(raw: str | bytes) -> dict[str, Any]:
    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON field: {key}")
            result[key] = value
        return result

    result = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object.")
    return result
