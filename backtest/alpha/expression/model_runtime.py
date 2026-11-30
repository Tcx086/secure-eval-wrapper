"""Exact JSON model loading and inference. There is deliberately no fitting API."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.contracts import FeatureSetSpec, ModelArtifact
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import shifted
from backtest.discovery.identity import canonical_json_bytes
from backtest.factors.engine import quality
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import (LABELS, MAX_OBSERVATIONS, ModelInputPolicy, ModelRuntimeBinding,
                        PredictionObservation, factor_record, finite)


def bind_model(artifact, policy, *, delay_us=0):
    return ModelRuntimeBinding(model_artifact_id=artifact.model_artifact_id,
        model_family=artifact.model_spec.family, artifact_format=artifact.artifact_format,
        implementation_reference="alpha/expression/model_runtime.py",
        implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        runtime_code=runtime_code(), code_identity=artifact.code_identity.to_record(),
        environment_identity=artifact.environment_identity.to_record(), input_policy=policy,
        horizon_seconds=artifact.model_spec.outcome.horizon_seconds, delay_us=delay_us)


def _vector(policy, rows, at):
    """Physical order never supplies semantic order. Ambiguous ties fail closed."""
    require(len(rows) <= MAX_OBSERVATIONS, "model observation capacity")
    buckets = {fid: [] for fid in policy.ordered_feature_ids}
    seen = set()
    for original in rows:
        row = factor_record(original.to_record())
        require(row.feature_id in buckets, "hidden or substituted model feature")
        rule = policy.inputs[row.feature_id]
        require(row.binding_id == rule["binding_id"] and row.implementation_id == rule["implementation_id"] and
            row.factor_graph_id == rule["factor_graph_id"] and row.instrument.to_record() == dict(rule["instrument"]), "model input binding/scope substitution")
        require(row.factor_observation_id not in seen, "duplicate input observation")
        seen.add(row.factor_observation_id)
        if row.available_time <= at:
            buckets[row.feature_id].append(row)
    chosen, missing = [], "AVAILABLE"
    for fid in policy.ordered_feature_ids:
        items = buckets[fid]
        latest = max((o.available_time for o in items), default=None)
        candidates = [o for o in items if o.available_time == latest]
        require(len(candidates) <= 1, "ambiguous simultaneous model input")
        row = candidates[0] if candidates else None
        chosen.append(row)
        reason = "AVAILABLE"
        if row is None or row.missing_reason != "AVAILABLE":
            reason = "UPSTREAM_MISSING"
        elif row.quality == "INVALID" or policy.quality_policy == "HEALTHY_ONLY" and row.quality != "HEALTHY":
            reason = "QUALITY_REJECTED"
        elif row.source_age_time is None or shifted(row.source_age_time, policy.inputs[fid]["max_age_us"]) < at:
            reason = "STALE_INPUT"
        if missing == "AVAILABLE":
            missing = reason
    return tuple(chosen), missing


@dataclass(frozen=True, init=False)
class FrozenModelRuntime:
    artifact: ModelArtifact
    feature_set: FeatureSetSpec
    binding: ModelRuntimeBinding
    model_bytes: bytes
    weights: tuple[float, ...]
    intercept: float

    @research_operation
    def __init__(self, artifact, feature_set, binding, model_bytes):
        artifact = ModelArtifact.from_record(artifact.to_record())
        feature_set = FeatureSetSpec.from_record(feature_set.to_record())
        binding = ModelRuntimeBinding.from_record(binding.to_record())
        require(len(model_bytes) <= 1024 * 1024, "model byte capacity")
        artifact.verify_bytes(model_bytes)  # Must precede JSON parsing.
        require(artifact.artifact_format == binding.artifact_format == "M8_LINEAR_JSON_V1" and
            artifact.model_artifact_id == binding.model_artifact_id and artifact.model_spec.family == binding.model_family,
            "model artifact binding mismatch")
        require(binding.implementation_sha256 == hashlib.sha256(Path(__file__).read_bytes()).hexdigest() and
            binding.runtime_code == runtime_code(), "model runtime bytes mismatch")
        require(canonical_json_bytes(binding.code_identity) == canonical_json_bytes(artifact.code_identity.to_record()) and
            canonical_json_bytes(binding.environment_identity) == canonical_json_bytes(artifact.environment_identity.to_record()), "model code/environment substitution")
        require(artifact.model_spec.feature_set_id == feature_set.feature_set_id and
            tuple(f.feature_id for f in feature_set.features) == binding.input_policy.ordered_feature_ids and
            all(binding.input_policy.inputs[f.feature_id]["implementation_id"] == i.implementation_id for f, i in zip(feature_set.features, feature_set.implementations)), "ordered feature set mismatch")
        require(artifact.model_spec.outcome.outcome_type.value == "FORWARD_SIMPLE_RETURN" and
            artifact.model_spec.outcome.clock.value == "AVAILABLE_TIME" and
            artifact.model_spec.outcome.horizon_seconds == binding.horizon_seconds, "model output target mismatch")
        data = json.loads(model_bytes)
        require(set(data) == {"format", "model_spec_id", "feature_set_id", "ordered_feature_ids", "weights", "intercept",
            "prediction_semantics", "units", "horizon_seconds", "labels"}, "model JSON schema")
        require(canonical_json_bytes(data) == model_bytes, "model JSON must be canonical; duplicate/extra data rejected")
        require(data["format"] == artifact.artifact_format and tuple(data["labels"]) == LABELS and
            data["model_spec_id"] == artifact.model_spec.model_spec_id and data["feature_set_id"] == feature_set.feature_set_id and
            tuple(data["ordered_feature_ids"]) == binding.input_policy.ordered_feature_ids and
            data["prediction_semantics"] == binding.prediction_semantics and data["units"] == binding.units and
            data["horizon_seconds"] == binding.horizon_seconds, "model byte semantics mismatch")
        require(len(data["weights"]) == len(feature_set.features) and all(finite(w) for w in data["weights"]) and finite(data["intercept"]), "invalid model coefficients")
        for name, value in dict(artifact=artifact, feature_set=feature_set, binding=binding,
            model_bytes=model_bytes, weights=tuple(data["weights"]), intercept=data["intercept"]).items():
            object.__setattr__(self, name, value)

    def predict(self, rows, *, evaluation_time):
        at = timestamp(evaluation_time)
        policy = self.binding.input_policy
        embargo = self.artifact.model_spec.training_policy["embargo_seconds"]
        require(at > shifted(self.artifact.training_information_cutoff, int(embargo * 1000000)), "inference must follow training cutoff and embargo")
        chosen, missing = _vector(policy, rows, at)
        value = None
        if missing == "AVAILABLE":
            try:
                value = math.fsum([self.intercept, *(w * o.value for w, o in zip(self.weights, chosen))])
            except (OverflowError, ValueError):
                value = None
            if value is None or not math.isfinite(value):
                value, missing = None, "UNDEFINED"
        return PredictionObservation(model_spec_id=self.artifact.model_spec.model_spec_id,
            model_artifact_id=self.artifact.model_artifact_id, model_runtime_id=self.binding.model_runtime_id,
            evaluation_time=at, available_time=shifted(at, self.binding.delay_us), instrument=policy.output_instrument,
            ordered_feature_ids=policy.ordered_feature_ids,
            feature_observation_ids=tuple(o.factor_observation_id if o else None for o in chosen), value=value,
            prediction_semantics=self.binding.prediction_semantics, units=self.binding.units,
            horizon_seconds=self.binding.horizon_seconds, quality=quality(o.quality for o in chosen if o), missing_reason=missing)
