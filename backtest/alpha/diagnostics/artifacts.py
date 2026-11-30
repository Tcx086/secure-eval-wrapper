"""Governed, no-clobber M9 publication and independent full recomputation."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.evidence.storage import hashes, json_record, read_bytes, load_verified_files, write_json
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import _Entry
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import StudyManifest, TrialStatus
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.research.diagnostics_registry import InformationDiagnosticsEvidenceRegistry
from backtest.discovery.research.execution_plan import CampaignManifest, StudyExecutionPlan, validate_execution_plan_bindings
from backtest.discovery.validation import DiscoveryValidationError
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import LABELS, M9ResearchPlan
from .dependence import dependence_diagnostics
from .incremental import incremental_diagnostics
from .panels import align_panel, factual_lineage, panel_data, panel_snapshot
from .policy import classify_distinctness


def _journal(planner, name):
    return AppendOnlyJournal(planner.root / ("m9-" + name + ".jsonl"), record_type="m9-" + name,
        identity_field="entry_id", loader=_Entry.from_record)


def _same(a,b,message):
    require(canonical_json_bytes(a) == canonical_json_bytes(b),message)


def _validate_data(plan,data):
    canonical = panel_data(data["family"],data["observations"],start=data["start"],end=data["end"],
        outcomes=data["outcomes"],regimes=data["regimes"],ancestry=data["ancestry"],authorities=data["authorities"])
    _same(canonical,data,"noncanonical panel source")
    require(panel_snapshot(data,name=plan.panel.snapshot.dataset_name).dataset_snapshot_id == plan.panel.snapshot.dataset_snapshot_id, "panel bytes/snapshot mismatch")
    facts = factual_lineage(data)
    from .sources import verify_panel_sources
    verify_panel_sources(plan.panel,data)
    target=data["authorities"]["factors"].get(plan.incremental.target_feature_id)
    require(target is not None and target["binding"]["output_instrument"]==dict(plan.incremental.target_instrument),"target feature/instrument substitution")
    return facts


def _validate_session(plan,session):
    p,s = session.plan,session.study
    require(p.result_policy_version == "M9_DIAGNOSTICS_V1" and p.research_clock.value == "AVAILABLE_TIME" and
        p.dataset_snapshot_id == s.dataset_snapshot_id == plan.panel.snapshot.dataset_snapshot_id and
        p.feature_id == s.feature_id == plan.incremental.target_feature_id, "M9 study/plan/source mismatch")
    _same(p.binning_spec,{"m9_plan_id":plan.m9_plan_id},"M9 plan not preregistered")
    _same(p.outcome_specs,[plan.incremental.outcome_spec.to_record()],"diagnostic outcome differs from registration")
    _same(p.split_spec,plan.incremental.residualization_policy,"diagnostic split differs from registration")
    _same(s.planned_split_policy,plan.incremental.residualization_policy,"study split differs from registration")
    _same(p.quality_eligibility,{"quality_policy":plan.panel.quality_policy,"missingness_policy":plan.panel.missingness_policy},"panel eligibility differs from registration")
    require(p.random_seed == plan.dependence.confidence_policy["random_seed"],"bootstrap seed differs from registration")
    require(timestamp(s.evaluation_universe.start_time) == plan.panel.alignment.target_times[0] and
        timestamp(s.evaluation_universe.end_time) == plan.panel.alignment.target_times[-1],"study range differs from registered panel")


def register_m9_campaign(planner,campaign,registrations,*,prior_inspection_ids=()):
    """Register all fixed comparisons before any diagnostic execution. No optimizer."""
    campaign = CampaignManifest.from_record(campaign.to_record())
    require(len(_journal(planner,"campaigns").records()) < 32 and 1 <= len(registrations) <= 32, "M9 campaign capacity")
    require(set(registrations) == set(campaign.study_execution_plan_ids),"campaign omitted/added execution plans")
    require(set(campaign.multiple_testing_policy) == {"method","attempts_per_plan","parent_campaign_id"} and
        campaign.multiple_testing_policy["method"] == "DESCRIPTIVE_ONLY" and
        type(campaign.multiple_testing_policy["attempts_per_plan"]) is int and 1 <= campaign.multiple_testing_policy["attempts_per_plan"] <= 4,
        "bounded descriptive attempt budget required")
    records, snapshots = {}, []
    for pid,(plan,session,data,assumptions) in sorted(registrations.items()):
        require(session.trial is None and session.trial_ledger is planner.trials and session.contamination_ledger is planner.contamination,"official shared ledgers required")
        _validate_session(plan,session)
        validate_execution_plan_bindings(session.plan,study=session.study,assumptions=assumptions)
        require(pid == session.plan.execution_plan_id and campaign.family == plan.diagnostic_family_id,"diagnostic family/plan mismatch")
        require(timestamp(session.study.created_at_utc)<=timestamp(campaign.created_at_utc),"campaign predates study registration")
        planner._lineage(plan.panel.snapshot,_validate_data(plan,data))
        snapshots.append(plan.panel.snapshot.dataset_snapshot_id)
        records[pid] = dict(plan=plan.to_record(),execution=session.plan.to_record(),study=session.study.to_record(),assumptions=assumptions.to_record())
    prior = planner.relevant_inspections(snapshots)
    require({p.inspection_id for p in prior} <= set(prior_inspection_ids) <= {p.inspection_id for p in planner.contamination.records()},"known exposure must be disclosed")
    require(all(timestamp(p.inspected_at_utc) <= timestamp(campaign.created_at_utc) for p in prior),"campaign backdates exposure")
    inspected_studies={p.study_id for p in prior}
    exposed_families={e.payload["campaign"]["family"] for e in _journal(planner,"campaigns").records()
        if inspected_studies & {r["study"]["study_id"] for r in e.payload["registrations"].values()}}
    require(not exposed_families or exposed_families=={campaign.family},"post-exposure diagnostic family reset prohibited")
    previous = [e for e in _journal(planner,"campaigns").records() if e.payload["campaign"]["family"] == campaign.family]
    parent = campaign.multiple_testing_policy["parent_campaign_id"]
    require((not previous and parent is None) or any(e.payload["campaign"]["campaign_id"] == parent for e in previous),"existing diagnostic family requires explicit expansion parent")
    # Changing the family name does not clear factual exposure; every prior ID stays visible.
    return _journal(planner,"campaigns").append(_Entry(kind="M9_CAMPAIGN",payload=dict(campaign=campaign.to_record(),
        registrations=records,prior_inspection_ids=sorted(set(prior_inspection_ids)))))


def _registration(planner,campaign_id,pid):
    matches = [e.payload for e in _journal(planner,"campaigns").records() if e.payload["campaign"]["campaign_id"] == campaign_id]
    require(len(matches) == 1 and pid in matches[0]["registrations"],"unregistered M9 campaign/plan")
    return matches[0],matches[0]["registrations"][pid]


def _planned_count(plan):
    from backtest.discovery.research.information_coefficient import AlignedICObservation,FixedWindowPolicy,_windows
    n=len(plan.panel.components)
    pairs=n*(n-1)//2
    scopes=1+(len(plan.panel.regime.regime["labels"]) if plan.panel.regime else 0)
    counts=[]
    for period in ("train","evaluation"):
        cut=timestamp(plan.incremental.residualization_policy["train_end" if period=="train" else "evaluation_start"])
        times=[t for t in plan.panel.alignment.target_times if (t<=cut if period=="train" else t>=cut)]
        carriers=[AlignedICObservation(t,t,t,t,None,None) for t in times]
        windows=sum(len(_windows(carriers,FixedWindowPolicy(**{k:v for k,v in p.items() if k!="kind"})))
            for p in (plan.dependence.block_policy,plan.dependence.rolling_policy))
        counts.append(pairs*(5+2*windows))
    return counts[0]+scopes*(counts[1]+6)


def _family_budget(planner,campaign):
    total,seen=0,set()
    current=campaign
    while current:
        cid=current["campaign"]["campaign_id"]
        require(cid not in seen and len(seen)<32,"campaign ancestry cycle/capacity")
        seen.add(cid)
        total+=sum(_planned_count(M9ResearchPlan.from_record(v["plan"])) for v in current["registrations"].values())*current["campaign"]["multiple_testing_policy"]["attempts_per_plan"]
        parent=current["campaign"]["multiple_testing_policy"]["parent_campaign_id"]
        if parent is None: break
        matches=[e.payload for e in _journal(planner,"campaigns").records() if e.payload["campaign"]["campaign_id"]==parent]
        require(len(matches)==1,"missing diagnostic campaign ancestor")
        current=matches[0]
    return total


def _scientific_documents(plan,data,*,code_identity,study_id=None,trial_id=None,comparison_count=None):
    aligned = align_panel(plan.panel,data)
    dependence = dependence_diagnostics(plan,aligned)
    comparison_count=comparison_count or _planned_count(plan)
    incremental,evidence = incremental_diagnostics(plan,aligned,data,code_identity=code_identity,study_id=study_id,trial_id=trial_id,comparison_count=comparison_count)
    decision = classify_distinctness(plan,dependence,incremental)
    docs = {"inputs/panel-specs.json":plan.panel.to_record(),"inputs/baseline-set.json":plan.baseline.to_record(),
        "inputs/diagnostic-plan.json":plan.to_record(),"inputs/distinctness-policy.json":plan.policy.to_record(),"inputs/panel-data.json":data,
        "alignment/panel-alignment.json":aligned.to_record(),"alignment/missingness.json":dict(aligned.audit),
        "diagnostics/correlation-matrices.json":{k:v["matrices"] for k,v in dependence["scopes"].items()},
        "diagnostics/rolling.json":{scope:{key:{kind:est["windows"] for kind,est in pair["estimates"].items()} for key,pair in val["pairs"].items()} for scope,val in dependence["scopes"].items()},
        "diagnostics/conditional.json":dependence,"diagnostics/residualization.json":incremental,
        "diagnostics/nested-models.json":{k:v["evidence"]["nested_model_evidence"] for k,v in incremental["scopes"].items()},
        "diagnostics/tail-stress.json":{k:{p:r["tail"] for p,r in v["pairs"].items()} for k,v in dependence["scopes"].items()},
        "diagnostics/activation-overlap.json":{k:{p:r["activation"] for p,r in v["pairs"].items()} for k,v in dependence["scopes"].items()},
        "evidence/redundancy.json":[e.to_record() for e in evidence],"decision/distinctness.json":decision.to_record()}
    docs["audit/multiplicity.json"] = dict(diagnostic_family_id=plan.diagnostic_family_id,comparison_count=comparison_count,planned_slots_per_attempt=_planned_count(plan),
        registered_dimensions=plan.registered_dimensions,scope_inventory=sorted(dependence["scopes"]),
        baseline_set_id=plan.baseline.baseline_set_id,method="DESCRIPTIVE_ONLY",p_values=None,
        selection="ALL_REGISTERED_COMPARISONS_INCLUDING_UNDEFINED_AND_NEGATIVE",search="NO_AUTOMATIC_DIMENSION_SEARCH")
    return docs,evidence


def _report(plan,docs):
    decision=docs["decision/distinctness.json"]["payload"]
    lines=["# M9 governed diagnostic report","", " / ".join(LABELS),"",
        "Candidate: `"+plan.incremental.candidate_id+"`", "Baseline: `"+plan.baseline.baseline_set_id+"`", "Panel family: "+plan.panel.family,"",
        "| Scope | Raw correlation | Residual correlation | Incremental OOS MSE | Tail lower/upper | Availability overlap | Classification | Blocking diagnostics |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for scope,row in decision["scopes"].items():
        lines.append("| "+" | ".join(str(v) for v in (scope,row["raw_correlation"],row["residual_correlation"],row["incremental_oos_mse"],
            (row["tail"]["joint_lower_rate"],row["tail"]["joint_upper_rate"]),row["availability"],row["classification"],row["blocking_diagnostics"]))+" |")
    return "\n".join(lines+["", "Conditional scopes are retained without global winner selection. Forecast information is not trading return, profit, portfolio utility or live readiness.",""])


def _anchors(planner):
    return {name:dict(byte_size=p.stat().st_size,sha256=hashlib.sha256(p.read_bytes()).hexdigest()) for name,p in
        (("lineage",planner.lineages.path),("inspections",planner.contamination.journal.path))}


@research_operation
def run_m9(plan,data,*,planner,session,campaign_id,output_root,audit_time):
    require(session.trial is None and session.trial_ledger is planner.trials and session.contamination_ledger is planner.contamination,"official M9 shared ledgers required")
    root=Path(output_root)
    require(not root.exists(),"M9 publication cannot overwrite")
    campaign,registration=_registration(planner,campaign_id,session.plan.execution_plan_id)
    attempts=_journal(planner,"attempts").records()
    require(len(attempts)<128 and sum(e.payload["campaign_id"]==campaign_id and e.payload["execution_plan_id"]==session.plan.execution_plan_id for e in attempts)<campaign["campaign"]["multiple_testing_policy"]["attempts_per_plan"],"diagnostic attempt budget exhausted")
    session.register_and_start(registered_at_utc=audit_time,started_at_utc=audit_time)
    join=dict(campaign_id=campaign_id,execution_plan_id=session.plan.execution_plan_id,m9_plan_id=plan.m9_plan_id,
        trial_id=session.trial.trial_id,runtime_code=runtime_code())
    _journal(planner,"attempts").append(_Entry(kind="M9_ATTEMPT",payload=join))
    try:
        data=json.loads(canonical_json_bytes(data))
        _same(registration["plan"],plan.to_record(),"attempt changed registered diagnostic plan")
        _same(registration["execution"],session.plan.to_record(),"attempt changed execution plan")
        _same(registration["study"],session.study.to_record(),"attempt changed study")
        _validate_session(plan,session)
        facts=_validate_data(plan,data)
        require(timestamp(audit_time)>=timestamp(campaign["campaign"]["created_at_utc"]),"attempt backdates campaign")
        planner._lineage(plan.panel.snapshot,facts)
        prior=planner.relevant_inspections([plan.panel.snapshot.dataset_snapshot_id])
        require(all(timestamp(p.inspected_at_utc)<=timestamp(audit_time) for p in prior),"attempt backdates exposure")
        exposure=session.record_exposure(inspection_type="FORWARD_RETURN_RESULTS",start_time=data["start"],end_time=data["end"],
            inspected_at_utc=audit_time,scope_family="M9_GOVERNED_DIAGNOSTICS")
        docs,evidence=_scientific_documents(plan,data,code_identity=session.code_identity.to_record(),study_id=session.study.study_id,trial_id=session.trial.trial_id,comparison_count=_family_budget(planner,campaign))
        registry=InformationDiagnosticsEvidenceRegistry(planner.root / "m9-f2r0-registry")
        for value in evidence:
            registry.register(value)
        docs.update({"inputs/execution-plan.json":session.plan.to_record(),"inputs/study.json":session.study.to_record(),
            "inputs/campaign.json":campaign["campaign"],"audit/provenance.json":dict(**join,code_identity=session.code_identity.to_record(),
                environment_identity=session.environment_identity.to_record(),factual_ids=facts,prior_inspection_ids=sorted(p.inspection_id for p in prior),
                own_inspection_id=exposure.inspection_id,contamination_class="PREVIOUSLY_SEEN" if prior else "EXTERNAL_VALIDATION",authority_prefixes=_anchors(planner)),
            "audit/trial.json":replace(session.trial,status=TrialStatus.COMPLETED,completed_at_utc=audit_time).to_record()})
        root.mkdir(parents=True,exist_ok=False)
        for name,value in docs.items():
            write_json(root/name,value)
        report=_report(plan,docs)
        (root/"report").mkdir()
        with (root/"report/diagnostics.md").open("x",encoding="utf-8",newline="\n") as handle:
            handle.write(report)
        manifest=dict(labels=LABELS,m9_plan_id=plan.m9_plan_id,decision_id=docs["decision/distinctness.json"]["distinctness_decision_id"],
            files=hashes(root,[*docs,"report/diagnostics.md"]))
        manifest["m9_bundle_id"]=semantic_id("m9-bundle",manifest)
        write_json(root/"manifest.json",manifest)
        session.complete(completed_at_utc=audit_time)
        _journal(planner,"results").append(_Entry(kind="M9_RESULT",payload=dict(trial_id=session.trial.trial_id,status="COMPLETED",bundle_id=manifest["m9_bundle_id"],reason=None)))
        return manifest
    except BaseException as exc:
        if session.trial.status is TrialStatus.RUNNING:
            status="INVALID" if isinstance(exc,(DiscoveryValidationError,ValueError,TypeError,KeyError,OverflowError)) else "ABORTED"
            session.terminate(status=status,occurred_at_utc=audit_time)
            _journal(planner,"results").append(_Entry(kind="M9_RESULT",payload=dict(trial_id=session.trial.trial_id,status=status,bundle_id=None,reason=type(exc).__name__+": "+str(exc))))
        raise


@research_operation
def verify_m9_bundle(root,*,planner):
    root=Path(root)
    manifest=json_record(root,"manifest.json")
    require(set(manifest)=={"labels","m9_plan_id","decision_id","files","m9_bundle_id"} and tuple(manifest["labels"])==LABELS and
        manifest["m9_bundle_id"]==semantic_id("m9-bundle",{k:v for k,v in manifest.items() if k!="m9_bundle_id"}),"M9 manifest identity mismatch")
    members = load_verified_files(root,manifest["files"],complete=True)
    docs={n:json.loads(data) for n,data in members.items() if n.endswith(".json")}
    plan=M9ResearchPlan.from_record(docs["inputs/diagnostic-plan.json"])
    provenance=docs["audit/provenance.json"]
    trial=planner.trials.get(provenance["trial_id"])
    require(trial.status is TrialStatus.COMPLETED and trial.to_record()==docs["audit/trial.json"],"diagnostic trial incomplete/substituted")
    require(all(getattr(trial,k)==docs["inputs/study.json"][k]==docs["inputs/execution-plan.json"][k] for k in
        ("study_id","feature_id","hypothesis_id","dataset_snapshot_id")),"diagnostic trial/study/plan identity mismatch")
    require(provenance["runtime_code"]==runtime_code(),"diagnostic implementation authority changed")
    require(plan.m9_plan_id==manifest["m9_plan_id"] and provenance["m9_plan_id"]==plan.m9_plan_id,"diagnostic plan substitution")
    campaign,registration=_registration(planner,provenance["campaign_id"],provenance["execution_plan_id"])
    for name,key in (("diagnostic-plan","plan"),("execution-plan","execution"),("study","study")):
        _same(docs["inputs/"+name+".json"],registration[key],"registered diagnostic input mismatch")
    _same(docs["inputs/campaign.json"],campaign["campaign"],"campaign substitution")
    joins=[e.payload for e in _journal(planner,"attempts").records() if e.payload["trial_id"]==trial.trial_id]
    require(len(joins)==1,"missing/ambiguous diagnostic attempt")
    _same(joins[0],{k:provenance[k] for k in ("campaign_id","execution_plan_id","m9_plan_id","trial_id","runtime_code")},"attempt authority mismatch")
    results=[e.payload for e in _journal(planner,"results").records() if e.payload["trial_id"]==trial.trial_id]
    require(len(results)==1 and results[0]["status"]=="COMPLETED" and results[0]["bundle_id"]==manifest["m9_bundle_id"],"diagnostic terminal result mismatch")
    for name,path in (("lineage",planner.lineages.path),("inspections",planner.contamination.journal.path)):
        anchor=provenance["authority_prefixes"][name]
        content=read_bytes(path.parent,path.name)
        require(type(anchor["byte_size"]) is int and 0<anchor["byte_size"]<=len(content) and hashlib.sha256(content[:anchor["byte_size"]]).hexdigest()==anchor["sha256"],"changed diagnostic ancestry authority")
    data=docs["inputs/panel-data.json"]
    facts=_validate_data(plan,data)
    require(facts==provenance["factual_ids"],"diagnostic ancestry mismatch")
    retained=[e.payload for e in planner.lineages.records() if e.payload["snapshot"]["dataset_snapshot_id"]==plan.panel.snapshot.dataset_snapshot_id]
    require(len(retained)==1 and list(retained[0]["factual_ids"])==facts,"source ancestry missing from official ledger")
    inspections=planner.relevant_inspections([plan.panel.snapshot.dataset_snapshot_id])
    require(provenance["own_inspection_id"] in {i.inspection_id for i in inspections},"diagnostic exposure missing")
    prior={i.inspection_id for i in inspections if i.inspection_id!=provenance["own_inspection_id"] and timestamp(i.inspected_at_utc)<=timestamp(trial.registered_at_utc)}
    require(prior<=set(provenance["prior_inspection_ids"])<={i.inspection_id for i in inspections} and
        provenance["contamination_class"]==("PREVIOUSLY_SEEN" if provenance["prior_inspection_ids"] else "EXTERNAL_VALIDATION"),"diagnostic contamination was reset")
    require(provenance["code_identity"]==trial.code_identity.to_record() and provenance["environment_identity"]==trial.environment_identity.to_record(),"diagnostic code/environment substitution")
    expected,evidence=_scientific_documents(plan,data,code_identity=trial.code_identity.to_record(),study_id=trial.study_id,trial_id=trial.trial_id,comparison_count=_family_budget(planner,campaign))
    expected.update({name:docs[name] for name in ("inputs/execution-plan.json","inputs/study.json","inputs/campaign.json","audit/provenance.json","audit/trial.json")})
    require(set(expected)==set(docs) and set(manifest["files"])==set(expected)|{"report/diagnostics.md"},"M9 publication inventory mismatch")
    for name,value in expected.items():
        _same(value,docs[name],"M9 diagnostic recomputation failed: "+name)
    require(manifest["decision_id"]==expected["decision/distinctness.json"]["distinctness_decision_id"] and
        members["report/diagnostics.md"].decode("utf-8")==_report(plan,expected),"classification/report substitution")
    for item in evidence:
        stored=read_bytes(planner.root/"m9-f2r0-registry",item.evidence_id.replace(":","--",1)+".json")
        require(stored==canonical_json_bytes({k:v for k,v in item.to_record().items() if k!="created_at"})+b"\n","F2R0 evidence registry mismatch")
    return manifest
