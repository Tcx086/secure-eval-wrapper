from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any


SCHEMA_VERSION = 1
SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
GIT_OBJECT_PATTERN = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
SEMANTIC_ID_PATTERN = re.compile(r"^(?P<prefix>[a-z][a-z0-9-]*):(?P<digest>[0-9a-fA-F]{64})$")


class DiscoveryValidationError(ValueError):
    """Raised when Discovery Core provenance is incomplete or malformed."""


class IdentityConflictError(DiscoveryValidationError):
    """Raised when one semantic identity is associated with conflicting content."""


class JournalIntegrityError(DiscoveryValidationError):
    """Raised when an append-only journal is malformed or its hash chain is broken."""


def validate_schema_version(value: Any) -> int:
    if type(value) is not int or value != SCHEMA_VERSION:
        raise DiscoveryValidationError(
            f"unsupported Discovery Core schema_version={value!r}; expected {SCHEMA_VERSION}"
        )
    return value


def require_text(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DiscoveryValidationError(f"{field} must be a non-empty string")
    return value


def require_optional_text(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    return require_text(value, field=field)


def validate_sha256(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or SHA256_PATTERN.fullmatch(value) is None:
        raise DiscoveryValidationError(f"{field} must be a 64-character SHA256 hex digest")
    return value.lower()


def validate_git_object_id(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or GIT_OBJECT_PATTERN.fullmatch(value) is None:
        raise DiscoveryValidationError(f"{field} must be a 40- or 64-character Git object ID")
    return value.lower()


def validate_semantic_id(value: Any, *, prefix: str | None = None, field: str) -> str:
    if not isinstance(value, str):
        raise DiscoveryValidationError(f"{field} must be a semantic identity string")
    match = SEMANTIC_ID_PATTERN.fullmatch(value)
    if match is None:
        raise DiscoveryValidationError(f"{field} has malformed semantic identity")
    if prefix is not None and match.group("prefix") != prefix:
        raise DiscoveryValidationError(
            f"{field} must use the {prefix!r} semantic identity prefix"
        )
    return f"{match.group('prefix')}:{match.group('digest').lower()}"


def utc_datetime(value: Any, *, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise DiscoveryValidationError(f"{field} is not a valid ISO-8601 timestamp") from exc
    else:
        raise DiscoveryValidationError(f"{field} must be a timezone-aware timestamp")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise DiscoveryValidationError(f"{field} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def utc_text(value: Any, *, field: str) -> str:
    return utc_datetime(value, field=field).isoformat().replace("+00:00", "Z")


def optional_utc_text(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    return utc_text(value, field=field)


def validate_time_range(start: Any, end: Any, *, prefix: str = "time_range") -> tuple[str, str]:
    normalized_start = utc_text(start, field=f"{prefix}.start")
    normalized_end = utc_text(end, field=f"{prefix}.end")
    if utc_datetime(normalized_end, field=f"{prefix}.end") < utc_datetime(
        normalized_start, field=f"{prefix}.start"
    ):
        raise DiscoveryValidationError(f"{prefix}.end must not be before {prefix}.start")
    return normalized_start, normalized_end


def unique_text_tuple(
    values: Any,
    *,
    field: str,
    allow_empty: bool = False,
    sort_values: bool = True,
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise DiscoveryValidationError(f"{field} must be a sequence of strings")
    normalized = tuple(require_text(value, field=f"{field}[]") for value in values)
    if not allow_empty and not normalized:
        raise DiscoveryValidationError(f"{field} must not be empty")
    if len(normalized) != len(set(normalized)):
        raise DiscoveryValidationError(f"{field} must not contain duplicates")
    return tuple(sorted(normalized)) if sort_values else normalized


def freeze_json(value: Any, *, field: str) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        from math import isfinite

        if not isfinite(value):
            raise DiscoveryValidationError(f"{field} does not allow NaN or infinity")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                raise DiscoveryValidationError(f"{field} mapping keys must be non-empty strings")
            frozen[key] = freeze_json(item, field=f"{field}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return tuple(freeze_json(item, field=f"{field}[]") for item in value)
    raise DiscoveryValidationError(f"{field} contains unsupported value {type(value).__name__}")


def thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(item) for item in value]
    return value


def require_mapping(value: Any, *, field: str, allow_empty: bool = False) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise DiscoveryValidationError(f"{field} must be a mapping")
    frozen = freeze_json(value, field=field)
    if not allow_empty and not frozen:
        raise DiscoveryValidationError(f"{field} must not be empty")
    return frozen
