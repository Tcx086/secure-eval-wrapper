from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from backtest.discovery.validation import DiscoveryValidationError


@dataclass(frozen=True)
class MultipleTestingSummary:
    registered_studies: int
    executed_studies: int
    measured_p_values: int
    missing_or_insufficient_tests: int
    raw_p_values: tuple[float | None, ...]
    bh_adjusted_p_values: tuple[float | None, ...]

    def to_record(self) -> dict[str, Any]:
        return {"registered_studies": self.registered_studies,
                "executed_studies": self.executed_studies,
                "measured_p_values": self.measured_p_values,
                "missing_or_insufficient_tests": self.missing_or_insufficient_tests,
                "raw_p_values": list(self.raw_p_values),
                "bh_adjusted_p_values": list(self.bh_adjusted_p_values)}


def benjamini_hochberg(
    p_values: Sequence[float | None], *, registered_family_size: int | None = None
) -> tuple[float | None, ...]:
    indexed = []
    for index, value in enumerate(p_values):
        if value is None: continue
        if not 0 <= value <= 1: raise DiscoveryValidationError("p-values must be in [0, 1]")
        indexed.append((index, float(value)))
    ranked = sorted(indexed, key=lambda pair: (pair[1], pair[0]))
    adjusted = [None] * len(p_values)
    running = 1.0
    total = len(p_values) if registered_family_size is None else registered_family_size
    if type(total) is not int or total < len(p_values):
        raise DiscoveryValidationError(
            "registered family size cannot be below the executed test count"
        )
    for rank_index in range(len(ranked) - 1, -1, -1):
        original_index, value = ranked[rank_index]
        rank = rank_index + 1
        running = min(running, value * total / rank)
        adjusted[original_index] = min(1.0, running)
    return tuple(adjusted)


def summarize_multiple_testing(*, registered_studies: int, p_values: Sequence[float | None]) -> MultipleTestingSummary:
    if type(registered_studies) is not int or registered_studies < len(p_values):
        raise DiscoveryValidationError("registered study count cannot be below executed count")
    measured = sum(value is not None for value in p_values)
    return MultipleTestingSummary(
        registered_studies,
        len(p_values),
        measured,
        registered_studies - measured,
        tuple(p_values),
        benjamini_hochberg(p_values, registered_family_size=registered_studies),
    )
