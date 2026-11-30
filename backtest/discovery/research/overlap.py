from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Sequence

from backtest.discovery.validation import DiscoveryValidationError, utc_datetime


class OverlapPolicy(str, Enum):
    ALLOW_WITH_BLOCK_BOOTSTRAP = "ALLOW_WITH_BLOCK_BOOTSTRAP"
    NON_OVERLAPPING_ONLY = "NON_OVERLAPPING_ONLY"


@dataclass(frozen=True)
class OverlapDiagnostics:
    overlap_ratio: float
    effective_spacing_seconds: float | None
    nominal_sample_count: int
    non_overlapping_sample_count_estimate: int

    def to_record(self) -> dict[str, Any]:
        return {"overlap_ratio": self.overlap_ratio,
                "effective_spacing_seconds": self.effective_spacing_seconds,
                "nominal_sample_count": self.nominal_sample_count,
                "non_overlapping_sample_count_estimate": self.non_overlapping_sample_count_estimate}


def overlap_diagnostics(evaluation_times: Sequence[str | datetime], *, horizon_seconds: float) -> OverlapDiagnostics:
    if horizon_seconds <= 0:
        raise DiscoveryValidationError("horizon_seconds must be positive")
    times = sorted(utc_datetime(value, field="evaluation_time") for value in evaluation_times)
    n = len(times)
    if n < 2:
        return OverlapDiagnostics(0.0, None, n, n)
    gaps = [(right - left).total_seconds() for left, right in zip(times, times[1:])]
    overlapping = sum(gap < horizon_seconds for gap in gaps)
    selected = []
    last = None
    for value in times:
        if last is None or (value - last).total_seconds() >= horizon_seconds:
            selected.append(value)
            last = value
    return OverlapDiagnostics(overlapping / len(gaps), sum(gaps) / len(gaps), n, len(selected))


def non_overlapping_indices(evaluation_times: Sequence[str | datetime], *, horizon_seconds: float) -> tuple[int, ...]:
    indexed = sorted(enumerate(evaluation_times), key=lambda pair: utc_datetime(pair[1], field="evaluation_time"))
    result: list[int] = []
    last = None
    for index, value in indexed:
        current = utc_datetime(value, field="evaluation_time")
        if last is None or (current - last).total_seconds() >= horizon_seconds:
            result.append(index)
            last = current
    return tuple(result)
