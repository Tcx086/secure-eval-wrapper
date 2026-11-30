"""Train-only nuisance fitting and common-sample F2R0 nested OOS models."""
import math

from backtest.alpha.expression.contracts import finite
from backtest.alpha.expression.training import _outcome, _outcome_id
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import shifted
from backtest.discovery.identity import semantic_id
from backtest.discovery.research.candidate_redundancy import (CandidatePanelObservation, CandidateRedundancyConfig,
    CandidateRedundancyEngine, NestedModelPolicy, ResidualizationPolicy, _fit_model, _split)
from backtest.discovery.research.splits import PurgeEmbargoContract
from backtest.factors.engine import time
from backtest.replay.contracts import timestamp


def _targets(plan, data):
    spec, result = plan.incremental, {}
    contract = PurgeEmbargoContract(spec.outcome_spec.horizon_seconds, spec.embargo_seconds)
    protected = shifted(spec.residualization_policy["evaluation_start"], -int(spec.embargo_seconds * 1000000))
    for record in data["outcomes"]:
        o = _outcome(record)
        at = timestamp(o.evaluation_time)
        require(at not in result, "ambiguous diagnostic target")
        require(o.feature_id == spec.target_feature_id and o.outcome_type == spec.outcome_spec.outcome_type and
            timestamp(o.feature_cutoff_time) == timestamp(o.outcome_window_start) == at, "diagnostic target scope/semantics mismatch")
        end = timestamp(contract.outcome_window_end(at))
        require(timestamp(o.outcome_window_end) == end and end <= spec.information_cutoff, "diagnostic target window/cutoff mismatch")
        if o.value is not None:
            require(finite(o.value) and o.missing_reason is None and len(o.source_observation_ids) >= 2 and o.target_observation_time is not None, "invalid diagnostic label")
            actual = timestamp(o.target_observation_time)
            require(at < actual <= spec.information_cutoff and abs((time(actual)-time(end)).total_seconds()) <= spec.outcome_spec.maximum_alignment_gap_seconds and
                (actual >= end if spec.outcome_spec.alignment_rule.value == "FIRST_AT_OR_AFTER" else actual <= end), "label maturity/alignment failure")
            if at <= timestamp(spec.residualization_policy["train_end"]):
                require(end < protected and actual < protected, "training label leaks across protected evaluation boundary")
        else:
            require(o.missing_reason is not None, "null target requires missingness")
        result[at] = o
    return result


def incremental_diagnostics(plan, aligned, data, *, code_identity, study_id=None, trial_id=None, comparison_count=4):
    targets = _targets(plan,data)
    spec = plan.incremental
    split = ResidualizationPolicy(**spec.residualization_policy)
    a, b = spec.reference_id, spec.candidate_id
    rows, audit = [], []
    for row in aligned.rows:
        at = row["target_time"]
        target = targets.get(at)
        values = {cid: leg["value"] for cid,leg in row["legs"].items()}
        complete = all(v is not None for v in values.values()) and target is not None and target.value is not None
        audit.append(dict(time=at, common_eligible=complete,
            dropped_components=[cid for cid,v in values.items() if v is None], target_id=None if target is None else _outcome_id(target),
            target_missing=target is None or target.value is None))
        # All models and residual estimates consume the identical registered mask.
        if not complete:
            continue
        rows.append(CandidatePanelObservation(at, at, {a:values[a],b:values[b]},
            {cid:values[cid] for cid in split.baseline_spec_ids}, target.value,
            asset=spec.target_instrument["symbol"], venue=spec.target_instrument["venue"], regime=row["regime"],
            target_window_start=target.outcome_window_start, target_window_end=target.outcome_window_end,
            target_horizon_seconds=spec.outcome_spec.horizon_seconds))
    if plan.panel.missingness_policy == "STRICT_COMPLETE" and any(not r["common_eligible"] for r in audit):
        rows = []
    config = CandidateRedundancyConfig((a,b), (plan.panel.snapshot.dataset_snapshot_id,), plan.diagnostic_family_id,
        comparison_count, plan.registered_dimensions, code_identity, missing_data_policy=plan.panel.missingness_policy,
        minimum_samples=plan.dependence.minimum_samples, residualization_policy=split,
        nested_model_policy=NestedModelPolicy(a,b), study_manifest_id=study_id, trial_id=trial_id)
    scopes = {"ALL": rows}
    if plan.panel.regime:
        # Same global TRAIN coefficients for every scope; only OOS rows are sliced.
        for label in plan.panel.regime.regime["labels"]:
            scopes["REGIME:" + label] = [r for r in rows if timestamp(r.evaluation_time) <= timestamp(split.train_end) or r.regime == label]
    results, evidence = {}, []
    for scope, selected in sorted(scopes.items()):
        item = CandidateRedundancyEngine().evaluate(selected, config=config, created_at=plan.panel.alignment.target_times[-1])
        evidence.append(item)
        train, evaluation, purged = _split(selected,split,governed_target_oos=True)
        fits = {}
        for response in (a,b):
            coef,residuals,nt,ne = _fit_model(train,evaluation,predictors=split.baseline_spec_ids,response=response,candidates={a,b},
                minimum_train_samples=split.minimum_train_samples, minimum_evaluation_samples=split.minimum_evaluation_samples)
            fits[response] = dict(coefficients=None if coef is None else coef.tolist(), n_train=nt,n_evaluation=ne,
                predictors=list(split.baseline_spec_ids), residuals=residuals)
        # B's reconstruction against the COMPLETE baseline library catches joint-span redundancy.
        coef, residuals, nt, ne = _fit_model(train,evaluation,predictors=plan.baseline.component_ids,response=b,candidates={a,b},
            minimum_train_samples=split.minimum_train_samples,minimum_evaluation_samples=split.minimum_evaluation_samples)
        measured = coef is not None and nt >= split.minimum_train_samples and ne >= split.minimum_evaluation_samples
        vals = [r.signals[b] for r in evaluation]
        mean = math.fsum(vals)/len(vals) if vals else 0.
        variance = math.fsum((v-mean)**2 for v in vals)
        explained = 1-math.fsum(v*v for v in residuals if v is not None)/variance if measured and variance > 1e-14 else None
        # Coefficients for all four nested models are retained using the SAME F2R0 fitter.
        nested_fits = {}
        for model in item.nested_model_evidence.models:
            co,_,_,_ = _fit_model(train,evaluation,predictors=model.predictors,response="__target__",candidates={a,b},
                minimum_train_samples=split.minimum_train_samples,minimum_evaluation_samples=split.minimum_evaluation_samples)
            nested_fits[model.model_id] = None if co is None else co.tolist()
        results[scope] = dict(evidence=item.to_record(), nuisance_fits=fits, nested_coefficients=nested_fits,
            baseline_reconstruction=dict(coefficients=None if coef is None else coef.tolist(), predictors=list(plan.baseline.component_ids),
                explained_fraction=explained, n_train=nt,n_evaluation=ne,status="MEASURED" if explained is not None else "INSUFFICIENT_OR_UNDEFINED"),
            common_train_times=[r.evaluation_time for r in train], common_evaluation_times=[r.evaluation_time for r in evaluation],
            purged_train_targets=purged, split=spec.to_record())
    result = dict(scopes=results, common_sample_audit=audit, target_instrument=dict(spec.target_instrument),
        training_mask="ALL_COMPONENTS_AND_TARGET", evaluation_mask="ALL_COMPONENTS_AND_TARGET", target_units="OUTCOME_SPEC_AS_REGISTERED")
    result["incremental_evidence_id"] = semantic_id("m9-incremental-evidence",result)
    return result, tuple(evidence)
