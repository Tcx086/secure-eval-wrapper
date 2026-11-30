"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY adversarial M5 checks."""
from dataclasses import FrozenInstanceError, replace
from itertools import groupby
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys

import pytest

from backtest.alpha.architecture import InteractionSpec
from backtest.alpha.contracts import FeatureSetSpec
from backtest.discovery.data.models import (FundingPayload, OpenInterestPayload, ReferencePricePayload,
    LiquidationPayload, TradePayload, BookLevel, OrderBookSnapshotPayload)
from backtest.discovery.data.quality import QualityStatus
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.validation import DiscoveryValidationError
from backtest.factors import (FactorCache, FactorDagEngine, FactorExecutionContext, FactorMissingReason,
    FactorObservation, FactorObserver, FactorRegistry, FactorValue, FactSourceSpec)
from backtest.factors.artifacts import write_factor_artifacts, verify_factor_artifacts
from backtest.factors.example import campaign, reference_binding, reference_graph
from backtest.replay.contracts import CausalCohort, TimerSpec
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.example import at, campaign_events, control, exact, instrument, observation
from backtest.replay.sources import EventReplaySource
from backtest.replay.state import MarketState

ROOT = Path(__file__).resolve().parents[1] / "factors"
BTC, OKX, ETH = instrument("BINANCE"), instrument("OKX"), instrument("BINANCE", "ETHUSDT")


def source(owner=BTC, kind="TRADE", field="price"):
    return FactSourceSpec(1, "1", owner, kind, field)


def build(tmp_path, bindings=None, ports=None, sources=None, **kwargs):
    bindings = bindings or [reference_binding("last", BTC)]
    sources = sources or [source()]
    ports = ports or [{"input": sources[0].fact_source_id}]
    registry = FactorRegistry(tmp_path / "registry", ROOT)
    for b in bindings:
        registry.register(b, recorded_at=at(0))
    graph = reference_graph(bindings, ports, sources)
    engine = FactorDagEngine(graph, registry, sources, anchor=at(0), replay_input_id="synthetic-input-1", **kwargs)
    return engine, registry


def drive(engine, rows, timers=()):
    state = MarketState(stale_after_us=1, max_instruments=128, max_book_levels=1000)
    times = sorted({e.available_time for e in rows} | {t.scheduled_time for t in timers})
    for now in times:
        cohort = CausalCohort(now, frozenset(e for e in rows if e.available_time == now),
                             tuple(t for t in timers if t.scheduled_time == now))
        state.apply(cohort)
        engine.evaluate(cohort, state.view(now))
    return engine.observations


def timer(ms, name="tick"):
    return TimerSpec(name, at(ms), "synthetic-factor-observer")


def select(engine, name, ms):
    fid = next(b.feature.feature_id for b, _ in engine.nodes.values() if b.feature.name == name)
    return next(o for o in engine.observations if o.feature_id == fid and o.evaluation_time == at(ms))


def trade(ms, *, size=1, side="BUY", ordinal=None, venue="BINANCE", symbol="BTCUSDT", price=100):
    return observation(ms, venue, symbol, payload=TradePayload(price, size, side), ordinal=ordinal)


def test_registry_exact_historical_binding_and_append_only_status(tmp_path):
    engine, registry = build(tmp_path)
    binding = next(iter(engine.nodes.values()))[0]
    resolved, evaluator = registry.resolve(binding.feature.feature_id, binding.implementation.implementation_id,
                                           binding.implementation_sha256)
    assert resolved == binding and callable(evaluator)
    with pytest.raises(DiscoveryValidationError, match="duplicate"):
        registry.register(binding, recorded_at=at(0))
    for status in ("ACTIVE", "DEPRECATED", "RETIRED"):
        registry.set_status(binding.binding_id, status, recorded_at=at(10))
    assert registry.lifecycle()[binding.binding_id].status == "RETIRED"
    assert registry.features.get(binding.feature.feature_id) == binding.feature
    newer = replace(binding, implementation=replace(binding.implementation, version="2", implementation_id=""), binding_id="")
    registry.register(newer, recorded_at=at(20))
    assert registry.resolve_graph(engine.graph, engine.sources.values())[1][binding.feature.feature_id][0] == binding
    assert len(registry.bindings.records()) == 2
    with pytest.raises(DiscoveryValidationError, match="transition"):
        registry.set_status(binding.binding_id, "ACTIVE", recorded_at=at(30))
    reopened = FactorRegistry(tmp_path / "registry", ROOT)
    assert reopened.resolve(binding.feature.feature_id, binding.implementation.implementation_id,
                             binding.implementation_sha256)[0] == binding


@pytest.mark.parametrize("fault", ["feature", "implementation", "hash", "semantics", "runtime", "path", "dependency", "symlink"])
def test_registry_rejects_unverified_bindings(tmp_path, fault):
    engine, registry = build(tmp_path)
    binding = next(iter(engine.nodes.values()))[0]
    if fault in {"feature", "implementation", "hash"}:
        args = [binding.feature.feature_id, binding.implementation.implementation_id, binding.implementation_sha256]
        index = {"feature": 0, "implementation": 1, "hash": 2}[fault]
        args[index] = ("feature:" if index == 0 else "feature-implementation:" if index == 1 else "") + "0" * 64
        with pytest.raises(DiscoveryValidationError):
            registry.resolve(*args)
        return
    impl_root = tmp_path / "impl"
    impl_root.mkdir()
    (impl_root / "reference.py").write_bytes((ROOT / "reference.py").read_bytes())
    if fault == "semantics":
        binding = replace(binding, feature=replace(binding.feature, description="changed semantics", feature_id=""), binding_id="")
    elif fault == "runtime":
        binding = replace(binding, runtime_code="GIT_CLEAN:" + "0" * 40, binding_id="")
    elif fault == "path":
        binding = replace(binding, implementation=FeatureImplementation("bad", "1", "../reference.py"), binding_id="")
    elif fault == "dependency":
        code = b"import unregistered_helper\n"
        (impl_root / "reference.py").write_bytes(code)
        binding = replace(binding, implementation_sha256=hashlib.sha256(code).hexdigest(), binding_id="")
    elif fault == "symlink":
        # A junction is a symlink-equivalent directory escape on Windows without
        # developer-mode privileges. Use pathlib symlinks when available.
        try:
            (impl_root / "escape").symlink_to(ROOT, target_is_directory=True)
        except OSError:
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(impl_root / "escape"), str(ROOT)], capture_output=True)
            assert result.returncode == 0, result.stderr
        binding = replace(binding, implementation=FeatureImplementation("bad", "1", "escape/reference.py"), binding_id="")
    with pytest.raises(DiscoveryValidationError):
        FactorRegistry(tmp_path / "bad-registry", impl_root).register(binding, recorded_at=at(0))


def test_source_bytes_rechecked_even_for_cached_evaluator(tmp_path):
    impl = tmp_path / "impl"
    impl.mkdir()
    path = impl / "reference.py"
    path.write_bytes((ROOT / "reference.py").read_bytes())
    b = reference_binding("last", BTC)
    registry = FactorRegistry(tmp_path / "r", impl)
    registry.register(b, recorded_at=at(0))
    path.write_bytes(path.read_bytes() + b"\n# changed\n")
    with pytest.raises(DiscoveryValidationError, match="SHA256"):
        registry.resolve(b.feature.feature_id, b.implementation.implementation_id, b.implementation_sha256)


@pytest.mark.parametrize("fault", ["cycle", "unknown", "ports", "extra_fact", "missing_fact", "output", "hash", "type", "extra_node"])
def test_frozen_graph_safety(tmp_path, fault):
    engine, registry = build(tmp_path)
    graph = engine.graph
    fid = graph.feature_set.features[0].feature_id
    with pytest.raises(DiscoveryValidationError):
        if fault == "cycle":
            b = reference_binding("cycle", BTC, operation="DIFFERENCE")
            reference_graph([b], [{"left": b.feature.feature_id, "right": next(iter(engine.sources))}], list(engine.sources.values()))
        elif fault == "unknown":
            replace(graph, input_bindings={fid: {"input": "feature:" + "0" * 64}}, factor_graph_id="")
        elif fault == "ports":
            replace(graph, input_bindings={fid: {"wrong": next(iter(engine.sources))}}, factor_graph_id="")
        elif fault == "output":
            replace(graph, output_feature_ids=("feature:" + "0" * 64,), factor_graph_id="")
        elif fault in {"extra_fact", "missing_fact"}:
            registry.resolve_graph(graph, [*engine.sources.values(), source(ETH)] if fault == "extra_fact" else [])
        elif fault == "hash":
            registry.resolve_graph(replace(graph, implementation_sha256={fid: "0" * 64}, factor_graph_id=""), engine.sources.values())
        elif fault == "type":
            s = source(field="trades")
            registry.resolve_graph(reference_graph([engine.nodes[fid][0]], [{"input": s.fact_source_id}], [s]), [s])
        else:
            extra = reference_binding("unregistered", ETH)
            registry.resolve_graph(reference_graph([engine.nodes[fid][0], extra],
                [{"input": next(iter(engine.sources))}] * 2, list(engine.sources.values())), engine.sources.values())


def test_topology_shared_upstream_interaction_transform_vector(tmp_path):
    s = source()
    a = reference_binding("a", BTC)
    b = reference_binding("b", BTC, operation="NEGATE")
    c = reference_binding("c", ETH, operation="DIFFERENCE")
    engine, registry = build(tmp_path, [c, b, a], [
        {"left": a.feature.feature_id, "right": b.feature.feature_id},
        {"input": a.feature.feature_id}, {"input": s.fact_source_id}], [s])
    interaction = InteractionSpec(1, "1", c.feature, semantic_id("hypothesis", {"synthetic": True}),
                                "DIFFERENCE", ("left", "right"), {})
    graph = replace(engine.graph, interactions=(interaction,), factor_graph_id="")
    engine = FactorDagEngine(graph, registry, [s], anchor=at(0), replay_input_id="synthetic")
    drive(engine, [trade(0)])
    assert [o.feature_id for o in engine.observations] == [a.feature.feature_id, b.feature.feature_id, c.feature.feature_id]
    assert [o.value for o in engine.observations] == [100, -100, 200]
    assert engine.evaluation_count == 3
    vector = engine.vector(graph.feature_set)
    assert [v[0].value for v in vector] == [200, -100, 100]
    assert vector[0][0].instrument == ETH
    other = reference_binding("other", BTC)
    with pytest.raises(DiscoveryValidationError):
        engine.vector(FeatureSetSpec(1, "other", "1", (other.feature,), (other.implementation,)))


def test_publication_delay_and_timer_no_early_upstream(tmp_path):
    s = source()
    delayed = reference_binding("delayed", BTC, delay_us=2000, trigger="ON_TIMER", timer_ids=("start",))
    child = reference_binding("child", BTC, operation="NEGATE")
    engine, _ = build(tmp_path, [child, delayed], [{"input": delayed.feature.feature_id}, {"input": s.fact_source_id}], [s])
    drive(engine, [trade(0)], [timer(0, "start"), timer(1), timer(2, "publish")])
    assert select(engine, "child", 0).missing_reason == "UPSTREAM_MISSING"
    assert select(engine, "child", 1).missing_reason == "UPSTREAM_MISSING"
    assert select(engine, "child", 2).value == -100
    published = select(engine, "delayed", 0)
    assert published.available_time == at(2)
    assert select(engine, "child", 2).input_available_times["input"] == at(2)
    assert engine.evaluation_count == 4
    assert all(o.available_time >= o.evaluation_time >= max(o.input_available_times.values(), default=at(0)) for o in engine.observations)


def test_factual_future_and_forged_value_fail_closed(tmp_path):
    for fault in ("future", "value"):
        engine, _ = build(tmp_path / fault)
        state = MarketState(stale_after_us=1, max_instruments=4, max_book_levels=10)
        cohort = CausalCohort(at(0), frozenset([trade(0)]))
        state.apply(cohort)
        view = state.view(at(0))
        iv = view.instruments[BTC]
        fact = iv.values["TRADE"]
        bad = replace(fact, last_available_time=at(1)) if fault == "future" else replace(fact, payload=TradePayload(999, 1, "BUY"))
        view = replace(view, instruments={BTC: replace(iv, values={"TRADE": bad})})
        with pytest.raises(DiscoveryValidationError, match="future|disagrees"):
            engine.evaluate(cohort, view)


@pytest.mark.parametrize("q,reason,expected", [("HEALTHY", (), "AVAILABLE"),
    ("DEGRADED", ("LEG_DEGRADED",), "AVAILABLE"), ("INVALID", ("LEG_INVALID",), "QUALITY_REJECTED")])
def test_quality_is_conservative_and_lineage_complete(tmp_path, q, reason, expected):
    engine, _ = build(tmp_path)
    e = replace(trade(0), quality=QualityStatus(q), quality_reasons=reason)
    output = drive(engine, [e])[0]
    assert output.quality == q and output.quality_reasons == reason and output.missing_reason == expected
    assert output.source_factual_ids == (e.factual_id,) and output.source_event_ids == (e.event_id,)
    assert (output.value is None) == (q == "INVALID")


def test_strict_quality_and_staleness_ignore_global_market_stale(tmp_path):
    b = reference_binding("last", BTC, quality_policy="HEALTHY_ONLY", max_age_us={"input": 10000})
    engine, _ = build(tmp_path, [b])
    drive(engine, [trade(0), replace(trade(20), quality=QualityStatus.DEGRADED, quality_reasons=("D",))],
          [timer(5), timer(11, "stale")])
    assert select(engine, "last", 5).value == 100  # M3 global stale after 1 us.
    assert select(engine, "last", 11).missing_reason == "STALE_INPUT"
    assert select(engine, "last", 20).missing_reason == "QUALITY_REJECTED"


@pytest.mark.parametrize("kind,field,payload,expected", [
    ("REFERENCE_PRICE:MARK", "price", ReferencePricePayload("MARK", 107), 107),
    ("OPEN_INTEREST", "open_interest", OpenInterestPayload(42, "CONTRACTS"), 42),
    ("FUNDING", "funding_rate", FundingPayload(0.0001), 0.0001),
    ("LIQUIDATION", "size", LiquidationPayload("SELL", 99, 3, "CONTRACTS"), 3)])
def test_typed_state_sources(tmp_path, kind, field, payload, expected):
    s = source(kind=kind, field=field)
    engine, _ = build(tmp_path, sources=[s])
    rows = [observation(0, kind=kind.split(":")[0], payload=payload)]
    assert drive(engine, rows)[0].value == expected
    with pytest.raises(DiscoveryValidationError):
        source(kind=kind, field="invented")


def test_cross_venue_cross_symbol_missing_stale_degraded_legs(tmp_path):
    left, right = source(BTC), source(OKX)
    cross = reference_binding("cross", ETH, operation="DIFFERENCE", max_age_us={"left": 100000, "right": 10000})
    isolated = reference_binding("eth", ETH)
    eth = source(ETH)
    engine, _ = build(tmp_path, [cross, isolated], [
        {"left": left.fact_source_id, "right": right.fact_source_id}, {"input": eth.fact_source_id}], [left, right, eth])
    drive(engine, [trade(0), trade(0, symbol="ETHUSDT", price=200),
        replace(trade(5, venue="OKX", price=97), quality=QualityStatus.DEGRADED, quality_reasons=("OKX_D",)),
        trade(20, price=110)])
    assert select(engine, "cross", 0).missing_reason == "MISSING_SOURCE"
    assert select(engine, "cross", 5).value == 3
    assert select(engine, "cross", 5).quality == "DEGRADED"
    assert select(engine, "cross", 5).instrument == ETH
    assert select(engine, "cross", 20).missing_reason == "STALE_INPUT"
    assert select(engine, "eth", 20).value == 200


def test_exact_book_trust_staleness_and_provenance_bound(tmp_path):
    s = source(OKX, "BOOK", "best_bid")
    b = reference_binding("bid", OKX, max_age_us={"input": 10000})
    engine, _ = build(tmp_path, [b], sources=[s])
    rows = [exact(0, 1), exact(20, 2, event="delta", seq=11, previous=7)]
    drive(engine, rows, [timer(11)])
    assert select(engine, "bid", 0).value == 100
    assert select(engine, "bid", 11).missing_reason == "STALE_INPUT"
    assert select(engine, "bid", 20).missing_reason == "UNTRUSTED_BOOK"
    assert set(select(engine, "bid", 20).source_factual_ids) == {e.factual_id for e in rows}
    bounded, _ = build(tmp_path / "bounded", [b], sources=[s], max_book_events=1)
    with pytest.raises(DiscoveryValidationError, match="provenance capacity"):
        drive(bounded, rows)
    normalized, _ = build(tmp_path / "normalized", [b], sources=[s])
    rows = [observation(0, "OKX", kind="ORDER_BOOK_SNAPSHOT", payload=OrderBookSnapshotPayload(
        [BookLevel(100, 1)], [BookLevel(101, 1)]))]
    assert drive(normalized, rows)[0].missing_reason == "UNTRUSTED_BOOK"


@pytest.mark.parametrize("kind,size,expected", [("TIME", 10000, -2), ("COUNT", 2, 1)])
def test_window_warmup_eviction_and_instrument_isolation(tmp_path, kind, size, expected):
    s = source(field="trades")
    b = reference_binding("flow", BTC, operation="SIGNED_TRADE_FLOW", window_kind=kind, window_size=size, max_window_events=4)
    engine, _ = build(tmp_path, [b], sources=[s])
    rows = [trade(0, size=3), trade(0, symbol="ETHUSDT", size=999), trade(10, size=2, side="SELL")]
    drive(engine, rows)
    assert select(engine, "flow", 0).missing_reason == "INSUFFICIENT_HISTORY"
    assert select(engine, "flow", 10).value == expected
    assert engine.state_sizes["window_events"] <= 2
    assert all("999" not in str(o.value) for o in engine.observations)


def test_count_window_ties_need_factual_order_and_capacity_is_hard(tmp_path):
    s = source(field="trades")
    b = reference_binding("flow", BTC, operation="SIGNED_TRADE_FLOW", window_kind="COUNT", window_size=2, max_window_events=3)
    unordered, _ = build(tmp_path / "unordered", [b], sources=[s])
    rows = [trade(0, size=size) for size in (1, 2, 3)]
    assert drive(unordered, rows)[0].missing_reason == "UNDEFINED"
    ordered, _ = build(tmp_path / "ordered", [b], sources=[s])
    rows = [trade(0, size=size, ordinal=size) for size in (1, 2, 3)]
    assert drive(ordered, rows)[0].value == 5
    # Capacity changes semantics: reconstruct through the canonical factory.
    tiny = reference_binding("flow", BTC, operation="SIGNED_TRADE_FLOW", window_kind="TIME", window_size=10000, max_window_events=2)
    limited, _ = build(tmp_path / "limited", [tiny], sources=[s])
    with pytest.raises(DiscoveryValidationError, match="window capacity"):
        drive(limited, rows)


def test_undefined_math_no_nan_or_zero_imputation(tmp_path):
    s = source(kind="FUNDING", field="funding_rate")
    b = reference_binding("ratio", BTC, operation="RATIO")
    engine, _ = build(tmp_path, [b], [{"left": s.fact_source_id, "right": s.fact_source_id}], [s])
    output = drive(engine, [observation(0, kind="FUNDING", payload=FundingPayload(0))])[0]
    assert output.missing_reason == "UNDEFINED" and output.value is None
    for bad in (float("nan"), float("inf"), "1", True, [1]):
        with pytest.raises(DiscoveryValidationError):
            FactorValue(bad)


def test_contract_immutability_identity_and_context_surface(tmp_path):
    engine, _ = build(tmp_path)
    output = drive(engine, [trade(0)])[0]
    assert FactorObservation.from_record(output.to_record()) == output
    with pytest.raises(FrozenInstanceError):
        output.value = 1
    with pytest.raises(TypeError):
        output.input_available_times["input"] = at(2)
    with pytest.raises(DiscoveryValidationError):
        replace(output, value=999)
    with pytest.raises(DiscoveryValidationError):
        replace(output, available_time=at(-1), factor_observation_id="")
    with pytest.raises(DiscoveryValidationError):
        replace(output, input_available_times={"input": at(1)}, factor_observation_id="")
    assert set(FactorExecutionContext.__dataclass_fields__) == {"feature_id", "evaluation_time", "operation", "window_seconds", "inputs"}
    assert len(FactorMissingReason) == 8


def test_invalid_evaluator_output_structural_failure(tmp_path):
    impl = tmp_path / "impl"
    impl.mkdir()
    code = b"from backtest.factors.reference import feature_spec\ndef evaluate(context):\n    return 'bad'\n"
    (impl / "reference.py").write_bytes(code)
    b = replace(reference_binding("last", BTC), implementation_sha256=hashlib.sha256(code).hexdigest(), binding_id="")
    registry = FactorRegistry(tmp_path / "r", impl)
    registry.register(b, recorded_at=at(0))
    s = source()
    engine = FactorDagEngine(reference_graph([b], [{"input": s.fact_source_id}], [s]), registry, [s],
                             anchor=at(0), replay_input_id="synthetic")
    with pytest.raises(DiscoveryValidationError, match="output type"):
        drive(engine, [trade(0)])


def test_cache_hit_miss_and_changed_semantics_or_implementation(tmp_path):
    cache = FactorCache(max_entries=2)
    original, _ = build(tmp_path / "a", cache=cache)
    expected = drive(original, [trade(0)])
    original.reset()
    assert drive(original, [trade(0)]) == expected
    assert (cache.hits, cache.misses) == (1, 1)
    for i, b in enumerate((reference_binding("last", BTC, delay_us=1000),
                           reference_binding("last", BTC, implementation_version="2"))):
        other, _ = build(tmp_path / str(i), [b], cache=cache)
        drive(other, [trade(0)], [timer(1)])
    assert cache.hits == 1 and len(cache._entries) <= 2
    original.replay_input_id = "different-dataset"
    original.reset()
    assert drive(original, [trade(0)]) == expected
    assert cache.hits == 1


@pytest.mark.parametrize("fault", ["digest", "key", "provenance", "observation_identity"])
def test_cache_corruption_fails_closed(tmp_path, fault):
    cache = FactorCache()
    engine, _ = build(tmp_path, cache=cache)
    drive(engine, [trade(0)])
    key = next(iter(cache._entries))
    payload, digest = cache._entries[key]
    if fault == "digest":
        cache._entries[key] = (payload + b" ", digest)
    else:
        record = json.loads(payload)
        if fault == "key":
            record["key"]["replay_input_id"] = "wrong"
        elif fault == "observation_identity":
            record["observation"]["value"] = 999
        else:
            output = FactorObservation.from_record(record["observation"])
            record["observation"] = replace(output, source_factual_ids=("wrong",), factor_observation_id="").to_record()
        payload = canonical_json_bytes(record)
        cache._entries[key] = (payload, hashlib.sha256(payload).hexdigest())
    engine.reset()
    with pytest.raises(DiscoveryValidationError, match="cache"):
        drive(engine, [trade(0)])


def test_campaign_restart_prefix_same_time_and_artifacts(tmp_path):
    continuous, result, manifest = campaign(tmp_path / "continuous")
    assert continuous.state_sizes["window_events"] <= 4
    assert {o.instrument for o in continuous.observations} >= {BTC, ETH, OKX}
    stopped, partial, _ = campaign(tmp_path / "partial", stop_after=at(52))
    resumed, _, repeated_manifest = campaign(tmp_path / "resume", checkpoint=partial.checkpoint,
                                             factor_checkpoint=stopped.checkpoint())
    assert resumed.observations == continuous.observations
    assert manifest == repeated_manifest
    corrupted = replace(stopped.checkpoint(), state_sha256="0" * 64, factor_checkpoint_id="")
    with pytest.raises(DiscoveryValidationError, match="checkpoint replay diverged"):
        campaign(tmp_path / "corrupted-boundary", checkpoint=partial.checkpoint, factor_checkpoint=corrupted)
    assert [o for o in continuous.observations if o.available_time <= at(52)] == list(stopped.observations)
    assert result.decisions == [] and result.fills == []
    artifact_root = tmp_path / "continuous" / "artifacts"
    assert verify_factor_artifacts(artifact_root) == manifest
    with pytest.raises(FileExistsError):
        write_factor_artifacts(continuous, artifact_root)
    path = artifact_root / "factor-observations.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(DiscoveryValidationError, match="SHA256"):
        verify_factor_artifacts(artifact_root)


@pytest.mark.parametrize("seed", [1, 7, 53])
def test_same_time_permutations_and_future_perturbations(tmp_path, seed):
    rows = campaign_events() + [trade(25), trade(75, side="SELL")]
    rows = [replace(e, fact=replace(e.fact, payload=replace(e.fact.payload, aggressor_side="BUY"), observation_id=""))
            if e.kind == "TRADE" and e.fact.payload.aggressor_side is None else e for e in rows]
    rows.sort(key=lambda e: e.available_time)
    expected, _, _ = campaign(tmp_path / "expected", rows=rows)
    assert select(expected, "time-flow", 52).missing_reason == "AVAILABLE"
    shuffled = []
    rng = random.Random(seed)
    for _, grouped in groupby(rows, key=lambda e: e.available_time):
        grouped = list(grouped)
        rng.shuffle(grouped)
        shuffled.extend(grouped)
    actual, _, _ = campaign(tmp_path / "permuted", rows=shuffled)
    assert actual.observations == expected.observations
    for boundary in (0, 25, 52, 100, 150):
        future = [e for e in rows if e.available_time <= at(boundary)] + [trade(boundary + 1, price=999)]
        changed, _, _ = campaign(tmp_path / f"future-{boundary}", rows=future)
        prefix = lambda e: [o for o in e.observations if o.available_time <= at(boundary)]
        assert prefix(changed) == prefix(expected)


def test_fresh_process_hash_seed_independent(tmp_path):
    results = []
    for seed in ("19", "101"):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED=seed,
                   PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        result = subprocess.run([sys.executable, "-m", "backtest.factors.example", "--output", str(tmp_path / seed)],
                                env=env, capture_output=True, text=True, check=True)
        results.append(result.stdout.strip())
    assert results[0] == results[1]


def test_future_upstream_and_output_bounds_fail_closed(tmp_path):
    s = source()
    delayed = reference_binding("delayed", BTC, delay_us=2000, trigger="ON_TIMER", timer_ids=("start",))
    child = reference_binding("child", BTC, operation="NEGATE")
    bindings = [delayed, child]
    ports = [{"input": s.fact_source_id}, {"input": delayed.feature.feature_id}]
    engine, _ = build(tmp_path / "base", bindings, ports, [s])
    drive(engine, [trade(0)], [timer(0, "start"), timer(2)])
    future = select(engine, "delayed", 0)
    engine.reset()
    engine._latest[delayed.feature.feature_id] = future
    with pytest.raises(DiscoveryValidationError, match="future dependency"):
        drive(engine, [trade(0)])
    bounded, _ = build(tmp_path / "bounded", max_observations=1)
    with pytest.raises(DiscoveryValidationError, match="observation capacity"):
        drive(bounded, [trade(0), trade(1)])


def test_binance_bootstrap_disconnect_and_book_invalid_quality(tmp_path):
    s = source(BTC, "BOOK", "best_ask")
    b = reference_binding("ask", BTC)
    engine, _ = build(tmp_path / "bootstrap", [b], sources=[s])
    rows = [exact(0, 1, venue="binance", event="delta"), exact(0, 2, venue="binance"), control(10, 3)]
    drive(engine, rows)
    assert select(engine, "ask", 0).value == 101
    assert select(engine, "ask", 10).missing_reason == "UNTRUSTED_BOOK"
    assert len(select(engine, "ask", 0).source_factual_ids) == 2
    invalid, _ = build(tmp_path / "invalid", [reference_binding("bid", OKX)], sources=[source(OKX, "BOOK", "best_bid")])
    output = drive(invalid, [replace(exact(0, 1), quality=QualityStatus.INVALID, quality_reasons=("BAD_BOOK",))])[0]
    assert output.quality == "INVALID" and output.missing_reason == "QUALITY_REJECTED" and output.value is None


def test_window_empty_unknown_side_intensity_and_latest_missing(tmp_path):
    s = source(field="trades")
    b = reference_binding("intensity", BTC, operation="TRADE_INTENSITY", window_kind="TIME", window_size=10000)
    engine, _ = build(tmp_path / "intensity", [b], sources=[s])
    drive(engine, [trade(0), trade(5)], [timer(10), timer(20, "empty")])
    assert select(engine, "intensity", 10).value == 100
    assert select(engine, "intensity", 20).missing_reason == "INSUFFICIENT_HISTORY"
    assert engine.vector(engine.graph.feature_set)[0][0].value is None
    unknown, _ = build(tmp_path / "unknown", [b], sources=[s])
    drive(unknown, [trade(0), trade(5, side=None)], [timer(10)])
    assert select(unknown, "intensity", 10).missing_reason == "UNDEFINED"


def test_registry_ambiguous_binding_and_journal_corruption(tmp_path):
    engine, registry = build(tmp_path)
    b = next(iter(engine.nodes.values()))[0]
    registry.bindings.append(replace(b, version="2", binding_id=""))
    with pytest.raises(DiscoveryValidationError, match="ambiguous"):
        registry.resolve(b.feature.feature_id, b.implementation.implementation_id, b.implementation_sha256)
    path = registry.features.path
    path.write_text(path.read_text().replace('"version":"1"', '"version":"tampered"'), encoding="utf-8")
    with pytest.raises(DiscoveryValidationError, match="digest"):
        registry.features.records()


def test_book_control_lineage_does_not_refresh_quote_or_derived_factor(tmp_path):
    s = source(OKX, "BOOK", "best_bid")
    book = reference_binding("book", OKX, max_age_us={"input": 100000})
    child = reference_binding("child", OKX, operation="NEGATE", max_age_us={"input": 10000})
    engine, _ = build(tmp_path, [book, child], [{"input": s.fact_source_id}, {"input": book.feature.feature_id}], [s])
    rows = [exact(0, 1), control(20, 2, "CONNECT", venue="okx")]
    drive(engine, rows)
    output = select(engine, "book", 20)
    assert output.value == 100
    assert output.source_time_end == at(20) and output.source_age_time == at(0)
    assert output.input_available_times["input"] == at(20)
    assert set(output.source_factual_ids) == {e.factual_id for e in rows}
    assert select(engine, "child", 20).missing_reason == "STALE_INPUT"
