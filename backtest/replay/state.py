"""Causal factual state; detached views contain no readers or mutable book handles."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType
from typing import Any, Mapping

from backtest.discovery.data.l2_reconstruction import ReplayBook
from backtest.discovery.data.models import ObservationEnvelope, ReferencePricePayload
from backtest.discovery.data.quality import QualityStatus
from backtest.discovery.validation import thaw_json, utc_datetime
from .contracts import CausalCohort, ExactL2Fact, Instrument, SimulationEvent


@dataclass(frozen=True)
class ValueView:
    payload: Any | None
    last_available_time: str
    age_microseconds: int
    stale: bool
    quality: QualityStatus
    reasons: tuple[str, ...]
    event_ids: frozenset[str]

    def to_record(self):
        return {"payload": self.payload.to_record() if self.payload is not None else None,
                "last_available_time": self.last_available_time, "age_microseconds": self.age_microseconds,
                "stale": self.stale, "quality": self.quality.value, "reasons": self.reasons,
                "event_ids": sorted(self.event_ids)}


@dataclass(frozen=True)
class BookView:
    trust: str = "AWAITING_SNAPSHOT"
    best_bid: str | None = None
    best_ask: str | None = None
    content_hash: str | None = None
    last_available_time: str | None = None
    age_microseconds: int | None = None
    stale: bool = False
    quality: QualityStatus = QualityStatus.DEGRADED
    reasons: tuple[str, ...] = ("SNAPSHOT_REQUIRED",)

    def to_record(self):
        return dict(vars(self))


@dataclass(frozen=True)
class InstrumentView:
    values: Mapping[str, ValueView]
    book: BookView

    def __post_init__(self):
        object.__setattr__(self, "values", MappingProxyType(dict(sorted(self.values.items()))))

    def to_record(self):
        return {"values": {k: v.to_record() for k, v in self.values.items()}, "book": self.book.to_record()}


@dataclass(frozen=True)
class MarketStateView:
    simulation_time: str
    instruments: Mapping[Instrument, InstrumentView]

    def __post_init__(self):
        object.__setattr__(self, "instruments", MappingProxyType(dict(sorted(self.instruments.items()))))

    def to_record(self):
        return {"simulation_time": self.simulation_time, "instruments": {
            k.identity: {"instrument": k.to_record(), **v.to_record()} for k, v in self.instruments.items()}}


class MarketState:
    def __init__(self, *, stale_after_us: int, max_instruments: int, max_book_levels: int, liquidity=None):
        self.stale_after_us = stale_after_us
        self.max_instruments = max_instruments
        self.max_book_levels = max_book_levels
        self.values = defaultdict(dict)
        self.books = {}
        self.book_status = {}
        self.watermarks = {}
        self.quality_counts = defaultdict(int)
        self.liquidity = liquidity

    @staticmethod
    def _local_order(events):
        if len(events) == 1:
            return events
        if all(e.ordinal is not None for e in events):
            return sorted(events, key=lambda e: e.ordinal)
        if all(e.sequence is not None for e in events):
            return sorted(events, key=lambda e: e.sequence)
        if any(isinstance(e.fact, ExactL2Fact) for e in events):
            raise ValueError("exact L2 requires factual local order")
        # No invented order: every simultaneous unsequenced value remains a candidate.
        return sorted(events, key=lambda e: e.event_id)

    def apply(self, cohort: CausalCohort):
        lanes = defaultdict(list)
        for event in cohort.events:
            lanes[event.order_scope].append(event)
        updates = defaultdict(list)
        exact_cycles = defaultdict(set)
        for event in cohort.events:
            if isinstance(event.fact, ExactL2Fact):
                exact_cycles[event.instrument].add(event.fact.record["cycle_id"])
        if any(len(cycles) > 1 for cycles in exact_cycles.values()):
            raise ValueError("same-time exact L2 cycles have no factual cross-cycle order")
        for scope, events in sorted(lanes.items()):
            ordered = self._local_order(events)
            for event in ordered:
                instrument = event.instrument
                self.values[instrument]  # Register even book-only instruments.
                if len(self.values) > self.max_instruments:
                    raise ValueError("instrument bound exceeded")
                previous = self.watermarks.get(scope, (None, None))
                for current, old in zip((event.ordinal, event.sequence), previous):
                    if current is not None and old is not None and current <= old:
                        raise ValueError("source-local ordinal/sequence regression or duplicate")
                self.watermarks[scope] = tuple(current if current is not None else old
                    for current, old in zip((event.ordinal, event.sequence), previous))
                self.quality_counts[event.quality.value] += 1
                if isinstance(event.fact, ExactL2Fact):
                    book = self.books.setdefault(instrument, ReplayBook(instrument.venue.lower()))
                    row = thaw_json(event.fact.record)
                    # Bound before step as well as after: bootstrap may contain many levels.
                    if sum(len(row.get(k, [])) for k in ("bid_prices", "ask_prices")) > self.max_book_levels:
                        raise ValueError("book frame level bound exceeded")
                    result = book.step(row)
                    if event.quality is QualityStatus.INVALID:
                        book.invalidate("INVALID_FACT_QUALITY")
                    if (sum(len(side) for side in book.sides.values()) + sum(
                        len(r["bid_prices"]) + len(r["ask_prices"]) for r in book.buffer)) > self.max_book_levels:
                        raise ValueError("reconstructed book level bound exceeded")
                    reasons = event.quality_reasons + ((result["reason"],) if result["reason"] else ())
                    if event.quality is QualityStatus.INVALID:
                        reasons += ("INVALID_FACT_QUALITY",)
                    quality = event.quality
                    prior = self.book_status.get(instrument)
                    if prior and row["event_type"] != "snapshot":
                        quality = max((quality, prior[1]), key=lambda q: [QualityStatus.HEALTHY, QualityStatus.DEGRADED, QualityStatus.INVALID].index(q))
                        reasons = tuple(sorted(set(reasons + prior[2])))
                    # A connection/control notification cannot freshen unchanged quotes.
                    changed = event.kind != "BOOK_CONTROL" or result["trustBefore"] != book.trust
                    if changed or prior is None:
                        self.book_status[instrument] = (event.available_time, quality, reasons)
                    if result["reason"]:
                        self.quality_counts[result["reason"]] += 1
                    if self.liquidity is not None:
                        self.liquidity.observe(event, book, healthy=quality is QualityStatus.HEALTHY)
                else:
                    key = event.kind
                    if isinstance(event.fact.payload, ReferencePricePayload):
                        key += ":" + event.fact.payload.reference_type.value
                    updates[instrument, key].append(event)
                    if key.startswith("ORDER_BOOK_"):
                        if instrument in self.books or instrument in exact_cycles:
                            raise ValueError("cannot mix normalized and exact book authorities for one instrument")
                        # Normalized float books lack native bootstrap/sequence authority.
                        self.book_status[instrument] = (event.available_time, QualityStatus.DEGRADED,
                                                       ("NORMALIZED_BOOK_NOT_EXACT",))
                        if instrument in self.books:
                            self.books[instrument].invalidate("NORMALIZED_BOOK_NOT_EXACT")
        for (instrument, key), events in updates.items():
            latest_by_lane = defaultdict(list)
            for event in events:
                latest_by_lane[event.lane].append(event)
            candidates = []
            for lane_events in latest_by_lane.values():
                if all(e.ordinal is not None for e in lane_events):
                    candidates.append(max(lane_events, key=lambda e: e.ordinal))
                elif all(e.sequence is not None for e in lane_events):
                    candidates.append(max(lane_events, key=lambda e: e.sequence))
                else:
                    candidates.extend(lane_events)
            self.values[instrument][key] = tuple(sorted(candidates, key=lambda e: e.event_id))

    def view(self, at: str) -> MarketStateView:
        def age(last):
            return (utc_datetime(at, field="clock") - utc_datetime(last, field="last fact")) // timedelta(microseconds=1)

        instruments = {}
        for instrument, fields in self.values.items():
            values = {}
            for key, candidates in fields.items():
                first = candidates[0]
                reasons = tuple(sorted({r for e in candidates for r in e.quality_reasons}))
                quality = max((e.quality for e in candidates), key=lambda q: [QualityStatus.HEALTHY, QualityStatus.DEGRADED, QualityStatus.INVALID].index(q))
                payloads = [e.fact.payload for e in candidates]
                ambiguous = any(p != payloads[0] for p in payloads[1:])
                if ambiguous:
                    quality = QualityStatus.DEGRADED if quality is QualityStatus.HEALTHY else quality
                    reasons += ("AMBIGUOUS_SIMULTANEOUS_VALUES",)
                elapsed = age(first.available_time)
                values[key] = ValueView(None if ambiguous or quality is QualityStatus.INVALID else payloads[0],
                    first.available_time, elapsed, elapsed > self.stale_after_us, quality, reasons,
                    frozenset(e.event_id for e in candidates))
            book_view = BookView()
            if instrument in self.book_status:
                last, quality, reasons = self.book_status[instrument]
                book = self.books.get(instrument)
                trust = book.trust if book else "UNTRUSTED"
                visible = book.view(at) if book and quality is not QualityStatus.INVALID else None
                elapsed = age(last)
                book_view = BookView(trust, visible["best_bid"] if visible else None,
                    visible["best_ask"] if visible else None, book.content_hash() if visible else None,
                    last, elapsed, elapsed > self.stale_after_us,
                    quality if trust == "LIVE" or quality is QualityStatus.INVALID else QualityStatus.DEGRADED, reasons)
            instruments[instrument] = InstrumentView(values, book_view)
        return MarketStateView(at, instruments)

    def checkpoint_reference(self, at):
        return {"view": self.view(at).to_record(), "watermarks": self.watermarks,
            "books": {i.identity: {"trust": b.trust, "hash": b.content_hash(),
                "latest": b.latest, "buffer": b.buffer, "bootstrap_cycle": b.bootstrap_cycle,
                "overflow": b.overflow} for i, b in self.books.items()}}
