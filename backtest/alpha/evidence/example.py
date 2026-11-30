"""Bounded synthetic machinery demonstration. No real alpha or empirical model fit.

python -m backtest.alpha.evidence.example --output <new-directory>
"""
from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import EvidenceGraphSpec, EvidenceLink, FactorGraphSpec
from backtest.alpha.contracts import FeatureSetSpec, ModelSpec, ModelArtifact
from backtest.alpha.search.example import (AUDIT, CODE, ENV, base_components, events, hypothesis,
    register_bindings, search_registration, study_plan, transform, variant)
from backtest.alpha.search.contracts import DataEligibilityPolicy
from backtest.alpha.search.governance import SearchPlanner, SearchExecutor, source_snapshot, write_search_artifacts, record_exposure
from backtest.alpha.search.transforms import fit_transform, training_snapshot
from backtest.discovery.models import StudyManifest, EvaluationUniverse
from backtest.discovery.research.artifacts import StudyResultIdentity, write_study_artifacts
from backtest.discovery.research.execution_plan import StudyExecutionPlan
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.outcomes import OutcomeSpec
from backtest.discovery.trial_ledger import TrialLedger, ContaminationLedger
from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.validation import thaw_json
from backtest.factors.engine import FactorDagEngine, FactorObserver
from backtest.factors.example import reference_graph
from backtest.factors.registry import FactorRegistry
from backtest.replay.example import at
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.sources import EventReplaySource
from .adapters import fixture_verdict
from .component_graph import ComponentGraph, derive_requirements
from .contracts import EvidenceScope, PromotionPolicySpec, SelectionPolicySpec, RULES, LABELS
from .selection import record_selection
from .search import write_search_evidence, relative
from .storage import EvidenceArtifactIndex, write_evidence_manifest, write_json
from .resolver import EvidenceResolver
from .artifacts import write_promotion_bundle, verify_promotion_bundle


def audit_at(second):
    return f"2026-01-01T00:00:{second:02d}.000000Z"


@research_operation
def fixture(root, *, post_result=False):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    registry = FactorRegistry(root / "registry", Path(backtest.__file__).parent)
    ledger = TrialLedger(root / "trials")
    planner = SearchPlanner(root / "governance", trial_ledger=ledger, contamination_ledger=ContaminationLedger(root / "inspections.jsonl"))
    bindings, ports, sources = base_components()
    register_bindings(registry, bindings)
    training_source = EventReplaySource.synthetic(events(training=True))
    engine = FactorDagEngine(reference_graph(bindings, ports, sources), registry, sources, anchor=at(0), replay_input_id=training_source.source_id)
    EventBacktestEngine(ReplayConfig(at(0), at(40))).run(sources=[training_source], strategies=[FactorObserver(engine)])
    rows = [o for o in engine.observations if o.feature_id == bindings[0].feature.feature_id]
    spec = transform("STANDARD_SCALER", [bindings[0].feature.feature_id], mode="TRAIN_FITTED")
    train = training_snapshot(rows)
    fit_request = dict(transform_spec_id=spec.transform_spec_id, training_start=at(0), training_end=at(40), information_cutoff=at(50))
    study, plan, _ = study_plan(None, train, fit_request=fit_request, feature_id=bindings[0].feature.feature_id)
    artifact = fit_transform(spec, rows, train, planner=planner, session=GovernedStudySession(plan, study, ledger, planner.contamination, CODE, ENV),
        training_start=at(0), training_end=at(40), information_cutoff=at(50), audit_time=AUDIT)
    broad = variant(artifact=artifact)
    interaction = next(i for i in broad.graph.interactions if i.family == "DIFFERENCE")
    selected_ids = {bindings[0].feature.feature_id, bindings[1].feature.feature_id, interaction.feature.feature_id}
    selected_ids.update(fid for fid, t in broad.transforms.items() if t["fitting_mode"] == "TRAIN_FITTED")
    bs = tuple(b for b in broad.bindings if b.feature.feature_id in selected_ids)
    source_ids = {s.fact_source_id for s in sources[:2]}
    fs = FeatureSetSpec(1, "M7 synthetic A B scaled-A A-minus-B", "1", tuple(b.feature for b in bs), tuple(b.implementation for b in bs))
    fg = FactorGraphSpec(1, "1", fs, {fid: broad.graph.input_bindings[fid] for fid in selected_ids}, tuple(sorted(source_ids)),
        tuple(b.feature.feature_id for b in bs), {b.feature.feature_id: b.implementation_sha256 for b in bs}, AUDIT, (interaction,))
    main = replace(broad, graph=fg, bindings=bs, sources=tuple(sources[:2]),
        transforms={fid: t for fid, t in broad.transforms.items() if fid in selected_ids}, regimes=(),
        output_feature_id=interaction.feature.feature_id, end=at(310), search_variant_id="")
    invalid = replace(main, max_history=1, search_variant_id="")
    aborted = replace(main, data_policy=DataEligibilityPolicy(healthy_only=True, max_age_us=100000), search_variant_id="")
    unexecuted = replace(main, data_policy=DataEligibilityPolicy(healthy_only=True, max_age_us=50000), search_variant_id="")
    register_bindings(registry, main.bindings)
    source = EventReplaySource.synthetic(events())
    space, registration = search_registration([main, invalid, aborted, unexecuted], source, created=audit_at(1))
    planner.register(space, **registration)
    snapshot, _, _ = source_snapshot(source)
    outcome = OutcomeSpec("FORWARD_SIMPLE_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", .01, "FIRST_AT_OR_AFTER", .01)
    model_spec = ModelSpec(1, "M7_FIXTURE", fs.feature_set_id, outcome, "SYNTHETIC_FROZEN_VECTOR",
        {"method": "PREDECLARED_ARTIFICIAL_BYTES_NO_FIT"}, {"coefficients_count": len(bs)})
    model_bytes = canonical_json_bytes({"labels": LABELS, "coefficients": [1, -1, .5, .25]})
    model = ModelArtifact(1, "1", model_spec, train, train.start_time, train.end_time, at(50), CODE, ENV,
        "OPAQUE_SYNTHETIC_JSON", hashlib.sha256(model_bytes).hexdigest(), len(model_bytes), AUDIT)
    (root / "model.json").write_bytes(model_bytes)
    scope = EvidenceScope(snapshot=snapshot, universe=EvaluationUniverse(snapshot.symbols, snapshot.venues, at(100), at(310)),
        split=main.sample_policy.to_record(), outcome=outcome.to_record(), quality_policy_id=main.data_policy.data_policy_id,
        sample_policy_id=main.sample_policy.sample_policy_id, regime_ids=(), execution_profile="SYNTHETIC_RESEARCH_ONLY",
        contamination_class="DESIGN_CONTAMINATED" if post_result else "PREVIOUSLY_SEEN")
    graph = ComponentGraph(hypothesis=hypothesis(), search_space=space, variant=main, feature_set=fs, model_artifact=model, scope=scope)
    selection_policy = SelectionPolicySpec(method="MANUAL_POST_RESULT_SELECTION" if post_result else "PREDECLARED_VARIANT_ID", component_graph_ids=(graph.component_graph_id,))
    selection_path = root / "selections.jsonl"
    selection = None
    if not post_result:
        selection = record_selection(planner, graph, selection_policy, selected_at=audit_at(2), path=selection_path)
    executor = SearchExecutor(planner, registry, code_identity=CODE, environment_identity=ENV)
    pids = list(registration["plans"])
    results = [executor.execute(space.search_space_id, pid, source=source, audit_time=audit_at(3 + n)) for n, pid in enumerate((pids[0], pids[0], pids[1]))]
    def interrupted():
        raise OSError("synthetic interruption")
    results.append(executor.execute(space.search_space_id, pids[2], source=EventReplaySource(interrupted, source.provenance, True), audit_time=audit_at(6)))
    assert [r["status"] for r in results] == ["COMPLETED", "COMPLETED", "INVALID", "ABORTED"], results
    if post_result:
        selection = record_selection(planner, graph, selection_policy, selected_at=audit_at(7), path=selection_path)
    return dict(root=root, planner=planner, graph=graph, selection=selection, selection_path=selection_path,
        policy=PromotionPolicySpec(allowed_contamination=("PREVIOUSLY_SEEN",)), source=source)


def component_evidence(context, component_id, claims, name, *, negative=False, insufficient=False, status="COMPLETED", minimum_samples=None, extra_outcome=None):
    """Create registered artificial study inputs and machine output using D3's writer."""
    root, planner, graph = context["root"], context["planner"], context["graph"]
    scope = graph.scope
    minimum_samples = graph.variant.sample_policy.minimum_samples if minimum_samples is None else minimum_samples
    binding = dict(component_id=component_id, scope_id=scope.scope_id, claims=sorted(claims))
    from backtest.alpha.search.example import assumptions
    a = assumptions()
    feature_id = component_id if component_id.startswith("feature:") else graph.variant.output_feature_id
    study = StudyManifest(1, graph.hypothesis.hypothesis_id, feature_id, scope.snapshot.dataset_snapshot_id,
        "M7_SYNTHETIC_" + name, scope.universe, scope.split, (), (str(scope.outcome["horizon_seconds"]),),
        {"method": "NONE"}, "EXPLICIT_NULL", audit_at(8))
    plan = StudyExecutionPlan(1, study.study_id, study.hypothesis_id, study.feature_id, study.dataset_snapshot_id,
        a.assumption_manifest_id, "AVAILABLE_TIME", [scope.outcome] + ([extra_outcome] if extra_outcome else []), scope.split, {"method": "NONE"}, {"m7_evidence": binding}, {},
        {"minimum_samples": minimum_samples, "sample_policy_id": scope.sample_policy_id}, {"policy_id": scope.quality_policy_id}, {}, "M7_SYNTHETIC_EQUALITY_V1", 731)
    session = GovernedStudySession(plan, study, planner.trials, planner.contamination, CODE, ENV)
    session.register_and_start(registered_at_utc=audit_at(8), started_at_utc=audit_at(8))
    record_exposure(session, "FORWARD_RETURN_RESULTS", audit_at(9))
    trial = session.complete(completed_at_utc=audit_at(10)) if status == "COMPLETED" else session.terminate(status=status, occurred_at_utc=audit_at(10))
    impl = next(b.implementation for b in graph.variant.bindings if b.feature.feature_id == study.feature_id)
    result = StudyResultIdentity(plan.execution_plan_id, trial.trial_id, study.dataset_snapshot_id, impl.implementation_id,
        a.assumption_manifest_id, CODE.to_record(), plan.random_seed)
    summary = dict(labels=LABELS, expected=[1, 2] if insufficient else [1, 2, 3], observed=[1, 2] if insufficient else [1, 2, -3 if negative else 3])
    bundle = write_study_artifacts(root=root / "studies", study_id=study.study_id, trial_id=trial.trial_id, result_identity=result,
        execution_plan=plan.to_record(), assumptions=a.to_record(), input_snapshot=scope.snapshot.to_record(),
        feature_rows=[{"fixture": 1}], outcome_rows=[{"fixture": 1}], summary=summary, stability={"labels": LABELS}, falsification={"labels": LABELS},
        verdict=fixture_verdict(summary, minimum_samples), report_markdown=" / ".join(LABELS) + "\nArtificial equality test; no empirical predictive evidence.")
    study_ref = "evidence/" + name + "-study.json"
    write_json(root / study_ref, study.to_record())
    reference = "evidence/" + name + ".json"
    members = [study_ref, "trials/trials.jsonl", "trials/status-events.jsonl"] + [relative(root, bundle.path / n) for n in bundle.hashes]
    model_path = "model.json" if component_id == graph.model_artifact.model_artifact_id else None
    if model_path:
        members.append(model_path)
    # Manifests are sealed only after the complete ledger is retained.
    return dict(reference=reference, family="SYNTHETIC_COMPONENT", component_id=component_id, scope=scope, claims=claims,
        payload=dict(study=study_ref, trial_id=trial.trial_id, trial_root="trials", result_manifest=relative(root, bundle.path / "result-manifest.json"),
            result_id=result.result_id, model_bytes=model_path), members=members)


def seal(context, requests):
    root, graph, planner = context["root"], context["graph"], context["planner"]
    manifests = []
    for request in requests:
        manifests.append((request["reference"], write_evidence_manifest(root, **request)))
    write_search_artifacts(planner, graph.search_space.search_space_id, root / "search-publication")
    proof = write_search_evidence(root, "search-proof.json", planner=planner, graph=graph,
        publication=root / "search-publication", selection_path=context["selection_path"])
    manifests.append(("search-proof.json", proof))
    for n, artifact in enumerate(graph.variant.artifacts):
        ref = "evidence/fit-" + str(n) + ".json"
        fit = write_evidence_manifest(root, ref, family="M6_FIT", component_id=artifact.transform_artifact_id,
            scope=graph.scope, claims=RULES["FITTED_TRANSFORM"], payload=dict(search_artifact_id=proof["artifact_id"], transform_artifact_id=artifact.transform_artifact_id), members=[])
        manifests.append((ref, fit))
    entries = {m["artifact_id"]: dict(root="evidence", manifest=ref, sha256=hashlib.sha256((root / ref).read_bytes()).hexdigest(), family=m["family"]) for ref, m in manifests}
    closure = derive_requirements(graph, context["policy"])
    links = []
    for req in closure.requirements:
        for _, manifest in manifests:
            if manifest["component_id"] == req.component_id and req.evidence_type in manifest["claims"]:
                links.append(EvidenceLink(1, "1", req, manifest["artifact_id"], entries[manifest["artifact_id"]]["sha256"], "SUPPORTED"))
    evidence = EvidenceGraphSpec(1, "1", closure.requirements, links, audit_at(11))
    context.update(index=EvidenceArtifactIndex(entries=entries), search_artifact_id=proof["artifact_id"], evidence=evidence)
    return context


@research_operation
def campaign(root):
    context = fixture(root)
    graph, policy = context["graph"], context["policy"]
    requests = [component_evidence(context, r["component_id"], policy.role_requirements[r["role"]], "component-" + str(n))
        for n, r in enumerate(graph.components()) if r["role"] in {"PRIMITIVE", "INTERACTION", "MODEL", "TRANSFORM", "REGIME"}]
    seal(context, requests)
    resolver = EvidenceResolver(context["index"], {"evidence": context["root"]})
    evidence = context["evidence"]
    missing = replace(evidence, links=tuple(l for l in evidence.links if l.requirement.component_id != graph.model_artifact.model_artifact_id), evidence_graph_id="")
    blocked = resolver.resolve(graph, policy, missing, context["selection"], search_artifact_id=context["search_artifact_id"])
    complete = resolver.resolve(graph, policy, evidence, context["selection"], search_artifact_id=context["search_artifact_id"])
    assert blocked.decision.payload["stage"] == "EVIDENCE_INCOMPLETE"
    assert complete.decision.payload["stage"] == "MODEL_RESEARCH_ELIGIBLE", (complete.resolved.payload["search_reason"],
        [(r["payload"]["resolved_assessment"], r["payload"]["reason"]) for r in complete.resolved.payload["links"] if r["payload"]["resolved_assessment"] != "SUPPORTED"])
    for name, run in (("model-missing", blocked), ("model-complete", complete)):
        write_promotion_bundle(run, Path(root) / name)
        verified = verify_promotion_bundle(Path(root) / name, artifact_roots={"evidence": root})
        assert verified.candidate.candidate_v2_id == run.candidate.candidate_v2_id
    return dict(labels=LABELS, stages=[blocked.decision.payload["stage"], complete.decision.payload["stage"]],
        candidate_v2_id=complete.candidate.candidate_v2_id, closure_id=complete.closure.requirement_closure_id,
        resolved_graph_id=complete.resolved.resolved_graph_id, search_space_id=graph.search_space.search_space_id,
        requirements=len(complete.closure.requirements), search_counts=thaw_json(complete.resolved.payload["search_lineage"]["audit"]["counts"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    print(json.dumps(campaign(parser.parse_args().output), indent=2))
