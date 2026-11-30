from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Sequence

import numpy as np

from backtest.discovery.validation import DiscoveryValidationError


class BinningMethod(str, Enum):
    FIXED_EDGES = "FIXED_EDGES"
    TRAIN_FIT_QUANTILES = "TRAIN_FIT_QUANTILES"


@dataclass(frozen=True)
class FrozenBins:
    method: BinningMethod
    edges: tuple[float, ...]
    fitted_on: str

    def __post_init__(self) -> None:
        if len(self.edges) < 2 or any(not math.isfinite(value) for value in self.edges):
            raise DiscoveryValidationError("bin edges must contain at least two finite values")
        if any(right <= left for left, right in zip(self.edges, self.edges[1:])):
            raise DiscoveryValidationError("bin edges must be strictly increasing")

    def to_record(self) -> dict[str, Any]:
        return {"method": self.method.value, "edges": list(self.edges), "fitted_on": self.fitted_on}


def fit_bins(
    train_values: Sequence[float], *, method: BinningMethod | str,
    fixed_edges: Sequence[float] | None = None, quantile_count: int | None = None,
    fitted_on: str = "TRAIN",
) -> FrozenBins:
    selected = BinningMethod(method)
    if selected is BinningMethod.FIXED_EDGES:
        if fixed_edges is None:
            raise DiscoveryValidationError("FIXED_EDGES requires pre-registered edges")
        return FrozenBins(selected, tuple(float(value) for value in fixed_edges), fitted_on)
    if type(quantile_count) is not int or quantile_count < 2:
        raise DiscoveryValidationError("TRAIN_FIT_QUANTILES requires quantile_count >= 2")
    values = np.asarray(train_values, dtype=np.float64)
    if not len(values) or not np.all(np.isfinite(values)):
        raise DiscoveryValidationError("training bin fit requires finite values")
    edges = np.quantile(values, np.linspace(0, 1, quantile_count + 1))
    unique = tuple(float(value) for value in np.unique(edges))
    if len(unique) < 2:
        raise DiscoveryValidationError("training values do not support distinct quantile bins")
    return FrozenBins(selected, unique, fitted_on)


def assign_bins(values: Sequence[float], bins: FrozenBins) -> tuple[int | None, ...]:
    result: list[int | None] = []
    for value in values:
        if type(value) not in (int, float) or not math.isfinite(float(value)):
            raise DiscoveryValidationError("bin assignment requires finite values")
        if value < bins.edges[0] or value > bins.edges[-1]:
            result.append(None)
            continue
        index = int(np.searchsorted(bins.edges, value, side="right") - 1)
        result.append(min(index, len(bins.edges) - 2))
    return tuple(result)
