"""F3 synthetic acceptance A-G, missingness, governance and research boundaries."""
from dataclasses import replace
import json

import numpy as np
import pytest

from backtest.alpha.economics.contracts import CapacitySpec, ExecutionCostSpec, LiquidityMetricSpec, LiquidityMetricObservation
from backtest.alpha.search.example import CODE, ENV
from backtest.discovery.models import StudyManifest, EvaluationUniverse
from backtest.discovery.trial_ledger import TrialLedger, ContaminationLedger
from backtest.discovery.research.alpha_ecology import evaluate_alpha_ecology
from backtest.discovery.research.competition_ecology import (CompetitorPolicySpec, CompetitionScenarioSpec, EcologyPlan,
    EcologyThresholds, CompetitionEcologyEvidence, evaluate_competition, policy_path, ecology_report, POLICY_FAMILIES)
from backtest.discovery.research.competition_ecology import TRIGGER_FAMILIES
from backtest.discovery.research.ecology_study import EcologyStudy
from backtest.discovery.validation import DiscoveryValidationError
from backtest.replay.example import instrument
from backtest.tests.test_alpha_ecology import AT, candidate_inputs, market_evidence, identity


def policies(family="SAME_SIGNAL", **kw):
    return tuple(CompetitorPolicySpec(name="p"+str(i), family=family, capital_share=.5, **kw) for i in range(2))


def scenario(**overrides):
    liquidity = LiquidityMetricSpec(instrument=instrument("BINANCE"), units="QUOTE_NOTIONAL", currency="USDT", window_us=60000000, max_age_us=60000000)
    values = dict(name="normal", comparison_group="paired", regime="NORMAL", shock_definition="REGISTERED_UNIT_SIGNAL_PATH",
        signal_path=(0., .2, -.1, .5, 1., .3, 2., 3.), policies=policies(), capital_grid=(0.,1.,3.,10.,30.), capital_unit=10., gross_alpha_bps=20.,
        spread_bps=1., cost=ExecutionCostSpec(fee_schedule_version="SYNTHETIC", fee_bps=1., slippage_bps=.1,
            impact_model="FIXED_LINEAR_IMPACT_PROXY", impact_bps_at_unit=.1, impact_unit_notional=100.),
        capacity=CapacitySpec(liquidity=liquidity, test_notionals=(10.,), participation_rate=1.), test_notional=10., evaluation_time=AT,
        liquidity=LiquidityMetricObservation(spec=liquidity, window_end=AT, available_time=AT, value=1000., quality="HEALTHY", missing_reason="AVAILABLE"))
    values.update(overrides)
    return CompetitionScenarioSpec(**values)


def campaign(*scenarios, inputs=None, market=None, thresholds=None):
    inputs = inputs or candidate_inputs()
    ecology = evaluate_alpha_ecology(**inputs, market=market)
    plan = EcologyPlan(candidate_id=inputs["candidate"].candidate_v2_id, expression_id=inputs["expression"].alpha_expression_id,
        dataset_snapshot_id=identity("dataset-snapshot"), rules=inputs["rules"], scenarios=scenarios or (scenario(),),
        thresholds=thresholds or EcologyThresholds())
    evidence, perf = evaluate_competition(plan, ecology)
    return plan, ecology, evidence, perf


def responses(evidence):
    return {r["response"] for r in evidence.payload["responses"]}


def test_case_a_independent_policies_high_rank_low_degradation():
    ps = tuple(CompetitorPolicySpec(name="independent"+str(i), family="NOISY_SAME_SIGNAL", capital_share=.25,
         noise_scale=100., saturation=1000., seed=i+31) for i in range(4))
    s = scenario(policies=ps, signal_path=tuple(map(float, np.random.default_rng(91).normal(size=256))), capital_unit=.0001)
    _, ecology, evidence, _ = campaign(s, inputs=candidate_inputs(depth=4), market=market_evidence())
    r = evidence.payload["results"][0]
    assert abs(r["synchronization"]["mean_correlation"]) < .1
    assert r["curve"][-1]["net_alpha_bps"] > .99*r["curve"][0]["net_alpha_bps"]
    assert ecology.payload["metrics"]["copyability"]["value"] == "LOW"
    assert responses(evidence) == {"MONITOR_ONLY"}


def test_case_c_smooth_crowding_elasticity_without_phase_transition():
    _, _, evidence, _ = campaign(scenario(signal_decay_per_pressure=.1))
    result = evidence.payload["results"][0]
    net = [r["net_alpha_bps"] for r in result["curve"]]
    assert all(a>b for a,b in zip(net,net[1:]))
    assert all(r["derivatives"]["net_alpha_bps"] < 0 for r in result["elasticity"]["intervals"])
    assert result["phase_transition"]["first_capital"] is None
    assert result["phase_transition"]["status"] == "NO_REGISTERED_CROSSING"


def test_case_d_phase_transition_is_registered_grid_bracket():
    _, _, evidence, _ = campaign(scenario(capital_unit=100., congestion_coefficient=10.))
    result = evidence.payload["results"][0]
    assert result["curve"][2]["net_alpha_bps"] > 0
    assert result["curve"][-1]["net_alpha_bps"] < 0
    phase = result["phase_transition"]
    assert phase["first_capital"] == 1000.
    assert "COST_SLOPE_ACCELERATION" in phase["crossings"][0]["reasons"]
    assert "REJECT_NEW_CAPITAL" in responses(evidence)


def test_case_e_execution_crowding_and_positive_capacity_haircut():
    s = scenario()
    s = replace(s, cost=replace(s.cost, impact_bps_at_unit=1., execution_cost_spec_id=""), scenario_id="")
    _, _, evidence, _ = campaign(s)
    result = evidence.payload["results"][0]
    assert len({r["gross_alpha_bps"] for r in result["curve"]}) == 1
    assert result["curve"][-1]["net_alpha_bps"] > 0
    assert {"EXECUTION_ADAPTATION_REQUIRED", "CAPACITY_HAIRCUT"} <= responses(evidence)
    haircut = next(r for r in evidence.payload["responses"] if r["response"] == "CAPACITY_HAIRCUT")
    assert haircut["research_capacity_haircut"]["adjusted"] < haircut["research_capacity_haircut"]["standalone"]


def test_case_f_regime_gate_requires_matched_explicit_scenarios():
    s = scenario(policies=policies("REGIME_GATED_SIGNAL", regimes=("STRESS",)))
    s = replace(s, cost=replace(s.cost, impact_bps_at_unit=1., execution_cost_spec_id=""), scenario_id="")
    stress = replace(s, name="stress", regime="STRESS", scenario_id="")
    _, _, evidence, _ = campaign(s, stress)
    assert "REGIME_GATE_CANDIDATE" in responses(evidence)
    mismatched = replace(stress, comparison_group="unmatched", scenario_id="")
    assert "REGIME_GATE_CANDIDATE" not in responses(campaign(s, mismatched)[2])


def test_case_g_forced_unwind_and_faster_exit_are_only_hypotheses():
    s = scenario(policies=policies(unwind_trigger="RISK_LIMIT", unwind_threshold=1.),
        signal_path=(0.,.2,.5,1.,2.,3.,2.,1.), trigger_paths={"RISK_LIMIT":(0.,0.,0.,0.,0.,0.,1.,1.)}, capital_unit=100.)
    _, _, evidence, _ = campaign(s)
    hypotheses = evidence.payload["results"][0]["forced_unwind"]
    assert hypotheses and hypotheses[0]["forced_unwind_probability"] is None
    assert hypotheses[0]["competitor_positions_observed"] is False
    assert {"FASTER_EXIT_REQUIRED", "UNWIND_RESEARCH_CANDIDATE"} <= responses(evidence)
    assert evidence.payload["research_only"] is True


def test_flow_gamma_linear_and_convex_response_are_finite_differences():
    s = scenario(signal_path=(0.,.1,.5,1.), policies=policies(saturation=100.))
    result = campaign(s)[2].payload["results"][0]["flow"]
    assert result["simulated_flow_gamma"] == pytest.approx((10.,10.,10.))
    assert result["flow_convexity"] == pytest.approx((0.,0.))
    quadratic = replace(s, policies=policies("LIQUIDITY_TAKING_RESPONSE", saturation=100.), scenario_id="")
    assert campaign(quadratic)[2].payload["results"][0]["flow"]["flow_convexity"] == pytest.approx((20.,20.))


@pytest.mark.parametrize("trigger", sorted(TRIGGER_FAMILIES))
def test_unwind_trigger_families_latch_and_do_not_reenter(trigger):
    s = scenario(policies=policies(unwind_trigger=trigger, unwind_threshold=1.),
        trigger_paths={trigger:(0.,0.,0.,0.,0.,1.,0.,0.)})
    values, exits = policy_path(s.policies[0], s)
    assert np.array_equal(values[5:], (0.,0.,0.))
    assert exits[5] > 0 and sum(exits[6:]) == 0


def test_undefined_constant_policy_synchronization_remains_unknown():
    s = scenario(signal_path=(0.,0.,0.,0.))
    result = campaign(s)[2].payload["results"][0]
    assert result["synchronization"]["mean_correlation"] is None
    assert not result["forced_unwind"]


@pytest.mark.parametrize("family", sorted(POLICY_FAMILIES))
def test_policy_families_deterministic_and_causal(family):
    kw = {"latency_steps":1} if family == "DELAYED_SIGNAL" else {"regimes":("NORMAL",)} if family == "REGIME_GATED_SIGNAL" else {"noise_scale":.2} if family == "NOISY_SAME_SIGNAL" else {}
    s = scenario(policies=policies(family, **kw))
    a = policy_path(s.policies[0], s)[0]
    assert np.array_equal(a, policy_path(s.policies[0], s)[0])
    changed = replace(s, signal_path=s.signal_path[:-1]+(1000.,), scenario_id="")
    assert np.array_equal(a[:-1], policy_path(s.policies[0], changed)[0][:-1])


@pytest.mark.parametrize("missing", ["liquidity", "spread", "impact", "stale", "future", "invalid_quality"])
def test_missing_evidence_is_never_neutral(missing):
    s = scenario(congestion_coefficient=1.)
    if missing == "liquidity": s = replace(s, liquidity=None, scenario_id="")
    if missing == "spread": s = replace(s, spread_bps=None, scenario_id="")
    if missing == "impact": s = replace(s, cost=replace(s.cost, impact_model="IMPACT_NOT_MODELLED", impact_bps_at_unit=None, impact_unit_notional=None, execution_cost_spec_id=""), scenario_id="")
    if missing == "stale": s = replace(s, evaluation_time="2030-01-01T00:02:00Z", scenario_id="")
    if missing == "future": s = replace(s, liquidity=replace(s.liquidity, available_time="2030-01-01T00:01:00Z", liquidity_metric_observation_id=""), scenario_id="")
    if missing == "invalid_quality": s = replace(s, liquidity=replace(s.liquidity, quality="DEGRADED", liquidity_metric_observation_id=""), scenario_id="")
    evidence = campaign(s)[2]
    assert all(r["net_alpha_bps"] is None for r in evidence.payload["results"][0]["curve"])
    assert evidence.payload["results"][0]["phase_transition"]["status"] == "UNKNOWN"
    assert responses(evidence) == {"MONITOR_ONLY"}


def test_zero_capital_control_unknown_positions_report_roundtrip_and_runtime():
    plan, ecology, evidence, perf = campaign()
    again, _ = evaluate_competition(plan, ecology)
    assert again.to_record() == evidence.to_record()
    assert CompetitionEcologyEvidence.from_record(json.loads(json.dumps(evidence.to_record()))) == evidence
    zero = evidence.payload["results"][0]["curve"][0]
    assert zero["competitor_capital"] == zero["simulated_desired_notional"] == 0
    assert zero["synchronization"] is None
    assert evidence.payload["unknowns"]["real_competitor_capital"]["value"] is None
    report = ecology_report(ecology, evidence)
    for section in ("OBSERVED MARKET EVIDENCE", "STRUCTURAL ALPHA VULNERABILITY", "SIMULATED COMPETITION", "MODEL INFERENCE", "UNKNOWN / UNOBSERVABLE", "Research implications"):
        assert section in report
    assert perf["scenario_count"] == 5 and perf["runtime_seconds"] >= 0


def test_failed_scenario_remains_recorded_and_other_scenarios_run():
    huge = scenario(name="overflow", capital_unit=1e308)
    _, _, evidence, perf = campaign(huge, scenario())
    assert "failure" in evidence.payload["results"][0]
    assert len(evidence.payload["results"][1]["curve"]) == 5
    assert perf["scenario_count"] == 10
    assert "MONITOR_ONLY" in responses(evidence)


def test_candidate_instrument_substitution_rejected():
    s = scenario()
    liquidity = replace(s.capacity.liquidity, instrument=instrument("OKX"), liquidity_metric_spec_id="")
    changed = replace(s, capacity=replace(s.capacity, liquidity=liquidity, capacity_spec_id=""),
        liquidity=replace(s.liquidity, spec=liquidity, liquidity_metric_observation_id=""), scenario_id="")
    with pytest.raises(DiscoveryValidationError, match="instrument substitution"):
        campaign(changed)


@pytest.mark.parametrize("kwargs", [{"capital_grid":(1.,3.,10.)}, {"capital_grid":(0.,1.,1.)}, {"capital_unit":float("nan")}, {"policies":policies(unwind_trigger="RISK_LIMIT", unwind_threshold=1.)}])
def test_bad_or_unregistered_scenario_inputs_rejected(kwargs):
    with pytest.raises(DiscoveryValidationError):
        scenario(**kwargs)


def study_for(plan, ecology):
    return StudyManifest(1, identity("hypothesis"), ecology.payload["feature_ids"][0], plan.dataset_snapshot_id, "F3_ECOLOGY_V1",
        EvaluationUniverse(("BTCUSDT",), ("BINANCE",), AT, "2030-01-02T00:00:00Z"), {"method":"DESCRIPTIVE_ONLY"},
        ("NORMAL", "STRESS"), ("60 seconds",), {"ecology_plan_id":plan.ecology_plan_id}, "EXPLICIT_NULL", AT)


def test_governance_retains_results_exposure_and_invalid_changed_choices(tmp_path):
    plan, ecology, expected, _ = campaign()
    gateway = EcologyStudy(tmp_path, trials=TrialLedger(tmp_path/"trials"), contamination=ContaminationLedger(tmp_path/"inspections.jsonl"))
    study = study_for(plan, ecology)
    trial = gateway.register(plan, ecology, study=study, code=CODE, environment=ENV, at=AT)
    evidence, _ = gateway.run(trial.trial_id, plan, ecology, at=AT)
    assert evidence == expected
    assert gateway.trials.get(trial.trial_id).status.value == "COMPLETED"
    assert len(gateway.contamination.records()) == 1
    assert gateway.results.records()[0].payload["contamination_class"] == "PREVIOUSLY_SEEN"
    with pytest.raises(DiscoveryValidationError, match="rerun"):
        gateway.run(trial.trial_id, plan, ecology, at=AT)
    second = gateway.register(plan, ecology, study=study, code=CODE, environment=ENV, at=AT)
    changed = replace(plan, thresholds=EcologyThresholds(minimum_net_bps=1.), ecology_plan_id="")
    with pytest.raises(DiscoveryValidationError, match="changed"):
        gateway.run(second.trial_id, changed, ecology, at=AT)
    assert gateway.trials.get(second.trial_id).status.value == "INVALID"
    assert gateway.results.records()[-1].payload["status"] == "INVALID"
    assert gateway.registrations.records()[-1].payload["prior_inspection_ids"]


def test_governance_rejects_backdating_and_unbound_plan(tmp_path):
    plan, ecology, _, _ = campaign()
    gateway = EcologyStudy(tmp_path, trials=TrialLedger(tmp_path/"trials"), contamination=ContaminationLedger(tmp_path/"inspections.jsonl"))
    study = study_for(plan, ecology)
    trial = gateway.register(plan, ecology, study=study, code=CODE, environment=ENV, at=AT)
    gateway.run(trial.trial_id, plan, ecology, at="2030-01-03T00:00:00Z")
    with pytest.raises(DiscoveryValidationError, match="backdates"):
        gateway.register(plan, ecology, study=study, code=CODE, environment=ENV, at=AT)
    wrong = replace(study, planned_binning_policy={"method":"not_bound"}, study_id="")
    with pytest.raises(DiscoveryValidationError, match="exact"):
        gateway.register(plan, ecology, study=wrong, code=CODE, environment=ENV, at=AT)


def test_governance_retains_partial_campaign_and_invalid_status(tmp_path):
    plan, ecology, _, _ = campaign(scenario(name="overflow", capital_unit=1e308), scenario())
    gateway = EcologyStudy(tmp_path, trials=TrialLedger(tmp_path/"trials"), contamination=ContaminationLedger(tmp_path/"inspections.jsonl"))
    trial = gateway.register(plan, ecology, study=study_for(plan, ecology), code=CODE, environment=ENV, at=AT)
    evidence, _ = gateway.run(trial.trial_id, plan, ecology, at=AT)
    assert "failure" in evidence.payload["results"][0]
    assert len(evidence.payload["results"][1]["curve"]) == 5
    assert gateway.trials.get(trial.trial_id).status.value == "INVALID"
    assert gateway.results.records()[0].payload["status"] == "INVALID"
