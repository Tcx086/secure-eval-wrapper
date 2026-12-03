"""One causal clock; existing fill, accounting, metric and artifact authorities."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, localcontext
import heapq
import inspect
from itertools import islice
from math import isclose, isfinite
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from backtest.discovery.validation import require_mapping, thaw_json, utc_datetime
from backtest.engine.artifacts import canonical_digest, file_sha256, safe_segment
from backtest.engine.runner import BacktestEngine
from backtest.execution.simulator import ArrivedOrder
from backtest.metrics.standard import standardized_metrics
from backtest.portfolio.ledger import Ledger, exact_record
from backtest.execution.liquidity import (
    STRICT_L2_PROFILE, LinearInstrumentSpec, SharedLiquidityBudget, StrictL2Executor, decimal_value,
)
from .contracts import (
    CHECKPOINT_POLICY, COHORT_POLICY, EXECUTION_PROFILE, REPLAY_VERSION,
    CausalCohort, EventDecision, ScheduledAction, TimerSpec, timestamp,
)
from .sources import merge_events
from .state import MarketState


@dataclass(frozen=True)
class ReplayConfig:
    start_time: str
    end_time: str
    delay_microseconds: int = 50000
    stale_after_microseconds: int = 1000000
    initial_equity: float = 10000.0
    notional_per_trade: float = 1000.0
    fee_bps: float = 0.0
    slippage_bps: float = 0.0
    max_events: int = 100000
    max_cohorts: int = 10000
    max_pending_actions: int = 10000
    max_instruments: int = 128
    max_cohort_events: int = 10000
    max_book_levels: int = 100000
    execution_profile: str = EXECUTION_PROFILE
    strict_instruments: tuple[LinearInstrumentSpec, ...] = ()

    def __post_init__(self):
        for key in ("start_time", "end_time"):
            object.__setattr__(self, key, timestamp(getattr(self, key)))
        if self.start_time > self.end_time:
            raise ValueError("invalid replay time range")
        for key in ("delay_microseconds", "stale_after_microseconds"):
            if type(getattr(self, key)) is not int or getattr(self, key) < 0:
                raise ValueError(f"{key} must be a nonnegative integer")
        for key in ("max_events", "max_cohorts", "max_pending_actions", "max_instruments", "max_cohort_events", "max_book_levels"):
            if type(getattr(self, key)) is not int or getattr(self, key) <= 0:
                raise ValueError(f"{key} must be a positive integer")
        for key in ("initial_equity", "notional_per_trade", "fee_bps", "slippage_bps"):
            value = getattr(self, key)
            if not isfinite(value) or value < 0 or (key in {"initial_equity", "notional_per_trade"} and value == 0):
                raise ValueError(f"invalid {key}")
        if self.slippage_bps >= 10000:
            raise ValueError("slippage must leave positive prices")
        object.__setattr__(self, "strict_instruments", tuple(self.strict_instruments))
        if self.execution_profile not in {EXECUTION_PROFILE, STRICT_L2_PROFILE}:
            raise ValueError("unknown execution profile")
        if self.execution_profile == STRICT_L2_PROFILE:
            if not self.strict_instruments or self.slippage_bps:
                raise ValueError("strict depth requires explicit metadata and no proxy slippage")
            if any(not isinstance(s, LinearInstrumentSpec) for s in self.strict_instruments):
                raise ValueError("strict metadata must be typed")
            if len({s.instrument for s in self.strict_instruments}) != len(self.strict_instruments):
                raise ValueError("duplicate strict instrument metadata")
            if len(self.strict_instruments) > self.max_instruments:
                raise ValueError("strict metadata instrument bound exceeded")
            decimal_value(format(Decimal(str(self.initial_equity)), "f"))
            decimal_value(format(Decimal(str(self.fee_bps)), "f"), positive=False)
        elif self.strict_instruments:
            raise ValueError("strict metadata requires opt-in strict profile")


@dataclass(frozen=True)
class ReplayCheckpoint:
    record: Mapping
    checkpoint_id: str = ""

    def __post_init__(self):
        frozen = require_mapping(self.record, field="checkpoint")
        if frozen.get("policy") != CHECKPOINT_POLICY:
            raise ValueError("unsupported strategy checkpoint policy")
        timestamp(frozen["simulation_time"])
        expected = "checkpoint-" + canonical_digest(thaw_json(frozen))
        if self.checkpoint_id and self.checkpoint_id != expected:
            raise ValueError("checkpoint identity mismatch")
        object.__setattr__(self, "record", frozen)
        object.__setattr__(self, "checkpoint_id", expected)

    def to_record(self):
        return {"record": thaw_json(self.record), "checkpoint_id": self.checkpoint_id}


@dataclass
class EventRunResult:
    decisions: list
    fills: list
    trades: list
    equity: list
    metrics: dict
    arrivals: list
    causal_audit: list
    quality_audit: dict
    checkpoint: ReplayCheckpoint
    identity: dict
    accounting_audit: dict
    run_path: Path | None = None


class EventBacktestEngine:
    def __init__(self, config: ReplayConfig):
        self.config = config

    def run(self, *, sources, strategies, timers=(), checkpoint: ReplayCheckpoint | None = None,
            stop_after: str | None = None, artifact_store=None, strategy_source_files=None):
        with localcontext() as context:
            context.prec = 128
            return self._run(sources=sources, strategies=strategies, timers=timers, checkpoint=checkpoint,
                             stop_after=stop_after, artifact_store=artifact_store,
                             strategy_source_files=strategy_source_files)

    def _run(self, *, sources, strategies, timers=(), checkpoint=None,
             stop_after=None, artifact_store=None, strategy_source_files=None):
        config = self.config
        strict = config.execution_profile == STRICT_L2_PROFILE
        sources = tuple(islice(sources, 257))
        strategies = tuple(islice(strategies, 65))
        timers = tuple(islice(timers, config.max_events + 1))
        if not sources or len(sources) > 256 or not strategies or len(strategies) > 64 or len(timers) > config.max_events:
            raise ValueError("empty input or source/strategy/timer bound exceeded")
        if len({s.source_id for s in sources}) != len(sources):
            raise ValueError("duplicate ReplaySource identity")
        if not all(isinstance(t, TimerSpec) for t in timers) or len({t.timer_id for t in timers}) != len(timers):
            raise ValueError("invalid or duplicate timer identity")
        if any(t.scheduled_time < config.start_time for t in timers):
            raise ValueError("timer precedes replay anchor")
        limit = timestamp(stop_after) if stop_after is not None else config.end_time
        if not config.start_time <= limit <= config.end_time:
            raise ValueError("stop boundary outside replay range")
        descriptions, implementations = {}, {}
        for strategy in strategies:
            description = thaw_json(require_mapping(strategy.describe(), field="strategy description"))
            sid, version = description["strategy_id"], description["strategy_version"]
            safe_segment(sid, field="strategy_id")
            safe_segment(version, field="strategy_version")
            if sid == "combined" or sid in descriptions:
                raise ValueError("duplicate or reserved strategy identity")
            parameters = require_mapping(description["parameters"], field="strategy parameters", allow_empty=True)
            module_path = inspect.getsourcefile(type(strategy))
            if module_path is None:
                raise ValueError("event strategy must have inspectable source code")
            paths = [Path(module_path), *(strategy_source_files or {}).get(sid, ())]
            hashes = sorted({(Path(p).name, file_sha256(Path(p))) for p in paths})
            descriptions[sid] = {"strategy_id": sid, "strategy_version": version,
                                 "parameters": thaw_json(parameters), "source_hashes": hashes}
            implementations[sid] = strategy
        strategy_ids = sorted(implementations)
        source_records = sorted(({"source_id": s.source_id, **thaw_json(s.provenance)} for s in sources), key=lambda s: s["source_id"])
        package = Path(__file__).resolve().parents[1]
        code_files = [p for folder in ("replay", "engine", "execution", "portfolio", "metrics", "validation", "discovery")
                      for p in (package / folder).rglob("*.py")]
        code_files.append(package / "validation" / "strategy-test-standard.yaml")
        code_hashes = {p.relative_to(package).as_posix(): file_sha256(p) for p in sorted(code_files)}
        identity = {"replay_version": REPLAY_VERSION, "cohort_policy": COHORT_POLICY,
            "execution_profile": config.execution_profile, "config": asdict(config),
            "sources": source_records, "strategies": [descriptions[s] for s in strategy_ids],
            "timers": [t.to_record() for t in sorted(timers, key=lambda t: t.timer_id)],
            "code_hash": canonical_digest(code_hashes), "code_hashes": code_hashes}
        if strict:
            identity.update(economics_complete=False, order_policy="IOC_ONLY_CLOSE_BEFORE_REVERSE",
                            liquidity_policy="SHARED_NATIVE_DEPTH_NO_SNAPSHOT_REFILL_V1",
                            arrival_priority="ARRIVAL_TIME_DECISION_TIME_ACTION_ID_V1")
        binding = canonical_digest(identity)
        if checkpoint and (checkpoint.record["input_binding"] != binding or checkpoint.record["simulation_time"] > limit):
            raise ValueError("checkpoint does not bind this replay or stop boundary")
        for sid in strategy_ids:
            implementations[sid].reset(require_mapping({"replay_version": REPLAY_VERSION, "cohort_policy": COHORT_POLICY,
                "strategy_id": sid, "parameters": descriptions[sid]["parameters"]}, field="run context"))
        accounting = BacktestEngine({"execution": {"fee_bps": config.fee_bps, "slippage_bps": config.slippage_bps},
            "portfolio": {"initial_equity": config.initial_equity, "notional_per_trade": config.notional_per_trade}})
        ledger = Ledger(config.initial_equity, exact=strict)
        liquidity = SharedLiquidityBudget(max_levels=config.max_book_levels, max_events=config.max_events) if strict else None
        executor = StrictL2Executor(config.strict_instruments, liquidity, fee_bps=config.fee_bps,
                                   max_fills=config.max_events) if strict else None
        state = MarketState(stale_after_us=config.stale_after_microseconds, max_instruments=config.max_instruments,
                            max_book_levels=config.max_book_levels, liquidity=liquidity)
        # ponytail: bounded in-memory outputs and Ledger's quadratic equity scan;
        # stream artifacts/incremental peaks before lifting the explicit cohort cap.
        decisions, arrivals, audits = [], [], []
        seen, cursors, pending = {}, {}, []
        seen_facts = set()
        timer_heap = [(t.scheduled_time, t.timer_id, t) for t in timers]
        heapq.heapify(timer_heap)
        time = config.start_time
        resumed = checkpoint is None

        def checkpoint_now():
            market_reference = state.checkpoint_reference(time)
            record = {"policy": CHECKPOINT_POLICY, "input_binding": binding,
                "anchor": config.start_time, "simulation_time": time, "source_cursors": cursors,
                "market_state_digest": canonical_digest(market_reference),
                "book_references": {i.identity: {"trust": b.trust, "content_hash": b.content_hash(),
                    "latest_source_frame_id": b.latest.get("source_frame_id") if b.latest else None,
                    "buffer_digest": canonical_digest(b.buffer)} for i, b in state.books.items()},
                "remaining_timers": [t.to_record() for _, _, t in sorted(timer_heap)],
                "pending_actions": [a.to_record() for _, _, _, a in sorted(pending)],
                "accounting": {"cash_pnl": ledger.cash_pnl, "cash_by_strategy": dict(ledger.cash_pnl_by_strategy),
                    "positions": [asdict(p) for _, p in sorted(ledger.positions.items())],
                    "marks": [[*k, v] for k, v in sorted(ledger.latest_prices.items())],
                    "turnover": ledger.turnover_notional},
                "output_digest": canonical_digest([decisions, ledger.fills, ledger.trades, ledger.equity, arrivals, audits]),
                "events_processed": len(seen), "cohorts_processed": len(audits)}
            if strict:
                record.update(liquidity=liquidity.to_record(), order_receipts=executor.completed,
                              fill_receipts=ledger.applied_fills)
            return ReplayCheckpoint(exact_record(record) if strict else record)

        def arrive(action, view):
            if action.arrival_time != time:
                raise ValueError("action fired outside arrival time")
            if strict:
                arrivals.append(executor.arrive(action, view, ledger))
                return
            decision = action.decision
            instrument_view = view.instruments.get(decision.instrument)
            trade = instrument_view.values.get("TRADE") if instrument_view else None
            row = {**action.to_record(), "reference_price": None, "price_event_ids": [], "status": "REJECTED_NO_FRESH_HEALTHY_TRADE"}
            if trade and trade.payload is not None and trade.quality.value == "HEALTHY" and not trade.stale:
                price = trade.payload.price
                request = ArrivedOrder(decision.strategy_id, decision.strategy_version, decision.instrument.identity,
                    time, decision.intent, price, decision.decision_id, decision.reason,
                    decision.quantity_fraction, decision.notional_scale)
                count = len(ledger.fills)
                accounting.execute_arrival(request, ledger)
                row.update(reference_price=price, price_event_ids=sorted(trade.event_ids),
                    price_available_time=trade.last_available_time,
                    status="FILLED" if len(ledger.fills) > count else "NO_POSITION_CHANGE")
            arrivals.append(row)

        stream = merge_events(sources)
        try:
            event = next(stream, None)
            while True:
                times = ([event.available_time] if event else []) + ([timer_heap[0][0]] if timer_heap else []) + ([pending[0][0]] if pending else [])
                if not times or min(times) > limit:
                    break
                time = min(times)
                if time < config.start_time:
                    raise ValueError("source starts before replay anchor; choose an earlier anchor")
                if len(audits) >= config.max_cohorts:
                    raise ValueError("cohort bound exceeded")
                facts = []
                while event and event.available_time == time:
                    if event.event_id in seen or event.factual_id in seen_facts:
                        raise ValueError("duplicate factual event identity")
                    if len(seen) >= config.max_events or len(facts) >= config.max_cohort_events:
                        raise ValueError("event/cohort bound exceeded")
                    seen[event.event_id] = time
                    seen_facts.add(event.factual_id)
                    facts.append(event)
                    event = next(stream, None)
                due_actions, due_timers = [], []
                while pending and pending[0][0] == time:
                    due_actions.append(heapq.heappop(pending)[3])
                while timer_heap and timer_heap[0][0] == time:
                    due_timers.append(heapq.heappop(timer_heap)[2])
                cohort = CausalCohort(time, frozenset(facts), tuple(due_timers), frozenset(a.action_id for a in due_actions))
                state.apply(cohort)
                for lane in sorted({e.lane for e in facts}):
                    lane_ids = sorted(e.event_id for e in facts if e.lane == lane)
                    prior = cursors.get(lane, {"count": 0, "prefix_digest": None})
                    cursors[lane] = {"count": prior["count"] + len(lane_ids), "available_watermark": time,
                                    "prefix_digest": canonical_digest([prior["prefix_digest"], lane_ids])}
                view = state.view(time)
                for instrument, current in view.instruments.items():
                    if strict:
                        book = current.book
                        if book.trust == "LIVE" and book.quality.value == "HEALTHY" and not book.stale:
                            mark = (Decimal(book.best_bid) + Decimal(book.best_ask)) / 2
                            ledger.mark(strategy_ids, instrument.identity, mark)
                        else:
                            for sid in strategy_ids:
                                ledger.latest_prices.pop((sid, instrument.identity), None)
                        continue
                    trade = current.values.get("TRADE")
                    if trade and trade.payload is not None and trade.quality.value != "INVALID":
                        ledger.mark(strategy_ids, instrument.identity, trade.payload.price)
                for action in due_actions:
                    arrive(action, view)
                new_actions = []
                for sid in strategy_ids:
                    portfolio = MappingProxyType({i: ledger.view(sid, i.identity) for i in view.instruments})
                    emitted = implementations[sid].on_cohort(cohort, view, portfolio)
                    instruments_used = set()
                    for decision in emitted:
                        if len(decisions) >= config.max_events:
                            raise ValueError("decision bound exceeded")
                        if not isinstance(decision, EventDecision):
                            raise TypeError("event strategy emitted a non-event decision")
                        if decision.execution_profile != config.execution_profile:
                            raise ValueError("decision/run execution profile mismatch")
                        if (decision.strategy_id != sid or decision.strategy_version != descriptions[sid]["strategy_version"]
                            or decision.decision_time != time or decision.cohort_id != cohort.cohort_id):
                            raise ValueError("decision strategy/time/cohort mismatch")
                        if decision.instrument not in view.instruments or decision.instrument in instruments_used:
                            raise ValueError("unknown instrument or simultaneous conflicting decisions")
                        if any(ref not in seen or seen[ref] > decision.input_maximum_time for ref in decision.source_event_ids):
                            raise ValueError("decision references unavailable or future input")
                        instruments_used.add(decision.instrument)
                        decisions.append({"decision_id": decision.decision_id, **decision.to_record()})
                        arrival = timestamp(utc_datetime(time, field="decision") + timedelta(microseconds=config.delay_microseconds))
                        new_actions.append(ScheduledAction(decision, arrival))
                for action in sorted(new_actions, key=lambda a: a.action_id):
                    if action.arrival_time == time:
                        arrive(action, view)
                    else:
                        if len(pending) >= config.max_pending_actions:
                            raise ValueError("pending action bound exceeded")
                        heapq.heappush(pending, (action.arrival_time, action.decision.decision_time, action.action_id, action))
                ledger.record_equity(time, strategy_ids)
                audits.append({"simulation_time": time, "cohort_id": cohort.cohort_id,
                    "factual_count": len(facts), "timer_ids": [t.timer_id for t in cohort.timers],
                    "arrival_ids": sorted(cohort.arrival_ids), "state_digest": canonical_digest(view.to_record())})
                if checkpoint and time == checkpoint.record["simulation_time"]:
                    if checkpoint_now().checkpoint_id != checkpoint.checkpoint_id:
                        raise ValueError("checkpoint replay diverged")
                    resumed = True
                if checkpoint and time > checkpoint.record["simulation_time"] and not resumed:
                    raise ValueError("checkpoint boundary not found")
        finally:
            stream.close()
        if not audits:
            raise ValueError("replay contains no causal cohorts")
        if not resumed:
            raise ValueError("checkpoint boundary not reached")
        final_checkpoint = checkpoint_now()
        metrics = {}
        for scope in ["combined", *strategy_ids]:
            scoped = lambda rows: rows if scope == "combined" else [r for r in rows if r["strategy_id"] == scope]
            fills, trades = scoped(ledger.fills), scoped(ledger.trades)
            equity = [r for r in ledger.equity if r["strategy_id"] == scope]
            metrics[scope] = standardized_metrics(initial_equity=config.initial_equity, fills=fills, trades=trades,
                equity=[r for r in equity if r["equity"] is not None], signals=len(scoped(decisions)),
                accepted_signals=len({r["decision_id"] for r in fills}))
            if strict and equity and equity[-1]["equity"] is None:
                metrics[scope]["ending_equity"] = None
        accounting_audit = {}
        for sid in strategy_ids:
            fills = [f for f in ledger.fills if f["strategy_id"] == sid]
            trades = [t for t in ledger.trades if t["strategy_id"] == sid]
            positions = {symbol: p for (owner, symbol), p in ledger.positions.items() if owner == sid}
            inventory = defaultdict(Decimal if strict else float)
            cash_flow = ledger.number(0)
            for fill in fills:
                signed = fill["quantity"] * (1 if fill["order_side"] == "buy" else -1)
                inventory[fill["symbol"]] += signed
                cash_flow -= signed * fill["price"] + fill["fee"]
            def close(a, b):
                if a is None or b is None:
                    return a is b
                if strict:
                    # Weighted average division may recur; retain 100 significant digits.
                    return abs(a - b) <= Decimal("1e-100") * max(1, abs(a), abs(b))
                return isclose(a, b, rel_tol=1e-10, abs_tol=1e-8)
            metric_close = lambda a, b: (a is b) if a is None or b is None else isclose(a, b, rel_tol=1e-10, abs_tol=1e-8)
            if not set(positions).issubset(inventory) or any(not close(quantity, positions[symbol].side * positions[symbol].quantity if symbol in positions else 0)
                   for symbol, quantity in inventory.items()):
                raise ValueError("accounting inventory reconciliation failed")
            gross = sum((1 if t["side"] == "long" else -1) * (t["exit_price"] - t["entry_price"]) * t["quantity"] for t in trades)
            fees = sum(f["fee"] for f in fills)
            missing_mark = any(q and (sid, symbol) not in ledger.latest_prices for symbol, q in inventory.items())
            expected_equity = None if missing_mark else ledger.initial_equity + cash_flow + sum(
                q * ledger.latest_prices.get((sid, symbol), 0) for symbol, q in inventory.items())
            if not (close(gross - fees, ledger.cash_pnl_by_strategy[sid])
                    and close(fees, sum(t["fees"] for t in trades) + sum(p.entry_fee_remaining for p in positions.values()))
                    and close(expected_equity, ledger.account_equity(sid))
                    and metric_close(expected_equity, metrics[sid]["ending_equity"])):
                raise ValueError("accounting cash/fees/equity reconciliation failed")
            accounting_audit[sid] = {"status": "PASS", "gross_pnl": gross, "fees": fees,
                "cash_pnl": ledger.cash_pnl_by_strategy[sid], "equity_from_fill_cash_flows": expected_equity,
                "inventory": dict(inventory), "open_positions": len(positions)}
            if strict:
                accounting_audit[sid].update(cost_scope="EXECUTION_FEES_ONLY", economics_complete=False,
                                             valuation_available=expected_equity is not None)
        if not close(ledger.cash_pnl, sum(ledger.cash_pnl_by_strategy.values())):
            raise ValueError("combined accounting cash reconciliation failed")
        combined_equity = (None if any(a["equity_from_fill_cash_flows"] is None for a in accounting_audit.values()) else
                           ledger.initial_equity + sum(a["equity_from_fill_cash_flows"] - ledger.initial_equity for a in accounting_audit.values()))
        if not (close(combined_equity, ledger.account_equity()) and metric_close(combined_equity, metrics["combined"]["ending_equity"])):
            raise ValueError("combined accounting equity reconciliation failed")
        identity["checkpoint_id"] = checkpoint.checkpoint_id if checkpoint else None
        identity["stop_after"] = limit
        quality_audit = {"event_counts": dict(state.quality_counts), "final_instruments": {
            i.identity: {"instrument": i.to_record(), "book": current.book.to_record(),
                "values": {key: {"quality": value.quality.value, "reasons": value.reasons,
                    "last_available_time": value.last_available_time, "age_microseconds": value.age_microseconds,
                    "stale": value.stale, "unavailable": value.payload is None}
                    for key, value in current.values.items()}} for i, current in state.view(time).instruments.items()}}
        if strict:
            quality_audit["liquidity"] = liquidity.to_record()
            quality_audit["economics"] = {"complete": False, "missing": ["FUNDING_BORROW_SETTLEMENT_FX"],
                                        "mark_policy": "fresh trusted book midpoint; absent/stale is unavailable"}
            for scope, values in metrics.items():
                # Fee-only diagnostic cash flows are not full instrument net performance.
                for key in ("net_pnl", "return", "profit_factor", "sharpe", "expectancy",
                            "average_win", "average_loss", "best_trade", "worst_trade",
                            "maximum_drawdown", "longest_underwater_period_seconds", "win_rate", "longest_losing_streak"):
                    values[key] = None
                if any(r["equity"] is None for r in ledger.equity if r["strategy_id"] == scope):
                    values["exposure"] = None
        result = EventRunResult(decisions, ledger.fills, ledger.trades, ledger.equity, metrics, arrivals, audits,
            quality_audit, final_checkpoint, identity, accounting_audit)
        if strict:
            for name in ("fills", "trades", "equity", "accounting_audit"):
                setattr(result, name, exact_record(getattr(result, name)))
        if artifact_store is not None:
            from .artifacts import write_event_run
            result.run_path = write_event_run(artifact_store, result, verified=all(getattr(s, "verified", False) for s in sources))
        return result
