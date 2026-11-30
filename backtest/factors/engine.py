"""Causal companion to M3. No source readers, execution orders or learned state."""
from __future__ import annotations

import heapq
from dataclasses import replace
from datetime import timedelta
from types import MappingProxyType

from backtest.discovery.identity import canonical_sha256, semantic_id
from backtest.discovery.validation import DiscoveryValidationError, utc_datetime
from backtest.replay.contracts import ExactL2Fact, timestamp
from .cache import FactorCacheKey
from .contracts import (FactorCheckpoint, FactorExecutionContext, FactorInput, FactorObservation,
                        FactorValue, integer, texts)


def time(value):
    return utc_datetime(value, field="factor time")


def quality(values):
    return max(values, key={"HEALTHY": 0, "DEGRADED": 1, "INVALID": 2}.__getitem__, default="HEALTHY")


def event_kind(event):
    if event.kind == "REFERENCE_PRICE":
        return event.kind + ":" + event.fact.payload.reference_type.value
    return event.kind


def from_events(events, **kwargs):
    times = [e.available_time for e in events]
    return FactorInput(factual_ids=texts(e.factual_id for e in events),
        event_ids=texts(e.event_id for e in events), available_time=max(times, default=None),
        source_start=min(times, default=None), source_end=max(times, default=None),
        quality=quality(e.quality.value for e in events),
        reasons=texts(r for e in events for r in e.quality_reasons), **kwargs)


class FactorDagEngine:
    def __init__(self, graph, registry, sources, *, anchor, replay_input_id,
                 cache=None, max_observations=100000, max_book_events=10000):
        self.order, self.nodes, self.sources = registry.resolve_graph(graph, sources)
        if len(self.nodes) > 256 or any(len(f.inputs) > 32 for f in graph.feature_set.features):
            raise DiscoveryValidationError("V1 graph capacity exceeded")
        self.graph, self.anchor = graph, timestamp(anchor)
        self.replay_input_id, self.cache = replay_input_id, cache
        for name, value in (("max_observations", max_observations), ("max_book_events", max_book_events)):
            integer(value, name, 1)
        self.max_observations, self.max_book_events = max_observations, max_book_events
        self.execution_contract = MappingProxyType(dict(graph=graph.factor_graph_id,
            bindings=tuple(sorted(b.binding_id for b, _ in self.nodes.values())),
            anchor=self.anchor, max_observations=max_observations, max_book_events=max_book_events))
        self.execution_id = semantic_id("factor-execution", self.execution_contract)
        self.reset()

    def reset(self):
        self.current_time = None
        self._windows, self._facts, self._books, self._latest = {}, {}, {}, {}
        self._pending, self._published = [], []
        self.evaluation_count = 0

    @property
    def observations(self):
        """Only publications visible at the last completed callback."""
        return tuple(self._published)

    @property
    def state_sizes(self):
        return dict(window_events=sum(len(v) for v in self._windows.values()),
            book_events=sum(len(v) for v in self._books.values()),
            latest_fact_events=sum(len(v) for v in self._facts.values()),
            pending=len(self._pending), published=len(self._published))

    def checkpoint(self):
        if self.current_time is None:
            raise DiscoveryValidationError("no factor replay boundary")
        state = dict(evaluations=self.evaluation_count,
            windows=[[list(k), [e.event_id for e in v]] for k, v in sorted(self._windows.items())],
            facts=[[i.to_record(), kind, [e.event_id for e in v]] for (i, kind), v in sorted(self._facts.items())],
            books=[[i.to_record(), [e.event_id for e in v]] for i, v in sorted(self._books.items())],
            latest={fid: o.factor_observation_id for fid, o in self._latest.items()},
            pending=sorted(o.factor_observation_id for _, _, o in self._pending),
            published=[o.factor_observation_id for o in self._published])
        return FactorCheckpoint(1, "1", self.execution_id, self.current_time, canonical_sha256(state))

    def _ingest(self, cohort):
        relevant = {(s.instrument, s.kind) for s in self.sources.values()}
        groups = {}
        for event in sorted(cohort.events, key=lambda e: e.event_id):
            if event.available_time != self.current_time:
                raise DiscoveryValidationError("event outside completed cohort")
            kind = event_kind(event)
            if (event.instrument, kind) in relevant:
                groups.setdefault((event.instrument, kind), []).append(event)
            if (event.instrument, "BOOK") in relevant and (isinstance(event.fact, ExactL2Fact) or kind.startswith("ORDER_BOOK")):
                items = self._books.setdefault(event.instrument, [])
                if len(items) >= self.max_book_events:
                    raise DiscoveryValidationError("book provenance capacity exceeded; replay a bounded anchor")
                items.append(event)
        self._facts.update(groups)
        if any(len(v) > 10000 for v in groups.values()):
            raise DiscoveryValidationError("latest factual provenance capacity exceeded")
        for fid, (binding, _) in self.nodes.items():
            for port, target in self.graph.input_bindings[fid].items():
                source = self.sources.get(target)
                if source is None or source.field != "trades":
                    continue
                key = (fid, port)
                rows = self._windows.setdefault(key, [])
                rows.extend(groups.get((source.instrument, "TRADE"), ()))
                rows.sort(key=lambda e: (e.available_time, e.event_id))
                if binding.window_kind == "TIME":
                    cutoff = timestamp(time(self.current_time) - timedelta(microseconds=binding.window_size))
                    rows[:] = [e for e in rows if e.available_time > cutoff]
                elif len(rows) > binding.window_size:
                    # Retain the entire boundary cohort. A hash order must never
                    # decide which unordered same-time trade enters a count window.
                    boundary = rows[-binding.window_size].available_time
                    rows[:] = [e for e in rows if e.available_time >= boundary]
                if len(rows) > binding.max_window_events:
                    raise DiscoveryValidationError("factor window capacity exceeded")

    def _window(self, fid, port, binding):
        rows = self._windows[(fid, port)]
        if binding.window_kind == "TIME":
            ready = time(self.current_time) - time(self.anchor) >= timedelta(microseconds=binding.window_size)
        else:
            ready = len(rows) >= binding.window_size
            if len(rows) > binding.window_size:
                boundary = rows[-binding.window_size].available_time
                tied = [e for e in rows if e.available_time == boundary]
                ordinals = [e.ordinal for e in tied]
                if len({e.order_scope for e in tied}) != 1 or None in ordinals or len(set(ordinals)) != len(ordinals):
                    return from_events(rows, missing="UNDEFINED")
                ordered = sorted(rows, key=lambda e: (e.available_time, e.ordinal if e.ordinal is not None else -1, e.event_id))
                rows = ordered[-binding.window_size:]
        ready = ready and len(rows) >= binding.min_events
        return from_events(rows, trades=tuple(e.fact for e in rows),
                           missing="AVAILABLE" if ready else "INSUFFICIENT_HISTORY")

    def _fact(self, fid, port, binding, source, market):
        if source.field == "trades":
            return self._window(fid, port, binding)
        state = market.instruments.get(source.instrument)
        if state is None:
            return FactorInput(missing="MISSING_SOURCE")
        if source.kind == "BOOK":
            view = state.book
            events = self._books.get(source.instrument, ())
            if view.last_available_time is not None and view.last_available_time > self.current_time:
                raise DiscoveryValidationError("future factual book")
            if view.last_available_time is not None and not events:
                raise DiscoveryValidationError("book view has no replay provenance at anchor")
            result = from_events(events)
            value = getattr(view, source.field)
            missing = "AVAILABLE" if view.trust == "LIVE" and value is not None else "UNTRUSTED_BOOK"
            return replace(result, value=float(value) if missing == "AVAILABLE" else None,
                age_time=view.last_available_time,
                quality=quality((result.quality, view.quality.value)),
                reasons=texts((*result.reasons, *view.reasons)), missing=missing)
        view = state.values.get(source.kind)
        if view is None or view.last_available_time is None:
            return FactorInput(missing="MISSING_SOURCE")
        if view.last_available_time > self.current_time:
            raise DiscoveryValidationError("future factual input")
        events = self._facts.get((source.instrument, source.kind), ())
        selected = [e for e in events if e.event_id in view.event_ids]
        if {e.event_id for e in selected} != set(view.event_ids) or not selected:
            raise DiscoveryValidationError("factual view has no exact replay provenance")
        result = from_events(selected)
        if result.available_time != view.last_available_time:
            raise DiscoveryValidationError("factual view time disagrees with its events")
        if view.payload is not None and any(view.payload != e.fact.payload for e in selected):
            raise DiscoveryValidationError("factual view value disagrees with its events")
        return replace(result, value=getattr(view.payload, source.field) if view.payload is not None else None,
            quality=quality((result.quality, view.quality.value)),
            reasons=texts((*result.reasons, *view.reasons)),
            missing="AVAILABLE" if view.payload is not None else "QUALITY_REJECTED")

    def _input(self, fid, port, binding, target, market):
        if target in self.sources:
            value = self._fact(fid, port, binding, self.sources[target], market)
        else:
            upstream = self._latest.get(target)
            if upstream is None:
                return FactorInput(missing="UPSTREAM_MISSING")
            value = FactorInput(value=upstream.value, factual_ids=upstream.source_factual_ids,
                event_ids=upstream.source_event_ids, upstream_ids=(upstream.factor_observation_id,),
                available_time=upstream.available_time, source_start=upstream.source_time_start,
                source_end=upstream.source_time_end, age_time=upstream.source_age_time, quality=upstream.quality,
                reasons=upstream.quality_reasons,
                missing="AVAILABLE" if upstream.missing_reason == "AVAILABLE" else "UPSTREAM_MISSING")
        if value.available_time is not None and value.available_time > self.current_time:
            raise DiscoveryValidationError("future dependency")
        if value.quality == "INVALID" or (binding.quality_policy == "HEALTHY_ONLY" and value.quality != "HEALTHY"):
            return replace(value, value=None, missing="QUALITY_REJECTED")
        # Age is source age, not time since computation/publication. Never use
        # the replay engine's global stale flag as a factor-specific policy.
        age_time = value.age_time or value.source_end
        if value.missing == "AVAILABLE" and age_time is not None:
            if time(self.current_time) - time(age_time) > timedelta(microseconds=binding.max_age_us[port]):
                return replace(value, value=None, missing="STALE_INPUT")
        return value

    def _publish(self):
        while self._pending and self._pending[0][0] <= self.current_time:
            _, _, observation = heapq.heappop(self._pending)
            self._latest[observation.feature_id] = observation
            self._published.append(observation)

    def evaluate(self, cohort, market):
        now = timestamp(cohort.simulation_time)
        if now < self.anchor or (self.current_time is not None and now <= self.current_time):
            raise DiscoveryValidationError("cohorts must advance strictly from the replay anchor")
        if timestamp(market.simulation_time) != now:
            raise DiscoveryValidationError("market view/cohort mismatch")
        self.current_time = now
        first = len(self._published)
        self._ingest(cohort)
        self._publish()
        timers = {t.timer_id for t in cohort.timers}
        for fid in self.order:
            binding, evaluator = self.nodes[fid]
            if binding.trigger == "ON_TIMER" and not timers.intersection(binding.timer_ids):
                continue
            if self.evaluation_count >= self.max_observations:
                raise DiscoveryValidationError("factor observation capacity exceeded")
            self.evaluation_count += 1
            inputs = {p: self._input(fid, p, binding, target, market)
                      for p, target in sorted(self.graph.input_bindings[fid].items())}
            starts = [v.source_start for v in inputs.values() if v.source_start is not None]
            ends = [v.source_end for v in inputs.values() if v.source_end is not None]
            ages = [v.age_time or v.source_end for v in inputs.values() if v.age_time or v.source_end]
            missing = next((v.missing for v in inputs.values() if v.missing != "AVAILABLE"), "AVAILABLE")
            metadata = dict(schema_version=1, version="1", feature_id=fid,
                implementation_id=binding.implementation.implementation_id, binding_id=binding.binding_id,
                factor_graph_id=self.graph.factor_graph_id, evaluation_time=now,
                available_time=timestamp(time(now) + timedelta(microseconds=binding.delay_us)),
                instrument=binding.output_instrument.to_record(),
                source_factual_ids=texts(i for v in inputs.values() for i in v.factual_ids),
                source_event_ids=texts(i for v in inputs.values() for i in v.event_ids),
                upstream_observation_ids=texts(i for v in inputs.values() for i in v.upstream_ids),
                input_available_times={p: v.available_time for p, v in inputs.items() if v.available_time is not None},
                source_time_start=min(starts, default=None), source_time_end=max(ends, default=None),
                source_age_time=min(ages, default=None),
                quality=quality(v.quality for v in inputs.values()),
                quality_reasons=texts(r for v in inputs.values() for r in v.reasons),
                value_type="FLOAT64", shape=(), model_artifact_id=None)
            result = None
            key = FactorCacheKey(1, "1", self.replay_input_id, self.graph.factor_graph_id, metadata)
            if missing == "AVAILABLE" and self.cache is not None:
                result = self.cache.get(key)
            if result is None:
                value = None
                if missing == "AVAILABLE":
                    seconds = binding.window_size / 1e6 if binding.window_kind == "TIME" else (
                        (time(now) - time(min(starts))).total_seconds() + 0.000001 if starts else 0)
                    output = evaluator(FactorExecutionContext(fid, now, binding.operation, seconds,
                                                             MappingProxyType(inputs)))
                    if not isinstance(output, FactorValue):
                        raise DiscoveryValidationError("invalid evaluator output type")
                    value, missing = output.value, output.missing_reason
                result = FactorObservation(**metadata, value=value, missing_reason=missing)
                if self.cache is not None and all(v.missing == "AVAILABLE" for v in inputs.values()):
                    self.cache.put(key, result)
            heapq.heappush(self._pending, (result.available_time, result.factor_observation_id, result))
            self._publish()
        return tuple(self._published[first:])

    def vector(self, feature_set):
        """Exact ordered publications at the current clock, with explicit absence.

        Each cell is (FactorObservation or None, missing reason). Observations may
        be old; model consumers must freeze their own consumption-age policy.
        """
        cells = []
        for feature, impl in zip(feature_set.features, feature_set.implementations):
            if feature.feature_id not in self.nodes or self.nodes[feature.feature_id][0].implementation != impl:
                raise DiscoveryValidationError("feature vector differs from resolved graph")
            output = self._latest.get(feature.feature_id)
            cells.append((output, output.missing_reason if output else "UPSTREAM_MISSING"))
        return tuple(cells)


class FactorObserver:
    """No-order M3 strategy adapter. Replay from anchor rebuilds all factor state."""
    def __init__(self, engine, *, resume_boundary=None):
        self.engine = engine
        self.resume_boundary = (FactorCheckpoint.from_record(resume_boundary.to_record())
                                if resume_boundary is not None else None)
        if self.resume_boundary is not None and self.resume_boundary.factor_execution_id != engine.execution_id:
            raise DiscoveryValidationError("factor checkpoint execution mismatch")
        self._verified_boundary = resume_boundary is None

    def describe(self):
        return dict(strategy_id="synthetic-factor-observer", strategy_version="1",
                    parameters={"factor_execution_id": self.engine.execution_id})

    def reset(self, context):
        self.engine.reset()
        self._verified_boundary = self.resume_boundary is None

    def on_cohort(self, cohort, market, portfolio):
        self.engine.evaluate(cohort, market)
        if not self._verified_boundary:
            if self.engine.current_time == self.resume_boundary.simulation_time:
                if self.engine.checkpoint() != self.resume_boundary:
                    raise DiscoveryValidationError("factor checkpoint replay diverged")
                self._verified_boundary = True
            elif self.engine.current_time > self.resume_boundary.simulation_time:
                raise DiscoveryValidationError("factor checkpoint boundary not found")
        return ()
