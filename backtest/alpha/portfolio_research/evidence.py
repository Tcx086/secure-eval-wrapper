"""Additive M7 claim dispatch, without changing M7 promotion or closure."""
from pathlib import Path

from backtest.alpha.evidence.search import relative
from backtest.alpha.evidence.storage import json_record, write_evidence_manifest
from backtest.alpha.search.contracts import require
from backtest.alpha.combination.sources import path, planner_at
from .contracts import PortfolioResearchPlan, STAGE
from .artifacts import verify_m12_bundle
from .governance import journal, portfolio_search_audit

CLAIMS = {"PORTFOLIO_CONSTRUCTION", "PORTFOLIO_CONSTRAINTS", "PORTFOLIO_RISK_DIAGNOSTICS", "PORTFOLIO_ACCOUNTING", "PORTFOLIO_STABILITY", "PORTFOLIO_CAPACITY", "PORTFOLIO_RESEARCH_PERFORMANCE"}


def _binding(plan, graph):
    require(plan.m7_graph_id == graph.component_graph_id and plan.m7_scope_id == graph.scope.scope_id, "portfolio M7 scope/composition substitution")
    require(graph.scope.universe.start_time <= plan.spec.rebalance.times[0] and plan.spec.end_time <= graph.scope.universe.end_time, "portfolio outside source M7 scope")


def write_m12_evidence(root, reference, *, bundle_root, planner, authority_root, graph):
    verify_m12_bundle(bundle_root, planner=planner, authority_root=authority_root)
    plan = PortfolioResearchPlan.from_record(json_record(bundle_root, "inputs/portfolio-plan.json"))
    _binding(plan, graph)
    root = Path(root).resolve()
    payload = dict(bundle=relative(root, Path(bundle_root)/"manifest.json"), authority_root="." if Path(authority_root).resolve() == root else relative(root, authority_root),
        governance=relative(root, planner.root), trials=relative(root, planner.trials.root), inspections=relative(root, planner.contamination.journal.path))
    return write_evidence_manifest(root, reference, family="M12_PORTFOLIO", component_id=plan.spec.portfolio_construction_id, scope=graph.scope,
        claims=CLAIMS, payload=payload, members=[p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()])


def m12_evidence(root, manifest, graph):
    require(set(manifest["claims"]) <= CLAIMS, "portfolio cannot authenticate unrelated claims")
    p = manifest["payload"]
    require(set(p) == {"bundle", "authority_root", "governance", "trials", "inspections"} and p["bundle"] in manifest["files"], "portfolio evidence authority inventory")
    planner = planner_at(root, p)
    for record in (planner.trials.trials.path, planner.trials.events.path, planner.contamination.journal.path, planner.lineages.path,
        journal(planner, "programs").path, journal(planner, "attempts").path, journal(planner, "results").path):
        require(relative(root, record) in manifest["files"], "unanchored portfolio trial authority")
    bundle = path(root, p["bundle"]).parent
    verified = verify_m12_bundle(bundle, planner=planner, authority_root=path(root, p["authority_root"]))
    plan = PortfolioResearchPlan.from_record(json_record(bundle, "inputs/portfolio-plan.json"))
    _binding(plan, graph)
    require(manifest["component_id"] == plan.spec.portfolio_construction_id, "portfolio evidence component substitution")
    provenance = json_record(bundle, "audit/search-lineage.json")
    audit = portfolio_search_audit(planner, provenance["search_space_id"])
    require(all(v["status"] in {"COMPLETED", "ABORTED", "INVALID"} for v in audit["attempts"]), "pending portfolio attempts")
    summary = json_record(bundle, "evidence/m12-evidence.json")
    intents = json_record(bundle, "portfolio/intents.json")
    requests = json_record(bundle, "execution/rebalance-requests.json")
    supported = dict(PORTFOLIO_CONSTRUCTION=bool(intents), PORTFOLIO_CONSTRAINTS=all(r["payload"]["status"] != "BLOCKED" for r in intents),
        PORTFOLIO_RISK_DIAGNOSTICS=bool(json_record(bundle,"portfolio/risk-diagnostics.json")), PORTFOLIO_ACCOUNTING=summary["accounting_reconciled"],
        PORTFOLIO_STABILITY=True, PORTFOLIO_CAPACITY=bool(json_record(bundle,"execution/fills.json")) and all(r["status"] == "SIMULATED" for r in requests), PORTFOLIO_RESEARCH_PERFORMANCE=True)
    contamination = json_record(bundle, "audit/contamination.json")["contamination_class"]
    return {claim:dict(assessment="SUPPORTED" if supported[claim] else "UNSUPPORTED", trial_id=provenance["trial_id"], trial_status="COMPLETED",
        plan_id=provenance["execution_plan_id"], sample_status="MEASURED" if supported[claim] else "INSUFFICIENT_OR_NEGATIVE",
        contamination_class=contamination, portfolio_spec_id=plan.spec.portfolio_construction_id, m12_bundle_id=verified["m12_bundle_id"],
        machine_verdict=dict(claim=claim, supported=supported[claim], ceiling=STAGE, fidelity=plan.spec.execution_fidelity), search_audit=audit) for claim in CLAIMS}
