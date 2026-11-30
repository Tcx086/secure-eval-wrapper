"""M9 orchestration contracts; F2R0 remains the mathematical authority."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.expression.contracts import finite, sid
from backtest.alpha.search.contracts import RegimeRuntimeSpec, require
from backtest.discovery.models import DatasetSnapshot
from backtest.discovery.research.candidate_redundancy import ResidualizationPolicy
from backtest.discovery.research.information_coefficient import CorrelationConfidencePolicy, FixedWindowPolicy
from backtest.discovery.research.outcomes import OutcomeSpec
from backtest.factors.contracts import integer, instrument
from backtest.replay.contracts import timestamp

LABELS = ("SYNTHETIC_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY")
FAMILIES = {"FACTOR", "PREDICTION", "RAW_ALPHA", "SIGNAL"}
CLAIMS = frozenset({"DEPENDENCE_DIAGNOSTIC", "INCREMENTAL_INFORMATION", "REDUNDANCY_DIAGNOSTIC", "DISTINCTNESS_CLASSIFICATION"})
MAX_COMPONENTS, MAX_ROWS, MAX_INPUTS = 16, 2048, 32768


def _times(values):
    result = tuple(timestamp(v) for v in values)
    require(2 <= len(result) <= MAX_ROWS and result == tuple(sorted(set(result))), "target times must be ordered, unique and bounded")
    return result


@dataclass(frozen=True, kw_only=True)
class PanelAlignmentPolicy(_Record):
    method: str
    target_times: tuple[str, ...]
    max_age_us: Mapping
    schema_version: int = 1
    version: str = "1"
    alignment_policy_id: str = ""
    _id_field = "alignment_policy_id"
    _prefix = "panel-alignment-policy"

    def __post_init__(self):
        require(self.method in {"EXACT_EVALUATION_TIME", "BACKWARD_ASOF"}, "only exact or backward causal alignment supported")
        object.__setattr__(self, "target_times", _times(self.target_times))
        for key, age in self.max_age_us.items():
            sid(key, None)
            integer(age, "per-leg maximum age")
        object.__setattr__(self, "max_age_us", _mapping(self.max_age_us, "ages"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class DiagnosticPanelSpec(_Record):
    family: str
    # Each key is an exact upstream component ID, never a display-name alias.
    components: Mapping
    snapshot: DatasetSnapshot
    alignment: PanelAlignmentPolicy
    quality_policy: str = "HEALTHY_ONLY"
    missingness_policy: str = "PAIRWISE_COMPLETE"
    normalization: str = "NONE"
    regime: RegimeRuntimeSpec | None = None
    regime_interpretation: str = "CAUSAL_ONLINE"
    schema_version: int = 1
    version: str = "1"
    panel_spec_id: str = ""
    _id_field = "panel_spec_id"
    _prefix = "diagnostic-panel"
    _references = {"snapshot": "dataset_snapshot_id", "alignment": "alignment_policy_id"}

    def __post_init__(self):
        require(self.family in FAMILIES, "alpha-return, PnL and policy-response panels are not eligible")
        object.__setattr__(self, "snapshot", _as(self.snapshot, DatasetSnapshot, "panel snapshot"))
        object.__setattr__(self, "alignment", _as(self.alignment, PanelAlignmentPolicy, "alignment"))
        require(2 <= len(self.components) <= MAX_COMPONENTS and set(self.components) == set(self.alignment.max_age_us), "component/age inventory mismatch")
        normalized = {}
        for cid, row in self.components.items():
            sid(cid, {"FACTOR": "feature", "PREDICTION": "model-artifact", "RAW_ALPHA": "raw-alpha-spec", "SIGNAL": "signal-node"}[self.family])
            require(set(row) == {"instrument", "horizon_seconds", "representation", "units", "source"}, "panel component schema")
            owner = instrument(row["instrument"])
            require(owner.symbol in self.snapshot.symbols and owner.venue in self.snapshot.venues, "component outside snapshot universe")
            require(finite(row["horizon_seconds"]) and row["horizon_seconds"] > 0, "panel horizon must be explicit")
            source = row["source"]
            required = {"FACTOR": {"implementation_id", "binding_id", "factor_graph_id"},
                "PREDICTION": {"model_spec_id", "model_runtime_id", "prediction_semantics"},
                "RAW_ALPHA": {"model_runtime_id", "economic_target", "direction_convention", "cost_semantics"},
                "SIGNAL": {"signal_graph_id"}}[self.family]
            require(set(source) == required, "source semantics inventory mismatch")
            for key, value in source.items():
                if key.endswith("_id"):
                    sid(value, {"implementation_id": "feature-implementation", "binding_id": "factor-binding"}.get(key, key[:-3].replace("_", "-")))
            if self.family == "FACTOR":
                require(row["representation"] == "FACTOR_VALUE" and isinstance(row["units"], str) and bool(row["units"]), "factor measurement units required")
            elif self.family == "PREDICTION":
                require(source["prediction_semantics"] == "EXPECTED_SIMPLE_RETURN" and row["representation"] == "EXPECTED_RETURN" and row["units"] == "DECIMAL_RETURN", "prediction target semantics mismatch")
            elif self.family == "RAW_ALPHA":
                require(source["economic_target"] == row["representation"] == "EXPECTED_RETURN" and
                    source["direction_convention"] == "POSITIVE_PRICE_APPRECIATION" and source["cost_semantics"] == "GROSS" and
                    row["units"] in {"DECIMAL_RETURN", "BPS"}, "raw-alpha economic semantics mismatch")
            else:
                from backtest.alpha.expression.contracts import UNITS
                require(row["representation"] in UNITS and row["units"] in UNITS[row["representation"]], "signal representation mismatch")
            normalized[cid] = {**row, "instrument": owner.to_record()}
        require(len({r["horizon_seconds"] for r in normalized.values()}) == 1, "cross-horizon diagnostics require a future explicit contract")
        require(len({r["representation"] for r in normalized.values()}) == 1, "incompatible representations")
        units = {r["units"] for r in normalized.values()}
        require(self.normalization in {"NONE", "RETURN_TO_DECIMAL"}, "unknown unit normalization")
        require((self.normalization == "NONE" and len(units) == 1) or
            (self.normalization == "RETURN_TO_DECIMAL" and self.family == "RAW_ALPHA" and units <= {"BPS", "DECIMAL_RETURN"}), "explicit compatible unit conversion required")
        require(self.quality_policy in {"HEALTHY_ONLY", "CONSERVATIVE_ALLOW_DEGRADED"} and self.missingness_policy in {"PAIRWISE_COMPLETE", "STRICT_COMPLETE"}, "unsupported panel eligibility policy")
        require(timestamp(self.snapshot.start_time) <= self.alignment.target_times[0] < self.alignment.target_times[-1] <= timestamp(self.snapshot.end_time), "panel times outside snapshot")
        require(self.regime_interpretation in {"CAUSAL_ONLINE", "DESCRIPTIVE_ONLY"}, "unknown regime interpretation")
        if self.regime is not None:
            object.__setattr__(self, "regime", _as(self.regime, RegimeRuntimeSpec, "regime"))
            require(self.regime.causality_class == "CAUSAL_ONLINE" or self.regime_interpretation == "DESCRIPTIVE_ONLY", "ex-post regimes cannot supply strategy-relevant diagnostics")
        object.__setattr__(self, "components", _mapping(normalized, "components"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class BaselineSetSpec(_Record):
    component_ids: tuple[str, ...]
    family: str
    schema_version: int = 1
    version: str = "1"
    baseline_set_id: str = ""
    _id_field = "baseline_set_id"
    _prefix = "baseline-set"

    def __post_init__(self):
        values = tuple(self.component_ids)
        require(self.family in FAMILIES and 2 <= len(values) <= MAX_COMPONENTS and len(values) == len(set(values)), "bounded ordered baseline collection required")
        for value in values:
            sid(value, None)
        object.__setattr__(self, "component_ids", values)
        self._finish()


@dataclass(frozen=True, kw_only=True)
class DependenceDiagnosticSpec(_Record):
    minimum_samples: int
    confidence_policy: Mapping
    block_policy: Mapping
    rolling_policy: Mapping
    tail_thresholds: Mapping  # cid -> {lower, upper}; fixed values, never learned on evaluation
    schema_version: int = 1
    version: str = "1"
    dependence_spec_id: str = ""
    _id_field = "dependence_spec_id"
    _prefix = "dependence-diagnostic"

    def __post_init__(self):
        integer(self.minimum_samples, "diagnostic minimum samples", 2)
        confidence = CorrelationConfidencePolicy(**self.confidence_policy)
        require(confidence.method.value == "BLOCK_BOOTSTRAP" and confidence.iterations <= 1000 and
            confidence.block_length is not None and 1 <= confidence.block_length <= MAX_ROWS, "V1 requires bounded registered block confidence")
        object.__setattr__(self, "confidence_policy", _mapping(confidence.to_record(), "confidence"))
        for name in ("block_policy", "rolling_policy"):
            policy = FixedWindowPolicy(**{k: v for k, v in getattr(self, name).items() if k != "kind"})
            require(policy.anchor_time is not None and policy.duration_seconds - policy.overlap_seconds >= .001, "fixed window anchor and bounded step required")
            object.__setattr__(self, name, _mapping(policy.to_record(), name))
        for row in self.tail_thresholds.values():
            require(set(row) == {"lower", "upper"} and all(finite(v) for v in row.values()) and row["lower"] < row["upper"], "fixed tail thresholds required")
        object.__setattr__(self, "tail_thresholds", _mapping(self.tail_thresholds, "tails"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class IncrementalInformationSpec(_Record):
    candidate_id: str
    reference_id: str
    residualization_policy: Mapping
    outcome_spec: OutcomeSpec
    target_feature_id: str
    target_instrument: Mapping
    information_cutoff: str
    embargo_seconds: float = 0.
    schema_version: int = 1
    version: str = "1"
    incremental_spec_id: str = ""
    _id_field = "incremental_spec_id"
    _prefix = "incremental-information"

    def __post_init__(self):
        for value in (self.candidate_id, self.reference_id):
            sid(value, None)
        require(self.candidate_id != self.reference_id, "candidate/reference must differ")
        sid(self.target_feature_id, "feature")
        split = ResidualizationPolicy(**self.residualization_policy)
        object.__setattr__(self, "residualization_policy", _mapping({**split.semantic_payload(), "policy_id": split.policy_id}, "split"))
        object.__setattr__(self, "outcome_spec", _as(self.outcome_spec, OutcomeSpec, "outcome"))
        object.__setattr__(self, "target_instrument", _mapping(instrument(self.target_instrument).to_record(), "target instrument"))
        object.__setattr__(self, "information_cutoff", timestamp(self.information_cutoff))
        require(finite(self.embargo_seconds) and self.embargo_seconds >= 0, "invalid embargo")
        require(self.outcome_spec.clock.value == "AVAILABLE_TIME", "causal outcome clock required")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class DistinctnessPolicySpec(_Record):
    baseline_set_id: str
    panel_spec_id: str
    minimum_samples: int
    minimum_effective_samples: int
    minimum_incremental_mse: float
    negligible_incremental_mse: float
    redundant_correlation: float
    redundant_residual_correlation: float
    explained_fraction: float
    maximum_tail_cooccurrence: float
    require_confidence: bool = True
    required_diagnostics: tuple[str, ...] = ("DEPENDENCE", "NESTED_OOS", "BASELINE_RECONSTRUCTION", "TAIL")
    schema_version: int = 1
    version: str = "1"
    distinctness_policy_id: str = ""
    _id_field = "distinctness_policy_id"
    _prefix = "distinctness-policy"

    def __post_init__(self):
        sid(self.baseline_set_id, "baseline-set")
        sid(self.panel_spec_id, "diagnostic-panel")
        integer(self.minimum_samples, "classification minimum", 2)
        integer(self.minimum_effective_samples, "effective minimum", 2)
        for name in ("minimum_incremental_mse", "negligible_incremental_mse"):
            require(finite(getattr(self, name)) and getattr(self, name) >= 0, "invalid incremental threshold")
        require(self.minimum_incremental_mse > self.negligible_incremental_mse, "incremental thresholds must be ordered")
        for name in ("redundant_correlation", "redundant_residual_correlation", "explained_fraction", "maximum_tail_cooccurrence"):
            require(finite(getattr(self, name)) and 0 <= getattr(self, name) <= 1, "invalid policy threshold")
        require(type(self.require_confidence) is bool, "confidence rule must be explicit")
        values = tuple(sorted(set(self.required_diagnostics)))
        require({"DEPENDENCE", "NESTED_OOS", "BASELINE_RECONSTRUCTION", "TAIL"} <= set(values) <=
            {"DEPENDENCE", "NESTED_OOS", "BASELINE_RECONSTRUCTION", "TAIL", "RESIDUAL_CORRELATION"}, "required diagnostics cannot omit incremental evidence")
        object.__setattr__(self, "required_diagnostics", values)
        self._finish()


@dataclass(frozen=True, kw_only=True)
class M9ResearchPlan(_Record):
    panel: DiagnosticPanelSpec
    baseline: BaselineSetSpec
    dependence: DependenceDiagnosticSpec
    incremental: IncrementalInformationSpec
    policy: DistinctnessPolicySpec
    diagnostic_family_id: str
    registered_dimensions: tuple[str, ...]
    m7_binding: Mapping = field(default_factory=dict)
    schema_version: int = 1
    version: str = "1"
    m9_plan_id: str = ""
    _id_field = "m9_plan_id"
    _prefix = "m9-plan"
    _references = {"panel": "panel_spec_id", "baseline": "baseline_set_id", "dependence": "dependence_spec_id", "incremental": "incremental_spec_id", "policy": "distinctness_policy_id"}

    def __post_init__(self):
        for name, cls in (("panel", DiagnosticPanelSpec), ("baseline", BaselineSetSpec), ("dependence", DependenceDiagnosticSpec),
            ("incremental", IncrementalInformationSpec), ("policy", DistinctnessPolicySpec)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        p, b, i = self.panel, self.baseline, self.incremental
        require(b.family == p.family and set(b.component_ids) < set(p.components) and
            set(p.components) == set(b.component_ids) | {i.candidate_id} and i.reference_id in b.component_ids, "candidate/baseline inventory mismatch")
        require(tuple(i.residualization_policy["baseline_spec_ids"]) == tuple(v for v in b.component_ids if v != i.reference_id), "nuisance order must follow registered baseline minus reference")
        require(self.policy.baseline_set_id == b.baseline_set_id and self.policy.panel_spec_id == p.panel_spec_id, "classification scope mismatch")
        require(set(self.dependence.tail_thresholds) == set(p.components), "tail policy must cover all components")
        require(i.outcome_spec.horizon_seconds == next(iter(p.components.values()))["horizon_seconds"], "target/panel horizon mismatch")
        require(timestamp(i.residualization_policy["train_end"]) < timestamp(i.residualization_policy["evaluation_start"]) <= p.alignment.target_times[-1] < i.information_cutoff,
            "diagnostic split/cutoff invalid")
        from backtest.factors.engine import time
        for window in (self.dependence.block_policy,self.dependence.rolling_policy):
            require((time(p.alignment.target_times[-1])-time(window["anchor_time"])).total_seconds() /
                (window["duration_seconds"]-window["overlap_seconds"]) < 4096,"registered window count capacity")
        require(i.target_instrument in [v["instrument"] for v in p.components.values()], "target instrument outside panel")
        require(isinstance(self.diagnostic_family_id, str) and bool(self.diagnostic_family_id), "diagnostic family required")
        dims = tuple(sorted(set(self.registered_dimensions)))
        require(set(dims) == {"panel_family", "components", "baseline", "horizon", "units", "alignment", "quality", "missingness", "split", "regimes", "windows", "confidence", "tails", "classification_policy"}, "complete diagnostic dimension inventory required")
        object.__setattr__(self, "registered_dimensions", dims)
        if self.m7_binding:
            require(set(self.m7_binding) == {"component_id", "scope_id", "expression_bundle_ids"}, "M7 diagnostic binding schema")
            sid(self.m7_binding["component_id"], None)
            sid(self.m7_binding["scope_id"], "evidence-scope")
            require(1 <= len(self.m7_binding["expression_bundle_ids"]) <= 16, "source expression capacity")
            for value in self.m7_binding["expression_bundle_ids"]:
                sid(value, "expression-bundle")
        object.__setattr__(self, "m7_binding", _mapping(self.m7_binding,"M7 diagnostic binding",empty=True))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class AlignedPanel(_Record):
    panel_spec_id: str
    rows: tuple[Mapping, ...]
    audit: Mapping
    schema_version: int = 1
    version: str = "1"
    aligned_panel_id: str = ""
    _id_field = "aligned_panel_id"
    _prefix = "aligned-panel"

    def __post_init__(self):
        sid(self.panel_spec_id, "diagnostic-panel")
        require(len(self.rows) <= MAX_ROWS, "aligned panel capacity")
        object.__setattr__(self, "rows", tuple(_mapping(v, "aligned row") for v in self.rows))
        object.__setattr__(self, "audit", _mapping(self.audit, "alignment audit"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class DistinctnessDecision(_Record):
    payload: Mapping
    schema_version: int = 1
    version: str = "1"
    distinctness_decision_id: str = ""
    _id_field = "distinctness_decision_id"
    _prefix = "distinctness-decision"

    def __post_init__(self):
        object.__setattr__(self, "payload", _mapping(self.payload, "distinctness decision"))
        require(self.payload.get("stage") == "ALPHA_EXPRESSION_DISTINCTNESS_EVALUATED", "distinctness cannot grant trading readiness")
        self._finish()
