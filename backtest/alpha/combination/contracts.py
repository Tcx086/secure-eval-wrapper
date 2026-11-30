"""Frozen forecast-combination contracts. No allocation or trading semantics."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping

from backtest.discovery.code_provenance import validate_code_version
from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.expression.contracts import RawAlphaSpec, LABELS, finite, sid
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_sha256
from backtest.discovery.models import DatasetSnapshot, CodeIdentity, EnvironmentIdentity
from backtest.discovery.research.outcomes import OutcomeSpec
from backtest.factors.contracts import integer, instrument
from backtest.replay.contracts import timestamp

MAX_CHANNELS, MAX_ROWS = 8, 512
STAGE = "ALPHA_COMBINATION_RESEARCH_READY"
CLASSES = {"DISTINCT", "PARTIALLY_REDUNDANT", "REDUNDANT", "INSUFFICIENT_EVIDENCE"}


def ordered(values, prefix, maximum=MAX_ROWS*MAX_CHANNELS, empty=False):
    values=tuple(values)
    require((empty or values) and len(values)<=maximum and len(values)==len(set(values)),"bounded unique ordered IDs required")
    for value in values: sid(value,prefix)
    return values


@dataclass(frozen=True, kw_only=True)
class AlphaChannelSpec(_Record):
    alpha_expression_id: str
    candidate_v2_id: str
    model_artifact_id: str
    model_runtime_id: str
    expression_bundle_id: str
    source_authority_id: str
    raw_alpha: RawAlphaSpec
    m9_bundle_ids: tuple[str,...] = ()
    m9_decision_ids: tuple[str,...] = ()
    schema_version: int = 1
    version: str = "1"
    alpha_channel_id: str = ""
    _id_field="alpha_channel_id"
    _prefix="alpha-channel"
    _audit=("expression_bundle_id","source_authority_id","m9_bundle_ids")
    _references={"raw_alpha":"raw_alpha_spec_id"}

    def __post_init__(self):
        for name,prefix in (("alpha_expression_id","alpha-expression"),("candidate_v2_id","candidate-v2"),
            ("model_artifact_id","model-artifact"),("model_runtime_id","model-runtime"),("expression_bundle_id","expression-bundle"),("source_authority_id","combination-source-authority")):
            sid(getattr(self,name),prefix)
        object.__setattr__(self,"raw_alpha",_as(self.raw_alpha,RawAlphaSpec,"raw alpha"))
        require(self.model_runtime_id==self.raw_alpha.model_runtime_id,"channel runtime substitution")
        object.__setattr__(self,"m9_bundle_ids",ordered(self.m9_bundle_ids,"m9-bundle",16,empty=True))
        object.__setattr__(self,"m9_decision_ids",ordered(self.m9_decision_ids,"distinctness-decision",16,empty=True))
        require(len(self.m9_bundle_ids)==len(self.m9_decision_ids),"M9 semantic/transport references differ")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class CombinationEligibilityPolicy(_Record):
    require_m9: bool = True
    allowed_distinctness: tuple[str,...] = tuple(sorted(CLASSES))
    schema_version: int = 1
    version: str = "1"
    combination_eligibility_id: str = ""
    _id_field="combination_eligibility_id"
    _prefix="combination-eligibility"

    def __post_init__(self):
        require(type(self.require_m9) is bool,"explicit M9 eligibility required")
        values=tuple(sorted(set(self.allowed_distinctness)))
        require(bool(values) and set(values)<=CLASSES,"unsupported distinctness eligibility")
        object.__setattr__(self,"allowed_distinctness",values)
        self._finish()


@dataclass(frozen=True, kw_only=True)
class CombinationInputPolicy(_Record):
    ordered_raw_alpha_spec_ids: tuple[str,...]
    max_age_us: Mapping
    quality_policy: str = "HEALTHY_ONLY"
    missingness_policy: str = "REQUIRE_ALL"
    availability_policy: str = "LATEST_PUBLISHED_AMBIGUOUS_UNAVAILABLE"
    schema_version: int = 1
    version: str = "1"
    combination_input_policy_id: str = ""
    _id_field="combination_input_policy_id"
    _prefix="combination-input-policy"

    def __post_init__(self):
        values=ordered(self.ordered_raw_alpha_spec_ids,"raw-alpha-spec",MAX_CHANNELS)
        require(len(values)>=2 and set(values)==set(self.max_age_us),"channel/age inventory mismatch")
        for age in self.max_age_us.values(): integer(age,"channel maximum age")
        object.__setattr__(self,"ordered_raw_alpha_spec_ids",values)
        object.__setattr__(self,"max_age_us",_mapping(self.max_age_us,"ages"))
        require(self.quality_policy in {"HEALTHY_ONLY","CONSERVATIVE_ALLOW_DEGRADED"} and self.missingness_policy=="REQUIRE_ALL" and
            self.availability_policy=="LATEST_PUBLISHED_AMBIGUOUS_UNAVAILABLE","unsupported combination input policy")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class AlphaCombinationSpec(_Record):
    channels: tuple[AlphaChannelSpec,...]
    input_policy: CombinationInputPolicy
    family: str
    weights: tuple[float,...] = ()
    normalization: str = "SUM_TO_ONE"
    unit_conversion: str = "RETURN_TO_DECIMAL"
    ridge_lambda: float | None = None
    random_seed: int = 0
    delay_us: int = 0
    eligibility: CombinationEligibilityPolicy = field(default_factory=CombinationEligibilityPolicy)
    schema_version: int = 1
    version: str = "1"
    combination_spec_id: str = ""
    _id_field="combination_spec_id"
    _prefix="alpha-combination"
    _references={"input_policy":"combination_input_policy_id","eligibility":"combination_eligibility_id"}

    def __post_init__(self):
        object.__setattr__(self,"channels",tuple(_as(v,AlphaChannelSpec,"channel") for v in self.channels))
        object.__setattr__(self,"input_policy",_as(self.input_policy,CombinationInputPolicy,"input policy"))
        object.__setattr__(self,"eligibility",_as(self.eligibility,CombinationEligibilityPolicy,"eligibility"))
        require(tuple(c.raw_alpha.raw_alpha_spec_id for c in self.channels)==self.input_policy.ordered_raw_alpha_spec_ids,"semantic channel order differs")
        first=self.channels[0].raw_alpha
        require(all((c.raw_alpha.instrument,c.raw_alpha.horizon_seconds,c.raw_alpha.economic_target,c.raw_alpha.direction_convention,c.raw_alpha.cost_semantics)==
            (first.instrument,first.horizon_seconds,first.economic_target,first.direction_convention,first.cost_semantics) for c in self.channels),"cross-instrument/horizon/economic combination prohibited")
        require(self.unit_conversion=="RETURN_TO_DECIMAL" and all(c.raw_alpha.units in {"BPS","DECIMAL_RETURN"} for c in self.channels),"explicit return unit conversion required")
        require(self.family in {"EQUAL_WEIGHT","FIXED_WEIGHT","TRAIN_FITTED_LINEAR"},"unsupported combination family; no risk or nested combiners")
        values=tuple(self.weights)
        if self.family=="TRAIN_FITTED_LINEAR":
            require(not values and self.normalization=="UNCONSTRAINED_FORECAST_LINEAR" and finite(self.ridge_lambda) and self.ridge_lambda>0,"fitted forecast requires one positive ridge; no implicit normalization")
        else:
            require(self.ridge_lambda is None and self.normalization=="SUM_TO_ONE","fixed normalization must be explicit")
            require(not values if self.family=="EQUAL_WEIGHT" else len(values)==len(self.channels) and all(finite(v) and v>=0 for v in values) and
                math.isclose(math.fsum(values),1.,rel_tol=0,abs_tol=1e-12),"fixed weights must already sum to one")
        integer(self.random_seed,"seed")
        integer(self.delay_us,"combination delay")
        object.__setattr__(self,"weights",values)
        self._finish()

    @property
    def instrument(self): return self.channels[0].raw_alpha.instrument

    @property
    def horizon_seconds(self): return self.channels[0].raw_alpha.horizon_seconds

    def semantic_payload(self):
        result=super().semantic_payload()
        result["channels"]=[c.alpha_channel_id for c in self.channels]
        return result


@dataclass(frozen=True, kw_only=True)
class CombinationFitPlan(_Record):
    spec: AlphaCombinationSpec
    training_snapshot: DatasetSnapshot
    source_observation_ids: tuple[str,...]
    outcome_observation_ids: tuple[str,...]
    training_times: tuple[str,...]
    outcome_spec: OutcomeSpec
    target_feature_id: str
    training_start: str
    training_end: str
    information_cutoff: str
    evaluation_start: str
    embargo_seconds: float = 0.
    schema_version: int = 1
    version: str = "1"
    combination_fit_plan_id: str = ""
    _id_field="combination_fit_plan_id"
    _prefix="combination-fit-plan"
    _references={"spec":"combination_spec_id","training_snapshot":"dataset_snapshot_id"}

    def __post_init__(self):
        for name,cls in (("spec",AlphaCombinationSpec),("training_snapshot",DatasetSnapshot),("outcome_spec",OutcomeSpec)):
            object.__setattr__(self,name,_as(getattr(self,name),cls,name))
        require(self.spec.family=="TRAIN_FITTED_LINEAR","fit plan requires fitted family")
        for name,prefix in (("source_observation_ids","raw-alpha-observation"),("outcome_observation_ids","outcome-observation")):
            object.__setattr__(self,name,ordered(getattr(self,name),prefix))
        sid(self.target_feature_id,"feature")
        for name in ("training_start","training_end","information_cutoff","evaluation_start"):
            object.__setattr__(self,name,timestamp(getattr(self,name)))
        values=tuple(timestamp(t) for t in self.training_times)
        require(2<=len(values)<=MAX_ROWS and values==tuple(sorted(set(values))) and self.training_start<=values[0]<=values[-1]<=self.training_end<=self.information_cutoff<self.evaluation_start,"fit chronological split invalid")
        object.__setattr__(self,"training_times",values)
        require(finite(self.embargo_seconds) and self.embargo_seconds>=0,"invalid embargo")
        require(self.outcome_spec.outcome_type.value=="FORWARD_SIMPLE_RETURN" and self.outcome_spec.clock.value=="AVAILABLE_TIME" and self.outcome_spec.horizon_seconds==self.spec.horizon_seconds,"combination target semantics mismatch")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class CombinationArtifact(_Record):
    fit_plan: CombinationFitPlan
    weights: tuple[float,...]
    intercept: float
    artifact_sha256: str
    runtime_code: str
    code_identity: CodeIdentity
    environment_identity: EnvironmentIdentity
    fit_trial_id: str
    fit_execution_plan_id: str
    search_space_id: str
    search_variant_id: str
    schema_version: int = 2
    version: str = "2"
    combination_artifact_id: str = ""
    _schema_version = 2
    _id_field="combination_artifact_id"
    _prefix="combination-artifact"
    _references={"fit_plan":"combination_fit_plan_id"}

    def __post_init__(self):
        from backtest.discovery.validation import validate_sha256
        for name,cls in (("fit_plan",CombinationFitPlan),("code_identity",CodeIdentity),("environment_identity",EnvironmentIdentity)):
            object.__setattr__(self,name,_as(getattr(self,name),cls,name))
        object.__setattr__(self,"weights",tuple(self.weights))
        require(len(self.weights)==len(self.fit_plan.spec.channels) and all(finite(v) for v in (*self.weights,self.intercept)),"invalid combination coefficients")
        require(canonical_sha256(self.coefficients())==self.artifact_sha256,"combination coefficient digest mismatch")
        validate_code_version(self.runtime_code)
        for name,prefix in (("fit_trial_id","trial"),("fit_execution_plan_id","execution-plan"),("search_space_id","search-space"),("search_variant_id","combination-search-variant")):
            sid(getattr(self,name),prefix)
        self._finish()

    def coefficients(self):
        return dict(format="M10_LINEAR_JSON_V1",combination_spec_id=self.fit_plan.spec.combination_spec_id,
            ordered_raw_alpha_spec_ids=self.fit_plan.spec.input_policy.ordered_raw_alpha_spec_ids,weights=self.weights,intercept=self.intercept,units="DECIMAL_RETURN")


@dataclass(frozen=True, kw_only=True)
class CombinedAlphaObservation(_Record):
    combination_spec_id: str
    combination_artifact_id: str | None
    evaluation_time: str
    available_time: str
    instrument: Mapping
    horizon_seconds: float
    value: float | None
    quality: str
    missing_reason: str
    source_raw_alpha_spec_ids: tuple[str,...]
    source_raw_alpha_observation_ids: tuple[str | None,...]
    effective_weights: tuple[float,...]
    contributions: tuple[float | None,...]
    channel_audit: tuple[Mapping,...]
    intercept: float = 0.
    economic_target: str = "EXPECTED_RETURN"
    units: str = "DECIMAL_RETURN"
    direction_convention: str = "POSITIVE_PRICE_APPRECIATION"
    cost_semantics: str = "GROSS"
    confidence: float | None = None
    schema_version: int = 1
    version: str = "1"
    combined_alpha_observation_id: str = ""
    _id_field="combined_alpha_observation_id"
    _prefix="combined-alpha-observation"

    def __post_init__(self):
        sid(self.combination_spec_id,"alpha-combination")
        if self.combination_artifact_id is not None: sid(self.combination_artifact_id,"combination-artifact")
        for name in ("evaluation_time","available_time"): object.__setattr__(self,name,timestamp(getattr(self,name)))
        object.__setattr__(self,"instrument",instrument(self.instrument))
        object.__setattr__(self,"source_raw_alpha_spec_ids",ordered(self.source_raw_alpha_spec_ids,"raw-alpha-spec",MAX_CHANNELS))
        for name in ("source_raw_alpha_observation_ids","effective_weights","contributions"):
            object.__setattr__(self,name,tuple(getattr(self,name)))
        for oid in self.source_raw_alpha_observation_ids:
            if oid is not None: sid(oid,"raw-alpha-observation")
        object.__setattr__(self,"channel_audit",tuple(_mapping(v,"channel audit") for v in self.channel_audit))
        require(len({len(v) for v in (self.source_raw_alpha_spec_ids,self.source_raw_alpha_observation_ids,self.effective_weights,self.contributions,self.channel_audit)})==1,"combined attribution inventory mismatch")
        require(self.available_time>=self.evaluation_time and finite(self.horizon_seconds) and self.horizon_seconds>0,"invalid combined publication/horizon")
        require(self.quality in {"HEALTHY","DEGRADED","INVALID"} and self.missing_reason in {"AVAILABLE","UPSTREAM_MISSING","STALE_INPUT","QUALITY_REJECTED","AMBIGUOUS","UNDEFINED"},"combined quality/missingness invalid")
        require((self.value is None)==(self.missing_reason!="AVAILABLE") and all(finite(v) for v in (*self.effective_weights,self.intercept)),"invalid combination value/weights")
        require(self.economic_target=="EXPECTED_RETURN" and self.units=="DECIMAL_RETURN" and self.direction_convention=="POSITIVE_PRICE_APPRECIATION" and self.cost_semantics=="GROSS" and self.confidence is None,"V1 gross forecast semantics only; no invented confidence")
        if self.value is not None:
            require(self.quality!="INVALID" and None not in self.source_raw_alpha_observation_ids and all(finite(v) for v in self.contributions) and finite(self.value) and
                self.value==math.fsum((*self.contributions,self.intercept)),"forecast contributions do not reconcile")
        else: require(all(v is None for v in self.contributions),"unavailable combination cannot publish contributions")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class CombinationResearchPlan(_Record):
    spec: AlphaCombinationSpec
    evaluation_snapshot: DatasetSnapshot
    source_observation_ids: tuple[str,...]
    outcome_observation_ids: tuple[str,...]
    evaluation_times: tuple[str,...]
    outcome_spec: OutcomeSpec
    target_feature_id: str
    information_cutoff: str
    fit_plan: CombinationFitPlan | None = None
    minimum_samples: int = 2
    signal_graph: object | None = None
    m7_graph_id: str | None = None
    m7_scope_id: str | None = None
    schema_version: int = 1
    version: str = "1"
    combination_research_plan_id: str = ""
    _id_field="combination_research_plan_id"
    _prefix="combination-research-plan"
    _references={"spec":"combination_spec_id","evaluation_snapshot":"dataset_snapshot_id"}

    def __post_init__(self):
        for name,cls in (("spec",AlphaCombinationSpec),("evaluation_snapshot",DatasetSnapshot),("outcome_spec",OutcomeSpec)):
            object.__setattr__(self,name,_as(getattr(self,name),cls,name))
        if self.fit_plan is not None: object.__setattr__(self,"fit_plan",_as(self.fit_plan,CombinationFitPlan,"fit plan"))
        require((self.spec.family=="TRAIN_FITTED_LINEAR")==bool(self.fit_plan),"fitted evaluation needs exact fit plan")
        require(self.fit_plan is None or self.fit_plan.spec==self.spec,"combination fit/evaluation spec mismatch")
        sid(self.target_feature_id,"feature")
        for name,prefix in (("source_observation_ids","raw-alpha-observation"),("outcome_observation_ids","outcome-observation")):
            object.__setattr__(self,name,ordered(getattr(self,name),prefix))
        values=tuple(timestamp(t) for t in self.evaluation_times)
        object.__setattr__(self,"evaluation_times",values)
        object.__setattr__(self,"information_cutoff",timestamp(self.information_cutoff))
        require(2<=len(values)<=MAX_ROWS and values==tuple(sorted(set(values))) and values[-1]<self.information_cutoff,"evaluation time/cutoff invalid")
        require(self.fit_plan is None or values[0]>=self.fit_plan.evaluation_start,"evaluation precedes registered OOS period")
        require(self.outcome_spec.outcome_type.value=="FORWARD_SIMPLE_RETURN" and self.outcome_spec.clock.value=="AVAILABLE_TIME" and
            self.outcome_spec.horizon_seconds==self.spec.horizon_seconds,"evaluation outcome semantics mismatch")
        integer(self.minimum_samples,"evaluation minimum samples",2)
        if self.signal_graph is not None:
            from .signals import CombinationSignalGraphSpec
            object.__setattr__(self,"signal_graph",_as(self.signal_graph,CombinationSignalGraphSpec,"combined signal graph"))
            require(self.signal_graph.combination==self.spec,"signal source combination mismatch")
        require((self.m7_graph_id is None)==(self.m7_scope_id is None),"incomplete M7 combination binding")
        if self.m7_graph_id is not None:
            sid(self.m7_graph_id,"component-graph")
            sid(self.m7_scope_id,"evidence-scope")
        self._finish()

    def semantic_payload(self):
        result=super().semantic_payload()
        result["fit_plan"]=self.fit_plan.combination_fit_plan_id if self.fit_plan else None
        result["signal_graph"]=self.signal_graph.combination_signal_graph_id if self.signal_graph else None
        return result


@dataclass(frozen=True, kw_only=True)
class CombinationSearchVariant(_Record):
    spec: AlphaCombinationSpec
    phase: str
    plan_id: str
    schema_version: int = 1
    version: str = "1"
    combination_search_variant_id: str = ""
    _id_field="combination_search_variant_id"
    _prefix="combination-search-variant"
    _references={"spec":"combination_spec_id"}

    def __post_init__(self):
        object.__setattr__(self,"spec",_as(self.spec,AlphaCombinationSpec,"combination spec"))
        require(self.phase in {"FIT","APPLY"},"explicit combination phase required")
        sid(self.plan_id,"combination-fit-plan" if self.phase=="FIT" else "combination-research-plan")
        self._finish()

    def choices(self):
        from backtest.alpha.architecture import SEARCH_DIMENSIONS
        choices=dict.fromkeys(SEARCH_DIMENSIONS)
        choices.update(combinations=dict(spec_id=self.spec.combination_spec_id,channel_ids=self.spec.input_policy.ordered_raw_alpha_spec_ids,
            family=self.spec.family,weights=self.spec.weights,normalization=self.spec.normalization,phase=self.phase,plan_id=self.plan_id),
            hyperparameters=dict(ridge_lambda=self.spec.ridge_lambda,random_seed=self.spec.random_seed),executable=self.combination_search_variant_id)
        return choices
