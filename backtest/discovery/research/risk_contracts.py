"""Additive, synthetic-only multi-asset research contracts; no execution authority."""
from dataclasses import dataclass
from typing import Mapping

from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.search.contracts import require
from backtest.discovery.validation import require_text
from backtest.factors.contracts import instrument, integer
from backtest.replay.contracts import timestamp
from .diagnostics_common import optional_number


ASSET_CLASSES = frozenset("CRYPTO EQUITY FIXED_INCOME COMMODITY FX VOLATILITY DERIVATIVES".split())
STRATEGY_FAMILIES = frozenset("MOMENTUM MEAN_REVERSION RELATIVE_VALUE MARKET_MAKING LIQUIDITY_PROVISION LIQUIDITY_TAKING CARRY FUNDING_BASIS VOLATILITY EVENT_DRIVEN STATISTICAL_ARBITRAGE DIRECTIONAL OTHER UNKNOWN".split())
FACTOR_GROUPS = frozenset("CRYPTO_MARKET EQUITY_MARKET INTEREST_RATE CREDIT USD COMMODITY VOLATILITY LIQUIDITY FUNDING BASIS DURATION INFLATION REGIME".split())
HEDGE_INTENTS = frozenset("MARKET_BETA_REDUCTION FACTOR_EXPOSURE_REDUCTION VOLATILITY_REDUCTION TAIL_LOSS_REDUCTION DURATION_HEDGE CURRENCY_HEDGE LIQUIDITY_RISK_DIVERSIFICATION UNKNOWN".split())


def number(value, name, *, positive=False):
    require(optional_number(value, field=name) is not None and (not positive or value > 0), "invalid " + name)


def texts(values, name):
    require(not isinstance(values, str) and bool(values), "nonempty " + name)
    result = tuple(sorted(set(values)))
    for value in result:
        require_text(value, field=name)
    return result


@dataclass(frozen=True, kw_only=True)
class RiskAsset(_Record):
    asset_class: str
    economic_underlying: str
    instrument_identity: str
    venue: str
    quote_currency: str
    settlement_currency: str
    contract_type: str
    return_convention: str
    notional_convention: str
    valuation_authority: str
    calendar: str
    multiplier: float = 1.
    exact_instrument: Mapping | None = None
    schema_version: int = 1
    version: str = "1"
    asset_id: str = ""
    _id_field = "asset_id"
    _prefix = "risk-asset"

    def __post_init__(self):
        require(self.asset_class in ASSET_CLASSES, "unsupported asset class")
        for name in ("economic_underlying", "instrument_identity", "venue", "quote_currency", "settlement_currency", "contract_type", "return_convention", "notional_convention", "valuation_authority", "calendar"):
            require_text(getattr(self, name), field=name)
        number(self.multiplier, "multiplier", positive=True)
        if self.exact_instrument is not None:
            exact = instrument(self.exact_instrument)
            require(exact.instrument_id == self.instrument_identity and exact.venue == self.venue, "exact Instrument substitution")
            object.__setattr__(self, "exact_instrument", _mapping(exact.to_record(), "exact instrument"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RiskObservation(_Record):
    evaluation_time: str
    available_at: str
    value: float | None
    quality: str = "HEALTHY"
    missingness: str = "AVAILABLE"
    schema_version: int = 1
    version: str = "1"
    observation_id: str = ""
    _id_field = "observation_id"
    _prefix = "risk-observation"

    def __post_init__(self):
        for name in ("evaluation_time", "available_at"):
            object.__setattr__(self, name, timestamp(getattr(self, name)))
        require(self.available_at >= self.evaluation_time, "observation available before measurement")
        optional_number(self.value, field="observation")
        require(self.quality in {"HEALTHY", "DEGRADED", "INVALID"}, "unknown quality")
        require_text(self.missingness, field="missingness")
        require((self.value is not None) == (self.missingness == "AVAILABLE"), "missing values require explicit reason")
        self._finish()


def observations(obj):
    require(len(obj.observations) <= 4096, "observation capacity")
    rows = tuple(sorted((_as(r, RiskObservation, "observation") for r in obj.observations), key=lambda r:(r.evaluation_time, r.available_at, r.observation_id)))
    require(len({r.observation_id for r in rows}) == len(rows), "duplicate observation")
    object.__setattr__(obj, "observations", rows)


@dataclass(frozen=True, kw_only=True)
class StrategyReturns(_Record):
    strategy_id: str
    candidate_id: str
    trial_id: str
    simulation_authority: str
    assets: tuple[RiskAsset, ...]
    families: tuple[str, ...]
    declared_risk: tuple[str, ...]
    currency: str
    capital_base: float
    frequency_seconds: int
    calendar: str
    period_start: str
    period_end: str
    observations: tuple[RiskObservation, ...]
    gross_net: str = "GROSS"
    cost_completeness: str = "INCOMPLETE"
    fidelity: str = "SYNTHETIC_ONLY"
    return_convention: str = "PERIOD_PNL_OVER_FIXED_CAPITAL"
    exposure_basis: str = "CAPITAL_RETURN"
    schema_version: int = 1
    version: str = "1"
    series_id: str = ""
    _id_field = "series_id"
    _prefix = "strategy-returns"

    def __post_init__(self):
        for name in ("strategy_id", "candidate_id", "trial_id", "simulation_authority", "currency", "calendar"):
            require_text(getattr(self, name), field=name)
        require(self.fidelity == "SYNTHETIC_ONLY", "UNSUPPORTED: no certified real strategy-return producer")
        require(self.return_convention == "PERIOD_PNL_OVER_FIXED_CAPITAL", "predictions and compounded returns are not fixed-capital PnL returns")
        require(self.exposure_basis in {"CAPITAL_RETURN", "UNIT_NOTIONAL_RETURN"}, "explicit return/exposure basis required")
        require(self.gross_net in {"GROSS", "NET_KNOWN_COSTS"} and self.cost_completeness == "INCOMPLETE", "no full round-trip net claim")
        assets = tuple(_as(a, RiskAsset, "asset") for a in self.assets)
        require(1 <= len(assets) <= 8 and len({a.asset_id for a in assets}) == len(assets), "asset universe bound/duplicates")
        object.__setattr__(self, "assets", assets)
        for name in ("families", "declared_risk"):
            object.__setattr__(self, name, texts(getattr(self, name), name))
        require(set(self.families) <= STRATEGY_FAMILIES, "unknown strategy family")
        number(self.capital_base, "capital base", positive=True)
        integer(self.frequency_seconds, "frequency", 1)
        for name in ("period_start", "period_end"):
            object.__setattr__(self, name, timestamp(getattr(self, name)))
        require(self.period_start < self.period_end, "invalid return period")
        observations(self)
        require(all(self.period_start < r.evaluation_time <= self.period_end for r in self.observations), "return outside evaluation period")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RiskFactor(_Record):
    factor_id: str
    group: str
    source_authority: str
    economic_definition: str
    unit: str
    convention: str
    frequency_seconds: int
    calendar: str
    observations: tuple[RiskObservation, ...]
    normalization: str = "AS_REGISTERED"
    schema_version: int = 1
    version: str = "1"
    registry_id: str = ""
    _id_field = "registry_id"
    _prefix = "risk-factor"

    def __post_init__(self):
        require(self.group in FACTOR_GROUPS, "unknown factor category")
        require(self.convention in {"RETURN", "LEVEL", "CHANGE"} and self.normalization == "AS_REGISTERED", "factor convention/normalization")
        for name in ("factor_id", "source_authority", "economic_definition", "unit", "calendar"):
            require_text(getattr(self, name), field=name)
        integer(self.frequency_seconds, "frequency", 1)
        observations(self)
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RiskScenario(_Record):
    name: str
    shocks: Mapping  # factor ID -> {value, unit, convention}
    horizon_seconds: int
    scope: tuple[str, ...]
    assumptions: tuple[str, ...]
    source: str
    schema_version: int = 1
    version: str = "1"
    scenario_id: str = ""
    _id_field = "scenario_id"
    _prefix = "risk-scenario"

    def __post_init__(self):
        require_text(self.name, field="scenario name")
        require_text(self.source, field="scenario provenance")
        integer(self.horizon_seconds, "horizon", 1)
        for name in ("scope", "assumptions"):
            object.__setattr__(self, name, texts(getattr(self, name), name))
        require(1 <= len(self.shocks) <= 12, "scenario bound")
        for shock in self.shocks.values():
            require(set(shock) == {"value", "unit", "convention"}, "explicit shock units required")
            number(shock["value"], "shock")
        object.__setattr__(self, "shocks", _mapping(self.shocks, "shocks"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class HedgeCandidate(_Record):
    name: str
    portfolio_id: str
    strategy_id: str
    intent: str
    target_factor: str
    direction: int
    research_notional: float
    currency: str
    valuation_authority: str
    horizon_seconds: int
    rebalancing: str
    costs: Mapping  # reporting-currency amounts over holding horizon; null means unknown
    capacity_assumption: str
    residual_risks: tuple[str, ...]
    schema_version: int = 1
    version: str = "1"
    hedge_id: str = ""
    _id_field = "hedge_id"
    _prefix = "research-hedge"

    def __post_init__(self):
        for name in ("name", "portfolio_id", "strategy_id", "target_factor", "currency", "valuation_authority", "rebalancing", "capacity_assumption"):
            require_text(getattr(self, name), field=name)
        require(self.intent in HEDGE_INTENTS and type(self.direction) is int and self.direction in {-1, 1}, "hedge intent/direction")
        number(self.research_notional, "hedge notional", positive=True)
        integer(self.horizon_seconds, "holding horizon", 1)
        require(set(self.costs) == {"fees", "slippage", "impact", "funding_carry", "exit", "borrow_roll"}, "explicit cost components required")
        for value in self.costs.values():
            optional_number(value, field="hedge costs")
            require(value is None or value >= 0, "cost must be nonnegative")
        object.__setattr__(self, "costs", _mapping(self.costs, "costs"))
        object.__setattr__(self, "residual_risks", texts(self.residual_risks, "residual risks"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RiskPlan(_Record):
    portfolio_id: str
    strategy_ids: tuple[str, ...]
    factor_ids: tuple[str, ...]
    weights: Mapping
    reporting_currency: str
    research_capital: float
    target_times: tuple[str, ...]
    fit_end: str
    as_of: str
    frequency_seconds: int
    calendar: str
    tail_thresholds: Mapping
    scenarios: tuple[RiskScenario, ...] = ()
    hedges: tuple[HedgeCandidate, ...] = ()
    factor_alignment: str = "EXACT_EVALUATION_TIME"
    max_factor_age_seconds: int = 0
    minimum_samples: int = 12
    minimum_tail_events: int = 5
    rolling_rows: int = 32
    condition_limit: float = 1e8
    covariance_estimator: str = "SAMPLE_COMMON_TRAIN"
    concentration_threshold: float = .6
    material_beta: float = .1
    effective_sample_max_lag: int = 8
    regime_authority: str | None = None
    regime_mode: str = "CAUSAL_ONLINE"
    regime_definition: str = "UNREGISTERED"
    m9_context_ids: tuple[str, ...] = ()
    schema_version: int = 1
    version: str = "1"
    plan_id: str = ""
    _id_field = "plan_id"
    _prefix = "multi-asset-risk-plan"

    def __post_init__(self):
        for name, limit in (("strategy_ids", 16), ("factor_ids", 12)):
            values = tuple(getattr(self, name))
            require(1 <= len(values) <= limit and len(set(values)) == len(values), "risk universe bound/duplicates")
            for value in values: require_text(value, field=name)
            object.__setattr__(self, name, values)
        require(not set(self.strategy_ids) & set(self.factor_ids), "factor and strategy IDs must differ")
        for name in ("portfolio_id", "reporting_currency", "calendar", "regime_definition"):
            require_text(getattr(self, name), field=name)
        require(set(self.weights) <= set(self.strategy_ids) and bool(self.weights), "explicit portfolio allocation required")
        for value in self.weights.values(): number(value, "allocation")
        require(set(self.tail_thresholds) == set(self.strategy_ids), "tail thresholds must cover universe")
        for value in self.tail_thresholds.values():
            number(value, "tail threshold")
            require(value < 0, "loss threshold must be negative")
        for name in ("weights", "tail_thresholds"):
            object.__setattr__(self, name, _mapping(getattr(self, name), name))
        number(self.research_capital, "research capital", positive=True)
        times = tuple(timestamp(t) for t in self.target_times)
        require(2 <= len(times) <= 4096 and tuple(sorted(set(times))) == times, "target time bound/order")
        object.__setattr__(self, "target_times", times)
        for name in ("fit_end", "as_of"):
            object.__setattr__(self, name, timestamp(getattr(self, name)))
        require(times[0] <= self.fit_end < times[-1] <= self.as_of, "registered train/evaluation split required")
        integer(self.frequency_seconds, "frequency", 1)
        integer(self.max_factor_age_seconds, "factor age")
        integer(self.minimum_samples, "minimum samples", 3)
        integer(self.minimum_tail_events, "minimum tail events", 1)
        integer(self.rolling_rows, "rolling rows", 3)
        integer(self.effective_sample_max_lag, "effective sample lag")
        require(self.effective_sample_max_lag <= 64, "effective sample lag bound")
        require(self.rolling_rows <= 4096 and self.minimum_samples <= 4096, "sample policy bound")
        number(self.condition_limit, "condition limit", positive=True)
        number(self.concentration_threshold, "concentration threshold", positive=True)
        number(self.material_beta, "material beta", positive=True)
        require(self.concentration_threshold <= 1, "concentration fraction")
        require(self.covariance_estimator == "SAMPLE_COMMON_TRAIN", "unsupported covariance estimator")
        require(self.factor_alignment in {"EXACT_EVALUATION_TIME", "BACKWARD_ASOF"}, "causal alignment only")
        require(self.regime_mode in {"CAUSAL_ONLINE", "DESCRIPTIVE_ONLY"}, "invalid regime mode")
        if self.regime_authority:
            require(self.regime_definition != "UNREGISTERED", "regime definition required")
        for name, cls in (("scenarios", RiskScenario), ("hedges", HedgeCandidate)):
            values = tuple(_as(v, cls, name) for v in getattr(self, name))
            require(len(values) <= 16 and len({getattr(v, v._id_field) for v in values}) == len(values), "scenario/hedge capacity/duplicates")
            object.__setattr__(self, name, values)
        for h in self.hedges:
            require(h.portfolio_id == self.portfolio_id and h.strategy_id in self.strategy_ids and h.target_factor in self.factor_ids, "hedge binding mismatch")
        object.__setattr__(self, "m9_context_ids", tuple(self.m9_context_ids))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class MultiAssetRiskEvidence(_Record):
    payload: Mapping
    schema_version: int = 1
    version: str = "1"
    evidence_id: str = ""
    _id_field = "evidence_id"
    _prefix = "multi-asset-risk-evidence"

    def __post_init__(self):
        object.__setattr__(self, "payload", _mapping(self.payload, "risk evidence"))
        self._finish()
