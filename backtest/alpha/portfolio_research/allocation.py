"""Causal eligibility, explicit economic mapping and attributed fixed scaling."""
import math

from backtest.alpha.search.contracts import require
from backtest.factors.engine import time
from .contracts import DesiredExposureObservation, PortfolioIntent, PortfolioRiskAssessment


def age(now, at): return (time(now)-time(at)).total_seconds()*1e6


def desired(mapping, authority, now):
    c, p = mapping.channel, mapping.eligibility
    candidates = [v for v in authority["economics"] if v["payload"]["available_time"] <= now]
    latest = max((v["payload"]["available_time"] for v in candidates), default=None)
    selected = [v for v in candidates if v["payload"]["available_time"] == latest]
    row = selected[0] if len(selected) == 1 else None
    reasons, lineage = [], dict(risk_assessment_id=c.risk_assessment_id, m9_decision_ids=c.m9_decision_ids,
        candidate_v2_ids=c.candidate_v2_ids, alpha_expression_ids=c.alpha_expression_ids, combination_spec_id=c.combination_spec_id)
    risk = authority["risk"]["payload"]
    if risk["available_time"] > now: reasons.append("RISK_NOT_PUBLISHED")
    elif age(now, risk["available_time"]) > p.risk_max_age_us: reasons.append("STALE_RISK")
    elif risk["status"] not in p.allowed_risk: reasons.append("RISK_"+risk["status"])
    cap, value, quality = None, None, "INVALID"
    if row is None: reasons.append("MISSING_OR_AMBIGUOUS_ECONOMICS")
    else:
        r = row["payload"]
        quality = r["quality"]
        require(r["instrument"] == c.instrument.to_record() and r["horizon_seconds"] == c.horizon_seconds and r["units"] == c.units, "economics channel substitution")
        f = authority["feasibility"][row["observation_id"]]
        capacity = authority["capacity"][r["capacity_evidence_id"]]
        require(f["payload"]["available_time"] <= now and capacity["payload"]["available_time"] <= now, "future dependent economics evidence")
        lineage.update(economics_observation_id=row["observation_id"], source_alpha_observation_id=r["source_alpha_observation_id"],
            source_lineage=r["source_lineage"], capacity_evidence_id=r["capacity_evidence_id"], feasibility_id=f["observation_id"],
            regime_observation_id=r["regime_observation_id"], regime_label=r["regime_label"])
        if age(now, r["available_time"]) > p.max_age_us: reasons.append("STALE_ECONOMICS")
        if r["missing_reason"] != "AVAILABLE": reasons.append(r["missing_reason"])
        if quality == "INVALID" or quality != "HEALTHY" and p.quality_policy == "HEALTHY_ONLY": reasons.append("QUALITY_REJECTED")
        if risk["available_time"] <= now and p.required_stage != "ANY_RESEARCH" and authority["stage"] != p.required_stage: reasons.append("M11_QUALIFICATION_STAGE")
        if f["payload"]["status"] not in p.allowed_feasibility: reasons.append("FEASIBILITY_"+f["payload"]["status"])
        if p.require_complete_costs and r["cost_status"] != "COMPLETE": reasons.append("INCOMPLETE_COSTS")
        cap = capacity["payload"]["capacity_proxy"]
        if cap is None or age(now, capacity["payload"]["available_time"]) > p.max_age_us: reasons.append("CAPACITY_UNAVAILABLE"); cap = None
        if r["full_net_edge"] is None or r["full_net_edge"] < p.minimum_net_edge_bps:
            if mapping.economic_source == "FULL_NET_EDGE" or p.require_complete_costs: reasons.append("NET_EDGE_UNAVAILABLE_OR_LOW")
        edge = r[{"FULL_NET_EDGE":"full_net_edge", "NET_BEFORE_UNKNOWN_COSTS":"net_edge_before_unknown_costs", "GROSS_EDGE":"directional_gross_edge"}[mapping.economic_source]]
        signed = r["gross_expected_edge"]
        if edge is None or signed is None: reasons.append("MAPPING_INPUT_MISSING")
        if not reasons:
            magnitude = 0. if edge <= mapping.deadband_bps else min(mapping.maximum_notional, mapping.scale if mapping.family == "SIGN_ONLY_FIXED_NOTIONAL" else mapping.scale*edge)
            if magnitude < mapping.minimum_notional: magnitude = 0.
            value = math.copysign(magnitude, signed) if signed else 0.
    return DesiredExposureObservation(payload=dict(available_time=now, evaluation_time=now, portfolio_channel_id=c.portfolio_channel_id,
        source_economics_observation_id=row["observation_id"] if row else None, instrument=c.instrument.to_record(), horizon_seconds=c.horizon_seconds,
        economic_source=mapping.economic_source, mapping_spec_id=mapping.exposure_mapping_id, signed_desired_notional=value,
        pre_constraint_desired_notional=value, capacity_proxy=cap, quality=quality, missing_reason="AVAILABLE" if not reasons else "INELIGIBLE",
        rejection_reasons=sorted(set(reasons)), lineage=lineage))


def risk_view(spec, contributions):
    channels = {c.portfolio_channel_id:c for c in spec.universe.channels}
    instruments, venues, assets = {}, {}, {}
    for cid, value in sorted(contributions.items()):
        owner = channels[cid].instrument.identity
        instruments[owner] = instruments.get(owner, 0.)+value
    for owner, value in sorted(instruments.items()):
        c = next(c for c in channels.values() if c.instrument.identity == owner)
        venues[c.instrument.venue] = venues.get(c.instrument.venue, 0.)+abs(value)
        assets[c.economic_asset] = assets.get(c.economic_asset, 0.)+value
    gross = math.fsum(map(abs, instruments.values()))
    channel_gross = math.fsum(map(abs, contributions.values()))
    return dict(instruments=instruments, venue_gross=venues, economic_asset_net=assets, gross=gross, net=math.fsum(instruments.values()),
        channel_gross=channel_gross, channel_contributions=dict(contributions),
        channel_concentration={k:abs(v)/channel_gross if channel_gross else 0. for k,v in contributions.items()},
        cluster_concentration={key:math.fsum(abs(contributions[cid]) for cid in v["channels"])/channel_gross if channel_gross else 0. for key,v in spec.budgets.clusters.items()},
        cluster_gross={key:math.fsum(abs(contributions[cid]) for cid in v["channels"]) for key,v in spec.budgets.clusters.items()},
        active_channels=sum(abs(v)>1e-9 for v in contributions.values()), active_instruments=sum(abs(v)>1e-9 for v in instruments.values()),
        instrument_concentration={k:abs(v)/gross if gross else 0. for k,v in instruments.items()},
        venue_concentration={k:v/gross if gross else 0. for k,v in venues.items()})


def violations(spec, contributions, capacities):
    v, c = risk_view(spec, contributions), spec.constraints
    result = []
    for key, value, limit in [("GROSS", v["gross"], c.max_gross), ("NET", abs(v["net"]), c.max_net),
        ("ACTIVE_INSTRUMENTS", v["active_instruments"], c.max_active_instruments)]:
        if value > limit+1e-7: result.append(key)
    for key,value in contributions.items():
        if abs(value) > min(c.max_channel, spec.budgets.channel_budgets[key])+1e-7: result.append("CHANNEL:"+key)
    for key,value in v["instruments"].items():
        if abs(value) > c.max_instrument+1e-7: result.append("INSTRUMENT:"+key)
        if abs(value)>1e-7 and (capacities.get(key) is None or abs(value)>capacities[key]+1e-7): result.append("CAPACITY:"+key)
    for key,value in v["venue_gross"].items():
        if value>c.max_venue+1e-7: result.append("VENUE:"+key)
    for key,value in v["cluster_gross"].items():
        if value>spec.budgets.clusters[key]["cap"]+1e-7: result.append("CLUSTER:"+key)
    return sorted(result)


def allocate(spec, observations, previous, now):
    """Fixed sequence, with a final feasibility check after bounded turnover.

    Old holdings can already violate a new capacity constraint. If the registered
    turnover cannot reach a feasible target, publish BLOCKED and retain actual
    holdings explicitly; never label an infeasible fallback as a passing target.
    """
    channels = {c.portfolio_channel_id:c for c in spec.universe.channels}
    require(set(previous) == set(channels) and all(math.isfinite(v) for v in previous.values()), "exact previous attribution required")
    rows = {r.payload["portfolio_channel_id"]:r for r in observations}
    require(set(rows) == set(channels) and len(rows) == len(observations), "exact desired vector required")
    current = {cid:rows[cid].payload["signed_desired_notional"] or 0. for cid in channels}
    capacities, audit, stages = {}, [], {"raw_desired":dict(current)}
    groups = {owner:sorted(cid for cid,c in channels.items() if c.instrument.identity == owner) for owner in sorted({c.instrument.identity for c in channels.values()})}
    for owner, ids in groups.items():
        caps = [rows[cid].payload["capacity_proxy"] for cid in ids]
        capacities[owner] = min((v for v in caps if v is not None), default=None)
    def scale(name, ids, amount, limit):
        factor = min(1., limit/amount) if amount>0 else 1.
        before = {cid:current[cid] for cid in ids}
        for cid in ids: current[cid] *= factor
        audit.append(dict(constraint=name, factor=factor, before=before, after={cid:current[cid] for cid in ids}, limit=limit))
    if spec.netting == "ABSTAIN_ON_CONFLICT":
        for owner,ids in groups.items():
            if any(current[cid]>0 for cid in ids) and any(current[cid]<0 for cid in ids): scale("NETTING_CONFLICT:"+owner, ids, 1., 0.)
    stages["after_netting"] = dict(current)
    for cid in channels: scale("CHANNEL_BUDGET:"+cid, [cid], abs(current[cid]), min(spec.constraints.max_channel, spec.budgets.channel_budgets[cid]))
    stages["after_risk_budget"] = dict(current)
    for owner,ids in groups.items(): scale("INSTRUMENT:"+owner, ids, abs(math.fsum(current[cid] for cid in ids)), spec.constraints.max_instrument)
    for venue in sorted({c.instrument.venue for c in channels.values()}):
        ids = [cid for cid,c in channels.items() if c.instrument.venue == venue]
        scale("VENUE:"+venue, ids, risk_view(spec,current)["venue_gross"][venue], spec.constraints.max_venue)
    for key,cluster in sorted(spec.budgets.clusters.items()): scale("CLUSTER:"+key, sorted(cluster["channels"]), math.fsum(abs(current[cid]) for cid in cluster["channels"]), cluster["cap"])
    for owner,ids in groups.items(): scale("CAPACITY_TARGET:"+owner, ids, abs(math.fsum(current[cid] for cid in ids)), capacities[owner] or 0.)
    stages["after_capacity"] = dict(current)
    scale("GROSS", list(channels), risk_view(spec,current)["gross"], spec.constraints.max_gross)
    scale("NET", list(channels), abs(risk_view(spec,current)["net"]), spec.constraints.max_net)
    stages["after_portfolio_constraints"] = dict(current)
    # Blend all signed contributions on an instrument together. This preserves
    # offsetting attribution and cannot choose a channel by historical results.
    for owner,ids in groups.items():
        change = abs(math.fsum(current[cid]-previous[cid] for cid in ids))
        factor = min(1., (capacities[owner] or 0.)/change) if change else 1.
        if change < spec.rebalance.minimum_change: factor = 0.
        before = {cid:current[cid] for cid in ids}
        for cid in ids: current[cid] = previous[cid]+factor*(current[cid]-previous[cid])
        audit.append(dict(constraint="CAPACITY_CHANGE:"+owner, factor=factor, before=before, after={cid:current[cid] for cid in ids}, previous={cid:previous[cid] for cid in ids}))
    change = math.fsum(abs(math.fsum(current[cid]-previous[cid] for cid in ids)) for ids in groups.values())
    factor = min(1., spec.rebalance.maximum_turnover/change) if change else 1.
    before = dict(current)
    current = {cid:previous[cid]+factor*(value-previous[cid]) for cid,value in current.items()}
    audit.append(dict(constraint="TURNOVER", factor=factor, before=before, after=dict(current), previous=dict(previous)))
    blockers = violations(spec, current, capacities)
    status = "BLOCKED" if blockers else "CONSTRAINED" if any(r["factor"]<1 for r in audit) else "PASS"
    if blockers: current = dict(previous)
    elif all(r.payload["missing_reason"] != "AVAILABLE" for r in observations): status = "INSUFFICIENT_EVIDENCE"
    stages["final_target"] = dict(current)
    view = risk_view(spec,current)
    turnover = math.fsum(abs(math.fsum(current[cid]-previous[cid] for cid in ids)) for ids in groups.values())
    payload = dict(available_time=now, evaluation_time=now, portfolio_policy_id=spec.portfolio_construction_id,
        risk_budget_id=spec.budgets.portfolio_risk_budget_id, constraint_id=spec.constraints.portfolio_constraint_id,
        desired_observation_ids=[rows[cid].observation_id for cid in channels], per_instrument_targets=view["instruments"],
        channel_contributions=current, contribution_stages=stages, adjustments={k:{cid:v[cid]-stages["raw_desired"][cid] for cid in channels} for k,v in stages.items()},
        constraint_audit=audit, capacity_limits=capacities, turnover_estimate=turnover, status=status, blocking_reasons=blockers,
        retained_actual_violations=violations(spec, previous, capacities) if blockers else [], quality="DEGRADED" if any(r.payload["quality"] != "HEALTHY" for r in observations) else "HEALTHY",
        missingness={cid:rows[cid].payload["rejection_reasons"] for cid in channels}, capital_semantics="RESEARCH_CAPITAL")
    intent = PortfolioIntent(payload=payload)
    risk = PortfolioRiskAssessment(payload=dict(available_time=now, portfolio_intent_id=intent.observation_id, status=status, diagnostics=view,
        turnover_estimate=turnover, blocking_reasons=blockers, interpretation="FIXED_EXPOSURE_CONCENTRATION_NOT_VAR"))
    return intent, risk
