from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any


class CanonicalIdentityError(ValueError):
    """Raised when a value cannot be represented by the canonical JSON contract."""


def _canonical_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CanonicalIdentityError("canonical identity does not allow NaN or infinity")
        return value
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalIdentityError("canonical identity mapping keys must be strings")
            normalized[key] = _canonical_value(item)
        return normalized
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_canonical_value(item) for item in value]
    raise CanonicalIdentityError(
        f"unsupported canonical identity value: {type(value).__name__}"
    )


def canonical_json_bytes(payload: Any) -> bytes:
    """Return the single UTF-8 JSON representation used by Discovery Core."""

    normalized = _canonical_value(payload)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(payload: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def semantic_id(prefix: str, payload: Any) -> str:
    if not prefix or ":" in prefix:
        raise CanonicalIdentityError("semantic identity prefix must be non-empty and contain no colon")
    return f"{prefix}:{canonical_sha256(payload)}"
