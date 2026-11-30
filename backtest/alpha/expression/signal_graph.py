"""Small closed signal DAG. No portfolio, decision, risk or execution inputs."""
from __future__ import annotations

import math
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Mapping

from backtest.alpha.architecture import _order
from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.search.contracts import RegimeObservation, RegimeRuntimeSpec, require
from backtest.alpha.search.runtime import shifted
from backtest.factors.contracts import integer
from backtest.factors.engine import quality
from backtest.replay.contracts import timestamp
from .contracts import (MAX_OBSERVATIONS, RawAlphaObservation, RawAlphaSpec, SignalObservation, UNITS, finite)

OPERATIONS = {"IDENTITY": set(), "FIXED_SCALE": {"scale"}, "CLIP": {"lower", "upper"},
    "DEADBAND": {"threshold"}, "SIGN": set(), "CONFIDENCE_GATE": {"threshold"},
    "PERSISTENCE_GATE": {"publications"}, "SMOOTH_CAUSAL": {"publications"},
    "REGIME_GATE": {"regime_runtime_id", "accepted_labels"}, "CONFLICT": set()}


@dataclass(frozen=True, kw_only=True)
class ConflictPolicySpec(_Record):
    mode: str = "KEEP_SEPARATE"
    schema_version: int = 1
    version: str = "1"
    conflict_policy_id: str = ""
    _id_field = "conflict_policy_id"
    _prefix = "conflict-policy"

    def __post_init__(self):
        require(self.mode in {"KEEP_SEPARATE", "ABSTAIN_ON_CONFLICT", "REQUIRE_AGREEMENT"}, "unsupported conflict policy")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class SignalNodeSpec(_Record):
    name: str
    operation: str
    inputs: tuple[str, ...]
    representation: str
    units: str
    parameters: Mapping = field(default_factory=dict)
    delay_us: int = 0
    max_age_us: int = 1000000
    signal_node_id: str = ""
    schema_version: int = 1
    version: str = "1"
    _id_field = "signal_node_id"
    _prefix = "signal-node"

    def __post_init__(self):
        require(isinstance(self.name, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", self.name), "invalid node name")
        require(self.operation in OPERATIONS and set(self.parameters) == OPERATIONS[self.operation], "unregistered operation/hidden parameters")
        object.__setattr__(self, "inputs", tuple(self.inputs))
        require(0 < len(self.inputs) <= 16 and len(set(self.inputs)) == len(self.inputs), "signal input capacity/duplicates")
        require(len(self.inputs) >= 2 if self.operation == "CONFLICT" else len(self.inputs) == 1, "signal operation arity")
        require(self.representation in UNITS and self.units in UNITS[self.representation], "unknown signal representation/units")
        for name in ("delay_us", "max_age_us"):
            integer(getattr(self, name), name)
        p = self.parameters
        if self.operation != "REGIME_GATE":
            require(all(finite(v) for v in p.values()), "finite signal parameters required")
        if self.operation == "CLIP":
            require(p["lower"] <= p["upper"], "clip bounds reversed")
        if self.operation in {"CONFIDENCE_GATE", "DEADBAND"}:
            require(p["threshold"] >= 0 and (self.operation != "CONFIDENCE_GATE" or p["threshold"] <= 1), "invalid gate threshold")
        if self.operation in {"SMOOTH_CAUSAL", "PERSISTENCE_GATE"}:
            require(type(p["publications"]) is int and 1 <= p["publications"] <= 256, "bounded signal history required")
        object.__setattr__(self, "parameters", _mapping(p, "signal parameters", empty=True))
        self._finish()


@dataclass(frozen=True, kw_only=True)
class SignalGraphSpec(_Record):
    raw_alpha_specs: tuple[RawAlphaSpec, ...]
    nodes: tuple[SignalNodeSpec, ...]
    output_names: tuple[str, ...]
    conflict_policy: ConflictPolicySpec = field(default_factory=ConflictPolicySpec)
    regimes: tuple[RegimeRuntimeSpec, ...] = ()
    max_observations: int = MAX_OBSERVATIONS
    schema_version: int = 1
    version: str = "1"
    signal_graph_id: str = ""
    _id_field = "signal_graph_id"
    _prefix = "signal-graph"

    def __post_init__(self):
        for name, cls, key in (("raw_alpha_specs", RawAlphaSpec, "raw_alpha_spec_id"), ("nodes", SignalNodeSpec, "name"), ("regimes", RegimeRuntimeSpec, "regime_runtime_id")):
            values = tuple(sorted((_as(v, cls, name) for v in getattr(self, name)), key=lambda v: getattr(v, key)))
            require(len({getattr(v, key) for v in values}) == len(values), "duplicate graph member")
            object.__setattr__(self, name, values)
        object.__setattr__(self, "conflict_policy", _as(self.conflict_policy, ConflictPolicySpec, "conflict policy"))
        object.__setattr__(self, "output_names", tuple(sorted(set(self.output_names))))
        require(1 <= len(self.raw_alpha_specs) <= 16 and 1 <= len(self.nodes) <= 64 and len(self.regimes) <= 16, "signal graph capacity")
        integer(self.max_observations, "signal observations", 1)
        require(self.max_observations <= MAX_OBSERVATIONS, "signal observation capacity")
        self.semantics()
        self._finish()

    def topological_order(self):
        nodes = {n.name: n for n in self.nodes}
        raw = {a.raw_alpha_spec_id for a in self.raw_alpha_specs}
        require(all(set(n.inputs) <= set(nodes) | raw for n in self.nodes), "unknown/hidden signal source")
        return _order({n.name: set(n.inputs) & nodes.keys() for n in self.nodes})

    def semantics(self):
        nodes = {n.name: n for n in self.nodes}
        meta = {a.raw_alpha_spec_id: (a.economic_target, a.units, a.horizon_seconds, a.instrument) for a in self.raw_alpha_specs}
        depths = dict.fromkeys(meta, 0)
        regimes = {r.regime_runtime_id: r for r in self.regimes}
        require(all(r.causality_class == "CAUSAL_ONLINE" for r in self.regimes), "ex-post regime prohibited in signal graph")
        used_regimes = set()
        for name in self.topological_order():
            n = nodes[name]
            sources = [meta[i] for i in n.inputs]
            rep, units, horizon, owner = sources[0]
            require(all(s == sources[0] for s in sources), "cross-horizon/scope/representation combination prohibited")
            if n.operation == "SIGN":
                require((n.representation, n.units) == ("DIRECTION", "DIRECTION") and rep in {"EXPECTED_RETURN", "SCORE", "DIRECTION"}, "SIGN requires explicit direction conversion")
            elif n.operation == "FIXED_SCALE":
                require((n.representation, n.units) == (rep, units) or (n.representation, n.units) == ("SCORE", "SCORE"), "scaling representation conversion must be explicit")
                require(rep not in {"DIRECTION", "PROBABILITY"}, "scale unsupported for categorical/probability semantics")
            else:
                require((n.representation, n.units) == (rep, units), "undeclared signal representation change")
            if n.operation == "CONFLICT":
                require(rep == "DIRECTION" and self.conflict_policy.mode != "KEEP_SEPARATE", "explicit directional conflict policy required")
            if n.operation == "SMOOTH_CAUSAL":
                require(rep in {"EXPECTED_RETURN", "SCORE"}, "smoothing requires continuous representation")
            if n.operation == "REGIME_GATE":
                rid, labels = n.parameters["regime_runtime_id"], n.parameters["accepted_labels"]
                require(rid in regimes and bool(labels) and set(labels) <= set(regimes[rid].regime["labels"]) and regimes[rid].scope == owner, "regime gate scope/labels mismatch")
                used_regimes.add(rid)
            meta[name] = (n.representation, n.units, horizon, owner)
            depths[name] = 1 + max(depths[i] for i in n.inputs)
        require(max(depths.values()) <= 32 and self.output_names and set(self.output_names) <= nodes.keys(), "graph depth/output membership")
        require(used_regimes == set(regimes), "unused/hidden regime dependency")
        used_raw = {i for n in self.nodes for i in n.inputs if i not in nodes}
        require(used_raw == {a.raw_alpha_spec_id for a in self.raw_alpha_specs}, "unused raw alpha channel")
        return meta


class SignalRuntime:
    def __init__(self, graph):
        self.graph = SignalGraphSpec.from_record(graph.to_record())
        self.meta = self.graph.semantics()
        self.nodes = {n.name: n for n in self.graph.nodes}
        self.raw = {a.raw_alpha_spec_id: a for a in self.graph.raw_alpha_specs}
        self.regimes = {r.regime_runtime_id: r for r in self.graph.regimes}
        self.capacity = {key: max([1] + [n.parameters.get("publications", 1) for n in self.graph.nodes if key in n.inputs]) for key in self.meta}
        self.reset()

    def reset(self):
        self.current_time = None
        self.history = {key: deque(maxlen=size) for key, size in self.capacity.items()}
        self.regime_latest, self.seen, self.pending, self.observations = {}, set(), [], []
        self.evaluations = 0

    def _publish(self, key, row):
        oid = getattr(row, row._id_field)
        require(oid not in self.seen, "duplicate signal source publication")
        history = self.history[key]
        require(not history or history[-1].available_time < row.available_time, "ambiguous/regressing same-time channel publications")
        require(len(self.seen) < 2 * self.graph.max_observations, "signal source capacity")
        self.seen.add(oid)
        history.append(row)

    def _flush(self):
        due = sorted((r for r in self.pending if r[1].available_time <= self.current_time), key=lambda r: (r[1].available_time, r[0]))
        self.pending = [r for r in self.pending if r[1].available_time > self.current_time]
        for name, row in due:
            self._publish(name, row)
            self.observations.append(row)

    def evaluate(self, *, evaluation_time, raw_alphas=(), regimes=()):
        at = timestamp(evaluation_time)
        require(self.current_time is None or at > self.current_time, "signal cohorts must advance strictly")
        self.current_time = at
        first = len(self.observations)
        for original in sorted(raw_alphas, key=lambda o: (o.available_time, o.raw_alpha_spec_id)):
            row = RawAlphaObservation.from_record(original.to_record())
            require(row.raw_alpha_spec_id in self.raw and row.available_time <= at, "unknown/future raw alpha")
            spec = self.raw[row.raw_alpha_spec_id]
            require((row.units, row.horizon_seconds, row.instrument) == (spec.units, spec.horizon_seconds, spec.instrument), "raw alpha channel substitution")
            self._publish(row.raw_alpha_spec_id, row)
        for original in sorted(regimes, key=lambda o: (o.available_time, o.regime_runtime_id)):
            row = RegimeObservation.from_record(original.to_record())
            row.require_online(at)
            require(row.regime_runtime_id in self.regimes, "hidden signal regime")
            spec = self.regimes[row.regime_runtime_id]
            require(row.scope == spec.scope and row.regime_spec_id == spec.regime["regime_spec_id"], "regime scope substitution")
            prior = self.regime_latest.get(row.regime_runtime_id)
            require(prior is None or prior.available_time < row.available_time, "ambiguous regime publication")
            self.regime_latest[row.regime_runtime_id] = row
        self._flush()
        for name in self.graph.topological_order():
            n = self.nodes[name]
            require(self.evaluations < self.graph.max_observations, "signal evaluation capacity")
            self.evaluations += 1
            count = n.parameters.get("publications", 1)
            groups = [list(self.history[i])[-count:] for i in n.inputs]
            rows = [r for group in groups for r in group]
            missing = "UPSTREAM_MISSING" if any(not g for g in groups) else "WARMUP" if any(len(g) < count for g in groups) else "AVAILABLE"
            if any(r.value is None for r in rows):
                missing = "UPSTREAM_MISSING"
            if any(shifted(r.available_time, n.max_age_us) < at for r in rows):
                missing = "STALE_INPUT"
            confidence = min(r.confidence for r in rows) if rows and all(r.confidence is not None for r in rows) else None
            value, regime = None, None
            if n.operation == "REGIME_GATE":
                spec = self.regimes[n.parameters["regime_runtime_id"]]
                regime = self.regime_latest.get(spec.regime_runtime_id)
                if regime is None or regime.missing_reason != "AVAILABLE":
                    missing = "UPSTREAM_MISSING"
                elif regime.source_age_time is None or shifted(regime.source_age_time, spec.max_age_us) < at:
                    missing = "STALE_INPUT"
                elif regime.quality == "INVALID" or spec.quality_policy == "HEALTHY_ONLY" and regime.quality != "HEALTHY":
                    missing = "QUALITY_REJECTED"
                elif regime.label not in n.parameters["accepted_labels"]:
                    missing = "GATED"
            if missing == "AVAILABLE":
                value = rows[-1].value
                op, p = n.operation, n.parameters
                if op == "FIXED_SCALE": value *= p["scale"]
                elif op == "CLIP": value = min(p["upper"], max(p["lower"], value))
                elif op == "DEADBAND": value = 0.0 if abs(value) <= p["threshold"] else value
                elif op == "SIGN": value = (value > 0) - (value < 0)
                elif op == "CONFIDENCE_GATE":
                    if confidence is None: missing = "CONFIDENCE_UNAVAILABLE"
                    elif confidence < p["threshold"]: missing = "GATED"
                elif op == "PERSISTENCE_GATE":
                    if len({(r.value > 0) - (r.value < 0) for r in rows}) != 1: missing = "GATED"
                elif op == "SMOOTH_CAUSAL":
                    try: value = math.fsum(r.value / len(rows) for r in rows)
                    except (OverflowError, ValueError): missing = "UNDEFINED"
                elif op == "CONFLICT":
                    values = {r.value for r in rows}
                    # Both policies require exact same-horizon direction agreement in V1.
                    if len(values) != 1: missing = "CONFLICT"
                if not finite(value): missing = "UNDEFINED"
            rep, units, horizon, owner = self.meta[name]
            raw_ids = {r.raw_alpha_observation_id for r in rows if isinstance(r, RawAlphaObservation)} | {i for r in rows if isinstance(r, SignalObservation) for i in r.source_raw_alpha_ids}
            result = SignalObservation(signal_node_id=n.signal_node_id, signal_graph_id=self.graph.signal_graph_id,
                evaluation_time=at, available_time=shifted(at, n.delay_us), instrument=owner, horizon_seconds=horizon,
                representation=rep, units=units, value=value if missing == "AVAILABLE" else None, confidence=confidence,
                source_raw_alpha_ids=tuple(raw_ids), source_signal_ids=tuple(r.signal_observation_id for r in rows if isinstance(r, SignalObservation)),
                regime_observation_ids=(regime.regime_observation_id,) if regime else (),
                quality=quality([r.quality for r in rows] + ([regime.quality] if regime else [])), missing_reason=missing)
            self.pending.append((name, result))
            self._flush()
        return tuple(self.observations[first:])
