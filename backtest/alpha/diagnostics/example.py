"""Bounded synthetic M9 campaign. No market research, model search or portfolio work.

python -m backtest.alpha.diagnostics.example --output <new-directory>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from dataclasses import asdict
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.contracts import FeatureSetSpec,ModelSpec,ModelArtifact
from backtest.alpha.expression.contracts import ModelInputPolicy,RawAlphaSpec
from backtest.alpha.expression.model_runtime import bind_model,FrozenModelRuntime
from backtest.alpha.expression.raw_alpha import interpret_prediction
from backtest.alpha.expression.signal_graph import SignalNodeSpec,SignalGraphSpec,SignalRuntime
from backtest.alpha.search.contracts import RegimeRuntimeSpec,RegimeObservation
from backtest.alpha.search.example import CODE,ENV,assumptions,hypothesis
from backtest.alpha.search.governance import SearchPlanner
from backtest.discovery.identity import canonical_json_bytes,semantic_id
from backtest.discovery.models import DatasetSnapshot,DatasetSourceFile,StudyManifest,EvaluationUniverse
from backtest.discovery.research.execution_plan import StudyExecutionPlan,CampaignManifest
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.information_coefficient import CorrelationConfidencePolicy,FixedWindowPolicy,RegimeSpec
from backtest.discovery.research.outcomes import OutcomeSpec,OutcomePoint,OutcomeType
from backtest.discovery.research.candidate_redundancy import ResidualizationPolicy
from backtest.discovery.trial_ledger import TrialLedger,ContaminationLedger
from backtest.factors.contracts import FactorObservation
from backtest.factors.example import reference_binding
from backtest.replay.example import at,instrument
from .contracts import (LABELS,PanelAlignmentPolicy,DiagnosticPanelSpec,BaselineSetSpec,DependenceDiagnosticSpec,
    IncrementalInformationSpec,DistinctnessPolicySpec,M9ResearchPlan)
from .panels import panel_data,panel_snapshot
from .artifacts import register_m9_campaign,run_m9,verify_m9_bundle

AUDIT="2026-01-02T00:00:00Z"
DIMENSIONS=("panel_family","components","baseline","horizon","units","alignment","quality","missingness","split","regimes","windows","confidence","tails","classification_policy")
CASES=("duplicate","shared_driver","joint_span","unique_incremental","false_diversifier","train_only")


def _values(case,index):
    x,u,v,z=(math.sin(index*2*math.pi/17),math.cos(index*2*math.pi/7),math.sin(index*2*math.pi/11),math.cos(index*2*math.pi/5))
    if case=="duplicate": return {"nuisance":x,"reference":u,"candidate":u+.0001*v},u+.2*x
    if case=="shared_driver": return {"nuisance":x,"reference":10*x+u,"candidate":10*x+v},u+v+.2*x
    if case=="joint_span": return {"nuisance":x,"second":v,"reference":z,"candidate":x+v},.4*x-.7*v+.1*z
    if case=="unique_incremental": return {"nuisance":x,"reference":x+u,"candidate":x+v},u+v+.3*x
    if case=="false_diversifier": return {"nuisance":x,"reference":u,"candidate":u if index%32>=16 else -u},x+u
    if case=="train_only": return {"nuisance":x,"reference":u,"candidate":v},(v if index<72 else -v)+.2*x
    raise ValueError("unknown synthetic case")


def _model(binding,gid):
    """Analytically assigned fixture bytes, explicitly no model FIT or fit claim."""
    feature_set=FeatureSetSpec(1,"M9 fixed analytical fixture","1",(binding.feature,),(binding.implementation,))
    outcome=OutcomeSpec("FORWARD_SIMPLE_RETURN","TRADE_PRICE","AVAILABLE_TIME",1.,"FIRST_AT_OR_AFTER",.01)
    policy=ModelInputPolicy(ordered_feature_ids=(binding.feature.feature_id,),inputs={binding.feature.feature_id:dict(
        binding_id=binding.binding_id,implementation_id=binding.implementation.implementation_id,factor_graph_id=gid,
        instrument=binding.output_instrument.to_record(),max_age_us=1000000)},output_instrument=binding.output_instrument)
    model=ModelSpec(1,"M9_ANALYTICAL_FIXTURE_NO_FIT",feature_set.feature_set_id,outcome,"RIDGE_LINEAR",
        {"method":"SYNTHETIC_ASSIGNED_COEFFICIENTS_NOT_TRAINING","embargo_seconds":0.},{"ridge_lambda":1.},0)
    payload=canonical_json_bytes(dict(format="M8_LINEAR_JSON_V1",labels=LABELS,model_spec_id=model.model_spec_id,
        feature_set_id=feature_set.feature_set_id,ordered_feature_ids=policy.ordered_feature_ids,weights=[1.],intercept=0.,
        prediction_semantics="EXPECTED_SIMPLE_RETURN",units="DECIMAL_RETURN",horizon_seconds=1.))
    source=canonical_json_bytes({"fixture":"assigned coefficient 1; no empirical training", "feature_id":binding.feature.feature_id})
    snapshot=DatasetSnapshot(1,"M9 analytical model fixture","SYNTHETIC",[binding.output_instrument.symbol],[binding.output_instrument.venue],
        "SYNTHETIC",at(0),at(1000),[DatasetSourceFile("assigned.json",len(source),hashlib.sha256(source).hexdigest())],"SYNTHETIC_ASSIGNED_NO_FIT",1,None,at(0))
    artifact=ModelArtifact(1,"SYNTHETIC_ASSIGNED_NO_FIT",model,snapshot,at(0),at(1000),at(2000),CODE,ENV,
        "M8_LINEAR_JSON_V1",hashlib.sha256(payload).hexdigest(),len(payload),at(2000))
    runtime_binding=bind_model(artifact,policy)
    runtime=FrozenModelRuntime(artifact,feature_set,runtime_binding,payload)
    authority=dict(artifact=artifact.to_record(),feature_set=feature_set.to_record(),runtime=runtime_binding.to_record(),model_bytes=payload.decode())
    return runtime,authority


@research_operation
def fixture(case="duplicate",family="FACTOR",*,reverse=False):
    names=tuple(_values(case,0)[0])
    bindings={name:reference_binding("m9-"+case+"-"+name,instrument("OKX" if name=="reference" else "BINANCE","ETHUSDT" if name=="candidate" else "BTCUSDT")) for name in names}
    gids={name:semantic_id("factor-graph",{"fixture":case,"feature":b.feature.feature_id}) for name,b in bindings.items()}
    authorities={"factors":{b.feature.feature_id:dict(binding=b.to_record(),factor_graph_id=gids[name]) for name,b in bindings.items()},"models":{},"raw_alpha":{},"signal_graphs":{}}
    factor_rows={name:[] for name in names}
    outcomes=[]
    for index in range(144):
        values,target=_values(case,index)
        t=at((index+10)*1000)
        for name,b in bindings.items():
            missing=(index in {12,90} and name=="candidate")
            factor_rows[name].append(FactorObservation(1,"M9_SYNTHETIC_TYPED_FIXTURE",b.feature.feature_id,b.implementation.implementation_id,b.binding_id,gids[name],
                t,t,b.output_instrument,None if missing else values[name],(semantic_id("synthetic-fact",{"case":case,"name":name,"time":t}),),(),(),{},t,t,t,
                "DEGRADED" if index==91 and name=="reference" else "HEALTHY",(),"MISSING_SOURCE" if missing else "AVAILABLE"))
        outcomes.append(OutcomePoint(bindings["nuisance"].feature.feature_id,t,t,OutcomeType.FORWARD_SIMPLE_RETURN,t,at((index+11)*1000),at((index+11)*1000),
            target,(semantic_id("synthetic-fact",{"case":case,"target":index}),semantic_id("synthetic-fact",{"case":case,"target":index+1}))))
    series=factor_rows
    predictions,raws,signals={},{},{}
    headers={}
    for name,b in bindings.items():
        if family=="FACTOR":
            cid=b.feature.feature_id
            source=dict(implementation_id=b.implementation.implementation_id,binding_id=b.binding_id,factor_graph_id=gids[name])
            representation,units="FACTOR_VALUE","SYNTHETIC_SCALAR"
        else:
            model,auth=_model(b,gids[name])
            authorities["models"][model.artifact.model_artifact_id]=auth
            predictions[name]=[model.predict([r],evaluation_time=r.evaluation_time) for r in factor_rows[name]]
            cid=model.artifact.model_artifact_id
            source=dict(model_spec_id=model.artifact.model_spec.model_spec_id,model_runtime_id=model.binding.model_runtime_id,prediction_semantics="EXPECTED_SIMPLE_RETURN")
            representation,units="EXPECTED_RETURN","DECIMAL_RETURN"
            if family in {"RAW_ALPHA","SIGNAL"}:
                alpha=RawAlphaSpec(model_spec_id=model.artifact.model_spec.model_spec_id,model_runtime_id=model.binding.model_runtime_id,instrument=b.output_instrument,horizon_seconds=1.)
                authorities["raw_alpha"][alpha.raw_alpha_spec_id]=alpha.to_record()
                raws[name]=[interpret_prediction(alpha,p) for p in predictions[name]]
                cid=alpha.raw_alpha_spec_id
                source=dict(model_runtime_id=model.binding.model_runtime_id,economic_target=alpha.economic_target,direction_convention=alpha.direction_convention,cost_semantics="GROSS")
                if family=="SIGNAL":
                    node=SignalNodeSpec(name="direction",operation="SIGN",inputs=(alpha.raw_alpha_spec_id,),representation="DIRECTION",units="DIRECTION",parameters={})
                    graph=SignalGraphSpec(raw_alpha_specs=(alpha,),nodes=(node,),output_names=("direction",))
                    authorities["signal_graphs"][graph.signal_graph_id]=dict(graph=graph.to_record(),evaluation_times=[r.evaluation_time for r in raws[name]])
                    runtime=SignalRuntime(graph)
                    for row in raws[name]: runtime.evaluate(evaluation_time=row.evaluation_time,raw_alphas=(row,))
                    signals[name]=list(runtime.observations)
                    cid=node.signal_node_id
                    source=dict(signal_graph_id=graph.signal_graph_id)
                    representation=units="DIRECTION"
        headers[name]=(cid,dict(instrument=b.output_instrument.to_record(),horizon_seconds=1.,representation=representation,units=units,source=source))
    series={"FACTOR":factor_rows,"PREDICTION":predictions,"RAW_ALPHA":raws,"SIGNAL":signals}[family]
    context_binding=reference_binding("m9-"+case+"-registered-stress-context",bindings["nuisance"].output_instrument)
    context_gid=semantic_id("factor-graph",{"fixture":case,"context":context_binding.feature.feature_id})
    authorities["factors"][context_binding.feature.feature_id]=dict(binding=context_binding.to_record(),factor_graph_id=context_gid)
    regime=RegimeRuntimeSpec(regime=asdict(RegimeSpec("m9-fixed-stress",("NORMAL","STRESS"))),family="EVENT_CONTEXT",causality_class="CAUSAL_ONLINE",
        input_feature_id=context_binding.feature.feature_id,scope=bindings["nuisance"].output_instrument,low_threshold=0.,high_threshold=1.,
        minimum_duration_us=0,delay_us=0,max_age_us=1000000,quality_policy="HEALTHY_ONLY")
    regime_rows=[]
    context_rows=[]
    for index,row in enumerate(factor_rows["nuisance"]):
        context=FactorObservation(1,"M9_FIXED_EVENT_CONTEXT",context_binding.feature.feature_id,context_binding.implementation.implementation_id,context_binding.binding_id,
            context_gid,row.evaluation_time,row.available_time,row.instrument,float(index%32>=16),
            (semantic_id("synthetic-fact",{"case":case,"context":index}),),(),(),{},row.evaluation_time,row.evaluation_time,row.evaluation_time,"HEALTHY",(),"AVAILABLE")
        context_rows.append(context)
        regime_rows.append(RegimeObservation(regime_spec_id=regime.regime["regime_spec_id"],regime_runtime_id=regime.regime_runtime_id,causality_class="CAUSAL_ONLINE",
            evaluation_time=row.evaluation_time,available_time=row.available_time,scope=row.instrument,label="STRESS" if index%32>=16 else "NORMAL",score=float(index%32>=16),
            source_factor_observation_ids=(context.factor_observation_id,),source_age_time=context.source_age_time,previous_regime_observation_id=None,quality="HEALTHY",missing_reason="AVAILABLE"))
    flatten=lambda rows:[v for values in rows.values() for v in values]
    observations=flatten(series)
    if reverse: observations.reverse()
    ancestry={"FACTOR":[*flatten(factor_rows),*context_rows]}
    if family in {"RAW_ALPHA","SIGNAL"}: ancestry["PREDICTION"]=flatten(predictions)
    if family=="SIGNAL": ancestry["RAW_ALPHA"]=flatten(raws)
    data=panel_data(family,observations,start=at(10000),end=at(153000),outcomes=outcomes,regimes=regime_rows,ancestry=ancestry,authorities=authorities)
    snapshot=panel_snapshot(data)
    components=dict(headers.values())
    if reverse: components=dict(reversed(list(components.items())))
    alignment=PanelAlignmentPolicy(method="EXACT_EVALUATION_TIME",target_times=tuple(at((n+10)*1000) for n in range(144)),max_age_us={cid:1000000 for cid in components})
    panel=DiagnosticPanelSpec(family=family,components=components,snapshot=snapshot,alignment=alignment,regime=regime)
    baseline=BaselineSetSpec(component_ids=tuple(headers[n][0] for n in names if n!="candidate"),family=family)
    split=ResidualizationPolicy(tuple(headers[n][0] for n in names if n not in {"candidate","reference"}),at(73000),at(90000),minimum_train_samples=20,minimum_evaluation_samples=10)
    inc=IncrementalInformationSpec(candidate_id=headers["candidate"][0],reference_id=headers["reference"][0],residualization_policy={**split.semantic_payload(),"policy_id":split.policy_id},
        outcome_spec=OutcomeSpec("FORWARD_SIMPLE_RETURN","TRADE_PRICE","AVAILABLE_TIME",1.,"FIRST_AT_OR_AFTER",.01),target_feature_id=bindings["nuisance"].feature.feature_id,
        target_instrument=bindings["nuisance"].output_instrument.to_record(),information_cutoff=at(155000),embargo_seconds=1.)
    dep=DependenceDiagnosticSpec(minimum_samples=10,confidence_policy=CorrelationConfidencePolicy(iterations=24,random_seed=41,block_length=4).to_record(),
        block_policy=FixedWindowPolicy(32.,10,0.,at(90000)).to_record(),rolling_policy=FixedWindowPolicy(32.,10,16.,at(90000)).to_record(),
        tail_thresholds={cid:{"lower":-.7,"upper":.7} for cid in components})
    policy=DistinctnessPolicySpec(baseline_set_id=baseline.baseline_set_id,panel_spec_id=panel.panel_spec_id,minimum_samples=10,minimum_effective_samples=10,
        minimum_incremental_mse=.05,negligible_incremental_mse=1e-6,redundant_correlation=.95,redundant_residual_correlation=.9,explained_fraction=.999,
        maximum_tail_cooccurrence=.8)
    plan=M9ResearchPlan(panel=panel,baseline=baseline,dependence=dep,incremental=inc,policy=policy,diagnostic_family_id="M9_SYNTHETIC_PREREGISTERED_V1",registered_dimensions=DIMENSIONS)
    return plan,data


def session_for(plan,planner):
    p=plan.panel
    study=StudyManifest(1,hypothesis().hypothesis_id,plan.incremental.target_feature_id,p.snapshot.dataset_snapshot_id,"M9_SYNTHETIC_DIAGNOSTICS",
        EvaluationUniverse(p.snapshot.symbols,p.snapshot.venues,p.alignment.target_times[0],p.alignment.target_times[-1]),
        plan.incremental.residualization_policy,(),("1s",),{"method":"DESCRIPTIVE_ONLY"},"EXPLICIT_NULL",AUDIT)
    execution=StudyExecutionPlan(1,study.study_id,study.hypothesis_id,study.feature_id,study.dataset_snapshot_id,assumptions().assumption_manifest_id,
        "AVAILABLE_TIME",[plan.incremental.outcome_spec.to_record()],plan.incremental.residualization_policy,{"m9_plan_id":plan.m9_plan_id},{},{},
        {"minimum_samples":plan.dependence.minimum_samples},{"quality_policy":p.quality_policy,"missingness_policy":p.missingness_policy},{"method":"BLOCK_BOOTSTRAP"},
        "M9_DIAGNOSTICS_V1",plan.dependence.confidence_policy["random_seed"])
    return GovernedStudySession(execution,study,planner.trials,planner.contamination,CODE,ENV)


@research_operation
def campaign(root,*,reverse=False):
    root=Path(root)
    root.mkdir(parents=True,exist_ok=False)
    planner=SearchPlanner(root/"governance",trial_ledger=TrialLedger(root/"trials"),contamination_ledger=ContaminationLedger(root/"inspections.jsonl"))
    requests=[(case,"FACTOR") for case in CASES]+[("unique_incremental",family) for family in ("PREDICTION","RAW_ALPHA","SIGNAL")]
    if reverse: requests.reverse()
    registrations={}
    names={}
    for case,family in requests:
        plan,data=fixture(case,family,reverse=reverse)
        session=session_for(plan,planner)
        registrations[session.plan.execution_plan_id]=(plan,session,data,assumptions())
        names[plan.m9_plan_id]=case+"-"+family.lower()
    cm=CampaignManifest(1,"M9 bounded synthetic diagnostic campaign","M9_SYNTHETIC_PREREGISTERED_V1",tuple(sorted(registrations)),
        {"method":"DESCRIPTIVE_ONLY","attempts_per_plan":2,"parent_campaign_id":None},AUDIT,"REGISTERED")
    register_m9_campaign(planner,cm,registrations)
    result=[]
    for n,(pid,(plan,session,data,_)) in enumerate(sorted(registrations.items())):
        target=root/names[plan.m9_plan_id]
        manifest=run_m9(plan,data,planner=planner,session=session,campaign_id=cm.campaign_id,output_root=target,audit_time="2026-01-02T00:01:"+f"{n:02d}"+"Z")
        result.append(dict(name=names[plan.m9_plan_id],plan_id=plan.m9_plan_id,bundle_id=manifest["m9_bundle_id"],decision_id=manifest["decision_id"]))
    for row in result:
        verify_m9_bundle(root/row["name"],planner=planner)
    return dict(labels=LABELS,campaign_id=cm.campaign_id,results=result,trials=len(planner.trials.records()),orders=0)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--reverse",action="store_true")
    args=parser.parse_args()
    print(json.dumps(campaign(args.output,reverse=args.reverse),indent=2))
