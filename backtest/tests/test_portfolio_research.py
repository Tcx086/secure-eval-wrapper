"""Synthetic mechanism and authority tests, never portfolio profitability evidence."""
import copy
import hashlib
import json
from dataclasses import replace

import pytest

from backtest.alpha.portfolio_research import *
from backtest.alpha.portfolio_research.allocation import desired, allocate, risk_view, violations
from backtest.alpha.portfolio_research.contracts import ORDER
from backtest.alpha.portfolio_research.runtime import PortfolioRuntime
from backtest.alpha.portfolio_research.sources import portfolio_snapshot, authenticate
from backtest.alpha.portfolio_research.example import quote_events, session_for
from backtest.alpha.evidence.storage import json_record
from backtest.discovery.identity import semantic_id, canonical_json_bytes
from backtest.discovery.validation import DiscoveryValidationError
from backtest.replay.example import at, instrument
from backtest.replay.sources import EventReplaySource

ERROR = (ValueError, DiscoveryValidationError)


def ident(prefix, n=0): return semantic_id(prefix,dict(synthetic_test_only=n))


def channel(n,owner):
    return PortfolioAlphaChannel(source_spec_id=ident("alpha-combination",n),economics_spec_id=ident("alpha-economics-spec",n),m11_bundle_id=ident("m11-bundle",n),
        risk_bundle_id=ident("m11-bundle",100+n),risk_assessment_id=ident("alpha-risk-assessment",n),authority_id=ident("portfolio-input-authority",n),
        combination_spec_id=ident("alpha-combination",n),candidate_v2_ids=(ident("candidate-v2",n),),alpha_expression_ids=(ident("alpha-expression",n),
        ),m9_decision_ids=(ident("distinctness-decision",n),),instrument=owner,economic_asset=owner.symbol.replace("USDT",""),horizon_seconds=1.)


def authority(c,sign=1,*,capacity=10000.):
    rows,feas,caps = [],{},{}
    for n,ms in enumerate((190000,191000,192000)):
        eid,cid = ident("alpha-economics-observation",c.portfolio_channel_id+str(n)),ident("capacity-evidence",c.portfolio_channel_id+str(n))
        rows.append(dict(observation_id=eid,payload=dict(available_time=at(ms),evaluation_time=at(ms),instrument=c.instrument.to_record(),horizon_seconds=1.,units="BPS",
            quality="HEALTHY",missing_reason="AVAILABLE",source_alpha_observation_id=ident("combined-alpha-observation",n),source_lineage={},capacity_evidence_id=cid,
            regime_observation_id=None,regime_label="NORMAL",cost_status="COMPLETE",full_net_edge=10.,net_edge_before_unknown_costs=10.,directional_gross_edge=11.,gross_expected_edge=sign*11.)))
        feas[eid] = dict(observation_id=ident("execution-feasibility-decision",n),payload=dict(available_time=at(ms),status="PASS"))
        caps[cid] = dict(observation_id=cid,payload=dict(available_time=at(ms),capacity_proxy=capacity))
    return dict(economics=rows,feasibility=feas,capacity=caps,risk=dict(observation_id=c.risk_assessment_id,payload=dict(available_time=at(181000),status="PASS")),
        stage="ALPHA_ECONOMICS_RESEARCH_READY",diagnostics={},economics_spec={})


def fixture(scales=(5000.,3000.,4000.,4000.),signs=(1,-1,1,1),**limits):
    channels = tuple(channel(i,o) for i,o in enumerate((instrument("BINANCE"),instrument("BINANCE"),instrument("OKX"),instrument("BINANCE","ETHUSDT"))))
    eligibility = PortfolioEligibilityPolicy(max_age_us=500000,risk_max_age_us=20000000)
    mappings = tuple(ExposureMappingSpec(channel=c,eligibility=eligibility,family="SIGN_ONLY_FIXED_NOTIONAL",scale=v,maximum_notional=30000.) for c,v in zip(channels,scales))
    universe = PortfolioUniverseSpec(channels=channels)
    spec = PortfolioConstructionSpec(universe=universe,mappings=mappings,budgets=PortfolioRiskBudgetSpec(channel_budgets={c.portfolio_channel_id:50000. for c in channels},clusters={}),
        constraints=PortfolioConstraintSpec(**dict(dict(max_gross=100000.,max_net=100000.,max_instrument=50000.,max_venue=100000.,max_channel=50000.),**limits)),
        rebalance=RebalancePolicySpec(times=(at(190000),at(191000),at(192000)),minimum_interval_us=1000000,maximum_turnover=100000.),research_capital=100000.,end_time=at(193000))
    auth = {c.portfolio_channel_id:authority(c,sign) for c,sign in zip(channels,signs)}
    return spec,auth,channels


def evaluate(spec,auth,previous=None,now=None):
    now = now or at(190000)
    rows = [desired(m,auth[m.channel.portfolio_channel_id],now) for m in spec.mappings]
    previous = previous or {c.portfolio_channel_id:0. for c in spec.universe.channels}
    return allocate(spec,rows,previous,now),rows


def test_opposing_net_retains_channel_gross_and_full_identity():
    s,a,c = fixture()
    (intent,risk),rows = evaluate(s,a)
    stages = intent.payload["contribution_stages"]
    assert stages["after_netting"][c[0].portfolio_channel_id] == 5000
    assert stages["after_netting"][c[1].portfolio_channel_id] == -3000
    assert intent.payload["per_instrument_targets"][c[0].instrument.identity] == 2000
    assert risk.payload["diagnostics"]["channel_gross"] == 16000
    assert len(intent.payload["per_instrument_targets"]) == 3
    assert risk.payload["diagnostics"]["economic_asset_net"] == {"BTC":6000.,"ETH":4000.}
    assert risk.payload["diagnostics"]["venue_gross"] == {"BINANCE":6000.,"OKX":4000.}


def test_shared_capacity_collision():
    s,a,c = fixture(scales=(8000.,7000.,1.,1.),signs=(1,1,1,1))
    (intent,_),_ = evaluate(s,a)
    assert intent.payload["per_instrument_targets"][c[0].instrument.identity] == pytest.approx(10000.)
    assert intent.payload["channel_contributions"][c[0].portfolio_channel_id] == pytest.approx(8000*2/3)
    assert intent.payload["channel_contributions"][c[1].portfolio_channel_id] == pytest.approx(7000*2/3)


def test_gross_scaling_btc_eth_and_attributed_adjustments():
    s,a,c = fixture(scales=(5000.,5000.,1.,10000.),signs=(1,1,1,1),max_gross=15000.)
    a[c[2].portfolio_channel_id]["economics"] = []
    (intent,_),_ = evaluate(s,a)
    assert intent.payload["per_instrument_targets"][c[0].instrument.identity] == pytest.approx(7500.)
    assert intent.payload["per_instrument_targets"][c[3].instrument.identity] == pytest.approx(7500.)
    assert next(v for v in intent.payload["constraint_audit"] if v["constraint"]=="GROSS")["factor"] == .75
    for cid,v in intent.payload["channel_contributions"].items():
        assert v == pytest.approx(intent.payload["contribution_stages"]["raw_desired"][cid]+intent.payload["adjustments"]["final_target"][cid])


def test_fixed_m9_cluster_retains_both_related_channels():
    s,a,c = fixture(scales=(5000.,4000.,1.,1.),signs=(1,1,1,1))
    budgets = replace(s.budgets,clusters={"related":dict(channels=[x.portfolio_channel_id for x in c[:2]],cap=6000.,m9_decision_ids=c[0].m9_decision_ids)},portfolio_risk_budget_id="")
    s = replace(s,budgets=budgets,portfolio_construction_id="")
    (intent,risk),_ = evaluate(s,a)
    assert risk.payload["diagnostics"]["cluster_gross"]["related"] == pytest.approx(6000.)
    assert all(intent.payload["channel_contributions"][x.portfolio_channel_id]>0 for x in c[:2])


@pytest.mark.parametrize("limit,value",[("max_gross",3000.),("max_net",2000.),("max_instrument",1000.),("max_venue",2000.),("max_channel",1000.)])
def test_every_limit_explicit_and_passing(limit,value):
    s,a,c = fixture(**{limit:value})
    (intent,_),_ = evaluate(s,a)
    assert intent.payload["status"] == "CONSTRAINED"
    assert not violations(s,intent.payload["channel_contributions"],intent.payload["capacity_limits"])


def test_turnover_prevents_silent_flip():
    s,a,c = fixture(scales=(5000.,1.,1.,1.),signs=(-1,1,1,1))
    for other in c[1:]: a[other.portfolio_channel_id]["economics"] = []
    s = replace(s,rebalance=replace(s.rebalance,maximum_turnover=2000.,rebalance_policy_id=""),portfolio_construction_id="")
    old = {x.portfolio_channel_id:5000. if x==c[0] else 0. for x in c}
    (intent,_),_ = evaluate(s,a,old)
    assert intent.payload["channel_contributions"][c[0].portfolio_channel_id] == pytest.approx(3000.)
    assert intent.payload["turnover_estimate"] == 2000.


def test_infeasible_turnover_retains_actual_violations_explicitly():
    s,a,c = fixture(max_gross=1000.)
    s = replace(s,rebalance=replace(s.rebalance,maximum_turnover=100.,rebalance_policy_id=""),portfolio_construction_id="")
    old = {x.portfolio_channel_id:5000. if x==c[0] else 0. for x in c}
    (intent,_),_ = evaluate(s,a,old)
    assert intent.payload["status"] == "BLOCKED" and "GROSS" in intent.payload["retained_actual_violations"]
    assert dict(intent.payload["channel_contributions"]) == old


@pytest.mark.parametrize("case,reason",[("future","MISSING_OR_AMBIGUOUS_ECONOMICS"),("risk_future","RISK_NOT_PUBLISHED"),("risk_fail","RISK_FAIL"),
    ("feasibility","FEASIBILITY_FAIL"),("cost","INCOMPLETE_COSTS"),("capacity","CAPACITY_UNAVAILABLE"),("quality","QUALITY_REJECTED"),
    ("stale","STALE_ECONOMICS"),("net","NET_EDGE_UNAVAILABLE_OR_LOW")])
def test_ineligible_no_fallback_and_visible_rejection(case,reason):
    s,a,c = fixture()
    key = c[0].portfolio_channel_id
    auth = a[key]
    if case=="future": auth["economics"] = auth["economics"][1:]
    elif case=="risk_future": auth["risk"]["payload"]["available_time"] = at(190001)
    elif case=="risk_fail": auth["risk"]["payload"]["status"] = "FAIL"
    elif case=="feasibility": next(iter(auth["feasibility"].values()))["payload"]["status"] = "FAIL"
    elif case=="cost": auth["economics"][0]["payload"]["cost_status"] = "INCOMPLETE"
    elif case=="capacity": next(iter(auth["capacity"].values()))["payload"]["capacity_proxy"] = None
    elif case=="quality": auth["economics"][0]["payload"]["quality"] = "DEGRADED"
    elif case=="net": auth["economics"][0]["payload"]["full_net_edge"] = None
    row = desired(next(m for m in s.mappings if m.channel==c[0]),auth,at(190600) if case=="stale" else at(190000))
    assert row.payload["signed_desired_notional"] is None and reason in row.payload["rejection_reasons"]


def test_mapping_linear_deadband_and_identity():
    s,a,c = fixture()
    m = s.mappings[0]
    linear = replace(m,family="CLIPPED_LINEAR_EDGE_TO_NOTIONAL",scale=100.,maximum_notional=900.,exposure_mapping_id="")
    assert abs(desired(linear,a[m.channel.portfolio_channel_id],at(190000)).payload["signed_desired_notional"]) == 900.
    dead = replace(linear,deadband_bps=11.,exposure_mapping_id="")
    assert desired(dead,a[m.channel.portfolio_channel_id],at(190000)).payload["signed_desired_notional"] == 0.
    assert len({m.exposure_mapping_id,linear.exposure_mapping_id,dead.exposure_mapping_id}) == 3


def test_conflict_policy_and_active_instrument_bound():
    s,a,c = fixture()
    abstain = replace(s,netting="ABSTAIN_ON_CONFLICT",portfolio_construction_id="")
    (intent,_),_ = evaluate(abstain,a)
    assert intent.payload["per_instrument_targets"][c[0].instrument.identity] == 0.
    limited = replace(s,constraints=replace(s.constraints,max_active_instruments=1,portfolio_constraint_id=""),portfolio_construction_id="")
    (intent,_),_ = evaluate(limited,a)
    assert intent.payload["status"] == "BLOCKED" and "ACTIVE_INSTRUMENTS" in intent.payload["blocking_reasons"]


def test_semantic_channel_order_and_minimum_change():
    s,a,c = fixture()
    permuted = replace(s,universe=PortfolioUniverseSpec(channels=tuple(reversed(c))),mappings=tuple(reversed(s.mappings)),portfolio_construction_id="")
    assert s.portfolio_construction_id == permuted.portfolio_construction_id
    assert evaluate(s,a)[0][0] == evaluate(permuted,a)[0][0]
    no_small = replace(s,rebalance=replace(s.rebalance,minimum_change=5000.,rebalance_policy_id=""),portfolio_construction_id="")
    (intent,_),_ = evaluate(no_small,a)
    assert all(v==0 for v in intent.payload["per_instrument_targets"].values())


def test_missing_risk_capacity_and_gross_mapping_are_not_upgraded():
    s,a,c = fixture()
    m = s.mappings[0]
    with pytest.raises(ERROR): replace(m,economic_source="GROSS_EDGE",exposure_mapping_id="")
    relaxed = replace(m,eligibility=replace(m.eligibility,require_complete_costs=False,portfolio_eligibility_id=""),economic_source="GROSS_EDGE",exposure_mapping_id="")
    assert relaxed.exposure_mapping_id != m.exposure_mapping_id
    a[m.channel.portfolio_channel_id]["risk"]["payload"]["status"] = "INSUFFICIENT_EVIDENCE"
    assert desired(relaxed,a[m.channel.portfolio_channel_id],at(190000)).payload["signed_desired_notional"] is None


def test_units_fx_schedule_and_cluster_authority_are_structural():
    s,a,c = fixture()
    with pytest.raises(ERROR): PortfolioUniverseSpec(channels=(c[0],replace(c[1],currency="USD",portfolio_channel_id="")))
    with pytest.raises(ERROR): replace(s.rebalance,times=(at(190000),at(190010)),rebalance_policy_id="")
    with pytest.raises(ERROR): replace(s.budgets,clusters={"hidden":dict(channels=[x.portfolio_channel_id for x in c[:2]],cap=1000.,m9_decision_ids=[])},portfolio_risk_budget_id="")
    with pytest.raises(ERROR): replace(s.mappings[0],scale=float("nan"),exposure_mapping_id="")


@pytest.mark.parametrize("change",[dict(netting="BEST_SHARPE"),dict(execution_fidelity="L2"),dict(capital_semantics="LIVE_CAPITAL"),
    dict(constraint_order=tuple(reversed(ORDER))),dict(research_capital=float("inf")),dict(marking="FORCE_LIQUIDATE")])
def test_invalid_policy_and_no_optimizer(change):
    s,_,_ = fixture()
    with pytest.raises(ERROR): replace(s,**change,portfolio_construction_id="")


def lower_runtime():
    s,a,c = fixture()
    events = sorted([e for owner in {x.instrument for x in c} for e in quote_events(owner,[190000,190050,191000,191050,192000,192050,193000])],key=lambda e:(e.available_time,e.event_id))
    snap = portfolio_snapshot(s.universe.channels,a,events)
    plan = PortfolioResearchPlan(spec=s,evaluation_snapshot=snap,market_authority_id=ident("portfolio-input-authority"),target_feature_id=ident("feature"),m7_graph_id=ident("component-graph"),m7_scope_id=ident("evidence-scope"))
    return plan,dict(authorities=a,events=events,source=EventReplaySource.synthetic(events))


def test_runtime_arrival_ledger_attribution_and_open_positions():
    p,a = lower_runtime()
    runtime = PortfolioRuntime(p,a); runtime.run(); docs = runtime.documents()
    fills = docs["execution/fills.json"]
    assert fills and fills[0]["event_time"] == at(190050)
    assert fills[0]["reference_price"] != 100.0005
    reconcile = docs["accounting/reconciliation.json"]
    assert abs(reconcile["residual"]) < 1e-7
    assert sum(v["known_cost_adjusted_pnl"] for v in docs["attribution/channel.json"].values()) == pytest.approx(reconcile["attributed_pnl"])
    assert sum(v["known_cost_adjusted_pnl"] for v in docs["attribution/venue.json"].values()) == pytest.approx(reconcile["attributed_pnl"])
    assert docs["accounting/positions.json"] and docs["metrics/portfolio.json"]["net_sharpe"] is None
    assert docs["evidence/m12-evidence.json"]["round_trip_cost_completeness"] == "INCOMPLETE"


def test_restart_all_outputs_and_same_time_permutation():
    p,a = lower_runtime()
    full = PortfolioRuntime(p,a); full.run()
    partial = PortfolioRuntime(p,a); replay = partial.run(stop_after=at(191000))
    resumed = PortfolioRuntime(p,a,resume_boundary=partial.checkpoint()); resumed.run(checkpoint=replay.checkpoint)
    assert canonical_json_bytes(full.documents()) == canonical_json_bytes(resumed.documents())
    reversed_events = sorted(reversed(a["events"]),key=lambda e:e.available_time)
    shuffled = PortfolioRuntime(p,{**a,"source":EventReplaySource.synthetic(reversed_events)}); shuffled.run()
    assert canonical_json_bytes(full.documents()) == canonical_json_bytes(shuffled.documents())


def test_multiple_increases_then_reduction_uses_fifo_entry_time():
    p,a = lower_runtime()
    mappings = tuple(replace(m,family="CLIPPED_LINEAR_EDGE_TO_NOTIONAL",scale=100.,exposure_mapping_id="") for m in p.spec.mappings)
    p = replace(p,spec=replace(p.spec,mappings=mappings,portfolio_construction_id=""),portfolio_research_plan_id="")
    for auth in a["authorities"].values():
        for row,edge in zip(auth["economics"],(10.,20.,5.)): row["payload"]["full_net_edge"] = edge
    runtime = PortfolioRuntime(p,a); runtime.run()
    docs = runtime.documents()
    assert len(docs["attribution/lots.json"]) == 4
    assert {r["entry_time"] for r in docs["accounting/positions.json"]} == {at(191050)}
    assert abs(docs["accounting/reconciliation.json"]["residual"]) < 1e-7


def test_future_market_and_economics_perturbation_prefix():
    p,a = lower_runtime()
    full = PortfolioRuntime(p,a); full.run()
    changed = copy.deepcopy(a["authorities"])
    for auth in changed.values(): auth["economics"][-1]["payload"]["full_net_edge"] = -100.
    events = [e for e in a["events"] if e.available_time<=at(191000)]
    later = [e for owner in {c.instrument for c in p.spec.universe.channels} for e in quote_events(owner,[191050,192000,192050,193000])]
    perturbed = PortfolioRuntime(p,{**a,"authorities":changed,"source":EventReplaySource.synthetic(sorted(events+later,key=lambda e:(e.available_time,e.event_id)))}); perturbed.run()
    for name in ("intents","desires","states","risks"):
        assert [r.observation_id for r in getattr(full,name) if r.payload["available_time"]<=at(191000)] == [r.observation_id for r in getattr(perturbed,name) if r.payload["available_time"]<=at(191000)]


@pytest.fixture(scope="module")
def official(tmp_path_factory):
    from backtest.alpha.portfolio_research.example import prepare, execute
    root = tmp_path_factory.mktemp("portfolio")/"campaign"
    context = prepare(root)
    context["summary"] = execute(context)
    return context


def test_official_campaign_m7_and_eligibility(official):
    assert official["summary"]["attempts"] == 5
    assert (official["root"]/"m7-portfolio/manifest.json").exists()
    for row in official["summary"]["results"]:
        assert row["round_trip_cost_completeness"] == "INCOMPLETE"
    docs = json_record(official["root"]/"balanced","portfolio/targets.json")
    assert any(r["payload"]["signed_desired_notional"]>0 for r in docs if r["payload"]["signed_desired_notional"] is not None)
    assert any(r["payload"]["signed_desired_notional"]<0 for r in docs if r["payload"]["signed_desired_notional"] is not None)


def test_zero_fill_portfolio_cannot_claim_capacity_support(official):
    from backtest.alpha.portfolio_research.evidence import write_m12_evidence, m12_evidence
    root = official["root"]
    assert not json_record(root/"stale", "execution/fills.json")
    graph = official["source"]["graph"]
    manifest = write_m12_evidence(root, "m7-stale-capacity.json", bundle_root=root/"stale", planner=official["planner"], authority_root=root, graph=graph)
    claims = m12_evidence(root, manifest, graph)
    assert claims["PORTFOLIO_CAPACITY"]["assessment"] == "UNSUPPORTED"


def test_official_authority_substitution_and_unregistered_variant(official,tmp_path):
    p,_,_,refs = next(iter(official["registrations"].values()))
    changed = copy.deepcopy(refs)
    first = next(iter(changed["channels"]))
    changed["channels"][first]["economics"] = changed["channels"][first]["risk"]
    with pytest.raises(ERROR): authenticate(p,root=official["root"],references=changed)
    with pytest.raises(ERROR): run_m12(p,planner=official["planner"],session=session_for(p,official["planner"]),search_space_id=ident("search-space"),authority_root=official["root"],output_root=tmp_path/"new",audit_time="2026-01-05T01:00:00Z")


def test_external_byte_tampering_fails_despite_replay_cache(official):
    root = official["root"]
    member = root/"btc/upstream/sources/a/model.json"
    payload = member.read_bytes()
    try:
        member.write_bytes(payload+b" ")
        with pytest.raises(ERROR): verify_m12_bundle(root/"balanced",planner=official["planner"],authority_root=root)
    finally: member.write_bytes(payload)


def test_output_tampering_rehashed_manifest_fails(official,tmp_path,monkeypatch):
    import shutil
    root = tmp_path/"forged"
    shutil.copytree(official["root"]/"balanced",root)
    name = "portfolio/intents.json"
    rows = json_record(root,name); rows[0]["payload"]["turnover_estimate"] = 999999.
    (root/name).write_bytes(canonical_json_bytes(rows))
    manifest = json_record(root,"manifest.json")
    manifest["files"][name] = hashlib.sha256((root/name).read_bytes()).hexdigest()
    manifest["m12_bundle_id"] = semantic_id("m12-bundle",{k:v for k,v in manifest.items() if k!="m12_bundle_id"})
    (root/"manifest.json").write_bytes(canonical_json_bytes(manifest))
    # Even a matching result envelope cannot turn forged numbers into evidence.
    from types import SimpleNamespace
    from backtest.alpha.portfolio_research import artifacts
    original = artifacts.journal
    trial_id = json_record(root,"audit/trial.json")["trial_id"]
    def forged_journal(planner,name):
        journal = original(planner,name)
        if name!="results": return journal
        rows = [SimpleNamespace(payload={**r.payload,**({"bundle_id":manifest["m12_bundle_id"]} if r.payload["trial_id"]==trial_id else {})}) for r in journal.records()]
        return SimpleNamespace(records=lambda:rows)
    monkeypatch.setattr(artifacts,"journal",forged_journal)
    with pytest.raises(ERROR,match="semantic replay failed"):
        verify_m12_bundle(root,planner=official["planner"],authority_root=official["root"])


def test_post_exposure_expansion_requires_parent_and_disclosure(official):
    from backtest.alpha.portfolio_research.example import space_for
    from backtest.alpha.combination.sources import inherit_exposure
    from backtest.alpha.architecture import SearchSpaceSpec
    planner = official["planner"]
    regs = {pid:(p,session_for(p,planner),assumptions,refs) for pid,(p,_,assumptions,refs) in official["registrations"].items()}
    space = space_for(planner,regs,"M12_EXPLICIT_PORTFOLIOS","2026-01-05T02:00:00Z",{pid:p.choices() for pid,(p,*_) in regs.items()})
    with pytest.raises(ERROR,match="expansion requires explicit parent"):
        register_portfolio_search(planner,space,regs,authority_root=official["root"])
    hidden = replace(space,prior_inspection_ids=(),search_space_id="")
    with pytest.raises(ERROR,match="exposure must be disclosed"):
        register_portfolio_search(planner,hidden,regs,authority_root=official["root"])


def test_changed_registered_attempt_is_invalid_and_retained(official,tmp_path):
    from backtest.alpha.portfolio_research.governance import journal
    p,_,_,refs = next(iter(official["registrations"].values()))
    changed = replace(p,spec=replace(p.spec,research_capital=99999.,portfolio_construction_id=""),portfolio_research_plan_id="")
    session = session_for(p,official["planner"])
    with pytest.raises(ERROR,match="changed registered plan"):
        run_m12(changed,planner=official["planner"],session=session,search_space_id=official["space"].search_space_id,
            authority_root=official["root"],output_root=tmp_path/"invalid",audit_time="2026-01-05T03:00:00Z")
    assert session.trial.status.value == "INVALID"
    audit = portfolio_search_audit(official["planner"],official["space"].search_space_id)
    assert len(audit["attempts"]) == len(official["registrations"])+1
    assert audit["attempts"][-1]["status"] == "INVALID"
