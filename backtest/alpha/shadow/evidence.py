"""M7 authenticates shadow evidence without granting live readiness."""
from pathlib import Path

from backtest.alpha.combination.sources import path, planner_at
from backtest.alpha.evidence.search import relative
from backtest.alpha.evidence.storage import json_record, write_evidence_manifest
from backtest.alpha.search.contracts import require
from .contracts import ShadowSessionSpec
from .artifacts import verify_shadow_bundle
from .governance import journal

CLAIMS={"PROSPECTIVE_SHADOW","SHADOW_MATURITY","SHADOW_STABILITY","SHADOW_DRIFT","SHADOW_PORTFOLIO_PERFORMANCE","SHADOW_TECHNICAL_INTEGRITY"}


def _binding(spec,graph):
    b=spec.freeze.upstream["binding"]
    require(b["m7_graph_id"]==graph.component_graph_id and b["m7_scope_id"]==graph.scope.scope_id,"shadow substituted candidate M7 anchor")


def write_shadow_evidence(root,reference,*,bundle_root,planner,authority_root,graph):
    verify_shadow_bundle(bundle_root,planner=planner,authority_root=authority_root)
    spec=ShadowSessionSpec.from_record(json_record(bundle_root,"registration.json")["spec"])
    _binding(spec,graph)
    root=Path(root).resolve()
    payload=dict(bundle=relative(root,Path(bundle_root)/"manifest.json"),authority_root=relative(root,authority_root),
        governance=relative(root,planner.root),trials=relative(root,planner.trials.root),inspections=relative(root,planner.contamination.journal.path))
    return write_evidence_manifest(root,reference,family="M13_SHADOW",component_id=spec.shadow_session_id,scope=graph.scope,claims=CLAIMS,payload=payload,
        members=[p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()])


def shadow_evidence(root,manifest,graph):
    require(set(manifest["claims"])<=CLAIMS,"shadow cannot authenticate live readiness")
    p=manifest["payload"]
    require(set(p)=={"bundle","authority_root","governance","trials","inspections"} and p["bundle"] in manifest["files"],"shadow evidence authority inventory")
    planner=planner_at(root,p)
    for file in (planner.trials.trials.path,planner.trials.events.path,planner.contamination.journal.path,planner.lineages.path,journal(planner).path):
        require(relative(root,file) in manifest["files"],"unanchored shadow ledger")
    bundle=path(root,p["bundle"]).parent
    verified=verify_shadow_bundle(bundle,planner=planner,authority_root=path(root,p["authority_root"]))
    reg=json_record(bundle,"registration.json"); spec=ShadowSessionSpec.from_record(reg["spec"])
    _binding(spec,graph)
    require(manifest["component_id"]==spec.shadow_session_id,"shadow evidence component substitution")
    result=json_record(bundle,"evaluation/final.json")
    supported=dict(PROSPECTIVE_SHADOW=False,SHADOW_MATURITY=result["verdict"]["payload"]["status"]!="INSUFFICIENT_MATURITY",
        SHADOW_STABILITY=bool(result["calendar"]),SHADOW_DRIFT=True,SHADOW_PORTFOLIO_PERFORMANCE=spec.mode=="PORTFOLIO_SHADOW",SHADOW_TECHNICAL_INTEGRITY=True)
    return {claim:dict(assessment="SUPPORTED" if value else "UNSUPPORTED",trial_id=reg["trial_id"],trial_status="COMPLETED",plan_id=reg["execution_plan"]["execution_plan_id"],
        sample_status="SYNTHETIC_NON_EVIDENTIARY" if value else "PROSPECTIVE_PROVENANCE_UNPROVED",contamination_class="PREVIOUSLY_SEEN",
        shadow_bundle_id=verified["shadow_bundle_id"],shadow_session_id=spec.shadow_session_id,
        machine_verdict=dict(claim=claim,supported=value,verdict=result["verdict"],scope_semantics="CANDIDATE_LINEAGE_PLUS_EXPLICIT_FUTURE_SESSION",live_ready=False)) for claim,value in supported.items()}
