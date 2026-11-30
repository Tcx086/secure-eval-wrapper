"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY future-generation campaign."""
import argparse
import hashlib
import json
from dataclasses import replace
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.portfolio_research.example import prepare as prepare_m12, execute as execute_m12
from backtest.alpha.portfolio_research.example_sources import planner_at
from backtest.alpha.combination.sources import inherit_exposure
from backtest.alpha.evidence.storage import write_json, json_record
from backtest.discovery.models import CodeIdentity
from backtest.discovery.code_provenance import runtime_code, git_code_identity
from backtest.replay.example import at, instrument
from .contracts import (LABELS, METRICS, ShadowEvaluationPolicySpec, ShadowDriftPolicySpec, ShadowSourceSpec, ShadowFreezeSpec, ShadowSessionSpec)
from .authority import read_upstream, environment
from .artifacts import register_shadow, append_shadow_batch, resume_shadow, finalize_shadow, verify_shadow_bundle, record_shadow_inspection

AUDIT="2026-01-06T00:00:00Z"


@research_operation
def prepare(root, *, reverse=False):
    root=Path(root); root.mkdir(parents=True,exist_ok=False)
    context=prepare_m12(root/"upstream",reverse=reverse)
    execute_m12(context)
    upstream,auth=read_upstream(root/"upstream",bundle="balanced",locations=dict(governance="governance",trials="trials",inspections="inspections.jsonl"))
    planner=planner_at(root)
    inherit_exposure(planner,auth)
    prior=tuple(sorted(r.inspection_id for r in planner.contamination.records()))
    policy=ShadowEvaluationPolicySpec(minimum_duration_us=6000000,minimum_mature_predictions=4,maximum_missing_fraction=.6,maximum_technical_failure_fraction=.6,
        minimum_directional_accuracy=0.,maximum_mean_squared_error_bps=1e12,calendar_segment_us=3000000,minimum_calendar_segments=2)
    drift=ShadowDriftPolicySpec(baseline=upstream["baseline"],thresholds={k:dict(warning=100.,fail=1000.) for k in METRICS})
    source=ShadowSourceSpec(family="SYNTHETIC_GENERATOR_V1",provenance="PROSPECTIVE_CAPTURE",instruments=(instrument("BINANCE"),instrument("OKX"),instrument("BINANCE","ETHUSDT")),
        first_available_time=at(240000),cadence_us=1000000,publication_identity="M13_SYNTHETIC_CAPTURE_V1")
    code=git_code_identity()
    freeze=ShadowFreezeSpec(upstream=upstream,source=source,evaluation=policy,drift=drift,code_identity=code,environment_identity=environment(),runtime_code=runtime_code(),
        freeze_information_cutoff=at(230000),shadow_start_time=at(240000))
    primary=sorted(upstream["binding"]["expressions"])[0]
    specs=[]
    for name,mode,scenario in (("technical-pass","ALPHA_EXPRESSION_SHADOW","HEALTHY"),("predictive-failure","ALPHA_EXPRESSION_SHADOW","DECLINING"),("portfolio-gaps","PORTFOLIO_SHADOW","GAP_DEGRADED_STRESS")):
        p=replace(policy,maximum_mean_squared_error_bps=0.,shadow_evaluation_policy_id="") if name=="predictive-failure" else policy
        d=replace(drift,thresholds={k:dict(warning=.00001,fail=.0001) for k in METRICS},shadow_drift_policy_id="") if name=="portfolio-gaps" else drift
        f=replace(freeze,source=replace(source,scenario=scenario,shadow_source_id=""),evaluation=p,drift=d,shadow_freeze_id="")
        specs.append(ShadowSessionSpec(freeze=f,mode=mode,planned_end=at(249000),evaluation_times=tuple(at(n*1000) for n in range(240,249)),primary_expression_id=primary,name=name,prior_inspection_ids=prior))
    paths=register_shadow(specs,planner=planner,authority_root=root/"upstream",output_root=root/"shadow",audit_time=AUDIT)
    return dict(root=root,planner=planner,specs=specs,paths=paths,source=context["source"],reverse=reverse)


@research_operation
def execute(context):
    root,planner=context["root"],context["planner"]
    results=[]
    for ordinal,spec in enumerate(context["specs"]):
        directory=context["paths"][spec.shadow_session_id]
        for n,end in enumerate((242000,244000,246000,249000)):
            date=f"2026-01-06T00:{ordinal+1:02d}:{n:02d}Z"
            append_shadow_batch(directory,planner=planner,authority_root=root/"upstream",watermark=at(end),audit_time=date)
            if n==1:
                record_shadow_inspection(directory,planner=planner,authority_root=root/"upstream",audit_time=date)
                resume_shadow(directory,planner=planner,authority_root=root/"upstream",audit_time=date)
        manifest=finalize_shadow(directory,planner=planner,authority_root=root/"upstream",audit_time=f"2026-01-06T00:{ordinal+1:02d}:10Z")
        verify_shadow_bundle(directory,planner=planner,authority_root=root/"upstream")
        results.append(dict(name=spec.name,path=directory.relative_to(root).as_posix(),bundle_id=manifest["shadow_bundle_id"],**json_record(directory,"decision/shadow-verdict.json")["payload"]))
    summary=dict(labels=LABELS,results=results,selection="ALL_REGISTERED_SESSIONS",live_orders=0,formal_prospective_claim=False)
    write_json(root/"summary.json",summary)
    m7_bridge(context)
    return summary


def m7_bridge(context):
    from backtest.alpha.architecture import EvidenceRequirement,EvidenceLink,EvidenceGraphSpec
    from backtest.alpha.evidence import EvidenceResolver,write_promotion_bundle
    from backtest.alpha.evidence.storage import EvidenceArtifactIndex
    from .evidence import write_shadow_evidence,CLAIMS
    root,source=context["root"],context["source"]
    spec=context["specs"][0]
    manifest=write_shadow_evidence(root,"m7-shadow.json",bundle_root=context["paths"][spec.shadow_session_id],planner=context["planner"],authority_root=root/"upstream",graph=source["graph"])
    digest=hashlib.sha256((root/"m7-shadow.json").read_bytes()).hexdigest()
    reqs=tuple(EvidenceRequirement(1,"M13_V1",manifest["component_id"],claim,claim,source["graph"].scope.scope_id) for claim in sorted(CLAIMS))
    links=tuple(EvidenceLink(1,"M13_V1",r,manifest["artifact_id"],digest,"SUPPORTED") for r in reqs)
    evidence=EvidenceGraphSpec(1,"M13_V1",source["evidence"].requirements+reqs,source["evidence"].links+links,AUDIT)
    index=EvidenceArtifactIndex(entries={**source["index"].entries,manifest["artifact_id"]:dict(root="shadow",manifest="m7-shadow.json",sha256=digest,family="M13_SHADOW")})
    run=EvidenceResolver(index,{"evidence":source["root"],"shadow":root}).resolve(source["graph"],source["policy"],evidence,source["selection"],search_artifact_id=source["search_artifact_id"])
    rows=[r["payload"] for r in run.resolved.payload["links"] if r["payload"]["artifact_id"]==manifest["artifact_id"]]
    assert len(rows)==len(CLAIMS) and all(r["authentication_status"]=="VERIFIED" for r in rows),rows
    assert run.decision.payload["stage"]=="MODEL_RESEARCH_ELIGIBLE"
    write_promotion_bundle(run,root/"m7-shadow")


@research_operation
def campaign(root, *, reverse=False): return execute(prepare(root,reverse=reverse))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--reverse",action="store_true")
    args=parser.parse_args()
    print(json.dumps(campaign(args.output,reverse=args.reverse),indent=2))
