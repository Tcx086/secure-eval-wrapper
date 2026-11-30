from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Sequence

import numpy as np

from backtest.discovery.validation import DiscoveryValidationError


class BootstrapMethod(str, Enum):
    IID_BOOTSTRAP = "IID_BOOTSTRAP"
    BLOCK_BOOTSTRAP = "BLOCK_BOOTSTRAP"


@dataclass(frozen=True)
class ConfidenceInterval:
    estimate: float
    lower: float
    upper: float
    confidence_level: float
    method: BootstrapMethod
    iterations: int
    random_seed: int
    block_length: int | None

    def to_record(self) -> dict[str, Any]:
        return {"estimate": self.estimate, "lower": self.lower, "upper": self.upper,
                "confidence_level": self.confidence_level, "method": self.method.value,
                "iterations": self.iterations, "random_seed": self.random_seed,
                "block_length": self.block_length}


def bootstrap_ci(
    values: Sequence[float], *, statistic: Callable[[np.ndarray], float] = np.mean,
    method: BootstrapMethod | str, iterations: int, random_seed: int,
    confidence_level: float = 0.95, block_length: int | None = None,
) -> ConfidenceInterval:
    selected = BootstrapMethod(method)
    data = np.asarray(values, dtype=np.float64)
    if not len(data) or not np.all(np.isfinite(data)):
        raise DiscoveryValidationError("bootstrap requires finite, non-empty samples")
    if type(iterations) is not int or iterations <= 0 or type(random_seed) is not int or random_seed < 0:
        raise DiscoveryValidationError("bootstrap iterations/seed are invalid")
    if not 0 < confidence_level < 1:
        raise DiscoveryValidationError("confidence_level must be between zero and one")
    if selected is BootstrapMethod.BLOCK_BOOTSTRAP and (type(block_length) is not int or not 1 <= block_length <= len(data)):
        raise DiscoveryValidationError("block bootstrap requires 1 <= block_length <= n")
    rng = np.random.default_rng(random_seed)
    samples = np.empty(iterations, dtype=np.float64)
    for index in range(iterations):
        if selected is BootstrapMethod.IID_BOOTSTRAP:
            resampled = data[rng.integers(0, len(data), size=len(data))]
        else:
            blocks: list[np.ndarray] = []
            while sum(len(value) for value in blocks) < len(data):
                start = int(rng.integers(0, len(data) - block_length + 1))
                blocks.append(data[start:start + block_length])
            resampled = np.concatenate(blocks)[:len(data)]
        samples[index] = statistic(resampled)
    if not np.all(np.isfinite(samples)):
        raise DiscoveryValidationError("bootstrap statistic produced non-finite output")
    tail = (1 - confidence_level) / 2
    return ConfidenceInterval(float(statistic(data)), float(np.quantile(samples, tail)),
                              float(np.quantile(samples, 1 - tail)), confidence_level,
                              selected, iterations, random_seed, block_length)


def bootstrap_group_difference(
    left: Sequence[float], right: Sequence[float], *, method: BootstrapMethod | str,
    iterations: int, random_seed: int, confidence_level: float = 0.95,
    block_length: int | None = None,
) -> ConfidenceInterval:
    selected = BootstrapMethod(method)
    left_array, right_array = np.asarray(left, dtype=float), np.asarray(right, dtype=float)
    if not len(left_array) or not len(right_array) or not np.all(np.isfinite(left_array)) or not np.all(np.isfinite(right_array)):
        raise DiscoveryValidationError("group bootstrap requires finite non-empty groups")
    if selected is BootstrapMethod.BLOCK_BOOTSTRAP and (
        type(block_length) is not int or block_length < 1 or block_length > min(len(left_array), len(right_array))
    ):
        raise DiscoveryValidationError("group block bootstrap has invalid block_length")
    if type(iterations) is not int or iterations <= 0 or type(random_seed) is not int or random_seed < 0:
        raise DiscoveryValidationError("group bootstrap iterations/seed are invalid")
    rng = np.random.default_rng(random_seed)

    def resample(data: np.ndarray) -> np.ndarray:
        if selected is BootstrapMethod.IID_BOOTSTRAP:
            return data[rng.integers(0, len(data), size=len(data))]
        pieces: list[np.ndarray] = []
        while sum(len(value) for value in pieces) < len(data):
            start = int(rng.integers(0, len(data) - block_length + 1))
            pieces.append(data[start:start + block_length])
        return np.concatenate(pieces)[:len(data)]

    samples = np.asarray([np.mean(resample(left_array)) - np.mean(resample(right_array)) for _ in range(iterations)])
    tail = (1 - confidence_level) / 2
    return ConfidenceInterval(float(np.mean(left_array) - np.mean(right_array)),
                              float(np.quantile(samples, tail)), float(np.quantile(samples, 1 - tail)),
                              confidence_level, selected, iterations, random_seed, block_length)
