"""F3B bounded, deterministic stress scenarios; simulated capital is not observed capital."""
from dataclasses import dataclass, field
from typing import Mapping
import math
import time

import numpy as np

from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.evidence.contracts import _Document
from backtest.alpha.economics.contracts import CapacitySpec, ExecutionCostSpec, LiquidityMetricObservation
from backtest.alpha.economics.costs import capacity_evidence
from backtest.alpha.expression.contracts import finite, sid
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import require_text
from backtest.factors.contracts import integer
from backtest.replay.contracts import timestamp
from .alpha_ecology import EcologyRules, metric
from .diagnostics_common import CorrelationKind, MissingDataPolicy, correlation_matrix


POLICY_FAMILIES = {"SAME_SIGNAL", "NOISY_SAME_SIGNAL", "DELAYED_SIGNAL", "THRESHOLDED_SIGNAL",
                   "REGIME_GATED_SIGNAL", "MOMENTUM_RESPONSE", "LIQUIDITY_TAKING_RESPONSE", "LIQUIDITY_PROVIDING_RESPONSE"}
TRIGGER_FAMILIES = {"RISK_LIMIT", "VOLATILITY_SPIKE", "LIQUIDITY_WITHDRAWAL", "FUNDING_EXTREME",
                    "PRICE_REVERSAL", "MARGIN_STRESS_PROXY", "CROSS_VENUE_DISLOCATION"}


def nonnegative(value, name):
    require(finite(value) and value >= 0, name + " must be nonnegative and finite")


@dataclass(frozen=True, kw_only=True)
class CompetitorPolicySpec(_Record):
    name: str
    family: str
    capital_share: float
    participation: float = 1.
    latency_steps: int = 0
    reaction_speed: float = 1.
    threshold: float = 0.
    saturation: float = 3.
    noise_scale: float = 0.
    seed: int = 0
    regimes: tuple[str, ...] = ()
    unwind_trigger: str | None = None
    unwind_threshold: float | None = None
    unwind_fraction: float = 1.
    schema_version: int = 1
    version: str = "1"
    policy_id: str = ""
    _id_field = "policy_id"
    _prefix = "competitor-policy"

    def __post_init__(self):
        require_text(self.name, field="policy name")
        require(self.family in POLICY_FAMILIES, "unsupported competitor family")
        for name in ("capital_share", "participation", "reaction_speed", "unwind_fraction"):
            v = getattr(self, name)
            require(finite(v) and 0 < v <= 1, "invalid " + name)
        for name in ("threshold", "noise_scale", "saturation"):
            nonnegative(getattr(self, name), name)
        require(self.saturation > 0 and self.threshold < self.saturation, "threshold/saturation ordering")
        integer(self.latency_steps, "latency steps")
        integer(self.seed, "policy seed")
        require(self.latency_steps <= 128, "latency step bound")
        object.__setattr__(self, "regimes", tuple(self.regimes))
        require(len(set(self.regimes)) == len(self.regimes), "duplicate policy regimes")
        require((self.family == "REGIME_GATED_SIGNAL") == bool(self.regimes), "regime policy requires explicit labels only")
        require(self.family != "DELAYED_SIGNAL" or self.latency_steps > 0, "delayed policy requires delay")
        require(self.family == "NOISY_SAME_SIGNAL" or self.noise_scale == 0, "noise only belongs to noisy policy")
        require((self.unwind_trigger is None) == (self.unwind_threshold is None), "unwind trigger/threshold pair")
        if self.unwind_trigger is not None:
            require(self.unwind_trigger in TRIGGER_FAMILIES, "unknown unwind trigger")
            nonnegative(self.unwind_threshold, "unwind threshold")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class CompetitionScenarioSpec(_Record):
    name: str
    comparison_group: str
    regime: str
    shock_definition: str
    signal_path: tuple[float, ...]
    policies: tuple[CompetitorPolicySpec, ...]
    capital_grid: tuple[float, ...]
    capital_unit: float
    gross_alpha_bps: float
    spread_bps: float | None
    cost: ExecutionCostSpec
    capacity: CapacitySpec
    test_notional: float
    evaluation_time: str
    intensity_grid: tuple[float, ...] = (0., 1., 2., 3.)
    trigger_paths: Mapping = field(default_factory=dict)
    liquidity: LiquidityMetricObservation | None = None
    signal_decay_per_pressure: float = 0.
    congestion_knee: float = 1.
    congestion_coefficient: float = 0.
    schema_version: int = 1
    version: str = "1"
    scenario_id: str = ""
    _id_field = "scenario_id"
    _prefix = "competition-scenario"

    def __post_init__(self):
        for name in ("name", "comparison_group", "regime", "shock_definition"):
            require_text(getattr(self, name), field=name)
        object.__setattr__(self, "evaluation_time", timestamp(self.evaluation_time))
        object.__setattr__(self, "policies", tuple(_as(p, CompetitorPolicySpec, "competitor policy") for p in self.policies))
        require(2 <= len(self.policies) <= 16 and len({p.name for p in self.policies}) == len(self.policies), "bounded unique policies required")
        require(math.isclose(sum(p.capital_share for p in self.policies), 1., abs_tol=1e-12), "capital shares must sum to one")
        for name in ("capital_grid", "intensity_grid", "signal_path"):
            values = tuple(getattr(self, name))
            object.__setattr__(self, name, values)
            require(all(finite(v) for v in values), "finite " + name)
            if name == "signal_path":
                require(4 <= len(values) <= 1024, "bounded shock path")
            else:
                require(3 <= len(values) <= 16 and values[0] == 0 and values == tuple(sorted(set(values))), "ordered grid with zero control required")
        for name, cls in (("cost", ExecutionCostSpec), ("capacity", CapacitySpec)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        require(self.cost.notional_units == self.capacity.liquidity.units and self.cost.notional_currency == self.capacity.liquidity.currency, "cost/capacity units mismatch")
        require(self.test_notional in self.capacity.test_notionals, "notional absent from M11 capacity spec")
        require(finite(self.gross_alpha_bps), "finite baseline gross alpha")
        for name in ("capital_unit", "signal_decay_per_pressure", "congestion_knee", "congestion_coefficient"):
            nonnegative(getattr(self, name), name)
        require(self.capital_unit > 0 and self.congestion_knee > 0, "positive capital unit/knee")
        if self.spread_bps is not None:
            nonnegative(self.spread_bps, "spread")
        if self.liquidity is not None:
            object.__setattr__(self, "liquidity", _as(self.liquidity, LiquidityMetricObservation, "liquidity"))
            require(self.liquidity.spec == self.capacity.liquidity, "liquidity spec substitution")
        for kind, values in self.trigger_paths.items():
            require(kind in TRIGGER_FAMILIES and len(values) == len(self.signal_path) and all(finite(v) and v >= 0 for v in values), "trigger path shape/values")
        object.__setattr__(self, "trigger_paths", _mapping(self.trigger_paths, "trigger paths", empty=True))
        require({p.unwind_trigger for p in self.policies if p.unwind_trigger} <= set(self.trigger_paths), "missing registered trigger path")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class EcologyThresholds(_Record):
    minimum_net_bps: float = 0.
    liquidity_pressure: float = 1.
    slippage_slope_jump: float = 3.
    minimum_slippage_slope: float = .01
    material_net_loss_fraction: float = .2
    stable_gross_fraction: float = .05
    synchronization: float = .8
    unwind_pressure: float = .5
    regime_loss_gap_bps: float = 2.
    schema_version: int = 1
    version: str = "1"
    thresholds_id: str = ""
    _id_field = "thresholds_id"
    _prefix = "ecology-thresholds"

    def __post_init__(self):
        for name in ("minimum_net_bps", "liquidity_pressure", "slippage_slope_jump", "minimum_slippage_slope",
                     "material_net_loss_fraction", "stable_gross_fraction", "synchronization", "unwind_pressure", "regime_loss_gap_bps"):
            nonnegative(getattr(self, name), name)
        require(self.slippage_slope_jump > 1 and self.minimum_slippage_slope > 0 and self.liquidity_pressure > 0, "positive phase thresholds")
        require(0 < self.material_net_loss_fraction <= 1 and 0 <= self.stable_gross_fraction <= 1 and 0 <= self.synchronization <= 1, "fraction threshold")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class EcologyPlan(_Record):
    candidate_id: str
    expression_id: str
    dataset_snapshot_id: str
    rules: EcologyRules
    scenarios: tuple[CompetitionScenarioSpec, ...]
    thresholds: EcologyThresholds = field(default_factory=EcologyThresholds)
    schema_version: int = 1
    version: str = "1"
    ecology_plan_id: str = ""
    _id_field = "ecology_plan_id"
    _prefix = "ecology-plan"

    def __post_init__(self):
        for name, prefix in (("candidate_id", "candidate-v2"), ("expression_id", "alpha-expression"), ("dataset_snapshot_id", "dataset-snapshot")):
            sid(getattr(self, name), prefix)
        object.__setattr__(self, "rules", _as(self.rules, EcologyRules, "rules"))
        object.__setattr__(self, "thresholds", _as(self.thresholds, EcologyThresholds, "thresholds"))
        object.__setattr__(self, "scenarios", tuple(_as(s, CompetitionScenarioSpec, "scenario") for s in self.scenarios))
        require(1 <= len(self.scenarios) <= 32 and len({s.scenario_id for s in self.scenarios}) == len(self.scenarios), "bounded unique scenarios required")
        require(sum(len(s.capital_grid) for s in self.scenarios) <= 128, "capital scenario budget exceeded")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class CompetitionEcologyEvidence(_Document):
    evidence_id: str = ""
    _id_field = "evidence_id"
    _prefix = "competition-ecology-evidence"


def artifact(kind, **payload):
    record = dict(artifact_type=kind, evidence_taxonomy="MODEL_INFERENCE", simulated=True, **payload)
    return {**record, "evidence_id": semantic_id("ecology-diagnostic", record)}


def policy_path(policy, scenario, intensity=1.):
    """Desired normalized action, causal step lag/reaction and latched de-risk event."""
    signals = np.asarray(scenario.signal_path, dtype=float) * intensity
    delayed = np.zeros_like(signals)
    lag = policy.latency_steps
    if lag < len(signals):
        delayed[lag:] = signals[:len(signals)-lag]
    if policy.family == "NOISY_SAME_SIGNAL":
        delayed += np.random.default_rng(policy.seed).normal(0, policy.noise_scale, len(signals))
    elif policy.family == "MOMENTUM_RESPONSE":
        delayed = np.diff(delayed, prepend=0.)
    elif policy.family == "LIQUIDITY_PROVIDING_RESPONSE":
        delayed = -delayed
    elif policy.family == "LIQUIDITY_TAKING_RESPONSE":
        delayed *= np.abs(delayed)
    elif policy.family == "THRESHOLDED_SIGNAL":
        delayed = np.where(np.abs(delayed) >= policy.threshold, delayed, 0.)
    elif policy.family == "REGIME_GATED_SIGNAL" and scenario.regime not in policy.regimes:
        delayed[:] = 0.
    desired = np.clip(delayed, -policy.saturation, policy.saturation)
    values, exits, prior, tripped = [], [], 0., False
    trigger = scenario.trigger_paths.get(policy.unwind_trigger)
    for i, target in enumerate(desired):
        fired = trigger is not None and trigger[i] >= policy.unwind_threshold
        newly_tripped = fired and not tripped
        tripped |= fired
        value = prior + policy.reaction_speed * (float(target) - prior)
        if tripped:
            value = prior * (1-policy.unwind_fraction) if newly_tripped else prior
        values.append(value)
        exits.append(abs(prior-value) if newly_tripped else 0.)
        prior = value
    return np.asarray(values), np.asarray(exits)


def simulate_scenario(s, thresholds):
    paths = [policy_path(p, s) for p in s.policies]
    changes = np.diff(np.asarray([v[0] for v in paths]), axis=1)
    matrix = correlation_matrix([dict(zip((p.name for p in s.policies), map(float, row))) for row in changes.T],
        labels=[p.name for p in s.policies], kind=CorrelationKind.PEARSON,
        missing_data_policy=MissingDataPolicy.STRICT_COMPLETE, minimum_samples=3)
    pairs = [matrix.values[i][j] for i in range(len(s.policies)) for j in range(i+1, len(s.policies))]
    valid = [v for v in pairs if v is not None]
    sync = float(np.mean(valid)) if valid else None
    synchronization = artifact("PolicySynchronizationEvidence", label="SIMULATED_POLICY_SYNCHRONIZATION",
        scenario_id=s.scenario_id, regime=s.regime, shock_definition=s.shock_definition,
        matrix=matrix.to_record(), mean_correlation=sync, valid_pairs=len(valid), total_pairs=len(pairs),
        interpretation="CORRELATION_OF_CHANGES_IN_REGISTERED_DESIRED_ACTION_NOT_OBSERVED_POLICIES")
    weights = np.asarray([p.capital_share*p.participation for p in s.policies])
    actions = np.asarray([v[0] for v in paths])
    exits = np.asarray([v[1] for v in paths])
    base_capacity = capacity_evidence(s.capacity, [] if s.liquidity is None else [s.liquidity], s.evaluation_time,
        s.test_notional, "HEALTHY_ONLY", s.cost.impact_model != "IMPACT_NOT_MODELLED")
    capacity = base_capacity.payload["capacity_proxy"]
    rows = []
    for multiple in s.capital_grid:
        capital = s.capital_unit * multiple
        # Gross desired notional preserves competing demand even if directions offset.
        demand = float(np.max(np.sum(np.abs(actions)*weights[:, None], axis=0))) * capital
        unwind = float(np.max(np.sum(exits*weights[:, None], axis=0))) * capital
        pressure = demand/capacity if capacity is not None and capacity > 0 else None
        unwind_pressure = unwind/capacity if capacity is not None and capacity > 0 else None
        gross = s.gross_alpha_bps if s.signal_decay_per_pressure == 0 else (None if pressure is None else s.gross_alpha_bps/(1+s.signal_decay_per_pressure*pressure))
        impact = None
        if s.cost.impact_model == "FIXED_LINEAR_IMPACT_PROXY":
            congestion = 0. if s.congestion_coefficient == 0 else (None if pressure is None else s.congestion_coefficient*max(0., pressure-s.congestion_knee)**2)
            if congestion is not None:
                impact = s.cost.impact_bps_at_unit * (s.test_notional+demand) / s.cost.impact_unit_notional * (1+congestion)
        components = dict(spread=s.spread_bps, fee=s.cost.fee_bps, slippage=s.cost.slippage_bps,
                          impact=impact, other=s.cost.other_registered_bps)
        costs = sum(components.values()) if all(v is not None for v in components.values()) else None
        net = None if costs is None or gross is None else gross-costs
        adjusted_capacity = None if capacity is None else max(0., capacity-demand)
        unwind_loss = None if impact is None or unwind_pressure is None else impact*unwind_pressure
        rows.append(artifact("CompetitionScenarioResult", scenario_id=s.scenario_id, regime=s.regime,
            capital_multiple=multiple, competitor_capital=capital, capital_units=s.cost.notional_units, currency=s.cost.notional_currency,
            gross_alpha_bps=gross, net_alpha_bps=net, estimated_costs_bps=costs, cost_components=components,
            cost_scope=s.cost.cost_scope, capacity=adjusted_capacity, standalone_capacity=capacity,
            synchronization=sync if capital > 0 else None, synchronization_scope="NORMALIZED_POLICY_SHOCK_RESPONSE",
            liquidity_stress=pressure, liquidity_resilience=None if pressure is None else 1/(1+pressure),
            simulated_desired_notional=demand, simulated_unwind_notional=unwind, unwind_pressure=unwind_pressure,
            unwind_loss_proxy_bps=unwind_loss, fill_probability=None, sharpe=None,
            status="COMPLETE_SCENARIO_PROXY" if net is not None and pressure is not None else "INSUFFICIENT_EVIDENCE"))
    elasticity = []
    for a, b in zip(rows, rows[1:]):
        delta = b["competitor_capital"]-a["competitor_capital"]
        measures = {k: None if a[k] is None or b[k] is None else (b[k]-a[k])/delta
                    for k in ("gross_alpha_bps", "net_alpha_bps", "estimated_costs_bps", "capacity")}
        elasticity.append(dict(lower_capital=a["competitor_capital"], upper_capital=b["competitor_capital"], derivatives=measures))
    elasticity = artifact("CompetitionElasticityEvidence", label="SCENARIO_DERIVED_COMPETITION_ELASTICITY",
        scenario_id=s.scenario_id, intervals=elasticity, units="OUTPUT_UNITS_PER_REGISTERED_NOTIONAL_UNIT")
    flows = [float(np.sum([policy_path(p, s, x)[0][-1]*p.capital_share*p.participation for p in s.policies]))*s.capital_unit for x in s.intensity_grid]
    gamma = np.diff(flows)/np.diff(s.intensity_grid)
    midpoints = (np.asarray(s.intensity_grid[:-1])+s.intensity_grid[1:])/2
    convexity = np.diff(gamma)/np.diff(midpoints)
    flow = artifact("SimulatedFlowResponseEvidence", scenario_id=s.scenario_id, intensity_grid=list(s.intensity_grid),
        terminal_signed_desired_notional=flows, simulated_flow_gamma=gamma.tolist(), flow_convexity=convexity.tolist(),
        definition="D_TERMINAL_SIGNED_DESIRED_NOTIONAL_D_SIGNAL_INTENSITY_AT_1X_CAPITAL",
        limitation="DESIRED_FLOW_PROXY_NOT_EXECUTED_FLOW; fixed noise realization across intensities")
    crossings = []
    slopes = []
    for index, row in enumerate(rows):
        if index == 0:
            continue
        previous = rows[index-1]
        reasons = []
        if row["net_alpha_bps"] is not None and previous["net_alpha_bps"] is not None and previous["net_alpha_bps"] > thresholds.minimum_net_bps >= row["net_alpha_bps"]:
            reasons.append("NET_ALPHA_THRESHOLD_CROSSING")
        if row["liquidity_stress"] is not None and previous["liquidity_stress"] is not None and previous["liquidity_stress"] < thresholds.liquidity_pressure <= row["liquidity_stress"]:
            reasons.append("LIQUIDITY_PRESSURE_THRESHOLD_CROSSING")
        a, b = previous["estimated_costs_bps"], row["estimated_costs_bps"]
        slope = None if a is None or b is None else (b-a)/(row["capital_multiple"]-previous["capital_multiple"])
        if slope is not None and slopes and slopes[-1] is not None and slope > thresholds.slippage_slope_jump*max(slopes[-1], thresholds.minimum_slippage_slope):
            reasons.append("COST_SLOPE_ACCELERATION")
        slopes.append(slope)
        if reasons:
            crossings.append(dict(capital_multiple=row["capital_multiple"], competitor_capital=row["competitor_capital"],
                                  preceding_capital=previous["competitor_capital"], reasons=reasons, evidence_id=row["evidence_id"]))
    phase = artifact("CrowdingPhaseTransitionEvidence", scenario_id=s.scenario_id, threshold_id=thresholds.thresholds_id,
        crossings=crossings, first_capital=None if not crossings else crossings[0]["competitor_capital"],
        status="THRESHOLD_CROSSING" if crossings else "NO_REGISTERED_CROSSING" if all(r["status"] == "COMPLETE_SCENARIO_PROXY" for r in rows) else "UNKNOWN",
        interpretation="GRID_BRACKET_ONLY_NOT_AN_ESTIMATED_MARKET_CRITICAL_POINT")
    hypotheses = []
    for row in rows[1:]:
        if sync is not None and len(valid) == len(pairs) and sync >= thresholds.synchronization and row["unwind_pressure"] is not None and row["unwind_pressure"] >= thresholds.unwind_pressure and row["liquidity_stress"] >= thresholds.liquidity_pressure and row["simulated_unwind_notional"] > 0:
            hypotheses.append(artifact("ForcedUnwindHypothesis", scenario_id=s.scenario_id, result_id=row["evidence_id"],
                trigger_families=sorted({p.unwind_trigger for p in s.policies if p.unwind_trigger}),
                hypothesis="Test whether synchronized de-risking under this registered liquidity scenario predicts forced flow.",
                forced_unwind_probability=None, competitor_positions_observed=False, actual_margin_levels=None,
                next_step="NEW_REGISTERED_HYPOTHESIS_SEARCH_EVIDENCE_MODEL_M9_M11_M12_SHADOW",
                funding=None, open_interest=None, aggressor_imbalance=None, cancel_pressure=None,
                authority="HYPOTHESIS_ONLY_NO_AUTOMATIC_ALPHA_OR_TRADE"))
    return dict(spec=s.to_record(), curve=rows, elasticity=elasticity, synchronization=synchronization,
                flow=flow, phase_transition=phase, forced_unwind=hypotheses, capacity_evidence=base_capacity.to_record())


def response_evidence(results, thresholds):
    responses = []
    def add(action, evidence, **detail):
        responses.append(artifact("CrowdingResponseEvidence", response=action, evidence=evidence,
            threshold_id=thresholds.thresholds_id, authority="RESEARCH_RECOMMENDATION_ONLY", **detail))
    for result in results:
        if not result["curve"]:
            add("MONITOR_ONLY", [result["failure"]["evidence_id"]], reason="FAILED_SCENARIO_REQUIRES_INVESTIGATION")
            continue
        base = result["curve"][0]
        for row in result["curve"][1:]:
            refs = [base["evidence_id"], row["evidence_id"]]
            if base["status"] != "COMPLETE_SCENARIO_PROXY" or row["status"] != "COMPLETE_SCENARIO_PROXY":
                add("MONITOR_ONLY", refs, reason="UNKNOWN_ECONOMICS_OR_CAPACITY_REQUIRES_MORE_EVIDENCE")
                continue
            material = base["net_alpha_bps"] > 0 and base["net_alpha_bps"]-row["net_alpha_bps"] >= thresholds.material_net_loss_fraction*base["net_alpha_bps"]
            if row["net_alpha_bps"] <= thresholds.minimum_net_bps:
                add("REJECT_NEW_CAPITAL", refs, reason="NONPOSITIVE_SCENARIO_NET_ECONOMICS")
            elif material and row["capacity"] is not None and row["capacity"] < base["capacity"]:
                add("CAPACITY_HAIRCUT", refs, research_capacity_haircut=dict(standalone=base["capacity"], adjusted=row["capacity"], units=row["capital_units"]))
            if material and row["gross_alpha_bps"] > 0 and abs(row["gross_alpha_bps"]-base["gross_alpha_bps"]) <= thresholds.stable_gross_fraction*abs(base["gross_alpha_bps"]):
                add("EXECUTION_ADAPTATION_REQUIRED", refs, classification="EXECUTION_CROWDING",
                    future_requirements=["timing", "venue selection", "participation", "passive/aggressive mix"])
            if not material and row["net_alpha_bps"] > thresholds.minimum_net_bps:
                add("MONITOR_ONLY", refs, reason="NO_MATERIAL_DEGRADATION_IN_REGISTERED_SCENARIO")
        for h in result["forced_unwind"]:
            add("FASTER_EXIT_REQUIRED", [h["evidence_id"]])
            add("UNWIND_RESEARCH_CANDIDATE", [h["evidence_id"]])
    # Only explicitly matched groups, same capital and assumptions except regime are comparable.
    for i, a in enumerate(results):
        for b in results[i+1:]:
            sa, sb = a["spec"], b["spec"]
            omitted = {"scenario_id", "name", "regime"}
            comparable = {k:v for k,v in sa.items() if k not in omitted} == {k:v for k,v in sb.items() if k not in omitted}
            if not comparable or sa["regime"] == sb["regime"]:
                continue
            for ra, rb in zip(a["curve"][1:], b["curve"][1:]):
                if ra["net_alpha_bps"] is None or rb["net_alpha_bps"] is None:
                    continue
                good, bad = sorted((ra, rb), key=lambda r:r["net_alpha_bps"], reverse=True)
                if good["net_alpha_bps"] > thresholds.minimum_net_bps and good["net_alpha_bps"]-bad["net_alpha_bps"] >= thresholds.regime_loss_gap_bps:
                    add("REGIME_GATE_CANDIDATE", [good["evidence_id"], bad["evidence_id"]], differentiated_regime=good["regime"], crowded_regime=bad["regime"], requirement="NEW_REGISTERED_VARIANT_REQUIRED")
    return responses


def evaluate_competition(plan, ecology):
    plan = _as(plan, EcologyPlan, "ecology plan")
    p = ecology.payload
    require((p["candidate_id"], p["expression_id"], p["dataset_snapshot_id"], p["rules"]["ecology_rules_id"]) ==
            (plan.candidate_id, plan.expression_id, plan.dataset_snapshot_id, plan.rules.ecology_rules_id), "ecology plan/evidence substitution")
    require(all(s.capacity.liquidity.instrument.to_record() == dict(p["instrument"]) for s in plan.scenarios),
            "scenario/candidate instrument substitution")
    started = time.perf_counter()
    results = []
    for scenario in plan.scenarios:
        try:
            with np.errstate(over="raise", invalid="raise", divide="raise"):
                results.append(simulate_scenario(scenario, plan.thresholds))
        except (ValueError, TypeError, KeyError, OverflowError, FloatingPointError) as exc:
            results.append(dict(spec=scenario.to_record(), curve=[], forced_unwind=[],
                failure=artifact("FailedCompetitionScenario", scenario_id=scenario.scenario_id,
                    reason=type(exc).__name__+": "+str(exc))))
    responses = response_evidence(results, plan.thresholds)
    unknowns = {k: metric(None, "UNOBSERVABLE") for k in ("competitor_positions", "real_competitor_capital", "forced_unwind_probability", "real_model_internals")}
    matrix = {k: {"evidence_taxonomy":v["evidence_taxonomy"], "simulated":False} for k,v in p["metrics"].items()}
    matrix.update({k: {"evidence_taxonomy":"MODEL_INFERENCE", "simulated":True} for k in
                   ("scenario_competitor_capital", "policy_synchronization", "competition_elasticity", "FlowGamma", "FlowConvexity", "phase_transition_capital")})
    matrix.update({k: {"evidence_taxonomy":"UNOBSERVABLE", "simulated":False} for k in unknowns})
    matrix["TTC"] = {"evidence_taxonomy":"MODEL_INFERENCE", "simulated":False}
    evidence = CompetitionEcologyEvidence(payload=dict(ecology_plan_id=plan.ecology_plan_id, alpha_ecology_id=ecology.evidence_id,
        candidate_id=plan.candidate_id, results=results, responses=responses, unknowns=unknowns, observability_matrix=matrix,
        model_synchronization_probability=metric(None, "MODEL_INFERENCE", rule="DEFERRED_NO_CALIBRATED_MODEL_POPULATION"),
        scenario_count=sum(len(s.capital_grid) for s in plan.scenarios), research_only=True,
        limitations=["SYNTHETIC_CAPACITY_IS_NOT_EXECUTABLE_LIQUIDITY", "EXACT_L2_IS_NOT_AN_L2_EXECUTION_SIMULATOR", "L3_QUEUE_POSITION_DEFERRED", "SHADOW_PASSED_IS_NOT_LIVE_READY"]))
    return evidence, dict(runtime_seconds=time.perf_counter()-started, scenario_count=evidence.payload["scenario_count"])


def ecology_report(ecology, competition):
    """Focused report retains all machine-readable evidence in the companion records."""
    require(competition.payload["alpha_ecology_id"] == ecology.evidence_id, "report evidence substitution")
    p = ecology.payload
    lines = ["# Alpha & Competition Ecology V1", "", "RESEARCH ONLY. No real crowding measured by synthetic scenarios.",
             "", "## OBSERVED MARKET EVIDENCE", str(p["market_evidence"] or "UNKNOWN"),
             "", "## STRUCTURAL ALPHA VULNERABILITY"]
    lines.extend(f"- {k}: {v['value']} [{v['evidence_taxonomy']}]" for k,v in p["metrics"].items())
    lines.extend(["", "## SIMULATED COMPETITION"])
    for r in competition.payload["results"]:
        lines.append(f"\nScenario: {r['spec']['name']} / {r['spec']['regime']}\n")
        if "failure" in r:
            lines.append("FAILED: " + r["failure"]["reason"])
        lines.extend(["capital | gross bps | net bps | costs bps | capacity | synchronization | liquidity stress | unwind loss bps",
                      "--- | --- | --- | --- | --- | --- | --- | ---"])
        for row in r["curve"]:
            lines.append(" | ".join(str(row[k]) if row[k] is not None else "UNKNOWN" for k in ("competitor_capital", "gross_alpha_bps", "net_alpha_bps", "estimated_costs_bps", "capacity", "synchronization", "liquidity_stress", "unwind_loss_proxy_bps")))
    lines.extend(["", "## MODEL INFERENCE", f"TTC: {dict(p['ttc'])}", "Model synchronization probability: DEFERRED (no calibration).",
                  "", "## UNKNOWN / UNOBSERVABLE", "Competitor positions, real capital, proprietary models and forced-unwind probability remain unknown.",
                  "", "## Research implications"])
    lines.extend(f"- {r['response']}: evidence {', '.join(r['evidence'])}" for r in competition.payload["responses"])
    lines.append("Any gated or unwind alpha requires a new registered variant and the normal research pipeline.")
    return "\n".join(lines)+"\n"
