from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from backtest.discovery.research import (
    AlphaCorrelationEvidence,
    DiagnosticStatus,
    InformationDiagnosticsReport,
    MarketCrowdingConfig,
    MarketDerivedCrowdingProxyEngine,
    MarketProxyObservation,
    StressStateSpec,
)
from backtest.discovery.research.market_crowding import SUPPORTED_PUBLIC_VENUES


CREATED_AT = "2030-01-01T00:00:00Z"
START = datetime(2030, 1, 1, tzinfo=timezone.utc)


def observations(
    data: np.ndarray,
    labels: tuple[str, ...],
    *,
    regimes: list[str | None] | None = None,
    missing: dict[tuple[int, str], None] | None = None,
) -> tuple[MarketProxyObservation, ...]:
    rows = []
    for index, values in enumerate(data):
        at = START + timedelta(minutes=index)
        series = {label: float(value) for label, value in zip(labels, values)}
        for (row_index, label), replacement in (missing or {}).items():
            if row_index == index:
                series[label] = replacement
        rows.append(
            MarketProxyObservation(
                at.isoformat(),
                at.isoformat(),
                series,
                regime=None if regimes is None else regimes[index],
                volatility_state={
                    "realized_volatility_level": float(abs(values[0])),
                    "volatility_percentile": float(index / max(1, len(data) - 1)),
                    "volatility_change": 0.0 if index == 0 else float(values[0] - data[index - 1, 0]),
                },
            )
        )
    return tuple(rows)


def config(labels: tuple[str, ...], **overrides: object) -> MarketCrowdingConfig:
    values = {
        "series_ids": labels,
        "dataset_snapshot_ids": ("dataset-snapshot:" + "3" * 64,),
        "diagnostic_family_id": "diagnostic-family:synthetic-crowding-v1",
        "comparison_count": 1,
        "registered_dimensions": ("series",),
        "code_identity": {"git_head": "d" * 40, "dirty": False},
        "minimum_samples": 10,
        "eigen_top_k": 2,
        "volatility_component_ids": (
            "realized_volatility_level",
            "volatility_percentile",
            "volatility_change",
        ),
    }
    values.update(overrides)
    return MarketCrowdingConfig(**values)  # type: ignore[arg-type]


def test_independent_system_has_uniform_spectrum_and_high_effective_rank() -> None:
    rng = np.random.default_rng(101)
    labels = ("S1", "S2", "S3", "S4")
    evidence = MarketDerivedCrowdingProxyEngine().evaluate(
        observations(rng.normal(size=(2000, 4)), labels),
        config=config(labels),
        created_at=CREATED_AT,
    )
    assert evidence.status is DiagnosticStatus.MEASURED
    assert evidence.pairwise_summary.mean == pytest.approx(0.0, abs=0.04)
    assert evidence.correlation_concentration.largest_eigenvalue_share == pytest.approx(0.25, abs=0.03)
    assert evidence.correlation_concentration.effective_rank == pytest.approx(4.0, abs=0.08)


def test_high_synchronization_dominant_component_and_singular_matrix() -> None:
    rng = np.random.default_rng(103)
    labels = ("S1", "S2", "S3", "S4")
    common = rng.normal(size=300)
    synchronized = np.column_stack(
        [common + rng.normal(scale=0.01, size=300) for _ in labels]
    )
    evidence = MarketDerivedCrowdingProxyEngine().evaluate(
        observations(synchronized, labels), config=config(labels), created_at=CREATED_AT
    )
    assert evidence.pairwise_summary.mean is not None and evidence.pairwise_summary.mean > 0.999
    assert evidence.correlation_concentration.largest_eigenvalue_share is not None
    assert evidence.correlation_concentration.largest_eigenvalue_share > 0.99
    assert evidence.correlation_concentration.effective_rank is not None
    assert evidence.correlation_concentration.effective_rank < 1.1

    singular = np.column_stack([common, common, common, common])
    singular_evidence = MarketDerivedCrowdingProxyEngine().evaluate(
        observations(singular, labels), config=config(labels), created_at=CREATED_AT
    )
    assert singular_evidence.status is DiagnosticStatus.MEASURED
    assert singular_evidence.correlation_concentration.effective_rank == pytest.approx(1.0)


def test_registered_stress_state_increases_pairwise_correlation() -> None:
    rng = np.random.default_rng(107)
    labels = ("S1", "S2", "S3")
    reference = rng.normal(size=(150, 3))
    common = rng.normal(size=150)
    stress = np.column_stack(
        [common + rng.normal(scale=0.05, size=150) for _ in labels]
    )
    data = np.vstack([reference, stress])
    regimes = ["REFERENCE"] * len(reference) + ["STRESS"] * len(stress)
    evidence = MarketDerivedCrowdingProxyEngine().evaluate(
        observations(data, labels, regimes=regimes),
        config=config(
            labels,
            stress_state_spec=StressStateSpec("registered-stress-v1", "STRESS", "REFERENCE"),
        ),
        created_at=CREATED_AT,
    )
    delta = evidence.stress_correlation_delta
    assert delta is not None and delta.status is DiagnosticStatus.MEASURED
    assert delta.delta is not None and delta.delta > 0.85


def test_missing_series_and_insufficient_series_are_explicit() -> None:
    rng = np.random.default_rng(109)
    labels = ("S1", "S2", "S3")
    missing = {(index, "S3"): None for index in range(100)}
    evidence = MarketDerivedCrowdingProxyEngine().evaluate(
        observations(rng.normal(size=(100, 3)), labels, missing=missing),
        config=config(labels),
        created_at=CREATED_AT,
    )
    assert evidence.pairwise_correlation_matrix.values[0][2] is None
    assert evidence.correlation_concentration.status is DiagnosticStatus.INSUFFICIENT_DATA
    one = MarketDerivedCrowdingProxyEngine().evaluate(
        observations(rng.normal(size=(100, 1)), ("ONLY",)),
        config=config(("ONLY",)),
        created_at=CREATED_AT,
    )
    assert one.status is DiagnosticStatus.INSUFFICIENT_SERIES
    assert one.pairwise_summary.mean is None
    constant = np.column_stack([np.ones(100), rng.normal(size=100)])
    undefined = MarketDerivedCrowdingProxyEngine().evaluate(
        observations(constant, ("CONSTANT", "VARIABLE")),
        config=config(("CONSTANT", "VARIABLE")),
        created_at=CREATED_AT,
    )
    assert undefined.pairwise_correlation_matrix.values[0][1] is None
    assert undefined.correlation_concentration.status is DiagnosticStatus.UNDEFINED_CONSTANT_INPUT


def test_six_venue_alignment_synchronization_and_deterministic_rerun() -> None:
    rng = np.random.default_rng(113)
    venues = tuple(SUPPORTED_PUBLIC_VENUES)
    common = rng.normal(size=200)
    data = np.column_stack(
        [common + rng.normal(scale=0.1, size=200) for _ in venues]
    )
    selected_config = config(venues, venue_series_ids=venues, comparison_count=6)
    engine = MarketDerivedCrowdingProxyEngine()
    first = engine.evaluate(observations(data, venues), config=selected_config, created_at=CREATED_AT)
    second = engine.evaluate(observations(data, venues), config=selected_config, created_at=CREATED_AT)
    assert first.to_record() == second.to_record()
    cross = first.cross_venue_synchronization
    assert cross is not None and cross.status is DiagnosticStatus.MEASURED
    assert cross.median_cross_venue_correlation is not None
    assert cross.median_cross_venue_correlation > 0.98
    assert cross.synchronization_matrix is not None
    assert cross.synchronization_matrix.labels == venues


def test_causality_failure_suppresses_crowding_measurement() -> None:
    rows = list(observations(np.arange(30, dtype=float).reshape(10, 3), ("S1", "S2", "S3")))
    first = rows[0]
    rows[0] = MarketProxyObservation(
        first.evaluation_time,
        (START + timedelta(seconds=1)).isoformat(),
        first.series,
    )
    evidence = MarketDerivedCrowdingProxyEngine().evaluate(
        rows, config=config(("S1", "S2", "S3")), created_at=CREATED_AT
    )
    assert evidence.status is DiagnosticStatus.CAUSALITY_VIOLATION
    assert evidence.pairwise_summary.mean is None


def test_decomposed_volatility_components_and_synthetic_report_formatting() -> None:
    rng = np.random.default_rng(127)
    labels = ("S1", "S2", "S3")
    evidence = MarketDerivedCrowdingProxyEngine().evaluate(
        observations(rng.normal(size=(100, 3)), labels),
        config=config(labels),
        created_at=CREATED_AT,
    )
    assert set(evidence.volatility_components) == {
        "realized_volatility_level",
        "volatility_change",
        "volatility_percentile",
    }
    assert "crowding_score" not in evidence.to_record()
    assert evidence.to_record()["ttc"] is None
    with pytest.raises(TypeError):
        evidence.volatility_components["proprietary_score"] = 1.0  # type: ignore[index]

    alpha = AlphaCorrelationEvidence.pre_d7(
        code_identity={"git_head": "d" * 40, "dirty": False}, created_at=CREATED_AT
    )
    report = InformationDiagnosticsReport.build(
        candidate_identity="SYNTHETIC_FORMATTING_FIXTURE",
        dataset_snapshot_ids=evidence.dataset_snapshot_ids,
        crowding_evidence=evidence,
        alpha_correlation_evidence=alpha,
        warnings=("synthetic evidence only", "overlap must be reviewed"),
    )
    assert "## Crowding proxies" in report.markdown
    assert "alpha-return correlation -> D7: NOT_ELIGIBLE_PRE_D7" in report.markdown
    assert "policy correlation -> F3B" in report.markdown
    assert "Candidate correlation is not alpha-return correlation" in report.markdown
    assert report.report_id.startswith("information-diagnostics-report:")
