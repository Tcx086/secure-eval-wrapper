"""Selection evidence over retained M6 families and explicitly registered returns.

M6 factor distributions are never interpreted as returns. Producers must bind a
return representation and this policy in StudyExecutionPlan.stability_spec before
search registration. No optimizer, return simulator, or promotion rule lives here.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import numpy as np

from backtest.alpha.contracts import _Record, _mapping
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import search_audit
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import thaw_json, utc_datetime, validate_semantic_id
from backtest.replay.contracts import timestamp
from .selection_statistics import (
    MAX_CANDIDATES, MAX_CELLS, MAX_ROWS, MAX_LAG, MAX_FOLDS, MAX_COMBINATIONS,
    return_moments, effective_sample_size, effective_trials, probabilistic_sharpe_ratio,
    expected_maximum_sharpe, cscv_pbo, unavailable,
)


@dataclass(frozen=True, kw_only=True)
class SelectionRobustnessPolicy(_Record):
    selection_metric: str
    max_lag: int
    folds: int
    minimum_block_size: int
    comparability: Mapping
    schema_version: int = 1
    version: str = "1"
    policy_id: str = ""
    _id_field = "policy_id"
    _prefix = "selection-robustness-policy"

    def __post_init__(self):
        require(isinstance(self.selection_metric, str) and bool(self.selection_metric), "registered objective required")
        for name in ("max_lag", "folds", "minimum_block_size"):
            require(type(getattr(self, name)) is int, "integer statistical policy required")
        require(0 <= self.max_lag <= MAX_LAG and 2 <= self.minimum_block_size <= MAX_ROWS, "statistical policy limits")
        c = self.comparability
        require(set(c) == {"objective", "horizon_seconds", "frequency_seconds", "return_unit", "cost_basis",
            "instruments", "period_start", "period_end", "dataset_snapshot_ids", "return_authority",
            "semantic_level", "risk_free_per_period", "annualization", "ddof", "missingness"}, "comparability fields required")
        require(c["objective"] == self.selection_metric, "objective mismatch")
        require(c["return_unit"] in {"SIMPLE_RETURN", "LOG_RETURN"} and c["cost_basis"] in {"NET", "GROSS"}, "explicit return convention required")
        require(c["semantic_level"] in {"STRATEGY_RETURN", "ALPHA_RETURN", "SYNTHETIC_RETURN"}, "factor values are not returns")
        require(c["risk_free_per_period"] == 0 and c["annualization"] == "NONE" and c["ddof"] == 1 and
                c["missingness"] == "STRICT_COMPLETE", "unsupported Sharpe/missingness convention")
        for key in ("horizon_seconds", "frequency_seconds"):
            require(type(c[key]) in (int, float) and np.isfinite(c[key]) and c[key] > 0, "positive finite horizon/frequency required")
        require(timestamp(c["period_start"]) < timestamp(c["period_end"]), "empty comparison period")
        require(bool(c["return_authority"]) and bool(c["instruments"]) and bool(c["dataset_snapshot_ids"]), "return provenance required")
        for sid in c["dataset_snapshot_ids"]:
            validate_semantic_id(sid, prefix="dataset-snapshot", field="return snapshot")
        object.__setattr__(self, "comparability", _mapping(c, "comparability"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class SelectionScope(_Record):
    payload: Mapping
    schema_version: int = 1
    version: str = "1"
    selection_scope_id: str = ""
    _id_field = "selection_scope_id"
    _prefix = "selection-scope"

    def __post_init__(self):
        object.__setattr__(self, "payload", _mapping(self.payload, "selection history"))
        self._finish()


def build_selection_scope(planner, search_space_id):
    """All retained family programs, including ancestors, siblings and continuations."""
    audit = search_audit(planner, search_space_id)
    programs = [thaw_json(e.payload) for e in planner.programs.records()
                if e.payload["space"]["campaign"]["family"] == audit["family"]]
    plans = {pid: p for program in programs for pid, p in program["plans"].items()}
    studies = {s["study_id"]: s for program in programs for s in program["studies"].values()}
    hypotheses = {s["hypothesis_id"] for s in studies.values()}
    # An unjoined study with the same hypothesis could be an earlier screen.
    # Preserve it and fail partial; callers cannot trim scope by renaming a family.
    family_trials = {a["trial_id"] for a in audit["attempts"]}
    fit_trials = {f["binding"]["trial_id"] for f in audit["transform_fits"]}
    inspected_studies = {i.get("study_id") for i in audit["contamination"]}
    external = [t.to_record() for t in planner.trials.records()
                if (t.hypothesis_id in hypotheses or t.trial_id in fit_trials or t.study_id in inspected_studies)
                and t.trial_id not in family_trials]
    return SelectionScope(payload=dict(method_version="RETAINED_SELECTION_FAMILY_V1", family=audit["family"],
        search_space_id=search_space_id, search_plan_ids=sorted(plans), study_ids=sorted(studies),
        hypothesis_ids=sorted(hypotheses), programs=programs, plans=plans, studies=studies,
        audit=audit, unjoined_hypothesis_trials=external,
        trial_records=[t.to_record() for t in planner.trials.records() if t.trial_id in family_trials],
        raw_trial_history_count=len(audit["attempts"]) + len(external),
        registered_variant_count=audit["counts"]["registered"],
        raw_attempt_slot_count=audit["multiplicity"]["registered_studies"]))


@dataclass(frozen=True, kw_only=True)
class CandidateReturnMatrix(_Record):
    selection_scope_id: str
    columns: tuple[Mapping, ...]
    rows: tuple[Mapping, ...]
    as_of: str
    schema_version: int = 1
    version: str = "1"
    matrix_id: str = ""
    _id_field = "matrix_id"
    _prefix = "candidate-return-matrix"

    def __post_init__(self):
        validate_semantic_id(self.selection_scope_id, prefix="selection-scope", field="selection scope")
        require(0 < len(self.columns) <= MAX_CANDIDATES and len(self.rows) <= MAX_ROWS and
                len(self.columns) * len(self.rows) <= MAX_CELLS, "candidate return matrix capacity exceeded")
        require(len({c["candidate_id"] for c in self.columns}) == len(self.columns) and
                len({c["trial_id"] for c in self.columns}) == len(self.columns), "duplicate candidate/trial columns")
        for c in self.columns:
            require(set(c) == {"candidate_id", "trial_id", "variant_id", "execution_plan_id", "comparability", "source_artifact_id"}, "column provenance fields required")
            for name, prefix in (("trial_id", "trial"), ("variant_id", "search-variant"), ("execution_plan_id", "execution-plan")):
                validate_semantic_id(c[name], prefix=prefix, field=name)
            require(bool(c["candidate_id"]) and bool(c["source_artifact_id"]), "candidate/return source authority required")
        object.__setattr__(self, "as_of", timestamp(self.as_of))
        previous = None
        for row in self.rows:
            require(set(row) == {"period_start", "period_end", "values", "signal_available_at", "return_available_at", "missing_reasons"}, "causal row fields required")
            start, end = timestamp(row["period_start"]), timestamp(row["period_end"])
            require(start < end and (previous is None or previous < start), "rows must be strictly chronological")
            previous = start
            for name in ("values", "signal_available_at", "return_available_at", "missing_reasons"):
                require(len(row[name]) == len(self.columns), "row/column alignment mismatch")
            for value, signal, available, reason in zip(row["values"], row["signal_available_at"], row["return_available_at"], row["missing_reasons"]):
                require(value is None or (type(value) in (int, float) and np.isfinite(value)), "use explicit null for missing returns; no NaN/Infinity")
                require(isinstance(reason, str) and (bool(reason) == (value is None)), "explicit missing return reason required")
                require(value is None or (signal is not None and available is not None), "observed return requires availability times")
                require((signal is None or timestamp(signal) <= start) and
                        (available is None or end <= timestamp(available) <= self.as_of), "available-time causality violation")
        object.__setattr__(self, "columns", tuple(_mapping(c, "return column") for c in self.columns))
        object.__setattr__(self, "rows", tuple(_mapping(r, "return row") for r in self.rows))
        for j, column in enumerate(self.columns):
            require(column["source_artifact_id"] == return_series_id(column, self.rows, j), "return source content identity mismatch")
        self._finish()


def return_series_id(column, rows, index):
    """Content identity of each typed producer return series, not a DataFrame alias."""
    return semantic_id("candidate-return-series", dict(
        column={k: thaw_json(v) for k, v in column.items() if k != "source_artifact_id"},
        observations=[dict(period_start=r["period_start"], period_end=r["period_end"],
            value=r["values"][index], signal_available_at=r["signal_available_at"][index],
            return_available_at=r["return_available_at"][index], missing_reason=r["missing_reasons"][index]) for r in rows]))


@dataclass(frozen=True, kw_only=True)
class SelectionRobustnessEvidence(_Record):
    payload: Mapping
    schema_version: int = 1
    version: str = "1"
    evidence_id: str = ""
    _id_field = "evidence_id"
    _prefix = "selection-robustness-evidence"

    def __post_init__(self):
        object.__setattr__(self, "payload", _mapping(self.payload, "selection evidence"))
        self._finish()


def evaluate_selection_robustness(scope, matrix, policy, *, selected_candidate_id):
    """Pure deterministic assessment; governed entry/verification rebuilds the scope."""
    require(matrix.selection_scope_id == scope.selection_scope_id, "matrix/scope identity mismatch")
    ids = [c["candidate_id"] for c in matrix.columns]
    require(selected_candidate_id in ids, "selected candidate absent from return matrix")
    history = scope.payload
    attempts = {a["trial_id"]: a for a in history["audit"]["attempts"]}
    exclusions, issues, indices = {}, [], []
    if history["unjoined_hypothesis_trials"]:
        issues.append("unjoined hypothesis/fit/inspected history may contain earlier selection")
    if any(i.get("study_id") not in history["studies"] for i in history["audit"]["contamination"]):
        issues.append("inspection ancestry outside registered selection studies")
    expected = canonical_json_bytes(policy.comparability)
    for trial in history["trial_records"]:
        require(timestamp(trial["completed_at_utc"] or trial["started_at_utc"] or trial["registered_at_utc"]) <= matrix.as_of,
                "matrix as_of predates retained trial lifecycle")
    # Every registered stage needs the same frozen statistical policy. Unknown
    # screens cannot disappear even when none of their winners has usable returns.
    for pid, plan in history["plans"].items():
        if canonical_json_bytes(plan["stability_spec"].get("selection_robustness")) != canonical_json_bytes(policy.to_record()):
            issues.append("missing/incompatible preregistered selection policy: " + pid)
    for j, column in enumerate(matrix.columns):
        cid, tid = column["candidate_id"], column["trial_id"]
        require(tid in attempts, "return column is outside retained trial history")
        a = attempts[tid]
        require(column["variant_id"] == a["search_variant_id"] and column["execution_plan_id"] == a["execution_plan_id"], "return column trial/variant/plan substitution")
        trial_plan = history["plans"][a["execution_plan_id"]]
        study = history["studies"][a["study_id"]]
        universe = study["evaluation_universe"]
        reason = None
        if a["status"] in {"REGISTERED", "RUNNING"}:
            reason = "trial has no finalized evaluable output"
        elif canonical_json_bytes(column["comparability"]) != expected:
            reason = "incomparable registered return convention"
        elif trial_plan["dataset_snapshot_id"] not in policy.comparability["dataset_snapshot_ids"]:
            reason = "dataset authority mismatch"
        elif not set(policy.comparability["instruments"]) <= {v + ":" + s for v in universe["venues"] for s in universe["symbols"]}:
            reason = "instrument universe mismatch"
        elif timestamp(universe["start_time"]) > timestamp(policy.comparability["period_start"]) or timestamp(universe["end_time"]) < timestamp(policy.comparability["period_end"]):
            reason = "return period outside registered study"
        if reason:
            exclusions[cid] = reason
            issues.append(reason + ": " + cid)
        else:
            indices.append(j)
    provided = {c["trial_id"] for c in matrix.columns}
    for tid, a in attempts.items():
        if tid not in provided:
            reason = "no comparable returns: " + a["status"]
            exclusions[tid] = reason
            if a["status"] == "COMPLETED" or (a.get("result") and a["result"].get("detail")):
                issues.append("evaluable/inspected attempt omitted: " + tid)
    for registration in history["audit"]["registered_variants"]:
        if not registration["executed"]:
            exclusions[registration["execution_plan_id"]] = "REGISTERED_UNEXECUTED: retained, no return output"
    c = policy.comparability
    times = [utc_datetime(r["period_start"], field="period_start") for r in matrix.rows]
    for i, row in enumerate(matrix.rows):
        start, end = times[i], utc_datetime(row["period_end"], field="period_end")
        require(timestamp(c["period_start"]) <= timestamp(row["period_start"]) and timestamp(row["period_end"]) <= timestamp(c["period_end"]), "row outside registered evaluation period")
        require(abs((end - start).total_seconds() - c["horizon_seconds"]) < 1e-6, "target horizon mismatch")
        if i:
            require(abs((start - times[i-1]).total_seconds() - c["frequency_seconds"]) < 1e-6, "irregular/missing row; retain explicit nulls on registered grid")
    duration = (utc_datetime(c["period_end"], field="end") - utc_datetime(c["period_start"], field="start")).total_seconds()
    expected_rows = int((duration - c["horizon_seconds"]) / c["frequency_seconds"] + 1e-9) + 1
    if not times or timestamp(matrix.rows[0]["period_start"]) != timestamp(c["period_start"]) or len(times) != expected_rows:
        issues.append("incomplete registered evaluation grid")
    x = np.array([[np.nan if v is None else v for v in r["values"]] for r in matrix.rows], dtype=float).reshape(len(matrix.rows), len(ids))
    selected = ids.index(selected_candidate_id)
    moments = return_moments(x[:, selected])
    ess = effective_sample_size(x[:, selected], max_lag=policy.max_lag)
    psr = probabilistic_sharpe_ratio(moments, ess["effective_sample_count"])
    trials = effective_trials(x[:, indices], [ids[j] for j in indices])
    exclusions.update(trials["exclusions"])
    # Missing candidate columns must not lower multiplicity by disappearing.
    if not np.isfinite(x[:, indices]).all():
        issues.append("incomplete comparable return columns")
    usable = [ids.index(cid) for cid in trials["usable_candidate_ids"]]
    sharpes = [return_moments(x[:, j])["sharpe"] for j in usable]
    benchmark = expected_maximum_sharpe(sharpes, trials["effective_trial_count"])
    reason = "; ".join(sorted(set(issues))) if issues else None
    dsr = probabilistic_sharpe_ratio(moments, ess["effective_sample_count"], benchmark=benchmark["benchmark_sharpe"]) if benchmark["status"] == "MEASURED" else unavailable(benchmark["reason"], probability=None)
    if policy.selection_metric != "SHARPE":
        dsr = unavailable("DSR null models Sharpe selection only", status="NOT_APPLICABLE", probability=None)
    if selected not in usable:
        dsr = unavailable("selected candidate excluded/degenerate", probability=None)
    overlap = c["horizon_seconds"] > c["frequency_seconds"]
    unsupported_cost = policy.selection_metric == "NET_RETURN" and c["cost_basis"] != "NET"
    pbo = cscv_pbo(x[:0, usable] if reason or overlap or unsupported_cost else x[:, usable], [ids[j] for j in usable], folds=policy.folds,
        minimum_block_size=policy.minimum_block_size, metric=policy.selection_metric)
    if overlap:
        pbo = {**pbo, "status": "NOT_APPLICABLE", "reason": "overlapping forward-return horizons; register non-overlapping representation", "probability": None,
               "logits": [], "oos_percentiles": [], "is_winners": [], "combination_count": 0}
    if unsupported_cost:
        pbo = {**pbo, "status": "NOT_APPLICABLE", "reason": "NET_RETURN requires net cost basis", "probability": None}
    if reason:
        dsr = {**dsr, "status": "NOT_APPLICABLE", "reason": "PARTIAL_SELECTION_SCOPE: " + reason, "probability": None}
        pbo = {**pbo, "status": "NOT_APPLICABLE", "reason": "PARTIAL_SELECTION_SCOPE: " + reason, "probability": None,
               "logits": [], "oos_percentiles": [], "is_winners": [], "combination_count": 0}
    dsr.update(method_version="DSR_SELECTION_V1", selected_candidate_id=selected_candidate_id,
        selection_scope_id=scope.selection_scope_id, selected_sharpe=moments.get("sharpe"),
        benchmark_sharpe=benchmark["benchmark_sharpe"] if dsr["status"] == "MEASURED" else None, raw_trial_count=history["raw_trial_history_count"],
        statistical_candidate_count=len(usable), effective_trial_count=trials["effective_trial_count"],
        raw_sample_count=len(x), effective_sample_count=ess["effective_sample_count"],
        skew=moments.get("skew"), kurtosis=moments.get("kurtosis"), trial_sharpe_dispersion=benchmark.get("trial_sharpe_dispersion"))
    warnings = ["Evidence only; no universal acceptance threshold or clean-OOS claim.",
                "ESS is a conservative fixed-lag diagnostic, not a full HAC Sharpe variance estimator."]
    if history["audit"]["contamination"]:
        warnings.append("Retained inspections remain contaminated/previously seen; statistics cannot reset exposure.")
    dsr["warnings"] = warnings
    dsr["sharpe_convention"] = thaw_json(policy.comparability)
    if reason:
        benchmark = {**benchmark, "status": "NOT_APPLICABLE", "reason": "PARTIAL_SELECTION_SCOPE", "benchmark_sharpe": None}
    return SelectionRobustnessEvidence(payload=dict(selection_scope=scope.to_record(), selected_candidate=selected_candidate_id,
        return_statistics=moments, effective_sample_size=ess, effective_trials=trials, expected_maximum_sharpe=benchmark,
        psr=psr, dsr=dsr, pbo=pbo, applicability=dict(scope_status="PARTIAL_SELECTION_SCOPE" if reason else "COMPLETE",
            reason=reason, exclusions=exclusions, raw_trial_history_count=history["raw_trial_history_count"],
            statistical_candidate_count=len(usable)), warnings=warnings,
        provenance=dict(matrix_id=matrix.matrix_id, policy=policy.to_record(), return_authorities=[thaw_json(c) for c in matrix.columns],
            contamination=thaw_json(history["audit"]["contamination"])),
        method_versions=dict(scope="RETAINED_SELECTION_FAMILY_V1", evidence="SELECTION_ROBUSTNESS_V1")))


def write_selection_artifacts(root, *, planner, search_space_id, matrix, policy, selected_candidate_id):
    from backtest.alpha.evidence.storage import write_json, hashes
    scope = build_selection_scope(planner, search_space_id)
    evidence = evaluate_selection_robustness(scope, matrix, policy, selected_candidate_id=selected_candidate_id)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    docs = {"selection-scope.json": scope.to_record(), "candidate-returns.json": matrix.to_record(),
            "selection-policy.json": policy.to_record(), "selection-evidence.json": evidence.to_record(),
            "robustness/dsr.json": thaw_json(evidence.payload["dsr"]), "robustness/pbo.json": thaw_json(evidence.payload["pbo"])}
    for name, doc in docs.items():
        write_json(root / name, doc)
    write_json(root / "manifest.json", dict(evidence_id=evidence.evidence_id, search_space_id=search_space_id, files=hashes(root, docs)))
    return evidence


def verify_selection_artifacts(root, *, planner):
    from backtest.alpha.evidence.storage import json_record, verify_files
    manifest = json_record(root, "manifest.json")
    names = {"selection-scope.json", "candidate-returns.json", "selection-policy.json", "selection-evidence.json", "robustness/dsr.json", "robustness/pbo.json"}
    require(set(manifest) == {"evidence_id", "search_space_id", "files"} and set(manifest["files"]) == names, "selection artifact inventory mismatch")
    verify_files(root, manifest["files"], complete=True)
    docs = {name: json_record(root, name, manifest["files"][name]) for name in names}
    scope = build_selection_scope(planner, manifest["search_space_id"])
    require(canonical_json_bytes(scope.to_record()) == canonical_json_bytes(docs["selection-scope.json"]), "retained selection history changed or omitted")
    matrix = CandidateReturnMatrix.from_record(docs["candidate-returns.json"])
    policy = SelectionRobustnessPolicy.from_record(docs["selection-policy.json"])
    evidence = evaluate_selection_robustness(scope, matrix, policy, selected_candidate_id=docs["selection-evidence.json"]["payload"]["selected_candidate"])
    require(evidence.evidence_id == manifest["evidence_id"] and canonical_json_bytes(evidence.to_record()) == canonical_json_bytes(docs["selection-evidence.json"]), "selection machine evidence mismatch")
    for name in ("dsr", "pbo"):
        require(canonical_json_bytes(evidence.payload[name]) == canonical_json_bytes(docs["robustness/" + name + ".json"]), "selection statistic mismatch")
    return evidence
