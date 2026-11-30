"""Frozen synthetic portfolio policies; no live account or routing authority."""
from dataclasses import dataclass
from typing import Mapping

from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.expression.contracts import LABELS, finite, sid
from backtest.alpha.search.contracts import require
from backtest.discovery.models import DatasetSnapshot
from backtest.factors.contracts import integer, instrument
from backtest.replay.contracts import timestamp

STAGE = "PORTFOLIO_RESEARCH_READY"
INCOMPLETE = "PORTFOLIO_RESEARCH_INCOMPLETE"
ORDER = ("NETTING", "CHANNEL_BUDGET", "INSTRUMENT", "VENUE", "CLUSTER", "CAPACITY_TARGET", "GROSS", "NET", "CAPACITY_CHANGE", "TURNOVER", "POSTCHECK")


def positive(value, name, zero=False):
    require(finite(value) and (value >= 0 if zero else value > 0), "invalid " + name)


def frozen(obj, name, cls): object.__setattr__(obj, name, _as(getattr(obj, name), cls, name))


@dataclass(frozen=True, kw_only=True)
class PortfolioAlphaChannel(_Record):
    source_spec_id: str
    economics_spec_id: str
    m11_bundle_id: str
    risk_bundle_id: str
    risk_assessment_id: str
    authority_id: str
    combination_spec_id: str
    candidate_v2_ids: tuple[str, ...]
    alpha_expression_ids: tuple[str, ...]
    m9_decision_ids: tuple[str, ...]
    instrument: Mapping
    economic_asset: str
    horizon_seconds: float
    units: str = "BPS"
    notional_units: str = "QUOTE_NOTIONAL"
    currency: str = "USDT"
    schema_version: int = 1
    version: str = "1"
    portfolio_channel_id: str = ""
    _id_field = "portfolio_channel_id"
    _prefix = "portfolio-channel"
    # Transport seals remain exact in the research plan, not in prefix semantics.
    _audit = ("m11_bundle_id", "risk_bundle_id", "authority_id")

    def __post_init__(self):
        for key, prefix in (("source_spec_id", None), ("economics_spec_id", "alpha-economics-spec"), ("m11_bundle_id", "m11-bundle"),
            ("risk_bundle_id", "m11-bundle"), ("risk_assessment_id", "alpha-risk-assessment"), ("authority_id", "portfolio-input-authority"), ("combination_spec_id", "alpha-combination")):
            sid(getattr(self, key), prefix)
        for key, prefix in (("candidate_v2_ids", "candidate-v2"), ("alpha_expression_ids", "alpha-expression"), ("m9_decision_ids", "distinctness-decision")):
            values = tuple(sorted(set(getattr(self, key))))
            require(1 <= len(values) <= 16, "bounded exact channel lineage required")
            for value in values: sid(value, prefix)
            object.__setattr__(self, key, values)
        object.__setattr__(self, "instrument", instrument(self.instrument))
        positive(self.horizon_seconds, "horizon")
        require(bool(self.economic_asset) and self.units == "BPS" and self.notional_units == "QUOTE_NOTIONAL" and bool(self.currency), "explicit economic/notional semantics required")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class PortfolioEligibilityPolicy(_Record):
    max_age_us: int
    risk_max_age_us: int
    minimum_net_edge_bps: float = 0.
    allowed_feasibility: tuple[str, ...] = ("PASS",)
    allowed_risk: tuple[str, ...] = ("PASS",)
    required_stage: str = "ALPHA_ECONOMICS_RESEARCH_READY"
    require_complete_costs: bool = True
    require_capacity: bool = True
    quality_policy: str = "HEALTHY_ONLY"
    schema_version: int = 1
    version: str = "1"
    portfolio_eligibility_id: str = ""
    _id_field = "portfolio_eligibility_id"
    _prefix = "portfolio-eligibility"

    def __post_init__(self):
        for key in ("max_age_us", "risk_max_age_us"): integer(getattr(self, key), key)
        positive(self.minimum_net_edge_bps, "minimum edge", True)
        for key, allowed in (("allowed_feasibility", {"PASS", "FAIL", "UNRESOLVED"}), ("allowed_risk", {"PASS", "FAIL", "CONDITIONAL", "INSUFFICIENT_EVIDENCE"})):
            values = tuple(sorted(set(getattr(self, key))))
            require(bool(values) and set(values) <= allowed, "unsupported eligibility status")
            object.__setattr__(self, key, values)
        require(self.required_stage in {"ALPHA_ECONOMICS_RESEARCH_READY", "ANY_RESEARCH"} and self.quality_policy in {"HEALTHY_ONLY", "CONSERVATIVE"} and
            type(self.require_complete_costs) is bool and self.require_capacity is True, "V1 requires shared capacity and explicit eligibility")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ExposureMappingSpec(_Record):
    channel: PortfolioAlphaChannel
    eligibility: PortfolioEligibilityPolicy
    family: str
    scale: float
    maximum_notional: float
    minimum_notional: float = 0.
    deadband_bps: float = 0.
    economic_source: str = "FULL_NET_EDGE"
    schema_version: int = 1
    version: str = "1"
    exposure_mapping_id: str = ""
    _id_field = "exposure_mapping_id"
    _prefix = "exposure-mapping"
    _references = {"channel": "portfolio_channel_id", "eligibility": "portfolio_eligibility_id"}

    def __post_init__(self):
        frozen(self, "channel", PortfolioAlphaChannel); frozen(self, "eligibility", PortfolioEligibilityPolicy)
        require(self.family in {"SIGN_ONLY_FIXED_NOTIONAL", "CLIPPED_LINEAR_EDGE_TO_NOTIONAL"} and
            self.economic_source in {"FULL_NET_EDGE", "NET_BEFORE_UNKNOWN_COSTS", "GROSS_EDGE"}, "unsupported exposure mapping")
        for key in ("scale", "maximum_notional"): positive(getattr(self, key), key)
        for key in ("minimum_notional", "deadband_bps"): positive(getattr(self, key), key, True)
        require(self.minimum_notional <= self.maximum_notional and (self.economic_source == "FULL_NET_EDGE" or not self.eligibility.require_complete_costs), "mapping economics/completeness mismatch")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class PortfolioUniverseSpec(_Record):
    channels: tuple[PortfolioAlphaChannel, ...]
    schema_version: int = 1
    version: str = "1"
    portfolio_universe_id: str = ""
    _id_field = "portfolio_universe_id"
    _prefix = "portfolio-universe"

    def __post_init__(self):
        values = tuple(sorted((_as(c, PortfolioAlphaChannel, "channel") for c in self.channels), key=lambda c:c.portfolio_channel_id))
        require(1 <= len(values) <= 16 and len({c.portfolio_channel_id for c in values}) == len(values) and len({c.instrument for c in values}) <= 8, "bounded unique portfolio universe required")
        require(len({(c.notional_units, c.currency) for c in values}) == 1, "no implicit FX conversion")
        for owner in {c.instrument for c in values}: require(len({c.economic_asset for c in values if c.instrument == owner}) == 1, "ambiguous economic asset grouping")
        object.__setattr__(self, "channels", values)
        self._finish()

    def semantic_payload(self):
        return {**super().semantic_payload(), "channels":[c.portfolio_channel_id for c in self.channels]}


@dataclass(frozen=True, kw_only=True)
class PortfolioConstraintSpec(_Record):
    max_gross: float
    max_net: float
    max_instrument: float
    max_venue: float
    max_channel: float
    max_active_instruments: int = 8
    schema_version: int = 1
    version: str = "1"
    portfolio_constraint_id: str = ""
    _id_field = "portfolio_constraint_id"
    _prefix = "portfolio-constraints"

    def __post_init__(self):
        for key in ("max_gross", "max_net", "max_instrument", "max_venue", "max_channel"): positive(getattr(self, key), key)
        integer(self.max_active_instruments, "active instruments", 1)
        require(self.max_active_instruments <= 8, "instrument bound")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class PortfolioRiskBudgetSpec(_Record):
    channel_budgets: Mapping
    clusters: Mapping
    method: str = "FIXED_CHANNEL_BUDGET"
    schema_version: int = 1
    version: str = "1"
    portfolio_risk_budget_id: str = ""
    _id_field = "portfolio_risk_budget_id"
    _prefix = "portfolio-risk-budget"

    def __post_init__(self):
        require(self.method == "FIXED_CHANNEL_BUDGET" and len(self.channel_budgets) <= 16 and len(self.clusters) <= 8, "bounded fixed budgets required")
        for cid, value in self.channel_budgets.items(): sid(cid, "portfolio-channel"); positive(value, "channel budget")
        for key, cluster in self.clusters.items():
            require(bool(key) and set(cluster) == {"channels", "cap", "m9_decision_ids"} and 2 <= len(cluster["channels"]) <= 16 and
                len(set(cluster["channels"])) == len(cluster["channels"]) and set(cluster["channels"]) <= set(self.channel_budgets), "invalid fixed cluster")
            positive(cluster["cap"], "cluster cap")
            require(bool(cluster["m9_decision_ids"]), "cluster requires authenticated M9 context")
            for value in cluster["m9_decision_ids"]: sid(value, "distinctness-decision")
        for name in ("channel_budgets", "clusters"): object.__setattr__(self, name, _mapping(getattr(self, name), name, empty=name=="clusters"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RebalancePolicySpec(_Record):
    times: tuple[str, ...]
    minimum_interval_us: int
    maximum_turnover: float
    minimum_change: float = 0.
    delay_us: int = 50000
    market_max_age_us: int = 100000
    method: str = "FIXED_TIMER"
    schema_version: int = 1
    version: str = "1"
    rebalance_policy_id: str = ""
    _id_field = "rebalance_policy_id"
    _prefix = "rebalance-policy"

    def __post_init__(self):
        from backtest.factors.engine import time
        values = tuple(timestamp(t) for t in self.times)
        require(self.method == "FIXED_TIMER" and 1 <= len(values) <= 128 and values == tuple(sorted(set(values))), "bounded causal timer schedule required")
        for key in ("minimum_interval_us", "delay_us", "market_max_age_us"): integer(getattr(self, key), key)
        require(self.delay_us <= 60000000 and all((time(b)-time(a)).total_seconds()*1e6 >= max(self.minimum_interval_us, self.delay_us+1) for a,b in zip(values, values[1:])), "overlapping rebalances/interval")
        positive(self.maximum_turnover, "turnover"); positive(self.minimum_change, "minimum change", True)
        object.__setattr__(self, "times", values)
        self._finish()


@dataclass(frozen=True, kw_only=True)
class PortfolioConstructionSpec(_Record):
    universe: PortfolioUniverseSpec
    mappings: tuple[ExposureMappingSpec, ...]
    budgets: PortfolioRiskBudgetSpec
    constraints: PortfolioConstraintSpec
    rebalance: RebalancePolicySpec
    research_capital: float
    end_time: str
    fee_bps: float = .05
    slippage_bps: float = .05
    netting: str = "SUM_DESIRED_EXPOSURE"
    constraint_order: tuple[str, ...] = ORDER
    capacity_policy: str = "MIN_AUTHENTICATED_INSTRUMENT_CAP_TARGET_AND_CHANGE"
    execution_fidelity: str = "L1_RESEARCH"
    marking: str = "CAUSAL_TRADE_MARK_PRESERVE_OPEN_POSITIONS"
    capital_semantics: str = "RESEARCH_CAPITAL"
    schema_version: int = 1
    version: str = "1"
    portfolio_construction_id: str = ""
    _id_field = "portfolio_construction_id"
    _prefix = "portfolio-construction"
    _references = {"universe":"portfolio_universe_id", "budgets":"portfolio_risk_budget_id", "constraints":"portfolio_constraint_id", "rebalance":"rebalance_policy_id"}

    def __post_init__(self):
        from backtest.alpha.search.runtime import shifted
        for key, cls in (("universe", PortfolioUniverseSpec), ("budgets", PortfolioRiskBudgetSpec), ("constraints", PortfolioConstraintSpec), ("rebalance", RebalancePolicySpec)): frozen(self, key, cls)
        values = tuple(sorted((_as(v, ExposureMappingSpec, "mapping") for v in self.mappings), key=lambda v:v.channel.portfolio_channel_id))
        ids = {c.portfolio_channel_id for c in self.universe.channels}
        require(tuple(v.channel for v in values) == self.universe.channels and set(self.budgets.channel_budgets) == ids, "exact mapping/budget universe required")
        for cluster in self.budgets.clusters.values():
            require(set(cluster["m9_decision_ids"]) <= {did for c in self.universe.channels if c.portfolio_channel_id in cluster["channels"] for did in c.m9_decision_ids}, "cluster M9 dependency mismatch")
        object.__setattr__(self, "mappings", values)
        object.__setattr__(self, "constraint_order", tuple(self.constraint_order))
        object.__setattr__(self, "end_time", timestamp(self.end_time))
        positive(self.research_capital, "research capital")
        for key in ("fee_bps", "slippage_bps"): positive(getattr(self, key), key, True)
        require(self.slippage_bps < 10000 and self.end_time >= shifted(self.rebalance.times[-1], self.rebalance.delay_us), "execution/end boundary")
        require(self.netting in {"SUM_DESIRED_EXPOSURE", "ABSTAIN_ON_CONFLICT"} and self.constraint_order == ORDER and
            self.capacity_policy == "MIN_AUTHENTICATED_INSTRUMENT_CAP_TARGET_AND_CHANGE" and self.execution_fidelity == "L1_RESEARCH" and
            self.marking == "CAUSAL_TRADE_MARK_PRESERVE_OPEN_POSITIONS" and self.capital_semantics == "RESEARCH_CAPITAL", "unsupported portfolio policy")
        self._finish()

    def semantic_payload(self): return {**super().semantic_payload(), "mappings":[m.exposure_mapping_id for m in self.mappings]}


@dataclass(frozen=True, kw_only=True)
class PortfolioResearchPlan(_Record):
    spec: PortfolioConstructionSpec
    evaluation_snapshot: DatasetSnapshot
    market_authority_id: str
    target_feature_id: str
    m7_graph_id: str
    m7_scope_id: str
    schema_version: int = 1
    version: str = "1"
    portfolio_research_plan_id: str = ""
    _id_field = "portfolio_research_plan_id"
    _prefix = "portfolio-research-plan"
    _references = {"spec":"portfolio_construction_id", "evaluation_snapshot":"dataset_snapshot_id"}

    def __post_init__(self):
        frozen(self, "spec", PortfolioConstructionSpec); frozen(self, "evaluation_snapshot", DatasetSnapshot)
        for key, prefix in (("market_authority_id", "portfolio-input-authority"), ("target_feature_id", "feature"), ("m7_graph_id", "component-graph"), ("m7_scope_id", "evidence-scope")): sid(getattr(self, key), prefix)
        self._finish()

    def semantic_payload(self):
        return {**super().semantic_payload(), "exact_channels":[c.to_record() for c in self.spec.universe.channels]}

    def choices(self):
        from backtest.alpha.architecture import SEARCH_DIMENSIONS
        return dict(dict.fromkeys(SEARCH_DIMENSIONS), portfolio=self.spec.to_record(), executable=self.portfolio_research_plan_id)


@dataclass(frozen=True, kw_only=True)
class _Observation(_Record):
    payload: Mapping
    schema_version: int = 1
    version: str = "1"
    observation_id: str = ""
    _id_field = "observation_id"

    def __post_init__(self):
        object.__setattr__(self, "payload", _mapping(self.payload, "portfolio observation"))
        require(timestamp(self.payload["available_time"]) == self.payload["available_time"], "portfolio availability required")
        self._finish()


class DesiredExposureObservation(_Observation): _prefix = "desired-exposure"
class PortfolioIntent(_Observation): _prefix = "portfolio-intent"
class PortfolioStateObservation(_Observation): _prefix = "portfolio-state"
class PortfolioRiskAssessment(_Observation): _prefix = "portfolio-risk-assessment"
