"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY M11 campaign.

python -m backtest.alpha.economics.example --output <new-explicit-directory>
"""
import argparse
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import SearchSpaceSpec, EvidenceRequirement, EvidenceLink, EvidenceGraphSpec
from backtest.alpha.combination.example import prepare as prepare_m10, execute as execute_m10
from backtest.alpha.combination.example_sources import planner_at
from backtest.alpha.combination.contracts import CombinedAlphaObservation
from backtest.alpha.combination.sources import inherit_exposure
from backtest.alpha.evidence import EvidenceResolver, write_promotion_bundle
from backtest.alpha.evidence.storage import EvidenceArtifactIndex, json_record, write_json
from backtest.alpha.search.contracts import RegimeRuntimeSpec
from backtest.alpha.search.example import CODE, ENV, assumptions, hypothesis, register_bindings, variant
from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.models import StudyManifest, EvaluationUniverse
from backtest.discovery.research.execution_plan import StudyExecutionPlan, CampaignManifest
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.information_coefficient import RegimeSpec
from backtest.factors.contracts import FactSourceSpec
from backtest.factors.example import reference_binding, reference_graph
from backtest.factors.registry import FactorRegistry
from backtest.replay.contracts import timestamp
from backtest.replay.example import at, observation, exact, control, instrument
from .contracts import (LABELS, AlphaEconomicsSpec, ExecutionCostSpec, LatencyStressSpec, LiquidityMetricSpec, LiquidityMetricObservation,
    CapacitySpec, ExecutionFeasibilitySpec, AlphaRiskPolicySpec, EconomicsResearchPlan)
from .sources import seal_inputs, event_record, economics_snapshot, authenticate
from .governance import register_economics_search, economics_search_audit
from .artifacts import run_m11, verify_m11_bundle
from .evidence import write_m11_evidence, CLAIMS

AUDIT = "2026-01-04T00:00:00Z"


def context_variant():
    owner = instrument("BINANCE")
    sources = tuple(FactSourceSpec(1, "1", owner, "BOOK", field) for field in ("best_bid", "best_ask"))
    bindings = [reference_binding("m11-"+field, owner, max_age_us={"input":100000}) for field in ("bid", "ask")]
    bindings.append(reference_binding("m11-causal-spread", owner, operation="DIFFERENCE", max_age_us={"left":100000, "right":100000}))
    bindings = tuple(replace(b, implementation=FeatureImplementation("synthetic-reference", "1", "factors/reference.py"), binding_id="") for b in bindings)
    ports = [{"input":s.fact_source_id} for s in sources] + [{"left":bindings[1].feature.feature_id, "right":bindings[0].feature.feature_id}]
    graph = reference_graph(bindings, ports, sources)
    regime = RegimeRuntimeSpec(regime=RegimeSpec("M11 synthetic quote spread", ("NORMAL", "STRESS")), family="LIQUIDITY", causality_class="CAUSAL_ONLINE",
        input_feature_id=bindings[-1].feature.feature_id, scope=owner, low_threshold=.005, high_threshold=.02,
        minimum_duration_us=0, delay_us=0, max_age_us=100000, quality_policy="CONSERVATIVE")
    broad = variant()
    return replace(broad, graph=graph, bindings=bindings, sources=sources, transforms={}, artifacts=(), regimes=(regime,),
        regime_condition=None, output_feature_id=bindings[-1].feature.feature_id, anchor=at(180000), end=at(191000), max_history=512, max_observations=4096,
        sample_policy=replace(broad.sample_policy, boundary=at(180000), minimum_spacing_us=0, sample_policy_id=""), search_variant_id="")


def market_inputs(root, rows, *, reverse=False):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    context = context_variant()
    registry = FactorRegistry(root/"registry", Path(backtest.__file__).parent)
    register_bindings(registry, context.bindings)
    metric = LiquidityMetricSpec(instrument=instrument("BINANCE"), units="QUOTE_NOTIONAL", currency="USDT", window_us=60000000, max_age_us=1000000)
    events, liquidity = [], []
    for n, alpha in enumerate(rows):
        ms = 180000 + n*1000
        signed = alpha.value or 0.
        base = 100.
        for delta, fraction in ((0, 0.), (10, .1), (50, .35), (100, .8), (500, 1.3)):
            when = ms+delta
            price = base*(1+signed*fraction)
            events += [observation(when, price=price, ordinal=when), observation(when, "OKX", price=price+.1, ordinal=when)]
            if n == 3: continue  # Last valid book is too old at this whole decision.
            if n == 4:
                if delta == 0: events.append(control(when, when*10, cycle="stress-reset"))
                continue
            width = .12 if n >= 5 else .001
            cycle = "m11-"+str(when)
            events.append(control(when, when*10, event="BOOTSTRAP_START", cycle=cycle))
            for ordinal, event in ((when*10+1, "delta"), (when*10+2, "snapshot")):
                e = exact(when, ordinal, venue="binance", event=event, seq=10, bid=f"{price-width/2:.8f}", ask=f"{price+width/2:.8f}", cycle=cycle)
                if n == 2: e = replace(e, quality="DEGRADED", quality_reasons=("SYNTHETIC_DEGRADED",))
                events.append(e)
        liquidity.append(LiquidityMetricObservation(spec=metric, window_end=at(ms), available_time=at(ms), value=1000000., quality="HEALTHY", missing_reason="AVAILABLE"))
    events.append(observation(190000, price=100.2, ordinal=190000))
    # Ordering within each available-time cohort carries no cross-venue meaning.
    events = sorted(reversed(events) if reverse else events, key=lambda e:e.available_time)
    write_json(root/"events.json", [event_record(e) for e in sorted(events, key=lambda e:(e.available_time, e.event_id))])
    write_json(root/"liquidity.json", [r.to_record() for r in liquidity])
    seal = seal_inputs(root, kind="SYNTHETIC_MARKET", locations=dict(events="events.json", liquidity="liquidity.json", registry="registry"))
    return context, metric, events, liquidity, seal


def session_for(plan, planner):
    snap = plan.evaluation_snapshot
    split = dict(economics_plan_id=plan.economics_research_plan_id)
    study = StudyManifest(1, hypothesis().hypothesis_id, plan.target_feature_id, snap.dataset_snapshot_id, "M11_SYNTHETIC_ECONOMICS",
        EvaluationUniverse(snap.symbols, snap.venues, snap.start_time, snap.end_time), split, (), ("1s",), {"method":"DESCRIPTIVE_ONLY"}, "EXPLICIT_NULL", AUDIT)
    execution = StudyExecutionPlan(1, study.study_id, study.hypothesis_id, study.feature_id, snap.dataset_snapshot_id, assumptions().assumption_manifest_id,
        "AVAILABLE_TIME", [{"kind":"M11_ORIGINAL_HORIZON_REALIZED_EDGE", "horizon_seconds":plan.spec.horizon_seconds, "information_cutoff":plan.information_cutoff}],
        split, split, {}, {}, {}, plan.spec.feasibility.to_record(), {}, "M11_ECONOMICS_V1", 731)
    return GovernedStudySession(execution, study, planner.trials, planner.contamination, CODE, ENV)


@research_operation
def prepare(root, *, reverse=False):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    upstream = prepare_m10(root/"upstream", reverse=reverse)
    execute_m10(upstream)
    seal = seal_inputs(root/"upstream", kind="M10", locations=dict(governance="governance", trials="trials", inspections="inspections.jsonl"))
    bundle = json_record(root/"upstream/apply-3", "manifest.json")
    rows = tuple(CombinedAlphaObservation.from_record(r) for r in json_record(root/"upstream/apply-3", "outputs/combined-alpha.json") if at(180000) <= r["evaluation_time"] < at(190000))
    context, metric, events, liquidity, market = market_inputs(root/"market", rows, reverse=reverse)
    base = AlphaEconomicsSpec(source_kind="COMBINED_ALPHA", source_spec_id=rows[0].combination_spec_id, instrument=rows[0].instrument, horizon_seconds=1.,
        cost=ExecutionCostSpec(fee_schedule_version="SYNTHETIC_TAKER_V1", fee_bps=.05, slippage_bps=.05,
            impact_model="FIXED_LINEAR_IMPACT_PROXY", impact_bps_at_unit=.01, impact_unit_notional=1000.),
        latency=LatencyStressSpec(delays_us=(0,10000,50000,100000,500000)),
        capacity=CapacitySpec(liquidity=metric, test_notionals=(1000.,5000.,20000.), participation_rate=.01),
        feasibility=ExecutionFeasibilitySpec(minimum_gross_bps=0., minimum_net_bps=0., maximum_spread_bps=5., maximum_delay_us=500000,
            alpha_max_age_us=500000, book_max_age_us=100000), risk=AlphaRiskPolicySpec(), regime_context=context)
    expensive = replace(base, cost=replace(base.cost, fee_bps=100., execution_cost_spec_id=""), alpha_economics_spec_id="")
    unknown = replace(base, cost=replace(base.cost, impact_model="IMPACT_NOT_MODELLED", impact_bps_at_unit=None, impact_unit_notional=None, execution_cost_spec_id=""), alpha_economics_spec_id="")
    permissive = replace(base, feasibility=replace(base.feasibility, quality_policy="CONSERVATIVE", execution_feasibility_spec_id=""), alpha_economics_spec_id="")
    floor = replace(unknown, cost=replace(unknown.cost, completeness="KNOWN_COST_FLOOR", execution_cost_spec_id=""), alpha_economics_spec_id="")
    raw_spec_id = upstream["contexts"][0]["raw"].raw_alpha_spec_id
    raw_rows = tuple(r for r in upstream["auth"]["rows"] if r.raw_alpha_spec_id == raw_spec_id and r.evaluation_time in {v.evaluation_time for v in rows[:2]})
    raw_spec = replace(base, source_kind="RAW_ALPHA", source_spec_id=raw_spec_id, alpha_economics_spec_id="")
    # Explicit cases, never an implicit cross product or a result-selected winner.
    cases = (("small", base, 0, 1000., rows[:2]), ("medium", base, 0, 5000., rows[:2]),
        ("large", base, 0, 20000., rows[:2]), ("consumed-edge", expensive, 0, 1000., rows[:2]),
        ("unknown-impact", unknown, 0, 1000., rows[:2]), ("known-floor", floor, 0, 1000., rows[:2]),
        ("delay-10", base, 10000, 1000., rows[:2]), ("delay-50", base, 50000, 1000., rows[:2]),
        ("delay-100", base, 100000, 1000., rows[:2]), ("delay-500", base, 500000, 1000., rows[:2]),
        ("all-regimes", base, 0, 1000., rows), ("degraded", permissive, 0, 1000., rows[2:3]), ("raw-channel", raw_spec, 0, 1000., raw_rows))
    references = dict(upstream="upstream/economics-authority.json", market="market/economics-authority.json", combination_bundle="apply-3")
    planner = planner_at(root)
    registrations, names = {}, {}
    for name, spec, delay, size, selected in cases:
        plan = EconomicsResearchPlan(spec=spec, evaluation_snapshot=economics_snapshot(selected, events, liquidity), upstream_authority_id=seal["authority_id"],
            combination_bundle_id=bundle["combination_bundle_id"], market_authority_id=market["authority_id"], source_observation_ids=tuple(getattr(r, r._id_field) for r in selected),
            evaluation_times=tuple(r.evaluation_time for r in selected), delay_us=delay, test_notional=size, information_cutoff=at(191000),
            target_feature_id=upstream["contexts"][0]["bindings"][0].feature.feature_id,
            m7_graph_id=upstream["contexts"][0]["graph"].component_graph_id, m7_scope_id=upstream["contexts"][0]["graph"].scope.scope_id)
        session = session_for(plan, planner)
        registrations[session.plan.execution_plan_id] = (plan, session, assumptions(), references)
        names[plan.economics_research_plan_id] = name
        inherit_exposure(planner, authenticate(plan, root=root, references=references))
    vectors = {pid:p.choices() for pid,(p,*_) in registrations.items()}
    dimensions = {k:tuple(json.loads(b) for b in sorted({canonical_json_bytes(v[k]) for v in vectors.values()})) for k in next(iter(vectors.values()))}
    campaign = CampaignManifest(1, "M11 explicit economics scenarios", "M11_SYNTHETIC_V1", tuple(sorted(vectors)),
        {"method":"DESCRIPTIVE_ONLY", "attempts_per_variant":2}, AUDIT, "REGISTERED")
    space = SearchSpaceSpec(1, "M11_V1", campaign, dimensions, vectors, AUDIT, prior_inspection_ids=tuple(sorted(r.inspection_id for r in planner.contamination.records())))
    register_economics_search(planner, space, registrations, authority_root=root)
    return dict(root=root, upstream=upstream, planner=planner, space=space, registrations=registrations, names=names)


@research_operation
def execute(context):
    root, planner, space = (context[k] for k in ("root", "planner", "space"))
    results = []
    for n, (pid, (plan, session, _, references)) in enumerate(sorted(context["registrations"].items())):
        name = context["names"][plan.economics_research_plan_id]
        manifest = run_m11(plan, planner=planner, session=session, search_space_id=space.search_space_id,
            authority_root=root, output_root=root/name, audit_time=f"2026-01-04T00:01:{n:02d}Z")
        verify_m11_bundle(root/name, planner=planner, authority_root=root)
        results.append(dict(name=name, bundle_id=manifest["m11_bundle_id"], **json_record(root/name, "evidence/m11-evidence.json")))
    audit = economics_search_audit(planner, space.search_space_id)
    write_json(root/"search-audit.json", audit)
    summary = dict(labels=LABELS, search_space_id=space.search_space_id, attempts=len(audit["attempts"]), results=results, orders=0)
    write_json(root/"summary.json", summary)
    m7_bridge(context)
    return summary


def m7_bridge(context):
    root = context["root"]
    source = context["upstream"]["contexts"][0]
    manifest = write_m11_evidence(root, "m7-evidence.json", bundle_root=root/"small", planner=context["planner"], authority_root=root, graph=source["graph"])
    digest = hashlib.sha256((root/"m7-evidence.json").read_bytes()).hexdigest()
    reqs = tuple(EvidenceRequirement(1, "M11_V1", manifest["component_id"], c, c, source["graph"].scope.scope_id) for c in sorted(CLAIMS))
    links = tuple(EvidenceLink(1, "M11_V1", r, manifest["artifact_id"], digest, "SUPPORTED") for r in reqs)
    evidence = EvidenceGraphSpec(1, "M11_V1", tuple(source["evidence"].requirements)+reqs, tuple(source["evidence"].links)+links, AUDIT)
    index = EvidenceArtifactIndex(entries={**source["index"].entries, manifest["artifact_id"]:dict(root="economics", manifest="m7-evidence.json", sha256=digest, family="M11_ECONOMICS")})
    run = EvidenceResolver(index, {"evidence":source["root"], "economics":root}).resolve(source["graph"], source["policy"], evidence, source["selection"], search_artifact_id=source["search_artifact_id"])
    resolved = [r["payload"] for r in run.resolved.payload["links"] if r["payload"]["artifact_id"] == manifest["artifact_id"]]
    assert len(resolved) == len(CLAIMS) and all(r["authentication_status"] == "VERIFIED" for r in resolved), resolved
    write_promotion_bundle(run, root/"m7-economics")
    context["m7_run"] = run


@research_operation
def campaign(root, *, reverse=False): return execute(prepare(root, reverse=reverse))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reverse", action="store_true")
    args = parser.parse_args()
    print(json.dumps(campaign(args.output, reverse=args.reverse), indent=2))
