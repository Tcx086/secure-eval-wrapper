"""Re-read sealed external M8/M9/M10 and causal market authorities."""
import hashlib
import json
from functools import lru_cache
from pathlib import Path

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.combination.artifacts import verify_combination_bundle
from backtest.alpha.combination.contracts import CombinationResearchPlan, CombinedAlphaObservation
from backtest.alpha.combination.sources import authenticate_sources, path, planner_at
from backtest.alpha.evidence.storage import hashes, json_record, verify_files, write_json
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import source_snapshot
from backtest.discovery.data.models import ObservationEnvelope
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile
from backtest.discovery.validation import thaw_json
from backtest.factors.registry import FactorRegistry
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import ExactL2Fact, SimulationEvent
from backtest.replay.sources import EventReplaySource
from .contracts import LABELS, LiquidityMetricObservation


def seal_inputs(root, *, kind, locations):
    root = Path(root)
    require(kind in {"M10", "SYNTHETIC_MARKET"}, "unsupported economics authority")
    doc = dict(kind=kind, labels=LABELS, locations=locations,
        files=hashes(root, [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]))
    doc["authority_id"] = semantic_id("economics-input-authority", doc)
    write_json(root / "economics-authority.json", doc)
    return doc


def _open(root, reference, expected, kind):
    target = path(root, reference)
    doc = json_record(target.parent, target.name)
    require(set(doc) == {"kind", "labels", "locations", "files", "authority_id"} and doc["kind"] == kind and
        tuple(doc["labels"]) == LABELS and expected == doc["authority_id"] ==
        semantic_id("economics-input-authority", {k:v for k,v in doc.items() if k != "authority_id"}), "economics authority substitution")
    require(set(doc["files"]) == {p.relative_to(target.parent).as_posix() for p in target.parent.rglob("*") if p.is_file() and p != target},
        "economics seal must cover complete external inventory")
    verify_files(target.parent, doc["files"])
    return target.parent, doc


def event_record(event):
    exact = isinstance(event.fact, ExactL2Fact)
    return dict(kind="EXACT_L2" if exact else "OBSERVATION", fact=thaw_json(event.fact.record) if exact else event.fact.to_record(),
        timing_provenance=event.fact.timing_provenance.value if exact else None, quality=event.quality.value, quality_reasons=event.quality_reasons)


def event_from_record(doc):
    require(set(doc) == {"kind", "fact", "timing_provenance", "quality", "quality_reasons"} and doc["kind"] in {"EXACT_L2", "OBSERVATION"}, "market event schema")
    require(doc["kind"] == "EXACT_L2" or doc["timing_provenance"] is None, "observation timing comes from original envelope")
    return SimulationEvent(ExactL2Fact(doc["fact"], doc["timing_provenance"]) if doc["kind"] == "EXACT_L2" else
        ObservationEnvelope.from_record(doc["fact"]), doc["quality"], tuple(doc["quality_reasons"]))


@lru_cache(maxsize=8)
def _verified_combination(base, authority_id, implementation, locations_json, bundle):
    # Cache replay only after every external byte was rehashed; immutable result.
    loc = json.loads(locations_json)
    return canonical_json_bytes(verify_combination_bundle(path(base, bundle), planner=planner_at(base, loc), authority_root=base))


@research_operation
def authenticate(plan, *, root, references):
    require(set(references) == {"upstream", "market", "combination_bundle"}, "explicit source inventory required")
    base, seal = _open(root, references["upstream"], plan.upstream_authority_id, "M10")
    loc = seal["locations"]
    require(set(loc) == {"governance", "trials", "inspections"}, "M10 ledger location inventory")
    manifest = json.loads(_verified_combination(str(base.resolve()), seal["authority_id"], runtime_code(), canonical_json_bytes(loc), references["combination_bundle"]))
    require(manifest["phase"] == "APPLY" and manifest["combination_bundle_id"] == plan.combination_bundle_id, "M10 APPLY authority substitution")
    bundle = path(base, references["combination_bundle"])
    upstream = CombinationResearchPlan.from_record(json_record(bundle, "inputs/research-plan.json"))
    refs = json_record(bundle, "inputs/input-authorities.json")
    auth = authenticate_sources(upstream.spec, root=base, **refs)
    if plan.spec.source_kind == "COMBINED_ALPHA":
        require(plan.spec.source_spec_id == upstream.spec.combination_spec_id, "combination source substitution")
        rows = tuple(CombinedAlphaObservation.from_record(r) for r in json_record(bundle, "outputs/combined-alpha.json"))
    else:
        require(plan.spec.source_spec_id in {c.raw_alpha.raw_alpha_spec_id for c in upstream.spec.channels}, "raw channel substitution")
        rows = tuple(r for r in auth["rows"] if r.raw_alpha_spec_id == plan.spec.source_spec_id)
    actual = {getattr(r, r._id_field):r for r in rows}
    require(set(plan.source_observation_ids) <= actual.keys(), "unpublished alpha observation")
    rows = tuple(actual[oid] for oid in plan.source_observation_ids)
    require(tuple(r.evaluation_time for r in rows) == plan.evaluation_times and all(r.instrument == plan.spec.instrument and
        r.horizon_seconds == plan.spec.horizon_seconds and r.units in {"DECIMAL_RETURN", "BPS"} for r in rows), "alpha semantics/order substitution")
    require(plan.m7_graph_id == upstream.m7_graph_id and plan.m7_scope_id == upstream.m7_scope_id and
        plan.target_feature_id == upstream.target_feature_id, "unrelated M7/model evidence")
    # Authenticate the graph against the original M8 promotion bytes as well;
    # a descriptive graph reference in an M10 plan is not itself that authority.
    from backtest.alpha.evidence.component_graph import ComponentGraph
    matches = []
    for channel in upstream.spec.channels:
        if plan.spec.source_kind == "RAW_ALPHA" and channel.raw_alpha.raw_alpha_spec_id != plan.spec.source_spec_id: continue
        source_seal = path(base, refs["source_references"][channel.source_authority_id])
        source_loc = json_record(source_seal.parent, source_seal.name)["locations"]
        graph = ComponentGraph.from_record(json_record(path(source_seal.parent, source_loc["promotion"]), "inputs/component-graph.json"))
        if graph.component_graph_id == plan.m7_graph_id and graph.scope.scope_id == plan.m7_scope_id and graph.model_artifact.model_artifact_id == channel.model_artifact_id:
            matches.append(graph)
    require(bool(matches), "M11 requires an actual authenticated source M7 graph")
    planner = planner_at(base, loc)
    auth["inspections"] += tuple(planner.contamination.records())
    auth["lineages"] += tuple(planner.lineages.records())
    market_root, market_seal = _open(root, references["market"], plan.market_authority_id, "SYNTHETIC_MARKET")
    market_loc = market_seal["locations"]
    require(set(market_loc) == {"events", "liquidity", "registry"}, "market authority inventory")
    data = json_record(market_root, market_loc["events"])
    require(0 < len(data) <= 10000, "bounded market input required")
    events = tuple(event_from_record(v) for v in data)
    source = EventReplaySource.synthetic(events)
    source_snapshot(source)  # M6 exact factual snapshot/size verification.
    liquidity = tuple(LiquidityMetricObservation.from_record(v) for v in json_record(market_root, market_loc["liquidity"]))
    require(len(liquidity) <= 2048 and len({v.liquidity_metric_observation_id for v in liquidity}) == len(liquidity) and
        all(v.spec == plan.spec.capacity.liquidity for v in liquidity), "liquidity unit/scope/capacity substitution")
    registry = FactorRegistry(path(market_root, market_loc["registry"]), Path(backtest.__file__).parents[0])
    require(economics_snapshot(rows, events, liquidity).dataset_snapshot_id == plan.evaluation_snapshot.dataset_snapshot_id, "economics snapshot substitution")
    # M9 is preceding evidence, never a future risk input.
    require(all(v["plan"]["incremental"]["information_cutoff"] <= plan.evaluation_times[0] for v in auth["diagnostics"].values()), "future M9 diagnostics")
    facts = sorted({e.factual_id for e in events} | {fid for r in auth["ancestry"]["FACTOR"] for fid in r["source_factual_ids"]})
    return dict(rows=rows, events=events, source=source, liquidity=liquidity, registry=registry, diagnostics=auth["diagnostics"],
        inspections=auth["inspections"], lineages=auth["lineages"], factual_ids=facts, upstream_manifest=manifest)


def economics_snapshot(rows, events, liquidity):
    content = canonical_json_bytes(dict(alpha=[r.to_record() for r in rows], market=[event_record(e) for e in sorted(events, key=lambda e:(e.available_time, e.event_id))],
        liquidity=[r.to_record() for r in sorted(liquidity, key=lambda r:r.liquidity_metric_observation_id)]))
    start = min([r.evaluation_time for r in rows] + [e.available_time for e in events])
    end = max([r.available_time for r in rows] + [e.available_time for e in events])
    return DatasetSnapshot(1, "M11 exact synthetic authorities", "SYNTHETIC_ECONOMICS", sorted({r.instrument.symbol for r in rows}),
        sorted({r.instrument.venue for r in rows}), "SYNTHETIC", start, end,
        [DatasetSourceFile("input-authorities.json", len(content), hashlib.sha256(content).hexdigest())], "M11_ECONOMICS_INPUT_V1",
        len(rows)+len(events)+len(liquidity), None, start)
