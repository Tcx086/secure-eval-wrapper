"""Policy assessments, deliberately outside forecast and portfolio arithmetic."""
import math

from .contracts import AlphaRiskAssessment, ExecutionFeasibilityDecision


def gate(value): return "UNRESOLVED" if value is None else "PASS" if value else "FAIL"


def feasibility(spec, row, cost, capacity, *, alpha_fresh, regime_available):
    r, c, cap = row.payload, cost.payload, capacity.payload
    components = c["components"]
    gates = dict(alpha_fresh=gate(alpha_fresh), alpha_available=gate(r["missing_reason"] == "AVAILABLE"),
        book_trusted_fresh=gate(c["book_status"] == "AVAILABLE"), quality=gate(r["quality"] != "INVALID" and
            (spec.quality_policy == "CONSERVATIVE" or r["quality"] == "HEALTHY")), regime_available=gate(regime_available),
        minimum_gross=gate(None if r["gross_expected_edge"] is None else abs(r["gross_expected_edge"]) >= spec.minimum_gross_bps),
        minimum_net=gate(None if r["full_net_edge"] is None else r["full_net_edge"] >= spec.minimum_net_bps),
        maximum_spread=gate(None if components["spread"] is None else components["spread"] <= spec.maximum_spread_bps),
        maximum_latency=gate(r["delay_us"] <= spec.maximum_delay_us),
        capacity=gate(None if cap["capacity_proxy"] is None else cap["capacity_proxy"] >= r["test_notional"]*spec.capacity_buffer),
        full_cost_policy=gate(c["completeness_mode"] == "FULL_REQUIRED_COST_MODEL"))
    gates.update({"known_"+k:gate(None if v is None else True) for k,v in components.items()})
    status = "FAIL" if "FAIL" in gates.values() else "UNRESOLVED" if "UNRESOLVED" in gates.values() else "PASS"
    return ExecutionFeasibilityDecision(payload=dict(available_time=r["available_time"], economics_observation_id=row.observation_id,
        execution_feasibility_spec_id=spec.execution_feasibility_spec_id, gates=gates, status=status,
        quality=r["quality"], interpretation="REGISTERED_ENTRY_ECONOMICS_ASSESSMENT_NOT_AN_ORDER"))


def assess_risk(spec, rows, capacities, alpha_rows, diagnostics, at):
    """All preregistered regimes remain visible, including empty/failed scopes."""
    sources = {getattr(r, r._id_field):r for r in alpha_rows}
    cap = {r.observation_id:r.payload for r in capacities}
    tail, stress, missing_tail = [], [], False
    for d in diagnostics.values():
        for name, scope in d["decision"]["scopes"].items():
            t = scope["tail"]
            if t["status"] == "MEASURED": tail.extend((t["joint_lower_rate"], t["joint_upper_rate"]))
            else: missing_tail = True
            if "STRESS" in name and scope["raw_correlation"] is not None: stress.append(abs(scope["raw_correlation"]))
    result = []
    breadth = len({r.payload["regime_label"] for r in rows if r.payload["regime_label"] is not None and r.payload["missing_reason"] == "AVAILABLE"})
    for scope in ("ALL", "NORMAL", "STRESS"):
        selected = [r for r in rows if scope == "ALL" or r.payload["regime_label"] == scope]
        values = [r.payload for r in selected]
        magnitudes = [abs(r["gross_expected_edge"]) for r in values if r["gross_expected_edge"] is not None]
        decay = [max(0., r["execution_price_deterioration_bps"]) for r in values if r["execution_price_deterioration_bps"] is not None]
        fractions = [r["total_known_cost"]/abs(r["gross_expected_edge"]) for r in values if r["gross_expected_edge"]]
        concentration = []
        for r in values:
            a = sources[r["source_alpha_observation_id"]]
            parts = [*a.contributions, a.intercept] if hasattr(a, "contributions") and a.value is not None else [a.value]
            if None not in parts and sum(map(abs, parts)) > 0: concentration.append(max(map(abs, parts))/math.fsum(map(abs, parts)))
        raw = dict(forecast_magnitude_bps=max(magnitudes, default=None), latency_deterioration_bps=max(decay, default=None),
            known_cost_fraction=max(fractions, default=None), contribution_share=max(concentration, default=None),
            tail_cooccurrence=None if missing_tail else max(tail, default=None), stress_dependence=max(stress, default=None),
            regime_breadth=breadth, missing_fraction=sum(r["missing_reason"] != "AVAILABLE" for r in values)/len(values) if values else None,
            capacity_sufficient=all(cap[r["capacity_evidence_id"]]["capacity_proxy"] >= r["test_notional"] for r in values)
                if values and all(cap[r["capacity_evidence_id"]]["capacity_proxy"] is not None for r in values) else None,
            costs_complete=all(not r["unknown_cost_components"] for r in values) if values else None,
            diagnostics=diagnostics)
        checks = {}
        for key, limit in (("forecast_magnitude_bps", spec.maximum_forecast_bps), ("latency_deterioration_bps", spec.maximum_latency_deterioration_bps),
            ("known_cost_fraction", spec.maximum_cost_fraction), ("contribution_share", spec.maximum_contribution_share),
            ("tail_cooccurrence", spec.maximum_tail_cooccurrence), ("missing_fraction", spec.maximum_missing_fraction)):
            checks[key] = gate(None if raw[key] is None else raw[key] <= limit)
        if spec.maximum_stress_dependence is not None: checks["stress_dependence"] = gate(None if raw["stress_dependence"] is None else raw["stress_dependence"] <= spec.maximum_stress_dependence)
        checks["regime_breadth"] = gate(breadth >= spec.minimum_regime_breadth)
        if spec.require_capacity: checks["capacity_sufficient"] = gate(raw["capacity_sufficient"])
        checks["costs_complete"] = gate(None if not raw["costs_complete"] else True)
        status = "FAIL" if "FAIL" in checks.values() else "INSUFFICIENT_EVIDENCE" if "UNRESOLVED" in checks.values() else "CONDITIONAL" if any(r["quality"] != "HEALTHY" for r in values) else "PASS"
        result.append(AlphaRiskAssessment(payload=dict(available_time=at, alpha_risk_policy_spec_id=spec.alpha_risk_policy_spec_id,
            scope=scope, economics_observation_ids=[r.observation_id for r in selected], raw_diagnostics=raw, checks=checks,
            blocking_reasons=sorted(k for k,v in checks.items() if v != "PASS"), status=status, interpretation="ALPHA_LEVEL_RESEARCH_NO_PORTFOLIO_RISK")))
    return result
