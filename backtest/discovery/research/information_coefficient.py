from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Sequence

import numpy as np

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    require_text,
    thaw_json,
    unique_text_tuple,
    utc_datetime,
    utc_text,
    validate_semantic_id,
)

from .bootstrap import BootstrapMethod
from .diagnostics_common import (
    CorrelationKind,
    DiagnosticStatus,
    MissingDataPolicy,
    correlation_estimate,
    immutable_mapping,
    optional_number,
)
from .overlap import overlap_diagnostics


class InformationCoefficientType(str, Enum):
    PEARSON = "PEARSON"
    SPEARMAN = "SPEARMAN"


@dataclass(frozen=True)
class AlignedICObservation:
    feature_evaluation_time: str
    outcome_evaluation_time: str
    feature_available_time: str
    outcome_window_end: str
    feature_value: float | None
    outcome_value: float | None
    feature_received_time: str | None = None
    asset: str | None = None
    venue: str | None = None
    regime: str | None = None
    observation_key: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "feature_evaluation_time",
            "outcome_evaluation_time",
            "feature_available_time",
            "outcome_window_end",
        ):
            object.__setattr__(self, name, utc_text(getattr(self, name), field=name))
        if self.feature_received_time is not None:
            object.__setattr__(
                self,
                "feature_received_time",
                utc_text(self.feature_received_time, field="feature_received_time"),
            )
        optional_number(self.feature_value, field="feature_value")
        optional_number(self.outcome_value, field="outcome_value")


@dataclass(frozen=True)
class CorrelationConfidencePolicy:
    method: BootstrapMethod | str = BootstrapMethod.BLOCK_BOOTSTRAP
    iterations: int = 500
    random_seed: int = 0
    confidence_level: float = 0.95
    block_length: int | None = 5

    def __post_init__(self) -> None:
        object.__setattr__(self, "method", BootstrapMethod(self.method))
        if type(self.iterations) is not int or self.iterations < 0:
            raise DiscoveryValidationError("confidence iterations must be a non-negative integer")
        if type(self.random_seed) is not int or self.random_seed < 0:
            raise DiscoveryValidationError("confidence random_seed must be non-negative")
        if not 0 < self.confidence_level < 1:
            raise DiscoveryValidationError("confidence_level must be between zero and one")
        if self.method is BootstrapMethod.BLOCK_BOOTSTRAP and self.iterations:
            if type(self.block_length) is not int or self.block_length < 1:
                raise DiscoveryValidationError("block confidence policy requires a positive block_length")

    def to_record(self) -> dict[str, Any]:
        return {
            "method": self.method.value,
            "iterations": self.iterations,
            "random_seed": self.random_seed,
            "confidence_level": self.confidence_level,
            "block_length": self.block_length,
        }


@dataclass(frozen=True)
class FixedWindowPolicy:
    duration_seconds: float
    minimum_samples: int = 3
    overlap_seconds: float = 0.0
    anchor_time: str | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.duration_seconds) or self.duration_seconds <= 0:
            raise DiscoveryValidationError("window duration must be positive and finite")
        if type(self.minimum_samples) is not int or self.minimum_samples < 2:
            raise DiscoveryValidationError("window minimum_samples must be at least two")
        if not math.isfinite(self.overlap_seconds) or not 0 <= self.overlap_seconds < self.duration_seconds:
            raise DiscoveryValidationError("window overlap must be in [0, duration)")
        if self.anchor_time is not None:
            object.__setattr__(self, "anchor_time", utc_text(self.anchor_time, field="anchor_time"))

    def to_record(self) -> dict[str, Any]:
        return {
            "kind": "FIXED_DURATION",
            "duration_seconds": self.duration_seconds,
            "minimum_samples": self.minimum_samples,
            "overlap_seconds": self.overlap_seconds,
            "anchor_time": self.anchor_time,
        }


@dataclass(frozen=True)
class HorizonSpec:
    name: str
    horizons_seconds: tuple[float, ...] | Sequence[float]
    horizon_spec_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", require_text(self.name, field="name"))
        horizons = tuple(float(value) for value in self.horizons_seconds)
        if not horizons or any(not math.isfinite(value) or value <= 0 for value in horizons):
            raise DiscoveryValidationError("registered horizons must be positive and finite")
        if len(horizons) != len(set(horizons)):
            raise DiscoveryValidationError("registered horizons must not contain duplicates")
        object.__setattr__(self, "horizons_seconds", horizons)
        expected = semantic_id(
            "horizon-spec", {"name": self.name, "horizons_seconds": list(horizons)}
        )
        if self.horizon_spec_id and self.horizon_spec_id != expected:
            raise DiscoveryValidationError("horizon specification identity mismatch")
        object.__setattr__(self, "horizon_spec_id", expected)

    def to_record(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "horizons_seconds": list(self.horizons_seconds),
            "horizon_spec_id": self.horizon_spec_id,
        }


@dataclass(frozen=True)
class RegimeSpec:
    name: str
    labels: tuple[str, ...] | Sequence[str]
    construction_spec_id: str | None = None
    regime_spec_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", require_text(self.name, field="name"))
        labels = unique_text_tuple(self.labels, field="labels", sort_values=False)
        object.__setattr__(self, "labels", labels)
        if self.construction_spec_id is not None:
            validate_semantic_id(
                self.construction_spec_id,
                prefix="regime-construction-spec",
                field="construction_spec_id",
            )
        expected = semantic_id(
            "regime-spec",
            {
                "name": self.name,
                "labels": list(labels),
                "construction_spec_id": self.construction_spec_id,
            },
        )
        if self.regime_spec_id and self.regime_spec_id != expected:
            raise DiscoveryValidationError("regime specification identity mismatch")
        object.__setattr__(self, "regime_spec_id", expected)


@dataclass(frozen=True)
class InformationCoefficientConfig:
    feature_spec_id: str
    outcome_spec_id: str
    dataset_snapshot_ids: tuple[str, ...] | Sequence[str]
    ic_type: InformationCoefficientType | str
    horizon_seconds: float
    diagnostic_family_id: str
    comparison_count: int
    registered_dimensions: tuple[str, ...] | Sequence[str]
    code_identity: Mapping[str, Any]
    candidate_id: str | None = None
    grouping_policy: str = "TIME_SERIES"
    missing_data_policy: MissingDataPolicy | str = MissingDataPolicy.PAIRWISE_COMPLETE
    minimum_samples: int = 3
    block_policy: FixedWindowPolicy | None = None
    rolling_policy: FixedWindowPolicy | None = None
    confidence_policy: CorrelationConfidencePolicy = CorrelationConfidencePolicy()
    causal_clock: str = "AVAILABLE_TIME"
    study_manifest_id: str | None = None
    trial_id: str | None = None
    regime_spec_id: str | None = None
    asset: str | None = None
    venue: str | None = None
    config_identity: str = ""

    def __post_init__(self) -> None:
        for name in (
            "feature_spec_id",
            "outcome_spec_id",
            "diagnostic_family_id",
            "grouping_policy",
            "causal_clock",
        ):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        snapshots = unique_text_tuple(
            self.dataset_snapshot_ids, field="dataset_snapshot_ids", sort_values=True
        )
        dimensions = unique_text_tuple(
            self.registered_dimensions, field="registered_dimensions", sort_values=False
        )
        object.__setattr__(self, "dataset_snapshot_ids", snapshots)
        object.__setattr__(self, "registered_dimensions", dimensions)
        object.__setattr__(self, "ic_type", InformationCoefficientType(self.ic_type))
        object.__setattr__(self, "missing_data_policy", MissingDataPolicy(self.missing_data_policy))
        for snapshot_id in snapshots:
            validate_semantic_id(
                snapshot_id, prefix="dataset-snapshot", field="dataset_snapshot_ids[]"
            )
        if self.study_manifest_id is not None:
            validate_semantic_id(self.study_manifest_id, prefix="study", field="study_manifest_id")
        if self.trial_id is not None:
            validate_semantic_id(self.trial_id, prefix="trial", field="trial_id")
        if not math.isfinite(self.horizon_seconds) or self.horizon_seconds <= 0:
            raise DiscoveryValidationError("horizon_seconds must be positive and finite")
        if type(self.comparison_count) is not int or self.comparison_count < 1:
            raise DiscoveryValidationError("comparison_count must be a positive integer")
        if type(self.minimum_samples) is not int or self.minimum_samples < 2:
            raise DiscoveryValidationError("minimum_samples must be at least two")
        object.__setattr__(
            self, "code_identity", immutable_mapping(self.code_identity, field="code_identity")
        )
        expected = semantic_id("ic-config", self.semantic_payload())
        if self.config_identity and self.config_identity != expected:
            raise DiscoveryValidationError("IC config identity mismatch")
        object.__setattr__(self, "config_identity", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "feature_spec_id": self.feature_spec_id,
            "outcome_spec_id": self.outcome_spec_id,
            "dataset_snapshot_ids": list(self.dataset_snapshot_ids),
            "ic_type": self.ic_type.value,
            "horizon_seconds": self.horizon_seconds,
            "diagnostic_family_id": self.diagnostic_family_id,
            "comparison_count": self.comparison_count,
            "registered_dimensions": list(self.registered_dimensions),
            "candidate_id": self.candidate_id,
            "grouping_policy": self.grouping_policy,
            "missing_data_policy": self.missing_data_policy.value,
            "minimum_samples": self.minimum_samples,
            "block_policy": None if self.block_policy is None else self.block_policy.to_record(),
            "rolling_policy": None if self.rolling_policy is None else self.rolling_policy.to_record(),
            "confidence_policy": self.confidence_policy.to_record(),
            "causal_clock": self.causal_clock,
            "study_manifest_id": self.study_manifest_id,
            "trial_id": self.trial_id,
            "regime_spec_id": self.regime_spec_id,
            "asset": self.asset,
            "venue": self.venue,
            "code_identity": thaw_json(self.code_identity),
        }


@dataclass(frozen=True)
class ICConfidenceInterval:
    lower: float
    upper: float
    confidence_level: float
    method: str
    valid_resamples: int
    requested_resamples: int
    random_seed: int

    def to_record(self) -> dict[str, Any]:
        return {
            "lower": self.lower,
            "upper": self.upper,
            "confidence_level": self.confidence_level,
            "method": self.method,
            "valid_resamples": self.valid_resamples,
            "requested_resamples": self.requested_resamples,
            "random_seed": self.random_seed,
        }


@dataclass(frozen=True)
class ICWindowEstimate:
    window_start: str
    window_end: str
    n_raw: int
    n_valid: int
    estimate: float | None
    status: DiagnosticStatus
    failure_reason: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "window_start": self.window_start,
            "window_end": self.window_end,
            "n_raw": self.n_raw,
            "n_valid": self.n_valid,
            "estimate": self.estimate,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True)
class ICIRSummary:
    block_count: int
    block_duration_seconds: float | None
    block_overlap_seconds: float | None
    mean_ic: float | None
    sample_std_ic: float | None
    raw_icir: float | None
    status: DiagnosticStatus
    failure_reason: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "block_count": self.block_count,
            "block_duration_seconds": self.block_duration_seconds,
            "block_overlap_seconds": self.block_overlap_seconds,
            "mean_ic": self.mean_ic,
            "sample_std_ic": self.sample_std_ic,
            "raw_icir": self.raw_icir,
            "annualized": False,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True)
class InformationCoefficientEvidence:
    candidate_id: str | None
    feature_spec_id: str
    outcome_spec_id: str
    dataset_snapshot_ids: tuple[str, ...]
    evaluation_time_range: tuple[str, str] | None
    ic_type: InformationCoefficientType
    horizon_seconds: float
    grouping_policy: str
    block_policy: Mapping[str, Any] | None
    rolling_policy: Mapping[str, Any] | None
    n_raw: int
    n_valid: int
    n_dropped: int
    n_effective: int | None
    estimate: float | None
    confidence_interval: ICConfidenceInterval | None
    block_estimates: tuple[ICWindowEstimate, ...]
    rolling_estimates: tuple[ICWindowEstimate, ...]
    ic_mean: float | None
    ic_std: float | None
    icir: ICIRSummary
    overlap_metadata: Mapping[str, Any]
    missing_data_policy: MissingDataPolicy
    tie_policy: str
    drop_reason_counts: Mapping[str, int]
    regime_spec_id: str | None
    asset: str | None
    venue: str | None
    causal_clock: str
    diagnostic_family_id: str
    comparison_count: int
    registered_dimensions: tuple[str, ...]
    study_manifest_id: str | None
    trial_id: str | None
    code_identity: Mapping[str, Any]
    config_identity: str
    created_at: str
    status: DiagnosticStatus
    failure_reason: str | None = None
    evidence_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "created_at", utc_text(self.created_at, field="created_at"))
        for field in ("block_policy", "rolling_policy"):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, immutable_mapping(value, field=field))
        object.__setattr__(
            self, "overlap_metadata", immutable_mapping(self.overlap_metadata, field="overlap_metadata")
        )
        object.__setattr__(
            self,
            "drop_reason_counts",
            MappingProxyType(dict(sorted(self.drop_reason_counts.items()))),
        )
        object.__setattr__(
            self, "code_identity", immutable_mapping(self.code_identity, field="code_identity")
        )
        expected = semantic_id("ic-evidence", self.semantic_payload())
        if self.evidence_id and self.evidence_id != expected:
            raise DiscoveryValidationError("InformationCoefficientEvidence identity mismatch")
        object.__setattr__(self, "evidence_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "feature_spec_id": self.feature_spec_id,
            "outcome_spec_id": self.outcome_spec_id,
            "dataset_snapshot_ids": list(self.dataset_snapshot_ids),
            "evaluation_time_range": None
            if self.evaluation_time_range is None
            else list(self.evaluation_time_range),
            "ic_type": self.ic_type.value,
            "horizon_seconds": self.horizon_seconds,
            "grouping_policy": self.grouping_policy,
            "block_policy": None if self.block_policy is None else thaw_json(self.block_policy),
            "rolling_policy": None if self.rolling_policy is None else thaw_json(self.rolling_policy),
            "n_raw": self.n_raw,
            "n_valid": self.n_valid,
            "n_dropped": self.n_dropped,
            "n_effective": self.n_effective,
            "estimate": self.estimate,
            "confidence_interval": None
            if self.confidence_interval is None
            else self.confidence_interval.to_record(),
            "block_estimates": [value.to_record() for value in self.block_estimates],
            "rolling_estimates": [value.to_record() for value in self.rolling_estimates],
            "ic_mean": self.ic_mean,
            "ic_std": self.ic_std,
            "icir": self.icir.to_record(),
            "overlap_metadata": thaw_json(self.overlap_metadata),
            "missing_data_policy": self.missing_data_policy.value,
            "tie_policy": self.tie_policy,
            "drop_reason_counts": dict(self.drop_reason_counts),
            "regime_spec_id": self.regime_spec_id,
            "asset": self.asset,
            "venue": self.venue,
            "causal_clock": self.causal_clock,
            "diagnostic_family_id": self.diagnostic_family_id,
            "comparison_count": self.comparison_count,
            "registered_dimensions": list(self.registered_dimensions),
            "study_manifest_id": self.study_manifest_id,
            "trial_id": self.trial_id,
            "code_identity": thaw_json(self.code_identity),
            "config_identity": self.config_identity,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
        }

    def to_record(self) -> dict[str, Any]:
        return {
            **self.semantic_payload(),
            "evidence_id": self.evidence_id,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ConditionalICEvidence:
    regime_spec_id: str
    estimates: tuple[InformationCoefficientEvidence, ...]
    conditional_evidence_id: str = ""

    def __post_init__(self) -> None:
        expected = semantic_id(
            "conditional-ic",
            {
                "regime_spec_id": self.regime_spec_id,
                "evidence_ids": [value.evidence_id for value in self.estimates],
            },
        )
        if self.conditional_evidence_id and self.conditional_evidence_id != expected:
            raise DiscoveryValidationError("conditional IC identity mismatch")
        object.__setattr__(self, "conditional_evidence_id", expected)

    def to_record(self) -> dict[str, Any]:
        return {
            "conditional_evidence_id": self.conditional_evidence_id,
            "regime_spec_id": self.regime_spec_id,
            "estimates": [value.to_record() for value in self.estimates],
        }


@dataclass(frozen=True)
class ICDecayProfile:
    horizon_spec_id: str
    diagnostic_family_id: str
    estimates: tuple[InformationCoefficientEvidence, ...]
    profile_id: str = ""

    def __post_init__(self) -> None:
        expected = semantic_id(
            "ic-decay-profile",
            {
                "horizon_spec_id": self.horizon_spec_id,
                "diagnostic_family_id": self.diagnostic_family_id,
                "evidence_ids": [value.evidence_id for value in self.estimates],
            },
        )
        if self.profile_id and self.profile_id != expected:
            raise DiscoveryValidationError("IC decay profile identity mismatch")
        object.__setattr__(self, "profile_id", expected)

    def to_record(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "horizon_spec_id": self.horizon_spec_id,
            "diagnostic_family_id": self.diagnostic_family_id,
            "estimates": [value.to_record() for value in self.estimates],
        }


def _kind(ic_type: InformationCoefficientType) -> CorrelationKind:
    return CorrelationKind.PEARSON if ic_type is InformationCoefficientType.PEARSON else CorrelationKind.SPEARMAN


def _alignment_failure(
    observations: Sequence[AlignedICObservation], horizon_seconds: float
) -> tuple[DiagnosticStatus, str] | None:
    for row in observations:
        feature_time = utc_datetime(row.feature_evaluation_time, field="feature_evaluation_time")
        outcome_time = utc_datetime(row.outcome_evaluation_time, field="outcome_evaluation_time")
        available_time = utc_datetime(row.feature_available_time, field="feature_available_time")
        outcome_end = utc_datetime(row.outcome_window_end, field="outcome_window_end")
        if available_time > feature_time:
            return DiagnosticStatus.CAUSALITY_VIOLATION, "feature available_time exceeds evaluation_time"
        if row.feature_received_time is not None and available_time < utc_datetime(
            row.feature_received_time, field="feature_received_time"
        ):
            return DiagnosticStatus.CAUSALITY_VIOLATION, "feature available_time precedes received_time"
        if feature_time != outcome_time:
            return DiagnosticStatus.INVALID_ALIGNMENT, "feature and outcome evaluation timestamps differ"
        actual_horizon = (outcome_end - feature_time).total_seconds()
        if outcome_end <= feature_time or not math.isclose(
            actual_horizon, horizon_seconds, rel_tol=0.0, abs_tol=1e-6
        ):
            return DiagnosticStatus.INVALID_ALIGNMENT, "outcome window does not match registered forward horizon"
    return None


def _valid_numeric_rows(observations: Sequence[AlignedICObservation]) -> list[AlignedICObservation]:
    return [
        row
        for row in observations
        if row.feature_value is not None and row.outcome_value is not None
    ]


def _canonical_rows(
    observations: Sequence[AlignedICObservation],
) -> tuple[AlignedICObservation, ...]:
    return tuple(
        sorted(
            observations,
            key=lambda row: (
                utc_datetime(row.feature_evaluation_time, field="feature_evaluation_time"),
                row.asset or "",
                row.venue or "",
                row.observation_key or "",
            ),
        )
    )


def _correlation_ci(
    observations: Sequence[AlignedICObservation],
    *,
    kind: CorrelationKind,
    policy: CorrelationConfidencePolicy,
    minimum_samples: int,
) -> ICConfidenceInterval | None:
    rows = _valid_numeric_rows(observations)
    if not policy.iterations or len(rows) < minimum_samples:
        return None
    estimate = correlation_estimate(
        [row.feature_value for row in rows],
        [row.outcome_value for row in rows],
        kind=kind,
        minimum_samples=minimum_samples,
    )
    if estimate.estimate is None:
        return None
    if math.isclose(abs(estimate.estimate), 1.0, rel_tol=0.0, abs_tol=1e-14):
        return ICConfidenceInterval(
            estimate.estimate,
            estimate.estimate,
            policy.confidence_level,
            policy.method.value,
            policy.iterations,
            policy.iterations,
            policy.random_seed,
        )
    rng = np.random.default_rng(policy.random_seed)
    left = np.asarray([row.feature_value for row in rows], dtype=np.float64)
    right = np.asarray([row.outcome_value for row in rows], dtype=np.float64)
    samples: list[float] = []
    block_length = min(policy.block_length or 1, len(rows))
    for _ in range(policy.iterations):
        if policy.method is BootstrapMethod.IID_BOOTSTRAP:
            indices = rng.integers(0, len(rows), size=len(rows))
        else:
            pieces: list[np.ndarray] = []
            while sum(len(value) for value in pieces) < len(rows):
                start = int(rng.integers(0, len(rows) - block_length + 1))
                pieces.append(np.arange(start, start + block_length))
            indices = np.concatenate(pieces)[: len(rows)]
        value = correlation_estimate(
            left[indices].tolist(),
            right[indices].tolist(),
            kind=kind,
            minimum_samples=2,
        )
        if value.estimate is not None:
            samples.append(value.estimate)
    if not samples:
        return None
    tail = (1.0 - policy.confidence_level) / 2.0
    return ICConfidenceInterval(
        float(np.quantile(samples, tail)),
        float(np.quantile(samples, 1.0 - tail)),
        policy.confidence_level,
        policy.method.value,
        len(samples),
        policy.iterations,
        policy.random_seed,
    )


def _windows(
    observations: Sequence[AlignedICObservation], policy: FixedWindowPolicy
) -> tuple[tuple[datetime, datetime, tuple[AlignedICObservation, ...]], ...]:
    if not observations:
        return ()
    ordered = sorted(
        observations,
        key=lambda row: (
            utc_datetime(row.feature_evaluation_time, field="feature_evaluation_time"),
            row.asset or "",
            row.venue or "",
            row.observation_key or "",
        ),
    )
    first = utc_datetime(ordered[0].feature_evaluation_time, field="feature_evaluation_time")
    last = utc_datetime(ordered[-1].feature_evaluation_time, field="feature_evaluation_time")
    start = utc_datetime(policy.anchor_time, field="anchor_time") if policy.anchor_time else first
    step = timedelta(seconds=policy.duration_seconds - policy.overlap_seconds)
    duration = timedelta(seconds=policy.duration_seconds)
    result = []
    while start <= last:
        end = start + duration
        selected = tuple(
            row
            for row in ordered
            if start
            <= utc_datetime(row.feature_evaluation_time, field="feature_evaluation_time")
            < end
        )
        if selected:
            result.append((start, end, selected))
        start += step
    return tuple(result)


def _window_estimates(
    observations: Sequence[AlignedICObservation],
    *,
    policy: FixedWindowPolicy | None,
    kind: CorrelationKind,
    missing_data_policy: MissingDataPolicy,
) -> tuple[ICWindowEstimate, ...]:
    if policy is None:
        return ()
    result = []
    for start, end, rows in _windows(observations, policy):
        estimate = correlation_estimate(
            [row.feature_value for row in rows],
            [row.outcome_value for row in rows],
            kind=kind,
            missing_data_policy=missing_data_policy,
            minimum_samples=policy.minimum_samples,
        )
        result.append(
            ICWindowEstimate(
                utc_text(start, field="window_start"),
                utc_text(end, field="window_end"),
                estimate.n_raw,
                estimate.n_valid,
                estimate.estimate,
                estimate.status,
                estimate.failure_reason,
            )
        )
    return tuple(result)


def _icir(blocks: Sequence[ICWindowEstimate], policy: FixedWindowPolicy | None) -> ICIRSummary:
    values = [value.estimate for value in blocks if value.estimate is not None]
    duration = None if policy is None else policy.duration_seconds
    overlap = None if policy is None else policy.overlap_seconds
    if len(values) < 2:
        return ICIRSummary(
            len(values),
            duration,
            overlap,
            None if not values else float(np.mean(values)),
            None,
            None,
            DiagnosticStatus.INSUFFICIENT_DATA,
            "raw ICIR requires at least two measured block IC values",
        )
    mean = float(np.mean(values))
    std = float(np.std(values, ddof=1))
    if math.isclose(std, 0.0, rel_tol=0.0, abs_tol=1e-14):
        return ICIRSummary(
            len(values),
            duration,
            overlap,
            mean,
            std,
            None,
            DiagnosticStatus.UNDEFINED_CONSTANT_INPUT,
            "raw ICIR is undefined because sample standard deviation of block IC is zero",
        )
    return ICIRSummary(
        len(values), duration, overlap, mean, std, mean / std, DiagnosticStatus.MEASURED
    )


class InformationCoefficientEngine:
    """Deterministic measurement engine; it produces evidence and never a candidate verdict."""

    def evaluate(
        self,
        observations: Sequence[AlignedICObservation],
        *,
        config: InformationCoefficientConfig,
        created_at: str,
    ) -> InformationCoefficientEvidence:
        rows = _canonical_rows(observations)
        times = [
            utc_datetime(row.feature_evaluation_time, field="feature_evaluation_time")
            for row in rows
        ]
        time_range = None
        if times:
            time_range = (
                utc_text(min(times), field="evaluation_time_range.start"),
                utc_text(max(times), field="evaluation_time_range.end"),
            )
        base_overlap = overlap_diagnostics(
            [row.feature_evaluation_time for row in rows],
            horizon_seconds=config.horizon_seconds,
        )
        valid_overlap = overlap_diagnostics(
            [row.feature_evaluation_time for row in _valid_numeric_rows(rows)],
            horizon_seconds=config.horizon_seconds,
        )
        overlap = {
            **valid_overlap.to_record(),
            "raw_overlap": base_overlap.to_record(),
            "valid_pair_overlap": valid_overlap.to_record(),
            "forward_horizon_seconds": config.horizon_seconds,
            "observation_spacing_seconds": base_overlap.effective_spacing_seconds,
            "overlap_possible": base_overlap.overlap_ratio > 0,
        }
        alignment_failure = _alignment_failure(rows, config.horizon_seconds)
        kind = _kind(config.ic_type)
        if alignment_failure is None:
            estimate = correlation_estimate(
                [row.feature_value for row in rows],
                [row.outcome_value for row in rows],
                kind=kind,
                missing_data_policy=config.missing_data_policy,
                minimum_samples=config.minimum_samples,
            )
            status, failure_reason = estimate.status, estimate.failure_reason
        else:
            status, failure_reason = alignment_failure
            estimate = correlation_estimate(
                [], [], kind=kind, minimum_samples=config.minimum_samples
            )
        blocks = (
            _window_estimates(
                rows,
                policy=config.block_policy,
                kind=kind,
                missing_data_policy=config.missing_data_policy,
            )
            if alignment_failure is None
            else ()
        )
        rolling = (
            _window_estimates(
                rows,
                policy=config.rolling_policy,
                kind=kind,
                missing_data_policy=config.missing_data_policy,
            )
            if alignment_failure is None
            else ()
        )
        icir = _icir(blocks, config.block_policy)
        ci = (
            _correlation_ci(
                rows,
                kind=kind,
                policy=config.confidence_policy,
                minimum_samples=config.minimum_samples,
            )
            if status is DiagnosticStatus.MEASURED
            else None
        )
        return InformationCoefficientEvidence(
            config.candidate_id,
            config.feature_spec_id,
            config.outcome_spec_id,
            tuple(config.dataset_snapshot_ids),
            time_range,
            config.ic_type,
            config.horizon_seconds,
            config.grouping_policy,
            None if config.block_policy is None else config.block_policy.to_record(),
            None if config.rolling_policy is None else config.rolling_policy.to_record(),
            len(rows),
            estimate.n_valid if alignment_failure is None else 0,
            estimate.n_dropped if alignment_failure is None else len(rows),
            min(
                estimate.n_valid,
                valid_overlap.non_overlapping_sample_count_estimate,
            )
            if rows and alignment_failure is None
            else 0,
            estimate.estimate if alignment_failure is None else None,
            ci,
            blocks,
            rolling,
            icir.mean_ic,
            icir.sample_std_ic,
            icir,
            overlap,
            config.missing_data_policy,
            "AVERAGE_RANK_FOR_EXACT_TIES",
            estimate.drop_reason_counts
            if alignment_failure is None
            else {status.value: len(rows)},
            config.regime_spec_id,
            config.asset,
            config.venue,
            config.causal_clock,
            config.diagnostic_family_id,
            config.comparison_count,
            tuple(config.registered_dimensions),
            config.study_manifest_id,
            config.trial_id,
            config.code_identity,
            config.config_identity,
            created_at,
            status,
            failure_reason,
        )

    def evaluate_conditional(
        self,
        observations: Sequence[AlignedICObservation],
        *,
        config: InformationCoefficientConfig,
        regime_spec: RegimeSpec,
        created_at: str,
    ) -> ConditionalICEvidence:
        if config.comparison_count < len(regime_spec.labels):
            raise DiscoveryValidationError(
                "comparison_count under-reports the registered regime family"
            )
        if (
            config.study_manifest_id is not None or config.trial_id is not None
        ) and regime_spec.construction_spec_id is None:
            raise DiscoveryValidationError(
                "governed conditional IC requires RegimeConstructionSpec provenance"
            )
        estimates = []
        for label in regime_spec.labels:
            selected = tuple(row for row in observations if row.regime == label)
            child = replace(
                config,
                grouping_policy=f"CONDITIONAL_REGIME:{label}",
                regime_spec_id=regime_spec.regime_spec_id,
                config_identity="",
            )
            estimates.append(self.evaluate(selected, config=child, created_at=created_at))
        return ConditionalICEvidence(regime_spec.regime_spec_id, tuple(estimates))

    def evaluate_decay(
        self,
        observations_by_horizon: Mapping[float, Sequence[AlignedICObservation]],
        *,
        config: InformationCoefficientConfig,
        horizon_spec: HorizonSpec,
        created_at: str,
    ) -> ICDecayProfile:
        supplied = {float(value) for value in observations_by_horizon}
        required = set(horizon_spec.horizons_seconds)
        if supplied != required:
            raise DiscoveryValidationError(
                "IC decay requires the complete registered horizon vector; winner-only output is forbidden"
            )
        if config.comparison_count < len(horizon_spec.horizons_seconds):
            raise DiscoveryValidationError(
                "comparison_count under-reports the registered horizon family"
            )
        estimates = []
        for horizon in horizon_spec.horizons_seconds:
            child = replace(
                config,
                horizon_seconds=horizon,
                comparison_count=config.comparison_count,
                config_identity="",
            )
            estimates.append(
                self.evaluate(
                    observations_by_horizon[horizon], config=child, created_at=created_at
                )
            )
        return ICDecayProfile(
            horizon_spec.horizon_spec_id, config.diagnostic_family_id, tuple(estimates)
        )

    def evaluate_cross_sectional(
        self,
        observations: Sequence[AlignedICObservation],
        *,
        config: InformationCoefficientConfig,
        dimension: str,
        minimum_cross_section_size: int = 3,
        created_at: str,
    ) -> InformationCoefficientEvidence:
        if dimension not in {"asset", "venue"}:
            raise DiscoveryValidationError("cross-sectional IC dimension must be asset or venue")
        if minimum_cross_section_size < 3:
            raise DiscoveryValidationError(
                "cross-sectional eligibility requires at least three registered members"
            )
        canonical = _canonical_rows(observations)
        groups: dict[str, list[AlignedICObservation]] = {}
        for row in canonical:
            groups.setdefault(row.feature_evaluation_time, []).append(row)
        child = replace(
            config,
            grouping_policy=f"CROSS_{dimension.upper()}",
            block_policy=None,
            rolling_policy=None,
            config_identity="",
        )
        alignment_failure = _alignment_failure(canonical, config.horizon_seconds)
        if alignment_failure is not None:
            return self.evaluate(canonical, config=child, created_at=created_at)
        for at, section in groups.items():
            labels = [getattr(row, dimension) for row in section]
            present = [label for label in labels if label is not None]
            if len(present) != len(set(present)):
                shell = self.evaluate((), config=child, created_at=created_at)
                return replace(
                    shell,
                    n_raw=len(canonical),
                    n_dropped=len(canonical),
                    status=DiagnosticStatus.INVALID_ALIGNMENT,
                    failure_reason=f"cross-section {at} repeats a registered {dimension} member",
                    evidence_id="",
                )
        section_estimates: list[ICWindowEstimate] = []
        kind = _kind(config.ic_type)
        eligible_sections = 0
        for at, rows in sorted(groups.items()):
            labels = {getattr(row, dimension) for row in rows if getattr(row, dimension) is not None}
            end = utc_datetime(at, field="evaluation_time") + timedelta(microseconds=1)
            if len(labels) < minimum_cross_section_size:
                estimate_value = None
                status = DiagnosticStatus.INSUFFICIENT_SERIES
                reason = f"requires at least {minimum_cross_section_size} distinct {dimension} values"
                n_valid = len(labels)
            else:
                estimate = correlation_estimate(
                    [row.feature_value for row in rows],
                    [row.outcome_value for row in rows],
                    kind=kind,
                    missing_data_policy=config.missing_data_policy,
                    minimum_samples=minimum_cross_section_size,
                )
                estimate_value, status, reason, n_valid = (
                    estimate.estimate,
                    estimate.status,
                    estimate.failure_reason,
                    estimate.n_valid,
                )
                if estimate_value is not None:
                    eligible_sections += 1
            section_estimates.append(
                ICWindowEstimate(at, utc_text(end, field="window_end"), len(rows), n_valid, estimate_value, status, reason)
            )
        values = [value.estimate for value in section_estimates if value.estimate is not None]
        shell = self.evaluate((), config=child, created_at=created_at)
        status = DiagnosticStatus.MEASURED if values else DiagnosticStatus.INSUFFICIENT_SERIES
        mean = float(np.mean(values)) if values else None
        std = float(np.std(values, ddof=1)) if len(values) > 1 else None
        if std is None:
            icir_status = DiagnosticStatus.INSUFFICIENT_DATA
            icir_reason = "cross-sectional ICIR requires multiple eligible timestamps"
        elif math.isclose(std, 0.0, abs_tol=1e-14):
            icir_status = DiagnosticStatus.UNDEFINED_CONSTANT_INPUT
            icir_reason = "cross-sectional ICIR is undefined because IC sample standard deviation is zero"
        else:
            icir_status = DiagnosticStatus.MEASURED
            icir_reason = None
        icir = ICIRSummary(
            len(values),
            None,
            None,
            mean,
            std,
            None if std is None or math.isclose(std, 0.0, abs_tol=1e-14) else mean / std,
            icir_status,
            icir_reason,
        )
        section_overlap = overlap_diagnostics(
            sorted(groups), horizon_seconds=config.horizon_seconds
        )
        overlap_metadata = {
            **section_overlap.to_record(),
            "forward_horizon_seconds": config.horizon_seconds,
            "observation_spacing_seconds": section_overlap.effective_spacing_seconds,
            "overlap_possible": section_overlap.overlap_ratio > 0,
            "cross_section_dimension": dimension,
        }
        return replace(
            shell,
            evaluation_time_range=(
                min(groups),
                max(groups),
            )
            if groups
            else None,
            n_raw=len(observations),
            n_valid=sum(value.n_valid for value in section_estimates if value.estimate is not None),
            n_dropped=len(observations)
            - sum(value.n_valid for value in section_estimates if value.estimate is not None),
            n_effective=eligible_sections,
            estimate=mean,
            block_estimates=tuple(section_estimates),
            ic_mean=mean,
            ic_std=std,
            icir=icir,
            overlap_metadata=overlap_metadata,
            status=status,
            failure_reason=None
            if values
            else f"no timestamp had {minimum_cross_section_size} eligible {dimension} values",
            evidence_id="",
        )
