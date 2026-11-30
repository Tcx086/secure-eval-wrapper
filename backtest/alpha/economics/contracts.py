"""Frozen per-alpha economics policies. No capital, position or order contract."""
from dataclasses import dataclass
from typing import Mapping

from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.expression.contracts import finite, sid, LABELS
from backtest.alpha.search.contracts import SearchVariant, require
from backtest.alpha.search.runtime import shifted
from backtest.discovery.models import DatasetSnapshot
from backtest.factors.contracts import integer, instrument
from backtest.replay.contracts import timestamp

STAGE = "ALPHA_ECONOMICS_RESEARCH_READY"
INCOMPLETE = "ALPHA_ECONOMICS_INCOMPLETE"
MAX_ROWS = 128
COMPONENTS = ("spread", "fee", "slippage", "impact", "other")


def nonnegative(value, name):
    require(finite(value) and value >= 0, "invalid " + name)


@dataclass(frozen=True, kw_only=True)
class ExecutionCostSpec(_Record):
    fee_schedule_version: str
    fee_bps: float
    slippage_bps: float
    fidelity: str = "L1_RESEARCH"
    fee_model: str = "FIXED_BPS_TAKER"
    notional_units: str = "QUOTE_NOTIONAL"
    notional_currency: str = "USDT"
    slippage_model: str = "FIXED_ADVERSE_BPS"
    impact_model: str = "IMPACT_NOT_MODELLED"
    impact_bps_at_unit: float | None = None
    impact_unit_notional: float | None = None
    other_registered_bps: float = 0.
    completeness: str = "FULL_REQUIRED_COST_MODEL"
    required_components: tuple[str, ...] = COMPONENTS
    cost_scope: str = "ENTRY_ONLY_REFERENCE_EXIT_NO_EXIT_COST_CLAIM"
    schema_version: int = 1
    version: str = "1"
    execution_cost_spec_id: str = ""
    _id_field = "execution_cost_spec_id"
    _prefix = "execution-cost-spec"

    def __post_init__(self):
        require(self.fidelity in {"L0", "L1_RESEARCH"} and self.fee_model == "FIXED_BPS_TAKER" and
            self.slippage_model == "FIXED_ADVERSE_BPS" and bool(self.fee_schedule_version), "unsupported execution cost authority")
        for name in ("fee_bps", "slippage_bps", "other_registered_bps"): nonnegative(getattr(self, name), name)
        require(self.slippage_bps < 10000, "adverse short price must remain positive")
        require(self.notional_units in {"USD_NOTIONAL", "QUOTE_NOTIONAL"} and bool(self.notional_currency) and
            (self.notional_units != "USD_NOTIONAL" or self.notional_currency == "USD"), "cost/impact notional units required")
        require(self.impact_model in {"IMPACT_NOT_MODELLED", "FIXED_LINEAR_IMPACT_PROXY"}, "unsupported impact model")
        if self.impact_model == "IMPACT_NOT_MODELLED":
            require(self.impact_bps_at_unit is None and self.impact_unit_notional is None, "unknown impact cannot have coefficients")
        else:
            nonnegative(self.impact_bps_at_unit, "impact coefficient")
            require(finite(self.impact_unit_notional) and self.impact_unit_notional > 0, "impact notional unit required")
        object.__setattr__(self, "required_components", tuple(self.required_components))
        require(self.required_components == COMPONENTS, "V1 completeness requires every entry cost component")
        require(self.completeness in {"KNOWN_COST_FLOOR", "FULL_REQUIRED_COST_MODEL"} and
            self.cost_scope == "ENTRY_ONLY_REFERENCE_EXIT_NO_EXIT_COST_CLAIM", "unsupported completeness/cost scope")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class LatencyStressSpec(_Record):
    delays_us: tuple[int, ...]
    reference_max_age_us: int = 100000
    realized_target: str = "ORIGINAL_HORIZON_EXACT_TIME_TRADE"
    schema_version: int = 1
    version: str = "1"
    latency_stress_spec_id: str = ""
    _id_field = "latency_stress_spec_id"
    _prefix = "latency-stress-spec"

    def __post_init__(self):
        object.__setattr__(self, "delays_us", tuple(self.delays_us))
        require(1 <= len(self.delays_us) <= 16 and self.delays_us == tuple(sorted(set(self.delays_us))), "bounded ordered delay vector required")
        for n in (*self.delays_us, self.reference_max_age_us): integer(n, "delay/age")
        require(self.delays_us[-1] <= 60000000 and self.realized_target == "ORIGINAL_HORIZON_EXACT_TIME_TRADE", "unsupported delay/target semantics")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class LiquidityMetricSpec(_Record):
    instrument: Mapping
    units: str
    currency: str
    window_us: int
    max_age_us: int
    method: str = "SYNTHETIC_DECLARED_NOTIONAL_PROXY"
    schema_version: int = 1
    version: str = "1"
    liquidity_metric_spec_id: str = ""
    _id_field = "liquidity_metric_spec_id"
    _prefix = "liquidity-metric-spec"

    def __post_init__(self):
        object.__setattr__(self, "instrument", instrument(self.instrument))
        require(self.units in {"USD_NOTIONAL", "QUOTE_NOTIONAL"} and bool(self.currency) and
            (self.units != "USD_NOTIONAL" or self.currency == "USD"), "explicit notional units/currency required; no quantity conversion")
        require(self.method == "SYNTHETIC_DECLARED_NOTIONAL_PROXY", "real liquidity certification is not implemented")
        integer(self.window_us, "liquidity window", 1)
        integer(self.max_age_us, "liquidity age")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class LiquidityMetricObservation(_Record):
    spec: LiquidityMetricSpec
    window_end: str
    available_time: str
    value: float | None
    quality: str
    missing_reason: str
    schema_version: int = 1
    version: str = "1"
    liquidity_metric_observation_id: str = ""
    _id_field = "liquidity_metric_observation_id"
    _prefix = "liquidity-metric-observation"
    _references = {"spec": "liquidity_metric_spec_id"}

    def __post_init__(self):
        object.__setattr__(self, "spec", _as(self.spec, LiquidityMetricSpec, "liquidity spec"))
        for name in ("window_end", "available_time"): object.__setattr__(self, name, timestamp(getattr(self, name)))
        require(self.available_time >= self.window_end and self.quality in {"HEALTHY", "DEGRADED", "INVALID"}, "liquidity causality/quality")
        require((self.value is None) == (self.missing_reason != "AVAILABLE"), "liquidity missingness mismatch")
        if self.value is not None:
            nonnegative(self.value, "liquidity notional")
            require(self.quality != "INVALID", "invalid liquidity cannot have value")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class CapacitySpec(_Record):
    liquidity: LiquidityMetricSpec
    test_notionals: tuple[float, ...]
    participation_rate: float
    require_impact: bool = True
    schema_version: int = 1
    version: str = "1"
    capacity_spec_id: str = ""
    _id_field = "capacity_spec_id"
    _prefix = "capacity-spec"
    _references = {"liquidity": "liquidity_metric_spec_id"}

    def __post_init__(self):
        object.__setattr__(self, "liquidity", _as(self.liquidity, LiquidityMetricSpec, "liquidity spec"))
        object.__setattr__(self, "test_notionals", tuple(self.test_notionals))
        require(1 <= len(self.test_notionals) <= 16 and self.test_notionals == tuple(sorted(set(self.test_notionals))) and
            all(finite(v) and v > 0 for v in self.test_notionals), "bounded positive registered research notionals required")
        require(finite(self.participation_rate) and 0 < self.participation_rate <= 1 and self.require_impact is True, "V1 capacity requires impact evidence")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ExecutionFeasibilitySpec(_Record):
    minimum_gross_bps: float
    minimum_net_bps: float
    maximum_spread_bps: float
    maximum_delay_us: int
    alpha_max_age_us: int
    book_max_age_us: int
    capacity_buffer: float = 1.
    quality_policy: str = "HEALTHY_ONLY"
    schema_version: int = 1
    version: str = "1"
    execution_feasibility_spec_id: str = ""
    _id_field = "execution_feasibility_spec_id"
    _prefix = "execution-feasibility-spec"

    def __post_init__(self):
        for name in ("minimum_gross_bps", "minimum_net_bps", "maximum_spread_bps"): nonnegative(getattr(self, name), name)
        for name in ("maximum_delay_us", "alpha_max_age_us", "book_max_age_us"): integer(getattr(self, name), name)
        require(finite(self.capacity_buffer) and self.capacity_buffer >= 1 and self.quality_policy in {"HEALTHY_ONLY", "CONSERVATIVE"}, "invalid feasibility policy")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class AlphaRiskPolicySpec(_Record):
    maximum_forecast_bps: float = 1000.
    maximum_latency_deterioration_bps: float = 100.
    maximum_cost_fraction: float = 1.
    maximum_contribution_share: float = 1.
    maximum_tail_cooccurrence: float = 1.
    maximum_stress_dependence: float | None = None
    minimum_regime_breadth: int = 1
    maximum_missing_fraction: float = 0.
    require_capacity: bool = True
    schema_version: int = 1
    version: str = "1"
    alpha_risk_policy_spec_id: str = ""
    _id_field = "alpha_risk_policy_spec_id"
    _prefix = "alpha-risk-policy-spec"

    def __post_init__(self):
        for name in ("maximum_forecast_bps", "maximum_latency_deterioration_bps", "maximum_cost_fraction"): nonnegative(getattr(self, name), name)
        for name in ("maximum_contribution_share", "maximum_tail_cooccurrence", "maximum_missing_fraction", "maximum_stress_dependence"):
            value = getattr(self, name)
            require(value is None and name == "maximum_stress_dependence" or finite(value) and 0 <= value <= 1, "invalid risk threshold")
        integer(self.minimum_regime_breadth, "regime breadth", 1)
        require(self.minimum_regime_breadth <= 2 and type(self.require_capacity) is bool, "unsupported risk policy")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class AlphaEconomicsSpec(_Record):
    source_kind: str
    source_spec_id: str
    instrument: Mapping
    horizon_seconds: float
    cost: ExecutionCostSpec
    latency: LatencyStressSpec
    capacity: CapacitySpec
    feasibility: ExecutionFeasibilitySpec
    risk: AlphaRiskPolicySpec
    regime_context: SearchVariant
    schema_version: int = 1
    version: str = "1"
    alpha_economics_spec_id: str = ""
    _id_field = "alpha_economics_spec_id"
    _prefix = "alpha-economics-spec"

    def __post_init__(self):
        require(self.source_kind in {"RAW_ALPHA", "COMBINED_ALPHA"}, "gross alpha source required")
        sid(self.source_spec_id, "raw-alpha-spec" if self.source_kind == "RAW_ALPHA" else "alpha-combination")
        object.__setattr__(self, "instrument", instrument(self.instrument))
        for name, cls in (("cost", ExecutionCostSpec), ("latency", LatencyStressSpec), ("capacity", CapacitySpec),
            ("feasibility", ExecutionFeasibilitySpec), ("risk", AlphaRiskPolicySpec), ("regime_context", SearchVariant)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        require(finite(self.horizon_seconds) and self.horizon_seconds > 0 and self.latency.delays_us[-1] < self.horizon_seconds * 1e6, "delay must precede original horizon end")
        require(self.capacity.liquidity.instrument == self.instrument, "capacity instrument mismatch")
        require(self.cost.notional_units == self.capacity.liquidity.units and self.cost.notional_currency == self.capacity.liquidity.currency,
            "impact/cost/capacity notional units disagree; no implicit conversion")
        v = self.regime_context
        require(len(v.regimes) == 1 and len(v.bindings) <= 8 and v.max_observations <= 10000 and v.max_history <= 2048 and
            v.regimes[0].scope == self.instrument and v.regimes[0].causality_class == "CAUSAL_ONLINE" and
            tuple(v.regimes[0].regime["labels"]) == ("NORMAL", "STRESS") and v.regime_condition is None,
            "one bounded causal NORMAL/STRESS context; all labels retained")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class EconomicsResearchPlan(_Record):
    spec: AlphaEconomicsSpec
    evaluation_snapshot: DatasetSnapshot
    upstream_authority_id: str
    combination_bundle_id: str
    market_authority_id: str
    source_observation_ids: tuple[str, ...]
    evaluation_times: tuple[str, ...]
    delay_us: int
    test_notional: float
    information_cutoff: str
    target_feature_id: str
    m7_graph_id: str
    m7_scope_id: str
    schema_version: int = 1
    version: str = "1"
    economics_research_plan_id: str = ""
    _id_field = "economics_research_plan_id"
    _prefix = "economics-research-plan"
    _references = {"spec": "alpha_economics_spec_id", "evaluation_snapshot": "dataset_snapshot_id"}

    def __post_init__(self):
        for name, cls in (("spec", AlphaEconomicsSpec), ("evaluation_snapshot", DatasetSnapshot)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        for name, prefix in (("upstream_authority_id", "economics-input-authority"), ("market_authority_id", "economics-input-authority"),
            ("combination_bundle_id", "combination-bundle"), ("target_feature_id", "feature"), ("m7_graph_id", "component-graph"), ("m7_scope_id", "evidence-scope")):
            sid(getattr(self, name), prefix)
        object.__setattr__(self, "source_observation_ids", tuple(self.source_observation_ids))
        object.__setattr__(self, "evaluation_times", tuple(timestamp(t) for t in self.evaluation_times))
        object.__setattr__(self, "information_cutoff", timestamp(self.information_cutoff))
        require(1 <= len(self.evaluation_times) <= MAX_ROWS and self.evaluation_times == tuple(sorted(set(self.evaluation_times))) and
            len(set(self.source_observation_ids)) == len(self.evaluation_times), "bounded exact ordered economics input inventory")
        for oid in self.source_observation_ids: sid(oid, "raw-alpha-observation" if self.spec.source_kind == "RAW_ALPHA" else "combined-alpha-observation")
        integer(self.delay_us, "registered delay")
        require(self.delay_us in self.spec.latency.delays_us and self.test_notional in self.spec.capacity.test_notionals, "unregistered delay/size")
        require(self.spec.regime_context.anchor <= self.evaluation_times[0] and
            shifted(self.evaluation_times[-1], int(self.spec.horizon_seconds * 1e6)) <= self.information_cutoff <= self.spec.regime_context.end,
            "target immature at information cutoff or context scope mismatch")
        self._finish()

    def choices(self):
        from backtest.alpha.architecture import SEARCH_DIMENSIONS
        result = dict.fromkeys(SEARCH_DIMENSIONS)
        result.update(costs=self.spec.cost.to_record(), latencies=dict(spec=self.spec.latency.to_record(), delay_us=self.delay_us),
            capacity=dict(spec=self.spec.capacity.to_record(), test_notional=self.test_notional), risk=self.spec.risk.to_record(),
            execution_feasibility=self.spec.feasibility.to_record(), regimes=self.spec.regime_context.search_variant_id,
            economics=self.spec.alpha_economics_spec_id, executable=self.economics_research_plan_id)
        return result


@dataclass(frozen=True, kw_only=True)
class _Evidence(_Record):
    payload: Mapping
    schema_version: int = 1
    version: str = "1"
    observation_id: str = ""
    _id_field = "observation_id"

    def __post_init__(self):
        object.__setattr__(self, "payload", _mapping(self.payload, "economics evidence"))
        require("available_time" in self.payload and timestamp(self.payload["available_time"]) == self.payload["available_time"], "evidence availability required")
        self._finish()


class CostObservation(_Evidence): _prefix = "cost-observation"
class CapacityEvidence(_Evidence): _prefix = "capacity-evidence"
class AlphaEconomicsObservation(_Evidence): _prefix = "alpha-economics-observation"
class LatencyStressEvidence(_Evidence): _prefix = "latency-stress-evidence"
class ExecutionFeasibilityDecision(_Evidence): _prefix = "execution-feasibility-decision"
class AlphaRiskAssessment(_Evidence): _prefix = "alpha-risk-assessment"
