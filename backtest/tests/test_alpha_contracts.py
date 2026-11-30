"""EXAMPLE_ONLY / SYNTHETIC_ONLY / NON_EVIDENTIARY contract checks."""
from dataclasses import FrozenInstanceError, replace
import hashlib
import json

import pytest

from backtest.alpha import (
    CampaignSpec, CandidateRecord, DecisionPolicySpec, FeatureSetSpec,
    ModelArtifact, ModelSpec, SignalSpec, StrategySpec,
)
from backtest.discovery import CodeIdentity, EnvironmentIdentity, EvaluationUniverse, TrialRecord
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.research.artifacts import StudyResultIdentity
from backtest.discovery.research.execution_plan import CampaignManifest, StudyExecutionPlan
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.research.outcomes import OutcomeSpec
from backtest.discovery.validation import DiscoveryValidationError
from backtest.tests.test_discovery_core import make_feature, make_hypothesis, make_snapshot, make_study


def example_candidate():
    """Small in-memory graph, with no fitted binary or market data on disk."""
    feature = make_feature(name="SYNTHETIC_ONLY input")
    implementation = FeatureImplementation("SYNTHETIC_ONLY", "v1", "synthetic:test-only")
    feature_set = FeatureSetSpec(1, "EXAMPLE_ONLY", "v1", [feature], [implementation])
    outcome = OutcomeSpec("FORWARD_SIMPLE_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", 60,
                          "FIRST_AT_OR_AFTER", 5)
    model = ModelSpec(1, "v1", feature_set.feature_set_id, outcome, "rule-based-predictor",
                      {"fit": "SYNTHETIC_ONLY; chronological; no fitting performed"}, {}, 7)
    code = CodeIdentity("a" * 40, False)
    environment = EnvironmentIdentity("3.11", "synthetic", {"example": "1"})
    payload = b'{"NON_EVIDENTIARY":true}'
    artifact = ModelArtifact(1, "v1", model, make_snapshot(), "2026-01-01T00:00:00Z",
                             "2026-01-01T12:00:00Z", "2026-01-01T12:01:00Z", code, environment, "synthetic-json",
                             hashlib.sha256(payload).hexdigest(), len(payload), "2026-01-03T00:00:00Z")
    signal = SignalSpec(1, "v1", model.model_spec_id, "SCORE", 60, {"normalization": "identity"})
    policy = DecisionPolicySpec(1, "v1", [signal.signal_id], "synthetic:policy", "b" * 64,
                                {"entry_threshold": 0.70, "position_sizing": "unit-synthetic"})
    strategy = StrategySpec(1, "v1", feature_set, artifact, signal, policy,
                            "synthetic:strategy", "c" * 64, code, code)
    hypothesis = make_hypothesis(title="EXAMPLE_ONLY NON_EVIDENTIARY")
    study = make_study(hypothesis, feature, artifact.dataset_snapshot, discovery_t0_id=None)
    plan = StudyExecutionPlan(
        schema_version=1, study_id=study.study_id, hypothesis_id=hypothesis.hypothesis_id,
        feature_id=feature.feature_id, dataset_snapshot_id=study.dataset_snapshot_id,
        assumption_manifest_id=semantic_id("assumption-manifest", {"SYNTHETIC_ONLY": True}),
        research_clock="AVAILABLE_TIME", outcome_specs=[outcome.to_record()],
        split_spec={}, binning_spec={}, stability_spec={}, falsification_spec={},
        minimum_sample_policy={}, quality_eligibility={}, overlap_policy={},
        result_policy_version="SYNTHETIC_ONLY", random_seed=7,
    )
    campaign = CampaignSpec(1, "EXAMPLE_ONLY", "synthetic", [plan.execution_plan_id],
                            {"method": "predeclared", "registered_dimensions": ["synthetic"]},
                            "2025-12-01T00:00:00Z", "REGISTERED")
    trial = TrialRecord(1, 1, study.study_id, hypothesis.hypothesis_id, feature.feature_id,
                        study.dataset_snapshot_id, "2025-12-01T00:00:00Z", code, environment,
                        "COMPLETED", "2026-01-02T00:00:00Z", "2026-01-02T01:00:00Z")
    result = StudyResultIdentity(plan.execution_plan_id, trial.trial_id, study.dataset_snapshot_id,
                                 implementation.implementation_id, plan.assumption_manifest_id,
                                 code.to_record(), plan.random_seed)
    evaluation = make_snapshot(dataset_name="SYNTHETIC_ONLY evaluation",
                               start_time="2026-01-04T00:00:00Z", end_time="2026-01-05T00:00:00Z")
    universe = EvaluationUniverse(evaluation.symbols, evaluation.venues, evaluation.start_time, evaluation.end_time)
    return CandidateRecord(1, "v1", hypothesis, strategy, campaign, study, plan, trial,
                            result.result_id, "d" * 64, evaluation, universe, "L0",
                            {"profile": "SYNTHETIC_ONLY reference", "fee_bps": 0, "slippage_bps": 0},
                            "1.0", "2026-01-03T00:00:00Z", 7)


@pytest.fixture
def candidate():
    return example_candidate()


def contracts(candidate):
    strategy = candidate.strategy
    return [strategy.feature_set, strategy.model_artifact.model_spec, strategy.model_artifact,
            strategy.signal, strategy.policy, strategy, candidate]


@pytest.mark.parametrize("index", range(7))
def test_identity_serialization_and_fail_closed_loading(candidate, index):
    original = contracts(candidate)[index]
    cls, identity_field = type(original), original._id_field
    record = json.loads(canonical_json_bytes(original.to_record()))
    restored = cls.from_record(record)
    assert restored.to_record() == original.to_record()
    assert getattr(restored, identity_field) == getattr(original, identity_field)
    assert cls.from_record(dict(reversed(list(record.items())))) == original
    changed = replace(original, version="v2", **{identity_field: ""})
    assert getattr(changed, identity_field) != getattr(original, identity_field)
    for bad in ("bad", None, semantic_id(original._prefix, {"wrong": True})):
        with pytest.raises(DiscoveryValidationError):
            cls.from_record({**record, identity_field: bad})
    for mutation in ({"schema_version": True}, {"schema_version": 2}, {"version": ""}, {"unknown": 1}):
        with pytest.raises(DiscoveryValidationError):
            cls.from_record({**record, **mutation})
    for missing in (identity_field, "schema_version", "version"):
        with pytest.raises(DiscoveryValidationError):
            cls.from_record({key: value for key, value in record.items() if key != missing})
    with pytest.raises(DiscoveryValidationError):
        cls.from_record([])
    with pytest.raises(FrozenInstanceError):
        original.version = "mutated"


def test_canonical_mapping_order_and_deep_immutability(candidate):
    model = candidate.strategy.model_artifact.model_spec
    values = {"a": [{"x": 1, "y": 2}], "b": 2}
    first = replace(model, hyperparameters=values, model_spec_id="")
    values["a"][0]["x"] = 99
    second = replace(model, hyperparameters={"b": 2, "a": [{"y": 2, "x": 1}]}, model_spec_id="")
    assert first.model_spec_id == second.model_spec_id
    with pytest.raises(TypeError):
        first.hyperparameters["a"][0]["x"] = 2
    detached = first.to_record()
    detached["hyperparameters"]["a"][0]["x"] = 3
    assert first.hyperparameters["a"][0]["x"] == 1


def test_audit_time_changes_do_not_propagate_to_identity(candidate):
    artifact = candidate.strategy.model_artifact
    snapshot = replace(artifact.dataset_snapshot, cataloged_at_utc="2026-03-01T00:00:00Z")
    changed = replace(artifact, dataset_snapshot=snapshot, trained_at_utc="2026-03-02T00:00:00Z")
    assert changed.model_artifact_id == artifact.model_artifact_id
    strategy = replace(candidate.strategy, model_artifact=changed)
    result = replace(candidate, strategy=strategy, frozen_at_utc="2026-03-03T00:00:00Z",
                     hypothesis=replace(candidate.hypothesis, proposed_at_utc="2025-11-01T00:00:00Z"),
                     evidence_trial=replace(candidate.evidence_trial, completed_at_utc="2026-02-01T00:00:00Z"))
    assert result.candidate_id == candidate.candidate_id
    assert CandidateRecord.from_record(result.to_record()) == result


def test_feature_order_and_duplicate_bindings(candidate):
    fs = candidate.strategy.feature_set
    other = replace(fs.features[0], name="other synthetic", feature_id="")
    first = replace(fs, features=[fs.features[0], other], implementations=fs.implementations * 2, feature_set_id="")
    second = replace(first, features=tuple(reversed(first.features)), feature_set_id="")
    assert first.feature_set_id != second.feature_set_id
    for features, implementations in (([fs.features[0]] * 2, fs.implementations * 2),
                                      ([fs.features[0], other], fs.implementations),
                                      ([], []), ("feature", fs.implementations)):
        with pytest.raises(DiscoveryValidationError):
            replace(fs, features=features, implementations=implementations, feature_set_id="")
    ambiguous = replace(fs.features[0], version="v2", feature_id="")
    with pytest.raises(DiscoveryValidationError):
        replace(first, features=[fs.features[0], ambiguous], feature_set_id="")
    with pytest.raises(DiscoveryValidationError):
        replace(fs, normalization_policy="strategy-entry-threshold", feature_set_id="")
    with pytest.raises(DiscoveryValidationError):
        FeatureSetSpec.from_record({**fs.to_record(), "entry_threshold": 0.7})


@pytest.mark.parametrize("field", ["training_policy", "hyperparameters"])
@pytest.mark.parametrize("value", [{"position_size": 1}, {"nested": [{"stop_loss": 1}]},
                                   {"api_key": "forbidden"}, {"x": float("nan")}, [], {1: 1}])
def test_model_boundary(candidate, field, value):
    with pytest.raises(DiscoveryValidationError):
        replace(candidate.strategy.model_artifact.model_spec, **{field: value, "model_spec_id": ""})


@pytest.mark.parametrize("family", ["linear", "tree", "temporal", "state-space", "neural", "rule-based"])
def test_family_is_a_specification_without_training_dependencies(candidate, family):
    model = replace(candidate.strategy.model_artifact.model_spec, family=family, model_spec_id="")
    assert model.family == family


def test_frozen_model_provenance_and_bytes(candidate):
    artifact = candidate.strategy.model_artifact
    artifact.verify_bytes(b'{"NON_EVIDENTIARY":true}')
    for payload in (b"changed", b'{"NON_EVIDENTIARY":fals}', "text"):
        with pytest.raises(DiscoveryValidationError):
            artifact.verify_bytes(payload)
    for changes in ({"dataset_snapshot": None}, {"code_identity": None}, {"environment_identity": {}},
                    {"training_start": "2025-01-01T00:00:00Z"}, {"training_end": "2027-01-01T00:00:00Z"},
                    {"training_end": "2025-01-01T00:00:00Z"}, {"trained_at_utc": "2026-01-01"},
                    {"training_information_cutoff": "2026-01-01T11:59:00Z"},
                    {"artifact_byte_size": True}, {"artifact_byte_size": 0}, {"artifact_sha256": "bad"}):
        with pytest.raises(DiscoveryValidationError):
            replace(artifact, **changes, model_artifact_id="")
    for changes in ({"artifact_sha256": "e" * 64}, {"training_end": "2026-01-01T11:00:00Z"},
                    {"training_information_cutoff": "2026-01-01T13:00:00Z"},
                    {"code_identity": CodeIdentity("b" * 40, False)},
                    {"environment_identity": EnvironmentIdentity("3.12", "synthetic", {})}):
        assert replace(artifact, **changes, model_artifact_id="").model_artifact_id != artifact.model_artifact_id


def test_signal_policy_strategy_boundaries(candidate):
    strategy = candidate.strategy
    for changes in ({"transformation": {"entry_threshold": 0.7}}, {"horizon_seconds": True},
                    {"horizon_seconds": float("inf")}, {"representation": "ORDER"}):
        with pytest.raises(DiscoveryValidationError):
            replace(strategy.signal, **changes, signal_id="")
    for changes in ({"signal_ids": [strategy.signal.signal_id] * 2}, {"rules": {"order_routing": "x"}},
                    {"signal_ids": [strategy.signal.signal_id, strategy.signal.signal_id.upper().replace("SIGNAL:", "signal:")]}):
        with pytest.raises(DiscoveryValidationError):
            replace(strategy.policy, **changes, policy_id="")
    wrong_signal = replace(strategy.signal, model_spec_id=semantic_id("model-spec", {}), signal_id="")
    wrong_horizon = replace(strategy.signal, horizon_seconds=120, signal_id="")
    wrong_policy = replace(strategy.policy, signal_ids=[semantic_id("signal", {})], policy_id="")
    wrong_set = replace(strategy.feature_set, version="v2", feature_set_id="")
    for changes in ({"signal": wrong_signal}, {"signal": wrong_horizon}, {"policy": wrong_policy}, {"feature_set": wrong_set}):
        with pytest.raises(DiscoveryValidationError):
            replace(strategy, **changes, strategy_spec_id="")


def test_threshold_change_requires_a_new_strategy_and_candidate(candidate):
    strategy = candidate.strategy
    policy = replace(strategy.policy, rules={**strategy.policy.rules, "entry_threshold": .67}, policy_id="")
    assert policy.policy_id != strategy.policy.policy_id
    with pytest.raises(DiscoveryValidationError):
        replace(strategy, policy=policy)
    changed_strategy = replace(strategy, policy=policy, strategy_spec_id="")
    changed_candidate = replace(candidate, strategy=changed_strategy, candidate_id="")
    assert changed_candidate.candidate_id != candidate.candidate_id
    assert changed_strategy.signal == strategy.signal
    assert changed_strategy.model_artifact == strategy.model_artifact


def test_campaign_reuses_existing_contract(candidate):
    assert CampaignSpec is CampaignManifest
    campaign = candidate.campaign
    assert CampaignSpec.from_record(campaign.to_record()) == campaign
    assert replace(campaign, created_at_utc="2025-11-01T00:00:00Z").campaign_id == campaign.campaign_id
    expanded = replace(campaign, study_execution_plan_ids=[*campaign.study_execution_plan_ids,
                       semantic_id("execution-plan", {"extra": True})], campaign_id="")
    assert expanded.campaign_id != campaign.campaign_id
    with pytest.raises(DiscoveryValidationError):
        replace(campaign, study_execution_plan_ids=campaign.study_execution_plan_ids * 2, campaign_id="")


def test_candidate_provenance_mismatch_rejected(candidate):
    for changes in (
        {"hypothesis": make_hypothesis(title="different")},
        {"evidence_trial": replace(candidate.evidence_trial, study_id=semantic_id("study", {}), trial_id="")},
        {"evidence_plan": replace(candidate.evidence_plan, feature_id=semantic_id("feature", {}), execution_plan_id="")},
        {"campaign": replace(candidate.campaign, study_execution_plan_ids=[semantic_id("execution-plan", {})], campaign_id="")},
        {"evidence_trial": replace(candidate.evidence_trial, status="INVALID")},
        {"evidence_result_id": semantic_id("study-result", {})},
        {"evidence_manifest_sha256": "bad"},
        {"execution_fidelity": "LIVE"},
        {"execution_assumptions": {}},
        {"random_seed": True},
        {"universe": replace(candidate.universe, symbols=["UNKNOWN"])},
        {"universe": replace(candidate.universe, end_time="2027-01-01T00:00:00Z")},
        {"evaluation_dataset": candidate.strategy.model_artifact.dataset_snapshot,
         "universe": EvaluationUniverse(candidate.universe.symbols, candidate.universe.venues,
                                         "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z")},
    ):
        with pytest.raises(DiscoveryValidationError):
            replace(candidate, **changes, candidate_id="")


def test_candidate_cannot_substitute_an_unstudied_target(candidate):
    strategy = candidate.strategy
    model = strategy.model_artifact.model_spec
    outcome = replace(model.outcome, outcome_type="FORWARD_LOG_RETURN")
    model = replace(model, outcome=outcome, model_spec_id="")
    artifact = replace(strategy.model_artifact, model_spec=model, model_artifact_id="")
    signal = replace(strategy.signal, model_spec_id=model.model_spec_id, signal_id="")
    policy = replace(strategy.policy, signal_ids=[signal.signal_id], policy_id="")
    changed = replace(strategy, model_artifact=artifact, signal=signal, policy=policy, strategy_spec_id="")
    with pytest.raises(DiscoveryValidationError, match="outcome"):
        replace(candidate, strategy=changed, candidate_id="")


def test_candidate_rejects_training_labels_available_during_evaluation(candidate):
    artifact = replace(candidate.strategy.model_artifact,
                       training_information_cutoff=candidate.universe.start_time, model_artifact_id="")
    strategy = replace(candidate.strategy, model_artifact=artifact, strategy_spec_id="")
    with pytest.raises(DiscoveryValidationError, match="training information"):
        replace(candidate, strategy=strategy, candidate_id="")


@pytest.mark.parametrize("changes", [
    {"evidence_manifest_sha256": "f" * 64}, {"execution_fidelity": "L1"},
    {"execution_assumptions": {"profile": "different"}}, {"validation_standard_version": "1.1"},
    {"random_seed": 8},
])
def test_candidate_material_changes_change_identity(candidate, changes):
    assert replace(candidate, **changes, candidate_id="").candidate_id != candidate.candidate_id
