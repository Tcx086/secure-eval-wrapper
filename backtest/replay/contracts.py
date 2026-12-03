"""Availability-time contracts. Factual payloads remain owned by Discovery."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any, Iterable, Mapping, Protocol

from backtest.discovery.data import l2_persistence as l2
from backtest.discovery.data.identity import instrument_identity, validate_normalized_symbol
from backtest.discovery.data.models import (
    MarketType, ObservationEnvelope, TimingProvenance, Venue, utc_microsecond_text,
)
from backtest.discovery.data.quality import QualityStatus
from backtest.discovery.validation import require_mapping, require_text, thaw_json, utc_datetime
from backtest.engine.contracts import Intent, PortfolioView, stable_id
from backtest.execution.liquidity import STRICT_L2_PROFILE, decimal_value

REPLAY_VERSION = "EVENT_REPLAY_V1"
COHORT_POLICY = "FACTS_ARRIVALS_TIMERS_STRATEGY_ZERO_DELAY_V1"
EXECUTION_PROFILE = "SYNTHETIC_DELAYED_LAST_TRADE_V1"
CHECKPOINT_POLICY = "BOUNDED_REPLAY_FROM_START_V1"


def timestamp(value: Any) -> str:
    return utc_microsecond_text(value, field="replay time")


def millis(value: int) -> str:
    if type(value) is not int:
        raise ValueError("exact L2 time must be integer milliseconds")
    return timestamp(datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=value))


@dataclass(frozen=True, order=True)
class Instrument:
    venue: str
    symbol: str
    instrument_id: str
    market_type: str = "PERPETUAL"

    def __post_init__(self):
        object.__setattr__(self, "venue", Venue(self.venue).value)
        object.__setattr__(self, "market_type", MarketType(self.market_type).value)
        validate_normalized_symbol(self.symbol)
        require_text(self.instrument_id, field="instrument_id")

    def to_record(self):
        return dict(venue=self.venue, symbol=self.symbol, instrument_id=self.instrument_id,
                    market_type=self.market_type)

    @property
    def identity(self):
        return instrument_identity(**self.to_record())


@dataclass(frozen=True)
class ExactL2Fact:
    """Exact native strings, IDs and control facts; no float-book reconstruction."""
    record: Mapping[str, Any]
    timing_provenance: TimingProvenance

    def __post_init__(self):
        frozen = require_mapping(self.record, field="exact L2 record")
        row = thaw_json(frozen)
        l2._validate_records([row], [])
        if row["venue"] not in {"binance", "okx", "bybit"}:
            raise ValueError("unsupported exact L2 venue")
        millis(row.get("available_time", row.get("observed_time")))
        provenance = TimingProvenance(self.timing_provenance)
        if provenance not in {TimingProvenance.SYNTHETIC_TEST, TimingProvenance.OBSERVED_LIVE}:
            raise ValueError("exact captured L2 requires explicit captured or synthetic provenance")
        object.__setattr__(self, "record", frozen)
        object.__setattr__(self, "timing_provenance", provenance)


@dataclass(frozen=True)
class SimulationEvent:
    fact: ObservationEnvelope | ExactL2Fact
    quality: QualityStatus = QualityStatus.HEALTHY
    quality_reasons: tuple[str, ...] = ()

    def __post_init__(self):
        if not isinstance(self.fact, (ObservationEnvelope, ExactL2Fact)):
            raise TypeError("SimulationEvent requires a typed factual payload")
        object.__setattr__(self, "quality", QualityStatus(self.quality))
        object.__setattr__(self, "quality_reasons", tuple(sorted(set(self.quality_reasons))))
        for reason in self.quality_reasons:
            require_text(reason, field="quality reason")

    @property
    def instrument(self):
        if isinstance(self.fact, ObservationEnvelope):
            return Instrument(self.fact.venue.value, self.fact.symbol, self.fact.instrument_id,
                              self.fact.market_type.value)
        r = self.fact.record
        return Instrument(r["venue"].upper(), r["symbol"], r["venue_symbol"], r["market_type"].upper())

    @property
    def available_time(self):
        if isinstance(self.fact, ObservationEnvelope):
            return self.fact.available_time
        r = self.fact.record
        return millis(r.get("available_time", r.get("observed_time")))

    @property
    def received_time(self):
        if isinstance(self.fact, ObservationEnvelope):
            return self.fact.received_time
        value = self.fact.record.get("received_time")
        return None if value is None else millis(value)

    @property
    def exchange_event_time(self):
        if isinstance(self.fact, ObservationEnvelope):
            return self.fact.exchange_event_time
        # Preserve native units instead of inventing a normalized exchange clock.
        r = self.fact.record
        return (r.get("exchange_event_time_native"), r.get("exchange_event_time_unit"))

    @property
    def latency_eligible(self):
        if isinstance(self.fact, ObservationEnvelope):
            return self.fact.latency_sensitive_eligible
        return self.received_time is not None and self.fact.timing_provenance is TimingProvenance.OBSERVED_LIVE

    @property
    def kind(self):
        if isinstance(self.fact, ObservationEnvelope):
            return self.fact.observation_kind.value
        return {"snapshot": "ORDER_BOOK_SNAPSHOT", "delta": "ORDER_BOOK_DELTA"}.get(
            self.fact.record["event_type"], "BOOK_CONTROL")

    @property
    def factual_id(self):
        if isinstance(self.fact, ObservationEnvelope):
            return self.fact.observation_id
        return self.fact.record.get("source_frame_id", self.fact.record.get("control_event_id"))

    @property
    def source_identity(self):
        if isinstance(self.fact, ObservationEnvelope):
            return self.fact.source_identity
        return self.factual_id

    @property
    def lane(self):
        channel = self.fact.source_channel if isinstance(self.fact, ObservationEnvelope) else "exact-l2"
        return self.instrument.identity + ":" + channel

    @property
    def order_scope(self):
        return self.lane if isinstance(self.fact, ObservationEnvelope) else self.lane + ":" + self.fact.record["cycle_id"]

    @property
    def ordinal(self):
        return self.fact.source_ordinal if isinstance(self.fact, ObservationEnvelope) else int(self.fact.record["stream_ordinal"])

    @property
    def sequence(self):
        return self.fact.source_sequence if isinstance(self.fact, ObservationEnvelope) else None

    @property
    def event_id(self):
        return stable_id("event", {"fact": self.factual_id, "quality": self.quality.value,
                                  "reasons": self.quality_reasons,
                                  "timing": self.fact.timing_provenance.value})

    def __hash__(self):
        return hash(self.event_id)


@dataclass(frozen=True)
class TimerSpec:
    timer_id: str
    scheduled_time: str
    owner: str
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        require_text(self.timer_id, field="timer_id")
        require_text(self.owner, field="owner")
        object.__setattr__(self, "scheduled_time", timestamp(self.scheduled_time))
        object.__setattr__(self, "payload", require_mapping(self.payload, field="timer payload", allow_empty=True))

    def to_record(self):
        return dict(timer_id=self.timer_id, scheduled_time=self.scheduled_time, owner=self.owner,
                    payload=thaw_json(self.payload), kind="TIMER")


@dataclass(frozen=True)
class CausalCohort:
    simulation_time: str
    events: frozenset[SimulationEvent] = frozenset()
    timers: tuple[TimerSpec, ...] = ()
    arrival_ids: frozenset[str] = frozenset()

    def __post_init__(self):
        object.__setattr__(self, "simulation_time", timestamp(self.simulation_time))
        object.__setattr__(self, "events", frozenset(self.events))
        object.__setattr__(self, "timers", tuple(sorted(self.timers, key=lambda t: t.timer_id)))
        object.__setattr__(self, "arrival_ids", frozenset(self.arrival_ids))
        if any(e.available_time != self.simulation_time for e in self.events):
            raise ValueError("cohort contains an event outside its visibility time")
        if any(t.scheduled_time != self.simulation_time for t in self.timers):
            raise ValueError("timer cannot fire before or after scheduled time")

    @property
    def cohort_id(self):
        return stable_id("cohort", {"policy": COHORT_POLICY, "time": self.simulation_time,
            "events": sorted(e.event_id for e in self.events),
            "timers": [t.to_record() for t in self.timers], "arrivals": sorted(self.arrival_ids)})


@dataclass(frozen=True)
class EventDecision:
    strategy_id: str
    strategy_version: str
    decision_time: str
    instrument: Instrument
    intent: Intent
    input_maximum_time: str
    cohort_id: str
    reason: str
    source_event_ids: tuple[str, ...] = ()
    quantity_fraction: float = 1.0
    notional_scale: float = 1.0
    execution_profile: str = EXECUTION_PROFILE
    quantity: str | None = None
    limit_price: str | None = None

    def __post_init__(self):
        for name in ("strategy_id", "strategy_version", "cohort_id", "reason"):
            require_text(getattr(self, name), field=name)
        if not isinstance(self.instrument, Instrument):
            raise TypeError("decision instrument must be typed")
        object.__setattr__(self, "intent", Intent(self.intent))
        object.__setattr__(self, "decision_time", timestamp(self.decision_time))
        object.__setattr__(self, "input_maximum_time", timestamp(self.input_maximum_time))
        object.__setattr__(self, "source_event_ids", tuple(sorted(set(self.source_event_ids))))
        if self.input_maximum_time > self.decision_time:
            raise ValueError("decision uses future inputs")
        if not isfinite(self.quantity_fraction) or not 0 < self.quantity_fraction <= 1:
            raise ValueError("quantity_fraction must be in (0, 1]")
        if not isfinite(self.notional_scale) or self.notional_scale <= 0:
            raise ValueError("notional_scale must be finite and positive")
        if self.execution_profile not in {EXECUTION_PROFILE, STRICT_L2_PROFILE}:
            raise ValueError("unsupported event execution profile")
        if self.execution_profile == STRICT_L2_PROFILE:
            decimal_value(self.quantity)
            if self.limit_price is not None:
                decimal_value(self.limit_price)
            if self.quantity_fraction != 1 or self.notional_scale != 1:
                raise ValueError("strict orders use explicit native quantity, not legacy scaling")
        elif self.quantity is not None or self.limit_price is not None:
            raise ValueError("explicit quantity/limit requires the strict execution profile")

    def to_record(self):
        record = {"strategy_id": self.strategy_id, "strategy_version": self.strategy_version,
                "decision_time": self.decision_time, "instrument": self.instrument.to_record(),
                "intent": self.intent.value, "input_maximum_time": self.input_maximum_time,
                "cohort_id": self.cohort_id, "reason": self.reason,
                "source_event_ids": list(self.source_event_ids), "quantity_fraction": self.quantity_fraction,
                "notional_scale": self.notional_scale, "execution_profile": self.execution_profile}
        if self.execution_profile == STRICT_L2_PROFILE:
            record.update(quantity=self.quantity, limit_price=self.limit_price, time_in_force="IOC")
        return record

    @property
    def decision_id(self):
        return stable_id("event-decision", self.to_record())


@dataclass(frozen=True)
class ScheduledAction:
    decision: EventDecision
    arrival_time: str

    def __post_init__(self):
        object.__setattr__(self, "arrival_time", timestamp(self.arrival_time))
        if self.arrival_time < self.decision.decision_time:
            raise ValueError("action cannot arrive before decision")

    @property
    def action_id(self):
        return stable_id("action", {"decision": self.decision.decision_id, "arrival": self.arrival_time})

    def to_record(self):
        return {"kind": "ACTION_ARRIVAL", "action_id": self.action_id, "arrival_time": self.arrival_time,
                "decision_id": self.decision.decision_id, "decision": self.decision.to_record()}


class EventStrategy(Protocol):
    def describe(self) -> Mapping[str, Any]: ...
    def reset(self, run_context: Mapping[str, Any]) -> None: ...
    def on_cohort(self, cohort: CausalCohort, market: Any,
                  portfolio: Mapping[Instrument, PortfolioView]) -> Iterable[EventDecision]: ...
