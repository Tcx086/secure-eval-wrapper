"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY M12 campaign.

python -m backtest.alpha.portfolio_research.example --output <new-output-root>
"""
import argparse
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import SearchSpaceSpec, EvidenceRequirement, EvidenceLink, EvidenceGraphSpec
from backtest.alpha.combination.example import diagnostics, session_for as combination_session
from backtest.alpha.combination.example_sources import planner_at, target
from backtest.alpha.combination.contracts import AlphaChannelSpec, CombinationInputPolicy, AlphaCombinationSpec, CombinationResearchPlan, CombinationSearchVariant
from backtest.alpha.combination.sources import authenticate_sources, inherit_exposure
from backtest.alpha.combination.training import combination_snapshot
from backtest.alpha.combination.governance import register_combination_search
from backtest.alpha.combination.artifacts import run_combination
from backtest.alpha.economics.example import context_variant, session_for as economics_session
from backtest.alpha.economics.contracts import (AlphaEconomicsSpec, ExecutionCostSpec, LiquidityMetricSpec, LiquidityMetricObservation, CapacitySpec,
    ExecutionFeasibilitySpec, AlphaRiskPolicySpec, LatencyStressSpec, EconomicsResearchPlan)
from backtest.alpha.economics.sources import seal_inputs, event_record, economics_snapshot, authenticate as authenticate_economics
from backtest.alpha.economics.governance import register_economics_search
from backtest.alpha.economics.artifacts import run_m11
from backtest.alpha.evidence import EvidenceResolver, write_promotion_bundle
from backtest.alpha.evidence.storage import EvidenceArtifactIndex, json_record, write_json
from backtest.alpha.expression.training import _outcome_id
from backtest.alpha.search.example import CODE, ENV, assumptions, hypothesis, register_bindings
from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.models import StudyManifest, EvaluationUniverse
from backtest.discovery.research.execution_plan import StudyExecutionPlan, CampaignManifest
from backtest.discovery.research.governance import GovernedStudySession
from backtest.factors.contracts import FactSourceSpec
from backtest.factors.example import reference_binding, reference_graph
from backtest.factors.registry import FactorRegistry
from backtest.replay.example import at, observation, exact, control, instrument
from .contracts import (LABELS, PortfolioAlphaChannel, PortfolioEligibilityPolicy, ExposureMappingSpec, PortfolioUniverseSpec,
    PortfolioConstraintSpec, PortfolioRiskBudgetSpec, RebalancePolicySpec, PortfolioConstructionSpec, PortfolioResearchPlan)
from .example_sources import source_expression
from .sources import seal_authority, read_channel, portfolio_snapshot, authenticate
from .governance import register_portfolio_search, portfolio_search_audit
from .artifacts import run_m12, verify_m12_bundle
from .evidence import write_m12_evidence, CLAIMS

AUDIT = "2026-01-05T00:00:00Z"


def space_for(planner, registrations, name, date, vectors):
    dimensions = {key:tuple(json.loads(b) for b in sorted({canonical_json_bytes(v[key]) for v in vectors.values()})) for key in next(iter(vectors.values()))}
    campaign = CampaignManifest(1,name,name,tuple(sorted(registrations)),{"method":"DESCRIPTIVE_ONLY","attempts_per_variant":2},date,"REGISTERED")
    return SearchSpaceSpec(1,name,campaign,dimensions,vectors,date,prior_inspection_ids=tuple(sorted(r.inspection_id for r in planner.contamination.records())))


@research_operation
def upstream_group(root, owner, *, reverse=False):
    root = Path(root)
    root.mkdir(parents=True)
    contexts = [source_expression(root/"sources"/name,name,owner,direction=-1 if name=="b" else 1,reverse=reverse) for name in ("a","b","c")]
    diagnostic = diagnostics(root/"m9",contexts)
    channels = tuple(AlphaChannelSpec(alpha_expression_id=c["runtime"].spec.alpha_expression_id,candidate_v2_id=c["runtime"].spec.candidate_v2_id,
        model_artifact_id=c["model"].model_artifact_id,model_runtime_id=c["binding"].model_runtime_id,expression_bundle_id=c["manifest"]["expression_bundle_id"],
        source_authority_id=c["sealed"]["source_authority_id"],raw_alpha=c["raw"],m9_bundle_ids=(d["m9_bundle_id"],),m9_decision_ids=(d["decision_id"],)) for c,d in zip(contexts,diagnostic))
    ids = tuple(c.raw_alpha.raw_alpha_spec_id for c in channels)
    policy = CombinationInputPolicy(ordered_raw_alpha_spec_ids=ids,max_age_us={cid:100000 for cid in ids})
    specs = [AlphaCombinationSpec(channels=channels,input_policy=policy,family="FIXED_WEIGHT",weights=weights) for weights in ((1.,0.,0.),(0.,1.,0.))]
    refs = {c.source_authority_id:"sources/"+name+"/authority.json" for c,name in zip(channels,("a","b","c"))}
    m9refs = {d["m9_bundle_id"]:"m9/"+str(i)+"/authority.json" for i,d in enumerate(diagnostic)}
    planner = planner_at(root)
    auth = authenticate_sources(specs[0],root=root,source_references=refs,m9_references=m9refs)
    inherit_exposure(planner,auth)
    times = tuple(at(n*1000) for n in range(180,194))
    rows = tuple(sorted((r for r in auth["rows"] if r.evaluation_time in times),key=lambda r:(r.evaluation_time,ids.index(r.raw_alpha_spec_id))))
    fid = contexts[0]["bindings"][0].feature.feature_id
    outcome = contexts[0]["model"].model_spec.outcome
    targets = tuple(target(r,[e.fact for e in auth["events"]],outcome) for r in sorted(auth["factors"],key=lambda r:r.evaluation_time) if r.feature_id==fid and r.evaluation_time in times)
    regs = {}
    plans = []
    for spec in specs:
        plan = CombinationResearchPlan(spec=spec,evaluation_snapshot=combination_snapshot(rows,targets),evaluation_times=times,outcome_spec=outcome,target_feature_id=fid,
            information_cutoff=at(195000),source_observation_ids=tuple(r.raw_alpha_observation_id for r in rows),outcome_observation_ids=tuple(_outcome_id(o) for o in targets),
            minimum_samples=10,m7_graph_id=contexts[0]["graph"].component_graph_id,m7_scope_id=contexts[0]["graph"].scope.scope_id)
        session = combination_session(plan,planner)
        regs[session.plan.execution_plan_id] = (plan,session,assumptions(),rows,targets,refs,m9refs)
        plans.append(plan)
    space = space_for(planner,regs,"M12_UPSTREAM_FIXED_COMBINATIONS","2026-01-03T00:00:00Z",
        {pid:CombinationSearchVariant(spec=p.spec,phase="APPLY",plan_id=p.combination_research_plan_id).choices() for pid,(p,*_) in regs.items()})
    register_combination_search(planner,space,regs,authority_root=root)
    for i,plan in enumerate(plans):
        session = next(r[1] for r in regs.values() if r[0]==plan)
        run_combination(plan,rows,targets,planner=planner,session=session,search_space_id=space.search_space_id,authority_root=root,output_root=root/("apply-"+str(i)),audit_time=f"2026-01-03T00:01:{i:02d}Z")
    seal = seal_inputs(root,kind="M10",locations=dict(governance="governance",trials="trials",inspections="inspections.jsonl"))
    return contexts,plans,seal


def quote_events(owner, moments, *, reverse=False):
    events = []
    for n,ms in enumerate(moments):
        price = (100. if owner.symbol=="BTCUSDT" else 50.)*(1+n*.0001)
        events.append(observation(ms,owner.venue,owner.symbol,price=price,ordinal=ms))
        cycle = "m12-"+str(ms)
        if owner.venue=="BINANCE":
            from backtest.discovery.validation import thaw_json
            from backtest.discovery.data import l2_persistence as persistence
            from backtest.replay.contracts import ExactL2Fact, SimulationEvent
            e = control(ms,ms*10,event="BOOTSTRAP_START",cycle=cycle)
            record = thaw_json(e.fact.record)
            record.update(symbol=owner.symbol,venue_symbol=owner.instrument_id)
            fields = ["venue", "market_type", "symbol", "venue_symbol", "cycle_id", "stream_ordinal", "event_type", "observed_time", "reason_code", "related_source_frame_id", "applied_through_source_frame_id"]
            record["control_event_id"] = persistence._hash_fields("microstructure.l2-control-event.v1", [(k,record[k]) for k in fields])
            events.append(SimulationEvent(ExactL2Fact(record,e.fact.timing_provenance)))
        for ordinal,kind in ((ms*10+1,"delta"),(ms*10+2,"snapshot")):
            events.append(exact(ms,ordinal,venue=owner.venue.lower(),symbol=owner.symbol,event=kind,seq=10,bid=f"{price-.0005:.8f}",ask=f"{price+.0005:.8f}",cycle=cycle))
    return sorted(reversed(events) if reverse else events,key=lambda e:e.available_time)


def economics_group(root,owner,*,reverse=False):
    root = Path(root)
    contexts,combination_plans,upstream = upstream_group(root/"upstream",owner,reverse=reverse)
    from backtest.alpha.combination.contracts import CombinedAlphaObservation
    context = context_variant()
    # Rebuild the same frozen M6 spread context for the requested full instrument.
    original = context.bindings
    bs = tuple(replace(reference_binding("m12-spread-"+str(i),owner,operation="DIFFERENCE" if i==2 else "IDENTITY",
        max_age_us={"left":100000,"right":100000} if i==2 else {"input":100000}),implementation=original[i].implementation,binding_id="") for i in range(3))
    sources = tuple(FactSourceSpec(1,"1",owner,"BOOK",field) for field in ("best_bid","best_ask"))
    graph = reference_graph(bs,[{"input":s.fact_source_id} for s in sources]+[{"left":bs[1].feature.feature_id,"right":bs[0].feature.feature_id}],sources)
    regime = replace(context.regimes[0],input_feature_id=bs[2].feature.feature_id,scope=owner,regime_runtime_id="")
    context = replace(context,graph=graph,bindings=bs,sources=sources,regimes=(regime,),output_feature_id=bs[2].feature.feature_id,end=at(194000),search_variant_id="")
    market = root/"market"
    market.mkdir(parents=True)
    registry = FactorRegistry(market/"registry",Path(backtest.__file__).parent)
    register_bindings(registry,bs)
    metric = LiquidityMetricSpec(instrument=owner,units="QUOTE_NOTIONAL",currency="USDT",window_us=60000000,max_age_us=1000000)
    moments = [180000,180050,181000,190000,190050,191000,191050,192000,192050,193000,194000]
    events = quote_events(owner,moments,reverse=reverse)
    liquidity = [LiquidityMetricObservation(spec=metric,window_end=at(ms),available_time=at(ms),value=1000000.,quality="HEALTHY",missing_reason="AVAILABLE") for ms in moments]
    write_json(market/"events.json",[event_record(e) for e in sorted(events,key=lambda e:(e.available_time,e.event_id))])
    write_json(market/"liquidity.json",[r.to_record() for r in liquidity])
    market_seal = seal_inputs(market,kind="SYNTHETIC_MARKET",locations=dict(events="events.json",liquidity="liquidity.json",registry="registry"))
    planner,regs,names = planner_at(root),{},{}
    for i,combination in enumerate(combination_plans):
        all_rows = [CombinedAlphaObservation.from_record(r) for r in json_record(root/("upstream/apply-"+str(i)),"outputs/combined-alpha.json")]
        spec = AlphaEconomicsSpec(source_kind="COMBINED_ALPHA",source_spec_id=combination.spec.combination_spec_id,instrument=owner,horizon_seconds=1.,
            cost=ExecutionCostSpec(fee_schedule_version="M12_SYNTHETIC_TAKER",fee_bps=.05,slippage_bps=.05,impact_model="FIXED_LINEAR_IMPACT_PROXY",impact_bps_at_unit=.01,impact_unit_notional=1000.),
            latency=LatencyStressSpec(delays_us=(0,)),capacity=CapacitySpec(liquidity=metric,test_notionals=(1000.,),participation_rate=.01),
            feasibility=ExecutionFeasibilitySpec(minimum_gross_bps=0.,minimum_net_bps=0.,maximum_spread_bps=5.,maximum_delay_us=0,alpha_max_age_us=100000,book_max_age_us=100000),
            risk=AlphaRiskPolicySpec(),regime_context=context)
        for name,times,cutoff in (("risk",(at(180000),),at(181000)),("evaluation",tuple(at(n) for n in (190000,191000,192000)),at(193000))):
            rows = tuple(r for r in all_rows if r.evaluation_time in times)
            plan = EconomicsResearchPlan(spec=spec,evaluation_snapshot=economics_snapshot(rows,events,liquidity),upstream_authority_id=upstream["authority_id"],
                combination_bundle_id=json_record(root/("upstream/apply-"+str(i)),"manifest.json")["combination_bundle_id"],market_authority_id=market_seal["authority_id"],
                source_observation_ids=tuple(r.combined_alpha_observation_id for r in rows),evaluation_times=times,delay_us=0,test_notional=1000.,information_cutoff=cutoff,
                target_feature_id=combination.target_feature_id,m7_graph_id=combination.m7_graph_id,m7_scope_id=combination.m7_scope_id)
            refs = dict(upstream="upstream/economics-authority.json",market="market/economics-authority.json",combination_bundle="apply-"+str(i))
            session = economics_session(plan,planner)
            regs[session.plan.execution_plan_id] = (plan,session,assumptions(),refs)
            names[plan.economics_research_plan_id] = name+"-"+str(i)
            inherit_exposure(planner,authenticate_economics(plan,root=root,references=refs))
    space = space_for(planner,regs,"M12_UPSTREAM_ECONOMICS","2026-01-04T00:00:00Z",{pid:p.choices() for pid,(p,*_) in regs.items()})
    register_economics_search(planner,space,regs,authority_root=root)
    for attempt,(p,session,_,refs) in enumerate(regs.values()):
        run_m11(p,planner=planner,session=session,search_space_id=space.search_space_id,authority_root=root,output_root=root/names[p.economics_research_plan_id],audit_time=f"2026-01-04T00:01:{attempt:02d}Z")
    seal = seal_authority(root,kind="M11",locations=dict(governance="governance",trials="trials",inspections="inspections.jsonl"))
    channels = []
    for i,combination in enumerate(combination_plans):
        risk = next(r for r in json_record(root/("risk-"+str(i)),"risk/risk-assessment.json") if r["payload"]["scope"]=="ALL")
        p = next(p for p,*_ in regs.values() if names[p.economics_research_plan_id]=="evaluation-"+str(i))
        channels.append(PortfolioAlphaChannel(source_spec_id=combination.spec.combination_spec_id,economics_spec_id=p.spec.alpha_economics_spec_id,
            m11_bundle_id=json_record(root/("evaluation-"+str(i)),"manifest.json")["m11_bundle_id"],risk_bundle_id=json_record(root/("risk-"+str(i)),"manifest.json")["m11_bundle_id"],
            risk_assessment_id=risk["observation_id"],authority_id=seal["authority_id"],combination_spec_id=combination.spec.combination_spec_id,
            candidate_v2_ids=tuple(c.candidate_v2_id for c in combination.spec.channels),alpha_expression_ids=tuple(c.alpha_expression_id for c in combination.spec.channels),
            m9_decision_ids=tuple(d for c in combination.spec.channels for d in c.m9_decision_ids),instrument=owner,economic_asset="BTC" if owner.symbol=="BTCUSDT" else "ETH",horizon_seconds=1.))
    return channels,contexts[0],events


def session_for(plan,planner):
    snap = plan.evaluation_snapshot
    split = dict(portfolio_plan_id=plan.portfolio_research_plan_id)
    study = StudyManifest(1,hypothesis().hypothesis_id,plan.target_feature_id,snap.dataset_snapshot_id,"M12_SYNTHETIC_PORTFOLIO",
        EvaluationUniverse(snap.symbols,snap.venues,snap.start_time,snap.end_time),split,(),("1s",),{"method":"DESCRIPTIVE_ONLY"},"EXPLICIT_NULL",AUDIT)
    execution = StudyExecutionPlan(1,study.study_id,study.hypothesis_id,study.feature_id,snap.dataset_snapshot_id,assumptions().assumption_manifest_id,
        "AVAILABLE_TIME",[{"kind":"M12_SYNTHETIC_LEDGER_MTM","information_cutoff":plan.spec.end_time}],split,split,{},{},{},
        {m.channel.portfolio_channel_id:m.eligibility.to_record() for m in plan.spec.mappings},{},"M12_PORTFOLIO_V1",731)
    return GovernedStudySession(execution,study,planner.trials,planner.contamination,CODE,ENV)


@research_operation
def prepare(root,*,reverse=False):
    root = Path(root)
    root.mkdir(parents=True,exist_ok=False)
    groups = []
    for name,owner in (("btc",instrument("BINANCE")),("okx",instrument("OKX")),("eth",instrument("BINANCE","ETHUSDT"))):
        group = economics_group(root/name,owner,reverse=reverse)
        groups.append((name,group))
    selected = [(groups[0][0],groups[0][1][0][i],i) for i in (0,1)] + [(name,g[0][0],0) for name,g in groups[1:]]
    channels = tuple(c for _,c,_ in selected)
    references = dict(channels={c.portfolio_channel_id:dict(authority=name+"/portfolio-authority.json",economics="evaluation-"+str(i),risk="risk-"+str(i)) for name,c,i in selected},market="market/portfolio-authority.json")
    authorities = {c.portfolio_channel_id:read_channel(c,root,references["channels"][c.portfolio_channel_id])[0] for c in channels}
    market = root/"market"
    market.mkdir()
    events = sorted([e for _,g in groups for e in g[2] if e.available_time>=at(190000)],key=lambda e:(e.available_time,e.event_id))
    write_json(market/"events.json",[event_record(e) for e in events])
    seal = seal_authority(market,kind="SYNTHETIC_MARKET",locations=dict(events="events.json"))
    universe = PortfolioUniverseSpec(channels=channels)
    eligibility = PortfolioEligibilityPolicy(max_age_us=500000,risk_max_age_us=20000000)
    mappings = tuple(ExposureMappingSpec(channel=c,eligibility=eligibility,family="SIGN_ONLY_FIXED_NOTIONAL",scale=scale,maximum_notional=20000.) for c,scale in zip(channels,(5000.,3000.,4000.,4000.)))
    budgets = PortfolioRiskBudgetSpec(channel_budgets={c.portfolio_channel_id:20000. for c in channels},clusters={"btc-related":dict(channels=[c.portfolio_channel_id for c in channels[:2]],cap=6000.,m9_decision_ids=channels[0].m9_decision_ids)})
    base = PortfolioConstructionSpec(universe=universe,mappings=mappings,budgets=budgets,
        constraints=PortfolioConstraintSpec(max_gross=15000.,max_net=15000.,max_instrument=12000.,max_venue=15000.,max_channel=20000.),
        rebalance=RebalancePolicySpec(times=tuple(at(n) for n in (190000,191000,192000)),minimum_interval_us=1000000,maximum_turnover=10000.),research_capital=100000.,end_time=at(193000))
    cases = [("balanced",base),
        ("capacity-collision",replace(base,mappings=tuple(replace(m,scale=20000. if m.channel==channels[0] else m.scale,exposure_mapping_id="") for m in mappings),
            budgets=replace(budgets,clusters={},portfolio_risk_budget_id=""),rebalance=replace(base.rebalance,maximum_turnover=100000.,rebalance_policy_id=""),portfolio_construction_id="")),
        ("gross-cap",replace(base,constraints=replace(base.constraints,max_gross=6000.,portfolio_constraint_id=""),portfolio_construction_id="")),
        ("turnover",replace(base,rebalance=replace(base.rebalance,maximum_turnover=1000.,rebalance_policy_id=""),portfolio_construction_id="")),
        ("stale",replace(base,mappings=tuple(replace(m,eligibility=replace(eligibility,max_age_us=10000,portfolio_eligibility_id=""),exposure_mapping_id="") for m in mappings),
            rebalance=replace(base.rebalance,times=tuple(at(n) for n in (190100,191100,192100)),rebalance_policy_id=""),portfolio_construction_id=""))]
    planner,regs,names = planner_at(root),{},{}
    source = groups[0][1][1]
    for name,spec in cases:
        plan = PortfolioResearchPlan(spec=spec,evaluation_snapshot=portfolio_snapshot(spec.universe.channels,authorities,events),market_authority_id=seal["authority_id"],
            target_feature_id=source["bindings"][0].feature.feature_id,m7_graph_id=source["graph"].component_graph_id,m7_scope_id=source["graph"].scope.scope_id)
        session = session_for(plan,planner)
        regs[session.plan.execution_plan_id] = (plan,session,assumptions(),references)
        names[plan.portfolio_research_plan_id] = name
        inherit_exposure(planner,authenticate(plan,root=root,references=references))
    space = space_for(planner,regs,"M12_EXPLICIT_PORTFOLIOS",AUDIT,{pid:p.choices() for pid,(p,*_) in regs.items()})
    register_portfolio_search(planner,space,regs,authority_root=root)
    return dict(root=root,planner=planner,space=space,registrations=regs,names=names,source=source)


@research_operation
def execute(context):
    root,planner,space = (context[k] for k in ("root","planner","space"))
    results = []
    for i,(p,session,_,refs) in enumerate(sorted(context["registrations"].values(),key=lambda r:r[0].portfolio_research_plan_id)):
        name = context["names"][p.portfolio_research_plan_id]
        manifest = run_m12(p,planner=planner,session=session,search_space_id=space.search_space_id,authority_root=root,output_root=root/name,audit_time=f"2026-01-05T00:01:{i:02d}Z")
        verify_m12_bundle(root/name,planner=planner,authority_root=root)
        results.append(dict(name=name,bundle_id=manifest["m12_bundle_id"],**json_record(root/name,"evidence/m12-evidence.json")))
    audit = portfolio_search_audit(planner,space.search_space_id)
    write_json(root/"search-audit.json",audit)
    summary = dict(labels=LABELS,results=results,attempts=len(audit["attempts"]),live_orders=0,round_trip_cost_completeness="INCOMPLETE")
    write_json(root/"summary.json",summary)
    m7_bridge(context)
    return summary


def m7_bridge(context):
    root,source = context["root"],context["source"]
    manifest = write_m12_evidence(root,"m7-evidence.json",bundle_root=root/"balanced",planner=context["planner"],authority_root=root,graph=source["graph"])
    digest = hashlib.sha256((root/"m7-evidence.json").read_bytes()).hexdigest()
    reqs = tuple(EvidenceRequirement(1,"M12_V1",manifest["component_id"],c,c,source["graph"].scope.scope_id) for c in sorted(CLAIMS))
    links = tuple(EvidenceLink(1,"M12_V1",r,manifest["artifact_id"],digest,"SUPPORTED") for r in reqs)
    evidence = EvidenceGraphSpec(1,"M12_V1",tuple(source["evidence"].requirements)+reqs,tuple(source["evidence"].links)+links,AUDIT)
    index = EvidenceArtifactIndex(entries={**source["index"].entries,manifest["artifact_id"]:dict(root="portfolio",manifest="m7-evidence.json",sha256=digest,family="M12_PORTFOLIO")})
    run = EvidenceResolver(index,{"evidence":source["root"],"portfolio":root}).resolve(source["graph"],source["policy"],evidence,source["selection"],search_artifact_id=source["search_artifact_id"])
    resolved = [r["payload"] for r in run.resolved.payload["links"] if r["payload"]["artifact_id"]==manifest["artifact_id"]]
    assert len(resolved)==len(CLAIMS) and all(r["authentication_status"]=="VERIFIED" for r in resolved),resolved
    write_promotion_bundle(run,root/"m7-portfolio")


@research_operation
def campaign(root,*,reverse=False): return execute(prepare(root,reverse=reverse))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--reverse",action="store_true")
    args=parser.parse_args()
    print(json.dumps(campaign(args.output,reverse=args.reverse),indent=2))
