from __future__ import annotations

import base64
import re
from pathlib import Path

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, require_text


NORMALIZED_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9._:/-]{0,127}$")


def validate_normalized_symbol(value: object) -> str:
    symbol = require_text(value, field="symbol")
    if symbol != symbol.strip().upper() or NORMALIZED_SYMBOL.fullmatch(symbol) is None:
        raise DiscoveryValidationError(
            "symbol must be an uppercase normalized market symbol using only A-Z, 0-9, '.', '_', ':', '/', or '-'"
        )
    return symbol


def instrument_identity(
    *, venue: str, market_type: str, symbol: str, instrument_id: str
) -> str:
    """Identify a venue instrument without relying on its display symbol alone."""

    return semantic_id(
        "instrument",
        {
            "schema_version": 1,
            "venue": venue,
            "market_type": market_type,
            "symbol": validate_normalized_symbol(symbol),
            "instrument_id": require_text(instrument_id, field="instrument_id"),
        },
    )


def safe_partition_value(value: object) -> str:
    """Return a reversible, single-segment base64url encoding."""

    text = require_text(value, field="partition value")
    encoded = base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")
    return f"v1-{encoded}"


def resolve_relative_path(root: Path, relative_path: object) -> Path:
    """Resolve a catalog path beneath root and reject absolute/traversal paths."""

    root_path = Path(root).resolve()
    if not isinstance(relative_path, str) or not relative_path:
        raise DiscoveryValidationError("relative_path must be a non-empty string")
    candidate = Path(relative_path)
    if candidate.is_absolute() or candidate.drive or any(part == ".." for part in candidate.parts):
        raise DiscoveryValidationError("relative_path must not be absolute or contain '..'")
    resolved = (root_path / candidate).resolve()
    try:
        resolved.relative_to(root_path)
    except ValueError as exc:
        raise DiscoveryValidationError("relative_path escapes the configured landing root") from exc
    return resolved
