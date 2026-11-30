from __future__ import annotations

import math
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

from backtest.discovery.data.models import ObservationEnvelope, TradePayload
from pathlib import Path

from backtest.discovery.identity import canonical_sha256, semantic_id
from backtest.discovery.models import (
    CodeIdentity, DatasetSnapshot, DatasetSourceFile, EnvironmentIdentity, EvaluationUniverse,
    FeatureInput, FeatureSpec, HypothesisRecord, StudyManifest,
)
from backtest.discovery.trial_ledger import ContaminationLedger, TrialLedger

from .assumptions import AssumptionManifest, ResearchClock
from .binning import BinningMethod, assign_bins, fit_bins
from .bootstrap import BootstrapMethod, bootstrap_ci
from .execution_plan import CampaignManifest, CampaignStatus, StudyExecutionPlan
from .features import evaluate_trade_feature
from .falsification import future_leakage_assertion, outcome_permutation_control
from .governance import GovernedStudySession
from .monotonicity import MonotonicityClassification, diagnose_monotonicity
from .outcomes import AlignmentRule, OutcomeSpec, OutcomeType, evaluate_outcome
from .verdict import EvidenceState, ResearchVerdict, VerdictEvidence, VerdictResult, evaluate_verdict


@dataclass(frozen=True)
class SyntheticStudyResult:
    name: str
    execution_plan_id: str
    train_correlation: float
    oos_correlation: float
    train_monotonicity: MonotonicityClassification
    oos_monotonicity: MonotonicityClassification
    falsification_passed: bool
    trial_id: str
    trial_sequence: int
    verdict: VerdictResult

    def to_record(self) -> dict[str, Any]:
        return {"name": self.name, "execution_plan_id": self.execution_plan_id,
                "train_correlation": self.train_correlation, "oos_correlation": self.oos_correlation,
                "train_monotonicity": self.train_monotonicity.value,
                "oos_monotonicity": self.oos_monotonicity.value,
                "falsification_passed": self.falsification_passed,
                "trial_id": self.trial_id, "trial_sequence": self.trial_sequence,
                "verdict": self.verdict.to_record()}


@dataclass(frozen=True)
class SyntheticCampaignResult:
    campaign: CampaignManifest
    studies: tuple[SyntheticStudyResult, ...]
    synthetic_only: bool = True
    trial_count: int = 0
    inspection_count: int = 0


def _timestamp(start: datetime, seconds: int) -> str:
    return (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def synthetic_trade_dataset(*, rows_per_study: int = 180, random_seed: int = 731) -> dict[str, tuple[ObservationEnvelope, ...]]:
    """Normalized factual envelopes with deliberately embedded engine-test relations."""

    rng = np.random.default_rng(random_seed)
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    result: dict[str, tuple[ObservationEnvelope, ...]] = {}
    for ordinal, name in enumerate(("H_SYNTH_1", "H_SYNTH_2", "H_SYNTH_3")):
        raw_x = np.resize(np.asarray([-2.0, -1.0, -0.5, 0.5, 1.0, 2.0]), rows_per_study)
        rng.shuffle(raw_x)
        null_moves = rng.normal(0, 0.002, rows_per_study)
        prices = [100.0]
        cut = int(rows_per_study * 0.6)
        for index in range(rows_per_study - 1):
            if name == "H_SYNTH_1": move = 0.0015 * raw_x[index] + rng.normal(0, 0.0001)
            elif name == "H_SYNTH_2": move = null_moves[index]
            else: move = (0.0015 * raw_x[index] + rng.normal(0, 0.0001)) if index < cut else (-0.0015 * raw_x[index] + rng.normal(0, 0.0001))
            prices.append(prices[-1] * math.exp(move))
        observations = []
        instrument = f"SYNTH-{ordinal + 1}"
        for index, (x_value, price) in enumerate(zip(raw_x, prices)):
            at = _timestamp(start + timedelta(days=ordinal), index)
            observations.append(ObservationEnvelope(
                schema_version=1, observation_kind="TRADE", venue="FIXTURE",
                market_type="PERPETUAL", symbol=instrument.replace("-", ""), instrument_id=instrument,
                source_channel="synthetic-engine-validation", source_event_key=f"{name}-{index}",
                source_sequence=index, source_ordinal=index, exchange_event_time=at,
                received_time=at, available_time=at, timing_provenance="SYNTHETIC_TEST",
                latency_sensitive_eligible=True, availability_rule="deterministic synthetic immediate availability",
                payload=TradePayload(price=price, size=abs(float(x_value)), aggressor_side="BUY" if x_value > 0 else "SELL",
                                     trade_id=f"{name}-{index}"),
            ))
        result[name] = tuple(observations)
    return result


def _study_contract(name: str, values: tuple[ObservationEnvelope, ...]) -> StudyManifest:
    hypothesis = HypothesisRecord(
        1, f"{name} synthetic engine relation", "deliberately embedded deterministic fixture mechanism",
        "synthetic-signed-flow", "positive", "engine validation only", "pre-registered relation behavior",
        "OOS relation does not satisfy the registered expectation", ("synthetic fixture",),
        "2026-01-01T00:00:00Z", "READY_FOR_STUDY",
    )
    feature = FeatureSpec(
        1, f"{name} signed flow", "synthetic-flow", "fixed causal signed factual flow",
        (FeatureInput("synthetic-trades", ("size", "aggressor_side")),),
        "BUY size is positive and SELL size is negative", "0.5 seconds",
        "latest contributing available_time", "missing when no factual trade exists", "none", "1",
    )
    digest = canonical_sha256([value.to_record() for value in values])
    snapshot = DatasetSnapshot(
        1, f"{name.lower()}-synthetic-engine-fixture", "synthetic-irregular-microstructure-events",
        (values[0].symbol,), (values[0].venue.value,), values[0].market_type.value,
        values[0].exchange_event_time, values[-1].exchange_event_time,
        (DatasetSourceFile(f"synthetic/{name.lower()}.parquet", 0, digest),),
        "synthetic-d2-envelope-v1", len(values), "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
        data_quality_reference="synthetic-quality:healthy",
    )
    return StudyManifest(
        1, hypothesis.hypothesis_id, feature.feature_id, snapshot.dataset_snapshot_id,
        "synthetic-engine-validation", EvaluationUniverse((values[0].symbol,), (values[0].venue.value,),
                                                            values[0].available_time, values[-1].available_time),
        {"policy": "FRACTIONAL_TIME_SPLIT", "train_fraction": 0.6}, (), ("1 second",),
        {"method": "TRAIN_FIT_QUANTILES", "quantile_count": 5}, "record missing outcomes",
        "2026-01-01T00:00:00Z",
    )


def _plan(name: str, study: StudyManifest, assumptions: AssumptionManifest) -> StudyExecutionPlan:
    return StudyExecutionPlan(
        schema_version=1, study_id=study.study_id,
        hypothesis_id=study.hypothesis_id, feature_id=study.feature_id,
        dataset_snapshot_id=study.dataset_snapshot_id,
        assumption_manifest_id=assumptions.assumption_manifest_id,
        research_clock=ResearchClock.AVAILABLE_TIME,
        outcome_specs=[OutcomeSpec(OutcomeType.FORWARD_LOG_RETURN, "TRADE_PRICE", ResearchClock.AVAILABLE_TIME, 1.0,
                                   AlignmentRule.FIRST_AT_OR_AFTER, 0.01).to_record()],
        split_spec={"policy": "FRACTIONAL_TIME_SPLIT", "train_fraction": 0.6},
        binning_spec={"method": "TRAIN_FIT_QUANTILES", "quantile_count": 5},
        stability_spec={"dimensions": ["calendar_time_block"]},
        falsification_spec={"controls": ["FUTURE_LEAKAGE_ASSERTION", "OUTCOME_PERMUTATION", "SPLIT_EFFECT_PERSISTENCE"]},
        minimum_sample_policy={"minimum_total": 100, "minimum_oos": 50, "minimum_per_bin": 5},
        quality_eligibility={"policy": "HEALTHY_ONLY"}, overlap_policy={"policy": "NON_OVERLAPPING_ONLY"},
        random_seed=731, result_policy_version="synthetic-engine-validation-v1",
    )


def _run_synthetic_campaign(*, random_seed: int, ledger_root: Path) -> SyntheticCampaignResult:
    assumptions = AssumptionManifest(
        schema_version=1, research_clock="AVAILABLE_TIME", return_convention="LOG_RETURN",
        timestamp_alignment_policy="FIRST_AT_OR_AFTER_WITH_10MS_MAX_GAP",
        missing_outcome_policy="RECORD_MISSING", quality_policy={"allowed": ["HEALTHY"]},
        minimum_sample_policy={"total": 100, "oos": 50, "per_bin": 5},
        overlap_policy={"policy": "NON_OVERLAPPING_ONLY"},
        bootstrap_policy={"method": "BLOCK_BOOTSTRAP", "block_length": 5, "iterations": 500},
        multiple_testing_policy={"method": "BENJAMINI_HOCHBERG"},
        model_assumptions={"fixture": "deliberately_embedded_relation"},
        market_structure_assumptions={"environment": "SYNTHETIC_ONLY"},
        known_limitations=("engine validation is not evidence about markets",), version="1",
        created_at_utc="2026-01-01T00:00:00Z", annualization_convention="NONE",
    )
    datasets = synthetic_trade_dataset(random_seed=random_seed)
    studies = [_study_contract(name, values) for name, values in datasets.items()]
    plans = [_plan(name, study, assumptions) for name, study in zip(datasets, studies)]
    campaign = CampaignManifest(1, "D3 deterministic synthetic engine validation", "SYNTHETIC_ENGINE_VALIDATION",
                                [plan.execution_plan_id for plan in plans], {"method": "BENJAMINI_HOCHBERG"},
                                "2026-01-01T00:00:00Z", CampaignStatus.COMPLETED)
    trial_ledger = TrialLedger(ledger_root / "trials")
    contamination_ledger = ContaminationLedger(ledger_root / "inspections.jsonl")
    code_identity = CodeIdentity("f" * 40, False)
    environment_identity = EnvironmentIdentity("3.11", "synthetic-fixture", {"numpy": np.__version__})
    results = []
    for ordinal, (name, study, plan) in enumerate(zip(datasets, studies, plans)):
        observations = datasets[name]
        session = GovernedStudySession(plan, study, trial_ledger, contamination_ledger,
                                       code_identity, environment_identity)
        audit_base = datetime(2026, 2, 1 + ordinal, tzinfo=timezone.utc)
        session.register_and_start(registered_at_utc=audit_base.isoformat(),
                                   started_at_utc=(audit_base + timedelta(seconds=1)).isoformat())
        feature_values, outcomes = [], []
        feature_points = []
        for observation in observations[:-1]:
            point = evaluate_trade_feature(observations, feature_id=plan.feature_id, primitive="SIGNED_TRADE_FLOW",
                                           evaluation_time=observation.available_time, lookback_seconds=0.5,
                                           symbol=observation.symbol, venue=observation.venue.value,
                                           instrument_id=observation.instrument_id)
            outcome = evaluate_outcome(point, observations, OutcomeSpec(**dict(plan.outcome_specs[0])))
            if outcome is not None and outcome.value is not None:
                feature_points.append(point); feature_values.append(float(point.value)); outcomes.append(outcome.value)
        session.record_exposure(
            inspection_type="FORWARD_RETURN_RESULTS", start_time=study.evaluation_universe.start_time,
            end_time=study.evaluation_universe.end_time,
            inspected_at_utc=(audit_base + timedelta(seconds=2)).isoformat(),
            scope_family="SYNTHETIC_ENGINE_VALIDATION",
        )
        cut = int(len(feature_values) * 0.6)
        train_x, test_x = feature_values[:cut], feature_values[cut:]
        train_y, test_y = outcomes[:cut], outcomes[cut:]
        frozen = fit_bins(train_x, method=BinningMethod.TRAIN_FIT_QUANTILES, quantile_count=5)
        train_bins, test_bins = assign_bins(train_x, frozen), assign_bins(test_x, frozen)
        train_groups = {index: [value for value, group in zip(train_y, train_bins) if group == index] for index in range(len(frozen.edges) - 1)}
        test_groups = {index: [value for value, group in zip(test_y, test_bins) if group == index] for index in range(len(frozen.edges) - 1)}
        train_mono = diagnose_monotonicity(train_groups, minimum_per_bin=5, expected_bins=len(frozen.edges) - 1)
        test_mono = diagnose_monotonicity(test_groups, minimum_per_bin=5, expected_bins=len(frozen.edges) - 1)
        train_corr = float(np.corrcoef(train_x, train_y)[0, 1]); test_corr = float(np.corrcoef(test_x, test_y)[0, 1])
        products = np.asarray(test_x) * np.asarray(test_y)
        interval = bootstrap_ci(products, method=BootstrapMethod.BLOCK_BOOTSTRAP, iterations=500,
                                random_seed=random_seed, block_length=5)
        oos = EvidenceState.PASS if train_corr > 0.5 and test_corr > 0.5 else EvidenceState.FAIL
        leakage = future_leakage_assertion(feature_points)
        permutation = outcome_permutation_control(feature_values, outcomes, random_seed=random_seed + ordinal)
        falsification_passed = leakage.passed and permutation.passed
        evidence = VerdictEvidence(
            EvidenceState.PASS, EvidenceState.PASS, EvidenceState.PASS, EvidenceState.PASS,
            EvidenceState.PASS, oos, EvidenceState.PASS if falsification_passed else EvidenceState.FAIL,
            EvidenceState.PASS if train_mono.classification is MonotonicityClassification.INCREASING and test_mono.classification is MonotonicityClassification.INCREASING else EvidenceState.FAIL,
            EvidenceState.PASS if oos is EvidenceState.PASS else EvidenceState.FAIL,
            EvidenceState.PASS, test_corr, interval.lower, interval.upper,
        )
        verdict = evaluate_verdict(evidence, policy_version="synthetic-engine-validation-v1", minimum_effect_magnitude=0.3)
        completed = session.complete(completed_at_utc=(audit_base + timedelta(seconds=3)).isoformat())
        results.append(SyntheticStudyResult(name, plan.execution_plan_id, train_corr, test_corr,
                                            train_mono.classification, test_mono.classification,
                                            falsification_passed, completed.trial_id, completed.trial_sequence, verdict))
    return SyntheticCampaignResult(campaign, tuple(results), True,
                                   len(trial_ledger.records()), len(contamination_ledger.records()))


def run_synthetic_campaign(*, random_seed: int = 731, ledger_root: Path | None = None) -> SyntheticCampaignResult:
    if ledger_root is not None:
        return _run_synthetic_campaign(random_seed=random_seed, ledger_root=Path(ledger_root))
    with tempfile.TemporaryDirectory(prefix="d3-synthetic-ledgers-") as root:
        return _run_synthetic_campaign(random_seed=random_seed, ledger_root=Path(root))
