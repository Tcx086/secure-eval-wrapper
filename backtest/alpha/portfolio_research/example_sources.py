"""M12 multi-instrument fixtures composed through frozen M8/M9/M10 gateways.

The explicit per-instrument setup follows the M10 fixture, which fixes its
output instrument to Binance BTC. Production upstream interfaces stay frozen.
"""
import math
from dataclasses import replace
from pathlib import Path

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.contracts import ModelSpec
from backtest.alpha.evidence import (ComponentGraph,EvidenceScope,PromotionPolicySpec,SelectionPolicySpec,
    EvidenceResolver,record_selection,write_promotion_bundle)
from backtest.alpha.evidence.example import component_evidence,seal,audit_at
from backtest.alpha.evidence.search import compiled_identity
from backtest.alpha.evidence.storage import write_json
from backtest.alpha.search import CompiledVariant,ResearchRuntime
from backtest.alpha.search.example import AUDIT,CODE,ENV,assumptions,hypothesis,register_bindings,search_registration,variant
from backtest.alpha.search.governance import SearchPlanner,SearchExecutor,source_snapshot
from backtest.alpha.search.runtime import ResearchObserver
from backtest.alpha.expression.example import model_session
from backtest.alpha.expression.contracts import ModelInputPolicy,RawAlphaSpec
from backtest.alpha.expression.model_runtime import bind_model
from backtest.alpha.expression.training import ModelFitPlan,_outcome_id,fit_model,model_training_snapshot
from backtest.alpha.expression.signal_graph import SignalNodeSpec,SignalGraphSpec
from backtest.alpha.expression.runtime import create_alpha_expression,AlphaExpressionRuntime
from backtest.alpha.expression.artifacts import write_expression_bundle
from backtest.discovery.models import EvaluationUniverse
from backtest.discovery.research.features import FeaturePoint,FeatureImplementation
from backtest.discovery.research.outcomes import OutcomeSpec,evaluate_outcome
from backtest.discovery.trial_ledger import TrialLedger,ContaminationLedger
from backtest.factors.example import reference_graph,reference_binding
from backtest.factors.contracts import FactSourceSpec
from backtest.factors.registry import FactorRegistry
from backtest.replay.event_runner import EventBacktestEngine,ReplayConfig
from backtest.replay.example import at,observation,instrument
from backtest.replay.sources import EventReplaySource
from backtest.alpha.combination.sources import write_source_authority


def planner_at(root):
    return SearchPlanner(Path(root)/"governance",trial_ledger=TrialLedger(Path(root)/"trials"),
        contamination_ledger=ContaminationLedger(Path(root)/"inspections.jsonl"))


def events(start,end,*,reverse=False):
    rows=[]
    price=100.
    for n in range(end+1):
        price*=1.+.001*(math.sin(n*.25)+.8*math.cos(n*.5))
        if n<start: continue
        for venue,symbol,value in (("BINANCE","BTCUSDT",price),("OKX","BTCUSDT",100+10*math.sin((n+1)*.25)),
            ("BINANCE","ETHUSDT",50+10*math.cos((n+1)*.5))):
            if venue=="OKX" and n==200: continue
            row=observation(n*1000,venue,symbol,price=value,ordinal=n)
            if venue=="OKX" and n==201: row=replace(row,quality="DEGRADED",quality_reasons=("SYNTHETIC_DEGRADED",))
            rows.append(row)
    return sorted(reversed(rows),key=lambda row:row.available_time) if reverse else rows


def target(row,facts,spec):
    point=FeaturePoint(row.feature_id,row.instrument.symbol,row.instrument.venue,row.instrument.instrument_id,
        row.evaluation_time,row.available_time,row.value,row.source_factual_ids,row.source_time_start,row.source_time_end)
    return evaluate_outcome(point,facts,spec)


@research_operation
def source_expression(root,name,owner,*,direction=1,reverse=False):
    root=Path(root)
    root.mkdir(parents=True,exist_ok=False)
    registry=FactorRegistry(root/"registry",Path(backtest.__file__).parent)
    planner=planner_at(root)
    owners=(owner, instrument("OKX") if owner.venue == "BINANCE" else instrument("BINANCE"))
    bs=tuple(replace(reference_binding("m12-"+name+"-"+str(i),owner),
        implementation=FeatureImplementation("synthetic-reference","1","factors/reference.py"),binding_id="") for i,owner in enumerate(owners))
    sources=tuple(FactSourceSpec(1,"1",owner,"TRADE","price") for owner in owners)
    graph=reference_graph(bs,[{"input":s.fact_source_id} for s in sources],sources)
    broad=variant()
    selected=replace(broad,graph=graph,bindings=bs,sources=sources,transforms={},regimes=(),artifacts=(),output_feature_id=bs[0].feature.feature_id,
        anchor=at(50000),end=at(220000),max_history=256,max_observations=4096,
        sample_policy=replace(broad.sample_policy,boundary=at(50000),horizon_seconds=1.,sample_policy_id=""),search_variant_id="")
    register_bindings(registry,bs)
    _,gids=compiled_identity(selected)
    policy=ModelInputPolicy(ordered_feature_ids=tuple(b.feature.feature_id for b in bs),
        inputs={b.feature.feature_id:dict(binding_id=b.binding_id,implementation_id=b.implementation.implementation_id,
            factor_graph_id=gids[b.feature.feature_id],instrument=b.output_instrument.to_record(),max_age_us=100000) for b in bs},output_instrument=owners[0])
    train_variant=replace(selected,anchor=at(0),end=at(40000),search_variant_id="")
    training_events=training_market(owners,direction,reverse=reverse)
    train_source=EventReplaySource.synthetic(training_events)
    training=ResearchRuntime(CompiledVariant(train_variant,registry),replay_input_id=train_source.source_id)
    EventBacktestEngine(ReplayConfig(at(0),at(40000))).run(sources=[train_source],strategies=[ResearchObserver(training)])
    rows=tuple(sorted((r for r in training.observations if r.evaluation_time<=at(39000)),key=lambda r:(r.evaluation_time,policy.ordered_feature_ids.index(r.feature_id))))
    outcome=OutcomeSpec("FORWARD_SIMPLE_RETURN","TRADE_PRICE","AVAILABLE_TIME",1.,"FIRST_AT_OR_AFTER",.01)
    outcomes=tuple(target(r,[e.fact for e in training_events],outcome) for r in rows if r.feature_id==bs[0].feature.feature_id)
    model_spec=ModelSpec(1,"M12_SYNTHETIC_SOURCE",graph.feature_set.feature_set_id,outcome,"RIDGE_LINEAR",
        {"method":"M8_CENTERED_RIDGE_V1","embargo_seconds":.01,"input_policy_id":policy.model_input_policy_id},{"ridge_lambda":1.1 if name.endswith("c") else 1.},731)
    fit_plan=ModelFitPlan(model_spec=model_spec,feature_set=graph.feature_set,input_policy=policy,training_snapshot=model_training_snapshot(rows,outcomes),
        factor_observation_ids=tuple(r.factor_observation_id for r in rows),outcome_observation_ids=tuple(_outcome_id(o) for o in outcomes),
        training_start=at(0),training_end=at(39000),information_cutoff=at(41000),evaluation_start=at(50000))
    model=fit_model(fit_plan,rows,outcomes,planner=planner,session=model_session(fit_plan,planner),output_root=root/"model-fit",audit_time=AUDIT)
    payload=(root/"model-fit/model/model-bytes.json").read_bytes()
    (root/"model.json").write_bytes(payload)
    factual=events(50,220,reverse=reverse)
    source=EventReplaySource.synthetic(factual)
    space,registration=search_registration([selected],source,created=audit_at(1))
    planner.register(space,**registration)
    snap,_,_=source_snapshot(source)
    scope=EvidenceScope(snapshot=snap,universe=EvaluationUniverse(snap.symbols,snap.venues,selected.anchor,selected.end),
        split=selected.sample_policy.to_record(),outcome=outcome.to_record(),quality_policy_id=selected.data_policy.data_policy_id,
        sample_policy_id=selected.sample_policy.sample_policy_id,regime_ids=(),execution_profile="SYNTHETIC_RESEARCH_ONLY",contamination_class="PREVIOUSLY_SEEN")
    composition=ComponentGraph(hypothesis=hypothesis(),search_space=space,variant=selected,feature_set=graph.feature_set,model_artifact=model,scope=scope)
    selection_path=root/"selections.jsonl"
    selection=record_selection(planner,composition,SelectionPolicySpec(method="PREDECLARED_VARIANT_ID",component_graph_ids=(composition.component_graph_id,)),selected_at=audit_at(2),path=selection_path)
    result=SearchExecutor(planner,registry,code_identity=CODE,environment_identity=ENV).execute(space.search_space_id,next(iter(registration["plans"])),source=source,audit_time=audit_at(3))
    assert result["status"]=="COMPLETED",result
    context=dict(root=root,planner=planner,graph=composition,selection=selection,selection_path=selection_path,
        policy=PromotionPolicySpec(allowed_contamination=("PREVIOUSLY_SEEN",)),source=source)
    seal(context,[component_evidence(context,r["component_id"],context["policy"].role_requirements[r["role"]],"component-"+str(n))
        for n,r in enumerate(composition.components()) if r["role"] in {"PRIMITIVE","MODEL"}])
    run=EvidenceResolver(context["index"],{"evidence":root}).resolve(composition,context["policy"],context["evidence"],selection,search_artifact_id=context["search_artifact_id"])
    assert run.decision.payload["stage"]=="MODEL_RESEARCH_ELIGIBLE",run.decision
    write_promotion_bundle(run,root/"promotion")
    binding=bind_model(model,policy)
    raw=RawAlphaSpec(model_spec_id=model_spec.model_spec_id,model_runtime_id=binding.model_runtime_id,instrument=owners[0],horizon_seconds=1.)
    signal=SignalGraphSpec(raw_alpha_specs=(raw,),nodes=(SignalNodeSpec(name="gross",operation="IDENTITY",inputs=(raw.raw_alpha_spec_id,),representation="EXPECTED_RETURN",units="DECIMAL_RETURN"),),output_names=("gross",))
    authority=dict(promotion_root=root/"promotion",artifact_roots={"evidence":root},model_fit_root=root/"model-fit",planner=planner)
    expression=create_alpha_expression(**authority,binding=binding,signal_graph=signal)
    runtime=AlphaExpressionRuntime(expression,**authority,registry=registry)
    runtime.run(source)
    manifest=write_expression_bundle(runtime,root/"expression")
    write_json(root/"events.json",[dict(fact=e.fact.to_record(),quality=e.quality,quality_reasons=e.quality_reasons) for e in sorted(factual,key=lambda e:(e.available_time,e.event_id))])
    sealed=write_source_authority(root,dict(expression="expression",promotion="promotion",evidence_roots={"evidence":"."},model_fit="model-fit",
        governance="governance",trials="trials",inspections="inspections.jsonl",registry="registry",events="events.json"),kind="M8_EXPRESSION")
    context.update(runtime=runtime,manifest=manifest,sealed=sealed,raw=raw,bindings=bs,gids=gids,model=model,model_bytes=payload,binding=binding)
    return context


def training_market(owners,direction,*,reverse=False):
    rows=[]
    price=100.
    for n in range(41):
        if n: price *= 1+direction*(.002+.001*math.sin(n*.25))
        for owner,value in ((owners[0],price),(owners[1],100+10*math.sin((n+1)*.25))):
            rows.append(observation(n*1000,owner.venue,owner.symbol,price=value,ordinal=n))
    return sorted(reversed(rows) if reverse else rows,key=lambda r:r.available_time)
