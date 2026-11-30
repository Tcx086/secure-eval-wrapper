from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from backtest.discovery.research import (
    AlignedICObservation,
    DiagnosticStatus,
    FixedWindowPolicy,
    HorizonSpec,
    InformationCoefficientConfig,
    InformationCoefficientEngine,
    InformationCoefficientType,
    MissingDataPolicy,
    RegimeSpec,
)
from backtest.discovery.validation import DiscoveryValidationError


CREATED_AT = "2030-01-01T00:00:00Z"


def config(
    ic_type: InformationCoefficientType = InformationCoefficientType.PEARSON,
    **overrides: object,
) -> InformationCoefficientConfig:
    values = {
        "feature_spec_id": "feature:synthetic-x-v1",
        "outcome_spec_id": "outcome:synthetic-y-v1",
        "dataset_snapshot_ids": ("dataset-snapshot:" + "1" * 64,),
        "ic_type": ic_type,
        "horizon_seconds": 60.0,
        "diagnostic_family_id": "diagnostic-family:synthetic-ic-v1",
        "comparison_count": 1,
        "registered_dimensions": ("horizon",),
        "code_identity": {"git_head": "a" * 40, "dirty": False},
        "minimum_samples": 3,
    }
    values.update(overrides)
    return InformationCoefficientConfig(**values)  # type: ignore[arg-type]


def rows(
    x: list[float | None],
    y: list[float | None],
    *,
    horizon: float = 60.0,
    spacing: float = 30.0,
    regimes: list[str | None] | None = None,
    assets: list[str | None] | None = None,
    venues: list[str | None] | None = None,
) -> tuple[AlignedICObservation, ...]:
    start = datetime(2030, 1, 1, tzinfo=timezone.utc)
    result = []
    for index, (feature, outcome) in enumerate(zip(x, y)):
        at = start + timedelta(seconds=index * spacing)
        result.append(
            AlignedICObservation(
                at.isoformat(),
                at.isoformat(),
                at.isoformat(),
                (at + timedelta(seconds=horizon)).isoformat(),
                feature,
                outcome,
                feature_received_time=at.isoformat(),
                regime=None if regimes is None else regimes[index],
                asset=None if assets is None else assets[index],
                venue=None if venues is None else venues[index],
                observation_key=f"synthetic-{index}",
            )
        )
    return tuple(result)


@pytest.mark.parametrize(
    ("values", "outcomes", "expected"),
    [
        ([1, 2, 3, 4], [1, 2, 3, 4], 1.0),
        ([1, 2, 3, 4], [4, 3, 2, 1], -1.0),
    ],
)
def test_perfect_pearson_positive_and_negative(values: list[float], outcomes: list[float], expected: float) -> None:
    evidence = InformationCoefficientEngine().evaluate(
        rows(values, outcomes), config=config(), created_at=CREATED_AT
    )
    assert evidence.status is DiagnosticStatus.MEASURED
    assert evidence.estimate == pytest.approx(expected)
    assert evidence.confidence_interval is not None


@pytest.mark.parametrize(
    ("values", "outcomes", "expected"),
    [
        ([1, 2, 3, 4], [10, 20, 30, 40], 1.0),
        ([1, 2, 3, 4], [40, 30, 20, 10], -1.0),
    ],
)
def test_perfect_spearman_positive_and_negative(values: list[float], outcomes: list[float], expected: float) -> None:
    evidence = InformationCoefficientEngine().evaluate(
        rows(values, outcomes),
        config=config(InformationCoefficientType.SPEARMAN),
        created_at=CREATED_AT,
    )
    assert evidence.estimate == pytest.approx(expected)
    assert evidence.tie_policy == "AVERAGE_RANK_FOR_EXACT_TIES"


def test_monotonic_nonlinear_and_tied_average_ranks() -> None:
    engine = InformationCoefficientEngine()
    nonlinear = rows([-2, -1, 0, 1, 2], [-8, -1, 0, 1, 8])
    pearson = engine.evaluate(nonlinear, config=config(), created_at=CREATED_AT)
    spearman = engine.evaluate(
        nonlinear, config=config(InformationCoefficientType.SPEARMAN), created_at=CREATED_AT
    )
    assert spearman.estimate == pytest.approx(1.0)
    assert pearson.estimate is not None and pearson.estimate < 1.0
    tied = engine.evaluate(
        rows([1, 1, 2, 2], [10, 10, 20, 20]),
        config=config(InformationCoefficientType.SPEARMAN),
        created_at=CREATED_AT,
    )
    assert tied.estimate == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("values", "outcomes"),
    [([1, 1, 1], [1, 2, 3]), ([1, 2, 3], [4, 4, 4])],
)
def test_constant_input_is_undefined_not_zero(values: list[float], outcomes: list[float]) -> None:
    evidence = InformationCoefficientEngine().evaluate(
        rows(values, outcomes), config=config(), created_at=CREATED_AT
    )
    assert evidence.status is DiagnosticStatus.UNDEFINED_CONSTANT_INPUT
    assert evidence.estimate is None


def test_explicit_missing_data_policies_and_small_sample() -> None:
    engine = InformationCoefficientEngine()
    pairwise = engine.evaluate(
        rows([1, None, 3, 4], [1, 2, 3, 4]), config=config(), created_at=CREATED_AT
    )
    assert pairwise.status is DiagnosticStatus.MEASURED
    assert pairwise.n_raw == 4 and pairwise.n_valid == 3 and pairwise.n_dropped == 1
    assert pairwise.drop_reason_counts == {"MISSING_PAIR": 1}
    strict = engine.evaluate(
        rows([1, None, 3, 4], [1, 2, 3, 4]),
        config=config(missing_data_policy=MissingDataPolicy.STRICT_COMPLETE),
        created_at=CREATED_AT,
    )
    assert strict.status is DiagnosticStatus.INSUFFICIENT_DATA
    small = engine.evaluate(rows([1, 2], [1, 2]), config=config(), created_at=CREATED_AT)
    assert small.status is DiagnosticStatus.INSUFFICIENT_DATA
    assert small.estimate is None
    with pytest.raises(DiscoveryValidationError, match="feature_value must be finite"):
        rows([1, float("nan"), 3], [1, 2, 3])
    with pytest.raises(DiscoveryValidationError, match="feature_value must be finite"):
        rows([1, float("inf"), 3], [1, 2, 3])
    near_constant = engine.evaluate(
        rows([1.0, 1.0 + 1e-16, 1.0 + 2e-16], [1, 2, 3]),
        config=config(),
        created_at=CREATED_AT,
    )
    assert near_constant.status is DiagnosticStatus.UNDEFINED_CONSTANT_INPUT


def test_misalignment_and_future_data_causality_fail_closed() -> None:
    engine = InformationCoefficientEngine()
    aligned = list(rows([1, 2, 3], [1, 2, 3]))
    wrong_time = replace(
        aligned[0], outcome_evaluation_time="2030-01-01T00:00:01Z"
    )
    invalid = engine.evaluate(
        (wrong_time, *aligned[1:]), config=config(), created_at=CREATED_AT
    )
    assert invalid.status is DiagnosticStatus.INVALID_ALIGNMENT
    assert invalid.estimate is None
    future = replace(aligned[0], feature_available_time="2030-01-01T00:00:01Z")
    causal = engine.evaluate((future, *aligned[1:]), config=config(), created_at=CREATED_AT)
    assert causal.status is DiagnosticStatus.CAUSALITY_VIOLATION
    assert causal.estimate is None


def test_block_rolling_overlap_and_zero_variance_icir() -> None:
    policy = FixedWindowPolicy(duration_seconds=120, minimum_samples=3)
    evidence = InformationCoefficientEngine().evaluate(
        rows(list(range(8)), list(range(8))),
        config=config(block_policy=policy, rolling_policy=policy),
        created_at=CREATED_AT,
    )
    assert len(evidence.block_estimates) == 2
    assert len(evidence.rolling_estimates) == 2
    assert [item.estimate for item in evidence.block_estimates] == pytest.approx([1.0, 1.0])
    assert evidence.icir.raw_icir is None
    assert evidence.icir.status is DiagnosticStatus.UNDEFINED_CONSTANT_INPUT
    assert evidence.overlap_metadata["overlap_possible"] is True
    assert evidence.n_effective < evidence.n_valid
    varying = InformationCoefficientEngine().evaluate(
        rows(list(range(8)), [0, 1, 2, 3, 7, 6, 5, 4]),
        config=config(block_policy=policy),
        created_at=CREATED_AT,
    )
    assert [item.estimate for item in varying.block_estimates] == pytest.approx([1.0, -1.0])
    assert varying.icir.mean_ic == pytest.approx(0.0)
    assert varying.icir.sample_std_ic == pytest.approx(2.0**0.5)
    assert varying.icir.raw_icir == pytest.approx(0.0)
    assert varying.icir.to_record()["annualized"] is False


def test_registered_horizon_decay_is_complete_and_deterministic() -> None:
    engine = InformationCoefficientEngine()
    spec = HorizonSpec("synthetic-registered", (60.0, 120.0))
    by_horizon = {
        60.0: rows([1, 2, 3, 4], [1, 2, 3, 4], horizon=60.0),
        120.0: rows([1, 2, 3, 4], [4, 3, 2, 1], horizon=120.0),
    }
    governed_config = config(
        comparison_count=2,
        registered_dimensions=("horizon", "venue"),
        study_manifest_id="study:" + "4" * 64,
        trial_id="trial:" + "5" * 64,
    )
    first = engine.evaluate_decay(
        by_horizon, config=governed_config, horizon_spec=spec, created_at=CREATED_AT
    )
    second = engine.evaluate_decay(
        by_horizon, config=governed_config, horizon_spec=spec, created_at=CREATED_AT
    )
    assert [value.estimate for value in first.estimates] == pytest.approx([1.0, -1.0])
    assert first.to_record() == second.to_record()
    assert first.estimates[0].study_manifest_id == "study:" + "4" * 64
    assert first.estimates[0].trial_id == "trial:" + "5" * 64
    assert first.estimates[0].comparison_count == 2
    assert first.estimates[0].registered_dimensions == ("horizon", "venue")
    with pytest.raises(DiscoveryValidationError, match="complete registered horizon vector"):
        engine.evaluate_decay(
            {60.0: by_horizon[60.0]},
            config=config(comparison_count=2),
            horizon_spec=spec,
            created_at=CREATED_AT,
        )


def test_conditional_ic_and_cross_asset_eligibility() -> None:
    engine = InformationCoefficientEngine()
    conditional_rows = rows(
        [1, 2, 3, 1, 2, 3],
        [1, 2, 3, 3, 2, 1],
        regimes=["LOW", "LOW", "LOW", "HIGH", "HIGH", "HIGH"],
    )
    conditional = engine.evaluate_conditional(
        conditional_rows,
        config=config(comparison_count=2, registered_dimensions=("regime",)),
        regime_spec=RegimeSpec("rv-state-v1", ("LOW", "HIGH")),
        created_at=CREATED_AT,
    )
    assert [value.estimate for value in conditional.estimates] == pytest.approx([1.0, -1.0])

    at = datetime(2030, 1, 1, tzinfo=timezone.utc)
    cross = tuple(
        AlignedICObservation(
            at.isoformat(), at.isoformat(), at.isoformat(),
            (at + timedelta(seconds=60)).isoformat(), value, value,
            asset=asset, observation_key=asset,
        )
        for asset, value in (("BTC", 1.0), ("ETH", 2.0), ("SOL", 3.0))
    )
    measured = engine.evaluate_cross_sectional(
        cross, config=config(), dimension="asset", created_at=CREATED_AT
    )
    assert measured.status is DiagnosticStatus.MEASURED
    assert measured.estimate == pytest.approx(1.0)
    insufficient = engine.evaluate_cross_sectional(
        cross[:2], config=config(), dimension="asset", created_at=CREATED_AT
    )
    assert insufficient.status is DiagnosticStatus.INSUFFICIENT_SERIES
    assert insufficient.estimate is None
    cross_venue = tuple(
        replace(row, asset=None, venue=venue, observation_key=venue)
        for row, venue in zip(cross, ("Binance", "OKX", "Deribit"))
    )
    venue_evidence = engine.evaluate_cross_sectional(
        cross_venue, config=config(), dimension="venue", created_at=CREATED_AT
    )
    assert venue_evidence.status is DiagnosticStatus.MEASURED
    assert venue_evidence.estimate == pytest.approx(1.0)
