from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable

import numpy as np

from backtest.discovery.validation import DiscoveryValidationError


def finite_values(values: Iterable[float | None]) -> tuple[np.ndarray, int]:
    present: list[float] = []
    missing = 0
    for value in values:
        if value is None:
            missing += 1
        elif type(value) not in (int, float) or not math.isfinite(float(value)):
            raise DiscoveryValidationError("statistics require finite numeric values or explicit missing values")
        else:
            present.append(float(value))
    return np.asarray(present, dtype=np.float64), missing


@dataclass(frozen=True)
class DistributionSummary:
    n: int
    mean: float | None
    median: float | None
    standard_deviation: float | None
    minimum: float | None
    maximum: float | None
    quantiles: dict[str, float]
    positive_fraction: float | None
    missing_count: int
    state: str

    def to_record(self) -> dict[str, Any]:
        return {"n": self.n, "mean": self.mean, "median": self.median,
                "standard_deviation": self.standard_deviation, "minimum": self.minimum,
                "maximum": self.maximum, "quantiles": dict(self.quantiles),
                "positive_fraction": self.positive_fraction, "missing_count": self.missing_count,
                "state": self.state}


def distribution_summary(values: Iterable[float | None], *, minimum_samples: int = 1) -> DistributionSummary:
    if type(minimum_samples) is not int or minimum_samples <= 0:
        raise DiscoveryValidationError("minimum_samples must be a positive integer")
    array, missing = finite_values(values)
    n = len(array)
    if not n:
        return DistributionSummary(0, None, None, None, None, None, {}, None, missing, "INSUFFICIENT_DATA")
    q = np.quantile(array, [0.05, 0.25, 0.5, 0.75, 0.95])
    return DistributionSummary(
        n=n, mean=float(np.mean(array)), median=float(np.median(array)),
        standard_deviation=float(np.std(array, ddof=1)) if n > 1 else 0.0,
        minimum=float(np.min(array)), maximum=float(np.max(array)),
        quantiles={name: float(value) for name, value in zip(("0.05", "0.25", "0.50", "0.75", "0.95"), q)},
        positive_fraction=float(np.mean(array > 0)), missing_count=missing,
        state="ADEQUATE" if n >= minimum_samples else "INSUFFICIENT_DATA",
    )
