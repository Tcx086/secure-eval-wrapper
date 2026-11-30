"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY. No strategy or alpha claim.

python -m backtest.factors.example --output <new diagnostic directory>
"""
import argparse
import hashlib
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import FactorGraphSpec
from backtest.alpha.contracts import FeatureSetSpec
from backtest.discovery.data.models import TradePayload
from backtest.discovery.research.features import FeatureImplementation
from backtest.replay.contracts import TimerSpec
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.example import at, campaign_events, instrument, observation
from backtest.replay.sources import EventReplaySource
from .artifacts import write_factor_artifacts
from .contracts import FactorBinding, FactSourceSpec
from .engine import FactorDagEngine, FactorObserver
from .reference import feature_spec
from .registry import FactorRegistry
from backtest.discovery.code_provenance import runtime_code


def reference_binding(name, owner, *, operation="IDENTITY", implementation_version="1", **overrides):
    recipe = dict(output_instrument=owner.to_record(), operation=operation,
        max_age_us={p: 100000 for p in (("input",) if operation in
            {"IDENTITY", "NEGATE", "SIGNED_TRADE_FLOW", "TRADE_INTENSITY"} else ("left", "right"))},
        trigger="ON_COHORT", timer_ids=(), delay_us=0, window_kind="NONE", window_size=0,
        max_window_events=1000, min_events=1, quality_policy="CONSERVATIVE")
    recipe.update(overrides)
    path = Path(__file__).with_name("reference.py")
    return FactorBinding(2, "1", feature_spec(name, "1", recipe),
        FeatureImplementation("synthetic-reference", implementation_version, "reference.py"),
        hashlib.sha256(path.read_bytes()).hexdigest(), runtime_code(), **recipe)


def reference_graph(bindings, ports, sources):
    return FactorGraphSpec(1, "1", FeatureSetSpec(1, "synthetic-factor-graph", "1",
        tuple(b.feature for b in bindings), tuple(b.implementation for b in bindings)),
        {b.feature.feature_id: p for b, p in zip(bindings, ports)},
        tuple(s.fact_source_id for s in sources), tuple(b.feature.feature_id for b in bindings),
        {b.feature.feature_id: b.implementation_sha256 for b in bindings}, at(0))


@research_operation
def campaign(root, *, rows=None, cache=None, checkpoint=None, factor_checkpoint=None, stop_after=None):
    root = Path(root)
    btc, okx, eth = instrument("BINANCE"), instrument("OKX"), instrument("BINANCE", "ETHUSDT")
    sources = [FactSourceSpec(1, "1", i, kind, field) for i, kind, field in (
        (btc, "TRADE", "price"), (okx, "TRADE", "price"), (eth, "TRADE", "price"),
        (okx, "BOOK", "best_bid"), (okx, "BOOK", "best_ask"), (btc, "TRADE", "trades"))]
    bindings, ports = [], []
    for name, i, source in zip(("btc", "okx", "eth", "bid", "ask"), (btc, okx, eth, okx, okx), sources):
        bindings.append(reference_binding(name, i))
        ports.append({"input": source.fact_source_id})
    for name, left, right in (("cross-venue", 0, 1), ("cross-asset", 2, 0), ("book-spread", 4, 3)):
        bindings.append(reference_binding(name, btc if name != "book-spread" else okx, operation="DIFFERENCE"))
        ports.append({"left": bindings[left].feature.feature_id, "right": bindings[right].feature.feature_id})
    for name, kind, size, operation in (("time-flow", "TIME", 50000, "SIGNED_TRADE_FLOW"),
        ("count-flow", "COUNT", 2, "SIGNED_TRADE_FLOW"), ("intensity", "TIME", 50000, "TRADE_INTENSITY")):
        bindings.append(reference_binding(name, btc, operation=operation, window_kind=kind, window_size=size))
        ports.append({"input": sources[-1].fact_source_id})
    bindings.append(reference_binding("delayed", btc, delay_us=2000))
    ports.append({"input": sources[0].fact_source_id})
    bindings.append(reference_binding("consume-delayed", btc, operation="NEGATE"))
    ports.append({"input": bindings[-2].feature.feature_id})
    bindings.append(reference_binding("timer", btc, trigger="ON_TIMER", timer_ids=("sample",)))
    ports.append({"input": sources[0].fact_source_id})
    graph = reference_graph(bindings, ports, sources)
    registry = FactorRegistry(root / "registry", Path(__file__).parent)
    for binding in bindings:
        registry.register(binding, recorded_at=at(0))
    if rows is None:
        rows = campaign_events() + [observation(25, payload=TradePayload(102, 2, "BUY"), ordinal=26),
                                   observation(75, payload=TradePayload(103, 1, "SELL"), ordinal=76)]
        # Make existing synthetic trade signs explicit, using the same M3 facts.
        from dataclasses import replace
        rows = [replace(e, fact=replace(e.fact, payload=replace(e.fact.payload, aggressor_side="BUY"), observation_id=""))
                if e.kind == "TRADE" and e.fact.payload.aggressor_side is None else e for e in rows]
        rows.sort(key=lambda e: e.available_time)
    replay = EventReplaySource.synthetic(rows)
    engine = FactorDagEngine(graph, registry, sources, anchor=at(0), replay_input_id=replay.source_id, cache=cache)
    observer = FactorObserver(engine, resume_boundary=factor_checkpoint)
    timers = (TimerSpec("sample", at(52), "synthetic-factor-observer"),
              TimerSpec("end", at(300), "synthetic-factor-observer"))
    result = EventBacktestEngine(ReplayConfig(at(0), at(300))).run(sources=[replay],
        strategies=[observer], timers=timers, checkpoint=checkpoint, stop_after=stop_after)
    manifest = write_factor_artifacts(engine, root / "artifacts")
    return engine, result, manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    engine, _, manifest = campaign(args.output)
    print(manifest["factor_output_manifest_id"], len(engine.observations))
