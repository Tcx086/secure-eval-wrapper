"""Official synthetic search gateway using Discovery's existing two ledgers.

The additional journals bind registrations, actual plan/trial joins and result
references. They never allocate trial sequences or own exposure/status history.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Mapping

from backtest.alpha.architecture import SearchSpaceSpec
from backtest.alpha.bridge import _contained_file, _verified_bytes
from backtest.alpha.contracts import _Record
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import DatasetSnapshot, InspectionRecord, InspectionType, StudyManifest, TrialStatus
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.research.artifacts import StudyResultIdentity, write_study_artifacts, verify_artifact_bundle
from backtest.discovery.research.execution_plan import StudyExecutionPlan, validate_execution_plan_bindings
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.multiple_testing import summarize_multiple_testing
from backtest.discovery.research.statistics import distribution_summary
from backtest.discovery.validation import DiscoveryValidationError, thaw_json
from backtest.factors.artifacts import LABELS
from backtest.replay.contracts import TimerSpec, timestamp
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.sources import EventReplaySource
from .contracts import SearchVariant, freeze, require
from .runtime import CompiledVariant, ResearchObserver, ResearchRuntime


@dataclass(frozen=True, kw_only=True)
class _Entry(_Record):
    kind: str
    payload: Mapping
    schema_version: int = 1
    version: str = "1"
    entry_id: str = ""
    _id_field = "entry_id"
    _prefix = "research-entry"

    def __post_init__(self):
        freeze(self, "payload")
        self._finish()


def record_exposure(session, kind, audit_time):
    """Extend the existing session's allowed exposure vocabulary, same ledger."""
    require(session.trial is not None and session.trial.status is TrialStatus.RUNNING, "exposure requires RUNNING trial")
    universe = session.study.evaluation_universe
    return session.contamination_ledger.record(InspectionRecord(1, session.study.dataset_snapshot_id,
        universe.start_time, universe.end_time, "GOVERNED_M6_RESEARCH", InspectionType(kind), audit_time,
        hypothesis_id=session.study.hypothesis_id, feature_id=session.study.feature_id, study_id=session.study.study_id))


def source_snapshot(source):
    require(source.verified and source.provenance.get("kind") == "SYNTHETIC_ONLY", "M6 V1 accepts verified synthetic fixtures only")
    rows = tuple(islice(source, 10001))
    require(0 < len(rows) <= 10000, "synthetic source capacity")
    verified = EventReplaySource.synthetic(rows)
    require(verified.provenance["source_digest"] == source.provenance["source_digest"], "synthetic source bytes mismatch")
    snapshot = DatasetSnapshot.from_record({**thaw_json(source.provenance["snapshot"]),
        "dataset_snapshot_id": source.provenance["dataset_snapshot_id"], "created_at_utc": None,
        "cataloged_at_utc": source.provenance["snapshot"]["start_time"]})
    actual = verified.provenance["snapshot"]
    for field in ("source_files", "symbols", "venues", "start_time", "end_time", "row_count", "schema_identity"):
        require(canonical_json_bytes(snapshot.semantic_payload()[field]) == canonical_json_bytes(actual[field]), "source snapshot metadata mismatch")
    # Seal the verified bounded bytes so a mutable iterator cannot change after validation.
    return snapshot, rows, EventReplaySource(lambda: iter(rows), source.provenance, True)


class SearchPlanner:
    def __init__(self, root, *, trial_ledger, contamination_ledger):
        self.root = Path(root).resolve()
        self.trials, self.contamination = trial_ledger, contamination_ledger
        self.programs = self._journal("programs")
        self.bindings = self._journal("attempt-bindings")
        self.results = self._journal("attempt-results")
        self.lineages = self._journal("dataset-lineage")
        self.fits = self._journal("transform-fits")
        self.fit_attempts = self._journal("fit-attempt-bindings")

    def _journal(self, name):
        return AppendOnlyJournal(self.root / (name + ".jsonl"), record_type="m6-" + name, identity_field="entry_id", loader=_Entry.from_record)

    def _lineage(self, snapshot, factual_ids):
        payload = dict(snapshot=snapshot.to_record(), factual_ids=sorted(set(factual_ids)))
        require(bool(payload["factual_ids"]) and len(payload["factual_ids"]) <= 10000, "bounded factual ancestry required")
        for entry in self.lineages.records():
            if entry.payload["snapshot"]["dataset_snapshot_id"] == snapshot.dataset_snapshot_id:
                require(canonical_json_bytes(entry.payload) == canonical_json_bytes(payload), "conflicting dataset ancestry")
        self.lineages.append(_Entry(kind="DATASET_LINEAGE", payload=payload))

    def relevant_inspections(self, dataset_ids):
        ancestry = {e.payload["snapshot"]["dataset_snapshot_id"]: e.payload for e in self.lineages.records()}
        require(set(dataset_ids) <= ancestry.keys(), "missing dataset ancestry")
        relevant = []
        for inspection in self.contamination.records():
            require(inspection.dataset_snapshot_id in ancestry, "unknown inspected dataset ancestry; cannot claim clean OOS")
            prior = ancestry[inspection.dataset_snapshot_id]
            for sid in dataset_ids:
                current = ancestry[sid]
                # Shared facts remain inspected after snapshot repackaging or renaming.
                overlap = set(current["factual_ids"]) & set(prior["factual_ids"])
                if (sid == inspection.dataset_snapshot_id or overlap) and not (
                    timestamp(inspection.end_time) < timestamp(current["snapshot"]["start_time"]) or
                    timestamp(inspection.start_time) > timestamp(current["snapshot"]["end_time"])):
                    relevant.append(inspection)
                    break
        return relevant

    def register(self, space, *, variants, plans, studies, assumptions, sources):
        space = SearchSpaceSpec.from_record(space.to_record())
        require(1 <= len(variants) <= 32 and len(self.programs.records()) < 32, "search registration capacity")
        require(set(variants) == set(plans) == set(studies) == set(assumptions) == set(space.variants), "unknown or omitted campaign plan")
        policy = space.campaign.multiple_testing_policy
        require(set(policy) == {"method", "attempts_per_variant"} and policy["method"] == "DESCRIPTIVE_ONLY" and
                type(policy["attempts_per_variant"]) is int and 1 <= policy["attempts_per_variant"] <= 8,
                "V1 requires frozen descriptive family and bounded attempt slots")
        snapshots = {}
        for source in sources:
            snapshot, rows, _ = source_snapshot(source)
            require(snapshot.dataset_snapshot_id not in snapshots, "duplicate source snapshot")
            snapshots[snapshot.dataset_snapshot_id] = snapshot.to_record()
            self._lineage(snapshot, [e.factual_id for e in rows])
        known_fits = {e.payload["artifact"]["transform_artifact_id"] for e in self.fits.records()
                      if e.payload["artifact"] and self.trials.get(e.payload["trial_id"]).status is TrialStatus.COMPLETED}
        for pid, variant in variants.items():
            require(canonical_json_bytes(variant.choices()) == canonical_json_bytes(space.variants[pid]), "registered vector differs from executable variant")
            plan, study = plans[pid], studies[pid]
            validate_execution_plan_bindings(plan, study=study, assumptions=assumptions[pid])
            require(plan.execution_plan_id == pid and plan.study_id == study.study_id and plan.dataset_snapshot_id == study.dataset_snapshot_id and
                    plan.feature_id == study.feature_id == variant.output_feature_id and plan.hypothesis_id == study.hypothesis_id, "plan/study binding mismatch")
            require(plan.dataset_snapshot_id in snapshots, "plan snapshot not registered")
            require(timestamp(study.evaluation_universe.start_time) == variant.anchor and
                    timestamp(study.evaluation_universe.end_time) == variant.end, "study universe differs from replay range")
            require(plan.split_spec.get("search_variant_id") == variant.search_variant_id and
                    study.planned_split_policy.get("search_variant_id") == variant.search_variant_id, "plan/study does not bind exact variant")
            require(plan.result_policy_version == "M6_DESCRIPTIVE_DISTRIBUTION_V1" and
                    tuple(dict(o) for o in plan.outcome_specs) == ({"kind": "FACTOR_DISTRIBUTION_NO_FORWARD_OUTCOME"},), "unsupported registered statistical plan")
            require(all(a.transform_artifact_id in known_fits for a in variant.artifacts), "unregistered fit provenance")
        require(set(snapshots) == {p.dataset_snapshot_id for p in plans.values()}, "unused source snapshot")
        priors = self.relevant_inspections(snapshots)
        require({p.inspection_id for p in priors} <= set(space.prior_inspection_ids), "prior overlapping inspections must be disclosed")
        known_inspections = {p.inspection_id for p in self.contamination.records()}
        require(set(space.prior_inspection_ids) <= known_inspections, "unknown prior inspection")
        require(all(timestamp(space.created_at_utc) >= timestamp(p.inspected_at_utc) for p in priors), "registration backdates exposure")
        programs = {e.payload["space"]["search_space_id"]: e for e in self.programs.records()}
        inspected_studies = {p.study_id for p in priors}
        exposed_families = {e.payload["space"]["campaign"]["family"] for e in programs.values()
            if inspected_studies & {s["study_id"] for s in e.payload["studies"].values()}}
        require(not exposed_families or exposed_families == {space.campaign.family}, "post-exposure family reset prohibited")
        family = {sid for sid, e in programs.items() if e.payload["space"]["campaign"]["family"] == space.campaign.family}
        if family: require(space.parent_search_space_id in family, "existing search family requires expansion parent")
        if space.parent_search_space_id:
            require(space.parent_search_space_id in programs, "unknown parent search")
            parent = SearchSpaceSpec.from_record(programs[space.parent_search_space_id].payload["space"])
            require(parent.campaign.family == space.campaign.family, "expansion cannot reset family")
            require(set(parent.prior_inspection_ids) <= set(space.prior_inspection_ids), "expansion drops inspection ancestry")
        payload = dict(space=space.to_record(), variants={k: v.to_record() for k, v in variants.items()},
            plans={k: v.to_record() for k, v in plans.items()}, studies={k: v.to_record() for k, v in studies.items()},
            assumptions={k: v.to_record() for k, v in assumptions.items()}, snapshots=snapshots)
        entry = self.programs.append(_Entry(kind="SEARCH_REGISTRATION", payload=payload))
        return entry.entry_id

    def program(self, search_space_id):
        matches = [e for e in self.programs.records() if e.payload["space"]["search_space_id"] == search_space_id]
        require(len(matches) == 1, "search space not registered")
        return matches[0]


class SearchExecutor:
    def __init__(self, planner, registry, *, code_identity, environment_identity):
        self.planner, self.registry = planner, registry
        self.code, self.environment = code_identity, environment_identity

    def abort_incomplete(self, trial_id, *, audit_time, reason):
        """Explicit interrupted-process recovery; never reuses or erases an attempt."""
        require(isinstance(reason, str) and bool(reason.strip()), "recovery reason required")
        p = self.planner
        joins = [e.payload for e in p.bindings.records() if e.payload["trial_id"] == trial_id]
        require(len(joins) == 1 and p.trials.get(trial_id).status in {TrialStatus.RUNNING, TrialStatus.REGISTERED}, "not an incomplete M6 attempt")
        require(not any(e.payload["trial_id"] == trial_id for e in p.results.records()), "attempt already has a result; cannot replace it")
        result = dict(**thaw_json(joins[0]), compiled_id=None, status="ABORTED", reason=reason, p_value=None, detail=None)
        p.results.append(_Entry(kind="ATTEMPT_RESULT", payload=result))
        p.trials.transition(trial_id, to_status="ABORTED", occurred_at_utc=audit_time)
        return result

    def execute(self, search_space_id, execution_plan_id, *, source, audit_time):
        p = self.planner
        program = p.program(search_space_id).payload
        require(execution_plan_id in program["variants"], "undeclared variant/plan")
        require(timestamp(audit_time) >= timestamp(program["space"]["created_at_utc"]), "attempt cannot predate search registration")
        search_audit(p, search_space_id)
        variant = SearchVariant.from_record(program["variants"][execution_plan_id])
        plan = StudyExecutionPlan.from_record(program["plans"][execution_plan_id])
        study = StudyManifest.from_record(program["studies"][execution_plan_id])
        bindings = p.bindings.records()
        require(len(bindings) < 256, "attempt capacity exceeded")
        require(sum(e.payload["search_space_id"] == search_space_id and e.payload["execution_plan_id"] == execution_plan_id for e in bindings) <
                program["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"], "registered attempt slots exhausted")
        session = GovernedStudySession(plan, study, p.trials, p.contamination, self.code, self.environment)
        session.register_and_start(registered_at_utc=audit_time, started_at_utc=audit_time)
        join = dict(search_space_id=search_space_id, search_variant_id=variant.search_variant_id,
            execution_plan_id=execution_plan_id, study_id=study.study_id, trial_id=session.trial.trial_id,
            trial_sequence=session.trial.trial_sequence, session_id=session.trial.trial_id)
        p.bindings.append(_Entry(kind="ATTEMPT_BINDING", payload=join))
        result = dict(**join, compiled_id=None, status="RUNNING", reason=None, p_value=None, detail=None)
        try:
            compiled = CompiledVariant(variant, self.registry)
            result["compiled_id"] = compiled.compiled_id
            snapshot, _, sealed_source = source_snapshot(source)
            require(snapshot.dataset_snapshot_id == plan.dataset_snapshot_id, "attempt source differs from frozen plan")
            runtime = ResearchRuntime(compiled, replay_input_id=source.source_id)
            EventBacktestEngine(ReplayConfig(variant.anchor, variant.end)).run(sources=[sealed_source],
                strategies=[ResearchObserver(runtime)], timers=[TimerSpec("m6-end", variant.end, "synthetic-research-observer")])
            # Retain exposure BEFORE writing/returning any descriptive result or chart data.
            inspection = record_exposure(session, "SUMMARY_STATISTICS", audit_time)
            if runtime.regime_observations: record_exposure(session, "REGIME_RESULTS", audit_time)
            accepted = {r["observation_id"] for r in runtime.decisions if r["accepted"]}
            outputs = [o for o in runtime.observations if o.feature_id == variant.output_feature_id]
            summary = distribution_summary([o.value for o in outputs if o.factor_observation_id in accepted],
                                           minimum_samples=variant.sample_policy.minimum_samples).to_record()
            binding = compiled.nodes[variant.output_feature_id][0]
            identity = StudyResultIdentity(plan.execution_plan_id, session.trial.trial_id, plan.dataset_snapshot_id,
                binding.implementation.implementation_id, plan.assumption_manifest_id, self.code.to_record(), plan.random_seed)
            bundle = write_study_artifacts(root=p.root / "details", study_id=study.study_id, trial_id=session.trial.trial_id,
                result_identity=identity, execution_plan=plan.to_record(), assumptions=program["assumptions"][execution_plan_id],
                input_snapshot=snapshot.to_record(), feature_rows=[o.to_record() for o in outputs], outcome_rows=[], summary=summary,
                stability={"status": "NOT_APPLICABLE_NO_FORWARD_OUTCOMES"}, falsification={"status": "CAUSAL_RUNTIME_TESTED_SEPARATELY"},
                verdict={"labels": LABELS, "promotion": "NOT_EVALUATED", "selection": None},
                report_markdown="SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY\n\nPreregistered descriptive factor distribution; no alpha or winner claim.")
            verify_artifact_bundle(bundle)
            detail = dict(path=bundle.path.relative_to(p.root).as_posix(), result_id=bundle.result_id, files=bundle.hashes)
            companion = dict(observations=[o.to_record() for o in runtime.observations],
                regimes=[o.to_record() for o in runtime.regime_observations], eligibility=runtime.filter_audit(), checkpoint=runtime.checkpoint())
            companion_path = p.root / ("attempt-" + str(session.trial.trial_sequence) + ".json")
            with companion_path.open("xb") as handle: handle.write(canonical_json_bytes(companion) + b"\n")
            result.update(status="COMPLETED", detail=detail, companion=companion_path.name,
                companion_sha256=hashlib.sha256(companion_path.read_bytes()).hexdigest(), inspection_id=inspection.inspection_id,
                result_status=summary["state"])
        except DiscoveryValidationError as exc:
            result.update(status="INVALID", reason=str(exc))
        except BaseException as exc:
            result.update(status="ABORTED", reason=type(exc).__name__ + ": " + str(exc))
        p.results.append(_Entry(kind="ATTEMPT_RESULT", payload=result))
        if result["status"] == "COMPLETED": session.complete(completed_at_utc=audit_time)
        else: session.terminate(status=result["status"], occurred_at_utc=audit_time)
        return result


def search_audit(planner, search_space_id):
    """Derive family-wide audit from retained authority. Missing joins fail closed."""
    p = planner
    current = p.program(search_space_id)
    family = current.payload["space"]["campaign"]["family"]
    programs = [e.payload for e in p.programs.records() if e.payload["space"]["campaign"]["family"] == family]
    spaces = {v["space"]["search_space_id"] for v in programs}
    joins = [e.payload for e in p.bindings.records() if e.payload["search_space_id"] in spaces]
    studies = {s["study_id"] for v in programs for s in v["studies"].values()}
    trials = {t.trial_id: t for t in p.trials.records() if t.study_id in studies}
    require(set(trials) == {j["trial_id"] for j in joins} and len(joins) == len(trials), "incomplete trial/plan join history")
    results = {e.payload["trial_id"]: e.payload for e in p.results.records() if e.payload["search_space_id"] in spaces}
    require(len(results) == sum(e.payload["search_space_id"] in spaces for e in p.results.records()), "duplicate attempt result")
    attempts = []
    for join in joins:
        trial = trials[join["trial_id"]]
        registered = next(v for v in programs if v["space"]["search_space_id"] == join["search_space_id"])
        require(join["execution_plan_id"] in registered["plans"] and
                registered["variants"][join["execution_plan_id"]]["search_variant_id"] == join["search_variant_id"] and
                trial.study_id == join["study_id"] and trial.trial_sequence == join["trial_sequence"], "corrupt attempt binding")
        result = results.get(trial.trial_id)
        if trial.status.value in {"COMPLETED", "ABORTED", "INVALID"}:
            require(result is not None and result["status"] == trial.status.value, "missing/conflicting terminal attempt result")
        if result and result["status"] == "COMPLETED":
            for name, digest in result["detail"]["files"].items():
                _verified_bytes(_contained_file(p.root, result["detail"]["path"] + "/" + name), digest)
            _verified_bytes(_contained_file(p.root, result["companion"]), result["companion_sha256"])
        attempts.append({**thaw_json(join), "status": trial.status.value, "result": thaw_json(result) if result else None,
                         "status_history": [e.to_record() for e in p.trials.events.records() if e.trial_id == trial.trial_id]})
    require(set(results) <= set(trials), "orphan result history")
    registered_rows = [(v, pid, spec) for v in programs for pid, spec in v["variants"].items()]
    executed = {(j["search_space_id"], j["execution_plan_id"]) for j in joins}
    unique = lambda values: [json.loads(b) for b in sorted({canonical_json_bytes(x) for x in values})]
    dimensions = {}
    for dimension in sorted({d for v in programs for d in v["space"]["dimensions"]}):
        dimensions[dimension] = dict(
            catalogued=unique(x for v in programs for x in v["space"]["dimensions"].get(dimension, ())),
            registered=unique(v["space"]["variants"][pid][dimension] for v, pid, _ in registered_rows),
            executed=unique(v["space"]["variants"][pid][dimension] for v, pid, _ in registered_rows
                            if (v["space"]["search_space_id"], pid) in executed))
        dimensions[dimension]["counts"] = {k: len(val) for k, val in dimensions[dimension].items()}
    registered = [dict(search_space_id=v["space"]["search_space_id"], execution_plan_id=pid,
        search_variant_id=spec["search_variant_id"], executed=(v["space"]["search_space_id"], pid) in executed) for v, pid, spec in registered_rows]
    family_size = sum(len(v["variants"]) * v["space"]["campaign"]["multiple_testing_policy"]["attempts_per_variant"] for v in programs)
    multiplicity = summarize_multiple_testing(registered_studies=family_size, p_values=[None for _ in attempts]).to_record()
    multiplicity.update(status="NOT_APPLICABLE_DESCRIPTIVE_ONLY", family=family, search_space_ids=sorted(spaces),
                        slot_semantics="ALL_REGISTERED_VARIANTS_TIMES_FROZEN_ATTEMPT_CAP; EXPANSIONS_ACCUMULATE")
    inspections = p.relevant_inspections({sid for v in programs for sid in v["snapshots"]})
    fits = fit_audit(p)
    return dict(labels=LABELS, family=family, registered_variants=registered,
        counts=dict(registered=len(registered), executed=len(executed), attempts=len(attempts),
                    unexecuted=sum(not r["executed"] for r in registered), inspections=len(inspections),
                    fit_attempts=len(fits), attempts_including_fits=len(attempts) + len(fits),
                    attempt_registered=sum(t.status.value == "REGISTERED" for t in trials.values()),
                    **{s.lower(): sum(t.status.value == s for t in trials.values()) for s in ("RUNNING", "COMPLETED", "ABORTED", "INVALID")}),
        attempts=attempts, dimensions=dimensions, multiplicity=multiplicity,
        contamination=[r.to_record() for r in inspections], selected_ids=[],
        transform_fits=fits,
        lineage_status="PREVIOUSLY_INSPECTED" if inspections else "NO_RETAINED_OVERLAPPING_INSPECTION")


def fit_audit(planner):
    results = {e.payload["trial_id"]: e.payload for e in planner.fits.records()}
    require(len(results) == len(planner.fits.records()), "duplicate FIT result")
    joins = {e.payload["trial_id"]: e.payload for e in planner.fit_attempts.records()}
    require(set(results) <= set(joins), "orphan fit result")
    study_ids = {e["study"]["study_id"] for e in joins.values()}
    require({t.trial_id for t in planner.trials.records() if t.study_id in study_ids} == set(joins), "incomplete fit attempt joins")
    output = []
    for tid, join in joins.items():
        trial = planner.trials.get(tid)
        result = results.get(tid)
        require(trial.study_id == join["study"]["study_id"], "fit study mismatch")
        if trial.status.value in {"COMPLETED", "INVALID", "ABORTED"}:
            require(result is not None and result["status"] == trial.status.value, "missing fit result")
        output.append(dict(binding=thaw_json(join), result=thaw_json(result) if result else None,
            status=trial.status.value, status_history=[e.to_record() for e in planner.trials.events.records() if e.trial_id == tid]))
    return output


def write_search_artifacts(planner, search_space_id, root):
    """No selection and no copied study details. All result bundles remain linked."""
    program = planner.program(search_space_id).payload
    audit = search_audit(planner, search_space_id)
    documents = {
        "inputs/search-space.json": program["space"], "inputs/search-variants.json": program["variants"],
        "inputs/transform-specs.json": {pid: v["transforms"] for pid, v in program["variants"].items()},
        "inputs/transform-artifacts.json": {pid: v["artifacts"] for pid, v in program["variants"].items()},
        "inputs/regime-specs.json": {pid: v["regimes"] for pid, v in program["variants"].items()},
        "inputs/research-policies.json": {pid: {k: v[k] for k in ("data_policy", "sample_policy", "regime_condition")} for pid, v in program["variants"].items()},
        "audit/search-attempts.json": audit["attempts"], "audit/degrees-of-freedom.json": audit["dimensions"],
        "audit/contamination.json": audit["contamination"], "audit/multiplicity.json": audit["multiplicity"],
        "audit/transform-fits.json": audit["transform_fits"],
        "results/variant-index.json": {k: audit[k] for k in ("labels", "registered_variants", "counts", "selected_ids")}}
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    hashes = {}
    for name, record in documents.items():
        payload = canonical_json_bytes(record) + b"\n"
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as handle: handle.write(payload)
        hashes[name] = hashlib.sha256(payload).hexdigest()
    manifest = dict(labels=LABELS, search_space_id=search_space_id, files=hashes)
    manifest["search_artifact_id"] = semantic_id("search-artifact", manifest)
    with (root / "manifest.json").open("xb") as handle: handle.write(canonical_json_bytes(manifest) + b"\n")
    verify_search_artifacts(root)
    return audit


def verify_search_artifacts(root):
    root = Path(root)
    manifest = json.loads(_contained_file(root, "manifest.json").read_bytes())
    identity = manifest.pop("search_artifact_id")
    require(identity == semantic_id("search-artifact", manifest), "search artifact identity mismatch")
    docs = {name: json.loads(_verified_bytes(_contained_file(root, name), digest)) for name, digest in manifest["files"].items()}
    expected = {"inputs/search-space.json", "inputs/search-variants.json", "inputs/transform-specs.json",
        "inputs/transform-artifacts.json", "inputs/regime-specs.json", "inputs/research-policies.json",
        "audit/search-attempts.json", "audit/degrees-of-freedom.json", "audit/contamination.json",
        "audit/multiplicity.json", "audit/transform-fits.json", "results/variant-index.json"}
    require(set(docs) == expected and tuple(manifest["labels"]) == LABELS, "unexpected search artifact schema")
    space = SearchSpaceSpec.from_record(docs["inputs/search-space.json"])
    require(space.search_space_id == manifest["search_space_id"] and set(docs["inputs/search-variants.json"]) == set(space.variants), "artifact search membership mismatch")
    for pid, record in docs["inputs/search-variants.json"].items():
        variant = SearchVariant.from_record(record)
        require(canonical_json_bytes(variant.choices()) == canonical_json_bytes(space.variants[pid]), "artifact variant mismatch")
        for name, value in (("transform-specs", record["transforms"]), ("transform-artifacts", record["artifacts"]),
            ("regime-specs", record["regimes"]), ("research-policies", {k: record[k] for k in ("data_policy", "sample_policy", "regime_condition")})):
            require(docs["inputs/" + name + ".json"][pid] == value, "artifact component inventory mismatch")
    return {**manifest, "search_artifact_id": identity}
