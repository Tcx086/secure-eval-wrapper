from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from backtest.discovery.data.models import ObservationEnvelope, TradePayload
from backtest.discovery.data.quality import QualityStatus, QualitySummary
from backtest.discovery.identity import semantic_id
from backtest.discovery.models import (
    CodeIdentity, DatasetSnapshot, DatasetSourceFile, EnvironmentIdentity, EvaluationUniverse,
    FeatureInput, FeatureSpec, HypothesisRecord, InspectionType, StudyManifest,
)
from backtest.discovery.research.artifacts import StudyResultIdentity, verify_artifact_bundle, write_study_artifacts
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.research.binning import BinningMethod, assign_bins, fit_bins
from backtest.discovery.research.bootstrap import BootstrapMethod, bootstrap_ci
from backtest.discovery.research.clocks import assert_feature_causality, assert_regime_causality
from backtest.discovery.research.event_study import EventSpec, detect_events
from backtest.discovery.research.execution_plan import CampaignManifest, StudyExecutionPlan
from backtest.discovery.research.falsification import (
    feature_time_shift_control, future_leakage_assertion, outcome_permutation_control,
    random_sign_control, split_effect_persistence,
)
from backtest.discovery.research.features import FeatureImplementation, FeaturePoint, FeatureRegistry, evaluate_trade_feature
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.loader import assess_quality, load_verified_snapshot
from backtest.discovery.research.monotonicity import MonotonicityClassification, diagnose_monotonicity
from backtest.discovery.research.multiple_testing import benjamini_hochberg, summarize_multiple_testing
from backtest.discovery.research.outcomes import OutcomeSpec, evaluate_outcome
from backtest.discovery.research.overlap import non_overlapping_indices, overlap_diagnostics
from backtest.discovery.research.splits import fixed_boundary, fractional_time_split, rolling_walk_forward
from backtest.discovery.research.stability import StabilityObservation, analyze_stability
from backtest.discovery.research.statistics import distribution_summary
from backtest.discovery.research.synthetic import run_synthetic_campaign
from backtest.discovery.research.verdict import EvidenceState, ResearchVerdict, VerdictEvidence, evaluate_verdict
from backtest.discovery.t0 import FROZEN_DISCOVERY_T0
from backtest.discovery.trial_ledger import ContaminationLedger, TrialLedger
from backtest.discovery.validation import DiscoveryValidationError


def at(seconds: float) -> str:
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def trade(index: int, price: float, size: float, side: str, *, exchange_offset: float = 0) -> ObservationEnvelope:
    return ObservationEnvelope(
        schema_version=1, observation_kind="TRADE", venue="FIXTURE", market_type="PERPETUAL",
        symbol="BTCUSDT", instrument_id="BTC-USDT-SWAP", source_channel="fixture",
        source_event_key=str(index), source_sequence=index, source_ordinal=index,
        exchange_event_time=at(index + exchange_offset), received_time=at(index), available_time=at(index),
        timing_provenance="SYNTHETIC_TEST", latency_sensitive_eligible=True,
        availability_rule="fixture availability", payload=TradePayload(price, size, side, str(index)),
    )


def observations() -> tuple[ObservationEnvelope, ...]:
    return (trade(0, 100, 2, "BUY"), trade(1, 101, 1, "SELL"), trade(2, 102, 3, "BUY"), trade(3, 104, 2, "BUY"))


def assumptions(**changes: object) -> AssumptionManifest:
    values: dict[str, object] = dict(
        schema_version=1, research_clock="AVAILABLE_TIME", return_convention="LOG_RETURN",
        timestamp_alignment_policy="FIRST_AT_OR_AFTER", missing_outcome_policy="RECORD_MISSING",
        quality_policy={"policy": "HEALTHY_ONLY"}, minimum_sample_policy={"total": 100},
        overlap_policy={"policy": "ALLOW_WITH_BLOCK_BOOTSTRAP"},
        bootstrap_policy={"method": "BLOCK_BOOTSTRAP", "block_length": 5},
        multiple_testing_policy={"method": "BH"}, annualization_convention="NONE",
        model_assumptions={"quote_selection": "factual trades"},
        market_structure_assumptions={"clock_sync": False}, known_limitations=["microstructure noise"],
        version="1", created_at_utc=at(0),
    )
    values.update(changes)
    return AssumptionManifest(**values)  # type: ignore[arg-type]


def test_assumption_identity_excludes_audit_time_and_changes_semantics() -> None:
    first = assumptions()
    assert first.assumption_manifest_id == assumptions(created_at_utc=at(10)).assumption_manifest_id
    assert first.assumption_manifest_id != assumptions(research_clock="RECEIVED_TIME").assumption_manifest_id
    assert first.assumption_manifest_id != assumptions(annualization_convention="365D").assumption_manifest_id
    with pytest.raises(DiscoveryValidationError, match="unknown research_clock"):
        assumptions(research_clock="MAGIC")


def plan() -> StudyExecutionPlan:
    a = assumptions()
    return StudyExecutionPlan(
        1, semantic_id("study", {"x": 1}), semantic_id("hypothesis", {"x": 1}),
        semantic_id("feature", {"x": 1}), semantic_id("dataset-snapshot", {"x": 1}),
        a.assumption_manifest_id, "AVAILABLE_TIME",
        [OutcomeSpec("FORWARD_LOG_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", 1, "FIRST_AT_OR_AFTER", 0.1).to_record()],
        {"policy": "FIXED_BOUNDARY"}, {"method": "FIXED_EDGES"}, {},
        {"controls": ["FUTURE_LEAKAGE_ASSERTION"]}, {"minimum_total": 10},
        {"policy": "HEALTHY_ONLY"}, {"policy": "NON_OVERLAPPING_ONLY"}, "v1", 7,
    )


def test_execution_plan_and_campaign_are_deterministic_and_result_free() -> None:
    first = plan(); second = plan()
    assert first.execution_plan_id == second.execution_plan_id
    campaign = CampaignManifest(1, "fixture", "test", [first.execution_plan_id], {"method": "BH"}, at(0), "REGISTERED")
    assert campaign.campaign_id == CampaignManifest(1, "fixture", "test", [first.execution_plan_id], {"method": "BH"}, at(5), "RUNNING").campaign_id
    with pytest.raises(DiscoveryValidationError, match="observed result"):
        StudyExecutionPlan.from_record({**first.to_record(), "verdict": "anything"})


def test_causal_clock_and_feature_primitives() -> None:
    values = observations(); fid = semantic_id("feature", {"f": 1})
    signed = evaluate_trade_feature(values, feature_id=fid, primitive="SIGNED_TRADE_FLOW", evaluation_time=at(2), lookback_seconds=2.1)
    assert signed.value == 4
    assert signed.available_time == at(2)
    assert len(signed.source_observation_ids) == 3
    assert evaluate_trade_feature(values, feature_id=fid, primitive="TRADE_COUNT", evaluation_time=at(2), lookback_seconds=2.1).value == 3
    assert evaluate_trade_feature(values, feature_id=fid, primitive="TRADE_INTENSITY", evaluation_time=at(2), lookback_seconds=2).value == 1
    assert math.isclose(evaluate_trade_feature(values, feature_id=fid, primitive="SIGNED_VOLUME_IMBALANCE", evaluation_time=at(2), lookback_seconds=2.1).value, 4 / 6)
    assert evaluate_trade_feature(values, feature_id=fid, primitive="LAST_FACTUAL_PRICE", evaluation_time=at(2), lookback_seconds=2.1).value == 102
    assert math.isclose(evaluate_trade_feature(values, feature_id=fid, primitive="SIMPLE_RETURN", evaluation_time=at(2), lookback_seconds=2.1).value, .02)
    assert math.isclose(evaluate_trade_feature(values, feature_id=fid, primitive="LOG_RETURN", evaluation_time=at(2), lookback_seconds=2.1).value, math.log(1.02))
    assert values[3].observation_id not in signed.source_observation_ids
    with pytest.raises(DiscoveryValidationError, match="not causally available"):
        assert_feature_causality([values[3]], at(2))
    with pytest.raises(DiscoveryValidationError, match="regime"):
        assert_regime_causality(at(3), at(2))


def test_exchange_ahead_of_receive_allowed_but_exchange_latency_study_rejected() -> None:
    skewed = trade(0, 100, 1, "BUY", exchange_offset=2)
    assert skewed.exchange_event_time > skewed.received_time
    report = QualitySummary(rows=1, time_order_violations=2, status="DEGRADED")
    available = assess_quality((report,), policy="HEALTHY_OR_DEGRADED_WITH_ALLOWED_REASONS",
                               allowed_degraded_reasons=["time_order_violations"], research_clock="AVAILABLE_TIME")
    assert available.inference_eligible
    exchange = assess_quality((report,), policy="HEALTHY_OR_DEGRADED_WITH_ALLOWED_REASONS",
                              allowed_degraded_reasons=["time_order_violations"], research_clock="EXCHANGE_EVENT_TIME")
    assert not exchange.inference_eligible
    assert "exchange_local_clock_order_diagnostics" in exchange.rejected_quality_reasons
    non_latency = assess_quality((report,), policy="HEALTHY_OR_DEGRADED_WITH_ALLOWED_REASONS",
                                 allowed_degraded_reasons=["time_order_violations"], research_clock="EXCHANGE_EVENT_TIME",
                                 explicit_non_latency_assumption=True)
    assert non_latency.inference_eligible


@pytest.mark.parametrize("kind, expected", [
    ("FORWARD_SIMPLE_RETURN", 102 / 101 - 1), ("FORWARD_LOG_RETURN", math.log(102 / 101)),
    ("FORWARD_ABSOLUTE_SIMPLE_RETURN", 102 / 101 - 1),
    ("FORWARD_ABSOLUTE_LOG_RETURN", abs(math.log(102 / 101))),
    ("FORWARD_SQUARED_LOG_RETURN", math.log(102 / 101) ** 2),
])
def test_forward_outcome_types_and_audit_fields(kind: str, expected: float) -> None:
    values = observations(); fid = semantic_id("feature", {"outcome": 1})
    point = evaluate_trade_feature(values, feature_id=fid, primitive="LAST_FACTUAL_PRICE", evaluation_time=at(1), lookback_seconds=0.5)
    outcome = evaluate_outcome(point, values, OutcomeSpec(kind, "TRADE_PRICE", "AVAILABLE_TIME", 1, "FIRST_AT_OR_AFTER", .1))
    assert outcome is not None and math.isclose(outcome.value, expected)
    assert outcome.feature_cutoff_time == at(1) and outcome.outcome_window_end == at(2)
    assert set(point.source_observation_ids).isdisjoint({values[2].observation_id})


def test_realized_variance_outcome_and_alignment_rejection() -> None:
    values = observations(); fid = semantic_id("feature", {"rv": 1})
    point = evaluate_trade_feature(values, feature_id=fid, primitive="LAST_FACTUAL_PRICE", evaluation_time=at(0), lookback_seconds=.5)
    outcome = evaluate_outcome(point, values, OutcomeSpec("FORWARD_REALIZED_VARIANCE", "TRADE_PRICE", "AVAILABLE_TIME", 3,
                                                           "FIRST_AT_OR_AFTER", .1, minimum_observations=3))
    assert outcome is not None
    assert math.isclose(outcome.value, sum(math.log(b / a) ** 2 for a, b in zip((100, 101, 102), (101, 102, 104))))
    missing = evaluate_outcome(point, values, OutcomeSpec("FORWARD_SIMPLE_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", 1.5,
                                                           "FIRST_AT_OR_AFTER", .1))
    assert missing is not None and missing.value is None and "ALIGNMENT" in missing.missing_reason


def test_feature_registry_separates_code_identity() -> None:
    registry = FeatureRegistry(); implementation = FeatureImplementation("signed-flow", "1", "features.evaluate_trade_feature")
    registry.register(implementation, evaluate_trade_feature)
    assert registry.resolve(implementation.implementation_id)[0] == implementation
    assert FeatureImplementation("signed-flow", "2", "features.evaluate_trade_feature").implementation_id != implementation.implementation_id


def test_distribution_binning_and_oos_edges_are_frozen() -> None:
    summary = distribution_summary([1, 2, 3, None], minimum_samples=3)
    assert (summary.n, summary.median, summary.missing_count, summary.state) == (3, 2, 1, "ADEQUATE")
    fixed = fit_bins([], method="FIXED_EDGES", fixed_edges=[0, 1, 2])
    assert assign_bins([0, .5, 2, 3], fixed) == (0, 0, 1, None)
    trained = fit_bins([0, 1, 2, 3, 4], method="TRAIN_FIT_QUANTILES", quantile_count=2)
    before = trained.edges
    assign_bins([100, 200], trained)
    assert trained.edges == before


@pytest.mark.parametrize("groups, expected", [
    ({0: [1, 1], 1: [2, 2], 2: [3, 3]}, "INCREASING"),
    ({0: [3, 3], 1: [2, 2], 2: [1, 1]}, "DECREASING"),
    ({0: [1, 1], 1: [3, 3], 2: [2, 2]}, "NON_MONOTONIC"),
    ({0: [1], 1: [2]}, "INSUFFICIENT_DATA"),
])
def test_monotonicity_classifications(groups: dict, expected: str) -> None:
    assert diagnose_monotonicity(groups, minimum_per_bin=2).classification.value == expected


def test_bootstrap_is_seeded_for_iid_and_block() -> None:
    values = np.arange(20, dtype=float)
    first = bootstrap_ci(values, method="IID_BOOTSTRAP", iterations=100, random_seed=8)
    assert first == bootstrap_ci(values, method="IID_BOOTSTRAP", iterations=100, random_seed=8)
    assert first != bootstrap_ci(values, method="IID_BOOTSTRAP", iterations=100, random_seed=9)
    block = bootstrap_ci(values, method="BLOCK_BOOTSTRAP", iterations=100, random_seed=8, block_length=4,
                         statistic=np.median)
    assert block.lower <= block.estimate <= block.upper


def test_overlap_and_non_overlapping_policy() -> None:
    times = [at(value) for value in (0, 1, 2, 10)]
    result = overlap_diagnostics(times, horizon_seconds=3)
    assert result.overlap_ratio == pytest.approx(2 / 3)
    assert result.nominal_sample_count == 4 and result.non_overlapping_sample_count_estimate == 2
    assert non_overlapping_indices(times, horizon_seconds=3) == (0, 3)


def test_all_chronological_split_policies() -> None:
    times = [at(value) for value in range(10)]
    train, validation, split = fixed_boundary(times, at(6))
    assert train == tuple(range(6)) and validation == tuple(range(6, 10))
    train2, validation2, _ = fractional_time_split(times, .5)
    assert max(train2) < min(validation2)
    folds = rolling_walk_forward(start=at(0), end=at(20), train_seconds=8, validation_seconds=4, step_seconds=4)
    assert len(folds) == 3 and all(value.train_end == value.validation_start for value in folds)


@pytest.mark.parametrize("dimension", ["symbol", "venue", "calendar_time_block"])
def test_stability_slices_and_insufficient_data(dimension: str) -> None:
    rows = [StabilityObservation(float(index), at(index * 86400), symbol="BTC" if index < 3 else "ETH",
                                 venue="FIXTURE") for index in range(5)]
    slices = analyze_stability(rows, dimension=dimension, minimum_slice_samples=3,
                               calendar_block="DAY" if dimension == "calendar_time_block" else None)
    assert slices
    assert any(value.summary.state == "INSUFFICIENT_DATA" for value in slices) if dimension != "venue" else all(value.summary.state == "ADEQUATE" for value in slices)


def test_falsification_controls() -> None:
    assert future_leakage_assertion([]).passed
    x = np.arange(100, dtype=float); y = np.resize(np.array([-1.0, 1.0]), 100)
    assert abs(feature_time_shift_control(x, y, shift=1).statistic) < .2
    assert outcome_permutation_control(x, x, random_seed=3).random_seed == 3
    assert random_sign_control(y, random_seed=4).random_seed == 4
    assert split_effect_persistence(.5, .4, minimum_effect=.3, expected_sign=1).passed
    assert not split_effect_persistence(.5, -.4, minimum_effect=.3, expected_sign=1).passed


def test_bh_known_example_and_campaign_counts() -> None:
    adjusted = benjamini_hochberg([.01, .04, .03, .002])
    assert adjusted == pytest.approx((.02, .04, .04, .008))
    summary = summarize_multiple_testing(registered_studies=5, p_values=[.01, None, .2])
    assert summary.registered_studies == 5 and summary.executed_studies == 3


def feature_point(value: float, seconds: int) -> FeaturePoint:
    return FeaturePoint(semantic_id("feature", {"event": 1}), "BTCUSDT", "FIXTURE", "BTC-USDT-SWAP",
                        at(seconds), at(seconds), value, (semantic_id("observation", {"i": seconds}),),
                        at(seconds), at(seconds))


def test_event_conditions_crossing_and_cooldown() -> None:
    points = [feature_point(value, index) for index, value in enumerate((0, 2, 3, 0, 2))]
    spec = EventSpec(points[0].feature_id, "cross_up", [1], "EVERY_FEATURE_POINT", 3, "1")
    assert [value.evaluation_time for value in detect_events(points, spec)] == [at(1), at(4)]


def evidence(**changes: object) -> VerdictEvidence:
    values: dict[str, object] = {name: EvidenceState.PASS for name in (
        "causal_validation", "snapshot_verification", "quality_eligibility", "trial_provenance",
        "minimum_sample", "oos_persistence", "falsification", "monotonicity", "stability", "multiple_testing")}
    values.update(effect_magnitude=.5, confidence_lower=.2, confidence_upper=.8)
    values.update(changes)
    return VerdictEvidence(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("field", ["causal_validation", "oos_persistence", "minimum_sample", "falsification", "quality_eligibility", "trial_provenance"])
def test_fail_closed_verdict_gates(field: str) -> None:
    assert evaluate_verdict(evidence(**{field: EvidenceState.FAIL}), policy_version="v1", minimum_effect_magnitude=.1).verdict is ResearchVerdict.FAIL
    if field == "minimum_sample":
        result = evaluate_verdict(evidence(**{field: EvidenceState.INSUFFICIENT_DATA}), policy_version="v1", minimum_effect_magnitude=.1)
        assert result.evidence_state is EvidenceState.INSUFFICIENT_DATA


def test_robust_verdict_and_weak_null() -> None:
    assert evaluate_verdict(evidence(), policy_version="v1", minimum_effect_magnitude=.1).verdict is ResearchVerdict.ROBUST_EFFECT_CANDIDATE
    assert evaluate_verdict(evidence(effect_magnitude=.01, confidence_lower=-.1, confidence_upper=.1), policy_version="v1", minimum_effect_magnitude=.1).verdict is ResearchVerdict.WEAK


def make_study() -> StudyManifest:
    hypothesis = HypothesisRecord(1, "fixture", "mechanism", "flow", "positive", "reason", "observation",
                                  "no persistence", [], at(0), "READY_FOR_STUDY")
    feature = FeatureSpec(1, "flow", "flow", "signed flow", [FeatureInput("trades", ["size", "side"])],
                          "buy size minus sell size", "1 second", "after inputs", "missing", "none", "1")
    snapshot = DatasetSnapshot(1, "fixture", "irregular", ["BTCUSDT"], ["FIXTURE"], "PERPETUAL", at(0), at(10),
                               [DatasetSourceFile("fixture.parquet", 1, "a" * 64)], "fixture-schema", 10, at(0), at(0))
    return StudyManifest(1, hypothesis.hypothesis_id, feature.feature_id, snapshot.dataset_snapshot_id,
                         "event-study", EvaluationUniverse(["BTCUSDT"], ["FIXTURE"], at(0), at(10)),
                         {"kind": "fixed"}, [], ["1 second"], {"kind": "fixed"}, "record missing", at(0),
                         discovery_t0_id=FROZEN_DISCOVERY_T0.t0_id)


def plan_for_study(study: StudyManifest) -> StudyExecutionPlan:
    base = plan()
    return StudyExecutionPlan(1, study.study_id, study.hypothesis_id, study.feature_id, study.dataset_snapshot_id,
                              base.assumption_manifest_id, base.research_clock, base.outcome_specs, base.split_spec,
                              base.binning_spec, base.stability_spec, base.falsification_spec,
                              base.minimum_sample_policy, base.quality_eligibility, base.overlap_policy,
                              base.result_policy_version, base.random_seed)


def test_trial_and_contamination_integration_retains_repeat_and_failure(tmp_path: Path) -> None:
    study = make_study(); ledger = TrialLedger(tmp_path / "trials"); contamination = ContaminationLedger(tmp_path / "inspections.jsonl")
    code = CodeIdentity("f" * 40, False, discovery_t0_id=FROZEN_DISCOVERY_T0.t0_id)
    environment = EnvironmentIdentity("3.11", "fixture", {})
    session = GovernedStudySession(plan_for_study(study), study, ledger, contamination, code, environment)
    trial = session.register_and_start(registered_at_utc=at(0), started_at_utc=at(1))
    assert trial.status.value == "RUNNING"
    inspection = session.record_exposure(inspection_type=InspectionType.FORWARD_RETURN_RESULTS,
                                         start_time=at(0), end_time=at(10), inspected_at_utc=at(2))
    assert contamination.has_prior_inspection(dataset_snapshot_id=study.dataset_snapshot_id, start_time=at(0), end_time=at(10))
    assert session.complete(completed_at_utc=at(3)).status.value == "COMPLETED"
    failed = GovernedStudySession(plan_for_study(study), study, ledger, contamination, code, environment)
    failed.register_and_start(registered_at_utc=at(4), started_at_utc=at(5))
    assert failed.terminate(status="ABORTED", occurred_at_utc=at(6)).trial_sequence == 2
    assert [value.status.value for value in ledger.records()] == ["COMPLETED", "ABORTED"]


def test_artifact_identity_determinism_immutability_and_hashes(tmp_path: Path) -> None:
    p = plan(); implementation = FeatureImplementation("x", "1", "fixture")
    identity = StudyResultIdentity(p.execution_plan_id, semantic_id("trial", {"x": 1}), p.dataset_snapshot_id,
                                   implementation.implementation_id, p.assumption_manifest_id, {"head": "f" * 40}, 7)
    assert identity.result_id == StudyResultIdentity(p.execution_plan_id, identity.trial_id, p.dataset_snapshot_id,
                                                     implementation.implementation_id, p.assumption_manifest_id,
                                                     {"head": "f" * 40}, 7).result_id
    changed = replace(identity, random_seed=8, result_id="")
    assert changed.result_id != identity.result_id
    bundle = write_study_artifacts(root=tmp_path, study_id=p.study_id, trial_id=identity.trial_id,
                                   result_identity=identity, execution_plan=p.to_record(), assumptions=assumptions().to_record(),
                                   input_snapshot={"id": p.dataset_snapshot_id}, feature_rows=[{"value": 1.0}],
                                   outcome_rows=[{"value": .1}], summary={"n": 1}, stability={}, falsification={},
                                   verdict={"verdict": "WEAK"}, report_markdown="# Synthetic report")
    verify_artifact_bundle(bundle)
    with pytest.raises(FileExistsError):
        write_study_artifacts(root=tmp_path, study_id=p.study_id, trial_id=identity.trial_id,
                              result_identity=identity, execution_plan={}, assumptions={}, input_snapshot={},
                              feature_rows=[], outcome_rows=[], summary={}, stability={}, falsification={},
                              verdict={}, report_markdown="x")


def test_synthetic_campaign_differentiates_effect_null_and_oos_collapse(tmp_path: Path) -> None:
    first = run_synthetic_campaign(ledger_root=tmp_path / "first"); second = run_synthetic_campaign(ledger_root=tmp_path / "second")
    assert [value.to_record() for value in first.studies] == [value.to_record() for value in second.studies]
    verdicts = {value.name: value.verdict.verdict for value in first.studies}
    assert verdicts == {"H_SYNTH_1": ResearchVerdict.ROBUST_EFFECT_CANDIDATE,
                        "H_SYNTH_2": ResearchVerdict.FAIL, "H_SYNTH_3": ResearchVerdict.FAIL}
    assert first.trial_count == first.inspection_count == 3
    assert all(value.falsification_passed for value in first.studies)


def test_first_real_snapshot_contract_smoke_is_descriptive_and_insufficient() -> None:
    workspace = Path(__file__).resolve().parents[2]
    root = workspace / "database" / "microstructure"
    if not (root / "catalog.duckdb").is_file():
        pytest.skip("first factual activation specimen is not mounted")
    loaded = load_verified_snapshot(
        catalog_path=root / "catalog.duckdb", landing_root=root,
        dataset_snapshot_id="dataset-snapshot:024ae0970685393fdcde5fc4adb9c194574aaaaa7b2e0206e4bc3670e9e02bb5",
        quality_policy="DESCRIPTIVE_ONLY", research_clock="AVAILABLE_TIME",
    )
    assert loaded.verified and len(loaded.observations) == 10
    assert loaded.causal_availability_violations == 0
    assert loaded.eligibility.input_quality_state is QualityStatus.DEGRADED
    assert not loaded.eligibility.inference_eligible
    result = evaluate_verdict(evidence(minimum_sample=EvidenceState.INSUFFICIENT_DATA,
                                       quality_eligibility=EvidenceState.INSUFFICIENT_DATA),
                              policy_version="real-specimen-smoke-v1", minimum_effect_magnitude=.1)
    assert result.verdict is ResearchVerdict.FAIL and result.evidence_state is EvidenceState.INSUFFICIENT_DATA
