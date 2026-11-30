"""Bounded M6 companion. M3 supplies completed cohorts; M5 owns factual factors."""
from __future__ import annotations

import json
from collections import Counter
from datetime import timedelta

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import FactorGraphSpec, _order
from backtest.alpha.contracts import FeatureSetSpec
from backtest.discovery.identity import canonical_sha256, semantic_id
from backtest.discovery.research.splits import PurgeEmbargoContract
from backtest.factors.contracts import FactorInput
from backtest.factors.engine import FactorDagEngine, quality, time
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import (HistoryContext, RegimeObservation, ResearchFactorObservation, SearchVariant,
                        TransformSpec, require)
from .transforms import INTERACTIONS, validate_artifact, validate_transform


def shifted(at, microseconds):
    return timestamp(time(at) + timedelta(microseconds=microseconds))


class CompiledVariant:
    @research_operation
    def __init__(self, variant, registry):
        self.variant = v = SearchVariant.from_record(variant.to_record())
        order, self.nodes, self.sources = registry.resolve_graph(v.graph, v.sources)
        require(len(self.nodes) <= 256 and len(v.graph.interactions) <= 64 and len(v.regimes) <= 32, "M6 node capacity")
        require({b.binding_id for b, _ in self.nodes.values()} == {b.binding_id for b in v.bindings}
                and len(v.bindings) == len(self.nodes), "variant binding inventory mismatch")
        self.transforms = {fid: TransformSpec.from_record(s) for fid, s in v.transforms.items()}
        self.interactions = {i.feature.feature_id: i for i in v.graph.interactions}
        self.regimes = {r.regime_runtime_id: r for r in v.regimes}
        require(len(self.regimes) == len(v.regimes), "duplicate regime")
        require(set(self.transforms) <= self.nodes.keys(), "unknown transform output")
        require(not set(self.transforms) & self.interactions.keys(), "ambiguous research node")
        artifacts = {a.spec.transform_spec_id: a for a in v.artifacts}
        require(len(artifacts) == len(v.artifacts), "duplicate transform artifacts")
        used_artifacts, prefix = set(), []
        dependencies = {fid: set(p.values()) & self.nodes.keys() for fid, p in v.graph.input_bindings.items()}
        for rid, regime in self.regimes.items():
            require(regime.causality_class == "CAUSAL_ONLINE", "ex-post regime prohibited in executable research")
            require(regime.input_feature_id in self.nodes, "unknown regime input")
            require(self.nodes[regime.input_feature_id][0].output_instrument == regime.scope, "regime scope mismatch")
            dependencies[rid] = {regime.input_feature_id}
        if v.regime_condition:
            require(v.regime_condition.regime_runtime_id in self.regimes, "unknown policy regime")
            require(set(v.regime_condition.accepted_labels) <= set(self.regimes[v.regime_condition.regime_runtime_id].regime["labels"]), "unknown regime label")
        for fid in order:
            binding, _ = self.nodes[fid]
            derived = fid in self.transforms or fid in self.interactions
            require((binding.implementation.code_reference == "alpha/search/transforms.py") == derived,
                    "M6 evaluator must have an explicit transform or InteractionSpec")
            ordinary = not derived
            if derived:
                op = json.loads(binding.operation)
                ports = tuple(f"input{n}" for n in range(len(op["input_feature_ids"])))
                require(tuple(v.graph.input_bindings[fid][p] for p in ports) == tuple(op["input_feature_ids"]), "ordered input binding mismatch")
                require(all(dep in self.nodes for dep in op["input_feature_ids"]), "research nodes require factors")
                require(binding.trigger == "ON_COHORT", "M6 companion requires completed cohorts")
                if fid in self.transforms:
                    spec = self.transforms[fid]
                    validate_transform(spec)
                    require(op["kind"] == "TRANSFORM" and TransformSpec.from_record(op["spec"]) == spec and
                            tuple(op["input_feature_ids"]) == spec.input_feature_ids and binding.quality_policy == spec.quality_policy,
                            "transform recipe mismatch")
                    artifact = artifacts.get(spec.transform_spec_id)
                    if spec.fitting_mode == "TRAIN_FITTED":
                        require(artifact is not None and op["artifact"] == artifact.apply_record(), "frozen artifact missing/mismatch")
                        validate_artifact(artifact)
                        require(artifact.runtime_code == runtime_code() and v.anchor > artifact.information_cutoff,
                                "OOS starts before fit cutoff or artifact code differs")
                        used_artifacts.add(spec.transform_spec_id)
                    else: require(op["artifact"] is None, "unexpected fitted artifact")
                    ordinary = spec.fitting_mode != "CAUSAL_STATEFUL" and not any(spec.lag_us)
                else:
                    interaction = self.interactions[fid]
                    require(op["kind"] == "INTERACTION" and interaction.family == op["family"] and
                            canonical_sha256(interaction.parameters) == canonical_sha256(op["parameters"]) and interaction.feature == binding.feature and
                            interaction.input_sources == ports, "interaction recipe mismatch")
                    require(interaction.family in INTERACTIONS and len(ports) == 2, "unsupported interaction")
                    params = interaction.parameters
                    require(set(params) == {"lag_us", "regime_runtime_id", "accepted_labels"}, "complete interaction parameters required")
                    require(len(params["lag_us"]) == 2 and all(type(n) is int and n >= 0 for n in params["lag_us"]), "invalid interaction lag")
                    require(interaction.family == "LEAD_LAG" or not any(params["lag_us"]), "lag requires LEAD_LAG family")
                    if interaction.family == "CONDITIONAL":
                        rid = params["regime_runtime_id"]
                        require(rid in self.regimes and bool(params["accepted_labels"]), "invalid conditional regime dependency")
                        require(set(params["accepted_labels"]) <= set(self.regimes[rid].regime["labels"]), "unknown conditional label")
                        dependencies[fid].add(rid)
                    else: require(params["regime_runtime_id"] is None and params["accepted_labels"] is None, "inactive regime must be null")
                    left, right = [self.nodes[d][0].output_instrument for d in op["input_feature_ids"]]
                    if interaction.family == "CROSS_VENUE":
                        require(left.symbol == right.symbol and left.venue != right.venue, "cross-venue scope mismatch")
                    if interaction.family == "CROSS_ASSET":
                        require(left.symbol != right.symbol, "cross-asset scope mismatch")
            if ordinary and dependencies[fid] <= set(prefix): prefix.append(fid)
            elif not ordinary or fid not in prefix:
                require(all(d in self.nodes for d in v.graph.input_bindings[fid].values()), "companion nodes cannot directly read facts")
        require(used_artifacts == set(artifacts), "unused fitted artifact")
        require(bool(prefix), "M6 requires an M5 factual prefix")
        self.order = _order(dependencies)
        self.prefix = tuple(prefix)
        bindings = [self.nodes[fid][0] for fid in prefix]
        ports = {fid: v.graph.input_bindings[fid] for fid in prefix}
        source_ids = {d for p in ports.values() for d in p.values() if d in self.sources}
        self.base_graph = FactorGraphSpec(1, "1", FeatureSetSpec(1, "m6-factual-prefix", "1",
            tuple(b.feature for b in bindings), tuple(b.implementation for b in bindings)), ports,
            tuple(sorted(source_ids)), tuple(prefix), {fid: v.graph.implementation_sha256[fid] for fid in prefix}, v.anchor)
        self.registry = registry
        self.compiled_id = semantic_id("compiled-search-variant", dict(variant=v.search_variant_id,
            graph=v.graph.factor_graph_id, prefix=self.base_graph.factor_graph_id, order=self.order,
            runtime_code=runtime_code()))


class ResearchRuntime:
    def __init__(self, compiled, *, replay_input_id, cache=None):
        self.compiled, self.variant = compiled, compiled.variant
        self.base = FactorDagEngine(compiled.base_graph, compiled.registry,
            [s for s in compiled.sources.values() if s.fact_source_id in compiled.base_graph.factual_source_ids],
            anchor=self.variant.anchor, replay_input_id=replay_input_id, cache=cache,
            max_observations=self.variant.max_observations)
        self.reset()

    def reset(self):
        self.base.reset()
        self.current_time = None
        self.history, self.regime_history, self.regime_state = {}, {}, {}
        self.observations, self.regime_observations, self.pending, self.decisions = [], [], [], []
        self.evaluations, self.last_accepted = 0, None

    def _publish(self, observation):
        if isinstance(observation, RegimeObservation):
            self.regime_history.setdefault(observation.regime_runtime_id, []).append(observation)
            self.regime_observations.append(observation)
        else:
            rows = self.history.setdefault(observation.feature_id, [])
            require(len(rows) < self.variant.max_history, "factor history capacity exceeded")
            rows.append(observation)
            self.observations.append(observation)

    def _flush(self):
        due = sorted([o for o in self.pending if o.available_time <= self.current_time], key=lambda o: (o.available_time, o.evaluation_time, getattr(o, o._id_field)))
        self.pending = [o for o in self.pending if o.available_time > self.current_time]
        for observation in due: self._publish(observation)

    def _last(self, fid, cutoff):
        rows = [o for o in self.history.get(fid, ()) if o.available_time <= cutoff]
        if not rows: return None
        boundary = max(o.available_time for o in rows)
        candidates = [o for o in rows if o.available_time == boundary]
        require(len(candidates) == 1, "ambiguous simultaneous factor publications")
        return candidates[0]

    def _regime(self, rid):
        rows = self.regime_history.get(rid, ())
        if not rows: return None
        latest = rows[-1]
        latest.require_online(self.current_time)
        spec = self.compiled.regimes[rid]
        if latest.source_age_time is None or time(self.current_time) - time(latest.source_age_time) > timedelta(microseconds=spec.max_age_us):
            return None
        return latest

    def _classify(self, spec):
        source = self._last(spec.input_feature_id, self.current_time)
        missing = "UPSTREAM_MISSING" if source is None else source.missing_reason
        if source is not None and (source.source_age_time is None or time(self.current_time) - time(source.source_age_time) > timedelta(microseconds=spec.max_age_us)):
            missing = "STALE_INPUT"
        if source is not None and (source.quality == "INVALID" or spec.quality_policy == "HEALTHY_ONLY" and source.quality != "HEALTHY"):
            missing = "QUALITY_REJECTED"
        prior, changed = self.regime_state.get(spec.regime_runtime_id, (None, None))
        label = None
        if missing == "AVAILABLE":
            low, high = spec.regime["labels"]
            previous = prior.label if prior and prior.label is not None else low
            label = high if source.value >= spec.high_threshold else low if source.value <= spec.low_threshold else previous
            if changed and label != previous and time(self.current_time) - time(changed) < timedelta(microseconds=spec.minimum_duration_us):
                label = previous
            if label != previous or changed is None: changed = self.current_time
        observation = RegimeObservation(regime_spec_id=spec.regime["regime_spec_id"], regime_runtime_id=spec.regime_runtime_id,
            causality_class=spec.causality_class, evaluation_time=self.current_time, available_time=shifted(self.current_time, spec.delay_us),
            scope=spec.scope, label=label, score=source.value if source else None,
            source_factor_observation_ids=(source.factor_observation_id,) if source else (),
            source_age_time=source.source_age_time if source else None,
            previous_regime_observation_id=prior.regime_observation_id if prior else None,
            quality=quality([source.quality if source else "INVALID", prior.quality] if prior and label is not None and prior.label == label
                            else [source.quality if source else "INVALID"]), missing_reason=missing)
        self.regime_state[spec.regime_runtime_id] = (observation, changed)
        return observation

    def _factor(self, fid):
        binding, evaluator = self.compiled.nodes[fid]
        spec = self.compiled.transforms.get(fid)
        interaction = self.compiled.interactions.get(fid)
        ports = tuple(p.source for p in binding.feature.inputs)
        lags = spec.lag_us if spec else interaction.parameters["lag_us"] if interaction else (0,) * len(ports)
        chosen, missing = [], "AVAILABLE"
        for port, lag in zip(ports, lags):
            dep = self.variant.graph.input_bindings[fid][port]
            cutoff = shifted(self.current_time, -lag)
            latest = self._last(dep, cutoff)
            rows = [latest] if latest else []
            if spec and spec.fitting_mode == "CAUSAL_STATEFUL":
                rows = [o for o in self.history.get(dep, ()) if o.available_time <= cutoff]
                if spec.window_kind == "TIME":
                    rows = [o for o in rows if o.available_time > shifted(cutoff, -spec.window_size)]
                    ready = cutoff >= shifted(self.variant.anchor, spec.window_size)
                else:
                    ready = len(rows) >= spec.window_size
                    rows = rows[-spec.window_size:]
                require(len(rows) <= spec.max_events, "transform window capacity exceeded")
                if not ready or len(rows) < spec.min_events: missing = "INSUFFICIENT_HISTORY"
            if not rows: missing = "UPSTREAM_MISSING"
            for row in rows:
                require(row.available_time <= cutoff, "future factor input")
                if row.missing_reason != "AVAILABLE": missing = "UPSTREAM_MISSING"
                if row.quality == "INVALID" or binding.quality_policy == "HEALTHY_ONLY" and row.quality != "HEALTHY": missing = "QUALITY_REJECTED"
                if row.source_age_time is None or time(self.current_time) - time(row.source_age_time) > timedelta(microseconds=binding.max_age_us[port]): missing = "STALE_INPUT"
            chosen.append(rows)
        lineage = dict(transform_spec_id=spec.transform_spec_id if spec else None,
            interaction_id=interaction.interaction_id if interaction else None,
            artifact_ids=[a.transform_artifact_id for a in self.variant.artifacts if spec and a.spec == spec], regime_observation_id=None)
        regime = None
        if interaction and interaction.family == "CONDITIONAL":
            regime = self._regime(interaction.parameters["regime_runtime_id"])
            lineage["regime_observation_id"] = regime.regime_observation_id if regime else None
            if regime is None or regime.missing_reason != "AVAILABLE": missing = "UPSTREAM_MISSING"
            elif regime.quality == "INVALID" or binding.quality_policy == "HEALTHY_ONLY" and regime.quality != "HEALTHY": missing = "QUALITY_REJECTED"
            elif regime.label not in interaction.parameters["accepted_labels"]: missing = "UNDEFINED"
        rows = [o for group in chosen for o in group]
        inputs = {p: FactorInput(value=group[-1].value if group else None) for p, group in zip(ports, chosen)}
        value = None
        if missing == "AVAILABLE":
            result = evaluator(HistoryContext(fid, self.current_time, binding.operation,
                spec.window_size / 1e6 if spec and spec.window_kind == "TIME" else 0, inputs,
                tuple(rows) if spec and spec.fitting_mode == "CAUSAL_STATEFUL" else ()))
            value, missing = result.value, result.missing_reason
        starts = [o.source_time_start for o in rows if o.source_time_start]
        ends = [o.source_time_end for o in rows if o.source_time_end]
        ages = [o.source_age_time for o in rows if o.source_age_time]
        return ResearchFactorObservation(1, "M6", fid, binding.implementation.implementation_id,
            binding.binding_id, self.variant.graph.factor_graph_id, self.current_time, shifted(self.current_time, binding.delay_us),
            binding.output_instrument, value, tuple(i for o in rows for i in o.source_factual_ids),
            tuple(i for o in rows for i in o.source_event_ids), tuple(o.factor_observation_id for o in rows),
            {p: max(o.available_time for o in g) for p, g in zip(ports, chosen) if g},
            min(starts, default=None), max(ends, default=None), min(ages, default=None), quality([o.quality for o in rows] + ([regime.quality] if regime else [])),
            tuple(r for o in rows for r in o.quality_reasons), missing,
            research_lineage=lineage, ordered_input_observation_ids=tuple(tuple(o.factor_observation_id for o in g) for g in chosen))

    def _eligibility(self, observation):
        data, sample, condition = self.variant.data_policy, self.variant.sample_policy, self.variant.regime_condition
        reasons = []
        now = time(self.current_time)
        if observation.available_time > self.current_time: reasons.append("UNAVAILABLE")
        if observation.missing_reason != "AVAILABLE": reasons.append(observation.missing_reason)
        if observation.quality == "INVALID" or data.healthy_only and observation.quality != "HEALTHY": reasons.append("QUALITY")
        if observation.source_age_time is None or now - time(observation.source_age_time) > timedelta(microseconds=data.max_age_us): reasons.append("MAX_AGE")
        if now - time(self.variant.anchor) < timedelta(microseconds=sample.minimum_history_us): reasons.append("MINIMUM_HISTORY")
        if self.last_accepted and now - time(self.last_accepted) < timedelta(microseconds=sample.minimum_spacing_us): reasons.append("SPACING")
        contract = PurgeEmbargoContract(sample.horizon_seconds, sample.embargo_seconds)
        if sample.split == "TRAIN":
            if contract.outcome_window_end(self.current_time) >= time(sample.boundary) - timedelta(seconds=sample.embargo_seconds): reasons.append("PURGE_EMBARGO")
        elif self.current_time < sample.boundary: reasons.append("BEFORE_EVALUATION")
        regime = self._regime(condition.regime_runtime_id) if condition else None
        if condition and (regime is None or regime.missing_reason != "AVAILABLE" or regime.label not in condition.accepted_labels): reasons.append("REGIME_CONDITION")
        if regime and (regime.quality == "INVALID" or data.healthy_only and regime.quality != "HEALTHY"): reasons.append("REGIME_QUALITY")
        reasons = sorted(set(reasons))
        if not reasons: self.last_accepted = self.current_time
        record = dict(observation_id=observation.factor_observation_id, consumer_time=self.current_time,
            data_policy_id=data.data_policy_id, sample_policy_id=sample.sample_policy_id,
            regime_condition_id=condition.regime_condition_id if condition else None,
            regime_observation_id=regime.regime_observation_id if regime else None, accepted=not reasons, reasons=reasons)
        record["eligibility_id"] = semantic_id("research-eligibility", record)
        self.decisions.append(record)

    def evaluate(self, cohort, market):
        self.current_time = timestamp(cohort.simulation_time)
        first = len(self.observations)
        for observation in self.base.evaluate(cohort, market): self._publish(observation)
        self._flush()
        for node in self.compiled.order:
            if node in self.compiled.prefix: continue
            require(self.evaluations < self.variant.max_observations, "research observation capacity exceeded")
            self.evaluations += 1
            observation = self._classify(self.compiled.regimes[node]) if node in self.compiled.regimes else self._factor(node)
            self.pending.append(observation)
            self._flush()
        for observation in self.observations[first:]:
            if observation.feature_id == self.variant.output_feature_id: self._eligibility(observation)

    def filter_audit(self):
        return dict(before=len(self.decisions), accepted=sum(d["accepted"] for d in self.decisions),
            rejected=sum(not d["accepted"] for d in self.decisions),
            reason_counts=dict(sorted(Counter(r for d in self.decisions for r in d["reasons"]).items())),
            data_policy_id=self.variant.data_policy.data_policy_id, sample_policy_id=self.variant.sample_policy.sample_policy_id,
            regime_condition_id=self.variant.regime_condition.regime_condition_id if self.variant.regime_condition else None,
            decisions=self.decisions)

    def checkpoint(self):
        state = dict(base=self.base.checkpoint().to_record(),
            observations=[o.factor_observation_id for o in self.observations],
            regimes=[o.regime_observation_id for o in self.regime_observations],
            pending=[getattr(o, o._id_field) for o in self.pending],
            regime_state={k: [o.regime_observation_id, at] for k, (o, at) in self.regime_state.items()},
            decisions=self.decisions, last_accepted=self.last_accepted, evaluations=self.evaluations)
        return dict(compiled_id=self.compiled.compiled_id, simulation_time=self.current_time, state_sha256=canonical_sha256(state))


class ResearchObserver:
    def __init__(self, runtime, *, resume_boundary=None):
        self.runtime, self.resume_boundary = runtime, resume_boundary
        require(resume_boundary is None or resume_boundary["compiled_id"] == runtime.compiled.compiled_id, "research checkpoint variant mismatch")

    def describe(self):
        return dict(strategy_id="synthetic-research-observer", strategy_version="1",
                    parameters={"compiled_id": self.runtime.compiled.compiled_id})

    def reset(self, context):
        self.runtime.reset()
        self.verified = self.resume_boundary is None

    def on_cohort(self, cohort, market, portfolio):
        self.runtime.evaluate(cohort, market)
        if not self.verified and self.runtime.current_time >= self.resume_boundary["simulation_time"]:
            require(self.runtime.checkpoint() == self.resume_boundary, "research checkpoint replay diverged")
            self.verified = True
        return ()
