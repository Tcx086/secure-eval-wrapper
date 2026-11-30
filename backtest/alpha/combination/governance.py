"""Additive combination SearchSpace binding; Discovery still owns every trial."""
from dataclasses import replace

from backtest.alpha.architecture import SearchSpaceSpec
from backtest.alpha.diagnostics.artifacts import _same,_anchors
from backtest.alpha.search.governance import _Entry
from backtest.alpha.search.contracts import require
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.research.execution_plan import validate_execution_plan_bindings
from backtest.discovery.research.multiple_testing import summarize_multiple_testing
from backtest.discovery.models import TrialStatus
from backtest.discovery.validation import DiscoveryValidationError
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import CombinationFitPlan,CombinationResearchPlan,CombinationSearchVariant
from .sources import authenticate_sources,inherit_exposure,lineage


def journal(planner,name):
    return AppendOnlyJournal(planner.root/("combination-"+name+".jsonl"),record_type="m10-"+name,identity_field="entry_id",loader=_Entry.from_record)


def plan_id(plan): return getattr(plan,plan._id_field)


def snapshot(plan): return plan.training_snapshot if isinstance(plan,CombinationFitPlan) else plan.evaluation_snapshot


def _session(plan,session,variant):
    require(session.plan.result_policy_version=="M10_"+variant.phase+"_V1" and session.plan.research_clock.value=="AVAILABLE_TIME" and
        session.study.feature_id==plan.target_feature_id and session.study.dataset_snapshot_id==snapshot(plan).dataset_snapshot_id and
        session.plan.random_seed==plan.spec.random_seed,"combination study/execution semantics mismatch")
    _same(session.plan.binning_spec,{"combination_plan_id":plan_id(plan)},"combination plan must be preregistered")
    _same(session.plan.outcome_specs,[plan.outcome_spec.to_record()],"combination outcome substitution")
    _same(session.plan.split_spec,session.study.planned_split_policy,"combination study split substitution")
    _same(session.plan.split_spec,{"combination_plan_id":plan_id(plan),"phase":variant.phase},"combination split registration mismatch")
    _same(session.plan.quality_eligibility,plan.spec.input_policy.to_record(),"combination eligibility substitution")


def register_combination_search(planner,space,registrations,*,authority_root):
    """Only explicitly enumerated variants execute; no Cartesian expansion."""
    space=SearchSpaceSpec.from_record(space.to_record())
    require(1<=len(registrations)<=32 and len(journal(planner,"programs").records())<32 and set(registrations)==set(space.variants),"combination campaign inventory/capacity")
    budget=space.campaign.multiple_testing_policy
    require(set(budget)=={"method","attempts_per_variant"} and budget["method"]=="DESCRIPTIVE_ONLY" and type(budget["attempts_per_variant"]) is int and 1<=budget["attempts_per_variant"]<=4,"bounded descriptive combination budget required")
    records={}
    # Reuse verified identical sources within registration, never across calls.
    verified={}
    for pid,(plan,session,assumptions,rows,outcomes,refs,m9refs) in sorted(registrations.items()):
        variant=CombinationSearchVariant(spec=plan.spec,phase="FIT" if isinstance(plan,CombinationFitPlan) else "APPLY",plan_id=plan_id(plan))
        _same(variant.choices(),space.variants[pid],"variant differs from registered choice vector")
        require(session.trial is None and session.trial_ledger is planner.trials and session.contamination_ledger is planner.contamination,"shared official ledgers required")
        validate_execution_plan_bindings(session.plan,study=session.study,assumptions=assumptions)
        _session(plan,session,variant)
        require(pid==session.plan.execution_plan_id and timestamp(session.study.created_at_utc)<=timestamp(space.created_at_utc),"combination execution/backdated registration mismatch")
        from backtest.discovery.identity import canonical_sha256
        key=canonical_sha256(dict(channels=[c.to_record() for c in plan.spec.channels],eligibility=plan.spec.eligibility.to_record(),refs=refs,m9refs=m9refs))
        if key not in verified: verified[key]=authenticate_sources(plan.spec,root=authority_root,source_references=refs,m9_references=m9refs)
        auth=verified[key]
        inherit_exposure(planner,auth)
        from .training import validate_inputs
        validate_inputs(plan,rows,outcomes,auth,validate_labels=False)
        planner._lineage(snapshot(plan),lineage(auth,rows,outcomes))
        records[pid]=dict(plan=plan.to_record(),variant=variant.to_record(),study=session.study.to_record(),execution=session.plan.to_record(),
            assumptions=assumptions.to_record(),source_references=refs,m9_references=m9refs)
    prior=planner.relevant_inspections([snapshot(v[0]).dataset_snapshot_id for v in registrations.values()])
    require({v.inspection_id for v in prior}<=set(space.prior_inspection_ids)<={v.inspection_id for v in planner.contamination.records()},"known combination exposure must be disclosed")
    require(all(timestamp(v.inspected_at_utc)<=timestamp(space.created_at_utc) for v in prior),"combination registration backdates exposure")
    previous={e.payload["space"]["search_space_id"]:e.payload for e in journal(planner,"programs").records()}
    exposed={v.study_id for v in prior}
    families={v["space"]["campaign"]["family"] for v in previous.values() if exposed & {r["study"]["study_id"] for r in v["registrations"].values()}}
    require(not families or families=={space.campaign.family},"combination family reset after exposure prohibited")
    family={sid for sid,v in previous.items() if v["space"]["campaign"]["family"]==space.campaign.family}
    require(not family or space.parent_search_space_id in family,"combination expansion needs explicit parent")
    if space.parent_search_space_id:
        require(space.parent_search_space_id in previous,"unknown combination search parent")
        require(set(previous[space.parent_search_space_id]["space"]["prior_inspection_ids"])<=set(space.prior_inspection_ids),"combination ancestry exposure omitted")
    return journal(planner,"programs").append(_Entry(kind="COMBINATION_SEARCH",payload=dict(space=space.to_record(),registrations=records)))


def registration(planner,sid,pid):
    values=[e.payload for e in journal(planner,"programs").records() if e.payload["space"]["search_space_id"]==sid]
    require(len(values)==1 and pid in values[0]["registrations"],"unregistered combination attempt")
    return values[0],values[0]["registrations"][pid]


def start_attempt(plan,*,planner,session,search_space_id,audit_time,fit_bundle_id=None):
    program,reg=registration(planner,search_space_id,session.plan.execution_plan_id)
    attempts=journal(planner,"attempts").records()
    require(len(attempts)<128 and sum(e.payload["search_space_id"]==search_space_id and e.payload["execution_plan_id"]==session.plan.execution_plan_id for e in attempts)<program["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"],"combination attempt budget exhausted")
    require(session.trial is None and session.trial_ledger is planner.trials and session.contamination_ledger is planner.contamination,"shared official ledgers required")
    session.register_and_start(registered_at_utc=audit_time,started_at_utc=audit_time)
    payload=dict(trial_id=session.trial.trial_id,execution_plan_id=session.plan.execution_plan_id,search_space_id=search_space_id,
        combination_plan_id=plan_id(plan),variant_id=reg["variant"]["combination_search_variant_id"],runtime_code=runtime_code(),fit_bundle_id=fit_bundle_id)
    journal(planner,"attempts").append(_Entry(kind="COMBINATION_ATTEMPT",payload=payload))
    return program,reg,payload


def check_attempt(plan,session,reg,program,audit_time):
    _same(plan.to_record(),reg["plan"],"combination changed registered plan")
    _same(session.plan.to_record(),reg["execution"],"combination execution substitution")
    _same(session.study.to_record(),reg["study"],"combination study substitution")
    _session(plan,session,CombinationSearchVariant.from_record(reg["variant"]))
    require(timestamp(audit_time)>=timestamp(program["space"]["created_at_utc"]),"combination attempt backdates registration")


def expose(plan,auth,rows,outcomes,planner,session,audit_time):
    inherit_exposure(planner,auth)
    facts=lineage(auth,rows,outcomes)
    planner._lineage(snapshot(plan),facts)
    prior=planner.relevant_inspections([snapshot(plan).dataset_snapshot_id])
    require(all(timestamp(v.inspected_at_utc)<=timestamp(audit_time) for v in prior),"combination attempt backdates exposure")
    inspection=session.record_exposure(inspection_type="FORWARD_RETURN_RESULTS",start_time=snapshot(plan).start_time,end_time=snapshot(plan).end_time,
        inspected_at_utc=audit_time,scope_family="M10_COMBINATION")
    return dict(factual_ids=facts,prior_inspection_ids=sorted(v.inspection_id for v in prior),own_inspection_id=inspection.inspection_id,
        contamination_class="PREVIOUSLY_SEEN" if prior else "EXTERNAL_VALIDATION",authority_prefixes=_anchors(planner))


def finish(planner,session,*,audit_time,bundle_id=None,exc=None):
    if exc is None: session.complete(completed_at_utc=audit_time)
    else:
        status="INVALID" if isinstance(exc,(DiscoveryValidationError,ValueError,TypeError,KeyError,OverflowError)) else "ABORTED"
        session.terminate(status=status,occurred_at_utc=audit_time)
    journal(planner,"results").append(_Entry(kind="COMBINATION_RESULT",payload=dict(trial_id=session.trial.trial_id,status=session.trial.status.value,
        bundle_id=bundle_id,reason=None if exc is None else type(exc).__name__+": "+str(exc))))


def search_audit(planner,search_space_id):
    programs={e.payload["space"]["search_space_id"]:e.payload for e in journal(planner,"programs").records()}
    require(search_space_id in programs,"unknown combination campaign")
    family=programs[search_space_id]["space"]["campaign"]["family"]
    members={k:v for k,v in programs.items() if v["space"]["campaign"]["family"]==family}
    for program in members.values():
        space=SearchSpaceSpec.from_record(program["space"])
        require(set(space.variants)==set(program["registrations"]),"combination registered inventory changed")
        for pid,reg in program["registrations"].items():
            variant=CombinationSearchVariant.from_record(reg["variant"])
            _same(variant.choices(),space.variants[pid],"combination search choices changed")
    attempts=[e.payload for e in journal(planner,"attempts").records() if e.payload["search_space_id"] in members]
    terminals=[e.payload for e in journal(planner,"results").records()]
    results={v["trial_id"]:v for v in terminals}
    require(len(results)==len(terminals) and len({a["trial_id"] for a in attempts})==len(attempts),"duplicate combination trial/result join")
    studies={r["study"]["study_id"] for p in members.values() for r in p["registrations"].values()}
    require({t.trial_id for t in planner.trials.records() if t.study_id in studies}=={a["trial_id"] for a in attempts},"unaccounted combination trial")
    records=[]
    for row in attempts:
        trial=planner.trials.get(row["trial_id"])
        program=members[row["search_space_id"]]
        reg=program["registrations"][row["execution_plan_id"]]
        require(trial.study_id==reg["study"]["study_id"] and row["variant_id"]==reg["variant"]["combination_search_variant_id"],"combination trial registration mismatch")
        count=sum(a["search_space_id"]==row["search_space_id"] and a["execution_plan_id"]==row["execution_plan_id"] for a in attempts)
        require(count<=program["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"],"combination retained budget exceeded")
        terminal=results.get(trial.trial_id)
        require(trial.status.value in {"REGISTERED","RUNNING"} or terminal is not None and terminal["status"]==trial.status.value,"combination terminal result missing")
        records.append(dict(**row,status=trial.status.value,result=terminal))
    slots=sum(len(v["registrations"])*v["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"] for v in members.values())
    multiplicity=summarize_multiple_testing(registered_studies=slots,p_values=[None for _ in attempts]).to_record()
    return dict(family=family,registered_variants=[dict(search_space_id=sid,execution_plan_id=pid,variant=v["variant"],
        executed=any(a["search_space_id"]==sid and a["execution_plan_id"]==pid for a in attempts)) for sid,p in sorted(members.items()) for pid,v in sorted(p["registrations"].items())],
        attempts=records,multiplicity=multiplicity,attempt_slots=slots,selection="ALL_REGISTERED_VARIANTS_NO_BEST_HELPER",p_values=None)
