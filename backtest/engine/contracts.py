from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from math import isfinite
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Protocol


def parse_utc(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def utc_text(value: str | datetime) -> str:
    return parse_utc(value).isoformat().replace("+00:00", "Z")


def stable_id(prefix: str, payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return f"{prefix}-{hashlib.sha256(encoded).hexdigest()}"


class Intent(str, Enum):
    ENTER_LONG = "enter_long"
    ENTER_SHORT = "enter_short"
    EXIT = "exit"
    REDUCE = "reduce"
    REVERSE_LONG = "reverse_long"
    REVERSE_SHORT = "reverse_short"


@dataclass(frozen=True)
class MarketFrame:
    dataset_id: str
    row_number: int
    open_time: str
    event_time: str
    symbol: str
    market_type: str
    interval: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    source: str
    native_interval: bool
    extras: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if any(not isfinite(v) or v <= 0 for v in (self.open, self.high, self.low, self.close)):
            raise ValueError("OHLC prices must be finite and positive")
        if not isfinite(self.volume) or self.volume < 0:
            raise ValueError("volume must be finite and nonnegative")
        object.__setattr__(self, "open_time", utc_text(self.open_time))
        object.__setattr__(self, "event_time", utc_text(self.event_time))
        object.__setattr__(self, "extras", MappingProxyType(dict(self.extras)))
        if parse_utc(self.open_time) >= parse_utc(self.event_time):
            raise ValueError("frame open_time must be before event_time")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("frame high is inconsistent with OHLC")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("frame low is inconsistent with OHLC")

    @property
    def identity(self) -> str:
        return stable_id(
            "frame",
            {
                "dataset_id": self.dataset_id,
                "row_number": self.row_number,
                "open_time": self.open_time,
                "event_time": self.event_time,
                "symbol": self.symbol,
                "interval": self.interval,
            },
        )


@dataclass(frozen=True)
class PortfolioView:
    side: int = 0
    quantity: float = 0.0
    average_entry_price: float = 0.0
    entry_time: str | None = None
    fraction_remaining: float = 0.0


@dataclass(frozen=True)
class Decision:
    strategy_id: str
    strategy_version: str
    event_time: str
    symbol: str
    market_type: str
    intent: Intent
    reference_price: float
    source_frame_identity: str
    input_maximum_time: str
    reason: str
    execution_assumption: str = "decision_close_marketable"
    quantity_fraction: float = 1.0
    notional_scale: float = 1.0
    decision_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "intent", Intent(self.intent))
        if not isfinite(self.reference_price) or self.reference_price <= 0:
            raise ValueError("reference_price must be finite and positive")
        event = utc_text(self.event_time)
        maximum = utc_text(self.input_maximum_time)
        object.__setattr__(self, "event_time", event)
        object.__setattr__(self, "input_maximum_time", maximum)
        if parse_utc(maximum) > parse_utc(event):
            raise ValueError("decision reads information after its event time")
        if not 0 < float(self.quantity_fraction) <= 1:
            raise ValueError("quantity_fraction must be in (0, 1]")
        if not isfinite(float(self.notional_scale)) or float(self.notional_scale) <= 0:
            raise ValueError("notional_scale must be finite and positive")
        if not self.decision_id:
            object.__setattr__(
                self,
                "decision_id",
                stable_id(
                    "decision",
                    {
                        "strategy_id": self.strategy_id,
                        "strategy_version": self.strategy_version,
                        "event_time": event,
                        "symbol": self.symbol,
                        "intent": self.intent.value,
                        "source_frame_identity": self.source_frame_identity,
                        "reason": self.reason,
                    },
                ),
            )

    def to_record(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "decision_id": self.decision_id,
            "event_time": self.event_time,
            "symbol": self.symbol,
            "market_type": self.market_type,
            "intent": self.intent.value,
            "reference_price": float(self.reference_price),
            "source_frame_identity": self.source_frame_identity,
            "input_maximum_time": self.input_maximum_time,
            "execution_assumption": self.execution_assumption,
            "quantity_fraction": float(self.quantity_fraction),
            "notional_scale": float(self.notional_scale),
            "reason": self.reason,
        }


class Strategy(Protocol):
    def describe(self) -> Mapping[str, Any]: ...

    def reset(self, run_context: Mapping[str, Any] | None = None) -> None: ...

    def on_frame(self, frame: MarketFrame, portfolio: PortfolioView) -> Iterable[Decision]: ...
