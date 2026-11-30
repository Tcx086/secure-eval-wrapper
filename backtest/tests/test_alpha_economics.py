"""M11 synthetic mechanics and authority checks, never empirical alpha evidence."""
import hashlib
import json
import shutil
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backtest.alpha.economics import *
from backtest.alpha.economics.contracts import STAGE, INCOMPLETE
from backtest.alpha.economics.costs import entry_cost, capacity_evidence
from backtest.alpha.economics.example import market_inputs, session_for
from backtest.alpha.economics.runtime import EconomicsRuntime
from backtest.alpha.economics.sources import economics_snapshot, authenticate
from backtest.alpha.expression.contracts import RawAlphaObservation
from backtest.discovery.identity import semantic_id, canonical_json_bytes
from backtest.discovery.validation import DiscoveryValidationError
from backtest.replay.example import at, instrument, observation
from backtest.replay.sources import EventReplaySource
from backtest.replay.state import BookView, InstrumentView
from backtest.factors.registry import FactorRegistry

ERROR = (ValueError, DiscoveryValidationError)


def ident(prefix, n=0): return semantic_id(prefix, {"synthetic_helper_only":n})


def cost_spec(**kw):
    return ExecutionCostSpec(fee_schedule_version="synthetic-v1", fee_bps=1., slippage_bps=1., **kw)


def policy(**kw):
    values = dict(minimum_gross_bps=0., minimum_net_bps=0., maximum_spread_bps=10., maximum_delay_us=500000,
        alpha_max_age_us=500000, book_max_age_us=100000)
    return ExecutionFeasibilitySpec(**{**values, **kw})


def book(**kw):
    values = dict(trust="LIVE", best_bid="99.98", best_ask="100.02", last_available_time=at(180000), age_microseconds=0,
        stale=False, quality="HEALTHY", reasons=())
    from backtest.discovery.data.quality import QualityStatus
    values.update(kw)
    values["quality"] = QualityStatus(values["quality"])
    return InstrumentView({}, BookView(**values))


@pytest.mark.parametrize("side", [1, -1])
def test_cost_decomposition_and_short_sign(side):
    c = entry_cost(cost_spec(), policy(), book(), at=at(180000), side=side, notional=1000., source_id=ident("raw-alpha-observation"), reference_max_age_us=100000).payload
    assert c["components"]["spread"] == pytest.approx(2.)
    assert c["components"]["slippage"] == pytest.approx(1.+side*.0002)
    assert c["components"]["fee"] > 0 and c["components"]["impact"] is None
    assert c["unknown_cost_components"] == ("impact",) and c["cost_status"] == "INCOMPLETE"
    assert c["total_known_cost"] == pytest.approx(sum(v for v in c["components"].values() if v is not None))


@pytest.mark.parametrize("change,reason", [({"trust":"UNTRUSTED"}, "UNTRUSTED_BOOK"), ({"age_microseconds":100001}, "STALE_BOOK"),
    ({"quality":"DEGRADED"}, "QUALITY_REJECTED"), ({"quality":"INVALID"}, "QUALITY_REJECTED"), ({"best_ask":None}, "UNTRUSTED_BOOK")])
def test_unusable_book_has_unknown_spread(change, reason):
    c = entry_cost(cost_spec(), policy(), book(**change), at=at(180000), side=1, notional=1000., source_id=ident("raw-alpha-observation"), reference_max_age_us=100000).payload
    assert c["components"]["spread"] is None and c["book_status"] == reason


@pytest.mark.parametrize("change", [dict(fidelity="L2"), dict(slippage_bps=-1), dict(fee_bps=float("nan")), dict(slippage_bps=float("inf")),
    dict(slippage_bps=10000), dict(required_components=("fee",)), dict(impact_model="LEARNED"), dict(cost_scope="ROUNDTRIP_GUARANTEED")])
def test_invalid_cost_policy(change):
    with pytest.raises(ERROR): replace(cost_spec(), **change, execution_cost_spec_id="")


@pytest.fixture
def lower(tmp_path):
    import backtest
    rows = tuple(RawAlphaObservation(raw_alpha_spec_id=ident("raw-alpha-spec"), source_prediction_id=ident("prediction-observation", n),
        evaluation_time=at(180000+n*1000), available_time=at(180000+n*1000), instrument=instrument("BINANCE"), horizon_seconds=1.,
        value=.001, units="DECIMAL_RETURN", quality="HEALTHY", missing_reason="AVAILABLE") for n in range(10))
    context, metric, events, liquidity, seal = market_inputs(tmp_path/"market", rows)
    s = AlphaEconomicsSpec(source_kind="RAW_ALPHA", source_spec_id=rows[0].raw_alpha_spec_id, instrument=rows[0].instrument, horizon_seconds=1.,
        cost=cost_spec(impact_model="FIXED_LINEAR_IMPACT_PROXY", impact_bps_at_unit=.1, impact_unit_notional=1000.),
        latency=LatencyStressSpec(delays_us=(0,10000,50000,100000,500000)), capacity=CapacitySpec(liquidity=metric, test_notionals=(1000.,20000.), participation_rate=.01),
        feasibility=policy(), risk=AlphaRiskPolicySpec(), regime_context=context)
    selected = rows[:2]
    p = EconomicsResearchPlan(spec=s, evaluation_snapshot=economics_snapshot(selected, events, liquidity), upstream_authority_id=ident("economics-input-authority"),
        combination_bundle_id=ident("combination-bundle"), market_authority_id=seal["authority_id"], source_observation_ids=tuple(r.raw_alpha_observation_id for r in selected),
        evaluation_times=tuple(r.evaluation_time for r in selected), delay_us=0, test_notional=1000., information_cutoff=at(191000),
        target_feature_id=ident("feature"), m7_graph_id=ident("component-graph"), m7_scope_id=ident("evidence-scope"))
    diagnostics = {"fixture":dict(decision=dict(scopes={"ALL":dict(tail={"status":"MEASURED", "joint_lower_rate":.1, "joint_upper_rate":.1}, raw_correlation=.4)}))}
    auth = dict(rows=selected, events=tuple(events), source=EventReplaySource.synthetic(events), liquidity=tuple(liquidity),
        registry=FactorRegistry(tmp_path/"market/registry", Path(backtest.__file__).parent), diagnostics=diagnostics)
    return p, auth, rows


def evaluate(p, auth):
    r = EconomicsRuntime(p, auth)
    r.run()
    return r


def changed_spec(p, **kw): return replace(p, spec=replace(p.spec, **kw, alpha_economics_spec_id=""), economics_research_plan_id="")


def test_gross_separate_complete_net_and_no_orders(lower):
    p, auth, _ = lower
    r = evaluate(p, auth)
    e = r.economics[0].payload
    assert e["gross_expected_edge"] == 10.
    assert e["full_net_edge"] == pytest.approx(10-e["total_known_cost"])
    assert e["break_even_total_cost"] == 10 and e["notional_units"] == "QUOTE_NOTIONAL"
    assert r.feasibility[0].payload["status"] == "PASS"
    assert r.documents()["evidence/m11-evidence.json"]["stage"] == STAGE
    assert all(v.payload["timing_interpretation"] == "SIMULATED_DELAY_STRESS" for v in r.economics)
    assert "order" not in e and "portfolio_weight" not in e
    assert auth["rows"][0].value == .001


@pytest.mark.parametrize("mode", ["KNOWN_COST_FLOOR", "FULL_REQUIRED_COST_MODEL"])
def test_unknown_impact_never_full_net(lower, mode):
    p, auth, _ = lower
    p = changed_spec(p, cost=cost_spec(completeness=mode))
    r = evaluate(p, auth)
    assert r.economics[0].payload["net_edge_before_unknown_costs"] > 0
    assert r.economics[0].payload["full_net_edge"] is None
    assert r.feasibility[0].payload["status"] != "PASS"
    assert r.documents()["evidence/m11-evidence.json"]["stage"] == INCOMPLETE


def test_capacity_known_unit_size_curve_and_missing(lower):
    p, auth, _ = lower
    small = evaluate(p, auth)
    large = evaluate(replace(p, test_notional=20000., economics_research_plan_id=""), auth)
    assert small.capacities[0].payload["capacity_proxy"] == 10000.
    assert small.feasibility[0].payload["gates"]["capacity"] == "PASS"
    assert large.feasibility[0].payload["gates"]["capacity"] == "FAIL"
    missing = evaluate(p, {**auth, "liquidity":()})
    assert missing.capacities[0].payload["capacity_proxy"] is None
    assert missing.capacities[0].payload["status"] == "INSUFFICIENT_EVIDENCE"
    assert missing.feasibility[0].payload["gates"]["capacity"] == "UNRESOLVED"


def test_capacity_future_stale_and_unknown_units(lower):
    p, auth, _ = lower
    metric = p.spec.capacity.liquidity
    for change in (dict(units="BASE_QUANTITY"), dict(units="USD_NOTIONAL", currency="USDT")):
        with pytest.raises(ERROR): replace(metric, **change, liquidity_metric_spec_id="")
    for rows, at_time in ((auth["liquidity"][1:], at(180000)), (auth["liquidity"][:1], at(182000))):
        result = capacity_evidence(p.spec.capacity, rows, at_time, 1000., "HEALTHY_ONLY", True)
        assert result.payload["capacity_proxy"] is None
    with pytest.raises(ERROR): replace(auth["liquidity"][0], available_time=at(179999), liquidity_metric_observation_id="")


def test_delay_decay_and_original_target_maturity(lower):
    p, auth, _ = lower
    results = [evaluate(replace(p, delay_us=d, economics_research_plan_id=""), auth) for d in (0,100000,500000)]
    edge = [r.economics[0].payload["delay_adjusted_expected_edge"] for r in results]
    assert edge[0] > edge[1] > edge[2]
    assert edge[-1] < 0 and results[-1].feasibility[0].payload["status"] == "FAIL"
    assert {r.latency[0].payload["original_target_time"] for r in results} == {at(181000)}
    assert results[-1].latency[0].payload["available_time"] > results[-1].economics[0].payload["available_time"]
    with pytest.raises(ERROR, match="immature"): replace(p, information_cutoff=at(181500), economics_research_plan_id="")


def test_after_arrival_future_vs_between_decision_arrival(lower):
    p, auth, _ = lower
    p = replace(p, delay_us=100000, economics_research_plan_id="")
    original = evaluate(p, auth)
    # Change only later TRADE facts: arrival cost/edge is fixed, mature target differs.
    def mutate(after):
        events = [observation(int((datetime.fromisoformat(e.available_time.replace("Z", "+00:00"))-datetime(2024,1,1,tzinfo=timezone.utc)).total_seconds()*1000),
            price=120., ordinal=e.ordinal) if e.kind == "TRADE" and e.instrument == p.spec.instrument and e.available_time >= after else e for e in auth["events"]]
        return {**auth, "events":events, "source":EventReplaySource.synthetic(events)}
    future = evaluate(p, mutate(at(180500)))
    assert original.economics[0] == future.economics[0] and original.costs[0] == future.costs[0]
    assert original.latency[0] != future.latency[0]
    # Removing quotes after decision changes arrival state rather than backdating it.
    events = [e for e in auth["events"] if not (at(180000) < e.available_time <= at(180100) and e.kind != "TRADE")]
    between = evaluate(p, {**auth, "events":events, "source":EventReplaySource.synthetic(events)})
    assert original.economics[0] != between.economics[0]


def test_restart_same_time_and_prefix(lower):
    p, auth, _ = lower
    full = evaluate(p, auth)
    partial = EconomicsRuntime(p, auth)
    replay = partial.run(stop_after=at(180500))
    resumed = EconomicsRuntime(p, auth, resume_boundary=partial.checkpoint())
    resumed.run(checkpoint=replay.checkpoint)
    assert resumed.documents() == full.documents()
    events = sorted(reversed(auth["events"]), key=lambda e:e.available_time)
    permuted = evaluate(p, {**auth, "events":events, "source":EventReplaySource.synthetic(events)})
    assert permuted.documents() == full.documents()
    assert [r for r in full.economics if r.payload["available_time"] <= at(180500)] == partial.economics
    assert [r for r in full.latency if r.payload["available_time"] <= at(180500)] == partial.latency


def test_regimes_stale_untrusted_and_degraded(lower):
    p, auth, rows = lower
    allp = replace(p, source_observation_ids=tuple(r.raw_alpha_observation_id for r in rows), evaluation_times=tuple(r.evaluation_time for r in rows), economics_research_plan_id="")
    healthy = evaluate(allp, {**auth, "rows":rows})
    assert healthy.costs[3].payload["book_status"] == "STALE_BOOK"
    assert healthy.costs[4].payload["book_status"] == "UNTRUSTED_BOOK"
    assert healthy.economics[0].payload["regime_label"] == "NORMAL"
    assert healthy.economics[5].payload["regime_label"] == "STRESS"
    assert healthy.costs[5].payload["components"]["spread"] > healthy.costs[0].payload["components"]["spread"]
    permissive = changed_spec(allp, feasibility=policy(quality_policy="CONSERVATIVE"))
    result = evaluate(permissive, {**auth, "rows":rows})
    assert result.economics[2].payload["quality"] == "DEGRADED"
    one = replace(permissive, source_observation_ids=(rows[2].raw_alpha_observation_id,), evaluation_times=(rows[2].evaluation_time,), economics_research_plan_id="")
    conditional = evaluate(one, {**auth, "rows":(rows[2],)})
    assert conditional.documents()["risk/risk-assessment.json"][0]["payload"]["status"] == "CONDITIONAL"
    regime = replace(p.spec.regime_context.regimes[0], causality_class="DESCRIPTIVE_EX_POST", regime_runtime_id="")
    context = replace(p.spec.regime_context, regimes=(regime,), search_variant_id="")
    with pytest.raises(ERROR, match="causal"): changed_spec(p, regime_context=context)


def test_future_alpha_fail_and_missing_alpha_retained(lower):
    p, auth, _ = lower
    future = replace(auth["rows"][0], available_time=at(180001), raw_alpha_observation_id="")
    with pytest.raises(ERROR, match="unavailable"): evaluate(p, {**auth, "rows":(future, auth["rows"][1])})
    missing = replace(auth["rows"][0], value=None, missing_reason="UPSTREAM_MISSING", raw_alpha_observation_id="")
    runtime = evaluate(p, {**auth, "rows":(missing, auth["rows"][1])})
    assert runtime.economics[0].payload["full_net_edge"] is None and len(runtime.economics) == 2
    assert runtime.feasibility[0].payload["status"] == "FAIL"


def test_policy_identity_bounds_and_immutable_outputs(lower):
    p, auth, _ = lower
    for spec_change in (dict(cost=replace(p.spec.cost, fee_bps=2., execution_cost_spec_id="")),
        dict(risk=replace(p.spec.risk, maximum_tail_cooccurrence=.5, alpha_risk_policy_spec_id="")),
        dict(feasibility=policy(minimum_net_bps=1.))):
        new = changed_spec(p, **spec_change)
        assert new.spec.alpha_economics_spec_id != p.spec.alpha_economics_spec_id and new.choices() != p.choices()
    with pytest.raises(ERROR): replace(p, delay_us=999, economics_research_plan_id="")
    with pytest.raises(ERROR): replace(p, test_notional=999, economics_research_plan_id="")
    with pytest.raises(ERROR): LatencyStressSpec(delays_us=tuple(range(17)))
    result = evaluate(p, auth).economics[0]
    assert AlphaEconomicsObservation.from_record(result.to_record()) == result
    with pytest.raises(TypeError): result.payload["full_net_edge"] = 123


def test_missing_stress_evidence_is_not_invented(lower):
    p, auth, _ = lower
    p = changed_spec(p, risk=replace(p.spec.risk, maximum_stress_dependence=.8, alpha_risk_policy_spec_id=""))
    risk = evaluate(p, auth).documents()["risk/risk-assessment.json"][0]["payload"]
    assert risk["raw_diagnostics"]["stress_dependence"] is None and risk["status"] == "INSUFFICIENT_EVIDENCE"
    assert risk["checks"]["stress_dependence"] == "UNRESOLVED"


def test_short_net_subtracts_cost_and_l0_cannot_claim_spread(lower):
    p, auth, _ = lower
    rows = tuple(replace(r, value=-.001, raw_alpha_observation_id="") for r in auth["rows"])
    runtime = evaluate(p, {**auth, "rows":rows})
    row = runtime.economics[0].payload
    assert row["gross_expected_edge"] == -10. and row["full_net_edge"] == pytest.approx(10.-row["total_known_cost"])
    p = changed_spec(p, cost=replace(p.spec.cost, fidelity="L0", execution_cost_spec_id=""))
    l0 = evaluate(p, auth)
    assert l0.costs[0].payload["components"]["spread"] is None and l0.economics[0].payload["full_net_edge"] is None
    assert l0.feasibility[0].payload["status"] != "PASS"


def test_risk_rejects_sanity_limit_and_capacity_unknown_is_insufficient(lower):
    p, auth, _ = lower
    p = changed_spec(p, risk=replace(p.spec.risk, maximum_forecast_bps=1., alpha_risk_policy_spec_id=""))
    result = evaluate(p, auth).documents()["risk/risk-assessment.json"][0]["payload"]
    assert result["status"] == "FAIL" and "forecast_magnitude_bps" in result["blocking_reasons"]
    p = changed_spec(p, risk=AlphaRiskPolicySpec())
    result = evaluate(p, {**auth, "liquidity":()}).documents()["risk/risk-assessment.json"][0]["payload"]
    assert result["status"] == "INSUFFICIENT_EVIDENCE" and result["checks"]["capacity_sufficient"] == "UNRESOLVED"


def test_invalid_impact_currency_and_future_regime_rejected(lower):
    p, auth, _ = lower
    with pytest.raises(ERROR, match="units disagree"):
        changed_spec(p, cost=replace(p.spec.cost, notional_currency="BTC", execution_cost_spec_id=""))
    runtime = evaluate(p, auth)
    regime = runtime.context.regime_observations[-1]
    with pytest.raises(ERROR): regime.require_online(at(180000))


@pytest.fixture(scope="module")
def official(tmp_path_factory):
    from backtest.alpha.economics.example import prepare, execute
    c = prepare(tmp_path_factory.mktemp("m11")/"campaign")
    c["summary"] = execute(c)
    return c


def clone_planner(c, root):
    from backtest.alpha.combination.example_sources import planner_at
    for name in ("governance", "trials"): shutil.copytree(c["root"]/name, root/name)
    shutil.copy2(c["root"]/"inspections.jsonl", root/"inspections.jsonl")
    return planner_at(root)


def registered(c, name="small"):
    return next(v for v in c["registrations"].values() if c["names"][v[0].economics_research_plan_id] == name)


def test_official_campaign_all_cases_and_m7(official):
    c = official
    assert c["summary"]["attempts"] == 13 and c["summary"]["orders"] == 0
    result = {r["name"]:r for r in c["summary"]["results"]}
    assert set(result["small"]["feasibility_statuses"]) == {"PASS"}
    assert result["small"]["stage"] == STAGE and result["unknown-impact"]["stage"] == INCOMPLETE
    assert "PASS" not in result["unknown-impact"]["feasibility_statuses"]
    assert set(result["large"]["feasibility_statuses"]) == {"FAIL"}
    assert set(result["consumed-edge"]["feasibility_statuses"]) == {"FAIL"}
    assert result["degraded"]["risk_statuses"]["ALL"] == "CONDITIONAL"
    audit = economics_search_audit(c["planner"], c["space"].search_space_id)
    assert audit["attempt_slots"] == 26 and all(r["status"] == "COMPLETED" for r in audit["attempts"])
    assert audit["selection"] == "ALL_REGISTERED_VARIANTS_NO_BEST_HELPER" and audit["p_values"] is None
    assert c["m7_run"].decision.payload["stage"] == "MODEL_RESEARCH_ELIGIBLE"
    from backtest.alpha.evidence import verify_promotion_bundle
    verify_promotion_bundle(c["root"]/"m7-economics", artifact_roots={"evidence":c["upstream"]["contexts"][0]["root"], "economics":c["root"]})


def test_repeated_attempt_new_trial_same_economics(official, tmp_path):
    c = official
    planner = clone_planner(c, tmp_path)
    plan, *_ = registered(c)
    session = session_for(plan, planner)
    run_m11(plan, planner=planner, session=session, search_space_id=c["space"].search_space_id, authority_root=c["root"],
        output_root=tmp_path/"retry", audit_time="2026-01-05T00:00:00Z")
    verify_m11_bundle(tmp_path/"retry", planner=planner, authority_root=c["root"])
    assert (tmp_path/"retry/economics/net-edge.json").read_bytes() == (c["root"]/"small/economics/net-edge.json").read_bytes()
    assert session.trial.trial_id != registered(c)[1].trial.trial_id
    with pytest.raises(ERROR, match="budget"):
        run_m11(plan, planner=planner, session=session_for(plan, planner), search_space_id=c["space"].search_space_id,
            authority_root=c["root"], output_root=tmp_path/"third", audit_time="2026-01-05T00:01:00Z")


@pytest.mark.parametrize("failure", ["structural", "environment"])
def test_failure_statuses_and_retained_attempts(official, tmp_path, monkeypatch, failure):
    import backtest.alpha.economics.artifacts as artifacts
    c = official
    planner = clone_planner(c, tmp_path)
    plan, *_ = registered(c)
    session = session_for(plan, planner)
    if failure == "structural": plan = replace(plan, test_notional=5000., economics_research_plan_id="")
    else:
        def fail(*args, **kw): raise OSError("synthetic environment interruption")
        monkeypatch.setattr(artifacts, "authenticate", fail)
    with pytest.raises((OSError, *ERROR)):
        run_m11(plan, planner=planner, session=session, search_space_id=c["space"].search_space_id, authority_root=c["root"],
            output_root=tmp_path/"failed", audit_time="2026-01-05T00:00:00Z")
    assert session.trial.status.value == ("INVALID" if failure == "structural" else "ABORTED")
    # Invalid submitted plan remains charged to its registered execution slot.
    assert len(economics_search_audit(planner, c["space"].search_space_id)["attempts"]) == 14


@pytest.mark.parametrize("field,prefix", [("combination_bundle_id", "combination-bundle"), ("upstream_authority_id", "economics-input-authority"),
    ("market_authority_id", "economics-input-authority"), ("m7_graph_id", "component-graph")])
def test_external_authority_substitution_rejected(official, field, prefix):
    p, _, _, refs = registered(official)
    altered = replace(p, **{field:ident(prefix, 999)}, economics_research_plan_id="")
    with pytest.raises(ERROR): authenticate(altered, root=official["root"], references=refs)


def test_cached_external_bytes_reread(official):
    p, _, _, refs = registered(official)
    path = official["root"]/"upstream/sources/a/model.json"
    original = path.read_bytes()
    try:
        path.write_bytes(original+b" ")
        with pytest.raises(ERROR): authenticate(p, root=official["root"], references=refs)
    finally: path.write_bytes(original)


def test_rehashed_forgery_still_fails_replay(official, tmp_path):
    from backtest.alpha.economics.governance import journal
    from backtest.alpha.search.governance import _Entry
    c = official
    planner = clone_planner(c, tmp_path)
    root = tmp_path/"forged"
    shutil.copytree(c["root"]/"small", root)
    output = root/"economics/net-edge.json"
    rows = json.loads(output.read_text())
    row = AlphaEconomicsObservation.from_record(rows[0])
    rows[0] = replace(row, payload={**row.payload, "full_net_edge":999.}, observation_id="").to_record()
    output.write_bytes(canonical_json_bytes(rows))
    manifest = json.loads((root/"manifest.json").read_text())
    old_id = manifest.pop("m11_bundle_id")
    manifest["files"]["economics/net-edge.json"] = hashlib.sha256(output.read_bytes()).hexdigest()
    manifest["m11_bundle_id"] = semantic_id("m11-bundle", manifest)
    (root/"manifest.json").write_bytes(canonical_json_bytes(manifest))
    ledger = journal(planner, "results")
    entries = ledger.records()
    ledger.path.unlink()  # The test owns this copied journal only.
    for entry in entries:
        payload = dict(entry.payload)
        if payload["bundle_id"] == old_id: payload["bundle_id"] = manifest["m11_bundle_id"]
        ledger.append(_Entry(kind=entry.kind, payload=payload))
    with pytest.raises(ERROR, match="semantic replay"): verify_m11_bundle(root, planner=planner, authority_root=c["root"])


def test_no_overwrite_containment_and_unregistered_attempt(official, tmp_path):
    from backtest.alpha.combination.sources import path
    c = official
    p, *_ = registered(c)
    with pytest.raises(ERROR, match="new output"):
        run_m11(p, planner=c["planner"], session=session_for(p, c["planner"]), search_space_id=c["space"].search_space_id,
            authority_root=c["root"], output_root=c["root"]/"small", audit_time="2026-01-05T00:00:00Z")
    for name in ("../outside", "C:"+"/outside", "/outside"):
        with pytest.raises(ERROR): path(c["root"], name)
    with pytest.raises(ERROR, match="unregistered"):
        run_m11(p, planner=c["planner"], session=session_for(p, c["planner"]), search_space_id=ident("search-space", 999),
            authority_root=c["root"], output_root=tmp_path/"unregistered", audit_time="2026-01-05T00:00:00Z")


@pytest.mark.parametrize("failure", ["prior", "family", "parent"])
def test_search_exposure_and_ancestry_cannot_reset(official, tmp_path, failure):
    from backtest.alpha.architecture import SearchSpaceSpec
    from backtest.alpha.search.example import assumptions
    from backtest.discovery.research.execution_plan import CampaignManifest
    c = official
    planner = clone_planner(c, tmp_path)
    p, _, _, refs = registered(c)
    session = session_for(p, planner)
    vector = p.choices()
    campaign = CampaignManifest(1, "Explicit synthetic expansion", "RESET_FAMILY" if failure == "family" else "M11_SYNTHETIC_V1",
        (session.plan.execution_plan_id,), {"method":"DESCRIPTIVE_ONLY", "attempts_per_variant":1}, "2026-01-05T00:00:00Z", "REGISTERED")
    space = SearchSpaceSpec(1, "M11_V1", campaign, {k:(v,) for k,v in vector.items()}, {session.plan.execution_plan_id:vector}, "2026-01-05T00:00:00Z",
        parent_search_space_id=None if failure == "parent" else c["space"].search_space_id,
        prior_inspection_ids=() if failure == "prior" else tuple(v.inspection_id for v in planner.contamination.records()),
        expansion_reason=None if failure == "parent" else "Synthetic negative governance check")
    with pytest.raises(ERROR): register_economics_search(planner, space, {session.plan.execution_plan_id:(p,session,assumptions(),refs)}, authority_root=c["root"])


def test_registered_risk_failure_completed_and_unexecuted_variant_retained(official, tmp_path):
    from backtest.alpha.architecture import SearchSpaceSpec
    from backtest.alpha.search.example import assumptions
    from backtest.discovery.research.execution_plan import CampaignManifest
    c = official
    planner = clone_planner(c, tmp_path)
    original, _, _, refs = registered(c)
    p = changed_spec(original, risk=replace(original.spec.risk, maximum_forecast_bps=0., alpha_risk_policy_spec_id=""))
    session = session_for(p, planner)
    vector = p.choices()
    campaign = CampaignManifest(1, "Explicit risk limit case", "M11_SYNTHETIC_V1", (session.plan.execution_plan_id,),
        {"method":"DESCRIPTIVE_ONLY", "attempts_per_variant":1}, "2026-01-05T00:00:00Z", "REGISTERED")
    space = SearchSpaceSpec(1, "M11_V1", campaign, {k:(v,) for k,v in vector.items()}, {session.plan.execution_plan_id:vector}, "2026-01-05T00:00:00Z",
        parent_search_space_id=c["space"].search_space_id, prior_inspection_ids=tuple(v.inspection_id for v in planner.contamination.records()), expansion_reason="Preregistered sanity limit")
    register_economics_search(planner, space, {session.plan.execution_plan_id:(p,session,assumptions(),refs)}, authority_root=c["root"])
    audit = economics_search_audit(planner, space.search_space_id)
    assert len(audit["registered_variants"]) == 14 and sum(not v["executed"] for v in audit["registered_variants"]) == 1
    run_m11(p, planner=planner, session=session, search_space_id=space.search_space_id, authority_root=c["root"], output_root=tmp_path/"risk-failure", audit_time="2026-01-05T00:01:00Z")
    assert session.trial.status.value == "COMPLETED"
    evidence = json.loads((tmp_path/"risk-failure/risk/risk-assessment.json").read_text())
    assert evidence[0]["payload"]["status"] == "FAIL"


def test_public_api_and_no_optimizers():
    import backtest.api as api
    from backtest.alpha.search.governance import search_audit
    assert api.search_audit is search_audit and api.run_m11 is run_m11
    assert all(hasattr(api, name) for name in ("CostObservation", "AlphaEconomicsSpec", "AlphaRiskAssessment", "verify_m11_bundle"))
    assert not any(hasattr(EconomicsRuntime, name) for name in ("fit", "train", "best_size", "best_latency", "allocate", "place_order"))
