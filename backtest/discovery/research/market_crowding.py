from __future__ import annotations

import math
from dataclasses import dataclass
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
    EIGENVALUE_TOLERANCE,
    CorrelationKind,
    CorrelationMatrix,
    DiagnosticStatus,
    MissingDataPolicy,
    correlation_matrix,
    immutable_mapping,
    optional_number,
)
from .statistics import distribution_summary


SUPPORTED_PUBLIC_VENUES = (
    "Binance",
    "Hyperliquid",
    "OKX",
    "Bybit",
    "Bitget",
    "Deribit",
)
SUPPORTED_VOLATILITY_COMPONENTS = (
    "realized_volatility_level",
    "volatility_percentile",
    "volatility_change",
)


class EvidenceTaxonomy(str, Enum):
    DIRECT_OBSERVATION = "DIRECT_OBSERVATION"
    MARKET_DERIVED_PROXY = "MARKET_DERIVED_PROXY"
    STRUCTURAL_INFERENCE = "STRUCTURAL_INFERENCE"
    MODEL_INFERENCE = "MODEL_INFERENCE"
    UNOBSERVABLE = "UNOBSERVABLE"


@dataclass(frozen=True)
class MarketProxyObservation:
    evaluation_time: str
    available_time: str
    series: Mapping[str, float | None]
    regime: str | None = None
    volatility_state: Mapping[str, float | None] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "evaluation_time", utc_text(self.evaluation_time, field="evaluation_time")
        )
        object.__setattr__(self, "available_time", utc_text(self.available_time, field="available_time"))
        normalized = {
            require_text(name, field="series key"): optional_number(value, field=f"series.{name}")
            for name, value in self.series.items()
        }
        object.__setattr__(self, "series", MappingProxyType(dict(sorted(normalized.items()))))
        if self.volatility_state is not None:
            volatility = {
                require_text(name, field="volatility_state key"): optional_number(
                    value, field=f"volatility_state.{name}"
                )
                for name, value in self.volatility_state.items()
            }
            object.__setattr__(
                self, "volatility_state", MappingProxyType(dict(sorted(volatility.items())))
            )


@dataclass(frozen=True)
class StressStateSpec:
    name: str
    stress_label: str
    reference_label: str
    regime_spec_id: str = ""
    construction_spec_id: str | None = None

    def __post_init__(self) -> None:
        for field in ("name", "stress_label", "reference_label"):
            object.__setattr__(self, field, require_text(getattr(self, field), field=field))
        if self.stress_label == self.reference_label:
            raise DiscoveryValidationError("stress and reference labels must differ")
        if self.construction_spec_id is not None:
            validate_semantic_id(
                self.construction_spec_id,
                prefix="regime-construction-spec",
                field="construction_spec_id",
            )
        expected = semantic_id(
            "stress-state-spec",
            {
                "name": self.name,
                "stress_label": self.stress_label,
                "reference_label": self.reference_label,
                "construction_spec_id": self.construction_spec_id,
            },
        )
        if self.regime_spec_id and self.regime_spec_id != expected:
            raise DiscoveryValidationError("stress-state specification identity mismatch")
        object.__setattr__(self, "regime_spec_id", expected)

    def to_record(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "stress_label": self.stress_label,
            "reference_label": self.reference_label,
            "regime_spec_id": self.regime_spec_id,
            "construction_spec_id": self.construction_spec_id,
        }


@dataclass(frozen=True)
class MarketCrowdingConfig:
    series_ids: tuple[str, ...] | Sequence[str]
    dataset_snapshot_ids: tuple[str, ...] | Sequence[str]
    diagnostic_family_id: str
    comparison_count: int
    registered_dimensions: tuple[str, ...] | Sequence[str]
    code_identity: Mapping[str, Any]
    minimum_samples: int = 3
    missing_data_policy: MissingDataPolicy | str = MissingDataPolicy.PAIRWISE_COMPLETE
    stress_state_spec: StressStateSpec | None = None
    eigen_top_k: int = 3
    eigenvalue_tolerance: float = EIGENVALUE_TOLERANCE
    venue_series_ids: tuple[str, ...] | Sequence[str] = ()
    volatility_component_ids: tuple[str, ...] | Sequence[str] = ()
    study_manifest_id: str | None = None
    trial_id: str | None = None
    config_identity: str = ""

    def __post_init__(self) -> None:
        series = unique_text_tuple(self.series_ids, field="series_ids", sort_values=False)
        snapshots = unique_text_tuple(
            self.dataset_snapshot_ids, field="dataset_snapshot_ids", sort_values=True
        )
        dimensions = unique_text_tuple(
            self.registered_dimensions, field="registered_dimensions", sort_values=False
        )
        venues = unique_text_tuple(
            self.venue_series_ids,
            field="venue_series_ids",
            allow_empty=True,
            sort_values=False,
        )
        volatility_components = unique_text_tuple(
            self.volatility_component_ids,
            field="volatility_component_ids",
            allow_empty=True,
            sort_values=False,
        )
        if set(venues) - set(SUPPORTED_PUBLIC_VENUES):
            raise DiscoveryValidationError(
                "cross-venue synchronization supports the registered six public venues only"
            )
        if set(venues) - set(series):
            raise DiscoveryValidationError("venue series must also be registered market series")
        if set(volatility_components) - set(SUPPORTED_VOLATILITY_COMPONENTS):
            raise DiscoveryValidationError("unknown registered volatility component")
        object.__setattr__(self, "series_ids", series)
        object.__setattr__(self, "dataset_snapshot_ids", snapshots)
        object.__setattr__(self, "registered_dimensions", dimensions)
        object.__setattr__(self, "venue_series_ids", venues)
        object.__setattr__(self, "volatility_component_ids", volatility_components)
        object.__setattr__(self, "missing_data_policy", MissingDataPolicy(self.missing_data_policy))
        object.__setattr__(
            self, "diagnostic_family_id", require_text(self.diagnostic_family_id, field="diagnostic_family_id")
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
        if (
            self.stress_state_spec is not None
            and (self.study_manifest_id is not None or self.trial_id is not None)
        ):
            if self.stress_state_spec.construction_spec_id is None:
                raise DiscoveryValidationError(
                    "governed stress diagnostics require RegimeConstructionSpec provenance"
                )
            if self.comparison_count < 2:
                raise DiscoveryValidationError(
                    "comparison_count under-reports primary and stress diagnostics"
                )
        if type(self.eigen_top_k) is not int or self.eigen_top_k < 1:
            raise DiscoveryValidationError("eigen_top_k must be a positive integer")
        if not math.isfinite(self.eigenvalue_tolerance) or self.eigenvalue_tolerance < 0:
            raise DiscoveryValidationError("eigenvalue_tolerance must be non-negative and finite")
        object.__setattr__(
            self, "code_identity", immutable_mapping(self.code_identity, field="code_identity")
        )
        expected = semantic_id("market-crowding-config", self.semantic_payload())
        if self.config_identity and self.config_identity != expected:
            raise DiscoveryValidationError("market crowding config identity mismatch")
        object.__setattr__(self, "config_identity", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "series_ids": list(self.series_ids),
            "dataset_snapshot_ids": list(self.dataset_snapshot_ids),
            "diagnostic_family_id": self.diagnostic_family_id,
            "comparison_count": self.comparison_count,
            "registered_dimensions": list(self.registered_dimensions),
            "minimum_samples": self.minimum_samples,
            "missing_data_policy": self.missing_data_policy.value,
            "stress_state_spec": None
            if self.stress_state_spec is None
            else self.stress_state_spec.to_record(),
            "eigen_top_k": self.eigen_top_k,
            "eigenvalue_tolerance": self.eigenvalue_tolerance,
            "venue_series_ids": list(self.venue_series_ids),
            "volatility_component_ids": list(self.volatility_component_ids),
            "study_manifest_id": self.study_manifest_id,
            "trial_id": self.trial_id,
            "code_identity": thaw_json(self.code_identity),
        }


@dataclass(frozen=True)
class PairwiseCorrelationSummary:
    pair_count: int
    mean: float | None
    median: float | None
    upper_quartile: float | None
    upper_decile: float | None
    status: DiagnosticStatus

    def to_record(self) -> dict[str, Any]:
        return {
            "pair_count": self.pair_count,
            "mean": self.mean,
            "median": self.median,
            "upper_quartile": self.upper_quartile,
            "upper_decile": self.upper_decile,
            "status": self.status.value,
        }


@dataclass(frozen=True)
class CorrelationConcentrationEvidence:
    eigenvalues_descending: tuple[float, ...]
    largest_eigenvalue_share: float | None
    top_k: int
    top_k_eigenvalue_share: float | None
    effective_rank: float | None
    complete_case_samples: int
    eigenvalue_tolerance: float
    negative_eigenvalues_clipped: int
    status: DiagnosticStatus
    failure_reason: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "eigenvalues_descending": list(self.eigenvalues_descending),
            "largest_eigenvalue_share": self.largest_eigenvalue_share,
            "top_k": self.top_k,
            "top_k_eigenvalue_share": self.top_k_eigenvalue_share,
            "effective_rank": self.effective_rank,
            "complete_case_samples": self.complete_case_samples,
            "normalization": "EIGENVALUE_DIVIDED_BY_SUM_EIGENVALUES",
            "eigenvalue_tolerance": self.eigenvalue_tolerance,
            "negative_eigenvalues_clipped": self.negative_eigenvalues_clipped,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True)
class StressCorrelationDeltaEvidence:
    stress_state_spec: StressStateSpec
    stress_matrix: CorrelationMatrix
    reference_matrix: CorrelationMatrix
    stress_mean_pairwise_correlation: float | None
    reference_mean_pairwise_correlation: float | None
    delta: float | None
    status: DiagnosticStatus
    stress_pair_set: tuple[str, ...] = ()
    reference_pair_set: tuple[str, ...] = ()
    common_pair_set: tuple[str, ...] = ()

    def to_record(self) -> dict[str, Any]:
        return {
            "stress_state_spec": self.stress_state_spec.to_record(),
            "stress_matrix": self.stress_matrix.to_record(),
            "reference_matrix": self.reference_matrix.to_record(),
            "stress_mean_pairwise_correlation": self.stress_mean_pairwise_correlation,
            "reference_mean_pairwise_correlation": self.reference_mean_pairwise_correlation,
            "stress_correlation_delta": self.delta,
            "formula": "MEAN_PAIRWISE_CORR_STRESS_MINUS_MEAN_PAIRWISE_CORR_REFERENCE",
            "status": self.status.value,
            "stress_pair_set": list(self.stress_pair_set),
            "reference_pair_set": list(self.reference_pair_set),
            "common_pair_set": list(self.common_pair_set),
            "pair_comparability": "COMMON_PAIR_SET",
        }


@dataclass(frozen=True)
class CrossVenueSynchronizationEvidence:
    venues: tuple[str, ...]
    synchronization_matrix: CorrelationMatrix | None
    median_cross_venue_correlation: float | None
    correlation_concentration: CorrelationConcentrationEvidence | None
    status: DiagnosticStatus
    failure_reason: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "venues": list(self.venues),
            "synchronization_matrix": None
            if self.synchronization_matrix is None
            else self.synchronization_matrix.to_record(),
            "median_cross_venue_correlation": self.median_cross_venue_correlation,
            "correlation_concentration": None
            if self.correlation_concentration is None
            else self.correlation_concentration.to_record(),
            "status": self.status.value,
            "failure_reason": self.failure_reason,
            "inference_boundary": "MARKET_SYNCHRONIZATION_IS_NOT_COMPETITOR_STRATEGY_SYNCHRONIZATION",
        }


@dataclass(frozen=True)
class MarketCrowdingProxyEvidence:
    dataset_snapshot_ids: tuple[str, ...]
    evaluation_period: tuple[str, str] | None
    series_ids: tuple[str, ...]
    evidence_taxonomy: EvidenceTaxonomy
    pairwise_correlation_matrix: CorrelationMatrix
    pairwise_summary: PairwiseCorrelationSummary
    stress_correlation_delta: StressCorrelationDeltaEvidence | None
    correlation_concentration: CorrelationConcentrationEvidence
    cross_venue_synchronization: CrossVenueSynchronizationEvidence | None
    volatility_components: Mapping[str, Any]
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
        object.__setattr__(
            self,
            "volatility_components",
            immutable_mapping(self.volatility_components, field="volatility_components"),
        )
        object.__setattr__(
            self, "code_identity", immutable_mapping(self.code_identity, field="code_identity")
        )
        if self.evidence_taxonomy is not EvidenceTaxonomy.MARKET_DERIVED_PROXY:
            raise DiscoveryValidationError("F2R0 crowding measurements are market-derived proxies")
        expected = semantic_id("market-crowding-proxy-evidence", self.semantic_payload())
        if self.evidence_id and self.evidence_id != expected:
            raise DiscoveryValidationError("MarketCrowdingProxyEvidence identity mismatch")
        object.__setattr__(self, "evidence_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "dataset_snapshot_ids": list(self.dataset_snapshot_ids),
            "evaluation_period": None if self.evaluation_period is None else list(self.evaluation_period),
            "series_ids": list(self.series_ids),
            "evidence_taxonomy": self.evidence_taxonomy.value,
            "pairwise_correlation_matrix": self.pairwise_correlation_matrix.to_record(),
            "pairwise_summary": self.pairwise_summary.to_record(),
            "stress_correlation_delta": None
            if self.stress_correlation_delta is None
            else self.stress_correlation_delta.to_record(),
            "correlation_concentration": self.correlation_concentration.to_record(),
            "cross_venue_synchronization": None
            if self.cross_venue_synchronization is None
            else self.cross_venue_synchronization.to_record(),
            "volatility_components": thaw_json(self.volatility_components),
            "diagnostic_family_id": self.diagnostic_family_id,
            "comparison_count": self.comparison_count,
            "registered_dimensions": list(self.registered_dimensions),
            "study_manifest_id": self.study_manifest_id,
            "trial_id": self.trial_id,
            "code_identity": thaw_json(self.code_identity),
            "config_identity": self.config_identity,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
            "ttc": None,
            "competitor_positions_observed": False,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "evidence_id": self.evidence_id, "created_at": self.created_at}


def _off_diagonal_values(matrix: CorrelationMatrix) -> list[float]:
    values = []
    for row_index, row in enumerate(matrix.values):
        for column_index in range(row_index + 1, len(row)):
            if row[column_index] is not None:
                values.append(float(row[column_index]))
    return values


def _summary(matrix: CorrelationMatrix) -> PairwiseCorrelationSummary:
    values = _off_diagonal_values(matrix)
    if not values:
        return PairwiseCorrelationSummary(
            0, None, None, None, None, DiagnosticStatus.INSUFFICIENT_DATA
        )
    return PairwiseCorrelationSummary(
        len(values),
        float(np.mean(values)),
        float(np.median(values)),
        float(np.quantile(values, 0.75)),
        float(np.quantile(values, 0.90)),
        DiagnosticStatus.MEASURED,
    )


def _concentration(
    rows: Sequence[MarketProxyObservation],
    *,
    labels: Sequence[str],
    minimum_samples: int,
    top_k: int,
    tolerance: float,
) -> CorrelationConcentrationEvidence:
    if len(labels) < 2:
        return CorrelationConcentrationEvidence(
            (), None, top_k, None, None, 0, tolerance, 0,
            DiagnosticStatus.INSUFFICIENT_SERIES, "at least two series are required"
        )
    complete = []
    for row in rows:
        values = [row.series.get(label) for label in labels]
        if all(value is not None for value in values):
            complete.append([float(value) for value in values])
    if len(complete) < minimum_samples:
        return CorrelationConcentrationEvidence(
            (), None, top_k, None, None, len(complete), tolerance, 0,
            DiagnosticStatus.INSUFFICIENT_DATA, "insufficient listwise-complete observations"
        )
    data = np.asarray(complete, dtype=np.float64)
    if np.any(np.var(data, axis=0) <= 1e-14):
        return CorrelationConcentrationEvidence(
            (), None, top_k, None, None, len(complete), tolerance, 0,
            DiagnosticStatus.UNDEFINED_CONSTANT_INPUT, "correlation concentration has a constant series"
        )
    matrix = np.corrcoef(data, rowvar=False)
    matrix = (matrix + matrix.T) / 2.0
    eigenvalues = np.linalg.eigvalsh(matrix)
    if np.any(eigenvalues < -tolerance):
        return CorrelationConcentrationEvidence(
            tuple(float(value) for value in sorted(eigenvalues, reverse=True)),
            None, top_k, None, None, len(complete), tolerance, 0,
            DiagnosticStatus.NUMERICAL_INVALID,
            "correlation matrix has a materially negative eigenvalue",
        )
    clipped_count = int(np.sum((eigenvalues < 0) & (eigenvalues >= -tolerance)))
    eigenvalues = np.where(eigenvalues < 0, 0.0, eigenvalues)
    eigenvalues = np.sort(eigenvalues)[::-1]
    total = float(np.sum(eigenvalues))
    if total <= 0:
        return CorrelationConcentrationEvidence(
            tuple(float(value) for value in eigenvalues),
            None, top_k, None, None, len(complete), tolerance, clipped_count,
            DiagnosticStatus.NUMERICAL_INVALID, "eigenvalue mass is zero"
        )
    probabilities = eigenvalues / total
    positive = probabilities[probabilities > 0]
    effective_rank = float(np.exp(-np.sum(positive * np.log(positive))))
    return CorrelationConcentrationEvidence(
        tuple(float(value) for value in eigenvalues),
        float(eigenvalues[0] / total),
        top_k,
        float(np.sum(eigenvalues[: min(top_k, len(eigenvalues))]) / total),
        effective_rank,
        len(complete),
        tolerance,
        clipped_count,
        DiagnosticStatus.MEASURED,
    )


def _matrix(
    rows: Sequence[MarketProxyObservation], labels: Sequence[str], config: MarketCrowdingConfig
) -> CorrelationMatrix:
    return correlation_matrix(
        [row.series for row in rows],
        labels=labels,
        kind=CorrelationKind.PEARSON,
        missing_data_policy=config.missing_data_policy,
        minimum_samples=config.minimum_samples,
    )


def _stress(
    rows: Sequence[MarketProxyObservation], config: MarketCrowdingConfig
) -> StressCorrelationDeltaEvidence | None:
    spec = config.stress_state_spec
    if spec is None:
        return None
    stress_rows = [row for row in rows if row.regime == spec.stress_label]
    reference_rows = [row for row in rows if row.regime == spec.reference_label]
    stress_matrix = _matrix(stress_rows, config.series_ids, config)
    reference_matrix = _matrix(reference_rows, config.series_ids, config)
    def pairs(matrix: CorrelationMatrix) -> dict[str, float]:
        values: dict[str, float] = {}
        for left_index, left in enumerate(matrix.labels):
            for right_index in range(left_index + 1, len(matrix.labels)):
                value = matrix.values[left_index][right_index]
                if value is not None:
                    key = f"{left}|{matrix.labels[right_index]}"
                    values[key] = float(value)
        return values

    stress_pairs = pairs(stress_matrix)
    reference_pairs = pairs(reference_matrix)
    common = tuple(sorted(set(stress_pairs).intersection(reference_pairs)))
    delta = None
    stress_mean = reference_mean = None
    if common:
        stress_mean = float(np.mean([stress_pairs[key] for key in common]))
        reference_mean = float(np.mean([reference_pairs[key] for key in common]))
        delta = stress_mean - reference_mean
    status = DiagnosticStatus.MEASURED if delta is not None else DiagnosticStatus.INSUFFICIENT_DATA
    return StressCorrelationDeltaEvidence(
        spec,
        stress_matrix,
        reference_matrix,
        stress_mean,
        reference_mean,
        delta,
        status,
        tuple(sorted(stress_pairs)),
        tuple(sorted(reference_pairs)),
        common,
    )


def _volatility(
    rows: Sequence[MarketProxyObservation], names: Sequence[str]
) -> Mapping[str, Any]:
    return {
        name: distribution_summary(
            [None if row.volatility_state is None else row.volatility_state.get(name) for row in rows]
        ).to_record()
        for name in names
    }


class MarketDerivedCrowdingProxyEngine:
    """Neutral public-market synchronization diagnostics; no proprietary crowding score or TTC."""

    def evaluate(
        self,
        observations: Sequence[MarketProxyObservation],
        *,
        config: MarketCrowdingConfig,
        created_at: str,
    ) -> MarketCrowdingProxyEvidence:
        rows = tuple(sorted(observations, key=lambda row: row.evaluation_time))
        times = [utc_datetime(row.evaluation_time, field="evaluation_time") for row in rows]
        period = None
        if times:
            period = (
                utc_text(min(times), field="evaluation_period.start"),
                utc_text(max(times), field="evaluation_period.end"),
            )
        causality_failure = any(
            utc_datetime(row.available_time, field="available_time")
            > utc_datetime(row.evaluation_time, field="evaluation_time")
            for row in rows
        )
        measured_rows = () if causality_failure else rows
        matrix = _matrix(measured_rows, config.series_ids, config)
        summary = _summary(matrix)
        concentration = _concentration(
            measured_rows,
            labels=config.series_ids,
            minimum_samples=config.minimum_samples,
            top_k=config.eigen_top_k,
            tolerance=config.eigenvalue_tolerance,
        )
        stress = _stress(measured_rows, config)
        cross_venue = None
        if config.venue_series_ids:
            if len(config.venue_series_ids) < 2:
                cross_venue = CrossVenueSynchronizationEvidence(
                    tuple(config.venue_series_ids),
                    None,
                    None,
                    None,
                    DiagnosticStatus.INSUFFICIENT_SERIES,
                    "cross-venue synchronization requires at least two venues",
                )
            else:
                venue_matrix = _matrix(measured_rows, config.venue_series_ids, config)
                venue_summary = _summary(venue_matrix)
                venue_concentration = _concentration(
                    measured_rows,
                    labels=config.venue_series_ids,
                    minimum_samples=config.minimum_samples,
                    top_k=config.eigen_top_k,
                    tolerance=config.eigenvalue_tolerance,
                )
                cross_venue = CrossVenueSynchronizationEvidence(
                    tuple(config.venue_series_ids),
                    venue_matrix,
                    venue_summary.median,
                    venue_concentration,
                    venue_matrix.status,
                    venue_matrix.failure_reason,
                )
        if causality_failure:
            status = DiagnosticStatus.CAUSALITY_VIOLATION
            failure_reason = "market proxy available_time exceeds evaluation_time"
        elif len(config.series_ids) < 2:
            status = DiagnosticStatus.INSUFFICIENT_SERIES
            failure_reason = "at least two registered series are required"
        else:
            status = matrix.status
            failure_reason = matrix.failure_reason
        return MarketCrowdingProxyEvidence(
            tuple(config.dataset_snapshot_ids),
            period,
            tuple(config.series_ids),
            EvidenceTaxonomy.MARKET_DERIVED_PROXY,
            matrix,
            summary,
            stress,
            concentration,
            cross_venue,
            _volatility(measured_rows, config.volatility_component_ids),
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
