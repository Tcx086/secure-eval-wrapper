"""Explicit economics choice vectors; existing Discovery ledgers own attempts."""
from backtest.alpha.architecture import SearchSpaceSpec
from backtest.alpha.combination.sources import inherit_exposure
from backtest.alpha.diagnostics.artifacts import _same, _anchors
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import _Entry
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.research.execution_plan import validate_execution_plan_bindings
from backtest.discovery.research.multiple_testing import summarize_multiple_testing
from backtest.discovery.validation import DiscoveryValidationError
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import EconomicsResearchPlan
from .sources import authenticate


def journal(planner, name):
    return AppendOnlyJournal(planner.root/("economics-"+name+".jsonl"), record_type="m11-"+name, identity_field="entry_id", loader=_Entry.from_record)


def _session(plan, session):
    require(session.plan.result_policy_version == "M11_ECONOMICS_V1" and session.plan.research_clock.value == "AVAILABLE_TIME" and
        session.study.feature_id == plan.target_feature_id and session.study.dataset_snapshot_id == plan.evaluation_snapshot.dataset_snapshot_id and
        session.plan.random_seed == 731, "economics study/execution semantics mismatch")
    _same(session.plan.binning_spec, {"economics_plan_id":plan.economics_research_plan_id}, "economics preregistration mismatch")
    _same(session.plan.split_spec, session.study.planned_split_policy, "economics study split substitution")
    _same(session.plan.split_spec, {"economics_plan_id":plan.economics_research_plan_id}, "economics split substitution")
    _same(session.plan.quality_eligibility, plan.spec.feasibility.to_record(), "economics quality substitution")
    _same(session.plan.outcome_specs, [{"kind":"M11_ORIGINAL_HORIZON_REALIZED_EDGE", "horizon_seconds":plan.spec.horizon_seconds,
        "information_cutoff":plan.information_cutoff}], "economics outcome semantics substitution")


def register_economics_search(planner, space, registrations, *, authority_root):
    space = SearchSpaceSpec.from_record(space.to_record())
    require(1 <= len(registrations) <= 32 and len(journal(planner, "programs").records()) < 32 and set(registrations) == set(space.variants), "economics campaign inventory/capacity")
    budget = space.campaign.multiple_testing_policy
    require(set(budget) == {"method", "attempts_per_variant"} and budget["method"] == "DESCRIPTIVE_ONLY" and
        type(budget["attempts_per_variant"]) is int and 1 <= budget["attempts_per_variant"] <= 4, "bounded descriptive economics budget required")
    records = {}
    for pid, (plan, session, assumptions, references) in sorted(registrations.items()):
        _same(plan.choices(), space.variants[pid], "economics differs from preregistered choices")
        require(session.trial is None and session.trial_ledger is planner.trials and session.contamination_ledger is planner.contamination, "shared official ledgers required")
        validate_execution_plan_bindings(session.plan, study=session.study, assumptions=assumptions)
        _session(plan, session)
        require(pid == session.plan.execution_plan_id and timestamp(session.study.created_at_utc) <= timestamp(space.created_at_utc), "economics backdated execution registration")
        auth = authenticate(plan, root=authority_root, references=references)
        inherit_exposure(planner, auth)
        planner._lineage(plan.evaluation_snapshot, auth["factual_ids"])
        records[pid] = dict(plan=plan.to_record(), study=session.study.to_record(), execution=session.plan.to_record(), assumptions=assumptions.to_record(), references=references)
    prior = planner.relevant_inspections([v[0].evaluation_snapshot.dataset_snapshot_id for v in registrations.values()])
    require({v.inspection_id for v in prior} <= set(space.prior_inspection_ids) <= {v.inspection_id for v in planner.contamination.records()}, "known economics exposure must be disclosed")
    require(all(timestamp(v.inspected_at_utc) <= timestamp(space.created_at_utc) for v in prior), "economics registration backdates exposure")
    previous = {e.payload["space"]["search_space_id"]:e.payload for e in journal(planner, "programs").records()}
    exposed = {v.study_id for v in prior}
    families = {v["space"]["campaign"]["family"] for v in previous.values() if exposed & {r["study"]["study_id"] for r in v["registrations"].values()}}
    require(not families or families == {space.campaign.family}, "economics family reset after exposure prohibited")
    family = {sid for sid,v in previous.items() if v["space"]["campaign"]["family"] == space.campaign.family}
    require(not family or space.parent_search_space_id in family, "economics expansion requires explicit parent")
    if space.parent_search_space_id:
        require(space.parent_search_space_id in previous and set(previous[space.parent_search_space_id]["space"]["prior_inspection_ids"]) <= set(space.prior_inspection_ids), "economics ancestry omitted")
    return journal(planner, "programs").append(_Entry(kind="ECONOMICS_SEARCH", payload=dict(space=space.to_record(), registrations=records)))


def registration(planner, sid, pid):
    values = [e.payload for e in journal(planner, "programs").records() if e.payload["space"]["search_space_id"] == sid]
    require(len(values) == 1 and pid in values[0]["registrations"], "unregistered economics attempt")
    return values[0], values[0]["registrations"][pid]


def start(plan, planner, session, search_space_id, audit_time):
    program, reg = registration(planner, search_space_id, session.plan.execution_plan_id)
    attempts = journal(planner, "attempts").records()
    require(len(attempts) < 128 and sum(e.payload["search_space_id"] == search_space_id and e.payload["execution_plan_id"] == session.plan.execution_plan_id for e in attempts) <
        program["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"], "economics attempt budget exhausted")
    require(session.trial is None and session.trial_ledger is planner.trials and session.contamination_ledger is planner.contamination, "shared official ledgers required")
    session.register_and_start(registered_at_utc=audit_time, started_at_utc=audit_time)
    join = dict(trial_id=session.trial.trial_id, execution_plan_id=session.plan.execution_plan_id, search_space_id=search_space_id,
        economics_plan_id=reg["plan"]["economics_research_plan_id"], submitted_plan_id=plan.economics_research_plan_id, runtime_code=runtime_code())
    journal(planner, "attempts").append(_Entry(kind="ECONOMICS_ATTEMPT", payload=join))
    return program, reg, join


def check(plan, session, program, reg, audit_time):
    _same(plan.to_record(), reg["plan"], "economics changed registered plan")
    _same(session.plan.to_record(), reg["execution"], "economics execution substitution")
    _same(session.study.to_record(), reg["study"], "economics study substitution")
    _session(plan, session)
    require(timestamp(audit_time) >= timestamp(program["space"]["created_at_utc"]), "economics backdated attempt")


def expose(plan, auth, planner, session, audit_time):
    inherit_exposure(planner, auth)
    planner._lineage(plan.evaluation_snapshot, auth["factual_ids"])
    prior = planner.relevant_inspections([plan.evaluation_snapshot.dataset_snapshot_id])
    require(all(timestamp(v.inspected_at_utc) <= timestamp(audit_time) for v in prior), "economics attempt backdates inspection")
    snapshot = plan.evaluation_snapshot
    inspection = session.record_exposure(inspection_type="FORWARD_RETURN_RESULTS", start_time=snapshot.start_time, end_time=snapshot.end_time,
        inspected_at_utc=audit_time, scope_family="M11_ECONOMICS")
    return dict(factual_ids=auth["factual_ids"], prior_inspection_ids=sorted(v.inspection_id for v in prior), own_inspection_id=inspection.inspection_id,
        contamination_class="PREVIOUSLY_SEEN" if prior else "EXTERNAL_VALIDATION", authority_prefixes=_anchors(planner))


def finish(planner, session, audit_time, *, bundle_id=None, exc=None):
    if exc is None: session.complete(completed_at_utc=audit_time)
    else:
        status = "INVALID" if isinstance(exc, (DiscoveryValidationError, ValueError, TypeError, KeyError, OverflowError)) else "ABORTED"
        session.terminate(status=status, occurred_at_utc=audit_time)
    journal(planner, "results").append(_Entry(kind="ECONOMICS_RESULT", payload=dict(trial_id=session.trial.trial_id, status=session.trial.status.value,
        bundle_id=bundle_id, reason=None if exc is None else type(exc).__name__+": "+str(exc))))


def economics_search_audit(planner, search_space_id):
    programs = {e.payload["space"]["search_space_id"]:e.payload for e in journal(planner, "programs").records()}
    require(search_space_id in programs, "unknown economics campaign")
    family = programs[search_space_id]["space"]["campaign"]["family"]
    members = {k:v for k,v in programs.items() if v["space"]["campaign"]["family"] == family}
    for p in members.values():
        space = SearchSpaceSpec.from_record(p["space"])
        require(set(space.variants) == set(p["registrations"]), "economics registered inventory changed")
        for pid,reg in p["registrations"].items(): _same(EconomicsResearchPlan.from_record(reg["plan"]).choices(), space.variants[pid], "economics choices changed")
    attempts = [e.payload for e in journal(planner, "attempts").records() if e.payload["search_space_id"] in members]
    terminals = [e.payload for e in journal(planner, "results").records()]
    results = {v["trial_id"]:v for v in terminals}
    require(len(results) == len(terminals) and len({a["trial_id"] for a in attempts}) == len(attempts), "duplicate economics trial/result")
    studies = {r["study"]["study_id"] for p in members.values() for r in p["registrations"].values()}
    require({t.trial_id for t in planner.trials.records() if t.study_id in studies} == {a["trial_id"] for a in attempts}, "unaccounted economics trial")
    records = []
    for a in attempts:
        trial = planner.trials.get(a["trial_id"])
        program = members[a["search_space_id"]]
        reg = program["registrations"][a["execution_plan_id"]]
        require(trial.study_id == reg["study"]["study_id"] and a["economics_plan_id"] == reg["plan"]["economics_research_plan_id"], "economics trial registration mismatch")
        require(sum(v["search_space_id"] == a["search_space_id"] and v["execution_plan_id"] == a["execution_plan_id"] for v in attempts) <=
            program["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"], "economics retained budget exceeded")
        terminal = results.get(trial.trial_id)
        require(trial.status.value in {"REGISTERED", "RUNNING"} or terminal is not None and terminal["status"] == trial.status.value, "economics terminal result missing")
        records.append(dict(**a, status=trial.status.value, result=terminal))
    slots = sum(len(v["registrations"])*v["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"] for v in members.values())
    return dict(family=family, registered_variants=[dict(search_space_id=sid, execution_plan_id=pid, choices=EconomicsResearchPlan.from_record(v["plan"]).choices(),
        executed=any(a["search_space_id"] == sid and a["execution_plan_id"] == pid for a in attempts)) for sid,p in sorted(members.items()) for pid,v in sorted(p["registrations"].items())],
        attempts=records, attempt_slots=slots, multiplicity=summarize_multiple_testing(registered_studies=slots, p_values=[None for _ in attempts]).to_record(),
        selection="ALL_REGISTERED_VARIANTS_NO_BEST_HELPER", p_values=None)
