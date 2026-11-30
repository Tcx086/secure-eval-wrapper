from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

from backtest.discovery.validation import DiscoveryValidationError, utc_text, validate_semantic_id


def _returns(values: Sequence[float]) -> tuple[float, ...]:
    result = tuple(float(value) for value in values)
    if not result or any(not math.isfinite(value) for value in result):
        raise DiscoveryValidationError("forecast returns must be finite and non-empty")
    return result


def ewma_variance(returns: Sequence[float], *, decay: float, initial_variance: float) -> tuple[float, ...]:
    values = _returns(returns)
    if not 0 <= decay < 1:
        raise DiscoveryValidationError("EWMA decay must satisfy 0 <= lambda < 1")
    if not math.isfinite(initial_variance) or initial_variance < 0:
        raise DiscoveryValidationError("initial variance must be finite and non-negative")
    result = [float(initial_variance)]
    variance = float(initial_variance)
    for prior_return in values:
        variance = decay * variance + (1 - decay) * prior_return ** 2
        if not math.isfinite(variance) or variance < 0:
            raise DiscoveryValidationError("EWMA variance calculation is invalid")
        result.append(variance)
    return tuple(result)


def garch11_variance(
    returns: Sequence[float], *, omega: float, alpha: float, beta: float,
    initial_variance: float,
) -> tuple[float, ...]:
    values = _returns(returns)
    if any(not math.isfinite(value) or value < 0 for value in (omega, alpha, beta, initial_variance)):
        raise DiscoveryValidationError("GARCH parameters and initial variance must be finite and non-negative")
    variance = float(initial_variance)
    result = [variance]
    for prior_return in values:
        variance = omega + alpha * prior_return ** 2 + beta * variance
        if not math.isfinite(variance) or variance < 0:
            raise DiscoveryValidationError("GARCH variance calculation is invalid")
        result.append(variance)
    return tuple(result)


def garch_stationary(*, alpha: float, beta: float) -> bool:
    if alpha < 0 or beta < 0: raise DiscoveryValidationError("GARCH alpha/beta must be non-negative")
    return alpha + beta < 1


@dataclass(frozen=True)
class VolatilityForecastResult:
    underlying: str
    forecast_horizon_seconds: float
    fair_variance: float
    fair_volatility: float
    model_id: str
    model_version: str
    data_cutoff: str
    available_time: str
    assumption_manifest_id: str
    calibration_state: str
    lower_bound: float | None = None
    upper_bound: float | None = None

    def __post_init__(self) -> None:
        if self.forecast_horizon_seconds <= 0 or self.fair_variance < 0 or self.fair_volatility < 0:
            raise DiscoveryValidationError("forecast horizon/variance/volatility is invalid")
        if not math.isclose(self.fair_volatility ** 2, self.fair_variance, rel_tol=1e-10, abs_tol=1e-14):
            raise DiscoveryValidationError("fair volatility must equal sqrt(fair variance)")
        object.__setattr__(self, "data_cutoff", utc_text(self.data_cutoff, field="data_cutoff"))
        object.__setattr__(self, "available_time", utc_text(self.available_time, field="available_time"))
        validate_semantic_id(self.assumption_manifest_id, prefix="assumption-manifest", field="assumption_manifest_id")

    def to_record(self) -> dict[str, Any]:
        return self.__dict__.copy()
