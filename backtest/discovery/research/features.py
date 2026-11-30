from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Sequence

from backtest.discovery.data.models import ObservationEnvelope, ObservationKind, Side, TradePayload
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, require_text, utc_datetime, utc_text, validate_semantic_id

from .assumptions import ResearchClock
from .clocks import assert_feature_causality, clock_time


@dataclass(frozen=True)
class FeaturePoint:
    feature_id: str
    symbol: str
    venue: str
    instrument_id: str
    evaluation_time: str
    available_time: str
    value: float | tuple[float, ...]
    source_observation_ids: tuple[str, ...]
    source_time_start: str
    source_time_end: str
    quality_state: str = "HEALTHY"
    quality_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        validate_semantic_id(self.feature_id, prefix="feature", field="feature_id")
        values = self.value if isinstance(self.value, tuple) else (self.value,)
        if not values or any(type(value) not in (int, float) or not math.isfinite(float(value)) for value in values):
            raise DiscoveryValidationError("FeaturePoint value must be finite numeric scalar/vector")
        evaluation = utc_datetime(self.evaluation_time, field="evaluation_time")
        available = utc_datetime(self.available_time, field="available_time")
        if available > evaluation:
            raise DiscoveryValidationError("feature is not available at evaluation_time")
        if not self.source_observation_ids:
            raise DiscoveryValidationError("FeaturePoint requires contributing observations")
        object.__setattr__(self, "evaluation_time", utc_text(evaluation, field="evaluation_time"))
        object.__setattr__(self, "available_time", utc_text(available, field="available_time"))
        object.__setattr__(self, "source_time_start", utc_text(self.source_time_start, field="source_time_start"))
        object.__setattr__(self, "source_time_end", utc_text(self.source_time_end, field="source_time_end"))

    def to_record(self) -> dict[str, Any]:
        return {"feature_id": self.feature_id, "symbol": self.symbol, "venue": self.venue,
                "instrument_id": self.instrument_id, "evaluation_time": self.evaluation_time,
                "available_time": self.available_time, "value": self.value,
                "source_observation_ids": list(self.source_observation_ids),
                "source_time_start": self.source_time_start, "source_time_end": self.source_time_end,
                "quality_state": self.quality_state, "quality_reasons": list(self.quality_reasons)}


@dataclass(frozen=True)
class FeatureImplementation:
    name: str
    version: str
    code_reference: str
    implementation_id: str = ""

    def __post_init__(self) -> None:
        for name in ("name", "version", "code_reference"):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        expected = semantic_id("feature-implementation", {"name": self.name, "version": self.version, "code_reference": self.code_reference})
        if self.implementation_id and validate_semantic_id(self.implementation_id, prefix="feature-implementation", field="implementation_id") != expected:
            raise DiscoveryValidationError("feature implementation identity mismatch")
        object.__setattr__(self, "implementation_id", expected)

    def to_record(self) -> dict[str, str]:
        return {"name": self.name, "version": self.version, "code_reference": self.code_reference,
                "implementation_id": self.implementation_id}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "FeatureImplementation":
        if not record.get("implementation_id"):
            raise DiscoveryValidationError("loaded FeatureImplementation is missing implementation_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed FeatureImplementation") from exc


class FeatureRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, tuple[FeatureImplementation, Callable[..., FeaturePoint]]] = {}

    def register(self, implementation: FeatureImplementation, evaluator: Callable[..., FeaturePoint]) -> None:
        if implementation.implementation_id in self._entries:
            raise DiscoveryValidationError("feature implementation is already registered")
        self._entries[implementation.implementation_id] = (implementation, evaluator)

    def resolve(self, implementation_id: str) -> tuple[FeatureImplementation, Callable[..., FeaturePoint]]:
        normalized = validate_semantic_id(implementation_id, prefix="feature-implementation", field="implementation_id")
        try:
            return self._entries[normalized]
        except KeyError as exc:
            raise DiscoveryValidationError("unknown feature implementation") from exc


def _eligible_trades(
    observations: Sequence[ObservationEnvelope], *, evaluation: datetime,
    lookback_seconds: float, clock: ResearchClock, symbol: str | None,
    venue: str | None, instrument_id: str | None,
) -> list[ObservationEnvelope]:
    if not math.isfinite(lookback_seconds) or lookback_seconds <= 0:
        raise DiscoveryValidationError("lookback_seconds must be positive and finite")
    start = evaluation - timedelta(seconds=lookback_seconds)
    selected = []
    for value in observations:
        if value.observation_kind is not ObservationKind.TRADE:
            continue
        if symbol is not None and value.symbol != symbol:
            continue
        if venue is not None and value.venue.value != venue:
            continue
        if instrument_id is not None and value.instrument_id != instrument_id:
            continue
        descriptive_time = clock_time(value, clock)
        if start < descriptive_time <= evaluation and utc_datetime(value.available_time, field="available_time") <= evaluation:
            selected.append(value)
    selected.sort(key=lambda value: (clock_time(value, clock), value.observation_id))
    assert_feature_causality(selected, evaluation)
    if not selected:
        raise DiscoveryValidationError("feature lookback contains no causally available trades")
    return selected


def evaluate_trade_feature(
    observations: Sequence[ObservationEnvelope], *, feature_id: str, primitive: str,
    evaluation_time: str | datetime, lookback_seconds: float,
    research_clock: ResearchClock | str = ResearchClock.AVAILABLE_TIME,
    symbol: str | None = None, venue: str | None = None, instrument_id: str | None = None,
    quality_state: str = "HEALTHY", quality_reasons: Sequence[str] = (),
) -> FeaturePoint:
    evaluation = utc_datetime(evaluation_time, field="evaluation_time")
    clock = ResearchClock(research_clock)
    trades = _eligible_trades(observations, evaluation=evaluation, lookback_seconds=lookback_seconds,
                              clock=clock, symbol=symbol, venue=venue, instrument_id=instrument_id)
    payloads = [value.payload for value in trades]
    if any(not isinstance(value, TradePayload) for value in payloads):
        raise DiscoveryValidationError("trade feature encountered non-trade payload")
    signed = []
    for payload in payloads:
        if payload.aggressor_side is Side.BUY:
            signed.append(payload.size)
        elif payload.aggressor_side is Side.SELL:
            signed.append(-payload.size)
        else:
            raise DiscoveryValidationError("signed trade primitive requires factual aggressor side")
    if primitive == "SIGNED_TRADE_FLOW":
        result = sum(signed)
    elif primitive == "TRADE_COUNT":
        result = float(len(trades))
    elif primitive == "TRADE_INTENSITY":
        result = len(trades) / lookback_seconds
    elif primitive == "SIGNED_VOLUME_IMBALANCE":
        total = sum(abs(value) for value in signed)
        if total <= 0:
            raise DiscoveryValidationError("signed volume imbalance denominator is zero")
        result = sum(signed) / total
    elif primitive == "LAST_FACTUAL_PRICE":
        result = payloads[-1].price
    elif primitive in ("SIMPLE_RETURN", "LOG_RETURN"):
        first, last = payloads[0].price, payloads[-1].price
        if primitive == "SIMPLE_RETURN":
            result = last / first - 1.0
        else:
            if first <= 0 or last <= 0:
                raise DiscoveryValidationError("log return requires positive prices")
            result = math.log(last / first)
    else:
        raise DiscoveryValidationError(f"unknown trade feature primitive={primitive!r}")
    if not math.isfinite(result):
        raise DiscoveryValidationError("feature calculation produced non-finite output")
    available = max(utc_datetime(value.available_time, field="available_time") for value in trades)
    source_times = [clock_time(value, clock) for value in trades]
    first = trades[0]
    return FeaturePoint(feature_id, first.symbol, first.venue.value, first.instrument_id,
                        utc_text(evaluation, field="evaluation_time"), utc_text(available, field="available_time"),
                        float(result), tuple(value.observation_id for value in trades),
                        utc_text(min(source_times), field="source_time_start"), utc_text(max(source_times), field="source_time_end"),
                        quality_state, tuple(quality_reasons))
