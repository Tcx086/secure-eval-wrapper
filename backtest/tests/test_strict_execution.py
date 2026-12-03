"""Synthetic conservation tests; no venue connectivity or fillability claim."""
from dataclasses import replace
from decimal import Decimal
import json
import random
from copy import deepcopy

import pytest

from backtest.discovery.data import l2_persistence as native
from backtest.discovery.validation import thaw_json
from backtest.engine.artifacts import ArtifactStore
from backtest.engine.contracts import Intent
from backtest.execution.liquidity import LinearInstrumentSpec, STRICT_L2_PROFILE, SharedLiquidityBudget, StrictL2Executor
from backtest.portfolio.ledger import Ledger
from backtest.replay.contracts import CausalCohort, EventDecision, ExactL2Fact, ScheduledAction, SimulationEvent, TimerSpec
from backtest.replay.state import MarketState
from backtest.replay.event_runner import EventBacktestEngine, ReplayCheckpoint, ReplayConfig
from backtest.replay.example import at, control, exact, instrument, observation
from backtest.replay.sources import EventReplaySource

D = Decimal
I = instrument("OKX")


def depth(ms=0, ordinal=1, *, asks=(("100", "5"),), bids=(("99", "20"),),
          event="snapshot", seq=10, previous=9, cycle="c1"):
    row = thaw_json(exact(ms, ordinal, event=event, seq=seq, previous=previous,
                          bid="99", ask="100", cycle=cycle).fact.record)
    for prefix, levels in (("bid", bids), ("ask", asks)):
        row[prefix + "_prices"] = [p for p, q in levels]
        row[prefix + "_sizes"] = [q for p, q in levels]
    fields = ("venue market_type symbol venue_symbol source event_type exchange_event_time_native "
              "exchange_event_time_unit first_update_id final_update_id previous_final_update_id "
              "last_update_id seq_id prev_seq_id deprecated_checksum update_id cross_sequence "
              "bid_prices bid_sizes ask_prices ask_sizes").split()
    row["fact_content_hash"] = native._hash_fields("microstructure.exact-l2-fact.v1", [(k, row[k]) for k in fields])
    fields = ("venue market_type venue_symbol source event_type cycle_id stream_ordinal "
              "local_frame_ordinal received_time available_time fact_content_hash").split()
    row["source_frame_id"] = native._hash_fields("microstructure.exact-l2-captured-occurrence.v1", [(k, row[k]) for k in fields])
    return SimulationEvent(ExactL2Fact(row, "SYNTHETIC_TEST"))


class Orders:
    def __init__(self, sid, orders):
        self.sid, self.orders = sid, orders

    def describe(self):
        return dict(strategy_id=self.sid, strategy_version="1",
                    parameters={"orders": self.orders, "labels": ["SYNTHETIC_ONLY"]})

    def reset(self, context):
        pass

    def on_cohort(self, cohort, market, portfolio):
        return [EventDecision(self.sid, "1", cohort.simulation_time, I, Intent(intent),
                cohort.simulation_time, cohort.cohort_id, "synthetic IOC",
                execution_profile=STRICT_L2_PROFILE, quantity=quantity, limit_price=limit)
                for ms, intent, quantity, limit in self.orders if at(ms) == cohort.simulation_time]


def buy(ms, quantity="4", limit=None):
    return (ms, "enter_long", quantity, limit)


def config(**kwargs):
    defaults = dict(start_time=at(0), end_time=at(5000), delay_microseconds=0,
                    execution_profile=STRICT_L2_PROFILE,
                    strict_instruments=(LinearInstrumentSpec(I.identity, "BASE", "1", "1", "1", "synthetic-linear-v1"),))
    return ReplayConfig(**(defaults | kwargs))


def run(rows, strategies, *, cfg=None, extra_times=(), **kwargs):
    return EventBacktestEngine(cfg or config()).run(
        sources=[EventReplaySource.synthetic(rows)], strategies=strategies,
        timers=[TimerSpec("tick-" + str(t), at(t), "test") for t in extra_times], **kwargs)


def filled(result, sid=None):
    return sum((D(f["native_quantity"]) for f in result.fills
                if sid is None or f["strategy_id"] == sid), D(0))


def test_shared_strategies_and_successive_orders_cannot_respend_depth():
    result = run([depth()], [Orders("a", [buy(0), buy(2)]), Orders("b", [buy(1)])], extra_times=(1, 2))
    assert filled(result, "a") == 4
    assert filled(result, "b") == 1
    assert filled(result) == 5
    assert [r["status"] for r in result.arrivals] == ["FILLED", "CANCELED_IOC", "CANCELED_IOC"]
    for row in result.arrivals:
        assert D(row["filled_quantity"]) + D(row["canceled_quantity"]) == D(row["requested_quantity"])
        assert row["remaining_quantity"] == "0"


def test_snapshot_hour_cycle_and_recovery_do_not_refill_spent_capacity():
    rows = [depth(),
            depth(1, 2),  # a new capture identity for unchanged content is not new supply
            depth(2, 3, asks=(("100", "7"),), event="delta", seq=11, previous=10),
            control(3, 4, venue="okx"),
            depth(4, 1, asks=(("100", "20"), ("101", "30")), cycle="next-hour"),
            depth(5, 2, asks=(("100", "21"), ("101", "30")), event="delta",
                  seq=11, previous=10, cycle="next-hour")]
    result = run(rows, [Orders("a", [buy(i, "100") for i in range(6)])])
    amounts = [D(row["filled_quantity"]) for row in result.arrivals]
    assert amounts == [5, 0, 2, 0, 0, 1]
    assert filled(result) == 8


def test_depth_walk_limit_and_lot_rounding():
    result = run([depth(asks=(("100", "2"), ("101", "3")))],
                 [Orders("a", [buy(0, "4")])])
    assert [(D(f["price"]), D(f["native_quantity"])) for f in result.fills] == [(100, 2), (101, 2)]
    limited = run([depth(asks=(("100", "2.4"), ("101", "3")))],
                  [Orders("a", [buy(0, "4", "100")])])
    assert filled(limited) == 2
    assert limited.arrivals[0]["canceled_quantity"] == "2"


def test_each_native_update_in_same_cohort_is_accounted_once():
    rows = [depth(), depth(1, 2, asks=(("100", "1"),), event="delta", seq=11, previous=10),
            depth(1, 3, asks=(("100", "5"),), event="delta", seq=12, previous=11)]
    result = run(rows, [Orders("a", [buy(0, "5"), buy(1, "5")])])
    assert [D(a["filled_quantity"]) for a in result.arrivals] == [5, 4]
    with pytest.raises(ValueError, match="duplicate"):
        run([rows[0], rows[0]], [Orders("a", [buy(0)])])


def test_strategy_permutation_and_partitioning_have_identical_allocation():
    rows = [depth(), depth(1, 2)]
    strategies = [Orders("a", [buy(0)]), Orders("b", [buy(0)])]
    first = run(rows, strategies)
    second = EventBacktestEngine(config()).run(
        sources=[EventReplaySource.synthetic([r]) for r in reversed(rows)],
        strategies=list(reversed(strategies)))
    assert first.fills == second.fills
    assert first.arrivals == second.arrivals
    assert filled(first) == 5


def test_causal_arrival_future_perturbation_and_checkpoint_preserve_budget():
    rows = [depth(), depth(2, 2, asks=(("100", "7"),), event="delta", seq=11, previous=10)]
    strategies = [Orders("a", [buy(0), buy(2)]), Orders("b", [buy(1)])]
    cfg = config(delay_microseconds=1000)
    full = run(rows, strategies, cfg=cfg, extra_times=(1, 2))
    prefix = run(rows, strategies, cfg=cfg, extra_times=(1, 2), stop_after=at(1))
    cp = ReplayCheckpoint(**json.loads(json.dumps(prefix.checkpoint.to_record())))
    restored = run(rows, strategies, cfg=cfg, extra_times=(1, 2), checkpoint=cp)
    assert restored.fills == full.fills
    assert restored.checkpoint == full.checkpoint
    assert filled(full) == 7
    assert all(f["event_time"] >= at(1) for f in full.fills)
    changed = run([rows[0], depth(2, 2, asks=(("100", "100"),), event="delta", seq=11, previous=10)],
                  strategies, cfg=cfg, extra_times=(1, 2))
    assert [f for f in full.fills if f["event_time"] <= at(1)] == [
        f for f in changed.fills if f["event_time"] <= at(1)]
    record = thaw_json(cp.record)
    record["liquidity"]["revision"] += 1
    with pytest.raises(ValueError, match="diverged"):
        run(rows, strategies, cfg=cfg, extra_times=(1, 2), checkpoint=ReplayCheckpoint(record))


def test_decimal_partial_add_exit_fees_reconcile_in_existing_ledger():
    rows = [depth(asks=(("100", "2"),)),
            depth(1, 2, asks=(("100", "0"), ("111", "2")), bids=(("99", "0"), ("110", "2")),
                  event="delta", seq=11, previous=10)]
    result = run(rows, [Orders("a", [buy(0, "2"), (1, "exit", "2", None)])], cfg=config(fee_bps=10))
    audit = result.accounting_audit["a"]
    assert D(audit["gross_pnl"]) == 20
    assert D(audit["fees"]) == D(".42")
    assert D(audit["cash_pnl"]) == D("19.58")
    assert audit["open_positions"] == 0
    assert result.identity["economics_complete"] is False
    assert result.metrics["combined"]["net_pnl"] is None  # funding etc not silently zero


def test_global_capital_budget_and_partial_additions():
    result = run([depth(asks=(("100", "20"),))],
                 [Orders("a", [buy(0, "2"), buy(2, "2")]), Orders("b", [buy(1, "20")])],
                 cfg=config(initial_equity=500), extra_times=(1, 2))
    assert filled(result) <= 5
    result = run([depth()], [Orders("a", [buy(0, "2"), buy(1, "2"), (2, "exit", "4", None)])],
                 extra_times=(1, 2))
    assert result.accounting_audit["a"]["open_positions"] == 0
    assert sum(D(t["quantity"]) for t in result.trades) == 4


def test_stale_gap_or_normalized_book_never_falls_back_to_trade_price():
    stale = run([depth()], [Orders("a", [buy(2000)])], extra_times=(2000,))
    assert not stale.fills
    untrusted = run([depth(), control(1, 2, venue="okx"), observation(1, "OKX")],
                    [Orders("a", [buy(1)])])
    assert not untrusted.fills
    missing_mark = run([depth(), control(1, 2, venue="okx")], [Orders("a", [buy(0)])])
    assert missing_mark.metrics["combined"]["ending_equity"] is None
    assert missing_mark.accounting_audit["a"]["open_positions"] == 1


@pytest.mark.parametrize("quantity", ["0", "-1", "NaN", "Infinity", "1e999", 1.0])
def test_bad_explicit_quantity_is_rejected(quantity):
    with pytest.raises((TypeError, ValueError)):
        run([depth()], [Orders("a", [buy(0, quantity)])])


def test_missing_metadata_wrong_profile_and_unsupported_reversal_fail_closed():
    with pytest.raises(ValueError):
        config(strict_instruments=())
    with pytest.raises(ValueError):
        config(slippage_bps=1)
    with pytest.raises(ValueError):
        run([depth()], [Orders("a", [(0, "reverse_long", "1", None)])])
    with pytest.raises(ValueError):
        run([depth()], [Orders("a", [buy(0, "0.5")])])


def test_artifacts_name_actual_profile_and_preserve_exact_claims(tmp_path):
    result = run([depth()], [Orders("a", [buy(0)])], artifact_store=ArtifactStore(tmp_path))
    manifest = json.loads((result.run_path / "manifest.json").read_text())
    assert manifest["execution_assumptions"]["profile"] == STRICT_L2_PROFILE
    assert manifest["execution_assumptions"]["economics_complete"] is False
    claims = json.loads((result.run_path / "audit/liquidity.json").read_text())
    assert claims == result.quality_audit["liquidity"]
    assert result.arrivals[0]["liquidity_claims"][0]["quantity"] == "4"


def test_bounds_stop_without_forgetting_spent_levels():
    with pytest.raises(ValueError, match="liquidity.*bound"):
        run([depth(), depth(1, 2, asks=(("101", "5"),), bids=(("98", "20"),))],
            [Orders("a", [buy(0)])], cfg=config(max_book_levels=2))


def test_reservation_revision_native_book_immutability_and_duplicate_fact():
    budget = SharedLiquidityBudget(max_levels=10, max_events=10)
    state = MarketState(stale_after_us=1000000, max_instruments=1, max_book_levels=10, liquidity=budget)
    fact = depth()
    state.apply(CausalCohort(at(0), frozenset([fact])))
    native_hash = state.books[I].content_hash()
    plan = budget.plan(I.identity, side="asks", quantity=D(4), lot=D(1), tick=D(1))
    budget.commit(plan)
    checkpoint = budget.to_record()
    budget.observe(fact, state.books[I], healthy=True)
    assert budget.to_record() == checkpoint
    assert state.books[I].content_hash() == native_hash
    with pytest.raises(ValueError, match="stale liquidity"):
        budget.commit(plan)
    assert budget.to_record() == checkpoint
    other = budget.plan(I.identity, side="asks", quantity=D(4), lot=D(1), tick=D(1))
    assert sum(q for p, q in other.levels) == 1


@pytest.mark.parametrize("seed", range(8))
def test_random_depth_changes_match_independent_conservation_recurrence(seed):
    rng = random.Random(seed)
    budget = SharedLiquidityBudget(max_levels=10, max_events=200)
    state = MarketState(stale_after_us=1000000, max_instruments=1, max_book_levels=10, liquidity=budget)
    q, remaining = 5, 5
    state.apply(CausalCohort(at(0), frozenset([depth(asks=(("100", "5"), ("101", "1")))])))
    for n in range(1, 80):
        next_q = rng.randrange(1, 11)
        snapshot = n % 7 == 0
        fact = depth(n, n + 1, asks=(("100", str(next_q)), ("101", "1")),
                     event="snapshot" if snapshot else "delta", seq=10 + n, previous=9 + n)
        state.apply(CausalCohort(at(n), frozenset([fact])))
        remaining = min(remaining, next_q) if snapshot else max(0, min(next_q, remaining + next_q - q))
        request = rng.randrange(1, 15)
        plan = budget.plan(I.identity, side="asks", quantity=D(request), lot=D(1), tick=D(1), limit=D(100))
        assert sum(size for price, size in plan.levels) == min(request, remaining)
        budget.commit(plan)
        remaining -= min(request, remaining)
        q = next_q


def test_failed_ledger_application_does_not_spend_and_retry_is_idempotent(monkeypatch):
    budget = SharedLiquidityBudget(max_levels=10, max_events=10)
    state = MarketState(stale_after_us=1000000, max_instruments=1, max_book_levels=10, liquidity=budget)
    cohort = CausalCohort(at(0), frozenset([depth()]))
    state.apply(cohort)
    executor = StrictL2Executor(config().strict_instruments, budget, fee_bps=10, max_fills=10)
    ledger = Ledger(10000, exact=True)
    d = EventDecision("a", "1", at(0), I, Intent.ENTER_LONG, at(0), cohort.cohort_id,
                      "synthetic", execution_profile=STRICT_L2_PROFILE, quantity="4")
    action = ScheduledAction(d, at(0))
    before = budget.to_record()
    with monkeypatch.context() as patch:
        def fail(_):
            raise RuntimeError("injected ledger failure")
        patch.setattr(ledger, "apply_priced_batch", fail)
        with pytest.raises(RuntimeError):
            executor.arrive(action, state.view(at(0)), ledger)
    assert budget.to_record() == before
    assert not ledger.fills and not executor.completed
    first = deepcopy(executor.arrive(action, state.view(at(0)), ledger))
    spent = budget.to_record()
    second = executor.arrive(action, state.view(at(0)), ledger)
    assert second == first and len(ledger.fills) == 1
    second["liquidity_claims"].clear()
    assert executor.arrive(action, state.view(at(0)), ledger) == first
    assert budget.to_record() == spent
    assert ledger.cash_pnl == D("-.4")


def test_ledger_id_conflicts_and_bad_batch_are_atomic():
    result = run([depth(asks=(("100", "2"), ("101", "3")))], [Orders("a", [buy(0)])])
    records = deepcopy(result.fills)
    for row in records:
        for key in ("quantity", "price", "reference_price", "notional", "fee", "slippage", "slippage_bps"):
            row[key] = D(row[key])
    ledger = Ledger(10000, exact=True)
    bad = deepcopy(records)
    bad[1]["fee"] = D("NaN")
    with pytest.raises(ValueError):
        ledger.apply_priced_batch(bad)
    assert not ledger.fills and not ledger.positions and ledger.cash_pnl == 0
    assert ledger.apply_priced_batch(records)
    before = deepcopy(ledger.positions)
    assert ledger.apply_priced_batch(records) is False
    changed = deepcopy(records)
    changed[0]["fee"] += 1
    with pytest.raises(ValueError, match="conflicting"):
        ledger.apply_priced_batch(changed)
    assert ledger.positions == before and len(ledger.fills) == 2


def test_linear_contract_multiplier_and_explicit_short_exit():
    cfg = config(strict_instruments=(LinearInstrumentSpec(I.identity, "CONTRACTS", "1", "1", "0.01", "synthetic-contract-v1"),))
    result = run([depth()], [Orders("a", [(0, "enter_short", "2", None), (1, "exit", "2", None)])],
                 cfg=cfg, extra_times=(1,))
    assert sum(D(f["quantity"]) for f in result.fills) == D(".04")
    assert result.accounting_audit["a"]["open_positions"] == 0
    assert D(result.accounting_audit["a"]["gross_pnl"]) == D("-.02")


def test_short_depth_walk_accounts_for_spread_in_shared_capital():
    result = run([depth(bids=(("90", "20"),), asks=(("110", "20"),))],
                 [Orders("a", [(0, "enter_short", "20", None)]), Orders("b", [buy(1, "20")])],
                 cfg=config(initial_equity=1000, fee_bps=10), extra_times=(1,))
    assert filled(result, "a") == 9
    assert filled(result, "b") == 0
    for row in result.equity:
        if row["strategy_id"] == "combined":
            assert D(row["gross_exposure"]) <= D(row["equity"])


def test_standalone_synthetic_example():
    from examples.strict_execution import example
    assert filled(example()) == 1


@pytest.mark.parametrize("scenario", ["multiple", "closed", "unavailable"])
def test_strict_artifacts_handle_zero_exposure_and_unavailable_valuation(tmp_path, scenario):
    from backtest.replay.artifacts import write_event_run
    from examples.strict_execution import example
    import pyarrow.parquet as parquet
    if scenario == "multiple":
        result = example()
    elif scenario == "closed":
        result = run([depth()], [Orders("a", [buy(0), (1, "exit", "4", None)])], extra_times=(1,))
    else:
        result = run([depth(), control(1, 2, venue="okx")], [Orders("a", [buy(0)])])
    path = write_event_run(ArtifactStore(tmp_path), result, verified=True)
    rows = parquet.read_table(path / "baseline/equity.parquet").to_pylist()
    assert all(r["gross_exposure"] is None or isinstance(r["gross_exposure"], str) for r in rows)
    if scenario == "unavailable":
        assert any(r["equity"] is None for r in rows)
    else:
        assert any(r["gross_exposure"] == "0" for r in rows)
    assert json.loads((path / "manifest.json").read_text())["final_run_status"] == "COMPLETE"


def test_strict_reconciliation_does_not_hide_small_cash_errors(monkeypatch):
    original = Ledger.apply_priced_batch
    def corrupt(self, records):
        applied = original(self, records)
        self.cash_pnl += D("0.000000000001")
        return applied
    monkeypatch.setattr(Ledger, "apply_priced_batch", corrupt)
    with pytest.raises(ValueError, match="combined accounting cash"):
        run([depth()], [Orders("a", [buy(0)])])
