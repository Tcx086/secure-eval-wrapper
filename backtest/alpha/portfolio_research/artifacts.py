"""No-overwrite portfolio publication and external-authority semantic replay."""
import json
import hashlib
from dataclasses import replace
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.diagnostics.artifacts import _same
from backtest.alpha.evidence.storage import hashes, json_record, read_bytes, load_verified_files, write_json
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import semantic_id
from backtest.discovery.models import TrialStatus
from backtest.discovery.models import StudyManifest
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.research.execution_plan import StudyExecutionPlan, validate_execution_plan_bindings
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import PortfolioResearchPlan, LABELS, STAGE, INCOMPLETE
from .governance import registration, journal, start, check, expose, finish, portfolio_search_audit
from .sources import authenticate
from .runtime import PortfolioRuntime


def documents(plan, auth):
    runtime = PortfolioRuntime(plan, auth)
    runtime.run()
    docs = runtime.documents()
    docs.update({"inputs/portfolio-plan.json":plan.to_record(), "inputs/portfolio-policy.json":plan.spec.to_record(),
        "inputs/universe.json":plan.spec.universe.to_record(), "inputs/channel-authorities.json":[c.to_record() for c in plan.spec.universe.channels],
        "inputs/m11-economics.json":auth["authorities"], "inputs/search-choices.json":plan.choices()})
    return docs


@research_operation
def run_m12(plan, *, planner, session, search_space_id, authority_root, output_root, audit_time):
    require(isinstance(plan, PortfolioResearchPlan) and not Path(output_root).exists(), "portfolio plan/new output root required")
    program, reg, join = start(plan, planner, session, search_space_id, audit_time)
    try:
        check(plan, session, program, reg, audit_time)
        auth = authenticate(plan, root=authority_root, references=reg["references"])
        exposure = expose(plan, auth, planner, session, audit_time)
        docs = documents(plan, auth)
        docs.update({"inputs/alpha-authority.json":reg["references"], "inputs/execution-plan.json":session.plan.to_record(), "inputs/study.json":session.study.to_record(),
            "audit/trial.json":replace(session.trial, status=TrialStatus.COMPLETED, completed_at_utc=audit_time).to_record(),
            "audit/contamination.json":exposure, "audit/search-lineage.json":dict(**join, code_identity=session.code_identity.to_record(), environment_identity=session.environment_identity.to_record())})
        root = Path(output_root)
        root.mkdir(parents=True, exist_ok=False)
        for name, doc in docs.items(): write_json(root/name, doc)
        manifest = dict(labels=LABELS, stage=docs["evidence/m12-evidence.json"]["stage"], portfolio_plan_id=plan.portfolio_research_plan_id,
            portfolio_policy_id=plan.spec.portfolio_construction_id, files=hashes(root, docs))
        manifest["m12_bundle_id"] = semantic_id("m12-bundle", manifest)
        write_json(root/"manifest.json", manifest)
        finish(planner, session, audit_time, bundle_id=manifest["m12_bundle_id"])
        return manifest
    except BaseException as exc:
        if session.trial.status.value == "RUNNING": finish(planner, session, audit_time, exc=exc)
        raise


@research_operation
def verify_m12_bundle(root, *, planner, authority_root):
    root = Path(root)
    manifest = json_record(root, "manifest.json")
    require(set(manifest) == {"labels", "stage", "portfolio_plan_id", "portfolio_policy_id", "files", "m12_bundle_id"} and
        tuple(manifest["labels"]) == LABELS and manifest["stage"] in {STAGE, INCOMPLETE} and manifest["m12_bundle_id"] ==
        semantic_id("m12-bundle", {k:v for k,v in manifest.items() if k != "m12_bundle_id"}), "portfolio manifest mismatch")
    members = load_verified_files(root, manifest["files"], complete=True)
    docs = {n:json.loads(data) for n,data in members.items()}
    plan = PortfolioResearchPlan.from_record(docs["inputs/portfolio-plan.json"])
    provenance = docs["audit/search-lineage.json"]
    trial = planner.trials.get(provenance["trial_id"])
    require(trial.status is TrialStatus.COMPLETED and trial.to_record() == docs["audit/trial.json"], "portfolio trial incomplete/substituted")
    program, reg = registration(planner, provenance["search_space_id"], provenance["execution_plan_id"])
    portfolio_search_audit(planner, provenance["search_space_id"])
    for key, name in (("plan", "inputs/portfolio-plan.json"), ("execution", "inputs/execution-plan.json"), ("study", "inputs/study.json"), ("references", "inputs/alpha-authority.json")):
        _same(reg[key], docs[name], "portfolio registered authority differs")
    session = GovernedStudySession(StudyExecutionPlan.from_record(reg["execution"]), StudyManifest.from_record(reg["study"]),
        planner.trials, planner.contamination, trial.code_identity, trial.environment_identity)
    validate_execution_plan_bindings(session.plan, study=session.study, assumptions=AssumptionManifest.from_record(reg["assumptions"]))
    check(plan, session, program, reg, trial.registered_at_utc)
    require(all(getattr(trial, k) == reg["study"][k] == reg["execution"][k] for k in ("study_id", "hypothesis_id", "feature_id", "dataset_snapshot_id")), "portfolio trial/study mismatch")
    require(provenance["runtime_code"] == runtime_code() and provenance["code_identity"] == trial.code_identity.to_record() and
        provenance["environment_identity"] == trial.environment_identity.to_record(), "portfolio code/environment changed")
    require(plan.portfolio_research_plan_id == manifest["portfolio_plan_id"] == provenance["portfolio_plan_id"] == provenance["submitted_plan_id"] and
        plan.spec.portfolio_construction_id == manifest["portfolio_policy_id"], "portfolio plan/spec mismatch")
    _same([e.payload for e in journal(planner, "attempts").records() if e.payload["trial_id"] == trial.trial_id],
        [{k:v for k,v in provenance.items() if k not in {"code_identity", "environment_identity"}}], "portfolio attempt join mismatch")
    results = [e.payload for e in journal(planner, "results").records() if e.payload["trial_id"] == trial.trial_id]
    require(len(results) == 1 and results[0]["status"] == "COMPLETED" and results[0]["bundle_id"] == manifest["m12_bundle_id"], "portfolio publication/result mismatch")
    auth = authenticate(plan, root=authority_root, references=reg["references"])
    exposure = docs["audit/contamination.json"]
    _same(exposure["factual_ids"], auth["factual_ids"], "portfolio factual ancestry changed")
    retained = [e.payload for e in planner.lineages.records() if e.payload["snapshot"]["dataset_snapshot_id"] == plan.evaluation_snapshot.dataset_snapshot_id]
    require(len(retained) == 1 and list(retained[0]["factual_ids"]) == auth["factual_ids"], "portfolio lineage missing")
    for name, path in (("lineage", planner.lineages.path), ("inspections", planner.contamination.journal.path)):
        anchor = exposure["authority_prefixes"][name]
        payload = read_bytes(path.parent, path.name)
        require(type(anchor["byte_size"]) is int and 0 < anchor["byte_size"] <= len(payload) and
            hashlib.sha256(payload[:anchor["byte_size"]]).hexdigest() == anchor["sha256"], "portfolio exposure prefix changed")
    inspections = planner.relevant_inspections([plan.evaluation_snapshot.dataset_snapshot_id])
    ids = {v.inspection_id for v in inspections}
    prior = {v.inspection_id for v in inspections if v.inspection_id != exposure["own_inspection_id"] and timestamp(v.inspected_at_utc) <= timestamp(trial.registered_at_utc)}
    require(exposure["own_inspection_id"] in ids and prior <= set(exposure["prior_inspection_ids"]) <= ids and
        exposure["contamination_class"] == ("PREVIOUSLY_SEEN" if exposure["prior_inspection_ids"] else "EXTERNAL_VALIDATION"), "portfolio contamination reset")
    expected = documents(plan, auth)
    expected.update({n:docs[n] for n in ("inputs/alpha-authority.json", "inputs/execution-plan.json", "inputs/study.json", "audit/trial.json", "audit/contamination.json", "audit/search-lineage.json")})
    require(set(expected) == set(docs) and manifest["stage"] == expected["evidence/m12-evidence.json"]["stage"], "portfolio publication inventory/stage mismatch")
    for name, doc in expected.items(): _same(doc, docs[name], "portfolio semantic replay failed: "+name)
    return manifest
