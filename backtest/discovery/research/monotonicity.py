from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

import numpy as np

from backtest.discovery.validation import DiscoveryValidationError


class MonotonicityClassification(str, Enum):
    INCREASING = "INCREASING"
    DECREASING = "DECREASING"
    NON_MONOTONIC = "NON_MONOTONIC"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


@dataclass(frozen=True)
class MonotonicityResult:
    bin_means: tuple[float | None, ...]
    bin_medians: tuple[float | None, ...]
    sample_counts: tuple[int, ...]
    spearman_rank: float | None
    adjacent_direction_consistency: float | None
    classification: MonotonicityClassification

    def to_record(self) -> dict[str, Any]:
        return {"bin_means": list(self.bin_means), "bin_medians": list(self.bin_medians),
                "sample_counts": list(self.sample_counts), "spearman_rank": self.spearman_rank,
                "adjacent_direction_consistency": self.adjacent_direction_consistency,
                "classification": self.classification.value}


def diagnose_monotonicity(
    bin_outcomes: Mapping[int, Sequence[float]], *, minimum_per_bin: int,
    expected_bins: int | None = None,
) -> MonotonicityResult:
    if type(minimum_per_bin) is not int or minimum_per_bin <= 0:
        raise DiscoveryValidationError("minimum_per_bin must be positive")
    count = expected_bins if expected_bins is not None else (max(bin_outcomes, default=-1) + 1)
    means: list[float | None] = []
    medians: list[float | None] = []
    counts: list[int] = []
    for index in range(count):
        values = np.asarray(bin_outcomes.get(index, ()), dtype=np.float64)
        if not np.all(np.isfinite(values)):
            raise DiscoveryValidationError("monotonicity outcomes must be finite")
        counts.append(len(values))
        means.append(float(np.mean(values)) if len(values) else None)
        medians.append(float(np.median(values)) if len(values) else None)
    if count < 2 or any(value < minimum_per_bin for value in counts):
        return MonotonicityResult(tuple(means), tuple(medians), tuple(counts), None, None, MonotonicityClassification.INSUFFICIENT_DATA)
    mean_array = np.asarray(means, dtype=np.float64)
    order = np.arange(count, dtype=np.float64)
    order_indices = np.argsort(mean_array, kind="stable")
    mean_ranks = np.empty(count, dtype=float)
    cursor = 0
    while cursor < count:
        end = cursor + 1
        while end < count and mean_array[order_indices[end]] == mean_array[order_indices[cursor]]:
            end += 1
        mean_ranks[order_indices[cursor:end]] = (cursor + end - 1) / 2
        cursor = end
    rank = float(np.corrcoef(order, mean_ranks)[0, 1])
    differences = np.diff(mean_array)
    increasing = float(np.mean(differences >= 0))
    decreasing = float(np.mean(differences <= 0))
    if np.all(differences >= 0) and np.any(differences > 0):
        classification = MonotonicityClassification.INCREASING
        consistency = increasing
    elif np.all(differences <= 0) and np.any(differences < 0):
        classification = MonotonicityClassification.DECREASING
        consistency = decreasing
    else:
        classification = MonotonicityClassification.NON_MONOTONIC
        consistency = max(increasing, decreasing)
    return MonotonicityResult(tuple(means), tuple(medians), tuple(counts), rank, consistency, classification)
