"""Verified scalar evaluators and a separate, explicitly governed FIT operation."""
from __future__ import annotations

import hashlib
import json
import math
import statistics
from pathlib import Path

from backtest.discovery.identity import canonical_json_bytes, canonical_sha256
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile, FeatureInput, FeatureSpec, TrialStatus
from backtest.discovery.research.binning import BinningMethod, FrozenBins, assign_bins, fit_bins
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.validation import DiscoveryValidationError
from backtest.factors.contracts import FactorBinding, FactorValue
from backtest.discovery.code_provenance import runtime_code
from backtest.alpha.search.contracts import TransformArtifact, TransformSpec, require

FIXED = {"IDENTITY", "NEGATE", "ABS", "LOG", "LOG1P", "CLIP_FIXED", "FIXED_SCALE", "DIFFERENCE", "RATIO", "PRODUCT"}
STATEFUL = {"ROLLING_MEAN", "ROLLING_STD", "EWMA"}
FITTED = {"STANDARD_SCALER", "QUANTILE_EDGES"}
INTERACTIONS = {"MULTIPLICATIVE", "DIFFERENCE", "RATIO", "SPREAD", "CROSS_VENUE", "CROSS_ASSET", "LEAD_LAG", "CONDITIONAL"}


def validate_transform(spec):
    require(spec.family in {"FIXED": FIXED, "CAUSAL_STATEFUL": STATEFUL, "TRAIN_FITTED": FITTED}[spec.fitting_mode], "unsupported transform")
    arity = 2 if spec.family in {"DIFFERENCE", "RATIO", "PRODUCT"} else 1
    require(len(spec.input_feature_ids) == arity, "transform arity mismatch")
    expected = {"CLIP_FIXED": {"lower", "upper"}, "FIXED_SCALE": {"scale"}, "EWMA": {"alpha"},
                "QUANTILE_EDGES": {"quantile_count"}}.get(spec.family, set())
    require(set(spec.parameters) == expected, "unexpected or missing transform parameters")
    require(all(type(v) in (int, float) and math.isfinite(v) for v in spec.parameters.values()), "finite transform parameters required")
    if spec.family == "CLIP_FIXED":
        require(spec.parameters["lower"] <= spec.parameters["upper"], "clip bounds reversed")
    if spec.family == "EWMA":
        require(0 < spec.parameters["alpha"] <= 1, "EWMA alpha outside (0,1]")
    if spec.family == "QUANTILE_EDGES":
        require(type(spec.parameters["quantile_count"]) is int and 2 <= spec.parameters["quantile_count"] <= 100, "quantile capacity")


def feature_spec(name, version, recipe):
    """M5 loader recomputes this exact FeatureSpec from verified source bytes."""
    operation = json.loads(recipe["operation"])
    require(operation["kind"] in {"TRANSFORM", "INTERACTION"}, "unknown research node")
    ports = tuple(f"input{n}" for n in range(len(operation["input_feature_ids"])))
    require(set(ports) == set(recipe["max_age_us"]) and recipe["window_kind"] == "NONE", "research node ports/window mismatch")
    text = lambda value: canonical_json_bytes(value).decode()
    return FeatureSpec(1, name, "SYNTHETIC_RESEARCH", "SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY",
        tuple(FeatureInput(p, ("value",)) for p in ports), text(recipe), "M6_EXPLICIT_HISTORY",
        "AVAILABLE_TIME_BACKWARD_ONLY", "EXPLICIT_NULL", "AS_REGISTERED", version)


def validate_artifact(artifact):
    params = artifact.fitted_parameters
    require(artifact.runtime_code == runtime_code(), "artifact implementation mismatch")
    if artifact.spec.family == "STANDARD_SCALER":
        require(set(params) == {"mean", "scale"} and all(type(v) in (int, float) and math.isfinite(v) for v in params.values())
                and params["scale"] > 0, "invalid frozen scaler parameters")
    elif artifact.spec.family == "QUANTILE_EDGES":
        require(set(params) == {"edges"} and isinstance(params["edges"], tuple), "invalid frozen quantile parameters")
        require(all(type(v) in (int, float) and math.isfinite(v) for v in params["edges"]), "finite frozen quantile edges required")
        FrozenBins(BinningMethod.TRAIN_FIT_QUANTILES, params["edges"], "TRAIN")
    else: raise DiscoveryValidationError("unsupported fitted artifact family")


def research_binding(name, owner, operation, *, max_age_us, delay_us=0, quality_policy="CONSERVATIVE"):
    recipe = dict(output_instrument=owner.to_record(), operation=canonical_json_bytes(operation).decode(),
        max_age_us={f"input{n}": age for n, age in enumerate(max_age_us)}, trigger="ON_COHORT", timer_ids=(),
        delay_us=delay_us, window_kind="NONE", window_size=0, max_window_events=1000, min_events=1,
        quality_policy=quality_policy)
    return FactorBinding(2, "1", feature_spec(name, "1", recipe),
        FeatureImplementation("m6-research", "1", "alpha/search/transforms.py"),
        hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), runtime_code(), **recipe)


def transform_binding(name, owner, spec, *, max_age_us, artifact=None, delay_us=0):
    return research_binding(name, owner, dict(kind="TRANSFORM", input_feature_ids=spec.input_feature_ids,
        spec=spec.to_record(), artifact=artifact.apply_record() if artifact else None),
        max_age_us=max_age_us, delay_us=delay_us, quality_policy=spec.quality_policy)


def evaluate(context):
    operation = json.loads(context.operation)
    values = [context.inputs[f"input{n}"].value for n in range(len(operation["input_feature_ids"]))]
    artifact = None
    if operation["kind"] == "TRANSFORM":
        spec = TransformSpec.from_record(operation["spec"])
        validate_transform(spec)
        family, params = spec.family, spec.parameters
        if spec.fitting_mode == "TRAIN_FITTED":
            require(operation["artifact"] is not None, "frozen transform artifact required; runtime cannot fit")
            artifact = TransformArtifact.from_record(operation["artifact"])
            require(artifact.spec == spec, "artifact spec mismatch")
            validate_artifact(artifact)
            require(context.evaluation_time > artifact.information_cutoff, "fitted application must be later than training cutoff")
        if spec.fitting_mode == "CAUSAL_STATEFUL":
            require(hasattr(context, "history") and bool(context.history), "stateful transform requires bounded companion history")
            values = [v.value for v in context.history]
    else:
        family, params = operation["family"], operation["parameters"]
        require(family in INTERACTIONS, "unsupported interaction")
        family = {"MULTIPLICATIVE": "PRODUCT", "SPREAD": "DIFFERENCE", "CROSS_VENUE": "DIFFERENCE",
                  "CROSS_ASSET": "DIFFERENCE", "LEAD_LAG": "DIFFERENCE", "CONDITIONAL": "IDENTITY"}.get(family, family)
    x = values[0]
    try:
        if family == "IDENTITY": value = x
        elif family == "NEGATE": value = -x
        elif family == "ABS": value = abs(x)
        elif family == "LOG": value = math.log(x)
        elif family == "LOG1P": value = math.log1p(x)
        elif family == "DIFFERENCE": value = x - values[1]
        elif family == "RATIO": value = x / values[1]
        elif family == "PRODUCT": value = x * values[1]
        elif family == "CLIP_FIXED": value = min(params["upper"], max(params["lower"], x))
        elif family == "FIXED_SCALE": value = x * params["scale"]
        elif family == "ROLLING_MEAN": value = statistics.fmean(values)
        elif family == "ROLLING_STD": value = statistics.pstdev(values)
        elif family == "EWMA":
            # ponytail: finite-window EWMA seeded at its oldest row; no infinite hidden accumulator.
            value = x
            for point in values[1:]: value = params["alpha"] * point + (1 - params["alpha"]) * value
        elif family == "STANDARD_SCALER":
            value = (x - artifact.fitted_parameters["mean"]) / artifact.fitted_parameters["scale"]
        elif family == "QUANTILE_EDGES":
            bins = FrozenBins(BinningMethod.TRAIN_FIT_QUANTILES, tuple(artifact.fitted_parameters["edges"]), "TRAIN")
            value = assign_bins([x], bins)[0]
        else: raise DiscoveryValidationError("unsupported scalar operation")
    except (ValueError, ZeroDivisionError, OverflowError):
        return FactorValue(None, "UNDEFINED")
    return FactorValue(float(value)) if value is not None and math.isfinite(value) else FactorValue(None, "UNDEFINED")


def training_snapshot(rows, *, name="synthetic-transform-training"):
    require(bool(rows) and len(rows) <= 10000, "bounded nonempty training rows required")
    payload = canonical_json_bytes([r.to_record() for r in rows])
    return DatasetSnapshot(1, name, "SYNTHETIC_FACTOR_OBSERVATIONS", sorted({r.instrument.symbol for r in rows}),
        sorted({r.instrument.venue for r in rows}), "SYNTHETIC", min(r.evaluation_time for r in rows),
        max(r.available_time for r in rows), [DatasetSourceFile("factor-observations.json", len(payload), hashlib.sha256(payload).hexdigest())],
        "M5_FACTOR_OBSERVATION_V1", len(rows), None, max(r.available_time for r in rows))


def fit_transform(spec, rows, snapshot, *, planner, session, training_start, training_end, information_cutoff, audit_time):
    """FIT only. The caller must preregister the exact training request in its plan.

    Raw factor bytes are verified against the frozen snapshot before estimation.
    Every call starts its own existing Study/Trial session before any fitting.
    """
    from backtest.alpha.search.governance import _Entry, record_exposure
    from backtest.replay.contracts import timestamp
    require(session.trial_ledger is planner.trials and session.contamination_ledger is planner.contamination, "FIT must share official ledgers")
    require(timestamp(audit_time) >= timestamp(session.study.created_at_utc), "FIT cannot predate registration")
    require(len(planner.fit_attempts.records()) < 64, "fit attempt capacity")
    session.register_and_start(registered_at_utc=audit_time, started_at_utc=audit_time)
    planner.fit_attempts.append(_Entry(kind="FIT_ATTEMPT_BINDING", payload=dict(trial_id=session.trial.trial_id,
        plan=session.plan.to_record(), study=session.study.to_record(), transform_spec=spec.to_record())))
    try:
        training_start, training_end, information_cutoff = map(timestamp, (training_start, training_end, information_cutoff))
        request = dict(transform_spec_id=spec.transform_spec_id, training_start=training_start,
                       training_end=training_end, information_cutoff=information_cutoff)
        require(canonical_sha256(session.plan.binning_spec) == canonical_sha256({"transform_fit": request}), "fit request differs from registered plan")
        require(session.plan.research_clock.value == "AVAILABLE_TIME" and
                tuple(dict(o) for o in session.plan.outcome_specs) == ({"kind": "TRANSFORM_FIT"},), "FIT requires its own causal non-predictive plan")
        require(session.study.dataset_snapshot_id == snapshot.dataset_snapshot_id, "fit snapshot differs from study")
        validate_transform(spec)
        require(spec.fitting_mode == "TRAIN_FITTED" and len(spec.input_feature_ids) == 1, "unsupported fit")
        verified = training_snapshot(rows, name=snapshot.dataset_name)
        require(verified.dataset_snapshot_id == snapshot.dataset_snapshot_id, "training bytes/snapshot mismatch")
        require(training_start <= training_end <= information_cutoff, "invalid fit information range")
        require(all(training_start <= r.evaluation_time <= training_end and r.available_time <= information_cutoff and
            r.feature_id == spec.input_feature_ids[0] and r.value is not None and r.quality != "INVALID" and
            (spec.quality_policy != "HEALTHY_ONLY" or r.quality == "HEALTHY") for r in rows), "ineligible or future training input")
        values = [r.value for r in rows]
        if spec.family == "STANDARD_SCALER":
            parameters = dict(mean=statistics.fmean(values), scale=statistics.pstdev(values))
            require(parameters["scale"] > 0, "constant training data cannot define scaler")
        else:
            parameters = dict(edges=fit_bins(values, method="TRAIN_FIT_QUANTILES", quantile_count=spec.parameters["quantile_count"]).edges)
        artifact = TransformArtifact(spec=spec, training_snapshot=snapshot, training_start=training_start,
            training_end=training_end, information_cutoff=information_cutoff,
            input_observation_ids=tuple(r.factor_observation_id for r in rows), fitted_parameters=parameters,
            artifact_sha256=canonical_sha256(parameters), runtime_code=runtime_code(),
            code_identity=session.code_identity, environment_identity=session.environment_identity,
            fit_trial_id=session.trial.trial_id, fit_execution_plan_id=session.plan.execution_plan_id)
        planner._lineage(snapshot, [fid for row in rows for fid in row.source_factual_ids])
        record_exposure(session, "SUMMARY_STATISTICS", audit_time)
        planner.fits.append(_Entry(kind="FIT_RESULT", payload=dict(trial_id=session.trial.trial_id,
            status="COMPLETED", reason=None, artifact=artifact.to_record())))
        session.complete(completed_at_utc=audit_time)
        return artifact
    except DiscoveryValidationError as exc:
        planner.fits.append(_Entry(kind="FIT_RESULT", payload=dict(trial_id=session.trial.trial_id,
            status="INVALID", reason=str(exc), artifact=None)))
        session.terminate(status=TrialStatus.INVALID, occurred_at_utc=audit_time)
        raise
    except BaseException as exc:
        planner.fits.append(_Entry(kind="FIT_RESULT", payload=dict(trial_id=session.trial.trial_id,
            status="ABORTED", reason=type(exc).__name__ + ": " + str(exc), artifact=None)))
        session.terminate(status=TrialStatus.ABORTED, occurred_at_utc=audit_time)
        raise
