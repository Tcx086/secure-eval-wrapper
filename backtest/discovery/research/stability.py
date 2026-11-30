from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping, Sequence

from backtest.discovery.validation import DiscoveryValidationError, utc_datetime

from .bootstrap import BootstrapMethod, ConfidenceInterval, bootstrap_ci
from .statistics import DistributionSummary, distribution_summary


@dataclass(frozen=True)
class StabilityObservation:
    value: float | None
    evaluation_time: str | datetime
    symbol: str | None = None
    venue: str | None = None
    market_type: str | None = None
    quality_regime: str | None = None
    regime_labels: Mapping[str, str] | None = None


@dataclass(frozen=True)
class StabilitySlice:
    dimension: str
    label: str
    summary: DistributionSummary
    uncertainty: ConfidenceInterval | None

    def to_record(self) -> dict[str, Any]:
        return {"dimension": self.dimension, "label": self.label,
                "summary": self.summary.to_record(),
                "uncertainty": None if self.uncertainty is None else self.uncertainty.to_record()}


def _label(row: StabilityObservation, dimension: str, calendar_block: str | None) -> str | None:
    if dimension == "symbol": return row.symbol
    if dimension == "venue": return row.venue
    if dimension == "market_type": return row.market_type
    if dimension == "quality_regime": return row.quality_regime
    if dimension == "calendar_time_block":
        value = utc_datetime(row.evaluation_time, field="evaluation_time")
        if calendar_block == "DAY": return value.date().isoformat()
        if calendar_block == "MONTH": return value.strftime("%Y-%m")
        raise DiscoveryValidationError("calendar block must be DAY or MONTH")
    if dimension.startswith("regime:"):
        return None if row.regime_labels is None else row.regime_labels.get(dimension.split(":", 1)[1])
    raise DiscoveryValidationError(f"unknown stability dimension={dimension!r}")


def analyze_stability(
    observations: Sequence[StabilityObservation], *, dimension: str,
    minimum_slice_samples: int, calendar_block: str | None = None,
    bootstrap_iterations: int = 0, random_seed: int = 0, block_length: int | None = None,
) -> tuple[StabilitySlice, ...]:
    groups: dict[str, list[float | None]] = {}
    for row in observations:
        label = _label(row, dimension, calendar_block)
        if label is not None:
            groups.setdefault(label, []).append(row.value)
    result = []
    for ordinal, (label, values) in enumerate(sorted(groups.items())):
        summary = distribution_summary(values, minimum_samples=minimum_slice_samples)
        interval = None
        present = [value for value in values if value is not None]
        if summary.state == "ADEQUATE" and bootstrap_iterations:
            interval = bootstrap_ci(present, method=BootstrapMethod.BLOCK_BOOTSTRAP if block_length else BootstrapMethod.IID_BOOTSTRAP,
                                    iterations=bootstrap_iterations, random_seed=random_seed + ordinal,
                                    block_length=block_length)
        result.append(StabilitySlice(dimension, label, summary, interval))
    return tuple(result)
