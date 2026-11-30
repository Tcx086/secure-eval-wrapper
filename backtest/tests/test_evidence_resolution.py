"""M7 trust-boundary regressions. Every fixture remains non-evidentiary."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from backtest.alpha.architecture import EvidenceGraphSpec, EvidenceLink, EvidenceRequirement
from backtest.alpha.evidence import (
    ComponentGraph, EvidenceArtifactIndex, EvidenceResolver, PromotionPolicySpec,
    SelectionPolicySpec, derive_requirements, record_selection, write_promotion_bundle, verify_promotion_bundle,
)
from backtest.alpha.evidence.example import fixture, component_evidence, seal, audit_at
from backtest.alpha.evidence.storage import hashes, json_record
from backtest.alpha.evidence.selection import selection_journal
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import DiscoveryValidationError, thaw_json


def build(root, post=False):
    c = fixture(root, post_result=post)
    requests = [component_evidence(c, r["component_id"], c["policy"].role_requirements[r["role"]], "positive-" + str(n))
        for n, r in enumerate(c["graph"].components()) if r["role"] in {"PRIMITIVE", "INTERACTION", "MODEL", "TRANSFORM", "REGIME"}]
    model = c["graph"].model_artifact.model_artifact_id
    requests += [component_evidence(c, model, ("MODEL_OOS",), name, **kw) for name, kw in (
        ("negative", {"negative": True}), ("insufficient", {"insufficient": True}),
        ("aborted", {"status": "ABORTED"}), ("invalid", {"status": "INVALID"}))]
    requests.append(component_evidence(c, c["graph"].variant.artifacts[0].transform_artifact_id,
        c["policy"].role_requirements["FITTED_TRANSFORM"], "fake-fit"))
    primitive = next(r["component_id"] for r in c["graph"].components() if r["role"] == "PRIMITIVE")
    d3 = component_evidence(c, primitive, ("INFORMATION", "STABILITY", "SAMPLE_ADEQUACY"), "d3-factor")
    d3["family"] = "D3_STUDY"
    requests.append(d3)
    requests.append(component_evidence(c, model, ("MODEL_OOS",), "bad-minimum", minimum_samples=1))
    requests.append(component_evidence(c, model, ("MODEL_OOS",), "bad-outcome", extra_outcome={**c["graph"].scope.outcome, "horizon_seconds": 30}))
    seal(c, requests)
    c["all_evidence"] = c["evidence"]
    c["evidence"] = replace(c["evidence"], links=tuple(l for l in c["evidence"].links
        if Path(c["index"].entries[l.artifact_id]["manifest"]).stem not in {"negative", "insufficient", "aborted", "invalid", "fake-fit", "d3-factor", "bad-minimum", "bad-outcome"}), evidence_graph_id="")
    return c


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    return build(tmp_path_factory.mktemp("e") / "b")


@pytest.fixture
def copied(base, tmp_path_factory):
    root = tmp_path_factory.mktemp("e") / "c"
    shutil.copytree(base["root"], root)
    return {**base, "root": root}


def resolve(c, *, evidence=None, graph=None, policy=None, selection=None, index=None):
    return EvidenceResolver(index or c["index"], {"evidence": c["root"]}).resolve(
        graph or c["graph"], policy or c["policy"], evidence or c["evidence"], selection or c["selection"], search_artifact_id=c["search_artifact_id"])


def model_link(c):
    return next(l for l in c["evidence"].links if l.requirement.evidence_type == "MODEL_OOS")


def rows(run, kind):
    return [r for r in run.resolved.payload["coverage"] if r["evidence_type"] == kind]


def rewrite(c, aid, mutate):
    """Adversary can rehash its wrapper, but cannot substitute underlying provenance."""
    entries = thaw_json(c["index"].entries)
    entry = entries.pop(aid)
    path = c["root"] / entry["manifest"]
    m = json.loads(path.read_bytes())
    mutate(m)
    m.pop("artifact_id")
    m["artifact_id"] = semantic_id("evidence-artifact", m)
    path.write_bytes(canonical_json_bytes(m) + b"\n")
    entry["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    entry["family"] = m["family"]
    entries[m["artifact_id"]] = entry
    c["index"] = EvidenceArtifactIndex(entries=entries)
    c["evidence"] = replace(c["evidence"], links=tuple(replace(l, artifact_id=m["artifact_id"], manifest_sha256=entry["sha256"], evidence_link_id="")
        if l.artifact_id == aid else l for l in c["evidence"].links), evidence_graph_id="")
    if aid == c["search_artifact_id"]:
        c["search_artifact_id"] = m["artifact_id"]
    return m


def test_complete_and_missing_model_bundle(base, tmp_path_factory):
    complete = resolve(base)
    assert complete.decision.payload["stage"] == "MODEL_RESEARCH_ELIGIBLE"
    assert complete.candidate.payload["contamination_class"] == "PREVIOUSLY_SEEN"
    assert len(complete.closure.requirements) == 22
    lineage = complete.resolved.payload["search_lineage"]
    assert lineage["audit"]["counts"]["unexecuted"] == 1
    assert lineage["audit"]["counts"]["invalid"] == lineage["audit"]["counts"]["aborted"] == 1
    assert lineage["audit"]["multiplicity"]["status"] == "NOT_APPLICABLE_DESCRIPTIVE_ONLY"
    assert all(v is None for v in lineage["audit"]["multiplicity"]["raw_p_values"])
    root = tmp_path_factory.mktemp("bundle") / "output"
    write_promotion_bundle(complete, root)
    replay = verify_promotion_bundle(root, artifact_roots={"evidence": base["root"]})
    assert replay.candidate == complete.candidate
    with pytest.raises(FileExistsError):
        write_promotion_bundle(complete, root)


def test_rehashed_coverage_report_cannot_invent_promotion(base, tmp_path):
    root = tmp_path/"publication"
    write_promotion_bundle(resolve(base), root)
    (root/"report/coverage.md").write_text("LIVE READY\n", encoding="utf-8")
    manifest = json_record(root, "manifest.json")
    manifest["files"] = hashes(root, manifest["files"])
    manifest["promotion_bundle_id"] = semantic_id("promotion-bundle", {k:v for k,v in manifest.items() if k != "promotion_bundle_id"})
    (root/"manifest.json").write_bytes(canonical_json_bytes(manifest)+b"\n")
    with pytest.raises(DiscoveryValidationError, match="coverage report"):
        verify_promotion_bundle(root, artifact_roots={"evidence":base["root"]})


@pytest.mark.parametrize("missing", ["MODEL", "INTERACTION", "PRIMITIVE", "FITTED_TRANSFORM", "SEARCH"])
def test_ancestor_support_never_closes_missing_component(base, missing):
    ids = {r["component_id"] for r in base["graph"].components() if r["role"] == missing}
    e = replace(base["evidence"], links=tuple(l for l in base["evidence"].links if l.requirement.component_id not in ids), evidence_graph_id="")
    result = resolve(base, evidence=e)
    assert result.decision.payload["stage"] == "EVIDENCE_INCOMPLETE"
    assert all(r["status"] == "UNRESOLVED" for r in result.resolved.payload["coverage"] if r["component_id"] in ids)


def test_omitted_requirement_derived_independently_and_extra_positive_no_compensation(base):
    omitted = model_link(base).requirement
    extra = EvidenceRequirement(1, "M7_V1", base["graph"].model_artifact.model_artifact_id, "CALIBRATION", "CALIBRATION", base["graph"].scope.scope_id)
    e = replace(base["evidence"], requirements=tuple(r for r in base["evidence"].requirements if r != omitted) + (extra,),
        links=tuple(l for l in base["evidence"].links if l.requirement != omitted), evidence_graph_id="")
    r = resolve(base, evidence=e)
    assert rows(r, "MODEL_OOS")[0]["blocking_reason"] == "REQUIREMENT_OMITTED"
    assert r.closure == derive_requirements(base["graph"], base["policy"])


@pytest.mark.parametrize("name,state", [("negative", "UNSUPPORTED"), ("insufficient", "UNSUPPORTED"), ("aborted", "UNSUPPORTED"), ("invalid", "INVALID")])
def test_machine_overrides_supported_declaration_and_preserves_conflicts(base, name, state):
    bad = next(l for l in base["all_evidence"].links if Path(base["index"].entries[l.artifact_id]["manifest"]).stem == name)
    assert bad.assessment == "SUPPORTED"
    e = replace(base["evidence"], links=tuple(base["evidence"].links) + (bad,), evidence_graph_id="")
    result = resolve(base, evidence=e)
    assert rows(result, "MODEL_OOS")[0]["status"] == state
    assert len(rows(result, "MODEL_OOS")[0]["evidence_link_ids"]) == 2
    assert any(c["requirement_id"] == bad.requirement.requirement_id for c in result.resolved.payload["conflicts"])
    assert result.decision.payload["stage"] == "EVIDENCE_INCOMPLETE"


@pytest.mark.parametrize("change", ["manifest_digest", "manifest_bytes", "member", "missing", "artifact_id", "study", "trial", "component", "snapshot", "schema", "inner_schema", "scope", "model_bytes", "unknown_family"])
def test_external_artifact_matrix(copied, change):
    c = copied
    link = model_link(c)
    entry = c["index"].entries[link.artifact_id]
    m = json_record(c["root"], entry["manifest"])
    if change == "manifest_digest":
        e = replace(c["evidence"], links=tuple(replace(l, manifest_sha256="0" * 64, evidence_link_id="") if l == link else l for l in c["evidence"].links), evidence_graph_id="")
        c["evidence"] = e
    elif change == "manifest_bytes":
        with (c["root"] / entry["manifest"]).open("ab") as f:
            f.write(b" ")
    elif change in {"member", "missing", "model_bytes"}:
        path = c["root"] / (m["payload"]["result_manifest"] if change != "model_bytes" else "model.json")
        if change == "missing":
            path.unlink()
        else:
            path.write_bytes(b"tampered")
    elif change == "artifact_id":
        entries = thaw_json(c["index"].entries)
        wrong = "evidence-artifact:" + "0" * 64
        entries[wrong] = entries[link.artifact_id]
        c["index"] = EvidenceArtifactIndex(entries=entries)
        c["evidence"] = replace(c["evidence"], links=tuple(replace(l, artifact_id=wrong, evidence_link_id="") if l == link else l for l in c["evidence"].links), evidence_graph_id="")
    else:
        def edit(m):
            if change == "study":
                other = next(c["root"].glob("evidence/d3-factor-study.json"))
                m["payload"]["study"] = other.relative_to(c["root"]).as_posix()
                m["files"].update(hashes(c["root"], [m["payload"]["study"]]))
            elif change == "trial":
                m["payload"]["trial_id"] = c["planner"].trials.records()[0].trial_id
            elif change == "component":
                m["component_id"] = c["graph"].hypothesis.hypothesis_id
            elif change == "snapshot":
                m["scope"]["snapshot"]["dataset_snapshot_id"] = "dataset-snapshot:" + "0" * 64
            elif change == "scope":
                m["scope"]["outcome"]["horizon_seconds"] = 30
            elif change == "schema":
                m["schema_version"] = 2
            elif change == "inner_schema":
                path = c["root"] / m["payload"]["result_manifest"]
                inner = json.loads(path.read_bytes())
                inner["schema_version"] = 2
                path.write_bytes(canonical_json_bytes(inner) + b"\n")
                m["files"].update(hashes(c["root"], [m["payload"]["result_manifest"]]))
            else:
                m["family"] = "UNKNOWN_RESOLVER"
        rewrite(c, link.artifact_id, edit)
    r = resolve(c)
    assert rows(r, "MODEL_OOS")[0]["status"] != "SUPPORTED"
    assert r.decision.payload["stage"] == "EVIDENCE_INCOMPLETE"
    if change == "unknown_family":
        assert any(x["payload"]["reason"] == "UNSUPPORTED_RESOLVER" for x in r.resolved.payload["links"])


@pytest.mark.parametrize("field,value", [("venues", ("OKX",)), ("symbols", ("ETHUSDT",)), ("horizon", 30)])
def test_exact_scope_no_transfer(base, field, value):
    link = model_link(base)
    scope = base["graph"].scope
    if field == "horizon":
        other = replace(scope, outcome={**scope.outcome, "horizon_seconds": value}, scope_id="")
    else:
        other = replace(scope, universe=replace(scope.universe, **{field: value}), scope_id="")
    req = replace(link.requirement, scope_id=other.scope_id, requirement_id="")
    e = replace(base["evidence"], requirements=tuple(base["evidence"].requirements) + (req,),
        links=tuple(l for l in base["evidence"].links if l != link) + (replace(link, requirement=req, evidence_link_id=""),), evidence_graph_id="")
    assert rows(resolve(base, evidence=e), "MODEL_OOS")[0]["status"] == "UNRESOLVED"


@pytest.mark.parametrize("journal", ["governance/attempt-bindings.jsonl", "governance/attempt-results.jsonl", "governance/programs.jsonl", "governance/dataset-lineage.jsonl", "trials/trials.jsonl", "inspections.jsonl", "selections.jsonl", "search-publication/manifest.json"])
def test_missing_search_authorities_block(copied, journal):
    (copied["root"] / journal).unlink()
    assert resolve(copied).resolved.payload["search_status"] == "INVALID"


@pytest.mark.parametrize("field", ["component_graph_id", "search_variant_id", "search_space_id", "selected_at", "visible_inspection_ids"])
def test_selection_substitution_rejected(base, field):
    s = base["selection"]
    if field == "selected_at":
        value = audit_at(0)
    elif field == "visible_inspection_ids":
        value = (base["planner"].contamination.records()[0].inspection_id,)
    else:
        value = getattr(s, field).split(":")[0] + ":" + "0" * 64
    if field == "component_graph_id":
        with pytest.raises(DiscoveryValidationError):
            replace(s, **{field: value}, selection_record_id="")
    else:
        altered = replace(s, **{field: value}, selection_record_id="")
        assert resolve(base, selection=altered).resolved.payload["search_status"] == "INVALID"


def test_selection_gateway_rejects_backdating_and_predeclaration_after_exposure(base, tmp_path_factory):
    c = base
    with pytest.raises(DiscoveryValidationError, match="backdates"):
        record_selection(c["planner"], c["graph"], c["selection"].policy, selected_at=audit_at(2), path=tmp_path_factory.mktemp("s") / "s.jsonl")
    with pytest.raises(DiscoveryValidationError, match="predeclared"):
        record_selection(c["planner"], c["graph"], c["selection"].policy, selected_at=audit_at(20), path=tmp_path_factory.mktemp("s") / "s.jsonl")


def test_post_result_selection_disclosed_and_policy_can_allow_research(tmp_path_factory):
    c = build(tmp_path_factory.mktemp("post") / "b", True)
    blocked = resolve(c)
    assert blocked.resolved.payload["search_status"] == "SUPPORTED"
    assert blocked.candidate.payload["contamination_class"] == "DESIGN_CONTAMINATED"
    assert "CONTAMINATION_POLICY" in blocked.decision.payload["blocking_requirements"]
    policy = replace(c["policy"], allowed_contamination=("DESIGN_CONTAMINATED",), promotion_policy_id="")
    allowed = resolve(c, policy=policy)
    assert allowed.decision.payload["stage"] == "MODEL_RESEARCH_ELIGIBLE"
    assert allowed.candidate.candidate_v2_id != blocked.candidate.candidate_v2_id
    omitted = replace(c["selection"], visible_inspection_ids=(), selection_record_id="")
    selection_journal(c["selection_path"]).append(omitted)
    rewrite(c, c["search_artifact_id"], lambda m: m["files"].update(hashes(c["root"], ["selections.jsonl"])))
    invalid = resolve(c, selection=omitted)
    assert "omitted known inspection" in invalid.resolved.payload["search_reason"]


def test_policy_version_and_complete_rules(base):
    original = resolve(base)
    altered = resolve(base, policy=replace(base["policy"], version="2", promotion_policy_id=""))
    assert original.closure.requirement_closure_id != altered.closure.requirement_closure_id
    assert original.decision.promotion_decision_id != altered.decision.promotion_decision_id
    assert original.candidate.candidate_v2_id != altered.candidate.candidate_v2_id
    with pytest.raises(DiscoveryValidationError):
        replace(base["policy"], role_requirements={**base["policy"].role_requirements, "MODEL": ()}, promotion_policy_id="")
    assert "UNEXECUTED_VARIANTS" in resolve(base, policy=replace(base["policy"], unexecuted_variants="BLOCK", promotion_policy_id="")).decision.payload["blocking_requirements"]
    assert "CONTAMINATION_POLICY" in resolve(base, policy=PromotionPolicySpec()).decision.payload["blocking_requirements"]


def test_exact_model_feature_set_and_variant_composition(base):
    g = base["graph"]
    changed_model = replace(g.model_artifact, artifact_sha256="0" * 64, model_artifact_id="")
    other = replace(g, model_artifact=changed_model, component_graph_id="")
    assert other.component_graph_id != g.component_graph_id
    assert all(r.component_id == changed_model.model_artifact_id for r in derive_requirements(other, base["policy"]).requirements if r.evidence_type == "MODEL_OOS")
    with pytest.raises(DiscoveryValidationError, match="unregistered"):
        replace(g, variant=replace(g.variant, max_history=60, search_variant_id=""), component_graph_id="")
    with pytest.raises(DiscoveryValidationError, match="feature set"):
        replace(g, feature_set=replace(g.feature_set, features=tuple(reversed(g.feature_set.features)), implementations=tuple(reversed(g.feature_set.implementations)), feature_set_id=""), component_graph_id="")


@pytest.mark.parametrize("reference", ["../model.json", "/model.json", "C" + ":/model.json", "evidence\\file.json"])
def test_artifact_containment(copied, reference):
    aid = model_link(copied).artifact_id
    entries = thaw_json(copied["index"].entries)
    entries[aid]["manifest"] = reference
    assert resolve(copied, index=EvidenceArtifactIndex(entries=entries)).decision.payload["stage"] == "EVIDENCE_INCOMPLETE"


def test_determinism_fresh_process_mapping_order_and_audit_metadata(base, tmp_path_factory):
    original = resolve(base)
    g = base["graph"]
    reordered = ComponentGraph.from_record(dict(reversed(list(g.to_record().items()))))
    e = replace(base["evidence"], links=tuple(reversed(base["evidence"].links)), requirements=tuple(reversed(base["evidence"].requirements)), created_at_utc=audit_at(55), evidence_graph_id="")
    index = EvidenceArtifactIndex(entries=dict(reversed(list(base["index"].entries.items()))))
    again = resolve(base, graph=reordered, evidence=e, index=index)
    assert original.candidate == again.candidate
    assert original.resolved == again.resolved
    root = tmp_path_factory.mktemp("fresh") / "publication"
    write_promotion_bundle(original, root)
    code = "from backtest.alpha.evidence import verify_promotion_bundle; import sys; r=verify_promotion_bundle(sys.argv[1], artifact_roots={'evidence':sys.argv[2]}); print(r.candidate.candidate_v2_id)"
    output = subprocess.check_output([sys.executable, "-c", code, str(root), str(base["root"])], text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert output.strip() == original.candidate.candidate_v2_id


def test_publication_rechecks_external_authority(copied, tmp_path_factory):
    run = resolve(copied)
    root = tmp_path_factory.mktemp("verify") / "p"
    write_promotion_bundle(run, root)
    (copied["root"] / "model.json").write_bytes(b"changed outside publication")
    with pytest.raises(DiscoveryValidationError, match="reproduce"):
        verify_promotion_bundle(root, artifact_roots={"evidence": copied["root"]})


def test_synthetic_study_cannot_replace_fit_authority(base):
    fake = [l for l in base["all_evidence"].links if Path(base["index"].entries[l.artifact_id]["manifest"]).stem == "fake-fit"]
    fit_id = base["graph"].variant.artifacts[0].transform_artifact_id
    evidence = replace(base["evidence"], links=tuple(l for l in base["evidence"].links if l.requirement.component_id != fit_id) + tuple(fake), evidence_graph_id="")
    result = resolve(base, evidence=evidence)
    assert rows(result, "FIT_PROVENANCE")[0]["status"] == "INVALID"
    assert result.decision.payload["stage"] == "EVIDENCE_INCOMPLETE"


def test_d3_study_adapter_authenticates_factor_only(base):
    links = tuple(l for l in base["all_evidence"].links if Path(base["index"].entries[l.artifact_id]["manifest"]).stem == "d3-factor")
    evidence = replace(base["evidence"], links=tuple(base["evidence"].links) + links, evidence_graph_id="")
    result = resolve(base, evidence=evidence)
    assert result.decision.payload["stage"] == "MODEL_RESEARCH_ELIGIBLE"
    resolved = [r["payload"] for r in result.resolved.payload["links"] if r["payload"]["link_id"] in {l.evidence_link_id for l in links}]
    assert len(resolved) == 3 and all(r["artifact_type"] == "D3_STUDY" and r["authentication_status"] == "VERIFIED" for r in resolved)


@pytest.mark.parametrize("name", ["bad-minimum", "bad-outcome"])
def test_policy_identifier_cannot_hide_different_numerics_or_outcomes(base, name):
    link = next(l for l in base["all_evidence"].links if Path(base["index"].entries[l.artifact_id]["manifest"]).stem == name)
    evidence = replace(base["evidence"], links=tuple(l for l in base["evidence"].links if l.requirement.evidence_type != "MODEL_OOS") + (link,), evidence_graph_id="")
    run = resolve(base, evidence=evidence)
    assert rows(run, "MODEL_OOS")[0]["status"] == "INVALID"
    assert any(r["payload"]["reason"] == "study split/target/quality/sample scope mismatch" for r in run.resolved.payload["links"])


def test_model_horizon_must_match_sample_policy(base):
    g = base["graph"]
    outcome = replace(g.model_artifact.model_spec.outcome, horizon_seconds=30)
    model = replace(g.model_artifact, model_spec=replace(g.model_artifact.model_spec, outcome=outcome, model_spec_id=""), model_artifact_id="")
    with pytest.raises(DiscoveryValidationError, match="horizons differ"):
        replace(g, model_artifact=model, scope=replace(g.scope, outcome=outcome.to_record(), scope_id=""), component_graph_id="")


def test_graph_and_model_audit_timestamps_do_not_change_candidate(base):
    g = base["graph"]
    changed = replace(g, variant=replace(g.variant, graph=replace(g.variant.graph, created_at_utc=audit_at(30), factor_graph_id=""), search_variant_id=""),
        model_artifact=replace(g.model_artifact, trained_at_utc=audit_at(40), model_artifact_id=""), component_graph_id="")
    assert changed.component_graph_id == g.component_graph_id
    assert resolve(base, graph=changed).candidate == resolve(base).candidate


def test_cycle_unknown_dependencies_and_capacity_rejected(base):
    graph = base["graph"].variant.graph
    fid = graph.feature_set.features[0].feature_id
    ports = {k: dict(v) for k, v in graph.input_bindings.items()}
    ports[fid] = {p: fid for p in ports[fid]}
    # A self-edge is never an admissible way to resolve component dependencies.
    with pytest.raises(DiscoveryValidationError):
        replace(graph, input_bindings=ports, factor_graph_id="")
    ports[fid] = {p: "feature:" + "0" * 64 for p in ports[fid]}
    with pytest.raises(DiscoveryValidationError, match="unknown"):
        replace(graph, input_bindings=ports, factor_graph_id="")
    with pytest.raises(DiscoveryValidationError, match="roots"):
        EvidenceResolver(base["index"], {})
    with pytest.raises(DiscoveryValidationError, match="optimizer"):
        SelectionPolicySpec(method="BEST_SHARPE", component_graph_ids=(base["graph"].component_graph_id,))


def test_fit_artifact_substitution_and_model_retraining_need_new_evidence(base):
    g = base["graph"]
    artifact = g.variant.artifacts[0]
    changed = replace(artifact, code_identity=replace(artifact.code_identity, backtest_git_head="e" * 40), transform_artifact_id="")
    with pytest.raises(DiscoveryValidationError):
        replace(g, variant=replace(g.variant, artifacts=(changed,), search_variant_id=""), component_graph_id="")


def test_expansion_provenance_and_missing_parent(tmp_path_factory):
    from backtest.alpha.search.example import search_registration, CODE, ENV
    from backtest.alpha.search.governance import SearchExecutor
    from backtest.factors.registry import FactorRegistry
    from backtest.discovery.identity import canonical_sha256
    import backtest
    c = fixture(tmp_path_factory.mktemp("exp") / "b")
    old = c["graph"]
    prior = tuple(i.inspection_id for i in c["planner"].relevant_inspections([old.scope.snapshot.dataset_snapshot_id]))
    space, registration = search_registration([old.variant], c["source"], parent=old.search_space.search_space_id,
        prior=prior, reason="explicit post-inspection fixture expansion", created=audit_at(7))
    c["planner"].register(space, **registration)
    c["graph"] = replace(old, search_space=space, scope=replace(old.scope, contamination_class="DESIGN_CONTAMINATED", scope_id=""), component_graph_id="")
    policy = SelectionPolicySpec(method="MANUAL_POST_RESULT_SELECTION", component_graph_ids=(c["graph"].component_graph_id,))
    c["selection"] = record_selection(c["planner"], c["graph"], policy, selected_at=audit_at(8), path=c["selection_path"])
    registry = FactorRegistry(c["root"] / "registry", Path(backtest.__file__).parent)
    result = SearchExecutor(c["planner"], registry, code_identity=CODE, environment_identity=ENV).execute(
        space.search_space_id, next(iter(registration["plans"])), source=c["source"], audit_time=audit_at(9))
    assert result["status"] == "COMPLETED"
    seal(c, [])
    run = resolve(c)
    assert run.resolved.payload["search_status"] == "SUPPORTED", run.resolved.payload["search_reason"]
    lineage = run.resolved.payload["search_lineage"]
    assert len(lineage["expansion_ids"]) == 2
    assert lineage["audit"]["counts"]["registered"] == 5
    assert lineage["audit"]["multiplicity"]["registered_studies"] == 15
    path = c["root"] / "governance/programs.jsonl"
    envelope = json.loads(path.read_text().splitlines()[-1])
    envelope.update(sequence=1, previous_entry_sha256=None)
    envelope["entry_sha256"] = canonical_sha256({k: v for k, v in envelope.items() if k != "entry_sha256"})
    path.write_bytes(canonical_json_bytes(envelope) + b"\n")
    rewrite(c, c["search_artifact_id"], lambda m: m["files"].update(hashes(c["root"], ["governance/programs.jsonl"])))
    broken = resolve(c)
    assert broken.resolved.payload["search_status"] == "INVALID"
    assert "parent" in broken.resolved.payload["search_reason"]


def test_pending_fit_blocks_complete_search_claim(copied):
    from backtest.alpha.evidence.search import load_planner, write_search_evidence
    from backtest.alpha.search.governance import _Entry, write_search_artifacts
    from backtest.discovery.models import StudyManifest
    c = copied
    manifest = json_record(c["root"], c["index"].entries[c["search_artifact_id"]]["manifest"])
    planner = load_planner(c["root"], manifest)
    prior = thaw_json(planner.fit_attempts.records()[0].payload)
    trial = planner.trials.register_new(study=StudyManifest.from_record(prior["study"]),
        code_identity=c["graph"].model_artifact.code_identity, environment_identity=c["graph"].model_artifact.environment_identity,
        registered_at_utc=audit_at(12))
    planner.trials.transition(trial.trial_id, to_status="RUNNING", occurred_at_utc=audit_at(12))
    planner.fit_attempts.append(_Entry(kind="FIT_ATTEMPT_BINDING", payload={**prior, "trial_id": trial.trial_id}))
    publication = c["root"] / "pending-publication"
    write_search_artifacts(planner, c["graph"].search_space.search_space_id, publication)
    proof = write_search_evidence(c["root"], "pending-proof.json", planner=planner, graph=c["graph"],
        publication=publication, selection_path=c["root"] / "selections.jsonl")
    entries = thaw_json(c["index"].entries)
    entries[proof["artifact_id"]] = dict(root="evidence", manifest="pending-proof.json",
        sha256=hashlib.sha256((c["root"] / "pending-proof.json").read_bytes()).hexdigest(), family="M6_SEARCH")
    c.update(index=EvidenceArtifactIndex(entries=entries), search_artifact_id=proof["artifact_id"])
    result = resolve(c)
    assert result.resolved.payload["search_status"] == "INVALID"
    assert result.resolved.payload["search_reason"] == "search contains incomplete FIT attempts"
