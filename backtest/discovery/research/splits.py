from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Sequence

from backtest.discovery.validation import DiscoveryValidationError, utc_datetime, utc_text


class SplitPolicy(str, Enum):
    FIXED_BOUNDARY = "FIXED_BOUNDARY"
    FRACTIONAL_TIME_SPLIT = "FRACTIONAL_TIME_SPLIT"
    ROLLING_WALK_FORWARD = "ROLLING_WALK_FORWARD"


@dataclass(frozen=True)
class TimeSplit:
    train_start: str
    train_end: str
    validation_start: str
    validation_end: str
    ordinal: int = 0

    def to_record(self) -> dict[str, Any]:
        return {"train_start": self.train_start, "train_end": self.train_end,
                "validation_start": self.validation_start, "validation_end": self.validation_end,
                "ordinal": self.ordinal}


@dataclass(frozen=True)
class PurgeEmbargoContract:
    """Closed-feature/open-next-period split contract for forward outcomes."""

    forward_horizon_seconds: float
    embargo_seconds: float = 0.0

    def __post_init__(self) -> None:
        if self.forward_horizon_seconds <= 0:
            raise DiscoveryValidationError("forward_horizon_seconds must be positive")
        if self.embargo_seconds < 0:
            raise DiscoveryValidationError("embargo_seconds must be non-negative")

    def outcome_window_end(self, evaluation_time: str | datetime) -> datetime:
        return utc_datetime(evaluation_time, field="evaluation_time") + timedelta(
            seconds=self.forward_horizon_seconds
        )

    def to_record(self) -> dict[str, float | str]:
        return {
            "contract": "PURGED_CHRONOLOGICAL_V1",
            "forward_horizon_seconds": self.forward_horizon_seconds,
            "embargo_seconds": self.embargo_seconds,
            "boundary_semantics": "OUTCOME_WINDOW_END_STRICTLY_BEFORE_NEXT_PERIOD",
        }


def fixed_boundary(times: Sequence[str | datetime], boundary: str | datetime) -> tuple[tuple[int, ...], tuple[int, ...], TimeSplit]:
    if not times:
        raise DiscoveryValidationError("time split requires observations")
    parsed = [utc_datetime(value, field="time") for value in times]
    cut = utc_datetime(boundary, field="boundary")
    train = tuple(index for index, value in enumerate(parsed) if value < cut)
    validation = tuple(index for index, value in enumerate(parsed) if value >= cut)
    if not train or not validation:
        raise DiscoveryValidationError("fixed boundary must leave non-empty train and validation ranges")
    split = TimeSplit(utc_text(min(parsed[index] for index in train), field="train_start"),
                      utc_text(max(parsed[index] for index in train), field="train_end"),
                      utc_text(min(parsed[index] for index in validation), field="validation_start"),
                      utc_text(max(parsed[index] for index in validation), field="validation_end"))
    return train, validation, split


def purged_fixed_boundary(
    times: Sequence[str | datetime],
    boundary: str | datetime,
    *,
    contract: PurgeEmbargoContract,
) -> tuple[tuple[int, ...], tuple[int, ...], TimeSplit]:
    if not isinstance(contract, PurgeEmbargoContract):
        raise DiscoveryValidationError("purged split requires a PurgeEmbargoContract")
    if not times:
        raise DiscoveryValidationError("time split requires observations")
    parsed = [utc_datetime(value, field="time") for value in times]
    cut = utc_datetime(boundary, field="boundary")
    protected_start = cut - timedelta(seconds=contract.embargo_seconds)
    train = tuple(
        index
        for index, value in enumerate(parsed)
        if contract.outcome_window_end(value) < protected_start
    )
    validation = tuple(index for index, value in enumerate(parsed) if value >= cut)
    if not train or not validation:
        raise DiscoveryValidationError(
            "purged boundary must leave non-empty train and validation ranges"
        )
    split = TimeSplit(
        utc_text(min(parsed[index] for index in train), field="train_start"),
        utc_text(max(parsed[index] for index in train), field="train_end"),
        utc_text(min(parsed[index] for index in validation), field="validation_start"),
        utc_text(max(parsed[index] for index in validation), field="validation_end"),
    )
    return train, validation, split


def purged_train_validation_oos(
    times: Sequence[str | datetime],
    *,
    validation_start: str | datetime,
    oos_start: str | datetime,
    contract: PurgeEmbargoContract,
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    """Return disjoint indices with train/validation targets purged at both boundaries."""

    parsed = [utc_datetime(value, field="time") for value in times]
    validation_cut = utc_datetime(validation_start, field="validation_start")
    oos_cut = utc_datetime(oos_start, field="oos_start")
    if validation_cut >= oos_cut:
        raise DiscoveryValidationError("validation_start must precede oos_start")
    embargo = timedelta(seconds=contract.embargo_seconds)
    train = tuple(
        index
        for index, value in enumerate(parsed)
        if contract.outcome_window_end(value) < validation_cut - embargo
    )
    validation = tuple(
        index
        for index, value in enumerate(parsed)
        if value >= validation_cut
        and contract.outcome_window_end(value) < oos_cut - embargo
    )
    oos = tuple(index for index, value in enumerate(parsed) if value >= oos_cut)
    if not train or not validation or not oos:
        raise DiscoveryValidationError("purged train/validation/OOS split has an empty period")
    return train, validation, oos


def fractional_time_split(times: Sequence[str | datetime], train_fraction: float) -> tuple[tuple[int, ...], tuple[int, ...], TimeSplit]:
    if not 0 < train_fraction < 1:
        raise DiscoveryValidationError("train_fraction must be between zero and one")
    ordered = sorted(utc_datetime(value, field="time") for value in times)
    if len(ordered) < 2:
        raise DiscoveryValidationError("fractional split requires at least two timestamps")
    span = ordered[-1] - ordered[0]
    boundary = ordered[0] + timedelta(seconds=span.total_seconds() * train_fraction)
    return fixed_boundary(times, boundary)


def rolling_walk_forward(
    *, start: str | datetime, end: str | datetime, train_seconds: float,
    validation_seconds: float, step_seconds: float,
) -> tuple[TimeSplit, ...]:
    if min(train_seconds, validation_seconds, step_seconds) <= 0:
        raise DiscoveryValidationError("walk-forward durations must be positive")
    current = utc_datetime(start, field="start")
    limit = utc_datetime(end, field="end")
    splits: list[TimeSplit] = []
    ordinal = 0
    while current + timedelta(seconds=train_seconds + validation_seconds) <= limit:
        train_end = current + timedelta(seconds=train_seconds)
        validation_end = train_end + timedelta(seconds=validation_seconds)
        splits.append(TimeSplit(utc_text(current, field="train_start"), utc_text(train_end, field="train_end"),
                                utc_text(train_end, field="validation_start"), utc_text(validation_end, field="validation_end"), ordinal))
        ordinal += 1
        current += timedelta(seconds=step_seconds)
    if not splits:
        raise DiscoveryValidationError("walk-forward specification produces no splits")
    return tuple(splits)
