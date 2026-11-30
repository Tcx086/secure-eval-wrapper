"""M7 authentication of explicit combination evidence, without changing closure."""
from pathlib import Path

from backtest.alpha.evidence.search import relative
from backtest.alpha.evidence.storage import json_record,write_evidence_manifest
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import SearchPlanner
from backtest.discovery.trial_ledger import TrialLedger,ContaminationLedger
from backtest.replay.contracts import timestamp
from .artifacts import verify_combination_bundle
from .contracts import CombinationResearchPlan,STAGE
from .governance import journal,search_audit
from .sources import path

CLAIMS={"COMBINATION_FIT","COMBINATION_OOS","COMBINATION_PROVENANCE"}


def _binding(plan,graph):
    require(plan.m7_graph_id==graph.component_graph_id and plan.m7_scope_id==graph.scope.scope_id,"combination M7 scope/composition substitution")
    require(graph.model_artifact.model_artifact_id in {c.model_artifact_id for c in plan.spec.channels},"M7 graph is not a registered source of this combination")
    require(timestamp(graph.scope.universe.start_time)<=plan.evaluation_times[0]<plan.evaluation_times[-1]<=timestamp(graph.scope.universe.end_time),"combination OOS period outside registered M7 source scope")


def write_combination_evidence(root,reference,*,bundle_root,planner,authority_root,graph):
    manifest=verify_combination_bundle(bundle_root,planner=planner,authority_root=authority_root)
    require(manifest["phase"]=="APPLY","M7 combination evidence requires completed APPLY")
    plan=CombinationResearchPlan.from_record(json_record(bundle_root,"inputs/research-plan.json"))
    _binding(plan,graph)
    root=Path(root).resolve()
    # All referenced authorities must be inside the caller's explicit publication
    # root. Hash existing files only; there is no copy or production-path scan.
    payload=dict(bundle=relative(root,Path(bundle_root)/"manifest.json"),authority_root="." if Path(authority_root).resolve()==root else relative(root,authority_root),
        governance=relative(root,planner.root),trials=relative(root,planner.trials.root),inspections=relative(root,planner.contamination.journal.path))
    members=[p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    return write_evidence_manifest(root,reference,family="M10_COMBINATION",component_id=plan.spec.combination_spec_id,scope=graph.scope,
        claims=CLAIMS,payload=payload,members=members)


def combination_evidence(root,manifest,graph):
    require(set(manifest["claims"])<=CLAIMS,"combination cannot authenticate unrelated claims")
    p=manifest["payload"]
    require(set(p)=={"bundle","authority_root","governance","trials","inspections"} and p["bundle"] in manifest["files"],"combination evidence authority inventory")
    planner=SearchPlanner(path(root,p["governance"]),trial_ledger=TrialLedger(path(root,p["trials"])),contamination_ledger=ContaminationLedger(path(root,p["inspections"])))
    for record in (planner.trials.trials.path,planner.trials.events.path,planner.contamination.journal.path,planner.lineages.path,
        journal(planner,"programs").path,journal(planner,"attempts").path,journal(planner,"results").path):
        require(relative(root,record) in manifest["files"],"unanchored combination trial authority")
    bundle=path(root,p["bundle"]).parent
    verified=verify_combination_bundle(bundle,planner=planner,authority_root=path(root,p["authority_root"]))
    require(verified["phase"]=="APPLY","M7 requires combination APPLY evidence")
    plan=CombinationResearchPlan.from_record(json_record(bundle,"inputs/research-plan.json"))
    _binding(plan,graph)
    require(manifest["component_id"]==plan.spec.combination_spec_id,"combination evidence cannot substitute a source model")
    provenance=json_record(bundle,"audit/search-lineage.json")
    audit=search_audit(planner,provenance["search_space_id"])
    require(all(v["status"] in {"COMPLETED","ABORTED","INVALID"} for v in audit["attempts"]),"pending combination attempts prevent sealed provenance")
    metrics=json_record(bundle,"evidence/combination.json")["evaluation"]
    supported={"COMBINATION_PROVENANCE":True,"COMBINATION_FIT":plan.fit_plan is not None,"COMBINATION_OOS":metrics["n_common"]>=plan.minimum_samples}
    contamination=json_record(bundle,"audit/contamination.json")["contamination_class"]
    return {claim:dict(assessment="SUPPORTED" if supported[claim] else "UNSUPPORTED",trial_id=provenance["trial_id"],trial_status="COMPLETED",
        plan_id=provenance["execution_plan_id"],sample_status="MEASURED" if supported[claim] else "INSUFFICIENT_OR_NOT_APPLICABLE",contamination_class=contamination,
        combination_spec_id=plan.spec.combination_spec_id,combination_bundle_id=verified["combination_bundle_id"],
        machine_verdict=dict(claim=claim,supported=supported[claim],ceiling=STAGE),search_audit=audit) for claim in CLAIMS}
