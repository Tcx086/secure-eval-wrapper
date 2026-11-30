"""M5 records; FeatureSpec remains the semantic authority. Scalar V1 only."""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Mapping
from types import MappingProxyType

from backtest.discovery.code_provenance import validate_code_version
from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.discovery.models import FeatureSpec
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.validation import (DiscoveryValidationError, require_text,
    validate_semantic_id, validate_sha256)
from backtest.replay.contracts import Instrument, timestamp


class FactorMissingReason(str, Enum):
    AVAILABLE = "AVAILABLE"
    MISSING_SOURCE = "MISSING_SOURCE"
    INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
    STALE_INPUT = "STALE_INPUT"
    QUALITY_REJECTED = "QUALITY_REJECTED"
    UNTRUSTED_BOOK = "UNTRUSTED_BOOK"
    UNDEFINED = "UNDEFINED"
    UPSTREAM_MISSING = "UPSTREAM_MISSING"


def instrument(value):
    return value if isinstance(value, Instrument) else Instrument(**value)


def integer(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise DiscoveryValidationError(f"{name} must be an integer >= {minimum}")


def texts(values):
    if isinstance(values, (str, bytes)):
        raise DiscoveryValidationError("expected a sequence of identities/reasons")
    return tuple(sorted({require_text(v, field="identity/reason") for v in values}))


@dataclass(frozen=True)
class FactSourceSpec(_Record):
    schema_version: int
    version: str
    instrument: Instrument
    kind: str
    field: str
    fact_source_id: str = ""
    _id_field = "fact_source_id"
    _prefix = "fact-source"

    def __post_init__(self):
        object.__setattr__(self, "instrument", instrument(self.instrument))
        fields = {"TRADE": {"price", "size", "trades"},
                  "OPEN_INTEREST": {"open_interest"}, "FUNDING": {"funding_rate"},
                  "LIQUIDATION": {"price", "size"}, "BOOK": {"best_bid", "best_ask"}}
        if self.kind.startswith("REFERENCE_PRICE:"):
            from backtest.discovery.data.models import ReferenceType
            ReferenceType(self.kind.split(":", 1)[1])
            allowed = {"price"}
        else:
            allowed = fields.get(self.kind, set())
        if self.field not in allowed:
            raise DiscoveryValidationError("unsupported factual kind/field")
        self._finish()


@dataclass(frozen=True)
class FactorBinding(_Record):
    schema_version: int
    version: str
    feature: FeatureSpec
    implementation: FeatureImplementation
    implementation_sha256: str
    runtime_code: str
    output_instrument: Instrument
    operation: str
    max_age_us: Mapping[str, int]
    trigger: str = "ON_COHORT"
    timer_ids: tuple[str, ...] = ()
    delay_us: int = 0
    window_kind: str = "NONE"
    window_size: int = 0
    max_window_events: int = 1000
    min_events: int = 1
    quality_policy: str = "CONSERVATIVE"
    binding_id: str = ""
    _schema_version = 2
    _id_field = "binding_id"
    _prefix = "factor-binding"
    _references = {"feature": "feature_id", "implementation": "implementation_id"}

    def __post_init__(self):
        for field, cls in (("feature", FeatureSpec), ("implementation", FeatureImplementation)):
            object.__setattr__(self, field, _as(getattr(self, field), cls, field))
        object.__setattr__(self, "output_instrument", instrument(self.output_instrument))
        validate_code_version(self.runtime_code)
        for field in ("implementation_sha256",):
            validate_sha256(getattr(self, field), field=field)
        object.__setattr__(self, "max_age_us", _mapping(self.max_age_us, "max_age_us"))
        if set(self.max_age_us) != {p.source for p in self.feature.inputs}:
            raise DiscoveryValidationError("age policy must cover every input port")
        for value in self.max_age_us.values():
            integer(value, "maximum age")
        for field in ("delay_us", "window_size"):
            integer(getattr(self, field), field)
        for field in ("max_window_events", "min_events"):
            integer(getattr(self, field), field, 1)
        if self.min_events > self.max_window_events:
            raise DiscoveryValidationError("warmup exceeds window capacity")
        if self.window_kind not in {"NONE", "TIME", "COUNT"}:
            raise DiscoveryValidationError("unsupported window")
        if (self.window_kind == "NONE") != (self.window_size == 0):
            raise DiscoveryValidationError("window size must match window kind")
        if self.window_kind == "COUNT" and not self.min_events <= self.window_size <= self.max_window_events:
            raise DiscoveryValidationError("count window exceeds capacity/warmup")
        if self.trigger not in {"ON_COHORT", "ON_TIMER"}:
            raise DiscoveryValidationError("unsupported trigger")
        object.__setattr__(self, "timer_ids", texts(self.timer_ids))
        if bool(self.timer_ids) != (self.trigger == "ON_TIMER"):
            raise DiscoveryValidationError("timer trigger requires explicit timer IDs only")
        if self.quality_policy not in {"CONSERVATIVE", "HEALTHY_ONLY"}:
            raise DiscoveryValidationError("unsupported quality policy")
        require_text(self.operation, field="operation")
        self._finish()

    def recipe(self):
        return {name: self.to_record()[name] for name in ("output_instrument", "operation",
            "max_age_us", "trigger", "timer_ids", "delay_us", "window_kind", "window_size",
            "max_window_events", "min_events", "quality_policy")}


@dataclass(frozen=True)
class FactorObservation(_Record):
    schema_version: int
    version: str
    feature_id: str
    implementation_id: str
    binding_id: str
    factor_graph_id: str
    evaluation_time: str
    available_time: str
    instrument: Instrument
    value: float | None
    source_factual_ids: tuple[str, ...]
    source_event_ids: tuple[str, ...]
    upstream_observation_ids: tuple[str, ...]
    input_available_times: Mapping[str, str]
    source_time_start: str | None
    source_time_end: str | None
    source_age_time: str | None
    quality: str
    quality_reasons: tuple[str, ...]
    missing_reason: str
    value_type: str = "FLOAT64"
    shape: tuple[int, ...] = ()
    model_artifact_id: str | None = None
    factor_observation_id: str = ""
    _id_field = "factor_observation_id"
    _prefix = "factor-observation"

    def __post_init__(self):
        for field, prefix in (("feature_id", "feature"), ("implementation_id", "feature-implementation"),
                              ("binding_id", "factor-binding"), ("factor_graph_id", "factor-graph")):
            validate_semantic_id(getattr(self, field), prefix=prefix, field=field)
        object.__setattr__(self, "instrument", instrument(self.instrument))
        for field in ("evaluation_time", "available_time", "source_time_start", "source_time_end", "source_age_time"):
            if getattr(self, field) is not None:
                object.__setattr__(self, field, timestamp(getattr(self, field)))
        times = {k: timestamp(v) for k, v in self.input_available_times.items()}
        object.__setattr__(self, "input_available_times", _mapping(times, "input_available_times", empty=True))
        if self.available_time < self.evaluation_time or any(t > self.evaluation_time for t in times.values()):
            raise DiscoveryValidationError("future input or backdated publication")
        if (self.source_time_start is None) != (self.source_time_end is None):
            raise DiscoveryValidationError("incomplete source range")
        if self.source_time_start is not None and not self.source_time_start <= self.source_time_end <= self.evaluation_time:
            raise DiscoveryValidationError("invalid source range")
        if self.source_age_time is not None and (self.source_time_start is None or
            not self.source_time_start <= self.source_age_time <= self.source_time_end):
            raise DiscoveryValidationError("freshness anchor outside source range")
        for field in ("source_factual_ids", "source_event_ids", "upstream_observation_ids", "quality_reasons"):
            object.__setattr__(self, field, texts(getattr(self, field)))
        for value in self.upstream_observation_ids:
            validate_semantic_id(value, prefix="factor-observation", field="upstream observation")
        reason = FactorMissingReason(self.missing_reason).value
        object.__setattr__(self, "missing_reason", reason)
        if self.quality not in {"HEALTHY", "DEGRADED", "INVALID"}:
            raise DiscoveryValidationError("unknown quality")
        if self.value_type != "FLOAT64" or tuple(self.shape) != () or self.model_artifact_id is not None:
            raise DiscoveryValidationError("V1 supports unfitted scalar factors only")
        object.__setattr__(self, "shape", ())
        if reason == "AVAILABLE":
            if self.quality == "INVALID" or type(self.value) not in (int, float) or not math.isfinite(self.value):
                raise DiscoveryValidationError("available factor requires a finite valid scalar")
            object.__setattr__(self, "value", float(self.value))
        elif self.value is not None:
            raise DiscoveryValidationError("missing factor must have null value")
        self._finish()


@dataclass(frozen=True)
class FactorInput:
    """Only the selected causal values, never a replay/query handle."""
    value: float | None = None
    trades: tuple = ()
    factual_ids: tuple[str, ...] = ()
    event_ids: tuple[str, ...] = ()
    upstream_ids: tuple[str, ...] = ()
    available_time: str | None = None
    source_start: str | None = None
    source_end: str | None = None
    age_time: str | None = None
    quality: str = "HEALTHY"
    reasons: tuple[str, ...] = ()
    missing: str = "AVAILABLE"

    def __post_init__(self):
        object.__setattr__(self, "trades", tuple(self.trades))
        for field in ("factual_ids", "event_ids", "upstream_ids", "reasons"):
            object.__setattr__(self, field, texts(getattr(self, field)))


@dataclass(frozen=True)
class FactorExecutionContext:
    feature_id: str
    evaluation_time: str
    operation: str
    window_seconds: float
    inputs: Mapping[str, FactorInput]

    def __post_init__(self):
        object.__setattr__(self, "inputs", MappingProxyType(dict(self.inputs)))


@dataclass(frozen=True)
class FactorValue:
    value: float | None
    missing_reason: str = "AVAILABLE"

    def __post_init__(self):
        if self.missing_reason not in {"AVAILABLE", "UNDEFINED"}:
            raise DiscoveryValidationError("evaluators may only report value or undefined")
        if self.missing_reason == "UNDEFINED":
            if self.value is not None:
                raise DiscoveryValidationError("undefined value must be null")
        elif type(self.value) not in (int, float) or not math.isfinite(self.value):
            raise DiscoveryValidationError("invalid evaluator scalar")


@dataclass(frozen=True)
class FactorStatusEvent(_Record):
    schema_version: int
    version: str
    binding_id: str
    status: str
    previous_event_id: str | None
    recorded_at: str
    status_event_id: str = ""
    _id_field = "status_event_id"
    _prefix = "factor-status"

    def __post_init__(self):
        validate_semantic_id(self.binding_id, prefix="factor-binding", field="binding_id")
        if self.status not in {"REGISTERED", "ACTIVE", "DEPRECATED", "RETIRED"}:
            raise DiscoveryValidationError("unknown lifecycle status")
        if self.previous_event_id is not None:
            validate_semantic_id(self.previous_event_id, prefix="factor-status", field="previous event")
        object.__setattr__(self, "recorded_at", timestamp(self.recorded_at))
        self._finish()


@dataclass(frozen=True)
class FactorCheckpoint(_Record):
    schema_version: int
    version: str
    factor_execution_id: str
    simulation_time: str
    state_sha256: str
    factor_checkpoint_id: str = ""
    _id_field = "factor_checkpoint_id"
    _prefix = "factor-checkpoint"

    def __post_init__(self):
        validate_semantic_id(self.factor_execution_id, prefix="factor-execution", field="factor execution")
        validate_sha256(self.state_sha256, field="state_sha256")
        object.__setattr__(self, "simulation_time", timestamp(self.simulation_time))
        self._finish()
