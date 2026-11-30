"""Derive components from existing frozen contracts, never from authored node lists."""
from __future__ import annotations

import json
from dataclasses import dataclass

from backtest.alpha.architecture import SearchSpaceSpec, EvidenceRequirement, _order
from backtest.alpha.contracts import _Record, _as, FeatureSetSpec, ModelArtifact, StrategySpec
from backtest.alpha.search.contracts import SearchVariant, TransformSpec, require
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import HypothesisRecord
from backtest.replay.contracts import timestamp
from .contracts import EvidenceScope, PromotionPolicySpec, RequirementClosure


@dataclass(frozen=True, kw_only=True)
class ComponentGraph(_Record):
    hypothesis: HypothesisRecord
    search_space: SearchSpaceSpec
    variant: SearchVariant
    feature_set: FeatureSetSpec
    model_artifact: ModelArtifact
    scope: EvidenceScope
    strategy: StrategySpec | None = None
    schema_version: int = 1
    version: str = "1"
    component_graph_id: str = ""
    _id_field = "component_graph_id"
    _prefix = "component-graph"
    _references = {"hypothesis": "hypothesis_id", "search_space": "search_space_id",
        "variant": "search_variant_id", "feature_set": "feature_set_id", "model_artifact": "model_artifact_id", "scope": "scope_id"}

    def __post_init__(self):
        for name, cls in (("hypothesis", HypothesisRecord), ("search_space", SearchSpaceSpec),
                ("variant", SearchVariant), ("feature_set", FeatureSetSpec), ("model_artifact", ModelArtifact), ("scope", EvidenceScope)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        if self.strategy is not None:
            object.__setattr__(self, "strategy", _as(self.strategy, StrategySpec, "strategy"))
            require(self.strategy.feature_set.feature_set_id == self.feature_set.feature_set_id and
                self.strategy.model_artifact.model_artifact_id == self.model_artifact.model_artifact_id, "strategy composition substitution")
        v, m, s = self.variant, self.model_artifact, self.scope
        require(len(v.bindings) <= 256 and len(v.regimes) <= 32 and len(v.graph.interactions) <= 64, "component capacity")
        require(any(canonical_json_bytes(vector) == canonical_json_bytes(v.choices()) for vector in self.search_space.variants.values()), "unregistered selected variant")
        require(m.model_spec.feature_set_id == self.feature_set.feature_set_id, "model feature set mismatch")
        require(canonical_json_bytes(s.outcome) == canonical_json_bytes(m.model_spec.outcome.to_record()), "model outcome scope mismatch")
        require(m.model_spec.outcome.horizon_seconds == v.sample_policy.horizon_seconds, "model and sample-policy horizons differ")
        require(s.quality_policy_id == v.data_policy.data_policy_id and s.sample_policy_id == v.sample_policy.sample_policy_id and
            s.regime_ids == tuple(sorted(r.regime_runtime_id for r in v.regimes)), "variant policy scope mismatch")
        require(canonical_json_bytes(s.split) == canonical_json_bytes(v.sample_policy.to_record()), "split scope mismatch")
        require(v.anchor <= timestamp(s.universe.start_time) < timestamp(s.universe.end_time) <= v.end and
            timestamp(m.training_information_cutoff) < timestamp(s.universe.start_time), "evaluation/training separation mismatch")
        nodes = {f.feature_id: (f, i) for f, i in zip(v.graph.feature_set.features, v.graph.feature_set.implementations)}
        require(len(self.feature_set.features) >= 2, "M7 requires explicit multi-feature model inputs")
        for f, i in zip(self.feature_set.features, self.feature_set.implementations):
            require(f.feature_id in v.graph.output_feature_ids and nodes.get(f.feature_id) == (f, i), "hidden model input or implementation substitution")
        bindings = {b.feature.feature_id: b for b in v.bindings}
        require(len(bindings) == len(v.bindings) and set(bindings) == set(nodes), "binding inventory mismatch")
        require(len({b.runtime_code for b in v.bindings}) == 1, "mixed governed factor runtimes")
        require({s.fact_source_id for s in v.sources} == set(v.graph.factual_source_ids), "factual source inventory mismatch")
        interactions = {i.feature.feature_id: i for i in v.graph.interactions}
        require(not set(interactions) & set(v.transforms) and set(v.transforms) <= nodes.keys(), "ambiguous transform/interaction")
        artifacts = {a.spec.transform_spec_id: a for a in v.artifacts}
        require(len(artifacts) == len(v.artifacts), "duplicate fitted transform")
        used = set()
        for fid, b in bindings.items():
            require(nodes[fid] == (b.feature, b.implementation) and v.graph.implementation_sha256[fid] == b.implementation_sha256, "graph binding substitution")
            derived = fid in interactions or fid in v.transforms
            require((b.implementation.code_reference == "alpha/search/transforms.py") == derived, "undeclared research operation")
            if not derived:
                continue
            op = json.loads(b.operation)
            ports = tuple(f"input{n}" for n in range(len(op["input_feature_ids"])))
            require(tuple(v.graph.input_bindings[fid][p] for p in ports) == tuple(op["input_feature_ids"]), "ordered operation dependencies mismatch")
            if fid in interactions:
                i = interactions[fid]
                require(i.hypothesis_id == self.hypothesis.hypothesis_id and i.feature == b.feature and
                    i.input_sources == ports and op["kind"] == "INTERACTION" and op["family"] == i.family and
                    canonical_json_bytes(op["parameters"]) == canonical_json_bytes(i.parameters), "interaction substitution")
            else:
                t = TransformSpec.from_record(v.transforms[fid])
                require(op["kind"] == "TRANSFORM" and TransformSpec.from_record(op["spec"]) == t and
                    tuple(op["input_feature_ids"]) == t.input_feature_ids, "transform substitution")
                a = artifacts.get(t.transform_spec_id)
                if t.fitting_mode == "TRAIN_FITTED":
                    require(a is not None and op["artifact"] == a.apply_record() and v.anchor > a.information_cutoff and a.runtime_code == b.runtime_code,
                        "fitted transform substitution or evaluation before cutoff")
                    used.add(t.transform_spec_id)
                else:
                    require(op["artifact"] is None, "unexpected fitted state")
        require(used == set(artifacts), "unused fitted state")
        self.components()  # includes combined factor/regime cycle and depth validation
        self._finish()

    def components(self):
        v, g, m = self.variant, self.variant.graph, self.model_artifact
        rows = {}

        def add(cid, role, dependencies=()):
            row = dict(component_id=cid, role=role, dependencies=list(dependencies))
            require(cid not in rows or rows[cid] == row, "conflicting component role/dependencies")
            rows[cid] = row

        add(self.hypothesis.hypothesis_id, "HYPOTHESIS")
        for s in v.sources:
            add(s.fact_source_id, "FACT_SOURCE")
        interactions = {i.feature.feature_id: i for i in g.interactions}
        artifacts = {a.spec.transform_spec_id: a for a in v.artifacts}
        for b in v.bindings:
            fid = b.feature.feature_id
            deps = [g.input_bindings[fid][p.source] for p in b.feature.inputs]
            role = "PRIMITIVE"
            if fid in interactions:
                i = interactions[fid]
                ideps = [g.input_bindings[fid][p] for p in i.input_sources]
                if i.parameters.get("regime_runtime_id"):
                    ideps.append(i.parameters["regime_runtime_id"])
                add(i.interaction_id, "INTERACTION", ideps + [i.hypothesis_id])
                deps, role = [i.interaction_id], "DERIVED_FEATURE"
            elif fid in v.transforms:
                t = TransformSpec.from_record(v.transforms[fid])
                add(t.transform_spec_id, "TRANSFORM_SPEC" if t.fitting_mode == "TRAIN_FITTED" else "TRANSFORM", t.input_feature_ids)
                deps, role = [t.transform_spec_id], "DERIVED_FEATURE"
                if t.fitting_mode == "TRAIN_FITTED":
                    a = artifacts[t.transform_spec_id]
                    add(a.training_snapshot.dataset_snapshot_id, "TRAINING_DATASET")
                    add(a.transform_artifact_id, "FITTED_TRANSFORM", [t.transform_spec_id, a.training_snapshot.dataset_snapshot_id])
                    deps.append(a.transform_artifact_id)
            add(b.implementation.implementation_id, "IMPLEMENTATION")
            add(b.binding_id, "BINDING", [b.implementation.implementation_id])
            add(fid, role, deps + [b.binding_id])
        for r in v.regimes:
            require(r.causality_class == "CAUSAL_ONLINE", "ex-post regime in composition")
            add(r.regime["regime_spec_id"], "REGIME_SPEC")
            add(r.regime_runtime_id, "REGIME", [r.input_feature_id, r.regime["regime_spec_id"]])
        for fs in (g.feature_set, self.feature_set):
            add(fs.feature_set_id, "FEATURE_SET", [f.feature_id for f in fs.features])
        add(g.factor_graph_id, "FACTOR_GRAPH", [g.feature_set.feature_set_id])
        add(m.dataset_snapshot.dataset_snapshot_id, "TRAINING_DATASET")
        add(m.model_spec.model_spec_id, "MODEL_SPEC", [self.feature_set.feature_set_id])
        add(m.model_artifact_id, "MODEL", [m.model_spec.model_spec_id, m.dataset_snapshot.dataset_snapshot_id])
        add(v.data_policy.data_policy_id, "DATA_POLICY")
        add(v.sample_policy.sample_policy_id, "SAMPLE_POLICY")
        if v.regime_condition:
            add(v.regime_condition.regime_condition_id, "REGIME_CONDITION", [v.regime_condition.regime_runtime_id])
        add(v.search_variant_id, "SEARCH_VARIANT", [g.factor_graph_id, v.data_policy.data_policy_id, v.sample_policy.sample_policy_id] +
            [r.regime_runtime_id for r in v.regimes] + ([v.regime_condition.regime_condition_id] if v.regime_condition else []))
        add(self.search_space.campaign.campaign_id, "CAMPAIGN")
        add(self.search_space.search_space_id, "SEARCH", [v.search_variant_id, self.search_space.campaign.campaign_id])
        if self.strategy:
            st = self.strategy
            add(st.signal.signal_id, "SIGNAL_DEFERRED", [m.model_artifact_id])
            add(st.policy.policy_id, "DECISION_POLICY_DEFERRED", [st.signal.signal_id])
            add(st.strategy_spec_id, "STRATEGY_DEFERRED", [st.policy.policy_id, self.feature_set.feature_set_id, m.model_artifact_id])
        require(len(rows) <= 1024 and all(set(r["dependencies"]) <= rows.keys() for r in rows.values()), "unknown component or component capacity")
        order = _order({k: r["dependencies"] for k, r in rows.items()})
        depth = {}
        for cid in order:
            depth[cid] = 1 + max((depth[d] for d in rows[cid]["dependencies"]), default=0)
        require(max(depth.values()) <= 64, "component graph depth")
        return tuple(rows[k] for k in sorted(rows))

    def semantic_payload(self):
        payload = super().semantic_payload()
        payload["strategy"] = self.strategy.strategy_spec_id if self.strategy else None
        payload["components"] = self.components()
        return payload


def derive_requirements(graph, policy):
    graph = ComponentGraph.from_record(graph.to_record())
    policy = PromotionPolicySpec.from_record(policy.to_record())
    requirements = []
    for row in graph.components():
        types = list(policy.role_requirements.get(row["role"], ()))
        if row["role"] == "MODEL" and policy.require_calibration:
            types.append("CALIBRATION")
        for kind in sorted(set(types)):
            requirements.append(EvidenceRequirement(1, "M7_V1", row["component_id"], kind, kind, graph.scope.scope_id))
    return RequirementClosure(component_graph_id=graph.component_graph_id, promotion_policy_id=policy.promotion_policy_id, requirements=tuple(requirements))
