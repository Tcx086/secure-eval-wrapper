from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from backtest.discovery.research import (
    AlphaCorrelationEvidence,
    AlphaCorrelationStatus,
    CandidatePanelObservation,
    CandidateRedundancyConfig,
    CandidateRedundancyEngine,
    DiagnosticStatus,
    InformationDiagnosticsEvidenceRegistry,
    NestedModelPolicy,
    ResidualizationPolicy,
)


CREATED_AT = "2030-01-01T00:00:00Z"
START = datetime(2030, 1, 1, tzinfo=timezone.utc)


def panel(
    a: np.ndarray,
    b: np.ndarray,
    *,
    baseline: np.ndarray | None = None,
    target: np.ndarray | None = None,
) -> tuple[CandidatePanelObservation, ...]:
    result = []
    for index, (left, right) in enumerate(zip(a, b)):
        at = START + timedelta(minutes=index)
        result.append(
            CandidatePanelObservation(
                at.isoformat(),
                at.isoformat(),
                {"A": float(left), "B": float(right)},
                {"RV": 0.0 if baseline is None else float(baseline[index])},
                None if target is None else float(target[index]),
                asset="BTC" if index % 2 == 0 else "ETH",
                venue="Binance" if index % 2 == 0 else "OKX",
                regime="LOW" if index < len(a) // 2 else "HIGH",
                target_window_start=None if target is None else at.isoformat(),
                target_window_end=None if target is None else (at + timedelta(minutes=1)).isoformat(),
                target_horizon_seconds=None if target is None else 60,
            )
        )
    return tuple(result)


def split_policy() -> ResidualizationPolicy:
    return ResidualizationPolicy(
        ("RV",),
        (START + timedelta(minutes=39)).isoformat(),
        (START + timedelta(minutes=40)).isoformat(),
        minimum_train_samples=20,
        minimum_evaluation_samples=20,
    )


def config(**overrides: object) -> CandidateRedundancyConfig:
    values = {
        "candidate_ids": ("A", "B"),
        "dataset_snapshot_ids": ("dataset-snapshot:" + "2" * 64,),
        "diagnostic_family_id": "diagnostic-family:synthetic-redundancy-v1",
        "comparison_count": 2,
        "registered_dimensions": ("candidate_pair",),
        "code_identity": {"git_head": "b" * 40, "dirty": False},
        "minimum_samples": 10,
    }
    values.update(overrides)
    return CandidateRedundancyConfig(**values)  # type: ignore[arg-type]


def off_diagonal(evidence: object, attribute: str = "raw_pearson_matrix") -> float:
    matrix = getattr(evidence, attribute)
    value = matrix.values[0][1]
    assert value is not None
    return value


def test_cases_a_b_and_c_raw_signal_correlation() -> None:
    engine = CandidateRedundancyEngine()
    values = np.linspace(-2, 2, 100)
    identical = engine.evaluate(panel(values, values), config=config(), created_at=CREATED_AT)
    inverse = engine.evaluate(panel(values, -values), config=config(), created_at=CREATED_AT)
    rng = np.random.default_rng(7)
    independent = engine.evaluate(
        panel(rng.normal(size=500), rng.normal(size=500)),
        config=config(),
        created_at=CREATED_AT,
    )
    assert off_diagonal(identical) == pytest.approx(1.0)
    assert off_diagonal(inverse) == pytest.approx(-1.0)
    assert abs(off_diagonal(inverse)) == pytest.approx(1.0)
    assert abs(off_diagonal(independent)) < 0.12
    assert identical.raw_spearman_matrix.values[0][1] == pytest.approx(1.0)
    assert not hasattr(identical, "verdict")


def test_case_d_residualization_removes_shared_rv_proxy() -> None:
    rng = np.random.default_rng(11)
    baseline = rng.normal(size=80)
    a = 4.0 * baseline + rng.normal(scale=0.4, size=80)
    b = 3.0 * baseline + rng.normal(scale=0.4, size=80)
    evidence = CandidateRedundancyEngine().evaluate(
        panel(a, b, baseline=baseline),
        config=config(residualization_policy=split_policy()),
        created_at=CREATED_AT,
    )
    assert off_diagonal(evidence) > 0.95
    residual = off_diagonal(evidence, "residual_corr_matrix")
    assert abs(residual) < 0.35
    assert evidence.partial_corr_matrix is not None
    assert evidence.baseline_spec_ids == ("RV",)


def test_case_e_a_adds_unique_oos_information_b_does_not() -> None:
    rng = np.random.default_rng(19)
    n = 80
    baseline = rng.normal(size=n)
    a = rng.normal(size=n)
    b = rng.normal(size=n)
    target = 0.5 * baseline + 2.5 * a + rng.normal(scale=0.05, size=n)
    evidence = CandidateRedundancyEngine().evaluate(
        panel(a, b, baseline=baseline, target=target),
        config=config(
            residualization_policy=split_policy(),
            nested_model_policy=NestedModelPolicy("A", "B"),
        ),
        created_at=CREATED_AT,
    )
    overlap = evidence.incremental_metric_overlap
    assert overlap is not None
    assert overlap.a_beyond_baseline is not None and overlap.a_beyond_baseline > 1.0
    assert overlap.a_beyond_b is not None and overlap.a_beyond_b > 1.0
    assert overlap.b_beyond_a is not None and abs(overlap.b_beyond_a) < 0.02
    assert evidence.nested_model_evidence is not None
    assert all(model.status is DiagnosticStatus.MEASURED for model in evidence.nested_model_evidence.models)


def test_case_f_same_incremental_information_combination_adds_little() -> None:
    rng = np.random.default_rng(23)
    n = 80
    baseline = rng.normal(size=n)
    latent = rng.normal(size=n)
    a = latent
    b = latent
    target = baseline + 3.0 * latent + rng.normal(scale=0.01, size=n)
    evidence = CandidateRedundancyEngine().evaluate(
        panel(a, b, baseline=baseline, target=target),
        config=config(
            residualization_policy=split_policy(),
            nested_model_policy=NestedModelPolicy("A", "B"),
        ),
        created_at=CREATED_AT,
    )
    overlap = evidence.incremental_metric_overlap
    assert overlap is not None
    assert overlap.combined_beyond_stronger_individual == pytest.approx(0.0, abs=1e-12)


def test_registered_breakdowns_determinism_and_evidence_registry(tmp_path) -> None:
    values = np.linspace(-3, 3, 80)
    engine = CandidateRedundancyEngine()
    selected_config = config(breakdown_dimensions=("asset", "venue", "regime", "calendar:DAY"))
    first = engine.evaluate(panel(values, values), config=selected_config, created_at=CREATED_AT)
    second = engine.evaluate(panel(values, values), config=selected_config, created_at=CREATED_AT)
    assert first.to_record() == second.to_record()
    assert first.asset_breakdown is not None
    assert first.venue_breakdown is not None
    assert first.regime_breakdown is not None
    registry = InformationDiagnosticsEvidenceRegistry(tmp_path / "evidence")
    path = registry.register(first)
    assert path.is_file()
    assert registry.register(first) == path


def test_causality_failure_suppresses_measurement() -> None:
    values = np.linspace(-1, 1, 20)
    values_panel = list(panel(values, values))
    first = values_panel[0]
    values_panel[0] = CandidatePanelObservation(
        first.evaluation_time,
        (START + timedelta(seconds=1)).isoformat(),
        first.signals,
        first.baselines,
    )
    evidence = CandidateRedundancyEngine().evaluate(
        values_panel, config=config(), created_at=CREATED_AT
    )
    assert evidence.status is DiagnosticStatus.CAUSALITY_VIOLATION
    assert evidence.raw_pearson_matrix.values[0][1] is None


def test_alpha_correlation_contract_is_guarded_before_d7() -> None:
    evidence = AlphaCorrelationEvidence.pre_d7(
        code_identity={"git_head": "c" * 40, "dirty": False}, created_at=CREATED_AT
    )
    assert evidence.status is AlphaCorrelationStatus.NOT_ELIGIBLE_PRE_D7
    assert evidence.metrics == {}
    assert evidence.d7_trading_expression_exists is False
