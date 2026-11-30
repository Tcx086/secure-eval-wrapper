"""Append-only batches, manifest-last recovery and full semantic replay."""
import json
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.evidence.storage import hashes, json_record, write_json, verify_files, load_verified_files
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes, canonical_sha256, semantic_id
from backtest.discovery.validation import DiscoveryValidationError
from backtest.discovery.research.execution_plan import CampaignManifest
from backtest.replay.contracts import timestamp
from .contracts import ShadowSessionSpec, ShadowBatch, ShadowCheckpoint, LABELS
from .authority import authenticate_freeze, expression_admission
from .governance import entries, record, registration, register_inventory, snapshot, inspect_shadow, study_session
from .source import source_document, verify_source
from .pipeline import Pipeline, LAYERS, available, retime_portfolio
from .evaluation import evaluate


def _same(a,b,message): require(canonical_json_bytes(a)==canonical_json_bytes(b),message)


def _session(root,planner):
    doc=json_record(root,"registration.json")
    spec=ShadowSessionSpec.from_record(doc["spec"])
    _same(doc,registration(planner,spec.shadow_session_id),"shadow registration bytes differ from journal")
    trial=planner.trials.get(doc["trial_id"])
    require(trial.study_id==doc["study"]["study_id"] and trial.code_identity==spec.freeze.code_identity and trial.environment_identity==spec.freeze.environment_identity,"shadow trial/code/environment substitution")
    expected,snap=study_session(spec,planner,doc["audit_time"])
    _same(expected.study.to_record(),doc["study"],"shadow study substitution")
    _same(expected.plan.to_record(),doc["execution_plan"],"shadow execution plan substitution")
    _same(snap.to_record(),doc["contract_snapshot"],"shadow source contract substitution")
    inventory=[r for r in entries(planner,"INVENTORY") if r["campaign_id"]==doc["campaign_id"]]
    require(len(inventory)==1 and spec.shadow_session_id in inventory[0]["sessions"] and set(inventory[0]["sessions"])==
        {r["session_id"] for r in entries(planner,"REGISTER") if r["campaign_id"]==doc["campaign_id"]},"shadow campaign inventory omitted")
    campaign=CampaignManifest.from_record(inventory[0]["campaign"])
    require(campaign.campaign_id==doc["campaign_id"] and set(campaign.study_execution_plan_ids)==
        {r["execution_plan"]["execution_plan_id"] for r in entries(planner,"REGISTER") if r["campaign_id"]==doc["campaign_id"]},"shadow campaign plan inventory changed")
    return spec,doc,trial


def _clock(reg,trial,audit_time):
    require(timestamp(audit_time)>=timestamp(trial.started_at_utc or reg["audit_time"]),"backdated shadow lifecycle event")


@research_operation
def register_shadow(specs, *, planner, authority_root, output_root, audit_time):
    root=Path(output_root)
    require(not root.exists(),"shadow campaign output cannot overwrite")
    specs=tuple(ShadowSessionSpec.from_record(s.to_record()) for s in specs)
    auths=[authenticate_freeze(s.freeze,authority_root) for s in specs]
    for s in specs: retime_portfolio(s)  # validate all future timers before lifecycle writes
    regs=register_inventory(specs,planner,auths,audit_time)
    root.mkdir(parents=True,exist_ok=False)
    paths={}
    for n,reg in enumerate(regs):
        directory=root/f"session-{n:02d}"
        write_json(directory/"registration.json",reg)
        paths[reg["session_id"]]=directory
    write_json(root/"inventory.json",dict(sessions={sid:p.name for sid,p in paths.items()},labels=LABELS))
    return paths


def _published(root,planner,spec):
    commits=entries(planner,"COMMIT",spec.shadow_session_id)
    require(len(commits)<=128,"shadow batch capacity")
    results=[]; prior=None; watermark=spec.freeze.shadow_start_time
    for n,c in enumerate(commits):
        require(c["sequence"]==n and c["prior_batch_id"]==prior,"reordered/missing shadow batch journal")
        directory=Path(root)/"batches"/f"{n:03d}"
        manifest=json_record(directory,"manifest.json")
        require(set(manifest)=={"batch","files","bundle_id"},"batch manifest schema")
        batch=ShadowBatch.from_record(manifest["batch"])
        require(manifest["bundle_id"]==semantic_id("shadow-batch-bundle",{k:v for k,v in manifest.items() if k!="bundle_id"})==c["bundle_id"] and
            batch.record_id==c["batch_id"] and batch.payload["prior_batch_id"]==prior and batch.payload["prior_watermark"]==watermark and
            batch.payload["session_id"]==spec.shadow_session_id and batch.payload["freeze_id"]==spec.freeze.shadow_freeze_id,"batch chain/hash/session substitution")
        members=load_verified_files(directory,manifest["files"],complete=True)
        docs={k:json.loads(data) for k,data in members.items()}
        watermark=batch.payload["watermark"]
        require(watermark>batch.payload["prior_watermark"] and watermark==c["watermark"],"watermark regressed")
        prior=batch.record_id
        results.append((manifest,docs))
    return results


def _source_history(spec,published):
    events=[]; seen=set(); prior=None; watermark=spec.freeze.shadow_start_time; sources=[]
    for _,docs in published:
        doc=docs["source.json"]
        rows=verify_source(spec,doc,prior,watermark)
        require(not seen & {e.factual_id for e in rows},"factual identities reused across snapshots")
        events.extend(rows); seen.update(e.factual_id for e in rows)
        prior=doc["snapshot_id"]; watermark=doc["end"]; sources.append(doc)
    return events,sources,watermark


def _documents(spec,root,events,source,prior_published,*,admissions=None):
    current,outcomes=Pipeline(spec,root,events,source["end"],admissions=admissions).run()
    prior=source["start"]
    docs={"source.json":source}
    for key in LAYERS:
        old=[r for _,d in prior_published for r in d[key+".json"]]
        _same(old,[r for r in current[key] if available(r)<prior],"late fact rewrote frozen "+key)
        docs[key+".json"]=[r for r in current[key] if available(r)>=prior]
    previous={r["prediction_id"]:r for _,d in prior_published for r in d["outcomes.json"]}
    changes=[]
    for r in outcomes:
        old=previous.get(r["prediction_id"])
        if old and old["status"]!="PENDING_MATURITY": _same(old,r,"mature outcome rewritten")
        if old!=r: changes.append(r)
    docs["outcomes.json"]=changes
    terminal=[r for r in outcomes if r["status"]!="PENDING_MATURITY"]
    pending=[r for r in outcomes if r["status"]=="PENDING_MATURITY"]
    checkpoint=ShadowCheckpoint(payload=dict(session_id=spec.shadow_session_id,factual_processed_watermark=source["end"],
        expression_watermark=max((r["available_time"] for r in current["predictions"]),default=None),
        outcome_maturity_watermark=max((r["maturity_time"] for r in terminal),default=None),
        pending_outcome_ids=[r["outcome_id"] for r in pending],semantic_state_sha256=canonical_sha256(dict(outputs=current,outcomes=outcomes)),
        reconstruction="M3_REPLAY_FROM_ANCHOR",watermark_semantics="EXCLUSIVE_FACTS_SEPARATE_PUBLICATION_AND_TARGET_MATURITY"))
    docs["checkpoint.json"]=checkpoint.to_record()
    docs["quality.json"]=dict(gaps=[v for v in source["coverage"] if v["status"]!="CAPTURED"],
        missingness={key:dict(total=len(rows),missing=sum(r.get("value") is None for r in rows)) for key,rows in current.items() if key in {"factors","predictions","raw_alpha","signals","combined_alpha"}},
        rejected_desires=[r for r in docs["desired_exposure.json"] if r["payload"]["missing_reason"]!="AVAILABLE"],
        degraded_event_ids=[e.event_id for e in events if prior<=e.available_time<source["end"] and e.quality.value!="HEALTHY"])
    docs["evaluation.json"]=evaluate(spec,current,outcomes,source["end"])
    return docs,current,outcomes


def _write_recoverable(directory,docs):
    # ponytail: bounded single-writer batches; a distributed writer needs a lease.
    # Exclusive existing bytes can be recovered, never replaced after a crash.
    for name,doc in docs.items():
        p=directory/name
        if p.exists(): require(p.read_bytes()==canonical_json_bytes(doc)+b"\n","partial batch bytes disagree with deterministic recovery")
        else: write_json(p,doc)


def _batch(spec,source,sequence,prior,docs):
    return ShadowBatch(payload=dict(session_id=spec.shadow_session_id,freeze_id=spec.freeze.shadow_freeze_id,sequence=sequence,prior_batch_id=prior,
        prior_watermark=source["start"],watermark=source["end"],snapshot_id=source["snapshot_id"],checkpoint_id=docs["checkpoint.json"]["record_id"],
        observation_digests={k:canonical_sha256(docs[k+".json"]) for k in LAYERS},mature_outcome_ids=[r["outcome_id"] for r in docs["outcomes.json"] if r["status"]!="PENDING_MATURITY"],
        drift_id=docs["evaluation.json"]["drift"]["record_id"],quality_sha256=canonical_sha256(docs["quality.json"])))


@research_operation
def append_shadow_batch(root, *, planner, authority_root, watermark, audit_time, events=None, coverage=None):
    root=Path(root); spec,reg,trial=_session(root,planner)
    require(trial.status.value=="RUNNING" and not (root/"manifest.json").exists(),"closed shadow session")
    _clock(reg,trial,audit_time)
    try:
        auth=authenticate_freeze(spec.freeze,authority_root)
        published=_published(root,planner,spec)
        history,sources,start=_source_history(spec,published)
        source=source_document(spec,start,timestamp(watermark),sources[-1]["snapshot_id"] if sources else None,events=events,coverage=coverage)
        from backtest.alpha.economics.sources import event_from_record
        new=[event_from_record(v) for v in source["events"]]
        require(not ({e.factual_id for e in new} & ({e.factual_id for e in history}|set(auth["factual_ids"]))),"repackaged prior facts cannot become clean shadow evidence")
        n=len(published); prior=published[-1][0]["batch"]["record_id"] if published else None
        begin=dict(session_id=spec.shadow_session_id,sequence=n,source_snapshot_id=source["snapshot_id"],prior_batch_id=prior,watermark=source["end"])
        pending=[r for r in entries(planner,"BEGIN",spec.shadow_session_id) if r["sequence"]==n]
        require(not pending or len(pending)==1 and canonical_json_bytes(pending[0])==canonical_json_bytes(begin),"unfinished batch requires the exact source interval")
        if not pending: record(planner,"BEGIN",**begin)
        docs,_,_=_documents(spec,authority_root,history+new,source,published)
        docs["begin.json"]=begin
        batch=_batch(spec,source,n,prior,docs)
        directory=root/"batches"/f"{n:03d}"
        _write_recoverable(directory,docs)
        manifest=dict(batch=batch.to_record(),files=hashes(directory,docs))
        manifest["bundle_id"]=semantic_id("shadow-batch-bundle",manifest)
        _write_recoverable(directory,{"manifest.json":manifest})
        record(planner,"COMMIT",**begin,batch_id=batch.record_id,bundle_id=manifest["bundle_id"])
        snap=snapshot(spec,source,source["start"],source["end"])
        planner._lineage(snap,sorted({e.factual_id for e in new}) or [spec.freeze.source.shadow_source_id])
        return batch
    except (DiscoveryValidationError,ValueError,TypeError,KeyError,OverflowError) as exc:
        planner.trials.transition(trial.trial_id,to_status="INVALID",occurred_at_utc=audit_time)
        record(planner,"TERMINAL",session_id=spec.shadow_session_id,status="INVALID",verdict="SHADOW_INVALID",reason=type(exc).__name__+": "+str(exc),bundle_id=None)
        raise
    # Environment/interruption leaves BEGIN visible and recoverable. Explicit
    # abort closes the existing trial; it never silently registers a retry.


@research_operation
def resume_shadow(root, *, planner, authority_root, audit_time):
    spec,reg,trial=_session(root,planner)
    require(trial.status.value=="RUNNING","only an active shadow can resume")
    _clock(reg,trial,audit_time)
    try:
        authenticate_freeze(spec.freeze,authority_root)
        published=_published(root,planner,spec)
        events,sources,watermark=_source_history(spec,published)
        if published:
            docs,_,_=_documents(spec,authority_root,events,sources[-1],published[:-1])
            for key,value in docs.items(): _same(value,published[-1][1][key],"restart divergence: "+key)
    except (DiscoveryValidationError,ValueError,TypeError,KeyError,OverflowError) as exc:
        planner.trials.transition(trial.trial_id,to_status="INVALID",occurred_at_utc=audit_time)
        record(planner,"TERMINAL",session_id=spec.shadow_session_id,status="INVALID",verdict="SHADOW_INVALID",reason=str(exc),bundle_id=None)
        raise
    record(planner,"RESTART",session_id=spec.shadow_session_id,watermark=watermark,last_batch_id=published[-1][0]["batch"]["record_id"] if published else None,audit_time=audit_time)
    return ShadowCheckpoint.from_record(published[-1][1]["checkpoint.json"]) if published else None


@research_operation
def record_shadow_inspection(root, *, planner, authority_root, audit_time):
    spec,_,_=_session(root,planner)
    authenticate_freeze(spec.freeze,authority_root)
    published=_published(root,planner,spec)
    _,sources,_=_source_history(spec,published)
    return inspect_shadow(spec,planner,sources,audit_time=audit_time,summary_id=published[-1][1]["evaluation.json"]["verdict"]["record_id"])


def _verify_replay(root,planner,authority_root):
    spec,reg,trial=_session(root,planner)
    authenticate_freeze(spec.freeze,authority_root)
    published=_published(root,planner,spec)
    history=[]; snapshots=[]; prior=[]; watermark=spec.freeze.shadow_start_time
    # Only immutable receipts are shared across this operation's full-prefix replays.
    admissions={eid:expression_admission(d) for eid,d in spec.freeze.upstream["binding"]["expressions"].items()}
    for manifest,docs in published:
        rows=verify_source(spec,docs["source.json"],snapshots[-1]["snapshot_id"] if snapshots else None,watermark)
        history+=rows; snapshots.append(docs["source.json"]); watermark=docs["source.json"]["end"]
        expected,outputs,outcomes=_documents(spec,authority_root,history,snapshots[-1],prior,admissions=admissions)
        begin=dict(session_id=spec.shadow_session_id,sequence=len(prior),source_snapshot_id=snapshots[-1]["snapshot_id"],
            prior_batch_id=prior[-1][0]["batch"]["record_id"] if prior else None,watermark=watermark)
        require(begin in entries(planner,"BEGIN",spec.shadow_session_id),"unregistered batch publication")
        expected["begin.json"]=begin
        require(set(expected)==set(docs),"unexpected batch document inventory")
        for key,value in expected.items(): _same(value,docs[key],"shadow semantic replay failed: "+key)
        _same(_batch(spec,snapshots[-1],len(prior),begin["prior_batch_id"],expected).to_record(),manifest["batch"],"shadow batch semantic identity forged")
        prior.append((manifest,docs))
    require(bool(published),"shadow has no published batch")
    require(len(entries(planner,"BEGIN",spec.shadow_session_id))==len(published),"unpublished interrupted batch must be recovered or aborted")
    _source_history(spec,published)
    return spec,reg,trial,published,snapshots,outputs,outcomes,watermark


def _final_documents(spec,planner,published,sources,result,cutoff):
    known={r.inspection_id:r for r in planner.contamination.records()}
    inspections=[r for r in entries(planner,"INSPECTION",spec.shadow_session_id) if r["inspection_id"] in known and timestamp(known[r["inspection_id"]].inspected_at_utc)<=timestamp(cutoff)]
    restarts=[r for r in entries(planner,"RESTART",spec.shadow_session_id) if timestamp(r["audit_time"])<=timestamp(cutoff)]
    return {"decision/shadow-verdict.json":result["verdict"],"evaluation/final.json":result,
        "audit/watermarks.json":published[-1][1]["checkpoint.json"],"audit/gaps.json":[v for s in sources for v in s["coverage"] if v["status"]!="CAPTURED"],
        "audit/inspections.json":inspections,"audit/restarts.json":restarts,
        "audit/freeze-integrity.json":dict(freeze_id=spec.freeze.shadow_freeze_id,runtime_code=spec.freeze.runtime_code,upstream_seal=spec.freeze.upstream["seal"]["authority_id"],status="VERIFIED"),
        "evidence/m13-evidence.json":dict(labels=LABELS,session_id=spec.shadow_session_id,batch_chain=[m["batch"]["record_id"] for m,_ in published],
            verdict_id=result["verdict"]["record_id"],formal_prospective_claim=False,round_trip_cost_completeness="INCOMPLETE",execution_fidelity="L1_RESEARCH",live_ready=False)}


@research_operation
def finalize_shadow(root, *, planner, authority_root, audit_time):
    root=Path(root)
    require(not (root/"manifest.json").exists(),"shadow final publication cannot overwrite")
    spec,reg,trial,published,sources,outputs,outcomes,watermark=_verify_replay(root,planner,authority_root)
    require(trial.status.value=="RUNNING" and watermark==spec.planned_end,"no early success stop; process every registered interval")
    result=evaluate(spec,outputs,outcomes,watermark,final=True)
    inspect_shadow(spec,planner,sources,audit_time=audit_time,summary_id=result["verdict"]["record_id"])
    docs=_final_documents(spec,planner,published,sources,result,audit_time)
    _write_recoverable(root,docs)
    members=[p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    manifest=dict(session_id=spec.shadow_session_id,freeze_id=spec.freeze.shadow_freeze_id,trial_id=trial.trial_id,files=hashes(root,members),verdict_id=result["verdict"]["record_id"],labels=LABELS)
    manifest["shadow_bundle_id"]=semantic_id("shadow-bundle",manifest)
    write_json(root/"manifest.json",manifest)
    planner.trials.transition(trial.trial_id,to_status="COMPLETED",occurred_at_utc=audit_time)
    record(planner,"TERMINAL",session_id=spec.shadow_session_id,status="COMPLETED",verdict=result["verdict"]["payload"]["status"],reason=None,bundle_id=manifest["shadow_bundle_id"])
    return manifest


@research_operation
def verify_shadow_bundle(root, *, planner, authority_root):
    root=Path(root); manifest=json_record(root,"manifest.json")
    require(set(manifest)=={"session_id","freeze_id","trial_id","files","verdict_id","labels","shadow_bundle_id"} and tuple(manifest["labels"])==LABELS and
        manifest["shadow_bundle_id"]==semantic_id("shadow-bundle",{k:v for k,v in manifest.items() if k!="shadow_bundle_id"}),"shadow manifest identity mismatch")
    require(set(manifest["files"])=={p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and p!=root/"manifest.json"},"shadow full inventory changed")
    verify_files(root,manifest["files"])
    spec,reg,trial,published,sources,outputs,outcomes,watermark=_verify_replay(root,planner,authority_root)
    require(trial.status.value=="COMPLETED" and trial.trial_id==manifest["trial_id"] and watermark==spec.planned_end and spec.shadow_session_id==manifest["session_id"] and spec.freeze.shadow_freeze_id==manifest["freeze_id"],"shadow final trial/session mismatch")
    result=evaluate(spec,outputs,outcomes,watermark,final=True)
    expected=_final_documents(spec,planner,published,sources,result,trial.completed_at_utc)
    for name,doc in expected.items(): _same(doc,json_record(root,name),"forged final shadow member: "+name)
    names={"registration.json",*expected}
    for n,(m,d) in enumerate(published): names.update(f"batches/{n:03d}/"+key for key in (*d,"manifest.json"))
    require(names==set(manifest["files"]),"unregistered final shadow documents")
    require(result["verdict"]["record_id"]==manifest["verdict_id"],"shadow verdict identity mismatch")
    terminal=entries(planner,"TERMINAL",spec.shadow_session_id)
    require(len(terminal)==1 and terminal[0]["status"]=="COMPLETED" and terminal[0]["bundle_id"]==manifest["shadow_bundle_id"] and terminal[0]["verdict"]==result["verdict"]["payload"]["status"],"unaccounted/changed shadow terminal publication")
    own=json_record(root,"audit/inspections.json")
    require(bool(own),"shadow summary inspection omitted")
    inspections={i.inspection_id:i for i in planner.contamination.records()}
    summary_ids={result["verdict"]["record_id"],*(d["evaluation.json"]["verdict"]["record_id"] for _,d in published)}
    for row in own:
        require(row in entries(planner,"INSPECTION",spec.shadow_session_id) and row["inspection_id"] in inspections and
            inspections[row["inspection_id"]].study_id==reg["study"]["study_id"] and row["summary_id"] in summary_ids,"shadow inspection lineage lost")
        inspection=inspections[row["inspection_id"]]
        prefix=[s for s in sources if s["end"]<=timestamp(inspection.end_time)]
        snap=snapshot(spec,[s["snapshot_id"] for s in prefix],spec.freeze.shadow_start_time,prefix[-1]["end"])
        require(snap.dataset_snapshot_id==inspection.dataset_snapshot_id==row["snapshot_id"],"shadow inspected range changed")
        from backtest.alpha.economics.sources import event_from_record
        facts=sorted({event_from_record(e).factual_id for s in prefix for e in s["events"]}) or [spec.freeze.source.shadow_source_id]
        ancestry=[e.payload for e in planner.lineages.records() if e.payload["snapshot"]["dataset_snapshot_id"]==snap.dataset_snapshot_id]
        require(len(ancestry)==1 and list(ancestry[0]["factual_ids"])==facts,"shadow inspection factual ancestry lost")
    require(set(spec.prior_inspection_ids)<=inspections.keys(),"prior inspection ancestry lost")
    return manifest


def abort_shadow(root, *, planner, audit_time, reason):
    spec,reg,trial=_session(root,planner)
    require(trial.status.value=="RUNNING" and bool(reason),"active shadow and explicit abort reason required")
    planner.trials.transition(trial.trial_id,to_status="ABORTED",occurred_at_utc=audit_time)
    record(planner,"TERMINAL",session_id=spec.shadow_session_id,status="ABORTED",verdict="SHADOW_INVALID",reason=reason,bundle_id=None)
