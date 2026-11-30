"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY architecture checks."""
from dataclasses import FrozenInstanceError, replace
import json

import pytest

from backtest import api
from backtest.alpha import (
    EvidenceGraphSpec, EvidenceLink, EvidenceRequirement, FactorAvailability,
    FactorGraphSpec, FeatureSetSpec, InteractionSpec, SearchSpaceSpec,
)
from backtest.alpha.architecture import SEARCH_DIMENSIONS
from backtest.discovery import FeatureInput
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.validation import DiscoveryValidationError
from backtest.tests.test_alpha_contracts import example_candidate
from backtest.tests.test_discovery_core import make_feature

AT = "2026-01-01T00:00:00Z"
LATER = "2026-01-01T00:00:01Z"


def examples():
    candidate = example_candidate()
    a = make_feature(name="SYNTHETIC_ONLY A", inputs=[FeatureInput("raw", ["value"])],
                     calculation="identity", lookback="one observation")
    b = make_feature(name="SYNTHETIC_ONLY B", inputs=[FeatureInput("left", ["value"]),
                     FeatureInput("right", ["value"])], calculation="left - right", lookback="zero lag")
    implementation = FeatureImplementation("EXAMPLE_ONLY", "v1", "synthetic:identity")
    fs = FeatureSetSpec(1, "NON_EVIDENTIARY", "v1", [a, b], [implementation] * 2)
    interaction = InteractionSpec(1, "v1", b, candidate.hypothesis.hypothesis_id,
                                  "DIFFERENCE", ["left", "right"], {"lag_seconds": 0})
    fact = semantic_id("fact-source", {"SYNTHETIC_ONLY": True})
    graph = FactorGraphSpec(1, "v1", fs,
        {a.feature_id: {"raw": fact}, b.feature_id: {"left": a.feature_id, "right": fact}},
        [fact], [b.feature_id], {a.feature_id: "a" * 64, b.feature_id: "b" * 64}, AT, [interaction])
    timing = FactorAvailability(1, "v1", {semantic_id("observation", {"EXAMPLE_ONLY": 1}): AT}, AT, LATER)
    choices = {name: [None] for name in SEARCH_DIMENSIONS}
    choices["factors"] = [graph.factor_graph_id]
    choices["interactions"] = [interaction.interaction_id]
    variants = {candidate.evidence_plan.execution_plan_id: {k: v[0] for k, v in choices.items()}}
    search = SearchSpaceSpec(1, "v1", candidate.campaign, choices, variants, AT)
    scope = semantic_id("evidence-scope", {"dataset": candidate.evaluation_dataset.dataset_snapshot_id,
        "outcome": candidate.evidence_plan.outcome_specs, "SYNTHETIC_ONLY": True})
    factor_claim = EvidenceRequirement(1, "v1", a.feature_id, "information", "IC", scope)
    model_claim = EvidenceRequirement(1, "v1", candidate.strategy.model_artifact.model_artifact_id,
                                      "whole model OOS", "MODEL_OOS", scope)
    link = EvidenceLink(1, "v1", factor_claim, semantic_id("ic-evidence", {"SYNTHETIC_ONLY": 1}),
                        "c" * 64, "SUPPORTED")
    evidence = EvidenceGraphSpec(1, "v1", [factor_claim, model_claim], [link], AT)
    return interaction, graph, timing, search, factor_claim, link, evidence


@pytest.mark.parametrize("index", range(7))
def test_roundtrip_identity_immutability_and_strict_loading(index):
    value = examples()[index]
    assert getattr(api, type(value).__name__) is type(value)
    record = json.loads(canonical_json_bytes(value.to_record()))
    assert type(value).from_record(record) == value
    assert type(value).from_record(dict(reversed(list(record.items())))) == value
    identity = value._id_field
    assert getattr(replace(value, version="v2", **{identity: ""}), identity) != getattr(value, identity)
    for mutation in ({identity: "wrong"}, {identity: None}, {"schema_version": True},
                     {"schema_version": 2}, {"unknown": 1}, {"version": ""}):
        with pytest.raises(DiscoveryValidationError):
            type(value).from_record({**record, **mutation})
    with pytest.raises(DiscoveryValidationError):
        type(value).from_record({k: v for k, v in record.items() if k != identity})
    with pytest.raises(FrozenInstanceError):
        value.version = "mutated"


def test_dag_ports_cycles_unknown_inputs_and_source_hashes():
    _, graph, *_ = examples()
    a, b = [v.feature_id for v in graph.feature_set.features]
    assert graph.topological_order() == (a, b)
    cyclic = graph.to_record()["input_bindings"]
    cyclic[a]["raw"] = b
    with pytest.raises(DiscoveryValidationError, match="cycle"):
        replace(graph, input_bindings=cyclic, factor_graph_id="")
    for changes in (
        {"input_bindings": {a: {"raw": graph.factual_source_ids[0]}}},
        {"input_bindings": {a: {"wrong_port": graph.factual_source_ids[0]}, b: graph.input_bindings[b]}},
        {"input_bindings": {a: {"raw": semantic_id("feature", {})}, b: graph.input_bindings[b]}},
        {"output_feature_ids": [semantic_id("feature", {})]},
        {"factual_source_ids": [*graph.factual_source_ids, semantic_id("fact-source", {})]},
        {"implementation_sha256": {a: "bad", b: "b" * 64}},
        {"implementation_sha256": {a: "a" * 64}},
    ):
        with pytest.raises(DiscoveryValidationError):
            replace(graph, **changes, factor_graph_id="")
    updated = replace(graph, implementation_sha256={a: "d" * 64, b: "b" * 64}, factor_graph_id="")
    assert updated.factor_graph_id != graph.factor_graph_id


def test_graph_and_interaction_semantic_changes_propagate():
    interaction, graph, *_ = examples()
    for changes in ({"parameters": {"lag_seconds": 1}}, {"input_sources": ["right", "left"]},
                    {"hypothesis_id": semantic_id("hypothesis", {})}, {"family": "RATIO"}):
        other = replace(interaction, **changes, interaction_id="")
        assert other.interaction_id != interaction.interaction_id
        assert replace(graph, interactions=[other], factor_graph_id="").factor_graph_id != graph.factor_graph_id
    for changes in ({"input_sources": ["left"]}, {"input_sources": ["left", "missing"]},
                    {"family": "ARBITRARY_SEARCH"}, {"parameters": {"entry_threshold": .7}}):
        with pytest.raises(DiscoveryValidationError):
            replace(interaction, **changes, interaction_id="")
    a, b = graph.feature_set.features
    b2 = replace(b, lookback="one second lag", feature_id="")
    fs = replace(graph.feature_set, features=[a, b2], feature_set_id="")
    with pytest.raises(DiscoveryValidationError):
        replace(graph, feature_set=fs, factor_graph_id="")


def test_declared_availability_uses_publication_not_input_watermark():
    timing = examples()[2]
    with pytest.raises(DiscoveryValidationError, match="not yet published"):
        timing.require_available_at(AT)
    timing.require_available_at(LATER)
    for changes in ({"input_available_times": {next(iter(timing.input_available_times)): LATER}},
                    {"evaluation_time": LATER, "available_time": AT},
                    {"input_available_times": {}}, {"available_time": "2026-01-01"}):
        with pytest.raises(DiscoveryValidationError):
            replace(timing, **changes, availability_id="")
    changed = replace(timing, available_time="2026-01-01T00:00:02Z", availability_id="")
    assert changed.availability_id != timing.availability_id


def test_search_space_is_explicit_and_complete_but_does_not_execute():
    search = examples()[3]
    dimensions = search.to_record()["dimensions"]
    dimensions["thresholds"].append(.5)
    expanded = replace(search, dimensions=dimensions, parent_search_space_id=search.search_space_id,
                       expansion_reason="SYNTHETIC_ONLY planned expansion", search_space_id="")
    assert expanded.search_space_id != search.search_space_id
    assert len(expanded.variants) == len(search.variants)  # no invisible Cartesian trials
    for changes in ({"dimensions": {"factors": [None]}}, {"variants": {}},
                    {"dimensions": {**search.dimensions, "lags": [None, None]}},
                    {"expansion_reason": "missing parent"},
                    {"parent_search_space_id": search.search_space_id}):
        with pytest.raises(DiscoveryValidationError):
            replace(search, **changes, search_space_id="")
    key = next(iter(search.variants))
    for vector in ({**search.variants[key], "lags": 123}, {"lags": None}):
        with pytest.raises(DiscoveryValidationError):
            replace(search, variants={key: vector}, search_space_id="")
    other_plan = semantic_id("execution-plan", {"variant": 2})
    campaign = replace(search.campaign, study_execution_plan_ids=[key, other_plan], campaign_id="")
    with pytest.raises(DiscoveryValidationError, match="duplicate variant"):
        replace(search, campaign=campaign, variants={key: search.variants[key], other_plan: search.variants[key]}, search_space_id="")


def test_coverage_never_inherits_ancestor_claims_or_omitted_policy_requirements():
    *_, graph = examples()
    factor = graph.links[0].requirement
    model = next(r for r in graph.requirements if r != factor)
    coverage = {r["component_id"]: r for r in graph.coverage([factor, model])}
    assert coverage[factor.component_id]["status"] == "SUPPORTED"
    assert coverage[model.component_id]["status"] == "UNSUPPORTED"
    omitted = replace(graph, requirements=[factor], evidence_graph_id="")
    row = omitted.coverage([model])[0]
    assert row["status"] == "UNSUPPORTED" and not row["declared"]
    model_link = EvidenceLink(1, "v1", model, semantic_id("model-evidence", {"synthetic": 1}),
                             "d" * 64, "CONDITIONAL", [graph.links[0].evidence_link_id])
    extended = replace(graph, links=[*graph.links, model_link], evidence_graph_id="")
    assert extended.coverage([model])[0]["status"] == "CONDITIONAL"
    assert extended.coverage([replace(model, scope_id=semantic_id("evidence-scope", {}), requirement_id="")])[0]["status"] == "UNSUPPORTED"
    with pytest.raises(DiscoveryValidationError, match="unknown"):
        replace(graph, links=[replace(model_link, parent_link_ids=[semantic_id("evidence-link", {})], evidence_link_id="")], evidence_graph_id="")


@pytest.mark.parametrize("assessment", ["UNSUPPORTED", "CONDITIONAL", "INVALID"])
def test_conflicting_evidence_is_retained_and_blocks_supported_coverage(assessment):
    *_, graph = examples()
    link = graph.links[0]
    negative = replace(link, assessment=assessment, artifact_id=semantic_id("ic-evidence", {"other": 2}), evidence_link_id="")
    updated = replace(graph, links=[link, negative], evidence_graph_id="")
    row = updated.coverage([link.requirement])[0]
    assert row["status"] == assessment and len(row["evidence_link_ids"]) == 2
    assert updated.evidence_graph_id != graph.evidence_graph_id


def test_mapping_detachment_and_audit_metadata_stability():
    interaction, graph, _, search, _, _, evidence = examples()
    for value in (graph, search, evidence):
        later = replace(value, created_at_utc=LATER)
        assert getattr(later, value._id_field) == getattr(value, value._id_field)
    with pytest.raises(TypeError):
        interaction.parameters["lag_seconds"] = 7
    with pytest.raises(TypeError):
        graph.input_bindings[next(iter(graph.input_bindings))]["raw"] = "changed"
    copied = search.to_record()
    copied["dimensions"]["lags"].append(100)
    assert search.dimensions["lags"] == (None,)
    reordered = {k: graph.input_bindings[k] for k in reversed(list(graph.input_bindings))}
    assert replace(graph, input_bindings=reordered).topological_order() == graph.topological_order()
