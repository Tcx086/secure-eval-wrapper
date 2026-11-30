from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Sequence

import numpy as np

from backtest.discovery.validation import DiscoveryValidationError, utc_datetime
from backtest.discovery.research.assumptions import AnnualizationConvention


SECONDS_PER_YEAR_365 = 365.0 * 24.0 * 60.0 * 60.0


def _prices(prices: Sequence[float]) -> np.ndarray:
    values = np.asarray(prices, dtype=np.float64)
    if len(values) < 2 or not np.all(np.isfinite(values)) or np.any(values <= 0):
        raise DiscoveryValidationError("log-return prices must contain at least two positive finite values")
    return values


def log_returns(prices: Sequence[float]) -> np.ndarray:
    values = _prices(prices)
    result = np.log(values[1:] / values[:-1])
    if not np.all(np.isfinite(result)):
        raise DiscoveryValidationError("log-return calculation produced non-finite output")
    return result


def realized_variance(prices: Sequence[float]) -> float:
    result = float(np.sum(np.square(log_returns(prices))))
    if not math.isfinite(result) or result < 0:
        raise DiscoveryValidationError("realized variance is invalid")
    return result


def realized_volatility(prices: Sequence[float]) -> float:
    return math.sqrt(realized_variance(prices))


def annualize_variance(
    variance: float, *, convention: AnnualizationConvention | str,
    observation_span_seconds: float | None = None, custom_factor: float | None = None,
) -> float:
    if not math.isfinite(variance) or variance < 0:
        raise DiscoveryValidationError("variance must be finite and non-negative")
    selected = AnnualizationConvention(convention)
    if selected is AnnualizationConvention.NONE:
        factor = 1.0
    elif selected in (AnnualizationConvention.DAYS_365, AnnualizationConvention.SECONDS_PER_YEAR_365):
        if observation_span_seconds is None or not math.isfinite(observation_span_seconds) or observation_span_seconds <= 0:
            raise DiscoveryValidationError("365-day annualization requires a positive observation span")
        factor = SECONDS_PER_YEAR_365 / observation_span_seconds
    else:
        if custom_factor is None or not math.isfinite(custom_factor) or custom_factor <= 0:
            raise DiscoveryValidationError("CUSTOM annualization requires a positive factor")
        factor = custom_factor
    result = variance * factor
    if not math.isfinite(result):
        raise DiscoveryValidationError("annualized variance overflow")
    return result


def sample_timed_prices(
    times: Sequence[str | datetime], prices: Sequence[float], *, interval_seconds: float,
    alignment: str = "LAST_AT_OR_BEFORE",
) -> tuple[tuple[str, ...], tuple[float, ...]]:
    if len(times) != len(prices) or not times:
        raise DiscoveryValidationError("timed prices require equal non-empty sequences")
    if not math.isfinite(interval_seconds) or interval_seconds <= 0:
        raise DiscoveryValidationError("sampling interval must be positive")
    if alignment not in {"LAST_AT_OR_BEFORE", "FIRST_AT_OR_AFTER"}:
        raise DiscoveryValidationError("unknown RV sampling alignment")
    pairs = sorted((utc_datetime(time, field="time"), float(price)) for time, price in zip(times, prices))
    _prices([value for _, value in pairs])
    start, end = pairs[0][0], pairs[-1][0]
    cursor = start
    output: list[tuple[datetime, float]] = []
    while cursor <= end:
        if alignment == "LAST_AT_OR_BEFORE":
            candidates = [pair for pair in pairs if pair[0] <= cursor]
            chosen = candidates[-1] if candidates else None
        else:
            candidates = [pair for pair in pairs if pair[0] >= cursor]
            chosen = candidates[0] if candidates else None
        if chosen is not None and (not output or chosen != output[-1]): output.append(chosen)
        cursor = datetime.fromtimestamp(cursor.timestamp() + interval_seconds, tz=timezone.utc)
    if len(output) < 2:
        raise DiscoveryValidationError("sampling policy produced fewer than two prices")
    return tuple(time.isoformat().replace("+00:00", "Z") for time, _ in output), tuple(value for _, value in output)
