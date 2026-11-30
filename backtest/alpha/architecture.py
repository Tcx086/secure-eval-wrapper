"""M4 metadata validators. No factor execution, statistical verdict, or promotion.

See docs/ALPHA_RESEARCH_ARCHITECTURE_V1.md for the runtime obligations that these
records cannot prove (including registration, source bytes and evidence truth).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import Any

from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.models import FeatureSpec
from backtest.discovery.validation import (
    DiscoveryValidationError, require_text, unique_text_tuple, utc_datetime,
    utc_text, validate_semantic_id, validate_sha256,
)
from .contracts import (
    CampaignSpec, FeatureSetSpec, _Record, _as, _mapping, _sequence,
    _POLICY_KEYS, _ROUTING_KEYS,
)


def _ids(values, field, prefix=None, *, empty=False):
    items = unique_text_tuple(values, field=field, allow_empty=empty, sort_values=False)
    return unique_text_tuple([validate_semantic_id(v, prefix=prefix, field=field)
                              for v in items], field=field, allow_empty=empty)


def _choice(value, choices, field):
    if not isinstance(value, str) or value not in choices:
        raise DiscoveryValidationError(f"unsupported {field}={value!r}")


def _order(dependencies):
    try:
        return tuple(TopologicalSorter({key: tuple(sorted(dependencies[key]))
                                       for key in sorted(dependencies)}).static_order())
    except CycleError as exc:
        raise DiscoveryValidationError("graph contains a dependency cycle") from exc


@dataclass(frozen=True)
class InteractionSpec(_Record):
    schema_version: int
    version: str
    feature: FeatureSpec
    hypothesis_id: str
    family: str
    input_sources: Sequence[str]
    parameters: Mapping[str, Any]
    interaction_id: str = ""
    _id_field = "interaction_id"
    _prefix = "interaction"
    _references = {"feature": "feature_id"}

    def __post_init__(self):
        object.__setattr__(self, "feature", _as(self.feature, FeatureSpec, "feature"))
        object.__setattr__(self, "hypothesis_id", validate_semantic_id(
            self.hypothesis_id, prefix="hypothesis", field="hypothesis_id"))
        _choice(self.family, {"MULTIPLICATIVE", "RATIO", "DIFFERENCE", "SPREAD",
            "RESIDUAL", "CONDITIONAL", "THRESHOLDED", "CROSS_VENUE", "CROSS_ASSET",
            "LEAD_LAG", "STATE_DEPENDENT"}, "interaction family")
        ports = unique_text_tuple(self.input_sources, field="input_sources", sort_values=False)
        if len(ports) < 2 or set(ports) != {v.source for v in self.feature.inputs}:
            raise DiscoveryValidationError("interaction ports must match all FeatureSpec inputs")
        object.__setattr__(self, "input_sources", ports)
        object.__setattr__(self, "parameters", _mapping(
            self.parameters, "parameters", _POLICY_KEYS | _ROUTING_KEYS, empty=True))
        self._finish()


@dataclass(frozen=True)
class FactorGraphSpec(_Record):
    schema_version: int
    version: str
    feature_set: FeatureSetSpec
    # Each FeatureInput.source is a local port, bound to a feature or fact-source ID.
    input_bindings: Mapping[str, Mapping[str, str]]
    factual_source_ids: Sequence[str]
    output_feature_ids: Sequence[str]
    implementation_sha256: Mapping[str, str]
    created_at_utc: str
    interactions: Sequence[InteractionSpec] = ()
    factor_graph_id: str = ""
    _id_field = "factor_graph_id"
    _prefix = "factor-graph"
    _audit = ("created_at_utc",)
    _references = {"feature_set": "feature_set_id"}

    def __post_init__(self):
        object.__setattr__(self, "feature_set", _as(self.feature_set, FeatureSetSpec, "feature_set"))
        features = {f.feature_id: f for f in self.feature_set.features}
        facts = _ids(self.factual_source_ids, "factual_source_ids", "fact-source")
        outputs = _ids(self.output_feature_ids, "output_feature_ids", "feature")
        if not set(outputs) <= features.keys():
            raise DiscoveryValidationError("graph output is not a member feature")
        bindings = _mapping(self.input_bindings, "input_bindings")
        hashes = _mapping(self.implementation_sha256, "implementation_sha256")
        if set(bindings) != features.keys() or set(hashes) != features.keys():
            raise DiscoveryValidationError("bindings and source hashes must cover every graph feature")
        normalized = {}
        for fid, feature in features.items():
            ports = bindings[fid]
            if not isinstance(ports, Mapping) or set(ports) != {p.source for p in feature.inputs}:
                raise DiscoveryValidationError("dependency ports mismatch FeatureSpec inputs")
            normalized[fid] = {port: validate_semantic_id(target, field="input target")
                               for port, target in ports.items()}
            if not set(normalized[fid].values()) <= features.keys() | set(facts):
                raise DiscoveryValidationError("unknown graph dependency")
        if set(facts) != {target for ports in normalized.values() for target in ports.values()
                          if target not in features}:
            raise DiscoveryValidationError("factual sources must match graph dependencies")
        object.__setattr__(self, "input_bindings", _mapping(normalized, "input_bindings"))
        object.__setattr__(self, "implementation_sha256", _mapping(
            {fid: validate_sha256(value, field="implementation_sha256") for fid, value in hashes.items()},
            "implementation_sha256"))
        object.__setattr__(self, "factual_source_ids", facts)
        object.__setattr__(self, "output_feature_ids", outputs)
        if isinstance(self.interactions, (str, bytes)) or not isinstance(self.interactions, Sequence):
            raise DiscoveryValidationError("interactions must be a sequence")
        interactions = tuple(_as(v, InteractionSpec, "interactions") for v in self.interactions)
        unique_text_tuple([v.feature.feature_id for v in interactions], field="interaction features", allow_empty=True)
        if any(v.feature.feature_id not in features for v in interactions):
            raise DiscoveryValidationError("interaction feature is outside the graph")
        object.__setattr__(self, "interactions", tuple(sorted(interactions, key=lambda v: v.interaction_id)))
        object.__setattr__(self, "created_at_utc", utc_text(self.created_at_utc, field="created_at_utc"))
        self.topological_order()
        self._finish()

    def topological_order(self) -> tuple[str, ...]:
        features = set(self.input_bindings)
        return _order({fid: set(ports.values()) & features for fid, ports in self.input_bindings.items()})


@dataclass(frozen=True)
class FactorAvailability(_Record):
    """Declared input watermarks, evaluation and publication; not an input verifier."""
    schema_version: int
    version: str
    input_available_times: Mapping[str, str]
    evaluation_time: str
    available_time: str
    availability_id: str = ""
    _id_field = "availability_id"
    _prefix = "factor-availability"

    def __post_init__(self):
        times = _mapping(self.input_available_times, "input_available_times")
        normalized = {validate_semantic_id(key, field="input ID"): utc_text(at, field="input time")
                      for key, at in times.items()}
        if len(normalized) != len(times):
            raise DiscoveryValidationError("duplicate normalized input ID")
        object.__setattr__(self, "input_available_times", _mapping(normalized, "input_available_times"))
        for field in ("evaluation_time", "available_time"):
            object.__setattr__(self, field, utc_text(getattr(self, field), field=field))
        evaluation = utc_datetime(self.evaluation_time, field="evaluation_time")
        if any(utc_datetime(at, field="input time") > evaluation for at in normalized.values()):
            raise DiscoveryValidationError("input unavailable at evaluation")
        if utc_datetime(self.available_time, field="available_time") < evaluation:
            raise DiscoveryValidationError("publication cannot precede evaluation")
        self._finish()

    def require_available_at(self, consumer_time: str) -> None:
        if utc_datetime(consumer_time, field="consumer_time") < utc_datetime(self.available_time, field="available_time"):
            raise DiscoveryValidationError("factor not yet published to consumer")


SEARCH_DIMENSIONS = frozenset({"factors", "windows", "lags", "interactions", "filters",
    "models", "hyperparameters", "regimes", "thresholds", "combinations"})


@dataclass(frozen=True)
class SearchSpaceSpec(_Record):
    schema_version: int
    version: str
    campaign: CampaignSpec
    dimensions: Mapping[str, Sequence[Any]]
    variants: Mapping[str, Mapping[str, Any]]
    created_at_utc: str
    parent_search_space_id: str | None = None
    prior_inspection_ids: Sequence[str] = ()
    expansion_reason: str | None = None
    search_space_id: str = ""
    _id_field = "search_space_id"
    _prefix = "search-space"
    _audit = ("created_at_utc",)
    _references = {"campaign": "campaign_id"}

    def __post_init__(self):
        object.__setattr__(self, "campaign", _as(self.campaign, CampaignSpec, "campaign"))
        dimensions = _mapping(self.dimensions, "dimensions")
        if not SEARCH_DIMENSIONS <= dimensions.keys():
            raise DiscoveryValidationError("all researcher choice dimensions must be declared; use [null] when inactive")
        choices = {}
        for name, values in dimensions.items():
            if not isinstance(values, tuple) or not values:
                raise DiscoveryValidationError("each search dimension needs an explicit non-empty value vector")
            choices[name] = {canonical_json_bytes(v) for v in values}
            if len(choices[name]) != len(values):
                raise DiscoveryValidationError("duplicate search dimension value")
        variants = _mapping(self.variants, "variants")
        if set(variants) != set(self.campaign.study_execution_plan_ids):
            raise DiscoveryValidationError("variants must cover the complete registered campaign plan vector")
        vectors = set()
        for plan_id, vector in variants.items():
            if not isinstance(vector, Mapping) or set(vector) != set(dimensions):
                raise DiscoveryValidationError("variant must declare every search dimension")
            if any(canonical_json_bytes(value) not in choices[name] for name, value in vector.items()):
                raise DiscoveryValidationError("variant is outside registered search space")
            encoded = canonical_json_bytes(vector)
            if encoded in vectors:
                raise DiscoveryValidationError("duplicate variant; repeated execution belongs in TrialLedger")
            vectors.add(encoded)
        inspections = _ids(self.prior_inspection_ids, "prior_inspection_ids", "inspection", empty=True)
        if self.parent_search_space_id is not None:
            object.__setattr__(self, "parent_search_space_id", validate_semantic_id(
                self.parent_search_space_id, prefix="search-space", field="parent_search_space_id"))
            require_text(self.expansion_reason, field="expansion_reason")
        elif self.expansion_reason is not None:
            raise DiscoveryValidationError("expansion reason requires a parent search space")
        object.__setattr__(self, "prior_inspection_ids", inspections)
        object.__setattr__(self, "dimensions", dimensions)
        object.__setattr__(self, "variants", variants)
        object.__setattr__(self, "created_at_utc", utc_text(self.created_at_utc, field="created_at_utc"))
        self._finish()


@dataclass(frozen=True)
class EvidenceRequirement(_Record):
    schema_version: int
    version: str
    component_id: str
    claim: str
    evidence_type: str
    scope_id: str
    requirement_id: str = ""
    _id_field = "requirement_id"
    _prefix = "evidence-requirement"

    def __post_init__(self):
        for field in ("component_id", "scope_id"):
            object.__setattr__(self, field, validate_semantic_id(getattr(self, field), field=field))
        for field in ("claim", "evidence_type"):
            require_text(getattr(self, field), field=field)
        self._finish()


@dataclass(frozen=True)
class EvidenceLink(_Record):
    schema_version: int
    version: str
    requirement: EvidenceRequirement
    artifact_id: str
    manifest_sha256: str
    assessment: str
    parent_link_ids: Sequence[str] = ()
    evidence_link_id: str = ""
    _id_field = "evidence_link_id"
    _prefix = "evidence-link"
    _references = {"requirement": "requirement_id"}

    def __post_init__(self):
        object.__setattr__(self, "requirement", _as(self.requirement, EvidenceRequirement, "requirement"))
        object.__setattr__(self, "artifact_id", validate_semantic_id(self.artifact_id, field="artifact_id"))
        object.__setattr__(self, "manifest_sha256", validate_sha256(self.manifest_sha256, field="manifest_sha256"))
        _choice(self.assessment, {"SUPPORTED", "UNSUPPORTED", "CONDITIONAL", "INVALID"}, "assessment")
        object.__setattr__(self, "parent_link_ids", _ids(self.parent_link_ids, "parent_link_ids", "evidence-link", empty=True))
        self._finish()


@dataclass(frozen=True)
class EvidenceGraphSpec(_Record):
    schema_version: int
    version: str
    requirements: Sequence[EvidenceRequirement]
    links: Sequence[EvidenceLink]
    created_at_utc: str
    evidence_graph_id: str = ""
    _id_field = "evidence_graph_id"
    _prefix = "evidence-graph"
    _audit = ("created_at_utc",)

    def __post_init__(self):
        requirements = _sequence(self.requirements, EvidenceRequirement, "requirements")
        ids = unique_text_tuple([r.requirement_id for r in requirements], field="requirements")
        if isinstance(self.links, (str, bytes)) or not isinstance(self.links, Sequence):
            raise DiscoveryValidationError("links must be a sequence")
        links = tuple(_as(v, EvidenceLink, "links") for v in self.links)
        link_ids = unique_text_tuple([v.evidence_link_id for v in links], field="links", allow_empty=True)
        for link in links:
            if link.requirement.requirement_id not in ids or not set(link.parent_link_ids) <= set(link_ids):
                raise DiscoveryValidationError("evidence references unknown requirement or parent")
        _order({link.evidence_link_id: link.parent_link_ids for link in links})
        object.__setattr__(self, "requirements", tuple(sorted(requirements, key=lambda r: r.requirement_id)))
        object.__setattr__(self, "links", tuple(sorted(links, key=lambda r: r.evidence_link_id)))
        object.__setattr__(self, "created_at_utc", utc_text(self.created_at_utc, field="created_at_utc"))
        self._finish()

    def coverage(self, required: Sequence[EvidenceRequirement]) -> tuple[dict[str, Any], ...]:
        """Conservative declared coverage of an independently supplied policy closure.

        Parent edges carry provenance only. This does not authenticate artifacts,
        derive the strategy's requirement closure, or make a promotion decision.
        """
        required = _sequence(required, EvidenceRequirement, "required")
        unique_text_tuple([r.requirement_id for r in required], field="required")
        rows = []
        registered = {r.requirement_id for r in self.requirements}
        for requirement in sorted(required, key=lambda r: r.requirement_id):
            matches = [link for link in self.links if link.requirement.requirement_id == requirement.requirement_id]
            statuses = {link.assessment for link in matches}
            status = next((s for s in ("INVALID", "UNSUPPORTED", "CONDITIONAL") if s in statuses),
                          "SUPPORTED" if matches else "UNSUPPORTED")
            rows.append({**requirement.to_record(), "status": status,
                "declared": requirement.requirement_id in registered,
                "evidence_link_ids": [link.evidence_link_id for link in matches]})
        return tuple(rows)
