"""Session bindings and inspections use the existing Discovery ledgers."""
import hashlib

from backtest.alpha.combination.sources import inherit_exposure
from backtest.alpha.search.governance import _Entry
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile, StudyManifest, EvaluationUniverse, InspectionRecord
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.research.execution_plan import StudyExecutionPlan, CampaignManifest, validate_execution_plan_bindings
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.research.governance import GovernedStudySession
from backtest.replay.contracts import timestamp


def journal(planner):
    return AppendOnlyJournal(planner.root/"shadow-bindings.jsonl",record_type="m13-shadow-binding",identity_field="entry_id",loader=_Entry.from_record)


def record(planner, kind, **payload): return journal(planner).append(_Entry(kind=kind,payload=payload))


def entries(planner, kind, sid=None):
    return [e.payload for e in journal(planner).records() if e.kind==kind and (sid is None or e.payload.get("session_id")==sid)]


def snapshot(spec, body, start, end):
    data=canonical_json_bytes(body)
    return DatasetSnapshot(1,"M13 registered shadow contract/part","SYNTHETIC_SHADOW",sorted({o.symbol for o in spec.freeze.source.instruments}),
        sorted({o.venue for o in spec.freeze.source.instruments}),"SYNTHETIC",start,end,[DatasetSourceFile("shadow-authority.json",len(data),hashlib.sha256(data).hexdigest())],
        "M13_SHADOW_V1",1,None,start)


def study_session(spec,planner,audit_time):
    parent=spec.freeze.upstream["portfolio_plan"]
    snap=snapshot(spec,spec.to_record(),spec.freeze.shadow_start_time,spec.planned_end)
    # Study hypothesis is inherited; the complete prospective plan is in both
    # split and execution identities, without inventing a second trial system.
    hypothesis=spec.freeze.upstream["binding"]["hypothesis_id"]
    binding=dict(shadow_session_id=spec.shadow_session_id,shadow_freeze_id=spec.freeze.shadow_freeze_id)
    study=StudyManifest(1,hypothesis,parent["target_feature_id"],snap.dataset_snapshot_id,"M13_SHADOW",EvaluationUniverse(snap.symbols,snap.venues,snap.start_time,snap.end_time),
        binding,(),("REGISTERED_MODEL_HORIZONS",),{"method":"DESCRIPTIVE_ONLY"},"ZERO_RETURN",audit_time)
    assumptions=AssumptionManifest.from_record(spec.freeze.upstream["binding"]["assumptions"])
    plan=StudyExecutionPlan(1,study.study_id,study.hypothesis_id,study.feature_id,study.dataset_snapshot_id,assumptions.assumption_manifest_id,"AVAILABLE_TIME",
        [{"kind":"FROZEN_MODEL_OUTCOME_CONTRACT","shadow_session_id":spec.shadow_session_id}],binding,binding,{},{},{},{},{},"M13_SHADOW_V1",731)
    validate_execution_plan_bindings(plan,study=study,assumptions=assumptions)
    session=GovernedStudySession(plan,study,planner.trials,planner.contamination,spec.freeze.code_identity,spec.freeze.environment_identity)
    return session,snap


def registration(planner,sid):
    rows=entries(planner,"REGISTER",sid)
    require(len(rows)==1,"shadow session is not uniquely registered")
    return rows[0]


def register_inventory(specs,planner,auths,audit_time):
    require(1<=len(specs)<=16 and len({s.shadow_session_id for s in specs})==len(specs),"bounded explicit shadow campaign inventory")
    require(len(entries(planner,"REGISTER"))+len(specs)<=32,"shadow session capacity")
    for auth in auths: inherit_exposure(planner,auth)
    prior={i.inspection_id for i in planner.contamination.records()}
    existing=entries(planner,"REGISTER")
    for spec in specs:
        require(prior<=set(spec.prior_inspection_ids) and set(spec.prior_inspection_ids)<=prior,"successor/known research exposure omitted")
        require(not any(r["session_id"]==spec.shadow_session_id for r in existing),"registered shadow identity cannot restart as a clean attempt")
        require(all(timestamp(i.inspected_at_utc)<=timestamp(audit_time) for i in planner.contamination.records()),"shadow registration backdates inspection")
        if existing:
            require(spec.parent_session_id in {r["session_id"] for r in existing},"post-registration extension requires explicit successor lineage")
            commits=entries(planner,"COMMIT")
            require(not commits or spec.freeze.freeze_information_cutoff>=max(r["watermark"] for r in commits),"successor clean clock predates inspected shadow facts")
    planned=[study_session(s,planner,audit_time) for s in specs]
    campaign=CampaignManifest(1,"M13 frozen shadow inventory","M13_SHADOW_V1",tuple(sorted(s.plan.execution_plan_id for s,_ in planned)),
        {"method":"DESCRIPTIVE_ONLY","attempts_per_variant":1},audit_time,"REGISTERED")
    inventory=campaign.campaign_id
    record(planner,"INVENTORY",campaign_id=inventory,campaign=campaign.to_record(),sessions=sorted(s.shadow_session_id for s in specs),selection="ALL_REGISTERED_NO_OPTIMIZER")
    registrations=[]
    for spec,(session,snap) in zip(specs,planned):
        planner._lineage(snap,[spec.freeze.source.shadow_source_id])
        session.register_and_start(registered_at_utc=audit_time,started_at_utc=audit_time)
        r=dict(session_id=spec.shadow_session_id,campaign_id=inventory,spec=spec.to_record(),study=session.study.to_record(),execution_plan=session.plan.to_record(),
            trial_id=session.trial.trial_id,contract_snapshot=snap.to_record(),audit_time=audit_time)
        record(planner,"REGISTER",**r); registrations.append(r)
    return registrations


def inspect_shadow(spec,planner,source_docs,*,audit_time,summary_id):
    require(bool(source_docs),"no published shadow evidence to inspect")
    start,end=spec.freeze.shadow_start_time,source_docs[-1]["end"]
    snap=snapshot(spec,[d["snapshot_id"] for d in source_docs],start,end)
    from backtest.alpha.economics.sources import event_from_record
    facts=sorted({event_from_record(e).factual_id for d in source_docs for e in d["events"]}) or [spec.freeze.source.shadow_source_id]
    planner._lineage(snap,facts)
    reg=registration(planner,spec.shadow_session_id)
    inspection=planner.contamination.record(InspectionRecord(schema_version=1,dataset_snapshot_id=snap.dataset_snapshot_id,start_time=start,end_time=end,
        scope_family="M13_SHADOW:"+spec.shadow_session_id,inspection_type="SUMMARY_STATISTICS",inspected_at_utc=audit_time,
        hypothesis_id=reg["study"]["hypothesis_id"],feature_id=reg["study"]["feature_id"],study_id=reg["study"]["study_id"]))
    record(planner,"INSPECTION",session_id=spec.shadow_session_id,inspection_id=inspection.inspection_id,summary_id=summary_id,snapshot_id=snap.dataset_snapshot_id)
    return inspection
