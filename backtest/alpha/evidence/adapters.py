"""Explicit adapters. Artifact code, pickle and Markdown are never evaluated."""
from __future__ import annotations

import math
from pathlib import Path

from backtest.alpha.bridge import EVIDENCE_MEMBERS
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.models import DatasetSnapshot, StudyManifest
from backtest.discovery.research.artifacts import StudyResultIdentity
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.research.execution_plan import StudyExecutionPlan, validate_execution_plan_bindings
from backtest.discovery.research.verdict import EvidenceState, ResearchVerdict
from backtest.discovery.trial_ledger import TrialLedger
from backtest.replay.contracts import timestamp
from .contracts import EvidenceScope, EVIDENCE_TYPES, LABELS, RULES
from .storage import json_record, read_bytes, verify_files


def verify_study_bundle(root, digest, study, trial):
    manifest = json_record(root, "result-manifest.json", digest)
    require(set(manifest) == {"schema_version", "result_id", "result_identity", "trial_id", "artifact_hashes", "environment_identity"} and
        manifest["schema_version"] == 1 and set(manifest["artifact_hashes"]) == EVIDENCE_MEMBERS, "unsupported/incomplete D3 manifest")
    verify_files(root, manifest["artifact_hashes"])
    result = StudyResultIdentity(**manifest["result_identity"], result_id=manifest["result_id"])
    docs = {name: json_record(root, name, manifest["artifact_hashes"][name]) for name in EVIDENCE_MEMBERS if name.endswith(".json")}
    plan = StudyExecutionPlan.from_record(docs["execution-plan.json"])
    snapshot = DatasetSnapshot.from_record(docs["input-snapshot.json"])
    assumptions = AssumptionManifest.from_record(docs["assumptions.json"])
    validate_execution_plan_bindings(plan, study=study, assumptions=assumptions)
    require(manifest["trial_id"] == result.trial_id == trial.trial_id and result.execution_plan_id == plan.execution_plan_id and
        result.dataset_snapshot_id == snapshot.dataset_snapshot_id == study.dataset_snapshot_id and
        result.assumption_manifest_id == assumptions.assumption_manifest_id and result.random_seed == plan.random_seed and
        canonical_json_bytes(result.code_identity) == canonical_json_bytes(trial.code_identity.to_record()), "study result provenance mismatch")
    for field in ("study_id", "feature_id", "hypothesis_id", "dataset_snapshot_id"):
        require(getattr(trial, field) == getattr(study, field), "study/trial identity mismatch")
    return result, plan, snapshot, docs


def fixture_verdict(summary, minimum_samples):
    """Artificial deterministic equality test; never a market/predictive statistic."""
    require(set(summary) == {"labels", "expected", "observed"} and tuple(summary["labels"]) == LABELS, "unsupported synthetic evidence measurements")
    x, y = summary["expected"], summary["observed"]
    require(len(x) == len(y) <= 10000 and type(minimum_samples) is int and minimum_samples > 0, "invalid synthetic sample policy")
    require(all(type(v) in (int, float) and math.isfinite(v) for v in [*x, *y]), "nonfinite fixture evidence")
    if len(x) < minimum_samples:
        return dict(verdict="FAIL", evidence_state="INSUFFICIENT_DATA", policy_version="M7_SYNTHETIC_EQUALITY_V1", reasons=["synthetic fixture sample insufficient"])
    passed = x == y
    return dict(verdict="ROBUST_EFFECT_CANDIDATE" if passed else "FAIL", evidence_state="PASS" if passed else "FAIL",
        policy_version="M7_SYNTHETIC_EQUALITY_V1", reasons=["artificial equality fixture only"])


def study_evidence(root, manifest, graph, planner):
    p, files = manifest["payload"], manifest["files"]
    require(set(p) == {"study", "trial_id", "trial_root", "result_manifest", "result_id", "model_bytes"}, "study adapter schema")
    require(p["study"] in files and p["result_manifest"] in files, "study authority not anchored")
    study = StudyManifest.from_record(json_record(root, p["study"], files[p["study"]]))
    for name in ("trials.jsonl", "status-events.jsonl"):
        require(p["trial_root"] + "/" + name in files, "trial status authority missing")
    trials = TrialLedger(Path(root) / p["trial_root"])
    require(len(trials.records()) <= 2048, "study trial capacity")
    trial = trials.get(p["trial_id"])
    require(planner is not None and planner.trials.get(trial.trial_id) == trial, "study trial outside sealed official authority")
    bundle_root = Path(root) / Path(p["result_manifest"]).parent
    result, plan, snapshot, docs = verify_study_bundle(bundle_root, files[p["result_manifest"]], study, trial)
    require(result.result_id == p["result_id"], "wrong study artifact ID")
    scope = EvidenceScope.from_record(manifest["scope"])
    require(scope.scope_id == graph.scope.scope_id and snapshot.dataset_snapshot_id == scope.snapshot.dataset_snapshot_id and
        study.evaluation_universe == scope.universe and study.hypothesis_id == graph.hypothesis.hypothesis_id, "study scope/dataset/hypothesis mismatch")
    expected_binding = dict(component_id=manifest["component_id"], scope_id=scope.scope_id, claims=manifest["claims"])
    require(canonical_json_bytes(plan.stability_spec.get("m7_evidence")) == canonical_json_bytes(expected_binding), "study plan does not register exact component/scope/claims")
    require(canonical_json_bytes(plan.split_spec) == canonical_json_bytes(scope.split) and
        len(plan.outcome_specs) == 1 and canonical_json_bytes(scope.outcome) == canonical_json_bytes(plan.outcome_specs[0]) and
        canonical_json_bytes(plan.quality_eligibility) == canonical_json_bytes({"policy_id": scope.quality_policy_id}) and
        canonical_json_bytes(plan.minimum_sample_policy) == canonical_json_bytes({"sample_policy_id": scope.sample_policy_id,
            "minimum_samples": graph.variant.sample_policy.minimum_samples}), "study split/target/quality/sample scope mismatch")
    cid = manifest["component_id"]
    roles = {r["component_id"]: r["role"] for r in graph.components()}
    require(cid in roles and set(manifest["claims"]) <= EVIDENCE_TYPES, "unknown evidence component/type")
    require(roles[cid] in {"PRIMITIVE", "INTERACTION", "MODEL", "TRANSFORM", "REGIME"} and
        set(manifest["claims"]) <= set(RULES[roles[cid]]) | ({"CALIBRATION"} if roles[cid] == "MODEL" else set()),
        "artifact family cannot authenticate this role/claim")
    if roles[cid] == "PRIMITIVE":
        require(study.feature_id == cid, "primitive study feature substitution")
    elif roles[cid] == "INTERACTION":
        interaction = next(i for i in graph.variant.graph.interactions if i.interaction_id == cid)
        require(study.feature_id == interaction.feature.feature_id, "interaction study feature substitution")
    elif roles[cid] == "TRANSFORM":
        require(study.feature_id in graph.variant.transforms and graph.variant.transforms[study.feature_id]["transform_spec_id"] == cid, "transform study feature substitution")
    elif roles[cid] == "REGIME":
        require(study.feature_id == next(r.input_feature_id for r in graph.variant.regimes if r.regime_runtime_id == cid), "regime study feature substitution")
    implementation = next((i for f, i in zip(graph.variant.graph.feature_set.features, graph.variant.graph.feature_set.implementations) if f.feature_id == study.feature_id), None)
    require(implementation is not None and result.feature_implementation_id == implementation.implementation_id, "study implementation mismatch")
    machine = docs["verdict.json"]
    require(set(machine) == {"verdict", "evidence_state", "policy_version", "reasons"}, "unsupported machine verdict schema")
    ResearchVerdict(machine["verdict"])
    EvidenceState(machine["evidence_state"])
    require(machine["policy_version"] == plan.result_policy_version, "machine verdict policy mismatch")
    if manifest["family"] == "SYNTHETIC_COMPONENT":
        require(plan.result_policy_version == "M7_SYNTHETIC_EQUALITY_V1" and
            machine == fixture_verdict(docs["summary.json"], plan.minimum_sample_policy["minimum_samples"]), "synthetic machine verdict mismatch")
    else:
        require(manifest["family"] == "D3_STUDY" and cid == study.feature_id and roles[cid] == "PRIMITIVE" and
            set(manifest["claims"]) <= {"INFORMATION", "STABILITY", "SAMPLE_ADEQUACY"}, "unsupported D3 claim transfer")
    if roles[cid] == "MODEL":
        require(cid == graph.model_artifact.model_artifact_id and p["model_bytes"] in files, "whole-model fitted artifact missing")
        graph.model_artifact.verify_bytes(read_bytes(root, p["model_bytes"], files[p["model_bytes"]]))
    else:
        require(p["model_bytes"] is None, "unexpected model bytes")
    if trial.status.value == "INVALID":
        assessment = "INVALID"
    elif trial.status.value != "COMPLETED":
        assessment = "UNSUPPORTED" if trial.status.value == "ABORTED" else "UNRESOLVED"
    elif machine["evidence_state"] != "PASS" or machine["verdict"] in {"FAIL", "WEAK"}:
        assessment = "UNSUPPORTED"
    else:
        assessment = "SUPPORTED" if machine["verdict"] == "ROBUST_EFFECT_CANDIDATE" else "CONDITIONAL"
    return dict(assessment=assessment, machine_verdict=machine, trial_id=trial.trial_id, trial_status=trial.status.value,
        study_id=study.study_id, plan_id=plan.execution_plan_id, result_id=result.result_id,
        dataset_snapshot_id=snapshot.dataset_snapshot_id, sample_status=machine["evidence_state"],
        code_identity=trial.code_identity.to_record(), environment_identity=trial.environment_identity.to_record(),
        contamination_class="PREVIOUSLY_SEEN" if any(timestamp(i.inspected_at_utc) < timestamp(trial.registered_at_utc)
            for i in planner.relevant_inspections([snapshot.dataset_snapshot_id])) else "EXTERNAL_VALIDATION")
