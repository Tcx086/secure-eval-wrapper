from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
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

from .diagnostics_common import (
    CorrelationKind,
    CorrelationMatrix,
    DiagnosticStatus,
    MissingDataPolicy,
    correlation_matrix,
    immutable_mapping,
    optional_number,
)


@dataclass(frozen=True)
class CandidatePanelObservation:
    evaluation_time: str
    available_time: str
    signals: Mapping[str, float | None]
    baselines: Mapping[str, float | None]
    target: float | None = None
    asset: str | None = None
    venue: str | None = None
    regime: str | None = None
    target_window_start: str | None = None
    target_window_end: str | None = None
    target_horizon_seconds: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "evaluation_time", utc_text(self.evaluation_time, field="evaluation_time")
        )
        object.__setattr__(self, "available_time", utc_text(self.available_time, field="available_time"))
        for field, values in (("signals", self.signals), ("baselines", self.baselines)):
            if not isinstance(values, Mapping):
                raise DiscoveryValidationError(f"{field} must be a mapping")
            normalized = {}
            for name, value in values.items():
                normalized[require_text(name, field=f"{field} key")] = optional_number(
                    value, field=f"{field}.{name}"
                )
            object.__setattr__(self, field, MappingProxyType(dict(sorted(normalized.items()))))
        optional_number(self.target, field="target")
        supplied = (
            self.target_window_start is not None,
            self.target_window_end is not None,
            self.target_horizon_seconds is not None,
        )
        if any(supplied) and not all(supplied):
            raise DiscoveryValidationError(
                "target-window start, end, and horizon must be supplied together"
            )
        if all(supplied):
            start = utc_text(self.target_window_start, field="target_window_start")
            end = utc_text(self.target_window_end, field="target_window_end")
            horizon = float(self.target_horizon_seconds)
            if not math.isfinite(horizon) or horizon <= 0:
                raise DiscoveryValidationError("target_horizon_seconds must be positive and finite")
            actual = (
                utc_datetime(end, field="target_window_end")
                - utc_datetime(start, field="target_window_start")
            ).total_seconds()
            if not math.isclose(actual, horizon, rel_tol=0.0, abs_tol=1e-6):
                raise DiscoveryValidationError(
                    "target window does not match registered target horizon"
                )
            object.__setattr__(self, "target_window_start", start)
            object.__setattr__(self, "target_window_end", end)
            object.__setattr__(self, "target_horizon_seconds", horizon)


@dataclass(frozen=True)
class ResidualizationPolicy:
    baseline_spec_ids: tuple[str, ...] | Sequence[str]
    train_end: str
    evaluation_start: str
    minimum_train_samples: int = 10
    minimum_evaluation_samples: int = 3
    fit_method: str = "OLS_LSTSQ_WITH_INTERCEPT"
    policy_id: str = ""

    def __post_init__(self) -> None:
        baselines = unique_text_tuple(
            self.baseline_spec_ids, field="baseline_spec_ids", sort_values=False
        )
        object.__setattr__(self, "baseline_spec_ids", baselines)
        object.__setattr__(self, "train_end", utc_text(self.train_end, field="train_end"))
        object.__setattr__(
            self, "evaluation_start", utc_text(self.evaluation_start, field="evaluation_start")
        )
        if utc_datetime(self.train_end, field="train_end") >= utc_datetime(
            self.evaluation_start, field="evaluation_start"
        ):
            raise DiscoveryValidationError(
                "residualization training must end before locked evaluation begins"
            )
        if self.minimum_train_samples < 2 or self.minimum_evaluation_samples < 2:
            raise DiscoveryValidationError("residualization sample minima must be at least two")
        if self.fit_method != "OLS_LSTSQ_WITH_INTERCEPT":
            raise DiscoveryValidationError("only deterministic OLS least squares is registered")
        expected = semantic_id("residualization-policy", self.semantic_payload())
        if self.policy_id and self.policy_id != expected:
            raise DiscoveryValidationError("residualization policy identity mismatch")
        object.__setattr__(self, "policy_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "baseline_spec_ids": list(self.baseline_spec_ids),
            "train_end": self.train_end,
            "evaluation_start": self.evaluation_start,
            "minimum_train_samples": self.minimum_train_samples,
            "minimum_evaluation_samples": self.minimum_evaluation_samples,
            "fit_method": self.fit_method,
        }


@dataclass(frozen=True)
class NestedModelPolicy:
    candidate_a: str
    candidate_b: str
    metric: str = "MEAN_SQUARED_ERROR"

    def __post_init__(self) -> None:
        if self.candidate_a == self.candidate_b:
            raise DiscoveryValidationError("nested-model candidates must be distinct")
        if self.metric != "MEAN_SQUARED_ERROR":
            raise DiscoveryValidationError("F2R0 nested models support deterministic OOS MSE")

    def to_record(self) -> dict[str, Any]:
        return {
            "candidate_a": self.candidate_a,
            "candidate_b": self.candidate_b,
            "metric": self.metric,
        }


@dataclass(frozen=True)
class CandidateRedundancyConfig:
    candidate_ids: tuple[str, ...] | Sequence[str]
    dataset_snapshot_ids: tuple[str, ...] | Sequence[str]
    diagnostic_family_id: str
    comparison_count: int
    registered_dimensions: tuple[str, ...] | Sequence[str]
    code_identity: Mapping[str, Any]
    missing_data_policy: MissingDataPolicy | str = MissingDataPolicy.PAIRWISE_COMPLETE
    minimum_samples: int = 3
    residualization_policy: ResidualizationPolicy | None = None
    nested_model_policy: NestedModelPolicy | None = None
    breakdown_dimensions: tuple[str, ...] | Sequence[str] = ()
    alignment_policy: str = "EXACT_CAUSAL_EVALUATION_TIME"
    study_manifest_id: str | None = None
    trial_id: str | None = None
    config_identity: str = ""

    def __post_init__(self) -> None:
        candidates = unique_text_tuple(self.candidate_ids, field="candidate_ids", sort_values=False)
        if len(candidates) < 2:
            raise DiscoveryValidationError("redundancy measurement requires at least two candidates")
        snapshots = unique_text_tuple(
            self.dataset_snapshot_ids, field="dataset_snapshot_ids", sort_values=True
        )
        dimensions = unique_text_tuple(
            self.registered_dimensions, field="registered_dimensions", sort_values=False
        )
        breakdowns = unique_text_tuple(
            self.breakdown_dimensions,
            field="breakdown_dimensions",
            allow_empty=True,
            sort_values=False,
        )
        object.__setattr__(self, "candidate_ids", candidates)
        object.__setattr__(self, "dataset_snapshot_ids", snapshots)
        object.__setattr__(self, "registered_dimensions", dimensions)
        object.__setattr__(self, "breakdown_dimensions", breakdowns)
        object.__setattr__(self, "missing_data_policy", MissingDataPolicy(self.missing_data_policy))
        object.__setattr__(
            self, "diagnostic_family_id", require_text(self.diagnostic_family_id, field="diagnostic_family_id")
        )
        object.__setattr__(
            self, "alignment_policy", require_text(self.alignment_policy, field="alignment_policy")
        )
        for snapshot_id in snapshots:
            validate_semantic_id(
                snapshot_id, prefix="dataset-snapshot", field="dataset_snapshot_ids[]"
            )
        if self.study_manifest_id is not None:
            validate_semantic_id(self.study_manifest_id, prefix="study", field="study_manifest_id")
        if self.trial_id is not None:
            validate_semantic_id(self.trial_id, prefix="trial", field="trial_id")
        if self.minimum_samples < 2 or self.comparison_count < 1:
            raise DiscoveryValidationError("sample minimum and comparison count must be positive")
        if self.nested_model_policy is not None:
            registered = set(candidates)
            if {
                self.nested_model_policy.candidate_a,
                self.nested_model_policy.candidate_b,
            } - registered:
                raise DiscoveryValidationError("nested-model candidates must be registered")
            if self.residualization_policy is None:
                raise DiscoveryValidationError("nested OOS comparison requires an explicit split policy")
        object.__setattr__(
            self, "code_identity", immutable_mapping(self.code_identity, field="code_identity")
        )
        expected = semantic_id("candidate-redundancy-config", self.semantic_payload())
        if self.config_identity and self.config_identity != expected:
            raise DiscoveryValidationError("candidate redundancy config identity mismatch")
        object.__setattr__(self, "config_identity", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "candidate_ids": list(self.candidate_ids),
            "dataset_snapshot_ids": list(self.dataset_snapshot_ids),
            "diagnostic_family_id": self.diagnostic_family_id,
            "comparison_count": self.comparison_count,
            "registered_dimensions": list(self.registered_dimensions),
            "missing_data_policy": self.missing_data_policy.value,
            "minimum_samples": self.minimum_samples,
            "residualization_policy": None
            if self.residualization_policy is None
            else {**self.residualization_policy.semantic_payload(), "policy_id": self.residualization_policy.policy_id},
            "nested_model_policy": None
            if self.nested_model_policy is None
            else self.nested_model_policy.to_record(),
            "breakdown_dimensions": list(self.breakdown_dimensions),
            "alignment_policy": self.alignment_policy,
            "study_manifest_id": self.study_manifest_id,
            "trial_id": self.trial_id,
            "code_identity": thaw_json(self.code_identity),
        }


@dataclass(frozen=True)
class CandidateCorrelationMatrix:
    candidate_ids: tuple[str, ...]
    correlation_type: CorrelationKind
    values: tuple[tuple[float | None, ...], ...]
    sample_counts: tuple[tuple[int, ...], ...]
    status: DiagnosticStatus
    failure_reason: str | None
    matrix_id: str = ""

    def __post_init__(self) -> None:
        base = CorrelationMatrix(
            self.candidate_ids,
            self.values,
            self.sample_counts,
            self.correlation_type,
            self.status,
            self.failure_reason,
        )
        expected = semantic_id(
            "candidate-correlation-matrix",
            {
                "candidate_ids": list(self.candidate_ids),
                "correlation_type": self.correlation_type.value,
                "base_matrix_id": base.matrix_id,
            },
        )
        if self.matrix_id and self.matrix_id != expected:
            raise DiscoveryValidationError("candidate matrix identity mismatch")
        object.__setattr__(self, "matrix_id", expected)

    @classmethod
    def from_matrix(cls, value: CorrelationMatrix) -> "CandidateCorrelationMatrix":
        return cls(
            value.labels,
            value.kind,
            value.values,
            value.sample_counts,
            value.status,
            value.failure_reason,
        )

    def to_record(self) -> dict[str, Any]:
        return {
            "matrix_id": self.matrix_id,
            "candidate_ids": list(self.candidate_ids),
            "correlation_type": self.correlation_type.value,
            "values": [list(row) for row in self.values],
            "sample_counts": [list(row) for row in self.sample_counts],
            "status": self.status.value,
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True)
class NestedModelResult:
    model_id: str
    predictors: tuple[str, ...]
    train_samples: int
    evaluation_samples: int
    mean_squared_error: float | None
    status: DiagnosticStatus
    failure_reason: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "predictors": list(self.predictors),
            "train_samples": self.train_samples,
            "evaluation_samples": self.evaluation_samples,
            "mean_squared_error": self.mean_squared_error,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True)
class IncrementalInformationOverlap:
    metric: str
    a_beyond_baseline: float | None
    b_beyond_baseline: float | None
    a_beyond_b: float | None
    b_beyond_a: float | None
    combined_beyond_stronger_individual: float | None

    def to_record(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "positive_means_oos_error_reduction": True,
            "a_beyond_baseline": self.a_beyond_baseline,
            "b_beyond_baseline": self.b_beyond_baseline,
            "a_beyond_b": self.a_beyond_b,
            "b_beyond_a": self.b_beyond_a,
            "combined_beyond_stronger_individual": self.combined_beyond_stronger_individual,
        }


@dataclass(frozen=True)
class NestedModelEvidence:
    policy: NestedModelPolicy
    models: tuple[NestedModelResult, ...]
    incremental_overlap: IncrementalInformationOverlap
    common_train_samples: int = 0
    common_evaluation_samples: int = 0
    purged_train_targets: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            "policy": self.policy.to_record(),
            "models": [value.to_record() for value in self.models],
            "incremental_overlap": self.incremental_overlap.to_record(),
            "train_mask_policy": "COMMON_TRAIN_MASK",
            "evaluation_mask_policy": "COMMON_EVALUATION_MASK",
            "common_train_samples": self.common_train_samples,
            "common_evaluation_samples": self.common_evaluation_samples,
            "purged_train_targets": self.purged_train_targets,
        }


@dataclass(frozen=True)
class CandidateRedundancyEvidence:
    candidate_ids: tuple[str, ...]
    dataset_snapshot_ids: tuple[str, ...]
    evaluation_period: tuple[str, str] | None
    alignment_policy: str
    baseline_spec_ids: tuple[str, ...]
    raw_pearson_matrix: CandidateCorrelationMatrix
    raw_spearman_matrix: CandidateCorrelationMatrix
    partial_corr_matrix: CandidateCorrelationMatrix | None
    residual_corr_matrix: CandidateCorrelationMatrix | None
    nested_model_evidence: NestedModelEvidence | None
    incremental_metric_overlap: IncrementalInformationOverlap | None
    sample_counts: tuple[tuple[int, ...], ...]
    regime_breakdown: Mapping[str, Any] | None
    asset_breakdown: Mapping[str, Any] | None
    venue_breakdown: Mapping[str, Any] | None
    diagnostic_family_id: str
    comparison_count: int
    registered_dimensions: tuple[str, ...]
    study_manifest_id: str | None
    trial_id: str | None
    code_identity: Mapping[str, Any]
    config_identity: str
    status: DiagnosticStatus
    created_at: str
    failure_reason: str | None = None
    evidence_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "created_at", utc_text(self.created_at, field="created_at"))
        for field in ("regime_breakdown", "asset_breakdown", "venue_breakdown"):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, immutable_mapping(value, field=field))
        object.__setattr__(
            self, "code_identity", immutable_mapping(self.code_identity, field="code_identity")
        )
        expected = semantic_id("candidate-redundancy-evidence", self.semantic_payload())
        if self.evidence_id and self.evidence_id != expected:
            raise DiscoveryValidationError("CandidateRedundancyEvidence identity mismatch")
        object.__setattr__(self, "evidence_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "candidate_ids": list(self.candidate_ids),
            "dataset_snapshot_ids": list(self.dataset_snapshot_ids),
            "evaluation_period": None if self.evaluation_period is None else list(self.evaluation_period),
            "alignment_policy": self.alignment_policy,
            "baseline_spec_ids": list(self.baseline_spec_ids),
            "raw_pearson_matrix": self.raw_pearson_matrix.to_record(),
            "raw_spearman_matrix": self.raw_spearman_matrix.to_record(),
            "partial_corr_matrix": None
            if self.partial_corr_matrix is None
            else self.partial_corr_matrix.to_record(),
            "residual_corr_matrix": None
            if self.residual_corr_matrix is None
            else self.residual_corr_matrix.to_record(),
            "nested_model_evidence": None
            if self.nested_model_evidence is None
            else self.nested_model_evidence.to_record(),
            "incremental_metric_overlap": None
            if self.incremental_metric_overlap is None
            else self.incremental_metric_overlap.to_record(),
            "sample_counts": [list(row) for row in self.sample_counts],
            "regime_breakdown": None if self.regime_breakdown is None else thaw_json(self.regime_breakdown),
            "asset_breakdown": None if self.asset_breakdown is None else thaw_json(self.asset_breakdown),
            "venue_breakdown": None if self.venue_breakdown is None else thaw_json(self.venue_breakdown),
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
        return {**self.semantic_payload(), "evidence_id": self.evidence_id, "created_at": self.created_at}


def _matrix(
    rows: Sequence[CandidatePanelObservation], config: CandidateRedundancyConfig, kind: CorrelationKind
) -> CandidateCorrelationMatrix:
    base = correlation_matrix(
        [row.signals for row in rows],
        labels=config.candidate_ids,
        kind=kind,
        missing_data_policy=config.missing_data_policy,
        minimum_samples=config.minimum_samples,
    )
    return CandidateCorrelationMatrix.from_matrix(base)


def _split(
    rows: Sequence[CandidatePanelObservation], policy: ResidualizationPolicy,
    *, governed_target_oos: bool = False,
) -> tuple[list[CandidatePanelObservation], list[CandidatePanelObservation], int]:
    if governed_target_oos and any(
        row.target is not None
        and (
            row.target_window_start is None
            or row.target_window_end is None
            or row.target_horizon_seconds is None
        )
        for row in rows
    ):
        raise DiscoveryValidationError(
            "governed nested OOS split requires complete target-window provenance"
        )
    train_end = utc_datetime(policy.train_end, field="train_end")
    evaluation_start = utc_datetime(policy.evaluation_start, field="evaluation_start")
    train_candidates = [
        row for row in rows
        if utc_datetime(row.evaluation_time, field="evaluation_time") <= train_end
    ]
    train = [
        row for row in train_candidates
        if row.target_window_end is None
        or utc_datetime(row.target_window_end, field="target_window_end") < evaluation_start
    ]
    evaluation = [
        row
        for row in rows
        if utc_datetime(row.evaluation_time, field="evaluation_time") >= evaluation_start
    ]
    return train, evaluation, len(train_candidates) - len(train)


def _design(row: CandidatePanelObservation, predictors: Sequence[str], candidates: set[str]) -> list[float] | None:
    values = [1.0]
    for predictor in predictors:
        value = row.signals.get(predictor) if predictor in candidates else row.baselines.get(predictor)
        if value is None:
            return None
        values.append(float(value))
    return values


def _fit_model(
    train: Sequence[CandidatePanelObservation],
    evaluation: Sequence[CandidatePanelObservation],
    *,
    predictors: Sequence[str],
    response: str,
    candidates: set[str],
    minimum_train_samples: int,
    minimum_evaluation_samples: int,
) -> tuple[np.ndarray | None, list[float | None], int, int]:
    x_train: list[list[float]] = []
    y_train: list[float] = []
    for row in train:
        design = _design(row, predictors, candidates)
        value = row.signals.get(response) if response in candidates else row.target
        if design is not None and value is not None:
            x_train.append(design)
            y_train.append(float(value))
    if len(x_train) < minimum_train_samples:
        return None, [None for _ in evaluation], len(x_train), 0
    coefficients = np.linalg.lstsq(
        np.asarray(x_train, dtype=np.float64), np.asarray(y_train, dtype=np.float64), rcond=None
    )[0]
    residuals: list[float | None] = []
    valid_eval = 0
    for row in evaluation:
        design = _design(row, predictors, candidates)
        value = row.signals.get(response) if response in candidates else row.target
        if design is None or value is None:
            residuals.append(None)
            continue
        residuals.append(float(value) - float(np.dot(np.asarray(design), coefficients)))
        valid_eval += 1
    if valid_eval < minimum_evaluation_samples:
        return coefficients, residuals, len(x_train), valid_eval
    return coefficients, residuals, len(x_train), valid_eval


def _residual_matrix(
    rows: Sequence[CandidatePanelObservation], config: CandidateRedundancyConfig
) -> CandidateCorrelationMatrix:
    policy = config.residualization_policy
    if policy is None:
        raise DiscoveryValidationError("residual matrix requires a residualization policy")
    train, evaluation, _ = _split(rows, policy)
    candidates = set(config.candidate_ids)
    residuals: dict[str, list[float | None]] = {}
    for candidate in config.candidate_ids:
        _, values, _, _ = _fit_model(
            train,
            evaluation,
            predictors=policy.baseline_spec_ids,
            response=candidate,
            candidates=candidates,
            minimum_train_samples=policy.minimum_train_samples,
            minimum_evaluation_samples=policy.minimum_evaluation_samples,
        )
        residuals[candidate] = values
    residual_rows = [
        {candidate: residuals[candidate][index] for candidate in config.candidate_ids}
        for index in range(len(evaluation))
    ]
    base = correlation_matrix(
        residual_rows,
        labels=config.candidate_ids,
        kind=CorrelationKind.PEARSON,
        missing_data_policy=config.missing_data_policy,
        minimum_samples=policy.minimum_evaluation_samples,
    )
    return CandidateCorrelationMatrix.from_matrix(base)


def _model_result(
    model_id: str,
    predictors: tuple[str, ...],
    train: Sequence[CandidatePanelObservation],
    evaluation: Sequence[CandidatePanelObservation],
    *,
    candidates: set[str],
    policy: ResidualizationPolicy,
) -> NestedModelResult:
    _, residuals, train_n, evaluation_n = _fit_model(
        train,
        evaluation,
        predictors=predictors,
        response="__target__",
        candidates=candidates,
        minimum_train_samples=policy.minimum_train_samples,
        minimum_evaluation_samples=policy.minimum_evaluation_samples,
    )
    valid = [value for value in residuals if value is not None]
    if train_n < policy.minimum_train_samples or evaluation_n < policy.minimum_evaluation_samples:
        return NestedModelResult(
            model_id,
            predictors,
            train_n,
            evaluation_n,
            None,
            DiagnosticStatus.INSUFFICIENT_DATA,
            "nested model did not meet registered train/evaluation sample minima",
        )
    return NestedModelResult(
        model_id,
        predictors,
        train_n,
        evaluation_n,
        float(np.mean(np.square(valid))),
        DiagnosticStatus.MEASURED,
    )


def _nested_evidence(
    rows: Sequence[CandidatePanelObservation], config: CandidateRedundancyConfig
) -> NestedModelEvidence:
    split_policy = config.residualization_policy
    nested_policy = config.nested_model_policy
    if split_policy is None or nested_policy is None:
        raise DiscoveryValidationError("nested evidence requires registered split and model policies")
    train, evaluation, purged = _split(
        rows, split_policy, governed_target_oos=True
    )
    a, b = nested_policy.candidate_a, nested_policy.candidate_b
    baseline = tuple(split_policy.baseline_spec_ids)
    candidates = set(config.candidate_ids)
    common_predictors = baseline + (a, b)
    common_train = tuple(
        row
        for row in train
        if row.target is not None
        and _design(row, common_predictors, candidates) is not None
    )
    common_evaluation = tuple(
        row
        for row in evaluation
        if row.target is not None
        and _design(row, common_predictors, candidates) is not None
    )
    models = (
        _model_result("M0_BASELINE", baseline, common_train, common_evaluation, candidates=candidates, policy=split_policy),
        _model_result("M1_BASELINE_PLUS_A", baseline + (a,), common_train, common_evaluation, candidates=candidates, policy=split_policy),
        _model_result("M2_BASELINE_PLUS_B", baseline + (b,), common_train, common_evaluation, candidates=candidates, policy=split_policy),
        _model_result("M3_BASELINE_PLUS_A_PLUS_B", baseline + (a, b), common_train, common_evaluation, candidates=candidates, policy=split_policy),
    )
    mse = {model.model_id: model.mean_squared_error for model in models}

    def difference(left: str, right: str) -> float | None:
        if mse[left] is None or mse[right] is None:
            return None
        return float(mse[left] - mse[right])

    stronger = None
    if mse["M1_BASELINE_PLUS_A"] is not None and mse["M2_BASELINE_PLUS_B"] is not None:
        stronger = min(float(mse["M1_BASELINE_PLUS_A"]), float(mse["M2_BASELINE_PLUS_B"]))
    combined = mse["M3_BASELINE_PLUS_A_PLUS_B"]
    incremental = IncrementalInformationOverlap(
        "OOS_MEAN_SQUARED_ERROR_REDUCTION",
        difference("M0_BASELINE", "M1_BASELINE_PLUS_A"),
        difference("M0_BASELINE", "M2_BASELINE_PLUS_B"),
        difference("M2_BASELINE_PLUS_B", "M3_BASELINE_PLUS_A_PLUS_B"),
        difference("M1_BASELINE_PLUS_A", "M3_BASELINE_PLUS_A_PLUS_B"),
        None if stronger is None or combined is None else stronger - combined,
    )
    return NestedModelEvidence(
        nested_policy,
        models,
        incremental,
        len(common_train),
        len(common_evaluation),
        purged,
    )


def _breakdown(
    rows: Sequence[CandidatePanelObservation],
    *,
    dimension: str,
    config: CandidateRedundancyConfig,
) -> Mapping[str, Any]:
    groups: dict[str, list[CandidatePanelObservation]] = {}
    for row in rows:
        if dimension == "asset":
            label = row.asset
        elif dimension == "venue":
            label = row.venue
        elif dimension == "regime":
            label = row.regime
        elif dimension in {"calendar:DAY", "calendar:MONTH"}:
            at = utc_datetime(row.evaluation_time, field="evaluation_time")
            label = at.date().isoformat() if dimension.endswith("DAY") else at.strftime("%Y-%m")
        else:
            raise DiscoveryValidationError(f"unknown redundancy breakdown dimension={dimension!r}")
        if label is not None:
            groups.setdefault(label, []).append(row)
    return {
        label: {
            "pearson": _matrix(values, config, CorrelationKind.PEARSON).to_record(),
            "spearman": _matrix(values, config, CorrelationKind.SPEARMAN).to_record(),
        }
        for label, values in sorted(groups.items())
    }


class CandidateRedundancyEngine:
    """Measure pairwise and conditional overlap without declaring REDUNDANT or DISTINCT."""

    def evaluate(
        self,
        observations: Sequence[CandidatePanelObservation],
        *,
        config: CandidateRedundancyConfig,
        created_at: str,
    ) -> CandidateRedundancyEvidence:
        rows = tuple(sorted(observations, key=lambda row: row.evaluation_time))
        times = [utc_datetime(row.evaluation_time, field="evaluation_time") for row in rows]
        period = None
        if times:
            period = (
                utc_text(min(times), field="evaluation_period.start"),
                utc_text(max(times), field="evaluation_period.end"),
            )
        causality_failure = next(
            (
                row
                for row in rows
                if utc_datetime(row.available_time, field="available_time")
                > utc_datetime(row.evaluation_time, field="evaluation_time")
            ),
            None,
        )
        measured_rows = () if causality_failure is not None else rows
        if (
            config.nested_model_policy is not None
            and any(
                row.target is not None
                and (
                    row.target_window_start is None
                    or row.target_window_end is None
                    or row.target_horizon_seconds is None
                )
                for row in measured_rows
            )
        ):
            raise DiscoveryValidationError(
                "governed nested OOS evaluation requires target-window provenance"
            )
        raw_pearson = _matrix(measured_rows, config, CorrelationKind.PEARSON)
        raw_spearman = _matrix(measured_rows, config, CorrelationKind.SPEARMAN)
        partial = residual = None
        nested = None
        if causality_failure is None and config.residualization_policy is not None:
            residual = _residual_matrix(measured_rows, config)
            partial = residual
        if causality_failure is None and config.nested_model_policy is not None:
            nested = _nested_evidence(measured_rows, config)
        breakdowns = {
            dimension: _breakdown(measured_rows, dimension=dimension, config=config)
            for dimension in config.breakdown_dimensions
        }
        if causality_failure is not None:
            status = DiagnosticStatus.CAUSALITY_VIOLATION
            failure_reason = "candidate signal available_time exceeds evaluation_time"
        elif raw_pearson.status is DiagnosticStatus.MEASURED:
            status = DiagnosticStatus.MEASURED
            failure_reason = None
        else:
            status = DiagnosticStatus.INSUFFICIENT_DATA
            failure_reason = raw_pearson.failure_reason
        baselines = (
            ()
            if config.residualization_policy is None
            else tuple(config.residualization_policy.baseline_spec_ids)
        )
        return CandidateRedundancyEvidence(
            tuple(config.candidate_ids),
            tuple(config.dataset_snapshot_ids),
            period,
            config.alignment_policy,
            baselines,
            raw_pearson,
            raw_spearman,
            partial,
            residual,
            nested,
            None if nested is None else nested.incremental_overlap,
            raw_pearson.sample_counts,
            breakdowns.get("regime"),
            breakdowns.get("asset"),
            breakdowns.get("venue"),
            config.diagnostic_family_id,
            config.comparison_count,
            tuple(config.registered_dimensions),
            config.study_manifest_id,
            config.trial_id,
            config.code_identity,
            config.config_identity,
            status,
            created_at,
            failure_reason,
        )


class AlphaCorrelationStatus(str, Enum):
    NOT_ELIGIBLE_PRE_D7 = "NOT_ELIGIBLE_PRE_D7"
    ELIGIBLE_UNMEASURED = "ELIGIBLE_UNMEASURED"


ALPHA_CORRELATION_METRIC_CONTRACT = (
    "expression_return_pearson_correlation",
    "expression_return_spearman_correlation",
    "rolling_correlation",
    "regime_conditioned_correlation",
    "stress_correlation",
    "drawdown_correlation",
    "tail_co_occurrence",
)


@dataclass(frozen=True)
class AlphaCorrelationEvidence:
    alpha_ids: tuple[str, ...]
    d7_trading_expression_exists: bool
    status: AlphaCorrelationStatus
    metrics: Mapping[str, Any]
    code_identity: Mapping[str, Any]
    created_at: str
    failure_reason: str | None
    evidence_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "created_at", utc_text(self.created_at, field="created_at"))
        object.__setattr__(self, "metrics", immutable_mapping(self.metrics, field="metrics"))
        object.__setattr__(
            self, "code_identity", immutable_mapping(self.code_identity, field="code_identity")
        )
        if not self.d7_trading_expression_exists:
            if self.status is not AlphaCorrelationStatus.NOT_ELIGIBLE_PRE_D7 or self.metrics:
                raise DiscoveryValidationError("pre-D7 alpha correlation must be ineligible and metric-free")
        expected = semantic_id("alpha-correlation-evidence", self.semantic_payload())
        if self.evidence_id and self.evidence_id != expected:
            raise DiscoveryValidationError("AlphaCorrelationEvidence identity mismatch")
        object.__setattr__(self, "evidence_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "alpha_ids": list(self.alpha_ids),
            "d7_trading_expression_exists": self.d7_trading_expression_exists,
            "status": self.status.value,
            "metrics": thaw_json(self.metrics),
            "eligible_metric_contract": list(ALPHA_CORRELATION_METRIC_CONTRACT),
            "code_identity": thaw_json(self.code_identity),
            "failure_reason": self.failure_reason,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "evidence_id": self.evidence_id, "created_at": self.created_at}

    @classmethod
    def pre_d7(
        cls,
        *,
        alpha_ids: Sequence[str] = (),
        code_identity: Mapping[str, Any],
        created_at: str,
    ) -> "AlphaCorrelationEvidence":
        return cls(
            tuple(alpha_ids),
            False,
            AlphaCorrelationStatus.NOT_ELIGIBLE_PRE_D7,
            {},
            code_identity,
            created_at,
            "alpha-return correlation requires D7 trading expressions; candidate signals are not alpha returns",
        )
