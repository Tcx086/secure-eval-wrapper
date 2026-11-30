"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY adversarial replay checks."""
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from itertools import groupby
import json
from pathlib import Path
import random
import os
import subprocess
import sys

import pandas as pd
import pyarrow.parquet as pq
import pytest

from backtest.api import (
    BarReplaySource, CausalCohort, EventBacktestEngine, EventDecision, EventReplaySource,
    ExactL2Fact, ReplayCheckpoint, ReplayConfig, ScheduledAction, SimulationEvent, TimerSpec,
)
from backtest.discovery.data import l2_persistence as p
from backtest.discovery.data.l2_reconstruction import ReplayBook
from backtest.discovery.data.models import (
    BookLevel, OrderBookSnapshotPayload, ReferencePricePayload, TimingProvenance, TradePayload,
)
from backtest.discovery.data.quality import QualityStatus
from backtest.discovery.data.schema import OBSERVATION_SCHEMA_IDENTITY, observations_to_table
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile
from backtest.discovery.validation import thaw_json
from backtest.engine.artifacts import ArtifactStore, DuplicateRunError, canonical_digest, file_sha256
from backtest.engine.contracts import Decision, Intent, MarketFrame
from backtest.engine.registry import LoadedStrategy
from backtest.engine.runner import BacktestEngine
from backtest.replay.example import CrossVenueExample, at, campaign_events, control, exact, example, instrument, observation
from backtest.replay.sources import merge_events
from backtest.replay.contracts import timestamp
from backtest.discovery.validation import utc_datetime
from backtest.validation.standard import ValidationStandard


class Observer(CrossVenueExample):
    def on_cohort(self, cohort, market, portfolio):
        self.samples.append((cohort, market, portfolio))
        return ()


def run(rows=None, *, strategy=None, config=None, timers=(), sources=None, **kwargs):
    strategy = strategy or Observer()
    result = EventBacktestEngine(config or ReplayConfig(at(0), at(300), stale_after_microseconds=100000)).run(
        sources=sources if sources is not None else [EventReplaySource.synthetic(rows or campaign_events())],
        strategies=[strategy], timers=timers, **kwargs)
    return result, strategy


def semantic(result):
    return {key: getattr(result, key) for key in ("decisions", "fills", "trades", "equity", "metrics", "arrivals", "causal_audit", "quality_audit")}


def timers():
    return (TimerSpec("exit", at(100), "event-example", {"exit": True}), TimerSpec("stale", at(300), "observer"))


def test_campaign_execution_accounting_and_artifacts(tmp_path):
    result = example(tmp_path / "a")
    assert len(result.decisions) == 8 and len(result.fills) == 8 and len(result.trades) == 4
    assert {r["event_time"] for r in result.fills[:4]} == {at(50)}
    assert {r["reference_price"] for r in result.fills[:4]} == {105, 104, 202, 203}
    assert {r["event_time"] for r in result.fills[4:]} == {at(150)}
    assert len({r["symbol"] for r in result.fills}) == 4
    combined = result.metrics["combined"]
    assert combined["ending_equity"] == pytest.approx(10000 + sum(t["net_pnl"] for t in result.trades))
    assert combined["fees"] == pytest.approx(sum(f["fee"] for f in result.fills))
    assert all("source_frame_identity" not in r for r in result.decisions)
    path = result.run_path
    manifest = json.loads((path / "manifest.json").read_text())
    assert manifest["final_run_status"] == "COMPLETE" and manifest["final_verdict"] == "INVALID"
    assert "no_lookahead" in manifest["tests_not_run"]
    assert "accounting_reconciliation" in manifest["tests_completed"]
    assert json.loads((path / "events/decision-events.json").read_text()) == result.decisions
    assert pd.read_parquet(path / "baseline/decisions.parquet").empty
    assert len(pd.read_parquet(path / "baseline/fills.parquet")) == 8
    for ref in ("inputs/replay-sources.json", "inputs/replay-contract.json", "audit/causal-ordering.json",
                "audit/replay-quality.json", "events/execution-arrivals.json", "checkpoints/boundary.json"):
        assert (path / ref).is_file()
    with pytest.raises(DuplicateRunError):
        example(tmp_path / "a")
    repeated = example(tmp_path / "b")
    assert semantic(result) == semantic(repeated)
    assert result.identity == repeated.identity


@pytest.mark.parametrize("seed", range(8))
def test_source_row_and_partition_permutations(seed):
    rows = campaign_events()
    baseline, expected = run(rows, strategy=CrossVenueExample(), timers=timers())
    randomizer = random.Random(seed)
    shuffled = []
    for _, cohort in groupby(rows, key=lambda e: e.available_time):
        current = list(cohort)
        randomizer.shuffle(current)
        shuffled.extend(current)
    partitions = [shuffled[i::4] for i in range(4)]
    randomizer.shuffle(partitions)
    actual, strategy = run(sources=[EventReplaySource.synthetic(part) for part in partitions],
                           strategy=CrossVenueExample(), timers=tuple(reversed(timers())))
    assert semantic(actual) == semantic(baseline)
    assert strategy.samples == expected.samples


def test_checkpoint_resume_roundtrip_and_pending_arrivals(tmp_path):
    config = ReplayConfig(at(0), at(300), stale_after_microseconds=100000, fee_bps=3, slippage_bps=2)
    options = dict(config=config, strategy=CrossVenueExample(), timers=timers())
    continuous, _ = run(**options)
    prefix, _ = run(**options, stop_after=at(0))
    assert not prefix.fills and len(prefix.checkpoint.record["pending_actions"]) == 4
    cp = ReplayCheckpoint(**json.loads(json.dumps(prefix.checkpoint.to_record())))
    resumed, _ = run(**options, checkpoint=cp, artifact_store=ArtifactStore(tmp_path / "r"))
    assert semantic(resumed) == semantic(continuous)
    assert resumed.checkpoint == continuous.checkpoint
    assert resumed.identity["checkpoint_id"] == cp.checkpoint_id
    assert "source_cursors" in cp.record and "accounting" in cp.record and "book_references" in cp.record
    mutated = thaw_json(cp.record)
    mutated["accounting"]["cash_pnl"] = 123
    with pytest.raises(ValueError, match="identity"):
        ReplayCheckpoint(mutated, cp.checkpoint_id)
    with pytest.raises(ValueError, match="diverged"):
        run(**options, checkpoint=ReplayCheckpoint(mutated))
    with pytest.raises(ValueError, match="does not bind"):
        run(config=replace(config, fee_bps=4), strategy=CrossVenueExample(), timers=timers(), checkpoint=cp)


@pytest.mark.parametrize("boundary", [0, 50, 100, 150, 200])
def test_prefix_and_future_perturbation(boundary):
    original = campaign_events()
    full, full_strategy = run(original, strategy=CrossVenueExample(), timers=timers())
    prefix = [e for e in original if e.available_time <= at(boundary)]
    short, short_strategy = run(prefix, strategy=CrossVenueExample(), timers=tuple(t for t in timers() if t.scheduled_time <= at(boundary)),
                               config=ReplayConfig(at(0), at(boundary), stale_after_microseconds=100000))
    assert short_strategy.samples == [s for s in full_strategy.samples if s["time"] <= at(boundary)]
    assert short.decisions == [r for r in full.decisions if r["decision_time"] <= at(boundary)]
    assert short.fills == [r for r in full.fills if r["event_time"] <= at(boundary)]
    future = [observation(boundary + 1, price=777), observation(boundary + 1, "OKX", price=888),
              observation(boundary + 1, symbol="ETHUSDT", price=999),
              exact(boundary + 1, 999, seq=999, bid="500", ask="501"),
              observation(boundary + 1, kind="REFERENCE_PRICE", payload=ReferencePricePayload("MARK", 666))]
    perturbed, changed = run(prefix + future, strategy=CrossVenueExample(),
        timers=tuple(t for t in timers() if t.scheduled_time <= at(boundary)) +
               (TimerSpec("new-future-exit", at(boundary + 2), "event-example", {"exit": True}),))
    assert [s for s in changed.samples if s["time"] <= at(boundary)] == short_strategy.samples
    assert [r for r in perturbed.decisions if r["decision_time"] <= at(boundary)] == short.decisions
    assert [r for r in perturbed.fills if r["event_time"] <= at(boundary)] == short.fills


def test_exact_book_kernel_parity_and_untrusted_recovery():
    rows = [exact(0, 1), exact(10, 2, event="delta", seq=11, previous=10, bid="100.5"),
            exact(20, 3, event="delta", seq=12, previous=3), exact(30, 4, seq=20),
            exact(40, 5, event="delta", seq=21, previous=20, bid="102")]
    _, strategy = run(rows, timers=(TimerSpec("late", at(300), "observer"),))
    kernel = ReplayBook("okx")
    for row, (_, market, _) in zip(rows, strategy.samples):
        kernel.step(thaw_json(row.fact.record))
        book = market.instruments[instrument("OKX")].book
        assert book.trust == kernel.trust
        assert book.content_hash == (kernel.content_hash() if kernel.trust == "LIVE" else None)
    books = [market.instruments[instrument("OKX")].book for _, market, _ in strategy.samples]
    assert [b.trust for b in books] == ["LIVE", "LIVE", "UNTRUSTED", "LIVE", "UNTRUSTED", "UNTRUSTED"]
    assert books[2].best_bid is None and "SEQUENCE_MISMATCH" in books[2].reasons
    assert books[4].best_ask is None and "CROSSED_BOOK" in books[4].reasons
    assert books[-1].stale


def test_binance_bootstrap_resync_and_no_stale_trusted_values():
    rows = [exact(0, 1, venue="binance", event="delta"), exact(0, 2, venue="binance"),
            control(10, 3), control(20, 4, "RESYNC_START"),
            exact(30, 5, venue="binance", event="delta", seq=20, previous=19),
            exact(40, 6, venue="binance", seq=20)]
    _, strategy = run(rows)
    books = [m.instruments[instrument("BINANCE")].book for _, m, _ in strategy.samples]
    assert [b.trust for b in books] == ["LIVE", "UNTRUSTED", "RESYNCING", "RESYNCING", "LIVE"]
    assert all(b.best_bid is None and b.content_hash is None for b in books[1:4])


def test_snapshot_required_and_invalid_quality_cannot_seed_trust():
    invalid = replace(exact(0, 1), quality=QualityStatus.INVALID, quality_reasons=("BAD_SOURCE",))
    rows = [invalid, exact(10, 2, event="delta", seq=11, previous=10)]
    _, strategy = run(rows)
    assert all(m.instruments[instrument("OKX")].book.best_bid is None for _, m, _ in strategy.samples)
    _, strategy = run([exact(0, 1, event="delta")])
    assert strategy.samples[0][1].instruments[instrument("OKX")].book.trust == "AWAITING_SNAPSHOT"


def test_immutable_views_quality_staleness_and_instrument_isolation():
    _, strategy = run(timers=timers())
    early = strategy.samples[0][1]
    assert len(early.instruments) == 4
    assert early.instruments[instrument("BINANCE")].values["TRADE"].payload.price == 100
    assert early.instruments[instrument("OKX")].values["TRADE"].payload.price == 99
    assert early.instruments[instrument("BINANCE", "ETHUSDT")].values["TRADE"].payload.price == 200
    with pytest.raises(TypeError):
        early.instruments[instrument("BINANCE")] = None
    with pytest.raises(TypeError):
        early.instruments[instrument("BINANCE")].values["TRADE"] = None
    with pytest.raises(FrozenInstanceError):
        early.instruments[instrument("BINANCE")].values["TRADE"].payload.price = 3
    latest = strategy.samples[-1][1]
    assert latest.instruments[instrument("BINANCE")].values["TRADE"].stale
    assert early.instruments[instrument("BINANCE")].values["TRADE"].age_microseconds == 0
    assert early.instruments[instrument("OKX")].book.best_bid == "100.00"


def test_unknown_same_time_order_is_ambiguous_not_hash_selected():
    rows = [observation(0, price=100, channel="source-a"), observation(0, price=105, channel="source-b")]
    _, strategy = run(rows)
    value = strategy.samples[0][1].instruments[instrument("BINANCE")].values["TRADE"]
    assert value.payload is None and value.quality is QualityStatus.DEGRADED
    assert "AMBIGUOUS_SIMULTANEOUS_VALUES" in value.reasons
    # Source-local ordinal, unlike cross-source hash order, has factual meaning.
    rows = [observation(0, price=105, ordinal=2), observation(0, price=100, ordinal=1)]
    _, strategy = run(rows)
    assert strategy.samples[0][1].instruments[instrument("BINANCE")].values["TRADE"].payload.price == 105


@pytest.mark.parametrize("rows, message", [
    ([observation(10), observation(0)], "availability time regression"),
    ([observation(0, ordinal=2), observation(10, ordinal=1)], "source-local"),
    ([exact(0, 2), exact(10, 1)], "source-local"),
    ([exact(0, 1), exact(0, 2, cycle="c2")], "cross-cycle"),
    ([observation(0), observation(0)], "duplicate factual"),
])
def test_order_and_duplicate_rejections(rows, message):
    with pytest.raises(ValueError, match=message):
        run(rows)


def test_sequence_regression_is_explicit():
    first = replace(observation(0).fact, source_sequence=10, observation_id="")
    last = replace(observation(10).fact, source_sequence=9, observation_id="")
    with pytest.raises(ValueError, match="source-local"):
        run([SimulationEvent(first), SimulationEvent(last)])


def test_strict_time_and_contract_boundaries():
    with pytest.raises(ValueError, match="timezone-aware"):
        TimerSpec("x", "2024-01-01", "test")
    with pytest.raises(ValueError, match="timezone-aware"):
        ReplayConfig("2024-01-01", at(100))
    with pytest.raises(ValueError, match="visibility"):
        CausalCohort(at(0), frozenset([observation(10)]))
    with pytest.raises(ValueError, match="timer cannot"):
        CausalCohort(at(0), timers=(TimerSpec("early", at(10), "test"),))
    decision = EventDecision("x", "1", at(0), instrument("BINANCE"), Intent.ENTER_LONG, at(0), "cohort", "test")
    with pytest.raises(ValueError, match="future"):
        replace(decision, input_maximum_time=at(1))
    with pytest.raises(ValueError, match="before decision"):
        ScheduledAction(decision, at(-1))
    with pytest.raises(ValueError, match="unsupported"):
        replace(decision, execution_profile="L2")


class FutureReference(CrossVenueExample):
    def on_cohort(self, cohort, market, portfolio):
        return (EventDecision("event-example", "1", cohort.simulation_time, instrument("BINANCE"),
            Intent.ENTER_LONG, cohort.simulation_time, cohort.cohort_id, "illegal future read", (observation(50).event_id,)),)


def test_decision_cannot_claim_future_event():
    with pytest.raises(ValueError, match="unavailable or future"):
        run([observation(0), observation(50)], strategy=FutureReference())


def test_timer_barrier_arrival_priority_and_no_double_reaction():
    result, strategy = run(strategy=CrossVenueExample(), timers=timers())
    sample50 = next(s for s in strategy.samples if s["time"] == at(50))
    assert all(q > 0 for q in sample50["portfolio"].values())
    assert len(strategy.samples) == len({s["time"] for s in strategy.samples})
    assert {r["decision_time"] for r in result.decisions[4:]} == {at(100)}
    assert all(r["price_available_time"] == r["arrival_time"] for r in result.arrivals)
    with pytest.raises(ValueError, match="duplicate timer"):
        run(timers=[TimerSpec("a", at(0), "x"), TimerSpec("a", at(10), "y")])


def test_zero_delay_executes_after_strategy_and_stale_arrival_rejects():
    result, strategy = run(strategy=CrossVenueExample(), config=ReplayConfig(at(0), at(300), delay_microseconds=0), timers=timers())
    assert all(q == 0 for q in strategy.samples[0]["portfolio"].values())
    assert all(f["event_time"] == at(0) for f in result.fills[:4])
    rows = [e for e in campaign_events() if e.available_time == at(0)]
    result, _ = run(rows, strategy=CrossVenueExample(), config=ReplayConfig(at(0), at(100), stale_after_microseconds=1000))
    assert not result.fills and len(result.arrivals) == 4
    assert all(a["status"] == "REJECTED_NO_FRESH_HEALTHY_TRADE" for a in result.arrivals)


def test_historical_receipt_time_is_not_manufactured():
    fact = replace(observation(0).fact, received_time=None, timing_provenance="EXCHANGE_ARCHIVE", observation_id="")
    event = SimulationEvent(fact)
    assert event.received_time is None and not event.latency_eligible
    assert event.exchange_event_time == at(0)
    with pytest.raises(ValueError, match="SYNTHETIC_TEST"):
        EventReplaySource.synthetic([event])


def snapshot_source(tmp_path, partitions):
    files = []
    all_events = [e for rows in partitions for e in rows]
    for index, rows in enumerate(partitions):
        path = tmp_path / f"part-{index}.parquet"
        pq.write_table(observations_to_table([e.fact for e in rows]), path)
        files.append(DatasetSourceFile.from_path(path))
    snapshot = DatasetSnapshot(1, "fixture", "microstructure", sorted({e.instrument.symbol for e in all_events}),
        sorted({e.instrument.venue for e in all_events}), "PERPETUAL", min(e.available_time for e in all_events),
        max(e.available_time for e in all_events), files, OBSERVATION_SCHEMA_IDENTITY, len(all_events), None, at(0))
    return EventReplaySource.from_snapshot(snapshot, tmp_path), snapshot


def test_normalized_snapshot_reader_permutation_and_corruption(tmp_path):
    rows = [e for e in campaign_events() if not isinstance(e.fact, ExactL2Fact)]
    source, snapshot = snapshot_source(tmp_path, [rows[::2], rows[1::2]])
    result, strategy = run(sources=[source])
    assert len(strategy.samples[0][1].instruments) == 4
    reordered = replace(snapshot, source_files=tuple(reversed(snapshot.source_files)))
    again, _ = run(sources=[EventReplaySource.from_snapshot(reordered, tmp_path)])
    assert semantic(result) == semantic(again)
    with pytest.raises(ValueError, match="row count"):
        run(sources=[EventReplaySource.from_snapshot(replace(snapshot, row_count=999, dataset_snapshot_id=""), tmp_path)])
    path = tmp_path / snapshot.source_files[0].reference
    path.write_bytes(path.read_bytes() + b"corrupt")
    with pytest.raises(ValueError, match="size/digest"):
        run(sources=[source])


def test_streaming_authoritative_exact_reader_and_pinned_parts(tmp_path):
    from backtest.tests.test_l2_persistence import _spool
    rows = [exact(0, 1), exact(50, 2, event="delta", seq=11, previous=10)]
    root = tmp_path / "facts"
    for index, event in enumerate(rows):
        p.write_spool(_spool(tmp_path / f"{index}.json", [thaw_json(event.fact.record)]), root)
    active, descriptors = p._active_descriptors(root, authoritative=True)
    files = [DatasetSourceFile(path.relative_to(root).as_posix(), descriptors[path]["byte_size"], descriptors[path]["sha256"]) for path in active]
    snapshot = DatasetSnapshot(1, "exact-fixture", "exact-l2", ["BTCUSDT"], ["OKX"], "PERPETUAL",
        at(0), at(50), files, "EXACT_L2_CAPTURED_FACTS_V1", 2, None, at(0))
    source = EventReplaySource.exact_l2(root, snapshot=snapshot, timing_provenance=TimingProvenance.SYNTHETIC_TEST)
    assert [e.event_id for e in source] == [e.event_id for e in rows]
    actual, observer = run(sources=[source])
    expected, _ = run(rows)
    assert semantic(actual) == semantic(expected)
    assert observer.samples[-1][1].instruments[instrument("OKX")].book.trust == "LIVE"
    with pytest.raises(ValueError, match="does not bind"):
        EventReplaySource.exact_l2(root, snapshot=replace(snapshot, row_count=3, dataset_snapshot_id=""), timing_provenance=TimingProvenance.SYNTHETIC_TEST)
    active, _ = p._active_descriptors(root, authoritative=True)
    file = next(iter(active))
    file.write_bytes(file.read_bytes() + b"corrupt")
    with pytest.raises(ValueError):
        list(source)


def test_normalized_books_never_impersonate_exact_trust():
    row = observation(0, kind="ORDER_BOOK_SNAPSHOT", payload=OrderBookSnapshotPayload([BookLevel(100, 1)], [BookLevel(101, 1)]))
    _, observer = run([row])
    book = observer.samples[0][1].instruments[instrument("BINANCE")].book
    assert book.trust == "UNTRUSTED" and book.best_bid is None
    assert "NORMALIZED_BOOK_NOT_EXACT" in book.reasons


@pytest.mark.parametrize("config,match", [
    (ReplayConfig(at(0), at(300), max_events=2), "event/cohort bound"),
    (ReplayConfig(at(0), at(300), max_cohort_events=2), "event/cohort bound"),
    (ReplayConfig(at(0), at(300), max_cohorts=2), "cohort bound"),
    (ReplayConfig(at(0), at(300), max_instruments=1), "instrument bound"),
    (ReplayConfig(at(0), at(300), max_book_levels=1), "book frame level bound"),
])
def test_explicit_memory_bounds(config, match):
    with pytest.raises(ValueError, match=match):
        run(config=config)


def test_lazy_merge_keeps_one_lookahead_per_stream():
    consumed = [0, 0]
    def rows(index):
        for ms in range(1000):
            consumed[index] += 1
            yield observation(ms, "BINANCE" if index == 0 else "OKX")
    merged = merge_events([rows(0), rows(1)])
    next(merged)
    assert consumed == [1, 1]
    next(merged)
    assert sum(consumed) == 3
    merged.close()


def test_fresh_process_hash_seeds_preserve_semantic_output(tmp_path):
    script = (
        "from backtest.replay.example import example; "
        "from backtest.engine.artifacts import canonical_digest; r=example(); "
        "print(canonical_digest([r.decisions,r.fills,r.trades,r.equity,r.metrics,r.causal_audit]))"
    )
    digests = []
    for seed in ("1", "87"):
        environment = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONDONTWRITEBYTECODE": "1",
                       "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
        digests.append(subprocess.check_output([sys.executable, "-c", script], cwd=tmp_path, env=environment, text=True).strip())
    assert digests[0] == digests[1]


def test_different_venue_availability_and_arrival_only_clock():
    rows = [observation(0, price=100), observation(25, "OKX", price=99), observation(60, price=110)]
    result, strategy = run(rows, strategy=CrossVenueExample())
    assert not [d for d in result.decisions if d["decision_time"] < at(25)]
    assert len(strategy.samples[0]["market"]["instruments"]) == 1
    assert {f["event_time"] for f in result.fills} == {at(75)}
    assert {f["reference_price"] for f in result.fills} == {110, 99}
    assert strategy.samples[-1]["time"] == at(75)


def test_checkpoint_before_binance_bootstrap_replays_buffer():
    rows = [exact(0, 1, venue="binance", event="delta"), exact(10, 2, venue="binance")]
    whole, _ = run(rows)
    prefix, _ = run(rows, stop_after=at(0))
    books = prefix.checkpoint.record["book_references"]
    assert books[instrument("BINANCE").identity]["trust"] == "AWAITING_SNAPSHOT"
    resumed, _ = run(rows, checkpoint=prefix.checkpoint)
    assert semantic(whole) == semantic(resumed)


def test_control_does_not_refresh_unchanged_book_and_degradation_persists():
    rows = [exact(0, 1), control(50, 2, "CONNECT", venue="okx")]
    _, observer = run(rows, timers=(TimerSpec("late", at(120), "observer"),))
    book = observer.samples[-1][1].instruments[instrument("OKX")].book
    assert book.last_available_time == at(0) and book.age_microseconds == 120000 and book.stale
    degraded = replace(exact(0, 1), quality=QualityStatus.DEGRADED, quality_reasons=("PARTIAL_SOURCE",))
    _, observer = run([degraded, exact(10, 2, event="delta", seq=11, previous=10), exact(20, 3, seq=20)])
    assert observer.samples[1][1].instruments[instrument("OKX")].book.quality is QualityStatus.DEGRADED
    assert observer.samples[2][1].instruments[instrument("OKX")].book.quality is QualityStatus.HEALTHY


def test_staleness_preserves_exact_microseconds_and_timer_payload_is_frozen():
    time = timestamp(utc_datetime(at(0), field="test") + timedelta(microseconds=249))
    payload = {"nested": [1]}
    timer = TimerSpec("microsecond", time, "observer", payload)
    payload["nested"].append(2)
    assert timer.payload["nested"] == (1,)
    with pytest.raises(TypeError):
        timer.payload["nested"] = ()
    _, observer = run([observation(0)], config=ReplayConfig(at(0), at(1), stale_after_microseconds=248), timers=[timer])
    value = observer.samples[-1][1].instruments[instrument("BINANCE")].values["TRADE"]
    assert value.age_microseconds == 249 and value.stale


@pytest.mark.parametrize("field,value", [("fee_bps", float("nan")), ("slippage_bps", 10000),
    ("delay_microseconds", -1), ("delay_microseconds", 0.5), ("max_events", 0),
    ("max_pending_actions", True), ("initial_equity", 0), ("notional_per_trade", float("inf"))])
def test_invalid_replay_configs(field, value):
    with pytest.raises(ValueError):
        ReplayConfig(at(0), at(300), **{field: value})


def test_bounded_pending_and_duplicate_source_registration():
    with pytest.raises(ValueError, match="pending action bound"):
        run(strategy=CrossVenueExample(), config=ReplayConfig(at(0), at(300), max_pending_actions=1))
    source = EventReplaySource.synthetic(campaign_events())
    with pytest.raises(ValueError, match="duplicate ReplaySource"):
        run(sources=[source, source])
    with pytest.raises(ValueError, match="source/strategy/timer bound"):
        run(sources=[source] * 257)


class ShortReduceReverse(Observer):
    def on_cohort(self, cohort, market, portfolio):
        plan = {at(0): (Intent.ENTER_SHORT, 1), at(10): (Intent.REDUCE, 0.5),
                at(20): (Intent.REVERSE_LONG, 1), at(30): (Intent.EXIT, 1)}
        intent, fraction = plan[cohort.simulation_time]
        return [EventDecision("event-example", "1", cohort.simulation_time, instrument("BINANCE"),
            intent, cohort.simulation_time, cohort.cohort_id, "synthetic accounting", quantity_fraction=fraction)]


def test_short_reduction_reversal_and_fee_allocation_reconcile():
    rows = [observation(ms, price=price) for ms, price in ((0, 100), (10, 90), (20, 95), (30, 110))]
    result, _ = run(rows, strategy=ShortReduceReverse(), config=ReplayConfig(at(0), at(30), delay_microseconds=0, fee_bps=4, slippage_bps=2))
    assert len(result.fills) == 5 and len(result.trades) == 3
    assert [t["side"] for t in result.trades] == ["short", "short", "long"]
    assert result.accounting_audit["event-example"]["open_positions"] == 0
    assert result.metrics["combined"]["ending_equity"] == pytest.approx(10000 + sum(t["net_pnl"] for t in result.trades))


class InvalidDecision(CrossVenueExample):
    mode = ""
    def on_cohort(self, cohort, market, portfolio):
        decision = super().on_cohort(cohort, market, portfolio)[0]
        if self.mode == "cohort":
            return [replace(decision, cohort_id="unseen")]
        if self.mode == "time":
            return [replace(decision, decision_time=at(10))]
        if self.mode == "strategy":
            return [replace(decision, strategy_id="wrong")]
        if self.mode == "input":
            return [replace(decision, input_maximum_time=at(-1))]
        return [decision, decision]


@pytest.mark.parametrize("mode", ["cohort", "time", "strategy", "input", "duplicate"])
def test_strategy_contract_cannot_bypass_engine_checks(mode):
    strategy = InvalidDecision()
    strategy.mode = mode
    with pytest.raises(ValueError):
        run(strategy=strategy)


class BarExample:
    def describe(self):
        return {"strategy_id": "bar-example", "strategy_version": "1"}
    def reset(self, context):
        pass
    def on_frame(self, frame, portfolio):
        return (Decision("bar-example", "1", frame.event_time, frame.symbol, frame.market_type,
            Intent.ENTER_LONG if not portfolio.side else Intent.EXIT, frame.close, frame.identity,
            frame.event_time, "synthetic parity"),)


def test_bar_adapter_exact_legacy_parity(tmp_path):
    frames = [MarketFrame("synthetic", i, at(i * 60_000), at((i + 1) * 60_000), "BTCUSDT", "perpetual",
        "1m", price, price + 1, price - 1, price, 10, "synthetic", True) for i, price in enumerate((100, 110, 105))]
    datasets = [{"dataset_id": "synthetic", "digest": "a" * 64, "symbol": "BTCUSDT", "start": frames[0].open_time, "end": frames[-1].event_time}]
    config = {"execution": {"fee_bps": 2, "slippage_bps": 1}, "portfolio": {"initial_equity": 10000, "notional_per_trade": 1000},
              "run": {"final_liquidation": True}, "dataset_evidence": {"synthetic": "PREVIOUSLY_SEEN"}}
    path = Path(__file__)
    loaded = LoadedStrategy("bar-example", "1", BarExample(), {"symbols": ["BTCUSDT"], "primary_interval": "1m"}, {}, path, path, path, {path.name: file_sha256(path)})
    options = {"strategies": [loaded], "test_status": ValidationStandard().new_ledger().as_dict()}
    direct_path, direct_metrics = BacktestEngine(config).run(frames=frames, dataset_identities=datasets,
        artifact_store=ArtifactStore(tmp_path / "old"), **options)
    source = BarReplaySource(tuple(frames), tuple(datasets))
    replay_path, replay_metrics = source.run(BacktestEngine(config), artifact_store=ArtifactStore(tmp_path / "bar"), **options)
    assert replay_metrics == direct_metrics
    assert json.loads((direct_path / "inputs/run-identity.json").read_text()) == json.loads((replay_path / "inputs/run-identity.json").read_text())
    for name in ("decisions", "fills", "trades", "equity"):
        pd.testing.assert_frame_equal(pd.read_parquet(direct_path / f"baseline/{name}.parquet"), pd.read_parquet(replay_path / f"baseline/{name}.parquet"))
