"""Manifest-last publication and full external-authority semantic replay."""
import json
import hashlib
import math
from dataclasses import replace
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.diagnostics.artifacts import _same
from backtest.alpha.evidence.storage import hashes,json_record,read_bytes,load_verified_files,write_json
from backtest.alpha.expression.contracts import RawAlphaObservation
from backtest.alpha.expression.training import _outcome
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes,canonical_sha256,semantic_id
from backtest.discovery.models import TrialStatus
from backtest.discovery.research.diagnostics_common import correlation_estimate
from backtest.discovery.research.statistics import distribution_summary
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import LABELS,STAGE,CombinationFitPlan,CombinationResearchPlan,CombinationArtifact
from .governance import registration,journal,start_attempt,check_attempt,expose,finish,snapshot,plan_id
from .runtime import CombinationRuntime,_vector
from .sources import authenticate_sources,path,lineage
from .training import validate_inputs,coefficients,verify_combination_fit


def _metrics(matrix,targets,combined,ids,minimum):
    mask=[i for i,(x,y,z) in enumerate(zip(matrix,targets,combined)) if y is not None and z is not None and all(v is not None for v in x)]
    series={cid:[matrix[i][j] for i in mask] for j,cid in enumerate(ids)}
    series["COMBINED"]=[combined[i] for i in mask]
    y=[targets[i] for i in mask]
    result={}
    for name,x in series.items():
        result[name]=dict(squared_error=distribution_summary([(a-b)**2 for a,b in zip(x,y)],minimum_samples=minimum).to_record(),
            pearson=correlation_estimate(x,y,kind="PEARSON",minimum_samples=minimum).to_record(),
            spearman=correlation_estimate(x,y,kind="SPEARMAN",minimum_samples=minimum).to_record())
    return dict(n_raw=len(matrix),n_common=len(mask),n_dropped=len(matrix)-len(mask),common_row_indices=mask,channels=result,
        interpretation="GROSS_FORECAST_ERROR_NOT_PNL",selection="NONE")


def documents(plan,rows,outcomes,artifact,auth,*,phase,fit_reference=None):
    docs={"inputs/combination-spec.json":plan.spec.to_record(),"inputs/training-plan.json":plan.to_record() if phase=="FIT" else plan.fit_plan.to_record() if plan.fit_plan else None,
        "inputs/research-plan.json":plan.to_record(),"inputs/observations.json":dict(raw_alpha=[r.to_record() for r in rows],outcomes=[o.to_record() for o in outcomes]),
        "inputs/m9-evidence.json":auth["diagnostics"],"fit/combination-artifact.json":artifact.to_record() if artifact else None,
        "fit/weights.json":artifact.coefficients() if artifact else dict(weights=tuple(1./len(plan.spec.channels) for _ in plan.spec.channels) if plan.spec.family=="EQUAL_WEIGHT" else plan.spec.weights,intercept=0.,normalization=plan.spec.normalization),
        "audit/weight-stability.json":dict(status="NOT_REQUESTED",policy="ONE_FROZEN_ARTIFACT_NO_EVALUATION_REFIT",chronological_slice_search=False)}
    if phase=="FIT":
        weights,intercept,matrix=coefficients(plan,rows,outcomes)
        require(artifact.weights==weights and artifact.intercept==intercept,"combination coefficients fail TRAIN reproduction")
        values=[math.fsum((*[w*v for w,v in zip(weights,x)],intercept)) for x in matrix]
        docs["evidence/combination.json"]=dict(stage=STAGE,phase="FIT",training=_metrics(matrix,[o.value for o in outcomes],values,plan.spec.input_policy.ordered_raw_alpha_spec_ids,2),evaluation=None)
        docs["outputs/combined-alpha.json"]=[]
        docs["outputs/contributions.json"]=[]
        docs["audit/availability.json"]=dict(status="TRAIN_ONLY",published_outputs=0)
        docs["audit/quality.json"]=[]
    else:
        runtime=CombinationRuntime(plan.spec,artifact)
        runtime.run(rows,plan.evaluation_times)
        output={r.evaluation_time:r for r in runtime.observations}
        matrix=[_vector(plan.spec,rows,t)[1] for t in plan.evaluation_times]
        values=[output[t].value if t in output else None for t in plan.evaluation_times]
        metrics=_metrics(matrix,[o.value for o in outcomes],values,plan.spec.input_policy.ordered_raw_alpha_spec_ids,plan.minimum_samples)
        attribution=[]
        for row in runtime.observations:
            mass=math.fsum(abs(v) for v in row.contributions) if row.value is not None else None
            shares=[abs(v)/mass for v in row.contributions] if mass else [None for _ in row.contributions]
            attribution.append(dict(combined_alpha_observation_id=row.combined_alpha_observation_id,source_ids=row.source_raw_alpha_observation_ids,
                channel_ids=row.source_raw_alpha_spec_ids,weights=row.effective_weights,contributions=row.contributions,intercept=row.intercept,
                largest_absolute_contribution=max(map(abs,row.contributions)) if row.value is not None else None,absolute_contribution_shares=shares,
                majority_channel=shares.index(max(shares)) if mass and max(shares)>.5 else None))
        measured=[r for r in attribution if r["largest_absolute_contribution"] is not None]
        docs.update({"inputs/fit-reference.json":fit_reference,"outputs/combined-alpha.json":[r.to_record() for r in runtime.observations],
            "outputs/contributions.json":attribution,"audit/availability.json":dict(checkpoint=runtime.checkpoint(),pending=[r.to_record() for r in runtime.pending],
                channel_audit=[dict(evaluation_time=r.evaluation_time,channels=r.channel_audit,missing_reason=r.missing_reason) for r in runtime.observations]),
            "audit/quality.json":[dict(observation_id=r.combined_alpha_observation_id,quality=r.quality) for r in runtime.observations],
            "evidence/combination.json":dict(stage=STAGE,phase="APPLY",evaluation=metrics,
                forecast_concentration=dict(n_available=len(measured),majority_channel_frequency=sum(r["majority_channel"] is not None for r in measured)/len(measured) if measured else None,
                    meaning="ABSOLUTE_FORECAST_CONTRIBUTION_NOT_CAPITAL_OR_RISK"),training_authority=fit_reference)})
        if plan.signal_graph:
            from .signals import CombinationSignalRuntime
            signals=CombinationSignalRuntime(plan.signal_graph)
            docs["outputs/combined-signals.json"]=[r.to_record() for r in signals.run(runtime.observations,plan.evaluation_times)]
            docs["inputs/combined-signal-graph.json"]=plan.signal_graph.to_record()
    return docs


def publish(plan,rows,outcomes,artifact,auth,reg,join,exposure,session,root,audit_time,*,phase,fit_reference=None):
    docs=documents(plan,rows,outcomes,artifact,auth,phase=phase,fit_reference=fit_reference)
    docs.update({"inputs/input-authorities.json":dict(source_references=reg["source_references"],m9_references=reg["m9_references"]),
        "inputs/execution-plan.json":session.plan.to_record(),"inputs/study.json":session.study.to_record(),"inputs/search-variant.json":reg["variant"],
        "audit/trial.json":replace(session.trial,status=TrialStatus.COMPLETED,completed_at_utc=audit_time).to_record(),
        "audit/contamination.json":exposure,"audit/search-lineage.json":dict(**join,code_identity=session.code_identity.to_record(),environment_identity=session.environment_identity.to_record())})
    root=Path(root)
    root.mkdir(parents=True,exist_ok=False)
    for name,doc in docs.items(): write_json(root/name,doc)
    manifest=dict(labels=LABELS,stage=STAGE,phase=phase,combination_plan_id=plan_id(plan),combination_spec_id=plan.spec.combination_spec_id,
        combination_artifact_id=artifact.combination_artifact_id if artifact else None,files=hashes(root,docs))
    manifest["combination_bundle_id"]=semantic_id("combination-bundle",manifest)
    write_json(root/"manifest.json",manifest)
    return manifest


@research_operation
def run_combination(plan,rows,outcomes,*,planner,session,search_space_id,authority_root,output_root,audit_time,fit_root=None):
    require(isinstance(plan,CombinationResearchPlan) and not Path(output_root).exists(),"research plan/new output root required")
    fit_reference=None
    if fit_root is not None:
        relative=Path(fit_root).resolve().relative_to(Path(authority_root).resolve()).as_posix()
        fit_reference=dict(root=relative,bundle_id=json_record(fit_root,"manifest.json")["combination_bundle_id"])
    program,reg,join=start_attempt(plan,planner=planner,session=session,search_space_id=search_space_id,audit_time=audit_time,
        fit_bundle_id=fit_reference["bundle_id"] if fit_reference else None)
    try:
        check_attempt(plan,session,reg,program,audit_time)
        artifact=None
        if plan.fit_plan:
            require(fit_root is not None,"missing frozen combiner; no fallback fit")
            artifact,fit_manifest=verify_combination_fit(fit_root,planner=planner,authority_root=authority_root)
            require(artifact.fit_plan==plan.fit_plan and artifact.search_space_id==search_space_id and fit_manifest["combination_bundle_id"]==fit_reference["bundle_id"],"fit artifact outside registered combination campaign")
        else: require(fit_root is None,"fixed combination cannot bind fitted artifact")
        rows=tuple(RawAlphaObservation.from_record(r.to_record()) for r in rows)
        outcomes=tuple(_outcome(o.to_record()) for o in outcomes)
        auth=authenticate_sources(plan.spec,root=authority_root,source_references=reg["source_references"],m9_references=reg["m9_references"])
        validate_inputs(plan,rows,outcomes,auth)
        exposure=expose(plan,auth,rows,outcomes,planner,session,audit_time)
        manifest=publish(plan,rows,outcomes,artifact,auth,reg,join,exposure,session,output_root,audit_time,phase="APPLY",fit_reference=fit_reference)
        finish(planner,session,audit_time=audit_time,bundle_id=manifest["combination_bundle_id"])
        return manifest
    except BaseException as exc:
        if session.trial.status.value=="RUNNING": finish(planner,session,audit_time=audit_time,exc=exc)
        raise


@research_operation
def verify_combination_bundle(root,*,planner,authority_root):
    root=Path(root)
    manifest=json_record(root,"manifest.json")
    require(set(manifest)=={"labels","stage","phase","combination_plan_id","combination_spec_id","combination_artifact_id","files","combination_bundle_id"} and
        tuple(manifest["labels"])==LABELS and manifest["stage"]==STAGE and manifest["phase"] in {"FIT","APPLY"} and
        manifest["combination_bundle_id"]==semantic_id("combination-bundle",{k:v for k,v in manifest.items() if k!="combination_bundle_id"}),"combination manifest identity mismatch")
    members = load_verified_files(root,manifest["files"],complete=True)
    docs={name:json.loads(data) for name,data in members.items()}
    phase=manifest["phase"]
    plan=(CombinationFitPlan if phase=="FIT" else CombinationResearchPlan).from_record(docs["inputs/research-plan.json"])
    provenance=docs["audit/search-lineage.json"]
    trial=planner.trials.get(provenance["trial_id"])
    require(trial.status is TrialStatus.COMPLETED and trial.to_record()==docs["audit/trial.json"],"combination trial incomplete/substituted")
    program,reg=registration(planner,provenance["search_space_id"],provenance["execution_plan_id"])
    from .governance import search_audit
    search_audit(planner,provenance["search_space_id"])
    for key,doc in (("plan","inputs/research-plan.json"),("execution","inputs/execution-plan.json"),("study","inputs/study.json"),("variant","inputs/search-variant.json")):
        _same(reg[key],docs[doc],"combination registered authority differs")
    require(all(getattr(trial,k)==reg["study"][k]==reg["execution"][k] for k in ("study_id","hypothesis_id","feature_id","dataset_snapshot_id")),"combination trial/study mismatch")
    require(provenance["runtime_code"]==runtime_code() and provenance["code_identity"]==trial.code_identity.to_record() and
        provenance["environment_identity"]==trial.environment_identity.to_record(),"combination code/environment authority changed")
    require(plan_id(plan)==manifest["combination_plan_id"]==provenance["combination_plan_id"] and plan.spec.combination_spec_id==manifest["combination_spec_id"],"combination plan/spec substitution")
    joins=[e.payload for e in journal(planner,"attempts").records() if e.payload["trial_id"]==trial.trial_id]
    _same(joins,[{k:v for k,v in provenance.items() if k not in {"code_identity","environment_identity"}}],"combination attempt authority missing/substituted")
    results=[e.payload for e in journal(planner,"results").records() if e.payload["trial_id"]==trial.trial_id]
    require(len(results)==1 and results[0]["status"]=="COMPLETED" and results[0]["bundle_id"]==manifest["combination_bundle_id"],"combination terminal publication mismatch")
    refs=dict(source_references=reg["source_references"],m9_references=reg["m9_references"])
    _same(refs,docs["inputs/input-authorities.json"],"combination source references changed")
    auth=authenticate_sources(plan.spec,root=authority_root,**refs)
    data=docs["inputs/observations.json"]
    rows=tuple(RawAlphaObservation.from_record(v) for v in data["raw_alpha"])
    outcomes=tuple(_outcome(v) for v in data["outcomes"])
    validate_inputs(plan,rows,outcomes,auth)
    exposure=docs["audit/contamination.json"]
    facts=lineage(auth,rows,outcomes)
    require(exposure["factual_ids"]==facts,"combination factual lineage changed")
    retained=[e.payload for e in planner.lineages.records() if e.payload["snapshot"]["dataset_snapshot_id"]==snapshot(plan).dataset_snapshot_id]
    require(len(retained)==1 and list(retained[0]["factual_ids"])==facts,"combination ancestry authority missing")
    for name,p in (("lineage",planner.lineages.path),("inspections",planner.contamination.journal.path)):
        anchor=exposure["authority_prefixes"][name]
        payload=read_bytes(p.parent,p.name)
        require(type(anchor["byte_size"]) is int and 0<anchor["byte_size"]<=len(payload) and hashlib.sha256(payload[:anchor["byte_size"]]).hexdigest()==anchor["sha256"],"combination exposure prefix changed")
    inspections=planner.relevant_inspections([snapshot(plan).dataset_snapshot_id])
    ids={v.inspection_id for v in inspections}
    prior={v.inspection_id for v in inspections if v.inspection_id!=exposure["own_inspection_id"] and timestamp(v.inspected_at_utc)<=timestamp(trial.registered_at_utc)}
    require(exposure["own_inspection_id"] in ids and prior<=set(exposure["prior_inspection_ids"])<=ids and
        exposure["contamination_class"]==("PREVIOUSLY_SEEN" if exposure["prior_inspection_ids"] else "EXTERNAL_VALIDATION"),"combination contamination reset")
    artifact=CombinationArtifact.from_record(docs["fit/combination-artifact.json"]) if docs["fit/combination-artifact.json"] else None
    fit_reference=docs.get("inputs/fit-reference.json")
    if phase=="FIT":
        require(artifact is not None and artifact.fit_plan==plan and artifact.fit_trial_id==trial.trial_id and
            artifact.fit_execution_plan_id==provenance["execution_plan_id"] and artifact.search_space_id==provenance["search_space_id"] and
            artifact.search_variant_id==provenance["variant_id"] and artifact.code_identity==trial.code_identity and artifact.environment_identity==trial.environment_identity and
            artifact.runtime_code==runtime_code(),"combination fit provenance mismatch")
    elif plan.fit_plan:
        require(fit_reference is not None,"missing combination FIT authority")
        original,fm=verify_combination_fit(path(authority_root,fit_reference["root"]),planner=planner,authority_root=authority_root)
        require(original==artifact and original.fit_plan==plan.fit_plan and original.search_space_id==provenance["search_space_id"] and
            fm["combination_bundle_id"]==fit_reference["bundle_id"]==provenance["fit_bundle_id"],"combination FIT evidence substitution")
    else: require(artifact is None and fit_reference is None and provenance["fit_bundle_id"] is None,"fixed combination acquired hidden fit")
    require(manifest["combination_artifact_id"]==(artifact.combination_artifact_id if artifact else None),"combination artifact identity mismatch")
    expected=documents(plan,rows,outcomes,artifact,auth,phase=phase,fit_reference=fit_reference)
    expected.update({n:docs[n] for n in ("inputs/input-authorities.json","inputs/execution-plan.json","inputs/study.json","inputs/search-variant.json","audit/trial.json","audit/contamination.json","audit/search-lineage.json")})
    require(set(expected)==set(docs),"combination publication inventory mismatch")
    for name,value in expected.items(): _same(value,docs[name],"combination semantic replay failed: "+name)
    return manifest
