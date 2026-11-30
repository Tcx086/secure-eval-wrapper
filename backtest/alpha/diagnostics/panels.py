"""Typed observation import and explicit, backward-only alignment."""
from __future__ import annotations

import hashlib
from collections import Counter

from backtest.alpha.expression.contracts import PredictionObservation, RawAlphaObservation, SignalObservation, factor_record, finite
from backtest.alpha.expression.training import _outcome, _outcome_id
from backtest.alpha.search.contracts import RegimeObservation, require
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile
from backtest.discovery.validation import thaw_json
from backtest.factors.engine import time
from backtest.replay.contracts import timestamp
from .contracts import AlignedPanel, DiagnosticPanelSpec, MAX_INPUTS, MAX_ROWS


def _load(family, record):
    return factor_record(record) if family == "FACTOR" else {
        "PREDICTION": PredictionObservation, "RAW_ALPHA": RawAlphaObservation, "SIGNAL": SignalObservation
    }[family].from_record(record)


def _record(value):
    return value.to_record() if hasattr(value, "to_record") else dict(value)


def _component_id(family, row):
    return getattr(row, {"FACTOR": "feature_id", "PREDICTION": "model_artifact_id", "RAW_ALPHA": "raw_alpha_spec_id", "SIGNAL": "signal_node_id"}[family])


def panel_data(family, observations, *, start, end, outcomes=(), regimes=(), ancestry=None, authorities=None):
    """Canonical bounded prefix; data strictly after end is outside this snapshot."""
    require(family in {"FACTOR", "PREDICTION", "RAW_ALPHA", "SIGNAL"}, "ineligible panel family")
    require(len(observations) <= MAX_INPUTS and len(outcomes) <= MAX_ROWS and len(regimes) <= MAX_ROWS, "panel input capacity")
    start, end = timestamp(start), timestamp(end)
    rows = [_load(family, _record(v)) for v in observations]
    # Permit a pre-anchor observation for backward alignment; its age remains bounded.
    rows = [v for v in rows if v.available_time <= end and v.evaluation_time <= end]
    by_id = {getattr(v, v._id_field): v for v in rows}
    rows = sorted(by_id.values(), key=lambda v: (v.evaluation_time, _component_id(family, v), v.available_time, getattr(v, v._id_field)))
    targets = [_outcome(_record(v)) for v in outcomes]
    targets = sorted((v for v in targets if start <= timestamp(v.evaluation_time) <= end), key=lambda v: (timestamp(v.evaluation_time), _outcome_id(v)))
    labels = [RegimeObservation.from_record(_record(v)) for v in regimes]
    labels = sorted((v for v in labels if v.available_time <= end), key=lambda v: (v.available_time, v.regime_observation_id))
    ancestors = {}
    for layer, values in (ancestry or {}).items():
        require(layer in {"FACTOR", "PREDICTION", "RAW_ALPHA", "SIGNAL"} and len(values) <= MAX_INPUTS, "ancestry capacity/family")
        objects = [_load(layer, _record(v)) for v in values]
        ancestors[layer] = [v.to_record() for v in sorted(objects, key=lambda v:getattr(v,v._id_field)) if v.available_time <= end]
    return dict(family=family, start=start, end=end, observations=[v.to_record() for v in rows],
        outcomes=[v.to_record() for v in targets], regimes=[v.to_record() for v in labels], ancestry=ancestors, authorities=authorities or {})


def panel_snapshot(data, *, name="M9 synthetic typed observations"):
    rows = data["observations"]
    require(bool(rows), "panel snapshot requires retained source observations")
    payload = canonical_json_bytes(data)
    return DatasetSnapshot(1, name, "SYNTHETIC_DIAGNOSTIC_PANEL", sorted({r["instrument"]["symbol"] for r in rows}),
        sorted({r["instrument"]["venue"] for r in rows}), "SYNTHETIC", data["start"], data["end"],
        [DatasetSourceFile("panel-data.json", len(payload), hashlib.sha256(payload).hexdigest())],
        "M9_TYPED_PANEL_V1", len(rows), None, data["start"])


def _verify_source(spec, row):
    cid = _component_id(spec.family, row)
    require(cid in spec.components, "unknown/hidden panel component")
    c = spec.components[cid]
    require(row.instrument.to_record() == dict(c["instrument"]), "panel instrument substitution")
    for key, value in c["source"].items():
        if hasattr(row, key):
            require(getattr(row, key) == value, "source authority substitution: " + key)
    if spec.family != "FACTOR":
        require(row.horizon_seconds == c["horizon_seconds"] and row.units == c["units"], "source horizon/unit mismatch")
    if spec.family == "SIGNAL":
        require(row.representation == c["representation"], "signal representation substitution")
    return cid


def adapt_observations(spec, data):
    """Retain source semantics and complete typed source IDs, never realized returns."""
    spec = DiagnosticPanelSpec.from_record(spec.to_record())
    require(data["family"] == spec.family and timestamp(data["start"]) == spec.alignment.target_times[0] and
        timestamp(data["end"]) == spec.alignment.target_times[-1], "panel source range/family mismatch")
    rows = [_load(spec.family, r) for r in data["observations"]]
    require(len(rows) <= MAX_INPUTS, "panel observation capacity")
    result = []
    for row in rows:
        cid = _verify_source(spec, row)
        c = spec.components[cid]
        result.append(dict(component_id=cid, observation_id=getattr(row, row._id_field), evaluation_time=row.evaluation_time,
            available_time=row.available_time, instrument=row.instrument.to_record(), horizon_seconds=c["horizon_seconds"],
            representation=c["representation"], units=c["units"], value=row.value, quality=row.quality, missingness=row.missing_reason,
            freshness_time=getattr(row, "source_age_time", row.evaluation_time)))
    return tuple(result)


def _select(rows, at, policy, age):
    eligible = [r for r in rows if r["available_time"] <= at and
        (r["evaluation_time"] == at if policy == "EXACT_EVALUATION_TIME" else r["evaluation_time"] <= at)]
    if not eligible:
        return None, "NOT_PUBLISHED_OR_MISSING"
    latest = max(r["available_time"] for r in eligible)
    selected = {r["observation_id"]: r for r in eligible if r["available_time"] == latest}
    if len(selected) != 1:
        return None, "AMBIGUOUS"
    row = next(iter(selected.values()))
    if row["freshness_time"] is None:
        return row,"UNKNOWN_FRESHNESS"
    if (time(at) - time(row["freshness_time"])).total_seconds() * 1000000 > age:
        return row, "STALE_INPUT"
    if row["missingness"] != "AVAILABLE":
        return row, row["missingness"]
    return row, "AVAILABLE"


def align_panel(spec, data):
    source = adapt_observations(spec, data)
    groups = {cid: [r for r in source if r["component_id"] == cid] for cid in sorted(spec.components)}
    regimes = [RegimeObservation.from_record(r) for r in data["regimes"]]
    require(not regimes or spec.regime is not None, "hidden regime observations")
    for r in regimes:
        require(r.regime_runtime_id == spec.regime.regime_runtime_id and r.regime_spec_id == spec.regime.regime["regime_spec_id"] and
            r.scope == spec.regime.scope and r.causality_class == spec.regime.causality_class, "regime authority/scope substitution")
        require(r.causality_class == "CAUSAL_ONLINE" or spec.regime_interpretation == "DESCRIPTIVE_ONLY", "ex-post regime guard")
    counts = {cid: Counter() for cid in groups}
    rows = []
    for at in spec.alignment.target_times:
        legs = {}
        for cid, values in groups.items():
            row, reason = _select(values, at, spec.alignment.method, spec.alignment.max_age_us[cid])
            if row is not None and reason == "AVAILABLE" and (row["quality"] == "INVALID" or
                spec.quality_policy == "HEALTHY_ONLY" and row["quality"] != "HEALTHY"):
                reason = "QUALITY_REJECTED"
            value = None if reason != "AVAILABLE" else row["value"]
            if value is not None and spec.normalization == "RETURN_TO_DECIMAL" and row["units"] == "BPS":
                value /= 10000.
            counts[cid][reason] += 1
            legs[cid] = dict(source=row, value=value, status=reason)
        label, regime_id, regime_reason = None, None, "NOT_REGISTERED"
        if spec.regime:
            eligible = [r for r in regimes if r.available_time <= at]
            if eligible:
                latest = max(r.available_time for r in eligible)
                selected = {r.regime_observation_id: r for r in eligible if r.available_time == latest}
                regime_reason = "AMBIGUOUS"
                if len(selected) == 1:
                    r = next(iter(selected.values()))
                    regime_id, regime_reason = r.regime_observation_id, r.missing_reason
                    if (time(at) - time(r.source_age_time or r.evaluation_time)).total_seconds() * 1000000 > spec.regime.max_age_us:
                        regime_reason = "STALE_INPUT"
                    if r.quality == "INVALID" or spec.quality_policy == "HEALTHY_ONLY" and r.quality != "HEALTHY":
                        regime_reason = "QUALITY_REJECTED"
                    if regime_reason == "AVAILABLE":
                        require(r.label in spec.regime.regime["labels"], "unregistered regime label")
                        label = r.label
            else:
                regime_reason = "NOT_PUBLISHED_OR_MISSING"
        rows.append(dict(target_time=at, legs=legs, regime=label, regime_observation_id=regime_id, regime_status=regime_reason))
    pairs = {}
    cids = tuple(groups)
    for n, a in enumerate(cids):
        for b in cids[n + 1:]:
            overlap = Counter({k: 0 for k in ("joint_available", "A_only", "B_only", "both_missing", "joint_abstain_or_conflict")})
            for row in rows:
                left, right = row["legs"][a], row["legs"][b]
                av, bv = left["value"] is not None, right["value"] is not None
                overlap["joint_available" if av and bv else "A_only" if av else "B_only" if bv else "both_missing"] += 1
                overlap["joint_abstain_or_conflict"] += int(left["status"] in {"GATED", "CONFLICT", "CONFIDENCE_UNAVAILABLE"} and right["status"] in {"GATED", "CONFLICT", "CONFIDENCE_UNAVAILABLE"})
            pairs[a + "|" + b] = dict(overlap)
    n = len(rows)
    audit = dict(panel_id=spec.panel_spec_id, family=spec.family, requested_rows=n,
        common_complete_rows=sum(all(v["value"] is not None for v in r["legs"].values()) for r in rows),
        legs={cid: dict(n_raw=n, n_valid=c["AVAILABLE"], n_dropped=n-c["AVAILABLE"], drop_reasons={k:v for k,v in sorted(c.items()) if k != "AVAILABLE"}) for cid,c in counts.items()},
        availability_overlap=pairs, alignment=spec.alignment.to_record(), units_normalization=spec.normalization,
        components=thaw_json(spec.components), time_range=[rows[0]["target_time"], rows[-1]["target_time"]],
        regime_unavailable=sum(r["regime_status"] != "AVAILABLE" for r in rows) if spec.regime else 0)
    return AlignedPanel(panel_spec_id=spec.panel_spec_id, rows=tuple(rows), audit=audit)


def factual_lineage(data):
    facts, objects = set(), {}
    roots = [_load(data["family"], r) for r in data["observations"]]
    for layer, records in data["ancestry"].items():
        for record in records:
            obj = _load(layer,record)
            objects[getattr(obj,obj._id_field)] = obj
    objects.update({getattr(v,v._id_field):v for v in roots})
    require(len(objects) <= MAX_INPUTS, "source lineage capacity")
    visited = set()
    def visit(obj, stack=()):
        oid = getattr(obj,obj._id_field)
        require(oid not in stack and len(stack) < 64, "lineage cycle/depth")
        if oid in visited:
            return
        if hasattr(obj,"source_factual_ids"):
            facts.update(obj.source_factual_ids)
            # M5 observations carry transitive factual lineage; no inferred facts.
            require(obj.value is None or bool(obj.source_factual_ids), "factor lacks factual ancestry")
            deps = ()
        elif isinstance(obj,PredictionObservation):
            deps = tuple(v for v in obj.feature_observation_ids if v)
        elif isinstance(obj,RawAlphaObservation):
            deps = (obj.source_prediction_id,)
        else:
            deps = (*obj.source_raw_alpha_ids,*obj.source_signal_ids)
        for dep in deps:
            require(dep in objects, "broken diagnostic source lineage")
            upstream = objects[dep]
            require(upstream.available_time <= obj.available_time, "future diagnostic ancestry")
            visit(upstream,(*stack,oid))
        visited.add(oid)
    for row in roots:
        visit(row)
    for record in data["regimes"]:
        regime=RegimeObservation.from_record(record)
        for oid in regime.source_factor_observation_ids:
            require(oid in objects,"regime factual lineage missing")
            require(objects[oid].available_time <= (regime.evaluation_time if regime.causality_class=="CAUSAL_ONLINE" else regime.available_time),"future causal regime input")
            visit(objects[oid])
    for row in data["outcomes"]:
        facts.update(row["source_observation_ids"])
    require(bool(facts) and len(facts) <= 10000, "bounded ancestry required")
    return sorted(facts)
