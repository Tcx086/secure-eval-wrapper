"""M6 immutable research contracts. No fitting, execution or result selection here."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Mapping

from backtest.discovery.code_provenance import validate_code_version
from backtest.alpha.architecture import FactorGraphSpec, SEARCH_DIMENSIONS
from backtest.alpha.contracts import _Record, _as, _mapping, _POLICY_KEYS, _ROUTING_KEYS
from backtest.discovery.identity import canonical_sha256
from backtest.discovery.models import CodeIdentity, DatasetSnapshot, EnvironmentIdentity
from backtest.discovery.research.information_coefficient import RegimeSpec
from backtest.discovery.validation import DiscoveryValidationError, validate_semantic_id, validate_sha256
from backtest.factors.contracts import FactorBinding, FactorObservation, FactorExecutionContext, FactSourceSpec, integer, instrument, texts
from backtest.replay.contracts import Instrument, timestamp


def require(condition, message):
    if not condition:
        raise DiscoveryValidationError(message)


def ids(values, prefix, *, unique=True):
    result = tuple(values)
    require(bool(result) and (not unique or len(set(result)) == len(result)), "ordered IDs must be nonempty; duplicate records prohibited")
    for value in result:
        validate_semantic_id(value, prefix=prefix, field="input ID")
    return result


def freeze(obj, name, forbidden=frozenset()):
    object.__setattr__(obj, name, _mapping(getattr(obj, name), name, forbidden, empty=True))


@dataclass(frozen=True, kw_only=True)
class TransformSpec(_Record):
    family: str
    fitting_mode: str
    input_feature_ids: tuple[str, ...]
    parameters: Mapping
    window_kind: str
    window_size: int
    min_events: int
    max_events: int
    lag_us: tuple[int, ...]
    output_semantics: str
    quality_policy: str
    missingness_policy: str = "EXPLICIT_NULL"
    schema_version: int = 1
    version: str = "1"
    transform_spec_id: str = ""
    _id_field = "transform_spec_id"
    _prefix = "transform-spec"

    def __post_init__(self):
        object.__setattr__(self, "input_feature_ids", ids(self.input_feature_ids, "feature", unique=False))
        freeze(self, "parameters", _POLICY_KEYS | _ROUTING_KEYS)
        require(self.fitting_mode in {"FIXED", "CAUSAL_STATEFUL", "TRAIN_FITTED"}, "unknown fitting mode")
        require(self.quality_policy in {"CONSERVATIVE", "HEALTHY_ONLY"}, "unknown quality policy")
        require(self.missingness_policy == "EXPLICIT_NULL" and bool(self.output_semantics), "explicit output semantics required")
        require(self.window_kind in {"NONE", "TIME", "COUNT"}, "unsupported transform window")
        integer(self.window_size, "window size")
        integer(self.min_events, "minimum events", 1)
        integer(self.max_events, "maximum events", 1)
        require(self.min_events <= self.max_events <= 10000, "transform state limit")
        require((self.window_kind == "NONE") == (self.window_size == 0), "window size mismatch")
        require((self.fitting_mode == "CAUSAL_STATEFUL") == (self.window_kind != "NONE"), "stateful window required")
        if self.window_kind == "COUNT":
            require(self.min_events <= self.window_size <= self.max_events, "count window capacity")
        object.__setattr__(self, "lag_us", tuple(self.lag_us))
        require(len(self.lag_us) == len(self.input_feature_ids), "lag vector must cover ordered inputs")
        for value in self.lag_us:
            integer(value, "lag")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class TransformArtifact(_Record):
    spec: TransformSpec
    training_snapshot: DatasetSnapshot
    training_start: str
    training_end: str
    information_cutoff: str
    input_observation_ids: tuple[str, ...]
    fitted_parameters: Mapping
    artifact_sha256: str
    runtime_code: str
    code_identity: CodeIdentity
    environment_identity: EnvironmentIdentity
    fit_trial_id: str
    fit_execution_plan_id: str
    schema_version: int = 2
    version: str = "2"
    transform_artifact_id: str = ""
    _schema_version = 2
    _id_field = "transform_artifact_id"
    _prefix = "transform-artifact"
    _references = {"spec": "transform_spec_id", "training_snapshot": "dataset_snapshot_id"}

    def __post_init__(self):
        for name, cls in (("spec", TransformSpec), ("training_snapshot", DatasetSnapshot),
                          ("code_identity", CodeIdentity), ("environment_identity", EnvironmentIdentity)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        require(self.spec.fitting_mode == "TRAIN_FITTED", "artifact requires fitted transform")
        for name in ("training_start", "training_end", "information_cutoff"):
            object.__setattr__(self, name, timestamp(getattr(self, name)))
        require(timestamp(self.training_snapshot.start_time) <= self.training_start <= self.training_end <=
                timestamp(self.training_snapshot.end_time), "training range outside snapshot")
        require(self.training_end <= self.information_cutoff, "training information cutoff precedes training")
        object.__setattr__(self, "input_observation_ids", ids(self.input_observation_ids, "factor-observation"))
        freeze(self, "fitted_parameters")
        require(canonical_sha256(self.fitted_parameters) == self.artifact_sha256, "fitted parameter digest mismatch")
        validate_code_version(self.runtime_code)
        validate_semantic_id(self.fit_trial_id, prefix="trial", field="fit trial")
        validate_semantic_id(self.fit_execution_plan_id, prefix="execution-plan", field="fit plan")
        self._finish()

    def apply_record(self):
        """Stable executable bytes: DatasetSnapshot audit metadata cannot change a factor."""
        snapshot = replace(self.training_snapshot, created_at_utc=None,
            cataloged_at_utc=self.training_snapshot.start_time,
            data_quality_reference=(self.training_snapshot.data_quality_reference
                if self.training_snapshot.identity_contract_version == "DATASET_SNAPSHOT_QUALITY_BOUND_V2" else None))
        return {**self.to_record(), "training_snapshot": snapshot.to_record()}


@dataclass(frozen=True, kw_only=True)
class RegimeRuntimeSpec(_Record):
    """Executable attachment to the existing RegimeSpec, not a replacement identity.

    V1 implements fixed rules only; consequently no fictitious fit period is made
    for RegimeConstructionSpec. Fitted regime construction remains deferred.
    """
    regime: Mapping
    family: str
    causality_class: str
    input_feature_id: str
    scope: Instrument
    low_threshold: float
    high_threshold: float
    minimum_duration_us: int
    delay_us: int
    max_age_us: int
    quality_policy: str
    schema_version: int = 1
    version: str = "1"
    regime_runtime_id: str = ""
    _id_field = "regime_runtime_id"
    _prefix = "regime-runtime"

    def __post_init__(self):
        existing = self.regime if isinstance(self.regime, RegimeSpec) else RegimeSpec(**self.regime)
        require(existing.construction_spec_id is None, "V1 regimes require preregistered fixed rules; fitted construction unsupported")
        require(len(existing.labels) == 2, "fixed regime requires ordered low/high labels")
        object.__setattr__(self, "regime", _mapping(asdict(existing), "existing RegimeSpec"))
        object.__setattr__(self, "scope", instrument(self.scope))
        validate_semantic_id(self.input_feature_id, prefix="feature", field="regime input")
        require(self.causality_class in {"CAUSAL_ONLINE", "DESCRIPTIVE_EX_POST"}, "unknown regime causality")
        require(self.family in {"VOLATILITY", "LIQUIDITY", "TREND", "CROSS_VENUE_STRESS", "EVENT_CONTEXT"}, "unsupported regime family")
        import math
        require(all(type(v) in (float, int) and math.isfinite(v) for v in (self.low_threshold, self.high_threshold))
                and self.low_threshold <= self.high_threshold, "invalid fixed regime thresholds")
        for name in ("minimum_duration_us", "delay_us", "max_age_us"):
            integer(getattr(self, name), name)
        require(self.quality_policy in {"CONSERVATIVE", "HEALTHY_ONLY"}, "unknown regime quality policy")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RegimeObservation(_Record):
    regime_spec_id: str
    regime_runtime_id: str
    causality_class: str
    evaluation_time: str
    available_time: str
    scope: Instrument
    label: str | None
    score: float | None
    source_factor_observation_ids: tuple[str, ...]
    source_age_time: str | None
    previous_regime_observation_id: str | None
    quality: str
    missing_reason: str
    schema_version: int = 1
    version: str = "1"
    regime_observation_id: str = ""
    _id_field = "regime_observation_id"
    _prefix = "regime-observation"

    def __post_init__(self):
        validate_semantic_id(self.regime_spec_id, prefix="regime-spec", field="regime spec")
        validate_semantic_id(self.regime_runtime_id, prefix="regime-runtime", field="regime runtime")
        object.__setattr__(self, "scope", instrument(self.scope))
        for name in ("evaluation_time", "available_time"):
            object.__setattr__(self, name, timestamp(getattr(self, name)))
        require(self.available_time >= self.evaluation_time, "backdated regime")
        if self.source_age_time is not None:
            object.__setattr__(self, "source_age_time", timestamp(self.source_age_time))
            require(self.source_age_time <= self.evaluation_time, "future regime source")
        require(self.causality_class in {"CAUSAL_ONLINE", "DESCRIPTIVE_EX_POST"}, "unknown regime causality")
        require(self.quality in {"HEALTHY", "DEGRADED", "INVALID"}, "invalid regime quality")
        require((self.label is None) == (self.missing_reason != "AVAILABLE"), "regime missingness mismatch")
        object.__setattr__(self, "source_factor_observation_ids", texts(self.source_factor_observation_ids))
        for value in self.source_factor_observation_ids:
            validate_semantic_id(value, prefix="factor-observation", field="regime source")
        if self.previous_regime_observation_id is not None:
            validate_semantic_id(self.previous_regime_observation_id, prefix="regime-observation", field="previous regime")
        if self.score is not None:
            import math
            require(type(self.score) in (int, float) and math.isfinite(self.score), "invalid regime score")
        self._finish()

    def require_online(self, consumer_time):
        require(self.causality_class == "CAUSAL_ONLINE", "ex-post regime prohibited in executable research")
        require(self.available_time <= timestamp(consumer_time), "regime is not yet available")


@dataclass(frozen=True, kw_only=True)
class DataEligibilityPolicy(_Record):
    healthy_only: bool
    max_age_us: int
    schema_version: int = 1
    version: str = "1"
    data_policy_id: str = ""
    _id_field = "data_policy_id"
    _prefix = "data-eligibility-policy"

    def __post_init__(self):
        require(type(self.healthy_only) is bool, "healthy_only requires bool")
        integer(self.max_age_us, "policy maximum age")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ResearchSamplePolicy(_Record):
    minimum_history_us: int
    minimum_spacing_us: int
    split: str
    boundary: str
    horizon_seconds: float
    embargo_seconds: float
    minimum_samples: int
    schema_version: int = 1
    version: str = "1"
    sample_policy_id: str = ""
    _id_field = "sample_policy_id"
    _prefix = "research-sample-policy"

    def __post_init__(self):
        from backtest.discovery.research.splits import PurgeEmbargoContract
        import math
        for name in ("minimum_history_us", "minimum_spacing_us"):
            integer(getattr(self, name), name)
        integer(self.minimum_samples, "minimum samples", 1)
        require(self.split in {"TRAIN", "EVALUATION"}, "explicit split required")
        object.__setattr__(self, "boundary", timestamp(self.boundary))
        require(all(type(v) in (int, float) and math.isfinite(v) for v in (self.horizon_seconds, self.embargo_seconds)), "finite sample time policy required")
        PurgeEmbargoContract(self.horizon_seconds, self.embargo_seconds)
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RegimeCondition(_Record):
    regime_runtime_id: str
    accepted_labels: tuple[str, ...]
    schema_version: int = 1
    version: str = "1"
    regime_condition_id: str = ""
    _id_field = "regime_condition_id"
    _prefix = "regime-condition"

    def __post_init__(self):
        validate_semantic_id(self.regime_runtime_id, prefix="regime-runtime", field="condition regime")
        object.__setattr__(self, "accepted_labels", texts(self.accepted_labels))
        require(bool(self.accepted_labels), "empty regime condition")
        self._finish()


@dataclass(frozen=True)
class ResearchFactorObservation(FactorObservation):
    """M6 companion output. Frozen M5 observations and cache format are unchanged."""
    research_lineage: Mapping = None
    ordered_input_observation_ids: tuple = ()

    def __post_init__(self):
        freeze(self, "research_lineage")
        object.__setattr__(self, "ordered_input_observation_ids", tuple(tuple(v) for v in self.ordered_input_observation_ids))
        super().__post_init__()


@dataclass(frozen=True)
class HistoryContext(FactorExecutionContext):
    history: tuple = ()


@dataclass(frozen=True, kw_only=True)
class SearchVariant(_Record):
    graph: FactorGraphSpec
    bindings: tuple[FactorBinding, ...]
    sources: tuple[FactSourceSpec, ...]
    transforms: Mapping  # output feature ID -> TransformSpec record
    artifacts: tuple[TransformArtifact, ...]
    regimes: tuple[RegimeRuntimeSpec, ...]
    data_policy: DataEligibilityPolicy
    sample_policy: ResearchSamplePolicy
    regime_condition: RegimeCondition | None
    output_feature_id: str
    anchor: str
    end: str
    max_history: int
    max_observations: int
    schema_version: int = 1
    version: str = "1"
    search_variant_id: str = ""
    _id_field = "search_variant_id"
    _prefix = "search-variant"
    _references = {"graph": "factor_graph_id", "data_policy": "data_policy_id", "sample_policy": "sample_policy_id"}

    def __post_init__(self):
        for name, cls in (("graph", FactorGraphSpec), ("data_policy", DataEligibilityPolicy), ("sample_policy", ResearchSamplePolicy)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        for name, cls in (("bindings", FactorBinding), ("sources", FactSourceSpec), ("artifacts", TransformArtifact), ("regimes", RegimeRuntimeSpec)):
            object.__setattr__(self, name, tuple(_as(v, cls, name) for v in getattr(self, name)))
        normalized = {k: (v if isinstance(v, TransformSpec) else TransformSpec.from_record(v)).to_record() for k, v in self.transforms.items()}
        object.__setattr__(self, "transforms", _mapping(normalized, "transforms", empty=True))
        if self.regime_condition is not None:
            object.__setattr__(self, "regime_condition", _as(self.regime_condition, RegimeCondition, "condition"))
        for name in ("anchor", "end"):
            object.__setattr__(self, name, timestamp(getattr(self, name)))
        require(self.anchor < self.end, "empty replay range")
        require(self.output_feature_id in self.graph.output_feature_ids, "variant output outside graph")
        integer(self.max_history, "maximum history", 1)
        integer(self.max_observations, "maximum observations", 1)
        require(1 <= self.max_history <= 10000 and 1 <= self.max_observations <= 100000, "research state capacity")
        self._finish()

    def semantic_payload(self):
        result = super().semantic_payload()
        for name in ("bindings", "sources", "artifacts", "regimes"):
            result[name] = [getattr(v, v._id_field) for v in getattr(self, name)]
        result["transforms"] = {fid: record["transform_spec_id"] for fid, record in self.transforms.items()}
        result["regime_condition"] = self.regime_condition.regime_condition_id if self.regime_condition else None
        return result

    def choices(self):
        # Mapping insertion order is not part of canonical identity or JSON storage.
        specs = [TransformSpec.from_record(v) for _, v in sorted(self.transforms.items())]
        interactions = self.graph.interactions
        vector = {name: None for name in SEARCH_DIMENSIONS}
        vector.update(factors=self.graph.factor_graph_id,
            windows=[(s.transform_spec_id, s.window_kind, s.window_size) for s in specs if s.window_kind != "NONE"] or None,
            lags=[s.lag_us for s in specs] + [i.parameters.get("lag_us") for i in interactions] or None,
            interactions=[i.interaction_id for i in interactions] or None,
            transforms=[s.transform_spec_id for s in specs] or None,
            transform_artifacts=[a.transform_artifact_id for a in self.artifacts] or None,
            regimes=[r.regime_runtime_id for r in self.regimes] or None,
            filters=[self.data_policy.data_policy_id, self.sample_policy.sample_policy_id,
                     self.regime_condition.regime_condition_id if self.regime_condition else None],
            thresholds=[(r.low_threshold, r.high_threshold, r.minimum_duration_us) for r in self.regimes] or None,
            executable=self.search_variant_id)
        return vector
