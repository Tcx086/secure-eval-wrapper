"""Authenticate retained M6 authorities and independently verify linked study bundles."""
from __future__ import annotations

from pathlib import Path

from backtest.alpha.architecture import SearchSpaceSpec, FactorGraphSpec, _order
from backtest.alpha.contracts import FeatureSetSpec
from backtest.alpha.search.contracts import SearchVariant, TransformSpec, TransformArtifact, require
from backtest.alpha.search.governance import SearchPlanner, search_audit, fit_audit, verify_search_artifacts
from backtest.discovery.models import StudyManifest, DatasetSnapshot
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.research.execution_plan import StudyExecutionPlan, validate_execution_plan_bindings
from backtest.discovery.trial_ledger import TrialLedger, ContaminationLedger
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.replay.contracts import timestamp
from .selection import journals, verify_selection
from .storage import json_record, hashes, read_bytes, write_evidence_manifest
from .contracts import RULES


def compiled_identity(variant):
    """Reconstruct M6's metadata commitment without loading/evaluating artifact code."""
    v = variant
    nodes = {b.feature.feature_id: b for b in v.bindings}
    interactions = {i.feature.feature_id: i for i in v.graph.interactions}
    dependencies = {fid: set(ports.values()) & nodes.keys() for fid, ports in v.graph.input_bindings.items()}
    for regime in v.regimes:
        dependencies[regime.regime_runtime_id] = {regime.input_feature_id}
    prefix = []
    for fid in v.graph.topological_order():
        ordinary = fid not in interactions
        if fid in v.transforms:
            spec = TransformSpec.from_record(v.transforms[fid])
            ordinary = spec.fitting_mode != "CAUSAL_STATEFUL" and not any(spec.lag_us)
        if fid in interactions and interactions[fid].parameters.get("regime_runtime_id"):
            dependencies[fid].add(interactions[fid].parameters["regime_runtime_id"])
        if ordinary and dependencies[fid] <= set(prefix):
            prefix.append(fid)
    bs = [nodes[fid] for fid in prefix]
    ports = {fid: v.graph.input_bindings[fid] for fid in prefix}
    sources = {d for p in ports.values() for d in p.values() if d in v.graph.factual_source_ids}
    base = FactorGraphSpec(1, "1", FeatureSetSpec(1, "m6-factual-prefix", "1", tuple(b.feature for b in bs), tuple(b.implementation for b in bs)),
        ports, tuple(sorted(sources)), tuple(prefix), {fid: v.graph.implementation_sha256[fid] for fid in prefix}, v.anchor)
    runtime = {b.runtime_code for b in bs}
    require(len(runtime) == 1, "mixed factor runtime identities")
    cid = semantic_id("compiled-search-variant", dict(variant=v.search_variant_id, graph=v.graph.factor_graph_id,
        prefix=base.factor_graph_id, order=_order(dependencies), runtime_code=next(iter(runtime))))
    return cid, {fid: base.factor_graph_id if fid in prefix else v.graph.factor_graph_id for fid in nodes}


def relative(root, path):
    path, root = Path(path).resolve(), Path(root).resolve()
    require(root in path.parents, "authority outside explicit evidence root")
    return path.relative_to(root).as_posix()


def search_members(root, planner, publication, selection_path):
    members = [relative(root, p) for p in journals(planner).values() if p.exists()]
    members.append(relative(root, selection_path))
    manifest = verify_search_artifacts(publication)
    members.extend(relative(root, Path(publication) / name) for name in ["manifest.json", *manifest["files"]])
    for entry in planner.results.records():
        r = entry.payload
        if r.get("detail"):
            members.extend(relative(root, planner.root / r["detail"]["path"] / name) for name in r["detail"]["files"])
            members.append(relative(root, planner.root / r["companion"]))
    return sorted(set(members))


def write_search_evidence(root, reference, *, planner, graph, publication, selection_path):
    paths = {name: relative(root, p) for name, p in journals(planner).items()}
    payload = dict(journals=paths, absent=sorted(name for name, p in journals(planner).items() if not p.exists()),
        publication=relative(root, Path(publication) / "manifest.json"), selection=relative(root, selection_path))
    return write_evidence_manifest(root, reference, family="M6_SEARCH", component_id=graph.search_space.search_space_id,
        scope=graph.scope, claims=RULES["SEARCH"], payload=payload,
        members=search_members(root, planner, publication, selection_path))


def load_planner(root, manifest):
    payload = manifest["payload"]
    paths = payload["journals"]
    require(set(paths) == {"programs", "bindings", "results", "lineages", "fits", "fit_attempts", "trials", "status_events", "inspections"}, "journal inventory incomplete")
    # Construct only known, existing ledger classes; none of their reads creates files.
    p = SearchPlanner(Path(root) / Path(paths["programs"]).parent,
        trial_ledger=TrialLedger(Path(root) / Path(paths["trials"]).parent),
        contamination_ledger=ContaminationLedger(Path(root) / paths["inspections"]))
    require({k: relative(root, v) for k, v in journals(p).items()} == paths, "journal locations do not match official authorities")
    for name, path in journals(p).items():
        if name in payload["absent"]:
            require(not path.exists() and paths[name] not in manifest["files"], "sealed absent journal changed")
        else:
            require(paths[name] in manifest["files"], "unanchored journal")
            read_bytes(root, paths[name], manifest["files"][paths[name]])
    require(len(p.programs.records()) <= 32 and len(p.bindings.records()) <= 256 and len(p.fit_attempts.records()) <= 64 and
        len(p.trials.records()) <= 2048 and len(p.contamination.records()) <= 4096, "search authority capacity")
    return p


def verify_search(root, manifest, graph, selection):
    from .adapters import verify_study_bundle
    p = load_planner(root, manifest)
    require(manifest["component_id"] == graph.search_space.search_space_id, "wrong search evidence target")
    programs = p.programs.records()
    by_id = {e.payload["space"]["search_space_id"]: e.payload for e in programs}
    require(len(by_id) == len(programs), "duplicate search registration")
    known_inspections = {i.inspection_id: i for i in p.contamination.records()}
    lineage = {e.payload["snapshot"]["dataset_snapshot_id"]: e.payload for e in p.lineages.records()}
    for e in p.lineages.records():
        DatasetSnapshot.from_record(e.payload["snapshot"])
        require(0 < len(e.payload["factual_ids"]) <= 10000, "invalid factual ancestry")
    seen_families = {}
    for program in by_id.values():
        space = SearchSpaceSpec.from_record(program["space"])
        policy = space.campaign.multiple_testing_policy
        require(set(policy) == {"method", "attempts_per_variant"} and policy["method"] == "DESCRIPTIVE_ONLY" and
            type(policy["attempts_per_variant"]) is int and 1 <= policy["attempts_per_variant"] <= 8 and
            0 < len(program["variants"]) <= 32, "unsupported search multiplicity/capacity policy")
        family_history = seen_families.setdefault(space.campaign.family, set())
        require((not family_history and space.parent_search_space_id is None) or space.parent_search_space_id in family_history,
            "search expansion omits retained family parent")
        family_history.add(space.search_space_id)
        require(set(program["variants"]) == set(program["plans"]) == set(program["studies"]) == set(program["assumptions"]) == set(space.variants), "search program membership incomplete")
        require(set(program["snapshots"]) <= lineage.keys(), "search dataset ancestry missing")
        require(set(space.prior_inspection_ids) <= known_inspections.keys(), "unknown prior inspection")
        priors = [i for i in p.relevant_inspections(program["snapshots"]) if timestamp(i.inspected_at_utc) < timestamp(space.created_at_utc)]
        require({i.inspection_id for i in priors} <= set(space.prior_inspection_ids), "known prior inspection omitted")
        for iid in space.prior_inspection_ids:
            require(timestamp(known_inspections[iid].inspected_at_utc) <= timestamp(space.created_at_utc), "registration predates declared inspection")
        visited, current = set(), space
        while current.parent_search_space_id:
            parent = current.parent_search_space_id
            require(parent in by_id and parent not in visited and len(visited) < 32, "missing/cyclic search expansion ancestry")
            visited.add(parent)
            ancestor = SearchSpaceSpec.from_record(by_id[parent]["space"])
            require(ancestor.campaign.family == space.campaign.family and set(ancestor.prior_inspection_ids) <= set(current.prior_inspection_ids) and
                timestamp(ancestor.created_at_utc) <= timestamp(current.created_at_utc), "expansion lineage mismatch")
            current = ancestor
        for pid, record in program["variants"].items():
            v = SearchVariant.from_record(record)
            plan = StudyExecutionPlan.from_record(program["plans"][pid])
            study = StudyManifest.from_record(program["studies"][pid])
            assumptions = AssumptionManifest.from_record(program["assumptions"][pid])
            validate_execution_plan_bindings(plan, study=study, assumptions=assumptions)
            require(pid == plan.execution_plan_id and canonical_json_bytes(v.choices()) == canonical_json_bytes(space.variants[pid]) and
                plan.split_spec.get("search_variant_id") == v.search_variant_id and study.planned_split_policy.get("search_variant_id") == v.search_variant_id and
                plan.feature_id == study.feature_id == v.output_feature_id and plan.dataset_snapshot_id in program["snapshots"], "variant/study/plan substitution")
            require(space.campaign.multiple_testing_policy["method"] == "DESCRIPTIVE_ONLY" and plan.result_policy_version == "M6_DESCRIPTIVE_DISTRIBUTION_V1", "unsupported search statistical policy")
            require(DatasetSnapshot.from_record(program["snapshots"][plan.dataset_snapshot_id]).dataset_snapshot_id == plan.dataset_snapshot_id, "search snapshot mismatch")
    program = p.program(graph.search_space.search_space_id).payload
    require(SearchSpaceSpec.from_record(program["space"]).search_space_id == graph.search_space.search_space_id, "wrong search space")
    matches = [pid for pid, v in program["variants"].items() if v["search_variant_id"] == graph.variant.search_variant_id]
    require(len(matches) == 1, "selected variant not registered exactly once")
    selected_pid = matches[0]
    require(SearchVariant.from_record(program["variants"][selected_pid]).semantic_payload() == graph.variant.semantic_payload() and
        program["plans"][selected_pid]["dataset_snapshot_id"] == graph.scope.snapshot.dataset_snapshot_id and
        program["studies"][selected_pid]["hypothesis_id"] == graph.hypothesis.hypothesis_id, "selected composition/dataset mismatch")
    audit = search_audit(p, graph.search_space.search_space_id)
    for sid, program in by_id.items():
        for pid in program["variants"]:
            require(sum(a["search_space_id"] == sid and a["execution_plan_id"] == pid for a in audit["attempts"]) <=
                program["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"], "frozen variant attempt budget exceeded")
    require(all(row["status"] in {"COMPLETED", "INVALID", "ABORTED"} for row in audit["transform_fits"]), "search contains incomplete FIT attempts")
    for attempt in audit["attempts"]:
        program = by_id[attempt["search_space_id"]]
        pid = attempt["execution_plan_id"]
        trial = p.trials.get(attempt["trial_id"])
        study = StudyManifest.from_record(program["studies"][pid])
        for field in ("study_id", "feature_id", "hypothesis_id", "dataset_snapshot_id"):
            require(getattr(trial, field) == getattr(study, field), "trial/study join mismatch")
        r = attempt["result"]
        if r:
            for field in ("search_space_id", "search_variant_id", "execution_plan_id", "study_id", "trial_id", "trial_sequence", "session_id"):
                require(r[field] == attempt[field], "result/attempt join mismatch")
        if r and r["status"] == "COMPLETED":
            require(r.get("inspection_id") in known_inspections and known_inspections[r["inspection_id"]].study_id == trial.study_id, "attempt inspection missing")
            result, _, _, _ = verify_study_bundle(p.root / r["detail"]["path"], r["detail"]["files"]["result-manifest.json"], study, trial)
            implementation = next(b["implementation"]["implementation_id"] for b in program["variants"][pid]["bindings"] if b["feature"]["feature_id"] == study.feature_id)
            require(result.result_id == r["detail"]["result_id"] and result.feature_implementation_id == implementation, "attempt result identity mismatch")
            companion = json_record(p.root, r["companion"], r["companion_sha256"])
            cid, graph_ids = compiled_identity(SearchVariant.from_record(program["variants"][pid]))
            require(r["compiled_id"] == cid == companion["checkpoint"]["compiled_id"] and
                all(o["factor_graph_id"] == graph_ids[o["feature_id"]] for o in companion["observations"]), "compiled observation graph substitution")
    require(any(a["search_space_id"] == graph.search_space.search_space_id and a["search_variant_id"] == graph.variant.search_variant_id and a["status"] == "COMPLETED" and
        timestamp(p.trials.get(a["trial_id"]).registered_at_utc) >= timestamp(selection.selected_at)
        for a in audit["attempts"]) or selection.rationale_class == "POST_RESULT" and
        any(a["search_space_id"] == graph.search_space.search_space_id and a["search_variant_id"] == graph.variant.search_variant_id and a["status"] == "COMPLETED" for a in audit["attempts"]), "selected variant has no valid completed execution")
    require(not audit["counts"]["attempt_registered"] and not audit["counts"]["running"], "search contains incomplete attempts")
    publication = Path(root) / Path(manifest["payload"]["publication"]).parent
    published = verify_search_artifacts(publication)
    require(published["search_space_id"] == graph.search_space.search_space_id, "search publication substitution")
    expected = {"audit/search-attempts.json": audit["attempts"], "audit/degrees-of-freedom.json": audit["dimensions"],
        "audit/contamination.json": audit["contamination"], "audit/multiplicity.json": audit["multiplicity"],
        "audit/transform-fits.json": audit["transform_fits"], "results/variant-index.json": {k: audit[k] for k in ("labels", "registered_variants", "counts", "selected_ids")}}
    for name, value in expected.items():
        require(canonical_json_bytes(json_record(publication, name, published["files"][name])) == canonical_json_bytes(value), "published audit does not reproduce retained authority")
    members = search_members(root, p, publication, Path(root) / manifest["payload"]["selection"])
    require(set(members) == set(manifest["files"]), "external search evidence closure incomplete")
    contamination = verify_selection(p, graph, selection, Path(root) / manifest["payload"]["selection"])
    # Lists with unordered semantics are canonicalized without altering trial/plan order.
    audit["registered_variants"] = sorted(audit["registered_variants"], key=lambda r: (r["search_space_id"], r["execution_plan_id"]))
    audit["selected_ids"] = [graph.variant.search_variant_id]
    result = dict(search_space_id=graph.search_space.search_space_id, campaign_id=graph.search_space.campaign.campaign_id,
        search_variant_id=graph.variant.search_variant_id, selection_record_id=selection.selection_record_id,
        composition_id=graph.component_graph_id, contamination_class=contamination, audit=audit,
        manifest_id=manifest["artifact_id"], journal_digests={name: manifest["files"].get(path) for name, path in manifest["payload"]["journals"].items()},
        expansion_ids=sorted(by_id))
    result["search_lineage_id"] = semantic_id("search-lineage", result)
    return result, p


def verify_fit(planner, artifact, graph):
    artifact = TransformArtifact.from_record(artifact.to_record())
    matches = [row for row in fit_audit(planner) if row["binding"]["trial_id"] == artifact.fit_trial_id]
    require(len(matches) == 1 and matches[0]["status"] == "COMPLETED", "FIT trial incomplete/invalid")
    row = matches[0]
    require(TransformArtifact.from_record(row["result"]["artifact"]).transform_artifact_id == artifact.transform_artifact_id, "FIT artifact substitution")
    plan = StudyExecutionPlan.from_record(row["binding"]["plan"])
    study = StudyManifest.from_record(row["binding"]["study"])
    trial = planner.trials.get(artifact.fit_trial_id)
    require(plan.execution_plan_id == artifact.fit_execution_plan_id and plan.study_id == study.study_id == trial.study_id and
        plan.dataset_snapshot_id == study.dataset_snapshot_id == trial.dataset_snapshot_id == artifact.training_snapshot.dataset_snapshot_id and
        plan.feature_id == study.feature_id == trial.feature_id == artifact.spec.input_feature_ids[0] and
        plan.hypothesis_id == study.hypothesis_id == trial.hypothesis_id and
        trial.code_identity == artifact.code_identity and trial.environment_identity == artifact.environment_identity, "FIT provenance mismatch")
    require(plan.research_clock.value == "AVAILABLE_TIME" and
        tuple(dict(o) for o in plan.outcome_specs) == ({"kind": "TRANSFORM_FIT"},), "FIT plan is not non-predictive training")
    lineage = [e.payload for e in planner.lineages.records() if e.payload["snapshot"]["dataset_snapshot_id"] == artifact.training_snapshot.dataset_snapshot_id]
    require(len(lineage) == 1 and DatasetSnapshot.from_record(lineage[0]["snapshot"]).dataset_snapshot_id == artifact.training_snapshot.dataset_snapshot_id,
        "FIT training ancestry missing")
    require(any(i.study_id == study.study_id and i.dataset_snapshot_id == artifact.training_snapshot.dataset_snapshot_id
        for i in planner.contamination.records()), "FIT exposure missing")
    request = dict(transform_spec_id=artifact.spec.transform_spec_id, training_start=artifact.training_start,
        training_end=artifact.training_end, information_cutoff=artifact.information_cutoff)
    require(canonical_json_bytes(plan.binning_spec) == canonical_json_bytes({"transform_fit": request}) and
        TransformArtifact.from_record(row["result"]["artifact"]).spec == artifact.spec and
        TransformSpec.from_record(row["binding"]["transform_spec"]) == artifact.spec and
        timestamp(graph.scope.universe.start_time) > artifact.information_cutoff, "FIT plan/range/separation mismatch")
    return dict(trial_id=trial.trial_id, trial_status=trial.status.value, plan_id=plan.execution_plan_id,
        transform_artifact_id=artifact.transform_artifact_id, training_snapshot_id=artifact.training_snapshot.dataset_snapshot_id,
        parameter_sha256=artifact.artifact_sha256, assessment="SUPPORTED", sample_status="NOT_APPLICABLE_NON_PREDICTIVE_FIT")
