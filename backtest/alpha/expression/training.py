"""One registered frozen model per attempt, using the existing Discovery ledgers."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, replace
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.contracts import FeatureSetSpec, ModelArtifact, ModelSpec, _Record, _as
from backtest.alpha.evidence.storage import hashes, json_record, read_bytes, load_verified_files, write_json
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import _Entry, record_exposure
from backtest.alpha.search.runtime import shifted
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile, StudyManifest, TrialStatus
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.research.execution_plan import StudyExecutionPlan
from backtest.discovery.research.outcomes import OutcomePoint, OutcomeType
from backtest.discovery.research.splits import PurgeEmbargoContract
from backtest.discovery.validation import DiscoveryValidationError, thaw_json
from backtest.discovery.code_provenance import runtime_code
from backtest.factors.engine import time
from backtest.replay.contracts import timestamp
from .contracts import LABELS, ModelInputPolicy, factor_record, finite, sid
from .model_runtime import _vector


def _outcome(record):
    values = dict(record)
    values["outcome_type"] = OutcomeType(values["outcome_type"])
    values["source_observation_ids"] = tuple(values["source_observation_ids"])
    return OutcomePoint(**values)


def _outcome_id(outcome):
    return semantic_id("outcome-observation", outcome.to_record())


def model_training_snapshot(rows, outcomes, *, name="synthetic-model-training"):
    require(0 < len(rows) <= 8192 and 2 <= len(outcomes) <= 512, "bounded training observations required")
    payload = canonical_json_bytes(dict(factors=[r.to_record() for r in rows], outcomes=[o.to_record() for o in outcomes]))
    return DatasetSnapshot(1, name, "SYNTHETIC_MODEL_TRAINING", sorted({r.instrument.symbol for r in rows}),
        sorted({r.instrument.venue for r in rows}), "SYNTHETIC", min(r.evaluation_time for r in rows),
        max([r.available_time for r in rows] + [timestamp(o.outcome_window_end) for o in outcomes] +
            [timestamp(o.target_observation_time) for o in outcomes if o.target_observation_time]),
        [DatasetSourceFile("training-observations.json", len(payload), hashlib.sha256(payload).hexdigest())],
        "M8_TRAINING_OBSERVATIONS_V1", len(rows) + len(outcomes), None, min(r.evaluation_time for r in rows))


@dataclass(frozen=True, kw_only=True)
class ModelFitPlan(_Record):
    model_spec: ModelSpec
    feature_set: FeatureSetSpec
    input_policy: ModelInputPolicy
    training_snapshot: DatasetSnapshot
    factor_observation_ids: tuple[str, ...]
    outcome_observation_ids: tuple[str, ...]
    training_start: str
    training_end: str
    information_cutoff: str
    evaluation_start: str
    schema_version: int = 1
    version: str = "1"
    model_fit_plan_id: str = ""
    _id_field = "model_fit_plan_id"
    _prefix = "model-fit-plan"
    _references = {"model_spec": "model_spec_id", "feature_set": "feature_set_id",
        "input_policy": "model_input_policy_id", "training_snapshot": "dataset_snapshot_id"}

    def __post_init__(self):
        for name, cls in (("model_spec", ModelSpec), ("feature_set", FeatureSetSpec), ("input_policy", ModelInputPolicy), ("training_snapshot", DatasetSnapshot)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        for name, prefix in (("factor_observation_ids", "factor-observation"), ("outcome_observation_ids", "outcome-observation")):
            values = tuple(getattr(self, name))
            require(0 < len(values) <= 8192 and len(values) == len(set(values)), "training ID capacity/duplicates")
            for value in values:
                sid(value, prefix)
            object.__setattr__(self, name, values)
        for name in ("training_start", "training_end", "information_cutoff", "evaluation_start"):
            object.__setattr__(self, name, timestamp(getattr(self, name)))
        require(self.training_start <= self.training_end <= self.information_cutoff < self.evaluation_start, "training range/cutoff order")
        require(self.model_spec.feature_set_id == self.feature_set.feature_set_id and
            self.input_policy.ordered_feature_ids == tuple(f.feature_id for f in self.feature_set.features), "training feature composition mismatch")
        self._finish()


def _journal(planner, name):
    return AppendOnlyJournal(planner.root / ("model-" + name + ".jsonl"), record_type="m8-model-" + name,
        identity_field="entry_id", loader=_Entry.from_record)


def _validate(plan, rows, outcomes):
    spec = plan.model_spec
    require(spec.family == "RIDGE_LINEAR" and set(spec.hyperparameters) == {"ridge_lambda"} and
        finite(spec.hyperparameters["ridge_lambda"]) and spec.hyperparameters["ridge_lambda"] > 0, "one frozen positive ridge parameter required")
    require(set(spec.training_policy) == {"method", "embargo_seconds", "input_policy_id"} and
        spec.training_policy["method"] == "M8_CENTERED_RIDGE_V1" and
        spec.training_policy["input_policy_id"] == plan.input_policy.model_input_policy_id and
        finite(spec.training_policy["embargo_seconds"]) and spec.training_policy["embargo_seconds"] >= 0, "unsupported frozen training policy")
    require(spec.outcome.outcome_type.value == "FORWARD_SIMPLE_RETURN" and spec.outcome.clock.value == "AVAILABLE_TIME", "V1 fits causal simple-return outcomes only")
    require(dict(plan.input_policy.inputs[plan.input_policy.ordered_feature_ids[0]]["instrument"]) ==
        plan.input_policy.output_instrument.to_record(), "training outcome anchor must match model output instrument")
    require(plan.evaluation_start > shifted(plan.information_cutoff, int(spec.training_policy["embargo_seconds"] * 1000000)), "evaluation embargo violated")
    require(tuple(r.factor_observation_id for r in rows) == plan.factor_observation_ids and
        tuple(_outcome_id(o) for o in outcomes) == plan.outcome_observation_ids, "ordered training IDs differ from plan")
    require(model_training_snapshot(rows, outcomes, name=plan.training_snapshot.dataset_name).dataset_snapshot_id == plan.training_snapshot.dataset_snapshot_id, "training bytes/snapshot mismatch")
    require(tuple(rows) == tuple(sorted(rows, key=lambda r: (r.evaluation_time, plan.input_policy.ordered_feature_ids.index(r.feature_id)))), "training rows must follow time and semantic feature order")
    times = sorted({r.evaluation_time for r in rows})
    require(len(times) == len(outcomes) and 2 <= len(times) <= 512, "one outcome per training vector required")
    contract = PurgeEmbargoContract(spec.outcome.horizon_seconds, spec.training_policy["embargo_seconds"])
    matrix, targets = [], []
    for at, outcome in zip(times, outcomes):
        group = [r for r in rows if r.evaluation_time == at]
        vector, missing = _vector(plan.input_policy, group, at)
        require(missing == "AVAILABLE" and len(group) == len(plan.feature_set.features), "ineligible training feature vector")
        require(plan.training_start <= at <= plan.training_end and all(r.available_time <= plan.information_cutoff for r in group), "future training input")
        require(timestamp(outcome.evaluation_time) == timestamp(outcome.feature_cutoff_time) == timestamp(outcome.outcome_window_start) == at and
            outcome.feature_id == plan.input_policy.ordered_feature_ids[0] and outcome.outcome_type == spec.outcome.outcome_type,
            "outcome/vector target mismatch")
        end = timestamp(contract.outcome_window_end(at))
        require(timestamp(outcome.outcome_window_end) == end and end <= plan.information_cutoff and
            outcome.target_observation_time is not None and at < timestamp(outcome.target_observation_time) <= plan.information_cutoff,
            "immature training outcome beyond information cutoff")
        target = timestamp(outcome.target_observation_time)
        require(abs((time(target) - time(end)).total_seconds()) <= spec.outcome.maximum_alignment_gap_seconds and
            (target >= end if spec.outcome.alignment_rule.value == "FIRST_AT_OR_AFTER" else target <= end), "training outcome alignment mismatch")
        require(end < shifted(plan.evaluation_start, -int(contract.embargo_seconds * 1000000)), "training outcome violates purge/embargo")
        require(outcome.missing_reason is None and finite(outcome.value) and len(outcome.source_observation_ids) >= 2, "missing/nonfinite training label")
        matrix.append([r.value for r in vector])
        targets.append(outcome.value)
    return matrix, targets


def _model_bytes(plan, matrix, targets):
    """Bounded centered ridge, deterministic stdlib arithmetic and pivot order."""
    n, p = len(matrix), len(matrix[0])
    means = [math.fsum(row[j] for row in matrix) / n for j in range(p)]
    mean_y = math.fsum(targets) / n
    x = [[value - center for value, center in zip(row, means)] for row in matrix]
    y = [value - mean_y for value in targets]
    lam = plan.model_spec.hyperparameters["ridge_lambda"]
    a = [[math.fsum(row[i] * row[j] for row in x) + (lam if i == j else 0) for j in range(p)] +
         [math.fsum(row[i] * target for row, target in zip(x, y))] for i in range(p)]
    for j in range(p):
        pivot = max(range(j, p), key=lambda i: abs(a[i][j]))
        a[j], a[pivot] = a[pivot], a[j]
        require(finite(a[j][j]) and a[j][j] != 0, "undefined ridge system")
        divisor = a[j][j]
        a[j] = [v / divisor for v in a[j]]
        for i in range(p):
            if i != j:
                multiplier = a[i][j]
                a[i] = [v - multiplier * w for v, w in zip(a[i], a[j])]
    weights = [row[-1] for row in a]
    intercept = mean_y - math.fsum(w * center for w, center in zip(weights, means))
    require(all(finite(v) for v in [*weights, intercept]), "nonfinite fitted model")
    return canonical_json_bytes(dict(format="M8_LINEAR_JSON_V1", labels=LABELS,
        model_spec_id=plan.model_spec.model_spec_id, feature_set_id=plan.feature_set.feature_set_id,
        ordered_feature_ids=plan.input_policy.ordered_feature_ids, weights=weights, intercept=intercept,
        prediction_semantics="EXPECTED_SIMPLE_RETURN", units="DECIMAL_RETURN", horizon_seconds=plan.model_spec.outcome.horizon_seconds))


@research_operation
def fit_model(plan, rows, outcomes, *, planner, session, output_root, audit_time):
    """Register before consuming training values; retries always allocate a new trial."""
    require(session.trial_ledger is planner.trials and session.contamination_ledger is planner.contamination, "model FIT must share official ledgers")
    require(not Path(output_root).exists(), "model fit output already exists")
    require(len(_journal(planner, "attempts").records()) < 64, "model fit attempt capacity")
    _journal(planner, "plans").append(_Entry(kind="MODEL_PLAN", payload=dict(fit_plan=plan.to_record(), plan=session.plan.to_record(), study=session.study.to_record())))
    session.register_and_start(registered_at_utc=audit_time, started_at_utc=audit_time)
    join = dict(trial_id=session.trial.trial_id, fit_plan=plan.to_record(), plan=session.plan.to_record(), study=session.study.to_record(), runtime_code=runtime_code())
    _journal(planner, "attempts").append(_Entry(kind="MODEL_FIT_ATTEMPT", payload=join))
    try:
        plan = ModelFitPlan.from_record(plan.to_record())
        require(timestamp(audit_time) >= timestamp(session.study.created_at_utc), "fit backdates registration")
        require(session.plan.result_policy_version == "M8_MODEL_FIT_V1" and session.plan.research_clock.value == "AVAILABLE_TIME" and
            session.plan.random_seed == plan.model_spec.random_seed and session.study.feature_id == plan.input_policy.ordered_feature_ids[0] and
            session.study.dataset_snapshot_id == plan.training_snapshot.dataset_snapshot_id and
            canonical_json_bytes(session.plan.binning_spec) == canonical_json_bytes({"model_fit_plan_id": plan.model_fit_plan_id}) and
            canonical_json_bytes(session.plan.outcome_specs) == canonical_json_bytes([plan.model_spec.outcome.to_record()]), "model fit request differs from registered execution plan")
        rows = tuple(factor_record(r.to_record()) for r in rows)
        matrix, targets = _validate(plan, rows, outcomes)
        facts = [fid for row in rows for fid in row.source_factual_ids] + [fid for o in outcomes for fid in o.source_observation_ids]
        planner._lineage(plan.training_snapshot, facts)
        prior = planner.relevant_inspections([plan.training_snapshot.dataset_snapshot_id])
        require(all(timestamp(i.inspected_at_utc) <= timestamp(audit_time) for i in prior), "training backdates known exposure")
        record_exposure(session, "FORWARD_RETURN_RESULTS", audit_time)
        payload = _model_bytes(plan, matrix, targets)
        artifact = ModelArtifact(1, "M8_V1", plan.model_spec, plan.training_snapshot, plan.training_start, plan.training_end,
            plan.information_cutoff, session.code_identity, session.environment_identity, "M8_LINEAR_JSON_V1",
            hashlib.sha256(payload).hexdigest(), len(payload), audit_time)
        lineage = dict(fit_plan_id=plan.model_fit_plan_id, trial_id=session.trial.trial_id,
            execution_plan_id=session.plan.execution_plan_id, runtime_code=join["runtime_code"],
            prior_inspection_ids=sorted(i.inspection_id for i in prior), contamination_class="PREVIOUSLY_SEEN" if prior else "EXTERNAL_VALIDATION",
            factual_ids=sorted(set(facts)), search_dimensions=dict(models=plan.model_spec.model_spec_id, hyperparameters=thaw_json(plan.model_spec.hyperparameters)),
            authority_prefixes={name: dict(byte_size=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                for name, path in (("lineages", planner.lineages.path), ("inspections", planner.contamination.journal.path))})
        root = Path(output_root)
        root.mkdir(parents=True, exist_ok=False)
        docs = {"inputs/model-spec.json": plan.model_spec.to_record(), "inputs/feature-set.json": plan.feature_set.to_record(),
            "inputs/training-snapshot.json": plan.training_snapshot.to_record(), "inputs/training-observations.json":
                dict(factors=[r.to_record() for r in rows], outcomes=[o.to_record() for o in outcomes]),
            "inputs/outcome-spec.json": plan.model_spec.outcome.to_record(), "inputs/fit-plan.json": plan.to_record(),
            "inputs/execution-plan.json": session.plan.to_record(), "inputs/study.json": session.study.to_record(),
            "model/model-artifact.json": artifact.to_record(), "audit/training-lineage.json": lineage}
        for name, doc in docs.items():
            write_json(root / name, doc)
        with (root / "model/model-bytes.json").open("xb") as handle:
            handle.write(payload)
        # Stage terminal bytes before the actual transition: ordinary publication
        # I/O failures remain ABORTED. Verification always consults the real ledger.
        trial = replace(session.trial, status=TrialStatus.COMPLETED, completed_at_utc=audit_time)
        write_json(root / "audit/trial.json", trial.to_record())
        manifest = dict(labels=LABELS, model_artifact_id=artifact.model_artifact_id,
            files=hashes(root, [*docs, "model/model-bytes.json", "audit/trial.json"]))
        manifest["model_fit_bundle_id"] = semantic_id("model-fit-bundle", manifest)
        write_json(root / "manifest.json", manifest)
        session.complete(completed_at_utc=audit_time)
        _journal(planner, "results").append(_Entry(kind="MODEL_FIT_RESULT", payload=dict(trial_id=trial.trial_id,
            status="COMPLETED", model_fit_bundle_id=manifest["model_fit_bundle_id"], artifact_id=artifact.model_artifact_id, reason=None)))
        return artifact
    except BaseException as exc:
        if session.trial.status.value == "RUNNING":
            status = "INVALID" if isinstance(exc, (DiscoveryValidationError, ValueError, TypeError, KeyError, OverflowError)) else "ABORTED"
            session.terminate(status=status, occurred_at_utc=audit_time)
            _journal(planner, "results").append(_Entry(kind="MODEL_FIT_RESULT", payload=dict(trial_id=session.trial.trial_id,
                status=status, model_fit_bundle_id=None, artifact_id=None, reason=type(exc).__name__ + ": " + str(exc))))
        raise


@research_operation
def verify_model_fit(root, *, planner):
    """Re-read both the publication and retained official authorities; recompute bytes."""
    root = Path(root)
    manifest = json_record(root, "manifest.json")
    require(set(manifest) == {"labels", "model_artifact_id", "files", "model_fit_bundle_id"} and tuple(manifest["labels"]) == LABELS and
        manifest["model_fit_bundle_id"] == semantic_id("model-fit-bundle", {k: v for k, v in manifest.items() if k != "model_fit_bundle_id"}), "model fit manifest mismatch")
    members = load_verified_files(root, manifest["files"], complete=True)
    expected = {"inputs/model-spec.json", "inputs/feature-set.json", "inputs/training-snapshot.json", "inputs/training-observations.json",
        "inputs/outcome-spec.json", "inputs/fit-plan.json", "inputs/execution-plan.json", "inputs/study.json", "model/model-artifact.json",
        "model/model-bytes.json", "audit/trial.json", "audit/training-lineage.json"}
    require(set(manifest["files"]) == expected, "model fit inventory mismatch")
    docs = {n: json.loads(members[n]) for n in expected if n != "model/model-bytes.json"}
    plan = ModelFitPlan.from_record(docs["inputs/fit-plan.json"])
    artifact = ModelArtifact.from_record(docs["model/model-artifact.json"])
    execution = StudyExecutionPlan.from_record(docs["inputs/execution-plan.json"])
    study = StudyManifest.from_record(docs["inputs/study.json"])
    lineage = docs["audit/training-lineage.json"]
    require(set(lineage["authority_prefixes"]) == {"lineages", "inspections"}, "model ancestry anchors incomplete")
    for name, path in (("lineages", planner.lineages.path), ("inspections", planner.contamination.journal.path)):
        anchor = lineage["authority_prefixes"][name]
        data = read_bytes(path.parent, path.name)
        require(set(anchor) == {"byte_size", "sha256"} and type(anchor["byte_size"]) is int and 0 < anchor["byte_size"] <= len(data) and
            hashlib.sha256(data[:anchor["byte_size"]]).hexdigest() == anchor["sha256"], "model training ancestry prefix changed")
    trial = planner.trials.get(lineage["trial_id"])
    require(trial.to_record() == docs["audit/trial.json"] and trial.status.value == "COMPLETED", "model FIT trial incomplete/substituted")
    require(all(getattr(trial, k) == getattr(study, k) == getattr(execution, k) for k in ("study_id", "feature_id", "hypothesis_id", "dataset_snapshot_id")), "FIT trial/plan/study mismatch")
    joins = [e.payload for e in _journal(planner, "attempts").records() if e.payload["trial_id"] == trial.trial_id]
    require(len(joins) == 1, "model attempt authority missing")
    join = joins[0]
    require(canonical_json_bytes(join) == canonical_json_bytes(dict(trial_id=trial.trial_id, fit_plan=plan.to_record(), plan=execution.to_record(), study=study.to_record(), runtime_code=runtime_code())), "model FIT plan/runtime substitution")
    require(any(canonical_json_bytes(e.payload) == canonical_json_bytes(dict(fit_plan=plan.to_record(), plan=execution.to_record(), study=study.to_record())) for e in _journal(planner, "plans").records()), "model plan registration missing")
    results = [e.payload for e in _journal(planner, "results").records() if e.payload["trial_id"] == trial.trial_id]
    require(len(results) == 1 and results[0]["status"] == "COMPLETED" and results[0]["model_fit_bundle_id"] == manifest["model_fit_bundle_id"] and
        results[0]["artifact_id"] == artifact.model_artifact_id == manifest["model_artifact_id"], "model FIT result authority mismatch")
    records = docs["inputs/training-observations.json"]
    rows, outcomes = tuple(factor_record(r) for r in records["factors"]), tuple(_outcome(o) for o in records["outcomes"])
    matrix, targets = _validate(plan, rows, outcomes)
    payload = members["model/model-bytes.json"]
    artifact.verify_bytes(payload)
    require(payload == _model_bytes(plan, matrix, targets), "model coefficients do not reproduce frozen training")
    require(artifact.model_spec == plan.model_spec and artifact.dataset_snapshot.dataset_snapshot_id == plan.training_snapshot.dataset_snapshot_id and
        timestamp(artifact.training_start) == plan.training_start and timestamp(artifact.training_end) == plan.training_end and timestamp(artifact.training_information_cutoff) == plan.information_cutoff and
        artifact.code_identity == trial.code_identity and artifact.environment_identity == trial.environment_identity, "model provenance substitution")
    for name, value in (("model-spec", plan.model_spec), ("feature-set", plan.feature_set), ("training-snapshot", plan.training_snapshot), ("outcome-spec", plan.model_spec.outcome)):
        require(docs["inputs/" + name + ".json"] == value.to_record(), "fit input document mismatch")
    facts = sorted({fid for r in rows for fid in r.source_factual_ids} | {fid for o in outcomes for fid in o.source_observation_ids})
    retained = [e.payload for e in planner.lineages.records() if e.payload["snapshot"]["dataset_snapshot_id"] == plan.training_snapshot.dataset_snapshot_id]
    require(len(retained) == 1 and list(retained[0]["factual_ids"]) == facts == lineage["factual_ids"], "training ancestry mismatch")
    inspections = planner.relevant_inspections([plan.training_snapshot.dataset_snapshot_id])
    require(any(i.study_id == study.study_id for i in inspections), "model training inspection missing")
    prior = sorted(i.inspection_id for i in inspections if i.study_id != study.study_id and timestamp(i.inspected_at_utc) <= timestamp(trial.registered_at_utc))
    require(set(prior) <= set(lineage["prior_inspection_ids"]) <= {i.inspection_id for i in inspections} and
        lineage["contamination_class"] == ("PREVIOUSLY_SEEN" if lineage["prior_inspection_ids"] else "EXTERNAL_VALIDATION"), "fit contamination disclosure mismatch")
    return artifact, plan, payload, manifest
