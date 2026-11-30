"""Bounded prospective research contracts. No account or deployment authority."""
from dataclasses import dataclass
from typing import Mapping

from backtest.discovery.code_provenance import validate_code_version
from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.expression.contracts import LABELS, finite, sid
from backtest.alpha.portfolio_research.contracts import positive
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import shifted
from backtest.discovery.models import CodeIdentity, EnvironmentIdentity
from backtest.discovery.validation import validate_sha256
from backtest.factors.contracts import integer, instrument
from backtest.replay.contracts import timestamp

METRICS = ("factor_mean", "factor_missingness", "prediction_mean", "raw_alpha_mean", "signal_activation", "stress_fraction", "known_cost_mean", "capacity_availability", "portfolio_gross")


@dataclass(frozen=True, kw_only=True)
class ShadowSourceSpec(_Record):
    family: str
    provenance: str
    instruments: tuple
    first_available_time: str
    cadence_us: int
    publication_identity: str
    scenario: str = "HEALTHY"
    schema: str = "M3_SIMULATION_EVENT_V1"
    quality_authority: str = "EXPLICIT_SYNTHETIC_QUALITY_V1"
    clock_authority: str = "SYNTHETIC_AVAILABLE_TIME_V1"
    schema_version: int = 1
    version: str = "1"
    shadow_source_id: str = ""
    _id_field = "shadow_source_id"
    _prefix = "shadow-source"

    def __post_init__(self):
        owners = tuple(sorted((instrument(v) for v in self.instruments), key=lambda v:v.identity))
        require(1 <= len(owners) <= 8 and len(set(owners)) == len(owners), "bounded unique source universe")
        object.__setattr__(self, "instruments", owners)
        object.__setattr__(self, "first_available_time", timestamp(self.first_available_time))
        integer(self.cadence_us, "source cadence", 1)
        require(self.cadence_us >= 100000 and self.cadence_us%1000==0 and self.first_available_time.endswith("000Z") and bool(self.publication_identity), "bounded millisecond source cadence/identity")
        require(self.family in {"SYNTHETIC_GENERATOR_V1", "REPLAY_FILES"} and self.provenance in {"PROSPECTIVE_CAPTURE", "HISTORICAL_REPLAY", "PSEUDO_SHADOW_REPLAY"}, "unsupported source authority")
        require(self.family == "SYNTHETIC_GENERATOR_V1" or self.provenance != "PROSPECTIVE_CAPTURE", "no trusted real capture adapter installed; historical masquerade prohibited")
        require(self.scenario in {"HEALTHY", "GAP_DEGRADED_STRESS", "DECLINING"} and self.schema == "M3_SIMULATION_EVENT_V1" and
            self.quality_authority == "EXPLICIT_SYNTHETIC_QUALITY_V1" and self.clock_authority == "SYNTHETIC_AVAILABLE_TIME_V1", "unsupported source semantics")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ShadowDriftPolicySpec(_Record):
    baseline: Mapping
    thresholds: Mapping
    minimum_samples: int = 2
    schema_version: int = 1
    version: str = "1"
    shadow_drift_policy_id: str = ""
    _id_field = "shadow_drift_policy_id"
    _prefix = "shadow-drift-policy"

    def __post_init__(self):
        require(set(self.baseline) == set(self.thresholds) == set(METRICS), "complete frozen drift inventory")
        for key in METRICS:
            b, t = self.baseline[key], self.thresholds[key]
            require(set(b) == {"value", "count"} and (b["value"] is None or finite(b["value"])), "drift baseline schema")
            integer(b["count"], "baseline count")
            require(set(t) == {"warning", "fail"}, "drift threshold schema")
            positive(t["warning"], "warning threshold", True); positive(t["fail"], "failure threshold", True)
            require(t["warning"] <= t["fail"], "drift threshold order")
        integer(self.minimum_samples, "drift minimum", 1)
        for key in ("baseline", "thresholds"): object.__setattr__(self, key, _mapping(getattr(self, key), key))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ShadowEvaluationPolicySpec(_Record):
    minimum_duration_us: int
    minimum_mature_predictions: int
    maximum_missing_fraction: float
    maximum_technical_failure_fraction: float
    minimum_directional_accuracy: float
    maximum_mean_squared_error_bps: float
    calendar_segment_us: int
    minimum_calendar_segments: int
    required_regimes: tuple[str, ...] = ()
    minimum_mature_intents: int = 0
    allowed_drift: tuple[str, ...] = ("PASS", "WARNING", "INSUFFICIENT_EVIDENCE")
    maximum_drawdown: float = 1.
    maximum_loss_fraction: float = 1.
    economics_requirement: str = "ALLOW_INCOMPLETE"
    required_provenance: str = "PROSPECTIVE_CAPTURE"
    benchmark: str = "ZERO_RETURN"
    schema_version: int = 1
    version: str = "1"
    shadow_evaluation_policy_id: str = ""
    _id_field = "shadow_evaluation_policy_id"
    _prefix = "shadow-evaluation-policy"

    def __post_init__(self):
        for key in ("minimum_duration_us", "minimum_mature_predictions", "calendar_segment_us", "minimum_calendar_segments"): integer(getattr(self,key), key, 1)
        integer(self.minimum_mature_intents, "minimum intents")
        for key in ("maximum_missing_fraction", "maximum_technical_failure_fraction", "minimum_directional_accuracy", "maximum_drawdown", "maximum_loss_fraction"):
            require(finite(getattr(self,key)) and 0 <= getattr(self,key) <= 1, "invalid shadow policy fraction")
        positive(self.maximum_mean_squared_error_bps, "squared error threshold", True)
        object.__setattr__(self, "required_regimes", tuple(sorted(set(self.required_regimes))))
        object.__setattr__(self, "allowed_drift", tuple(sorted(set(self.allowed_drift))))
        require(set(self.required_regimes) <= {"NORMAL", "STRESS"} and bool(self.allowed_drift) and set(self.allowed_drift) <= {"PASS", "WARNING", "FAIL", "INSUFFICIENT_EVIDENCE"}, "invalid regime/drift policy")
        require(self.economics_requirement in {"ALLOW_INCOMPLETE", "REQUIRE_COMPLETE_ROUND_TRIP"} and self.required_provenance == "PROSPECTIVE_CAPTURE" and self.benchmark == "ZERO_RETURN", "unsupported evaluation policy")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ShadowFreezeSpec(_Record):
    upstream: Mapping
    source: ShadowSourceSpec
    evaluation: ShadowEvaluationPolicySpec
    drift: ShadowDriftPolicySpec
    code_identity: CodeIdentity
    environment_identity: EnvironmentIdentity
    runtime_code: str
    freeze_information_cutoff: str
    shadow_start_time: str
    schema_version: int = 2
    version: str = "2"
    shadow_freeze_id: str = ""
    _schema_version = 2
    _id_field = "shadow_freeze_id"
    _prefix = "shadow-freeze"

    def __post_init__(self):
        for key, cls in (("source",ShadowSourceSpec),("evaluation",ShadowEvaluationPolicySpec),("drift",ShadowDriftPolicySpec),("code_identity",CodeIdentity),("environment_identity",EnvironmentIdentity)):
            object.__setattr__(self,key,_as(getattr(self,key),cls,key))
        for key in ("freeze_information_cutoff", "shadow_start_time"): object.__setattr__(self,key,timestamp(getattr(self,key)))
        require(self.shadow_start_time > self.freeze_information_cutoff and self.source.first_available_time == self.shadow_start_time, "freeze must precede every eligible future fact")
        require(set(self.upstream) == {"seal", "bundle", "locations", "m12_bundle_id", "portfolio_plan", "binding", "baseline", "admission"}, "complete V2 frozen upstream authority required")
        object.__setattr__(self,"upstream",_mapping(self.upstream,"upstream"))
        binding = self.upstream["binding"]
        channel = binding.get("primary_economics_channel_id")
        require(channel in binding["economics"] and any(c["portfolio_channel_id"] == channel and
            binding["primary_expression_id"] in c["alpha_expression_ids"]
            for c in self.upstream["portfolio_plan"]["spec"]["universe"]["channels"]),
            "frozen diagnostic economics channel must contain the primary expression")
        validate_code_version(self.runtime_code)
        require(self.runtime_code != "UNKNOWN", "formal Shadow requires known code provenance")
        expected_code = ("GIT_DIRTY:" + self.code_identity.backtest_git_head + ":" + self.code_identity.dirty_state_sha256
            if self.code_identity.dirty_state else "GIT_CLEAN:" + self.code_identity.backtest_git_head)
        require(self.runtime_code == expected_code, "Shadow trial/runtime code provenance differs")
        require(self.drift.baseline == self.upstream["baseline"], "drift baseline differs from pre-shadow evidence")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ShadowSessionSpec(_Record):
    freeze: ShadowFreezeSpec
    mode: str
    planned_end: str
    evaluation_times: tuple[str, ...]
    primary_expression_id: str
    name: str
    parent_session_id: str | None = None
    prior_inspection_ids: tuple[str, ...] = ()
    schema_version: int = 2
    version: str = "2"
    shadow_session_id: str = ""
    _schema_version = 2
    _id_field = "shadow_session_id"
    _prefix = "shadow-session"

    def __post_init__(self):
        object.__setattr__(self,"freeze",_as(self.freeze,ShadowFreezeSpec,"freeze"))
        object.__setattr__(self,"planned_end",timestamp(self.planned_end))
        values = tuple(timestamp(t) for t in self.evaluation_times)
        require(1 <= len(values) <= 64 and values == tuple(sorted(set(values))) and self.freeze.shadow_start_time <= values[0] <= values[-1] < self.planned_end, "bounded frozen shadow schedule")
        require(self.mode in {"ALPHA_EXPRESSION_SHADOW", "PORTFOLIO_SHADOW"} and bool(self.name), "explicit shadow mode/name")
        require(self.planned_end <= shifted(self.freeze.shadow_start_time,128*self.freeze.source.cadence_us), "shadow interval capacity")
        sid(self.primary_expression_id,"alpha-expression")
        require(self.primary_expression_id == self.freeze.upstream["binding"]["primary_expression_id"], "diagnostic component differs from frozen baseline")
        if self.parent_session_id: sid(self.parent_session_id,"shadow-session")
        object.__setattr__(self,"evaluation_times",values)
        object.__setattr__(self,"prior_inspection_ids",tuple(sorted(set(self.prior_inspection_ids))))
        for value in self.prior_inspection_ids: sid(value,"inspection")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class _Document(_Record):
    payload: Mapping
    schema_version: int = 1
    version: str = "1"
    record_id: str = ""
    _id_field = "record_id"

    def __post_init__(self):
        object.__setattr__(self,"payload",_mapping(self.payload,"shadow record"))
        self._finish()


class ShadowBatch(_Document): _prefix = "shadow-batch"
class ShadowCheckpoint(_Document): _prefix = "shadow-checkpoint"
class ShadowDriftAssessment(_Document): _prefix = "shadow-drift-assessment"
class ShadowVerdict(_Document): _prefix = "shadow-verdict"
