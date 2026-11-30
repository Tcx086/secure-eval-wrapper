"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY M10 campaign.

python -m backtest.alpha.combination.example --output <new-explicit-directory>
"""
import argparse
import hashlib
import json
from dataclasses import replace
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import SearchSpaceSpec,EvidenceRequirement,EvidenceLink,EvidenceGraphSpec
from backtest.alpha.evidence import EvidenceResolver,write_promotion_bundle
from backtest.alpha.evidence.storage import EvidenceArtifactIndex
from backtest.alpha.diagnostics.contracts import (PanelAlignmentPolicy,DiagnosticPanelSpec,BaselineSetSpec,
    IncrementalInformationSpec,DistinctnessPolicySpec,M9ResearchPlan)
from backtest.alpha.diagnostics.example import fixture as diagnostic_fixture,session_for as diagnostic_session,DIMENSIONS
from backtest.alpha.diagnostics.panels import panel_data,panel_snapshot
from backtest.alpha.diagnostics.artifacts import register_m9_campaign,run_m9
from backtest.alpha.evidence.storage import write_json,json_record
from backtest.alpha.expression.training import _outcome_id
from backtest.alpha.expression.signal_graph import SignalNodeSpec
from backtest.alpha.search.example import CODE,ENV,assumptions,hypothesis
from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.models import StudyManifest,EvaluationUniverse
from backtest.discovery.research.execution_plan import StudyExecutionPlan,CampaignManifest
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.candidate_redundancy import ResidualizationPolicy
from backtest.replay.example import at
from .contracts import (LABELS,STAGE,AlphaChannelSpec,CombinationInputPolicy,AlphaCombinationSpec,
    CombinationFitPlan,CombinationResearchPlan,CombinationSearchVariant)
from .example_sources import source_expression,planner_at,target
from .sources import write_source_authority,authenticate_sources,inherit_exposure
from .training import combination_snapshot,fit_combination
from .governance import register_combination_search,search_audit,plan_id,snapshot
from .artifacts import run_combination,verify_combination_bundle
from .signals import CombinationSignalGraphSpec
from .evidence import write_combination_evidence,CLAIMS

AUDIT="2026-01-03T00:00:00Z"


def diagnostics(root,contexts):
    """Three preregistered M9 candidate/baseline comparisons of actual M8 outputs."""
    template,_=diagnostic_fixture("unique_incremental","RAW_ALPHA")
    authorities=dict(factors={},models={},raw_alpha={},signal_graphs={})
    ancestry=dict(FACTOR=[],PREDICTION=[])
    observations=[]
    components={}
    for c in contexts:
        runtime=c["runtime"]
        for b in c["bindings"]: authorities["factors"][b.feature.feature_id]=dict(binding=b.to_record(),factor_graph_id=c["gids"][b.feature.feature_id])
        authorities["models"][c["model"].model_artifact_id]=dict(artifact=c["model"].to_record(),feature_set=c["graph"].feature_set.to_record(),runtime=c["binding"].to_record(),model_bytes=c["model_bytes"].decode())
        raw=c["raw"]
        authorities["raw_alpha"][raw.raw_alpha_spec_id]=raw.to_record()
        ancestry["FACTOR"].extend(runtime.factor.observations)
        ancestry["PREDICTION"].extend(runtime.predictions)
        observations.extend(runtime.raw_alphas)
        components[raw.raw_alpha_spec_id]=dict(instrument=raw.instrument.to_record(),horizon_seconds=1.,representation="EXPECTED_RETURN",units="DECIMAL_RETURN",
            source=dict(model_runtime_id=raw.model_runtime_id,economic_target=raw.economic_target,direction_convention=raw.direction_convention,cost_semantics="GROSS"))
    anchor=contexts[0]
    fid=anchor["bindings"][0].feature.feature_id
    outcome=anchor["model"].model_spec.outcome
    outcomes=[target(r,[e.fact for e in anchor["source"]],outcome) for r in anchor["runtime"].factor.observations if r.feature_id==fid and at(50000)<=r.evaluation_time<=at(119000)]
    data=panel_data("RAW_ALPHA",observations,start=at(50000),end=at(119000),outcomes=outcomes,regimes=[],ancestry=ancestry,authorities=authorities)
    panel=DiagnosticPanelSpec(family="RAW_ALPHA",components=components,snapshot=panel_snapshot(data),alignment=PanelAlignmentPolicy(method="EXACT_EVALUATION_TIME",
        target_times=tuple(at(n*1000) for n in range(50,120)),max_age_us={cid:100000 for cid in components}))
    result=[]
    for i,c in enumerate(contexts):
        base=Path(root)/str(i)
        base.mkdir(parents=True)
        planner=planner_at(base)
        for upstream in contexts:
            inherit_exposure(planner,dict(lineages=upstream["planner"].lineages.records(),inspections=upstream["planner"].contamination.records()))
        candidate=c["raw"].raw_alpha_spec_id
        others=tuple(cid for cid in components if cid!=candidate)
        baseline=BaselineSetSpec(component_ids=others,family="RAW_ALPHA")
        split=ResidualizationPolicy(others[1:],at(80000),at(90000),minimum_train_samples=20,minimum_evaluation_samples=10)
        inc=IncrementalInformationSpec(candidate_id=candidate,reference_id=others[0],residualization_policy={**split.semantic_payload(),"policy_id":split.policy_id},
            outcome_spec=outcome,target_feature_id=fid,target_instrument=anchor["raw"].instrument.to_record(),information_cutoff=at(121000),embargo_seconds=1.)
        dep=replace(template.dependence,tail_thresholds={cid:{"lower":-.0005,"upper":.0005} for cid in components},dependence_spec_id="")
        policy=DistinctnessPolicySpec(baseline_set_id=baseline.baseline_set_id,panel_spec_id=panel.panel_spec_id,minimum_samples=10,minimum_effective_samples=10,
            minimum_incremental_mse=1e-8,negligible_incremental_mse=1e-12,redundant_correlation=.95,redundant_residual_correlation=.9,explained_fraction=.999,maximum_tail_cooccurrence=.8)
        plan=M9ResearchPlan(panel=panel,baseline=baseline,dependence=dep,incremental=inc,policy=policy,diagnostic_family_id="M10_SOURCE_DIAGNOSTICS",registered_dimensions=DIMENSIONS)
        session=diagnostic_session(plan,planner)
        campaign=CampaignManifest(1,"M10 source diagnostic "+str(i),plan.diagnostic_family_id,(session.plan.execution_plan_id,),
            {"method":"DESCRIPTIVE_ONLY","attempts_per_plan":1,"parent_campaign_id":None},"2026-01-02T00:00:00Z","REGISTERED")
        register_m9_campaign(planner,campaign,{session.plan.execution_plan_id:(plan,session,data,assumptions())},prior_inspection_ids=[r.inspection_id for r in planner.contamination.records()])
        manifest=run_m9(plan,data,planner=planner,session=session,campaign_id=campaign.campaign_id,output_root=base/"bundle",audit_time="2026-01-02T00:01:00Z")
        write_source_authority(base,dict(bundle="bundle",governance="governance",trials="trials",inspections="inspections.jsonl"),kind="M9_DIAGNOSTICS")
        result.append(manifest)
    return result


def session_for(plan,planner):
    phase="FIT" if isinstance(plan,CombinationFitPlan) else "APPLY"
    snap=snapshot(plan)
    split=dict(combination_plan_id=plan_id(plan),phase=phase)
    study=StudyManifest(1,hypothesis().hypothesis_id,plan.target_feature_id,snap.dataset_snapshot_id,"M10_SYNTHETIC_COMBINATION",
        EvaluationUniverse(snap.symbols,snap.venues,snap.start_time,snap.end_time),split,(),("1s",),{"method":"DESCRIPTIVE_ONLY"},"EXPLICIT_NULL",AUDIT)
    execution=StudyExecutionPlan(1,study.study_id,study.hypothesis_id,study.feature_id,snap.dataset_snapshot_id,assumptions().assumption_manifest_id,
        "AVAILABLE_TIME",[plan.outcome_spec.to_record()],split,{"combination_plan_id":plan_id(plan)},{},{},{"minimum_samples":2},
        plan.spec.input_policy.to_record(),{},"M10_"+phase+"_V1",plan.spec.random_seed)
    return GovernedStudySession(execution,study,planner.trials,planner.contamination,CODE,ENV)


@research_operation
def prepare(root,*,reverse=False):
    root=Path(root)
    root.mkdir(parents=True,exist_ok=False)
    contexts=[source_expression(root/"sources"/name,name,reverse=reverse) for name in ("a","b","c")]
    m9=diagnostics(root/"m9",contexts)
    channels=tuple(AlphaChannelSpec(alpha_expression_id=c["runtime"].spec.alpha_expression_id,candidate_v2_id=c["runtime"].spec.candidate_v2_id,
        model_artifact_id=c["model"].model_artifact_id,model_runtime_id=c["binding"].model_runtime_id,expression_bundle_id=c["manifest"]["expression_bundle_id"],
        source_authority_id=c["sealed"]["source_authority_id"],raw_alpha=c["raw"],m9_bundle_ids=(d["m9_bundle_id"],),m9_decision_ids=(d["decision_id"],)) for c,d in zip(contexts,m9))
    ids=tuple(c.raw_alpha.raw_alpha_spec_id for c in channels)
    policy=CombinationInputPolicy(ordered_raw_alpha_spec_ids=ids,max_age_us={cid:100000 for cid in ids})
    specs=[AlphaCombinationSpec(channels=channels,input_policy=policy,family="EQUAL_WEIGHT"),
        AlphaCombinationSpec(channels=channels,input_policy=policy,family="FIXED_WEIGHT",weights=(.25,.5,.25)),
        AlphaCombinationSpec(channels=channels,input_policy=policy,family="FIXED_WEIGHT",weights=(.8,.1,.1)),
        AlphaCombinationSpec(channels=channels,input_policy=policy,family="TRAIN_FITTED_LINEAR",normalization="UNCONSTRAINED_FORECAST_LINEAR",ridge_lambda=1e-7)]
    refs={c.source_authority_id:"sources/"+name+"/authority.json" for c,name in zip(channels,("a","b","c"))}
    m9refs={d["m9_bundle_id"]:"m9/"+str(i)+"/authority.json" for i,d in enumerate(m9)}
    planner=planner_at(root)
    auth=authenticate_sources(specs[0],root=root,source_references=refs,m9_references=m9refs)
    inherit_exposure(planner,auth)
    fid=contexts[0]["bindings"][0].feature.feature_id
    outcome=contexts[0]["model"].model_spec.outcome
    def data(start,end):
        times=tuple(at(n*1000) for n in range(start,end+1))
        rows=tuple(sorted((r for r in auth["rows"] if r.evaluation_time in times),key=lambda r:(r.evaluation_time,ids.index(r.raw_alpha_spec_id))))
        targets=tuple(target(r,[e.fact for e in auth["events"]],outcome) for r in sorted(auth["factors"],key=lambda r:r.evaluation_time) if r.feature_id==fid and r.evaluation_time in times)
        return dict(source_observation_ids=tuple(r.raw_alpha_observation_id for r in rows),outcome_observation_ids=tuple(_outcome_id(o) for o in targets)),rows,targets,times
    train,tr,ty,tt=data(130,165)
    fit=CombinationFitPlan(spec=specs[-1],training_snapshot=combination_snapshot(tr,ty),training_times=tt,outcome_spec=outcome,target_feature_id=fid,
        training_start=tt[0],training_end=tt[-1],information_cutoff=at(167000),evaluation_start=at(180000),embargo_seconds=1.,**train)
    evaluation,er,ey,et=data(180,219)
    plans=[(fit,tr,ty,"fit")]
    for i,spec in enumerate(specs):
        signal=CombinationSignalGraphSpec(combination=spec,nodes=(SignalNodeSpec(name="deadband",operation="DEADBAND",inputs=(spec.combination_spec_id,),
            representation="EXPECTED_RETURN",units="DECIMAL_RETURN",parameters={"threshold":.00001}),),output_names=("deadband",))
        plan=CombinationResearchPlan(spec=spec,evaluation_snapshot=combination_snapshot(er,ey),evaluation_times=et,outcome_spec=outcome,target_feature_id=fid,
            information_cutoff=at(221000),fit_plan=fit if spec.family=="TRAIN_FITTED_LINEAR" else None,minimum_samples=10,signal_graph=signal,
            m7_graph_id=contexts[0]["graph"].component_graph_id,m7_scope_id=contexts[0]["graph"].scope.scope_id,**evaluation)
        plans.append((plan,er,ey,"apply-"+str(i)))
    registrations={}
    names={}
    for plan,rows,targets,name in reversed(plans) if reverse else plans:
        session=session_for(plan,planner)
        registrations[session.plan.execution_plan_id]=(plan,session,assumptions(),rows,targets,refs,m9refs)
        names[plan_id(plan)]=name
    vectors={pid:CombinationSearchVariant(spec=p.spec,phase="FIT" if isinstance(p,CombinationFitPlan) else "APPLY",plan_id=plan_id(p)).choices() for pid,(p,*_) in registrations.items()}
    dimensions={key:tuple({canonical_json_bytes(v[key]):v[key] for v in vectors.values()}.values()) for key in next(iter(vectors.values()))}
    # Canonical dimension ordering preserves search identity under physical input permutation.
    dimensions={k:tuple(sorted(v,key=canonical_json_bytes)) for k,v in dimensions.items()}
    campaign=CampaignManifest(1,"M10 explicit combination variants","M10_SYNTHETIC_V1",tuple(sorted(vectors)),{"method":"DESCRIPTIVE_ONLY","attempts_per_variant":2},AUDIT,"REGISTERED")
    space=SearchSpaceSpec(1,"M10_V1",campaign,dimensions,vectors,AUDIT,prior_inspection_ids=tuple(sorted(r.inspection_id for r in planner.contamination.records())))
    register_combination_search(planner,space,registrations,authority_root=root)
    return dict(root=root,planner=planner,space=space,registrations=registrations,names=names,contexts=contexts,auth=auth)


@research_operation
def execute(context):
    root,planner,space=(context[k] for k in ("root","planner","space"))
    registrations=context["registrations"]
    result=[]
    ordered=sorted(registrations.items(),key=lambda item:(not isinstance(item[1][0],CombinationFitPlan),item[0]))
    for n,(pid,(plan,session,_,rows,outcomes,_,_)) in enumerate(ordered):
        name=context["names"][plan_id(plan)]
        kw=dict(planner=planner,session=session,search_space_id=space.search_space_id,authority_root=root,output_root=root/name,audit_time=f"2026-01-03T00:01:{n:02d}Z")
        if isinstance(plan,CombinationFitPlan):
            fit_combination(plan,rows,outcomes,**kw)
        else: run_combination(plan,rows,outcomes,fit_root=root/"fit" if plan.fit_plan else None,**kw)
        manifest=verify_combination_bundle(root/name,planner=planner,authority_root=root)
        result.append(dict(name=name,plan_id=plan_id(plan),bundle_id=manifest["combination_bundle_id"],spec_id=plan.spec.combination_spec_id))
    audit=search_audit(planner,space.search_space_id)
    write_json(root/"search-audit.json",audit)
    summary=dict(labels=LABELS,stage=STAGE,search_space_id=space.search_space_id,results=result,attempts=len(audit["attempts"]),orders=0)
    write_json(root/"summary.json",summary)
    m7_bridge(context)
    return summary


def m7_bridge(context):
    root,planner=context["root"],context["planner"]
    source=context["contexts"][0]
    manifest=write_combination_evidence(root,"m7-evidence.json",bundle_root=root/"apply-3",planner=planner,authority_root=root,graph=source["graph"])
    digest=hashlib.sha256((root/"m7-evidence.json").read_bytes()).hexdigest()
    reqs=tuple(EvidenceRequirement(1,"M10_V1",manifest["component_id"],claim,claim,source["graph"].scope.scope_id) for claim in sorted(CLAIMS))
    links=tuple(EvidenceLink(1,"M10_V1",req,manifest["artifact_id"],digest,"SUPPORTED") for req in reqs)
    evidence=EvidenceGraphSpec(1,"M10_V1",tuple(source["evidence"].requirements)+reqs,tuple(source["evidence"].links)+links,AUDIT)
    index=EvidenceArtifactIndex(entries={**source["index"].entries,manifest["artifact_id"]:dict(root="combination",manifest="m7-evidence.json",sha256=digest,family="M10_COMBINATION")})
    run=EvidenceResolver(index,{"evidence":source["root"],"combination":root}).resolve(source["graph"],source["policy"],evidence,source["selection"],search_artifact_id=source["search_artifact_id"])
    resolved=[r["payload"] for r in run.resolved.payload["links"] if r["payload"]["artifact_id"]==manifest["artifact_id"]]
    assert len(resolved)==3 and all(r["authentication_status"]=="VERIFIED" and r["resolved_assessment"]=="SUPPORTED" for r in resolved),resolved
    write_promotion_bundle(run,root/"m7-combination")
    context["m7_run"]=run


@research_operation
def campaign(root,*,reverse=False): return execute(prepare(root,reverse=reverse))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--reverse",action="store_true")
    args=parser.parse_args()
    print(json.dumps(campaign(args.output,reverse=args.reverse),indent=2))
