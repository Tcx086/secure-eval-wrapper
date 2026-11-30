"""Reauthenticate immutable M11 authorities through M10/M9/M8/M7."""
import hashlib
import json
from functools import lru_cache
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.combination.sources import path, planner_at
from backtest.alpha.combination.contracts import CombinationResearchPlan
from backtest.alpha.economics.artifacts import verify_m11_bundle
from backtest.alpha.economics.contracts import EconomicsResearchPlan
from backtest.alpha.economics.sources import authenticate as economics_authority, event_from_record, event_record
from backtest.alpha.evidence.storage import hashes, json_record, verify_files, write_json
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.sources import EventReplaySource
from backtest.replay.contracts import timestamp
from .contracts import LABELS


def seal_authority(root, *, kind, locations):
    root = Path(root)
    require(kind in {"M11", "SYNTHETIC_MARKET"}, "unknown portfolio authority")
    body = dict(kind=kind, labels=LABELS, locations=locations, files=hashes(root, [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]))
    body["authority_id"] = semantic_id("portfolio-input-authority", body)
    write_json(root/"portfolio-authority.json", body)
    return body


def _open(root, reference, identity, kind):
    target = path(root, reference)
    body = json_record(target.parent, target.name)
    require(set(body) == {"kind", "labels", "locations", "files", "authority_id"} and body["kind"] == kind and tuple(body["labels"]) == LABELS and
        body["authority_id"] == identity == semantic_id("portfolio-input-authority", {k:v for k,v in body.items() if k != "authority_id"}), "portfolio source seal substitution")
    require(set(body["files"]) == {p.relative_to(target.parent).as_posix() for p in target.parent.rglob("*") if p.is_file() and p != target}, "portfolio seal inventory changed")
    verify_files(target.parent, body["files"])
    return target.parent, body


@lru_cache(maxsize=32)
def _verified(base, seal_id, code, locations, bundle):
    loc = json.loads(locations)
    return canonical_json_bytes(verify_m11_bundle(path(base, bundle), planner=planner_at(base, loc), authority_root=base))


def read_channel(channel, root, reference):
    base, seal = _open(root, reference["authority"], channel.authority_id, "M11")
    require(set(reference) == {"authority", "economics", "risk"} and set(seal["locations"]) == {"governance", "trials", "inspections"}, "portfolio channel location inventory")
    bundles = {}
    for name, bid in (("economics", channel.m11_bundle_id), ("risk", channel.risk_bundle_id)):
        manifest = json.loads(_verified(str(base.resolve()), seal["authority_id"], runtime_code(), canonical_json_bytes(seal["locations"]), reference[name]))
        require(manifest["m11_bundle_id"] == bid, "M11 bundle substitution")
        directory = path(base, reference[name])
        plan = EconomicsResearchPlan.from_record(json_record(directory, "inputs/economics-plan.json"))
        require(plan.spec.alpha_economics_spec_id == channel.economics_spec_id and plan.spec.source_spec_id == channel.source_spec_id and
            plan.spec.instrument == channel.instrument and plan.spec.horizon_seconds == channel.horizon_seconds and plan.spec.cost.fidelity == "L1_RESEARCH" and
            plan.spec.cost.notional_units == channel.notional_units and plan.spec.cost.notional_currency == channel.currency, "M11 source/risk scope substitution")
        bundles[name] = (directory, plan, manifest)
    directory, plan, manifest = bundles["economics"]
    refs = json_record(directory, "inputs/alpha-authority.json")
    auth = economics_authority(plan, root=base, references=refs)
    upstream = path(base, refs["upstream"]).parent
    combination = CombinationResearchPlan.from_record(json_record(path(upstream, refs["combination_bundle"]), "inputs/research-plan.json"))
    require(combination.spec.combination_spec_id == channel.combination_spec_id, "portfolio combination substitution")
    require(set(channel.candidate_v2_ids) == {c.candidate_v2_id for c in combination.spec.channels} and
        set(channel.alpha_expression_ids) == {c.alpha_expression_id for c in combination.spec.channels} and
        set(channel.m9_decision_ids) == {d for c in combination.spec.channels for d in c.m9_decision_ids}, "portfolio exact upstream lineage mismatch")
    risks = [r for r in json_record(bundles["risk"][0], "risk/risk-assessment.json") if r["observation_id"] == channel.risk_assessment_id]
    require(len(risks) == 1 and risks[0]["payload"]["scope"] == "ALL", "portfolio risk evidence missing/wrong scope")
    ledger = planner_at(base, seal["locations"])
    auth["inspections"] += tuple(ledger.contamination.records())
    auth["lineages"] += tuple(ledger.lineages.records())
    # Whole evaluation-bundle readiness may depend on future rows. Qualification
    # comes from the separately authenticated earlier risk bundle; current entry
    # costs/capacity/feasibility are checked per publication by the allocator.
    result = dict(stage=bundles["risk"][2]["stage"], qualification_available_time=risks[0]["payload"]["available_time"],
        economics=json_record(directory, "economics/net-edge.json"), risk=risks[0],
        feasibility={r["payload"]["economics_observation_id"]:r for r in json_record(directory, "execution/feasibility.json")},
        capacity={r["observation_id"]:r for r in json_record(directory, "capacity/capacity-evidence.json")}, diagnostics=auth["diagnostics"],
        economics_spec=plan.spec.to_record())
    return result, auth, plan


def portfolio_snapshot(channels, authorities, events):
    payload = canonical_json_bytes(dict(channels=[c.to_record() for c in channels], authorities=authorities,
        events=[event_record(e) for e in sorted(events, key=lambda e:(e.available_time,e.event_id))]))
    start, end = min(e.available_time for e in events), max(e.available_time for e in events)
    return DatasetSnapshot(1, "M12 exact synthetic authorities", "SYNTHETIC_PORTFOLIO", sorted({c.instrument.symbol for c in channels}),
        sorted({c.instrument.venue for c in channels}), "SYNTHETIC", start, end,
        [DatasetSourceFile("portfolio-authorities.json", len(payload), hashlib.sha256(payload).hexdigest())], "M12_PORTFOLIO_INPUT_V1", len(events)+len(channels), None, start)


@research_operation
def authenticate(plan, *, root, references):
    channels = plan.spec.universe.channels
    require(set(references) == {"channels", "market"} and set(references["channels"]) == {c.portfolio_channel_id for c in channels}, "exact portfolio authority inventory required")
    authorities, inspections, lineages, facts, anchors = {}, {}, {}, set(), set()
    for c in channels:
        record, auth, upstream = read_channel(c, root, references["channels"][c.portfolio_channel_id])
        require(upstream.spec.cost.fee_bps == plan.spec.fee_bps and upstream.spec.cost.slippage_bps == plan.spec.slippage_bps,
            "portfolio execution assumptions differ from required M11 economics")
        authorities[c.portfolio_channel_id] = record
        inspections.update({r.inspection_id:r for r in auth["inspections"]})
        lineages.update({r.entry_id:r for r in auth["lineages"]})
        facts.update(auth["factual_ids"])
        anchors.add((upstream.m7_graph_id, upstream.m7_scope_id, upstream.target_feature_id))
    require((plan.m7_graph_id,plan.m7_scope_id,plan.target_feature_id) in anchors, "unrelated portfolio M7 anchor")
    market, seal = _open(root, references["market"], plan.market_authority_id, "SYNTHETIC_MARKET")
    require(set(seal["locations"]) == {"events"}, "portfolio market inventory")
    events = tuple(event_from_record(v) for v in json_record(market, seal["locations"]["events"]))
    require(1 <= len(events) <= 10000 and all(e.instrument in {c.instrument for c in channels} for e in events), "bounded exact market universe required")
    source = EventReplaySource.synthetic(events)
    require(portfolio_snapshot(channels, authorities, events).dataset_snapshot_id == plan.evaluation_snapshot.dataset_snapshot_id, "portfolio snapshot substitution")
    require(timestamp(plan.evaluation_snapshot.start_time) <= plan.spec.rebalance.times[0] and plan.spec.end_time <= timestamp(plan.evaluation_snapshot.end_time), "portfolio evaluation outside market authority")
    return dict(authorities=authorities, source=source, events=events, inspections=tuple(inspections.values()), lineages=tuple(lineages.values()),
        factual_ids=sorted(facts | {e.factual_id for e in events}))
