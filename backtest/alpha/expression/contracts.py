"""M8 scalar research records. Discovery still owns models, data and trial IDs."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping

from backtest.discovery.code_provenance import validate_code_version
from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.search.contracts import ids, require
from backtest.discovery.validation import validate_semantic_id, validate_sha256
from backtest.factors.contracts import integer, instrument
from backtest.replay.contracts import Instrument, timestamp

LABELS = ("SYNTHETIC_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY")
STAGE = "ALPHA_EXPRESSION_RESEARCH_READY"
MAX_FEATURES, MAX_OBSERVATIONS = 16, 10000
MISSING = {"AVAILABLE", "UPSTREAM_MISSING", "STALE_INPUT", "QUALITY_REJECTED",
           "UNDEFINED", "CONFIDENCE_UNAVAILABLE", "GATED", "WARMUP", "CONFLICT"}
UNITS = {"EXPECTED_RETURN": {"DECIMAL_RETURN", "BPS"}, "PROBABILITY": {"PROBABILITY"},
         "SCORE": {"SCORE"}, "DIRECTION": {"DIRECTION"}}


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def sid(value, prefix):
    return validate_semantic_id(value, prefix=prefix, field=prefix)


def factor_record(record):
    from backtest.factors.contracts import FactorObservation
    from backtest.alpha.search.contracts import ResearchFactorObservation
    cls = ResearchFactorObservation if "research_lineage" in record else FactorObservation
    return cls.from_record(record)


@dataclass(frozen=True, kw_only=True)
class ModelInputPolicy(_Record):
    ordered_feature_ids: tuple[str, ...]
    # Exact scope, implementation, graph and age for each semantic vector slot.
    inputs: Mapping
    output_instrument: Instrument
    quality_policy: str = "HEALTHY_ONLY"
    missingness_policy: str = "REQUIRE_COMPLETE_VECTOR"
    availability_policy: str = "PUBLISHED_AT_OR_BEFORE_INFERENCE"
    schema_version: int = 1
    version: str = "1"
    model_input_policy_id: str = ""
    _id_field = "model_input_policy_id"
    _prefix = "model-input-policy"

    def __post_init__(self):
        object.__setattr__(self, "ordered_feature_ids", ids(self.ordered_feature_ids, "feature"))
        require(len(self.ordered_feature_ids) <= MAX_FEATURES and set(self.inputs) == set(self.ordered_feature_ids), "input policy feature inventory")
        normalized = {}
        for fid, row in self.inputs.items():
            require(set(row) == {"binding_id", "implementation_id", "factor_graph_id", "instrument", "max_age_us"}, "input policy schema")
            for name, prefix in (("binding_id", "factor-binding"), ("implementation_id", "feature-implementation"), ("factor_graph_id", "factor-graph")):
                sid(row[name], prefix)
            integer(row["max_age_us"], "model input age")
            normalized[fid] = {**row, "instrument": instrument(row["instrument"]).to_record()}
        object.__setattr__(self, "inputs", _mapping(normalized, "model inputs"))
        object.__setattr__(self, "output_instrument", instrument(self.output_instrument))
        require(self.quality_policy in {"HEALTHY_ONLY", "CONSERVATIVE"} and
            self.missingness_policy == "REQUIRE_COMPLETE_VECTOR" and
            self.availability_policy == "PUBLISHED_AT_OR_BEFORE_INFERENCE", "unsupported model input policy")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ModelRuntimeBinding(_Record):
    model_artifact_id: str
    model_family: str
    artifact_format: str
    implementation_reference: str
    implementation_sha256: str
    runtime_code: str
    code_identity: Mapping
    environment_identity: Mapping
    input_policy: ModelInputPolicy
    horizon_seconds: float
    delay_us: int = 0
    prediction_semantics: str = "EXPECTED_SIMPLE_RETURN"
    units: str = "DECIMAL_RETURN"
    calibration: str = "IDENTITY"
    schema_version: int = 2
    version: str = "2"
    model_runtime_id: str = ""
    _schema_version = 2
    _id_field = "model_runtime_id"
    _prefix = "model-runtime"
    _references = {"input_policy": "model_input_policy_id"}

    def __post_init__(self):
        from backtest.discovery.models import CodeIdentity, EnvironmentIdentity
        sid(self.model_artifact_id, "model-artifact")
        object.__setattr__(self, "input_policy", _as(self.input_policy, ModelInputPolicy, "input policy"))
        for name, cls in (("code_identity", CodeIdentity), ("environment_identity", EnvironmentIdentity)):
            obj = _as(getattr(self, name), cls, name)
            object.__setattr__(self, name, _mapping(obj.to_record(), name))
        validate_code_version(self.runtime_code)
        for name in ("implementation_sha256",):
            validate_sha256(getattr(self, name), field=name)
        require(self.implementation_reference == "alpha/expression/model_runtime.py" and
            self.model_family == "RIDGE_LINEAR" and self.artifact_format == "M8_LINEAR_JSON_V1", "unsupported model implementation")
        require(self.prediction_semantics == "EXPECTED_SIMPLE_RETURN" and self.units == "DECIMAL_RETURN" and
            self.calibration == "IDENTITY", "unsupported output/calibration semantics")
        require(finite(self.horizon_seconds) and self.horizon_seconds > 0, "invalid model horizon")
        integer(self.delay_us, "inference delay")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class _Observation(_Record):
    evaluation_time: str
    available_time: str
    instrument: Instrument
    horizon_seconds: float
    units: str
    value: float | None
    quality: str
    missing_reason: str
    confidence: float | None = None
    schema_version: int = 1
    version: str = "1"

    def __post_init__(self):
        for name in ("evaluation_time", "available_time"):
            object.__setattr__(self, name, timestamp(getattr(self, name)))
        object.__setattr__(self, "instrument", instrument(self.instrument))
        require(self.available_time >= self.evaluation_time, "backdated publication")
        require(finite(self.horizon_seconds) and self.horizon_seconds > 0, "invalid observation horizon")
        require(self.quality in {"HEALTHY", "DEGRADED", "INVALID"} and self.missing_reason in MISSING, "invalid quality/missingness")
        require((self.value is None) == (self.missing_reason != "AVAILABLE"), "missing observation must be null")
        require(self.value is None or finite(self.value) and self.quality != "INVALID", "nonfinite/invalid value")
        require(self.confidence is None or finite(self.confidence) and 0 <= self.confidence <= 1, "invalid confidence")
        require(self.units in {u for values in UNITS.values() for u in values}, "unknown units")
        if self.value is not None:
            object.__setattr__(self, "value", float(self.value))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class PredictionObservation(_Observation):
    model_spec_id: str
    model_artifact_id: str
    model_runtime_id: str
    ordered_feature_ids: tuple[str, ...]
    feature_observation_ids: tuple[str | None, ...]
    prediction_semantics: str = "EXPECTED_SIMPLE_RETURN"
    uncertainty: float | None = None
    calibrated_probability: float | None = None
    prediction_observation_id: str = ""
    _id_field = "prediction_observation_id"
    _prefix = "prediction-observation"

    def __post_init__(self):
        for name, prefix in (("model_spec_id", "model-spec"), ("model_artifact_id", "model-artifact"), ("model_runtime_id", "model-runtime")):
            sid(getattr(self, name), prefix)
        object.__setattr__(self, "ordered_feature_ids", ids(self.ordered_feature_ids, "feature"))
        object.__setattr__(self, "feature_observation_ids", tuple(self.feature_observation_ids))
        require(len(self.ordered_feature_ids) == len(self.feature_observation_ids) <= MAX_FEATURES, "prediction input vector mismatch")
        for value in self.feature_observation_ids:
            if value is not None:
                sid(value, "factor-observation")
        require(self.prediction_semantics == "EXPECTED_SIMPLE_RETURN" and self.units == "DECIMAL_RETURN", "unsupported prediction semantics")
        require(self.confidence is self.uncertainty is self.calibrated_probability is None, "V1 has no evidenced uncertainty/calibration")
        require(self.value is None or None not in self.feature_observation_ids, "prediction requires complete vector")
        super().__post_init__()


@dataclass(frozen=True, kw_only=True)
class RawAlphaSpec(_Record):
    model_spec_id: str
    model_runtime_id: str
    instrument: Instrument
    horizon_seconds: float
    economic_target: str = "EXPECTED_RETURN"
    source_semantics: str = "EXPECTED_SIMPLE_RETURN"
    units: str = "DECIMAL_RETURN"
    direction_convention: str = "POSITIVE_PRICE_APPRECIATION"
    cost_semantics: str = "GROSS"
    conversion: str = "IDENTITY"
    delay_us: int = 0
    required_confidence: float | None = None
    schema_version: int = 1
    version: str = "1"
    raw_alpha_spec_id: str = ""
    _id_field = "raw_alpha_spec_id"
    _prefix = "raw-alpha-spec"

    def __post_init__(self):
        sid(self.model_spec_id, "model-spec")
        sid(self.model_runtime_id, "model-runtime")
        object.__setattr__(self, "instrument", instrument(self.instrument))
        require(self.economic_target == "EXPECTED_RETURN" and self.source_semantics == "EXPECTED_SIMPLE_RETURN", "unsupported economic target; no probability/return reinterpretation")
        require((self.conversion, self.units) in {("IDENTITY", "DECIMAL_RETURN"), ("DECIMAL_TO_BPS", "BPS")}, "explicit economic unit conversion required")
        require(self.direction_convention == "POSITIVE_PRICE_APPRECIATION" and self.cost_semantics == "GROSS", "unsupported direction/cost semantics")
        require(finite(self.horizon_seconds) and self.horizon_seconds > 0, "invalid alpha horizon")
        require(self.required_confidence is None or finite(self.required_confidence) and 0 <= self.required_confidence <= 1, "invalid alpha confidence requirement")
        integer(self.delay_us, "alpha delay")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RawAlphaObservation(_Observation):
    raw_alpha_spec_id: str
    source_prediction_id: str
    direction_convention: str = "POSITIVE_PRICE_APPRECIATION"
    raw_alpha_observation_id: str = ""
    _id_field = "raw_alpha_observation_id"
    _prefix = "raw-alpha-observation"

    def __post_init__(self):
        sid(self.raw_alpha_spec_id, "raw-alpha-spec")
        sid(self.source_prediction_id, "prediction-observation")
        require(self.direction_convention == "POSITIVE_PRICE_APPRECIATION" and self.units in UNITS["EXPECTED_RETURN"], "invalid raw alpha semantics")
        super().__post_init__()


@dataclass(frozen=True, kw_only=True)
class SignalObservation(_Observation):
    signal_node_id: str
    signal_graph_id: str
    representation: str
    source_raw_alpha_ids: tuple[str, ...]
    source_signal_ids: tuple[str, ...]
    regime_observation_ids: tuple[str, ...] = ()
    signal_observation_id: str = ""
    _id_field = "signal_observation_id"
    _prefix = "signal-observation"

    def __post_init__(self):
        sid(self.signal_node_id, "signal-node")
        sid(self.signal_graph_id, "signal-graph")
        for name, prefix in (("source_raw_alpha_ids", "raw-alpha-observation"), ("source_signal_ids", "signal-observation"), ("regime_observation_ids", "regime-observation")):
            values = tuple(sorted(set(getattr(self, name))))
            for value in values:
                sid(value, prefix)
            object.__setattr__(self, name, values)
        require(self.representation in UNITS and self.units in UNITS[self.representation], "signal representation/units mismatch")
        require(self.value is None or self.representation != "DIRECTION" or self.value in {-1, 0, 1}, "invalid direction")
        require(self.value is None or self.representation != "PROBABILITY" or 0 <= self.value <= 1, "invalid probability")
        super().__post_init__()
