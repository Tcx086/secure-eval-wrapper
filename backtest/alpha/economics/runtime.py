"""M3 observer: frozen decisions, arrival-time economics, separate mature targets."""
import math

from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import CompiledVariant, ResearchRuntime, shifted
from backtest.discovery.identity import canonical_sha256
from backtest.factors.engine import quality, time
from backtest.replay.contracts import TimerSpec
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from .contracts import AlphaEconomicsObservation, LatencyStressEvidence, STAGE, INCOMPLETE, LABELS
from .costs import accepted, trade_reference, entry_cost, capacity_evidence
from .risk import feasibility, assess_risk


class EconomicsRuntime:
    """Low-level synthetic evaluator; only run_m11 can publish official evidence."""
    def __init__(self, plan, auth, *, resume_boundary=None):
        self.plan, self.auth, self.resume_boundary = plan, auth, resume_boundary
        self.context = ResearchRuntime(CompiledVariant(plan.spec.regime_context, auth["registry"]), replay_input_id=auth["source"].source_id)
        self.reset({})

    def describe(self):
        return dict(strategy_id="m11-economics-observer", strategy_version="1", parameters={"plan_id":self.plan.economics_research_plan_id})

    def reset(self, context):
        self.context.reset()
        self.costs, self.capacities, self.economics, self.feasibility, self.latency = [], [], [], [], []
        self.decisions, self.arrivals, self.events = {}, {}, {}
        self.now = None
        self.verified = self.resume_boundary is None

    def on_cohort(self, cohort, market, portfolio):
        self.now = cohort.simulation_time
        self.events.update({e.event_id:e for e in cohort.events})
        require(len(self.events) <= 10000, "economics factual history bound")
        self.context.evaluate(cohort, market)
        p, s = self.plan, self.plan.spec
        view = market.instruments.get(s.instrument)
        rows = dict(zip(p.evaluation_times, self.auth["rows"]))
        # Stable phase order makes zero-delay decision/arrival and overlapping
        # horizons safe at a completed same-time M3 cohort.
        if self.now in rows:
            self.decisions[self.now] = trade_reference(view, s.latency.reference_max_age_us, s.feasibility.quality_policy)
        for decision_time, alpha in rows.items():
            if shifted(decision_time, p.delay_us) == self.now: self._arrival(alpha, view)
        for decision_time, alpha in rows.items():
            if shifted(decision_time, int(s.horizon_seconds*1e6)) == self.now: self._target(alpha, view)
        if not self.verified and self.now >= self.resume_boundary["simulation_time"]:
            require(self.checkpoint() == self.resume_boundary, "economics checkpoint replay diverged")
            self.verified = True
        return ()

    def _arrival(self, alpha, view):
        p, s = self.plan, self.plan.spec
        at = self.now
        require(alpha.available_time <= alpha.evaluation_time, "alpha is unavailable at registered decision time")
        oid = getattr(alpha, alpha._id_field)
        signed = alpha.value * (10000 if alpha.units == "DECIMAL_RETURN" else 1) if alpha.value is not None else None
        side = (1 if signed > 0 else -1 if signed < 0 else 0) if signed is not None else None
        cost = entry_cost(s.cost, s.feasibility, view, at=at, side=side, notional=p.test_notional, source_id=oid, reference_max_age_us=s.latency.reference_max_age_us)
        cap = capacity_evidence(s.capacity, self.auth["liquidity"], at, p.test_notional, s.feasibility.quality_policy, cost.payload["components"]["impact"] is not None)
        regime = self.context._regime(s.regime_context.regimes[0].regime_runtime_id)
        if regime: regime.require_online(at)
        decision = self.decisions.get(alpha.evaluation_time)
        ref = cost.payload["reference_price"]
        remaining = None
        if signed is not None and side and decision and ref:
            remaining = side*(decision["price"]*(1+signed/10000)/ref-1)*10000
            require(math.isfinite(remaining), "undefined delayed forecast")
        fresh = (time(at)-time(alpha.available_time)).total_seconds()*1e6 <= s.feasibility.alpha_max_age_us
        missing = alpha.missing_reason
        if not fresh: missing = "STALE_ALPHA"
        elif not accepted(alpha.quality, s.feasibility.quality_policy): missing = "QUALITY_REJECTED"
        elif remaining is None: missing = "REFERENCE_OR_DIRECTION_UNAVAILABLE"
        q = quality([alpha.quality, cost.payload["quality"], cap.payload["quality"], regime.quality if regime else "INVALID"])
        known = cost.payload["total_known_cost"]
        before = remaining-known if remaining is not None and missing == "AVAILABLE" else None
        unknown = cost.payload["unknown_cost_components"]
        causal = [e for e in self.events.values() if e.instrument == s.instrument]
        timing = "OBSERVED_LATENCY_ELIGIBLE" if causal and all(e.latency_eligible for e in causal) else "SIMULATED_DELAY_STRESS"
        lineage = {k:getattr(alpha, k) for k in ("combination_spec_id", "combination_artifact_id", "source_raw_alpha_spec_ids", "source_raw_alpha_observation_ids", "effective_weights", "contributions", "intercept") if hasattr(alpha, k)}
        result = AlphaEconomicsObservation(payload=dict(available_time=at, evaluation_time=alpha.evaluation_time, simulated_arrival_time=at,
            source_alpha_observation_id=oid, alpha_economics_spec_id=s.alpha_economics_spec_id, source_lineage=lineage,
            instrument=s.instrument.to_record(), horizon_seconds=s.horizon_seconds, original_target_time=shifted(alpha.evaluation_time, int(s.horizon_seconds*1e6)),
            units="BPS", gross_expected_edge=signed, directional_gross_edge=abs(signed) if signed is not None else None,
            forecast_persistence_bps=abs(signed) if signed is not None else None, forecast_persistence_semantics="FROZEN_FORECAST_NO_REINFERENCE",
            delay_adjusted_expected_edge=remaining, execution_price_deterioration_bps=abs(signed)-remaining if remaining is not None else None,
            decision_reference=decision, cost_observation_id=cost.observation_id, components=cost.payload["components"], total_known_cost=known,
            unknown_cost_components=unknown, net_edge_before_unknown_costs=before, full_net_edge=before if not unknown else None,
            cost_status=cost.payload["cost_status"], cost_scope=s.cost.cost_scope, break_even_total_cost=abs(signed) if signed is not None else None,
            remaining_cost_budget=before, test_notional=p.test_notional, notional_units=s.capacity.liquidity.units, currency=s.capacity.liquidity.currency,
            capacity_evidence_id=cap.observation_id, capacity_status=cap.payload["status"], delay_us=p.delay_us,
            quality=q, missing_reason=missing, timing_interpretation=timing,
            source_market_event_ids=sorted(e.event_id for e in causal), regime_observation_id=regime.regime_observation_id if regime else None,
            regime_label=regime.label if regime else None))
        self.costs.append(cost); self.capacities.append(cap); self.economics.append(result)
        self.feasibility.append(feasibility(s.feasibility, result, cost, cap, alpha_fresh=fresh, regime_available=regime is not None and regime.label is not None))
        self.arrivals[alpha.evaluation_time] = (result, cost)

    def _target(self, alpha, view):
        p, s = self.plan, self.plan.spec
        row, cost = self.arrivals[alpha.evaluation_time]
        target = trade_reference(view, s.latency.reference_max_age_us, s.feasibility.quality_policy, exact_time=self.now)
        entry, side = cost.payload["reference_price"], cost.payload["direction"]
        realized = side*(target["price"]/entry-1)*10000 if target and entry and side else None
        self.latency.append(LatencyStressEvidence(payload=dict(available_time=self.now, economics_observation_id=row.observation_id,
            latency_stress_spec_id=s.latency.latency_stress_spec_id, source_alpha_observation_id=getattr(alpha, alpha._id_field),
            decision_time=alpha.evaluation_time, arrival_time=row.payload["available_time"], original_target_time=self.now, delay_us=p.delay_us,
            target_reference=target, realized_edge_after_delay_bps=realized, realized_semantics="ARRIVAL_REFERENCE_TO_ORIGINAL_HORIZON_GROSS_NOT_PNL",
            execution_price_deterioration_bps=row.payload["execution_price_deterioration_bps"], forecast_persistence_bps=row.payload["forecast_persistence_bps"],
            status="MEASURED" if realized is not None else "INSUFFICIENT_EVIDENCE", timing_interpretation=row.payload["timing_interpretation"])))

    def checkpoint(self):
        state = dict(economics=[r.observation_id for r in self.economics], latency=[r.observation_id for r in self.latency],
            decisions=self.decisions, market_events=sorted(self.events), context=self.context.checkpoint())
        return dict(simulation_time=self.now, state_sha256=canonical_sha256(state))

    def run(self, *, stop_after=None, checkpoint=None):
        p, s = self.plan, self.plan.spec
        moments = sorted({shifted(t, delay) for t in p.evaluation_times for delay in (0, p.delay_us, int(s.horizon_seconds*1e6))})
        timers = [TimerSpec("m11-"+str(n), t, "m11-economics-observer", {}) for n,t in enumerate(moments)]
        replay = EventBacktestEngine(ReplayConfig(s.regime_context.anchor, p.information_cutoff, stale_after_microseconds=max(s.feasibility.book_max_age_us, s.latency.reference_max_age_us),
            max_events=20000, max_cohorts=10000, max_pending_actions=512, max_instruments=8, max_book_levels=1024)).run(
            sources=[self.auth["source"]], strategies=[self], timers=timers, stop_after=stop_after, checkpoint=checkpoint)
        require(self.verified, "economics restart boundary not reached")
        return replay

    def documents(self):
        p = self.plan
        require(len(self.economics) == len(self.latency) == len(p.evaluation_times), "incomplete economics execution")
        risks = assess_risk(p.spec.risk, self.economics, self.capacities, self.auth["rows"], self.auth["diagnostics"], p.information_cutoff)
        complete = p.spec.cost.completeness == "FULL_REQUIRED_COST_MODEL" and all(r.payload["cost_status"] == "COMPLETE" for r in self.costs) and all(r.payload["capacity_proxy"] is not None for r in self.capacities)
        records = lambda rows:[r.to_record() for r in rows]
        breakdown = {label:[dict(economics=r.observation_id, cost=r.payload["cost_observation_id"], capacity=r.payload["capacity_evidence_id"],
            feasibility=self.feasibility[n].observation_id, latency=self.latency[n].observation_id)
            for n,r in enumerate(self.economics) if r.payload["regime_label"] == label] for label in ("NORMAL", "STRESS", None)}
        breakdown = {"UNAVAILABLE" if k is None else k:v for k,v in breakdown.items()}
        return {"economics/cost-components.json":records(self.costs), "economics/net-edge.json":records(self.economics),
            "latency/delay-stress.json":records(self.latency), "capacity/capacity-evidence.json":records(self.capacities),
            "execution/feasibility.json":records(self.feasibility), "risk/risk-assessment.json":records(risks),
            "risk/regime-breakdown.json":breakdown, "audit/restart.json":self.checkpoint(),
            "evidence/m11-evidence.json":dict(stage=STAGE if complete else INCOMPLETE, labels=LABELS,
                execution_fidelity=p.spec.cost.fidelity, cost_scope=p.spec.cost.cost_scope, observations=len(self.economics),
                full_costs_and_capacity_complete=complete, feasibility_statuses=[r.payload["status"] for r in self.feasibility],
                risk_statuses={r.payload["scope"]:r.payload["status"] for r in risks}, orders=0, selection="ALL_REGISTERED_CASES")}
