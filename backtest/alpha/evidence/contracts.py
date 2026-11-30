"""M7 records: research eligibility is separate from trading validation."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from backtest.discovery.code_provenance import validate_code_version
from backtest.alpha.architecture import EvidenceRequirement
from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.search.contracts import require
from backtest.discovery.models import DatasetSnapshot, EvaluationUniverse, CodeIdentity
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import validate_semantic_id, validate_sha256, utc_text
from backtest.replay.contracts import timestamp

LABELS = ("SYNTHETIC_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY")
CEILING = ("NOT RAW-ALPHA VALIDATED", "NOT STRATEGY VALIDATED", "NOT EXECUTION VIABLE", "NOT LIVE READY")
CONTAMINATION = {"DESIGN_CONTAMINATED", "PREVIOUSLY_SEEN", "EXTERNAL_VALIDATION", "FUTURE_FORWARD"}
RULES = {
    "PRIMITIVE": ("INFORMATION", "CAUSALITY", "STABILITY", "SAMPLE_ADEQUACY"),
    "INTERACTION": ("INTERACTION_INFORMATION", "INCREMENTAL_INFORMATION", "STABILITY"),
    "TRANSFORM": ("CODE_INTEGRITY", "CAUSALITY"),
    "FITTED_TRANSFORM": ("FIT_PROVENANCE", "TRAIN_EVALUATION_SEPARATION", "ARTIFACT_INTEGRITY"),
    "REGIME": ("CODE_INTEGRITY", "CAUSALITY"),
    "MODEL": ("MODEL_OOS", "PREDICTIVE_STABILITY", "SAMPLE_ADEQUACY", "ARTIFACT_INTEGRITY"),
    "SEARCH": ("SEARCH_COMPLETENESS", "TRIAL_ACCOUNTING", "CONTAMINATION_DISCLOSURE", "MULTIPLICITY_ACCOUNTING"),
}
EVIDENCE_TYPES = frozenset(t for values in RULES.values() for t in values) | {"CALIBRATION", "EXECUTION", "RISK", "STRATEGY_VALIDATION", "SHADOW"}
# Additive adapter vocabulary; mandatory M7 roles and promotion stages stay frozen.
EVIDENCE_TYPES |= {"DEPENDENCE_DIAGNOSTIC", "REDUNDANCY_DIAGNOSTIC", "DISTINCTNESS_CLASSIFICATION"}
EVIDENCE_TYPES |= {"COMBINATION_FIT", "COMBINATION_OOS", "COMBINATION_PROVENANCE"}
EVIDENCE_TYPES |= {"ALPHA_ECONOMICS", "COST_COMPLETENESS", "LATENCY_STRESS", "CAPACITY_EVIDENCE", "EXECUTION_FEASIBILITY", "ALPHA_RISK"}
EVIDENCE_TYPES |= {"PORTFOLIO_CONSTRUCTION", "PORTFOLIO_CONSTRAINTS", "PORTFOLIO_RISK_DIAGNOSTICS", "PORTFOLIO_ACCOUNTING", "PORTFOLIO_STABILITY", "PORTFOLIO_CAPACITY", "PORTFOLIO_RESEARCH_PERFORMANCE"}
EVIDENCE_TYPES |= {"PROSPECTIVE_SHADOW", "SHADOW_MATURITY", "SHADOW_STABILITY", "SHADOW_DRIFT", "SHADOW_PORTFOLIO_PERFORMANCE", "SHADOW_TECHNICAL_INTEGRITY"}


@dataclass(frozen=True, kw_only=True)
class EvidenceScope(_Record):
    snapshot: DatasetSnapshot
    universe: EvaluationUniverse
    split: Mapping
    outcome: Mapping
    quality_policy_id: str
    sample_policy_id: str
    regime_ids: tuple[str, ...]
    execution_profile: str
    contamination_class: str
    schema_version: int = 1
    version: str = "1"
    scope_id: str = ""
    _id_field = "scope_id"
    _prefix = "evidence-scope"
    _references = {"snapshot": "dataset_snapshot_id"}

    def __post_init__(self):
        for name, cls in (("snapshot", DatasetSnapshot), ("universe", EvaluationUniverse)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        for name in ("split", "outcome"):
            object.__setattr__(self, name, _mapping(getattr(self, name), name))
        s, u = self.snapshot, self.universe
        require(set(u.symbols) <= set(s.symbols) and set(u.venues) <= set(s.venues) and
            timestamp(s.start_time) <= timestamp(u.start_time) < timestamp(u.end_time) <= timestamp(s.end_time), "scope outside snapshot")
        for name in ("quality_policy_id", "sample_policy_id"):
            validate_semantic_id(getattr(self, name), field=name)
        object.__setattr__(self, "regime_ids", tuple(sorted(set(self.regime_ids))))
        for rid in self.regime_ids:
            validate_semantic_id(rid, prefix="regime-runtime", field="regime ID")
        require(self.contamination_class in CONTAMINATION, "unknown contamination class")
        require(self.execution_profile == "SYNTHETIC_RESEARCH_ONLY", "M7 has no execution profile evidence")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class PromotionPolicySpec(_Record):
    role_requirements: Mapping = field(default_factory=lambda: RULES)
    acceptable_assessments: tuple[str, ...] = ("SUPPORTED",)
    allowed_contamination: tuple[str, ...] = ("EXTERNAL_VALIDATION",)
    unexecuted_variants: str = "DISCLOSE"
    require_calibration: bool = False
    target_stage: str = "MODEL_RESEARCH_ELIGIBLE"
    conflict_order: tuple[str, ...] = ("INVALID", "UNSUPPORTED", "CONDITIONAL", "UNRESOLVED", "SUPPORTED")
    search_completeness: str = "ALL_RETAINED_JOURNALS_AND_EXTERNAL_BUNDLES"
    multiplicity: str = "COMPLETE_PROVENANCE_NO_FABRICATED_P_VALUES"
    schema_version: int = 1
    version: str = "1"
    promotion_policy_id: str = ""
    _id_field = "promotion_policy_id"
    _prefix = "promotion-policy"

    def __post_init__(self):
        require(set(self.role_requirements) == set(RULES), "policy must cover all M7 evidence roles")
        rules = {k: tuple(sorted(set(v))) for k, v in self.role_requirements.items()}
        require(all(set(RULES[k]) <= set(v) <= EVIDENCE_TYPES for k, v in rules.items()), "policy cannot omit mandatory role requirements")
        object.__setattr__(self, "role_requirements", _mapping(rules, "role requirements"))
        for name in ("acceptable_assessments", "allowed_contamination"):
            object.__setattr__(self, name, tuple(sorted(set(getattr(self, name)))))
        require(bool(self.acceptable_assessments) and set(self.acceptable_assessments) <= {"SUPPORTED", "CONDITIONAL"}, "invalid acceptable assessment")
        require(bool(self.allowed_contamination) and set(self.allowed_contamination) <= CONTAMINATION, "invalid contamination policy")
        require(self.unexecuted_variants in {"DISCLOSE", "BLOCK"} and type(self.require_calibration) is bool, "invalid completeness policy")
        object.__setattr__(self, "conflict_order", tuple(self.conflict_order))
        require(self.conflict_order == ("INVALID", "UNSUPPORTED", "CONDITIONAL", "UNRESOLVED", "SUPPORTED"), "M7 has no adjudication override")
        require(self.target_stage == "MODEL_RESEARCH_ELIGIBLE" and
            self.search_completeness == "ALL_RETAINED_JOURNALS_AND_EXTERNAL_BUNDLES" and
            self.multiplicity == "COMPLETE_PROVENANCE_NO_FABRICATED_P_VALUES", "unsupported promotion policy")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class RequirementClosure(_Record):
    component_graph_id: str
    promotion_policy_id: str
    requirements: tuple[EvidenceRequirement, ...]
    schema_version: int = 1
    version: str = "1"
    requirement_closure_id: str = ""
    _id_field = "requirement_closure_id"
    _prefix = "requirement-closure"

    def __post_init__(self):
        for name, prefix in (("component_graph_id", "component-graph"), ("promotion_policy_id", "promotion-policy")):
            validate_semantic_id(getattr(self, name), prefix=prefix, field=name)
        values = tuple(sorted((_as(v, EvidenceRequirement, "requirement") for v in self.requirements), key=lambda v: v.requirement_id))
        require(0 < len(values) <= 2048 and len({v.requirement_id for v in values}) == len(values), "requirement capacity/duplicates")
        object.__setattr__(self, "requirements", values)
        self._finish()


@dataclass(frozen=True, kw_only=True)
class SelectionPolicySpec(_Record):
    method: str
    component_graph_ids: tuple[str, ...]
    schema_version: int = 1
    version: str = "1"
    selection_policy_id: str = ""
    _id_field = "selection_policy_id"
    _prefix = "selection-policy"

    def __post_init__(self):
        require(self.method in {"PREDECLARED_VARIANT_ID", "ALL_VARIANTS_TO_EVIDENCE", "MANUAL_POST_RESULT_SELECTION"}, "unsupported selection policy; no optimizer")
        values = tuple(sorted(set(self.component_graph_ids)))
        require(0 < len(values) <= 32, "selection capacity")
        for value in values:
            validate_semantic_id(value, prefix="component-graph", field="selection composition")
        object.__setattr__(self, "component_graph_ids", values)
        self._finish()


@dataclass(frozen=True, kw_only=True)
class SelectionRecord(_Record):
    policy: SelectionPolicySpec
    component_graph_id: str
    search_space_id: str
    search_variant_id: str
    selected_at: str
    visible_inspection_ids: tuple[str, ...]
    visible_result_ids: tuple[str, ...]
    journal_prefixes: Mapping
    rationale_class: str
    schema_version: int = 1
    version: str = "1"
    selection_record_id: str = ""
    _id_field = "selection_record_id"
    _prefix = "selection-record"
    _references = {"policy": "selection_policy_id"}

    def __post_init__(self):
        object.__setattr__(self, "policy", _as(self.policy, SelectionPolicySpec, "selection policy"))
        for name, prefix in (("component_graph_id", "component-graph"), ("search_space_id", "search-space"), ("search_variant_id", "search-variant")):
            validate_semantic_id(getattr(self, name), prefix=prefix, field=name)
        require(self.component_graph_id in self.policy.component_graph_ids, "composition outside selection policy")
        object.__setattr__(self, "selected_at", utc_text(self.selected_at, field="selection time"))
        for name, prefix in (("visible_inspection_ids", "inspection"), ("visible_result_ids", "study-result")):
            values = tuple(sorted(set(getattr(self, name))))
            for value in values:
                validate_semantic_id(value, prefix=prefix, field=name)
            object.__setattr__(self, name, values)
        require(self.rationale_class == ("POST_RESULT" if self.policy.method == "MANUAL_POST_RESULT_SELECTION" else "PREDECLARED"), "selection rationale mismatch")
        object.__setattr__(self, "journal_prefixes", _mapping(self.journal_prefixes, "selection anchors"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class _Document(_Record):
    payload: Mapping
    schema_version: int = 1
    version: str = "1"

    def __post_init__(self):
        object.__setattr__(self, "payload", _mapping(self.payload, "resolved evidence"))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class ResolvedEvidence(_Document):
    resolved_evidence_id: str = ""
    _id_field = "resolved_evidence_id"
    _prefix = "resolved-evidence"


@dataclass(frozen=True, kw_only=True)
class ResolvedEvidenceGraph(_Document):
    resolved_graph_id: str = ""
    _id_field = "resolved_graph_id"
    _prefix = "resolved-evidence-graph"


@dataclass(frozen=True, kw_only=True)
class PromotionDecision(_Document):
    promotion_decision_id: str = ""
    _id_field = "promotion_decision_id"
    _prefix = "promotion-decision"

    def __post_init__(self):
        require(set(self.payload) == {"promotion_policy_id", "component_graph_id", "requirement_closure_id", "resolved_graph_id", "selection_record_id",
            "search_lineage_id", "stage", "blocking_requirements", "conditional_requirements", "labels", "ceiling", "deferred"}, "promotion decision schema")
        require(self.payload["stage"] in {"EVIDENCE_INCOMPLETE", "MODEL_RESEARCH_ELIGIBLE"} and
            tuple(self.payload["labels"]) == LABELS and tuple(self.payload["ceiling"]) == CEILING, "promotion exceeds M7 ceiling")
        require((self.payload["stage"] == "EVIDENCE_INCOMPLETE") == bool(self.payload["blocking_requirements"]), "promotion stage disagrees with blockers")
        super().__post_init__()


@dataclass(frozen=True, kw_only=True)
class CandidateRecordV2(_Document):
    schema_version: int = 2
    version: str = "2"
    candidate_v2_id: str = ""
    _schema_version = 2
    _id_field = "candidate_v2_id"
    _prefix = "candidate-v2"

    def __post_init__(self):
        require(set(self.payload) == {"references", "code_identities", "contamination_class", "labels", "ceiling"}, "invalid Candidate V2 fields")
        require(tuple(self.payload["labels"]) == LABELS and tuple(self.payload["ceiling"]) == CEILING, "research ceiling required")
        refs = self.payload["references"]
        require(set(refs) == {"hypothesis", "factor_graph", "feature_set", "model_artifact", "strategy", "campaign", "search_space", "search_variant", "selection_record", "component_graph", "requirement_closure", "evidence_graph", "resolved_evidence_graph", "promotion_policy", "promotion_decision", "evaluation_dataset", "scope", "universe"}, "candidate references incomplete")
        for name, value in refs.items():
            if name == "strategy" and value is None:
                continue
            prefix = {"strategy": "strategy-spec", "evaluation_dataset": "dataset-snapshot", "scope": "evidence-scope", "universe": "evaluation-universe"}.get(name, name.replace("_", "-"))
            validate_semantic_id(value, prefix=prefix, field=name)
        require(self.payload["contamination_class"] in CONTAMINATION, "invalid candidate contamination")
        code = self.payload["code_identities"]
        require(set(code) == {"model", "factor_runtime_code", "resolver_runtime_code"}, "candidate code identities incomplete")
        CodeIdentity.from_record(code["model"])
        require(bool(code["factor_runtime_code"]), "factor runtime identity required")
        for digest in [*code["factor_runtime_code"], code["resolver_runtime_code"]]:
            validate_code_version(digest)
        super().__post_init__()
