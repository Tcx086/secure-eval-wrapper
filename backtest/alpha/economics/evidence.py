"""Additive M7 claim dispatch, without changing M7 promotion or closure."""
from pathlib import Path

from backtest.alpha.evidence.search import relative
from backtest.alpha.evidence.storage import json_record, write_evidence_manifest
from backtest.alpha.search.contracts import require
from backtest.alpha.combination.sources import path, planner_at
from .contracts import EconomicsResearchPlan, STAGE
from .artifacts import verify_m11_bundle
from .governance import journal, economics_search_audit

CLAIMS = {"ALPHA_ECONOMICS", "COST_COMPLETENESS", "LATENCY_STRESS", "CAPACITY_EVIDENCE", "EXECUTION_FEASIBILITY", "ALPHA_RISK"}


def _binding(plan, graph):
    require(plan.m7_graph_id == graph.component_graph_id and plan.m7_scope_id == graph.scope.scope_id, "economics M7 scope/composition substitution")
    require(graph.scope.universe.start_time <= plan.evaluation_times[0] and plan.information_cutoff <= graph.scope.universe.end_time, "economics outside source M7 scope")


def write_m11_evidence(root, reference, *, bundle_root, planner, authority_root, graph):
    verify_m11_bundle(bundle_root, planner=planner, authority_root=authority_root)
    plan = EconomicsResearchPlan.from_record(json_record(bundle_root, "inputs/economics-plan.json"))
    _binding(plan, graph)
    root = Path(root).resolve()
    payload = dict(bundle=relative(root, Path(bundle_root)/"manifest.json"), authority_root="." if Path(authority_root).resolve() == root else relative(root, authority_root),
        governance=relative(root, planner.root), trials=relative(root, planner.trials.root), inspections=relative(root, planner.contamination.journal.path))
    return write_evidence_manifest(root, reference, family="M11_ECONOMICS", component_id=plan.spec.alpha_economics_spec_id, scope=graph.scope,
        claims=CLAIMS, payload=payload, members=[p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()])


def m11_evidence(root, manifest, graph):
    require(set(manifest["claims"]) <= CLAIMS, "economics cannot authenticate unrelated claims")
    p = manifest["payload"]
    require(set(p) == {"bundle", "authority_root", "governance", "trials", "inspections"} and p["bundle"] in manifest["files"], "economics evidence authority inventory")
    planner = planner_at(root, p)
    for record in (planner.trials.trials.path, planner.trials.events.path, planner.contamination.journal.path, planner.lineages.path,
        journal(planner, "programs").path, journal(planner, "attempts").path, journal(planner, "results").path):
        require(relative(root, record) in manifest["files"], "unanchored economics trial authority")
    bundle = path(root, p["bundle"]).parent
    verified = verify_m11_bundle(bundle, planner=planner, authority_root=path(root, p["authority_root"]))
    plan = EconomicsResearchPlan.from_record(json_record(bundle, "inputs/economics-plan.json"))
    _binding(plan, graph)
    require(manifest["component_id"] == plan.spec.alpha_economics_spec_id, "economics evidence component substitution")
    provenance = json_record(bundle, "audit/search-lineage.json")
    audit = economics_search_audit(planner, provenance["search_space_id"])
    require(all(v["status"] in {"COMPLETED", "ABORTED", "INVALID"} for v in audit["attempts"]), "pending economics attempts")
    summary = json_record(bundle, "evidence/m11-evidence.json")
    supported = dict(ALPHA_ECONOMICS=summary["observations"] > 0,
        COST_COMPLETENESS=all(r["payload"]["cost_status"] == "COMPLETE" for r in json_record(bundle, "economics/cost-components.json")),
        LATENCY_STRESS=all(r["payload"]["status"] == "MEASURED" for r in json_record(bundle, "latency/delay-stress.json")),
        CAPACITY_EVIDENCE=all(r["payload"]["status"] == "MEASURED_PROXY" for r in json_record(bundle, "capacity/capacity-evidence.json")),
        EXECUTION_FEASIBILITY=all(v == "PASS" for v in summary["feasibility_statuses"]), ALPHA_RISK=summary["risk_statuses"]["ALL"] == "PASS")
    contamination = json_record(bundle, "audit/contamination.json")["contamination_class"]
    return {claim:dict(assessment="SUPPORTED" if supported[claim] else "UNSUPPORTED", trial_id=provenance["trial_id"], trial_status="COMPLETED",
        plan_id=provenance["execution_plan_id"], sample_status="MEASURED" if supported[claim] else "INSUFFICIENT_OR_NEGATIVE",
        contamination_class=contamination, economics_spec_id=plan.spec.alpha_economics_spec_id, m11_bundle_id=verified["m11_bundle_id"],
        machine_verdict=dict(claim=claim, supported=supported[claim], ceiling=STAGE, fidelity=plan.spec.cost.fidelity), search_audit=audit) for claim in CLAIMS}
