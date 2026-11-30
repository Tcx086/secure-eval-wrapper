"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY. No alpha claims.

Run with: python -m backtest.replay.example --output <temporary-artifact-directory>
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from backtest.discovery.data import l2_persistence as p
from backtest.discovery.data.models import (
    ObservationEnvelope, TradePayload, ReferencePricePayload, OpenInterestPayload,
    FundingPayload, LiquidationPayload, TimingProvenance,
)
from backtest.engine.artifacts import ArtifactStore
from backtest.engine.contracts import Intent
from .contracts import EventDecision, ExactL2Fact, Instrument, SimulationEvent, TimerSpec, millis
from .event_runner import EventBacktestEngine, ReplayConfig
from .sources import EventReplaySource

BASE_MS = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def at(ms):
    return millis(BASE_MS + ms)


def instrument(venue, symbol="BTCUSDT"):
    return Instrument(venue, symbol, symbol if venue == "BINANCE" else symbol.replace("USDT", "-USDT-SWAP"))


def observation(ms, venue="BINANCE", symbol="BTCUSDT", *, price=100.0, payload=None,
                kind="TRADE", channel=None, ordinal=None):
    payload = payload or TradePayload(price, 1.0)
    i = instrument(venue, symbol)
    return SimulationEvent(ObservationEnvelope(
        schema_version=1, observation_kind=kind, venue=venue, market_type="PERPETUAL",
        symbol=symbol, instrument_id=i.instrument_id, source_channel=channel or kind.lower(),
        source_event_key=f"synthetic-{ms}-{ordinal}", exchange_event_time=at(ms),
        received_time=at(ms), available_time=at(ms), timing_provenance="SYNTHETIC_TEST",
        latency_sensitive_eligible=False, availability_rule="synthetic explicit availability",
        payload=payload, source_ordinal=ordinal,
    ))


def exact(ms, ordinal, *, venue="okx", symbol="BTCUSDT", event="snapshot",
          seq=10, previous=9, bid="100.00", ask="101.00", cycle="c1"):
    """Small exact native fixture, validated by the production factual contract."""
    row = {name: None for name in p.FRAME_SCHEMA.names}
    row.update(schema_version=p.FRAME_SCHEMA_VERSION, source_frame_id="", fact_content_hash="",
        venue=venue, market_type="perpetual", symbol=symbol,
        venue_symbol=instrument(venue.upper(), symbol).instrument_id,
        source="rest" if venue == "binance" and event == "snapshot" else "websocket",
        event_type=event, cycle_id=cycle, stream_ordinal=str(ordinal), local_frame_ordinal=str(ordinal),
        exchange_event_time_native=str(BASE_MS + ms), exchange_event_time_unit="ms",
        received_time=BASE_MS + ms, available_time=BASE_MS + ms,
        bid_prices=[bid], bid_sizes=["1.0"], ask_prices=[ask], ask_sizes=["1.0"])
    if venue == "okx":
        row.update(seq_id=str(seq), prev_seq_id="-1" if event == "snapshot" else str(previous), deprecated_checksum="0")
    elif venue == "binance":
        if event == "snapshot":
            row["last_update_id"] = str(seq)
        else:
            row.update(first_update_id=str(seq), final_update_id=str(seq + 2), previous_final_update_id=str(previous))
    content = ["venue", "market_type", "symbol", "venue_symbol", "source", "event_type", "exchange_event_time_native",
        "exchange_event_time_unit", "first_update_id", "final_update_id", "previous_final_update_id", "last_update_id",
        "seq_id", "prev_seq_id", "deprecated_checksum", "update_id", "cross_sequence", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes"]
    row["fact_content_hash"] = p._hash_fields("microstructure.exact-l2-fact.v1", [(k, row[k]) for k in content])
    occurrence = ["venue", "market_type", "venue_symbol", "source", "event_type", "cycle_id", "stream_ordinal",
        "local_frame_ordinal", "received_time", "available_time", "fact_content_hash"]
    row["source_frame_id"] = p._hash_fields("microstructure.exact-l2-captured-occurrence.v1", [(k, row[k]) for k in occurrence])
    return SimulationEvent(ExactL2Fact(row, TimingProvenance.SYNTHETIC_TEST))


def control(ms, ordinal, event="DISCONNECT", *, venue="binance", cycle="c1"):
    row = dict(schema_version=p.CONTROL_SCHEMA_VERSION, control_event_id="", venue=venue,
        market_type="perpetual", symbol="BTCUSDT", venue_symbol=instrument(venue.upper()).instrument_id,
        cycle_id=cycle, stream_ordinal=str(ordinal), event_type=event, observed_time=BASE_MS + ms,
        reason_code=None, related_source_frame_id=None, applied_through_source_frame_id=None)
    fields = ["venue", "market_type", "symbol", "venue_symbol", "cycle_id", "stream_ordinal", "event_type",
              "observed_time", "reason_code", "related_source_frame_id", "applied_through_source_frame_id"]
    row["control_event_id"] = p._hash_fields("microstructure.l2-control-event.v1", [(k, row[k]) for k in fields])
    return SimulationEvent(ExactL2Fact(row, TimingProvenance.SYNTHETIC_TEST))


def campaign_events():
    rows = []
    for ms, prices in [(0, (100, 99, 200, 201)), (50, (105, 104, 202, 203)), (150, (110, 109, 205, 207))]:
        for (venue, symbol), price in zip((("BINANCE", "BTCUSDT"), ("OKX", "BTCUSDT"),
                                         ("BINANCE", "ETHUSDT"), ("OKX", "ETHUSDT")), prices):
            rows.append(observation(ms, venue, symbol, price=price, ordinal=ms + 1))
    rows += [
        exact(0, 1), exact(50, 2, event="delta", seq=11, previous=10, bid="100.50"),
        exact(100, 3, event="delta", seq=12, previous=8), exact(150, 4, seq=20),
        exact(0, 1, venue="binance", event="delta"), exact(0, 2, venue="binance"),
        observation(0, kind="REFERENCE_PRICE", payload=ReferencePricePayload("MARK", 100)),
        observation(200, kind="REFERENCE_PRICE", payload=ReferencePricePayload("MARK", 109)),
        observation(0, kind="OPEN_INTEREST", payload=OpenInterestPayload(1000, "CONTRACTS")),
        observation(0, kind="FUNDING", payload=FundingPayload(0.0001)),
        observation(100, kind="LIQUIDATION", payload=LiquidationPayload("SELL", 103, 2, "CONTRACTS")),
    ]
    return sorted(rows, key=lambda e: e.available_time)


class CrossVenueExample:
    """Consumes two venue prices, exercises four independent instrument accounts."""
    def describe(self):
        return {"strategy_id": "event-example", "strategy_version": "1", "parameters": {"labels": ["SYNTHETIC_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY"]}}

    def reset(self, context):
        self.started = False
        self.samples = []

    def on_cohort(self, cohort, market, portfolio):
        self.samples.append({"time": cohort.simulation_time, "cohort": cohort.cohort_id,
            "market": market.to_record(), "portfolio": {i.identity: p.quantity for i, p in portfolio.items()}})
        left = market.instruments.get(instrument("BINANCE"))
        right = market.instruments.get(instrument("OKX"))
        if not left or not right:
            return ()
        left_trade, right_trade = left.values.get("TRADE"), right.values.get("TRADE")
        if not left_trade or not right_trade or left_trade.payload is None or right_trade.payload is None:
            return ()
        enter = not self.started and left_trade.payload.price > right_trade.payload.price
        exit_now = any(t.owner == "event-example" and t.payload.get("exit") for t in cohort.timers)
        if not enter and not exit_now:
            return ()
        self.started = True
        return tuple(EventDecision("event-example", "1", cohort.simulation_time, i,
            Intent.ENTER_LONG if enter else Intent.EXIT, cohort.simulation_time, cohort.cohort_id,
            "synthetic cross-venue comparison" if enter else "synthetic timer exit",
            tuple(sorted(left_trade.event_ids | right_trade.event_ids))) for i in sorted(market.instruments))


def example(output=None):
    config = ReplayConfig(at(0), at(300), stale_after_microseconds=100000, fee_bps=2, slippage_bps=1)
    timers = (TimerSpec("exit", at(100), "event-example", {"exit": True}), TimerSpec("staleness", at(300), "observer"))
    return EventBacktestEngine(config).run(sources=[EventReplaySource.synthetic(campaign_events())],
        strategies=[CrossVenueExample()], timers=timers,
        artifact_store=ArtifactStore(Path(output)) if output else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    result = example(args.output)
    print(f"SYNTHETIC_ONLY EXAMPLE_ONLY NON_EVIDENTIARY: {result.run_path}")
