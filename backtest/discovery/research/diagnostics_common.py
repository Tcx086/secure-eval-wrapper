from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Sequence

import numpy as np

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, freeze_json, thaw_json


NUMERICAL_VARIANCE_TOLERANCE = 1e-14
EIGENVALUE_TOLERANCE = 1e-10


class DiagnosticStatus(str, Enum):
    MEASURED = "MEASURED"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    INSUFFICIENT_SERIES = "INSUFFICIENT_SERIES"
    UNDEFINED_CONSTANT_INPUT = "UNDEFINED_CONSTANT_INPUT"
    INVALID_ALIGNMENT = "INVALID_ALIGNMENT"
    CAUSALITY_VIOLATION = "CAUSALITY_VIOLATION"
    NUMERICAL_INVALID = "NUMERICAL_INVALID"
    NOT_ELIGIBLE_PRE_D7 = "NOT_ELIGIBLE_PRE_D7"


class MissingDataPolicy(str, Enum):
    STRICT_COMPLETE = "STRICT_COMPLETE"
    PAIRWISE_COMPLETE = "PAIRWISE_COMPLETE"


class CorrelationKind(str, Enum):
    PEARSON = "PEARSON"
    SPEARMAN = "SPEARMAN"


def immutable_mapping(value: Mapping[str, Any], *, field: str) -> Mapping[str, Any]:
    """Return a recursively frozen mapping using the Discovery Core JSON contract."""

    frozen = freeze_json(value, field=field)
    if not isinstance(frozen, Mapping):
        raise DiscoveryValidationError(f"{field} must be a mapping")
    return frozen


def optional_number(value: Any, *, field: str) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise DiscoveryValidationError(f"{field} must be finite numeric or null")
    return float(value)


def average_ranks(values: np.ndarray) -> np.ndarray:
    """Return one-based average ranks; exact ties receive their mean rank."""

    data = np.asarray(values, dtype=np.float64)
    if data.ndim != 1 or not len(data) or not np.all(np.isfinite(data)):
        raise DiscoveryValidationError("rank correlation requires a finite one-dimensional sample")
    order = np.argsort(data, kind="mergesort")
    ranks = np.empty(len(data), dtype=np.float64)
    start = 0
    while start < len(data):
        end = start + 1
        while end < len(data) and data[order[end]] == data[order[start]]:
            end += 1
        ranks[order[start:end]] = ((start + 1) + end) / 2.0
        start = end
    return ranks


@dataclass(frozen=True)
class CorrelationEstimate:
    estimate: float | None
    n_raw: int
    n_valid: int
    n_dropped: int
    drop_reason_counts: Mapping[str, int]
    status: DiagnosticStatus
    failure_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "drop_reason_counts",
            MappingProxyType(dict(sorted(self.drop_reason_counts.items()))),
        )

    def to_record(self) -> dict[str, Any]:
        return {
            "estimate": self.estimate,
            "n_raw": self.n_raw,
            "n_valid": self.n_valid,
            "n_dropped": self.n_dropped,
            "drop_reason_counts": dict(self.drop_reason_counts),
            "status": self.status.value,
            "failure_reason": self.failure_reason,
        }


def _finite_pairs(
    left: Sequence[float | None],
    right: Sequence[float | None],
    *,
    missing_data_policy: MissingDataPolicy | str,
) -> tuple[np.ndarray, np.ndarray, CorrelationEstimate | None, int, Mapping[str, int]]:
    if len(left) != len(right):
        raise DiscoveryValidationError("correlation inputs must have equal length")
    policy = MissingDataPolicy(missing_data_policy)
    valid_left: list[float] = []
    valid_right: list[float] = []
    reasons: dict[str, int] = {}
    for a, b in zip(left, right):
        if a is None or b is None:
            reasons["MISSING_PAIR"] = reasons.get("MISSING_PAIR", 0) + 1
            continue
        if type(a) not in (int, float) or type(b) not in (int, float):
            reasons["NON_NUMERIC_PAIR"] = reasons.get("NON_NUMERIC_PAIR", 0) + 1
            continue
        if not math.isfinite(float(a)) or not math.isfinite(float(b)):
            reasons["NONFINITE_PAIR"] = reasons.get("NONFINITE_PAIR", 0) + 1
            continue
        valid_left.append(float(a))
        valid_right.append(float(b))
    if reasons and policy is MissingDataPolicy.STRICT_COMPLETE:
        return (
            np.asarray([], dtype=np.float64),
            np.asarray([], dtype=np.float64),
            CorrelationEstimate(
                None,
                len(left),
                0,
                sum(reasons.values()),
                reasons,
                DiagnosticStatus.INSUFFICIENT_DATA,
                "STRICT_COMPLETE rejected incomplete or invalid pairs",
            ),
            len(left),
            reasons,
        )
    return (
        np.asarray(valid_left, dtype=np.float64),
        np.asarray(valid_right, dtype=np.float64),
        None,
        len(left),
        reasons,
    )


def correlation_estimate(
    left: Sequence[float | None],
    right: Sequence[float | None],
    *,
    kind: CorrelationKind | str,
    missing_data_policy: MissingDataPolicy | str = MissingDataPolicy.PAIRWISE_COMPLETE,
    minimum_samples: int = 3,
    variance_tolerance: float = NUMERICAL_VARIANCE_TOLERANCE,
) -> CorrelationEstimate:
    if type(minimum_samples) is not int or minimum_samples < 2:
        raise DiscoveryValidationError("minimum_samples must be an integer of at least two")
    if not math.isfinite(variance_tolerance) or variance_tolerance < 0:
        raise DiscoveryValidationError("variance_tolerance must be non-negative and finite")
    selected = CorrelationKind(kind)
    a, b, strict_failure, n_raw, reasons = _finite_pairs(
        left, right, missing_data_policy=missing_data_policy
    )
    if strict_failure is not None:
        return strict_failure
    n_valid = len(a)
    if n_valid < minimum_samples:
        return CorrelationEstimate(
            None,
            n_raw,
            n_valid,
            n_raw - n_valid,
            reasons,
            DiagnosticStatus.INSUFFICIENT_DATA,
            f"requires at least {minimum_samples} valid pairs",
        )
    if selected is CorrelationKind.SPEARMAN:
        a = average_ranks(a)
        b = average_ranks(b)
    a_centered = a - np.mean(a)
    b_centered = b - np.mean(b)
    a_energy = float(np.dot(a_centered, a_centered))
    b_energy = float(np.dot(b_centered, b_centered))
    if a_energy <= variance_tolerance or b_energy <= variance_tolerance:
        constant = "both inputs" if a_energy <= variance_tolerance and b_energy <= variance_tolerance else (
            "left input" if a_energy <= variance_tolerance else "right input"
        )
        return CorrelationEstimate(
            None,
            n_raw,
            n_valid,
            n_raw - n_valid,
            reasons,
            DiagnosticStatus.UNDEFINED_CONSTANT_INPUT,
            f"correlation is undefined because {constant} has zero or near-zero variance",
        )
    value = float(np.dot(a_centered, b_centered) / math.sqrt(a_energy * b_energy))
    value = float(np.clip(value, -1.0, 1.0))
    return CorrelationEstimate(
        value,
        n_raw,
        n_valid,
        n_raw - n_valid,
        reasons,
        DiagnosticStatus.MEASURED,
    )


@dataclass(frozen=True)
class CorrelationMatrix:
    labels: tuple[str, ...]
    values: tuple[tuple[float | None, ...], ...]
    sample_counts: tuple[tuple[int, ...], ...]
    kind: CorrelationKind
    status: DiagnosticStatus
    failure_reason: str | None = None
    matrix_id: str = ""

    def __post_init__(self) -> None:
        labels = tuple(self.labels)
        if len(labels) != len(set(labels)) or not labels:
            raise DiscoveryValidationError("correlation matrix labels must be unique and non-empty")
        n = len(labels)
        values = tuple(tuple(row) for row in self.values)
        counts = tuple(tuple(row) for row in self.sample_counts)
        if len(values) != n or any(len(row) != n for row in values):
            raise DiscoveryValidationError("correlation matrix must be square")
        if len(counts) != n or any(len(row) != n for row in counts):
            raise DiscoveryValidationError("sample-count matrix must be square")
        for row in values:
            for value in row:
                optional_number(value, field="matrix value")
                if value is not None and not -1.0 <= value <= 1.0:
                    raise DiscoveryValidationError("correlation matrix values must be in [-1, 1]")
        object.__setattr__(self, "labels", labels)
        object.__setattr__(self, "values", values)
        object.__setattr__(self, "sample_counts", counts)
        object.__setattr__(self, "kind", CorrelationKind(self.kind))
        payload = self.semantic_payload()
        expected = semantic_id("correlation-matrix", payload)
        if self.matrix_id and self.matrix_id != expected:
            raise DiscoveryValidationError("correlation matrix identity mismatch")
        object.__setattr__(self, "matrix_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "labels": list(self.labels),
            "values": [list(row) for row in self.values],
            "sample_counts": [list(row) for row in self.sample_counts],
            "kind": self.kind.value,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "matrix_id": self.matrix_id}


def correlation_matrix(
    rows: Sequence[Mapping[str, float | None]],
    *,
    labels: Sequence[str],
    kind: CorrelationKind | str,
    missing_data_policy: MissingDataPolicy | str = MissingDataPolicy.PAIRWISE_COMPLETE,
    minimum_samples: int = 3,
) -> CorrelationMatrix:
    ordered_labels = tuple(labels)
    if not ordered_labels or len(ordered_labels) != len(set(ordered_labels)):
        raise DiscoveryValidationError("matrix labels must be registered, unique, and non-empty")
    values: list[list[float | None]] = []
    counts: list[list[int]] = []
    measured_pairs = 0
    for left_label in ordered_labels:
        value_row: list[float | None] = []
        count_row: list[int] = []
        for right_label in ordered_labels:
            estimate = correlation_estimate(
                [row.get(left_label) for row in rows],
                [row.get(right_label) for row in rows],
                kind=kind,
                missing_data_policy=missing_data_policy,
                minimum_samples=minimum_samples,
            )
            value_row.append(estimate.estimate)
            count_row.append(estimate.n_valid)
            if left_label != right_label and estimate.status is DiagnosticStatus.MEASURED:
                measured_pairs += 1
        values.append(value_row)
        counts.append(count_row)
    status = DiagnosticStatus.MEASURED if measured_pairs else DiagnosticStatus.INSUFFICIENT_DATA
    reason = None if measured_pairs else "no off-diagonal pair had enough non-constant observations"
    return CorrelationMatrix(
        ordered_labels,
        tuple(tuple(row) for row in values),
        tuple(tuple(row) for row in counts),
        CorrelationKind(kind),
        status,
        reason,
    )


def thaw_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    thawed = thaw_json(value)
    if not isinstance(thawed, dict):
        raise DiscoveryValidationError("frozen evidence mapping did not thaw to a mapping")
    return thawed
