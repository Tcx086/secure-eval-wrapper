"""Additive M7 adapter; existing closure, precedence and ceiling are unchanged."""
from pathlib import Path

from backtest.alpha.evidence.search import relative
from backtest.alpha.evidence.storage import json_record,read_bytes,verify_files,write_evidence_manifest
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import SearchPlanner
from backtest.discovery.identity import canonical_json_bytes,semantic_id
from backtest.discovery.trial_ledger import TrialLedger,ContaminationLedger
from backtest.replay.contracts import timestamp
from .artifacts import _journal,verify_m9_bundle
from .contracts import CLAIMS,LABELS,M9ResearchPlan


def _paths(planner):
    return dict(campaigns=_journal(planner,"campaigns").path,attempts=_journal(planner,"attempts").path,
        results=_journal(planner,"results").path,lineages=planner.lineages.path,
        trials=planner.trials.trials.path,status_events=planner.trials.events.path,inspections=planner.contamination.journal.path)


def write_m9_evidence(root,reference,*,bundle_root,planner,graph,expression_roots):
    manifest=verify_m9_bundle(bundle_root,planner=planner)
    plan=M9ResearchPlan.from_record(json_record(bundle_root,"inputs/diagnostic-plan.json"))
    require(bool(plan.m7_binding),"direct diagnostics cannot publish M7 promotion evidence")
    paths={k:relative(root,p) for k,p in _paths(planner).items()}
    members=[*paths.values(),relative(root,Path(bundle_root)/"manifest.json")]
    members.extend(relative(root,Path(bundle_root)/name) for name in manifest["files"])
    registry=planner.root/"m9-f2r0-registry"
    members.extend(relative(root,p) for p in registry.glob("*.json"))
    expression_manifests=[]
    for source in expression_roots:
        source=Path(source)
        sm=json_record(source,"manifest.json")
        expression_manifests.append(relative(root,source/"manifest.json"))
        members.extend(relative(root,source/name) for name in ("manifest.json",*sm["files"]))
    payload=dict(bundle_manifest=relative(root,Path(bundle_root)/"manifest.json"),journals=paths,
        expression_manifests=sorted(expression_manifests))
    # Validate the same adapter before publication; no trusted in-memory result.
    proposed=dict(component_id=plan.m7_binding["component_id"],scope=graph.scope.to_record(),claims=sorted(CLAIMS),payload=payload,
        files={name:"" for name in members})
    _validate_binding(root,proposed,graph,plan)
    return write_evidence_manifest(root,reference,family="M9_DIAGNOSTICS",component_id=plan.m7_binding["component_id"],scope=graph.scope,
        claims=CLAIMS,payload=payload,members=members)


def _validate_binding(root,manifest,graph,plan):
    binding=plan.m7_binding
    require(bool(binding) and binding["component_id"]==manifest["component_id"] and binding["scope_id"]==graph.scope.scope_id,"M9 component/scope substitution")
    require(manifest["component_id"] in {v["component_id"] for v in graph.components()},"M9 target is outside candidate composition")
    start,end=plan.panel.alignment.target_times[0],plan.panel.alignment.target_times[-1]
    require(timestamp(graph.scope.universe.start_time)==start and timestamp(graph.scope.universe.end_time)==end and
        canonical_json_bytes(graph.scope.outcome)==canonical_json_bytes(plan.incremental.outcome_spec.to_record()),"M9 source universe/outcome scope mismatch")
    require(plan.panel.regime_interpretation=="CAUSAL_ONLINE","descriptive ex-post evidence cannot close M7 requirements")
    p=manifest["payload"]
    require(set(p)=={"bundle_manifest","journals","expression_manifests"} and 1<=len(p["expression_manifests"])<=16,"M9 adapter payload schema")
    expected=set(binding["expression_bundle_ids"])
    found=set()
    available={}
    for reference in p["expression_manifests"]:
        require(reference in manifest["files"],"unanchored source expression")
        sm=json_record(root,reference)
        require(sm["expression_bundle_id"]==semantic_id("expression-bundle",{k:v for k,v in sm.items() if k!="expression_bundle_id"}) and tuple(sm["labels"])==LABELS,"source expression manifest identity mismatch")
        found.add(sm["expression_bundle_id"])
        source=Path(root)/Path(reference).parent
        verify_files(source,sm["files"])
        for name in sm["files"]:
            require(relative(root,source/name) in manifest["files"],"unanchored source expression member")
        layer_file={"FACTOR":"inputs/factor-observations.json","PREDICTION":"outputs/predictions.json","RAW_ALPHA":"outputs/raw-alpha.json","SIGNAL":"outputs/signals.json"}[plan.panel.family]
        for record in json_record(source,layer_file):
            field={"FACTOR":"factor_observation_id","PREDICTION":"prediction_observation_id","RAW_ALPHA":"raw_alpha_observation_id","SIGNAL":"signal_observation_id"}[plan.panel.family]
            available[record[field]]=record
    require(found==expected,"source expression authority differs from preregistered M9 plan")
    bundle=Path(root)/Path(p["bundle_manifest"]).parent
    data=json_record(bundle,"inputs/panel-data.json")
    for record in data["observations"]:
        field={"FACTOR":"factor_observation_id","PREDICTION":"prediction_observation_id","RAW_ALPHA":"raw_alpha_observation_id","SIGNAL":"signal_observation_id"}[plan.panel.family]
        require(record[field] in available and canonical_json_bytes(available[record[field]])==canonical_json_bytes(record),"panel observation outside authenticated source expression")
    cid=plan.incremental.candidate_id
    if plan.panel.family=="FACTOR":
        require(cid==manifest["component_id"],"factor evidence transfer prohibited")
    else:
        if plan.panel.family=="PREDICTION": aid=cid
        else:
            source=plan.panel.components[cid]["source"]
            if plan.panel.family=="SIGNAL":
                from backtest.alpha.expression.signal_graph import SignalGraphSpec
                g=SignalGraphSpec.from_record(data["authorities"]["signal_graphs"][source["signal_graph_id"]]["graph"])
                runtimes={a.model_runtime_id for a in g.raw_alpha_specs}
            else: runtimes={source["model_runtime_id"]}
            matches=[aid for aid,v in data["authorities"]["models"].items() if v["runtime"]["model_runtime_id"] in runtimes]
            require(len(matches)==1,"multi-model evidence requires a future explicit component composition")
            aid=matches[0]
        require(aid==manifest["component_id"]==graph.model_artifact.model_artifact_id,"whole-model evidence substitution")


def m9_evidence(root,manifest,graph,claim):
    require(claim in CLAIMS and set(manifest["claims"])<=CLAIMS,"M9 cannot authenticate unrelated claims")
    p=manifest["payload"]
    paths=p["journals"]
    require(set(paths)=={"campaigns","attempts","results","lineages","trials","status_events","inspections"},"M9 journal inventory incomplete")
    for path in paths.values():
        require(path in manifest["files"],"unanchored M9 trial authority")
        read_bytes(root,path,manifest["files"][path])
    planner=SearchPlanner(Path(root)/Path(paths["campaigns"]).parent,trial_ledger=TrialLedger(Path(root)/Path(paths["trials"]).parent),
        contamination_ledger=ContaminationLedger(Path(root)/paths["inspections"]))
    require({k:relative(root,v) for k,v in _paths(planner).items()}==paths,"M9 authority locations mismatch")
    require(p["bundle_manifest"] in manifest["files"],"unanchored M9 bundle")
    bundle=Path(root)/Path(p["bundle_manifest"]).parent
    verified=verify_m9_bundle(bundle,planner=planner)
    for name in verified["files"]:
        require(relative(root,bundle/name) in manifest["files"],"unanchored M9 result")
    plan=M9ResearchPlan.from_record(json_record(bundle,"inputs/diagnostic-plan.json"))
    _validate_binding(root,manifest,graph,plan)
    decision=json_record(bundle,"decision/distinctness.json")["payload"]
    rows=list(decision["scopes"].values())
    measured=all(not r["blocking_diagnostics"] for r in rows)
    if claim=="DISTINCTNESS_CLASSIFICATION": supported=all(r["classification"]=="DISTINCT" for r in rows)
    elif claim=="INCREMENTAL_INFORMATION": supported=measured and all(r["incremental_oos_mse"]>=plan.policy.minimum_incremental_mse for r in rows)
    elif claim=="REDUNDANCY_DIAGNOSTIC":
        supported=all(r["incremental_oos_mse"] is not None and r["baseline_explained_fraction"] is not None and
            r["common_evaluation_samples"]>=plan.policy.minimum_samples for r in rows)
    else:
        key="|".join(sorted((plan.incremental.reference_id,plan.incremental.candidate_id)))
        dependence=json_record(bundle,"diagnostics/conditional.json")
        pairs=[v["pairs"][key] for v in dependence["scopes"].values()]
        supported=all(p["n_valid"]>=plan.policy.minimum_samples and p["effective_sample"]["conservative_effective_sample_count"]>=plan.policy.minimum_effective_samples and
            all(v["status"]=="MEASURED" and (not plan.policy.require_confidence or v["confidence_interval"] is not None) for v in p["estimates"].values()) for p in pairs)
    provenance=json_record(bundle,"audit/provenance.json")
    return dict(assessment="SUPPORTED" if supported else "UNSUPPORTED",trial_id=provenance["trial_id"],trial_status="COMPLETED",
        plan_id=provenance["execution_plan_id"],sample_status="MEASURED" if measured else "INSUFFICIENT_OR_UNSUPPORTED",
        contamination_class=provenance["contamination_class"],m9_bundle_id=verified["m9_bundle_id"],distinctness=decision,
        machine_verdict=dict(claim=claim,supported=supported,ceiling="ALPHA_EXPRESSION_DISTINCTNESS_EVALUATED"))
