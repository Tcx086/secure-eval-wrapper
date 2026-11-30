from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from functools import cached_property
from math import isfinite
from typing import Any, Mapping, Sequence

from backtest.discovery.causal_time import CausalObservation
from backtest.discovery.identity import canonical_sha256, semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    require_optional_text,
    require_text,
    utc_datetime,
    validate_schema_version,
    validate_semantic_id,
)

from .identity import instrument_identity, validate_normalized_symbol


_FRACTIONAL_SECONDS = re.compile(r"[T ]\d{2}:\d{2}:\d{2}\.(?P<fraction>\d+)")
_FORBIDDEN_RECORD_FIELDS = {
    "api_key",
    "authorization",
    "cookie",
    "cookies",
    "credentials",
    "order_command",
    "raw_exchange_json",
    "raw_json",
    "raw_payload",
    "secret",
    "websocket_frame",
    "ws_frame",
}


def _enum(value: object, enum_type: type[Enum], *, field: str) -> Enum:
    try:
        return enum_type(value)
    except (TypeError, ValueError) as exc:
        allowed = ", ".join(item.value for item in enum_type)
        raise DiscoveryValidationError(
            f"unknown {field}={value!r}; allowed values: {allowed}"
        ) from exc


def _number(value: object, *, field: str, positive: bool = False, nonnegative: bool = False) -> float:
    if type(value) not in (int, float):
        raise DiscoveryValidationError(f"{field} must be a JSON number; strings are not coerced")
    normalized = float(value)
    if not isfinite(normalized):
        raise DiscoveryValidationError(f"{field} must be finite")
    if positive and normalized <= 0:
        raise DiscoveryValidationError(f"{field} must be positive")
    if nonnegative and normalized < 0:
        raise DiscoveryValidationError(f"{field} must be non-negative")
    return normalized


def _optional_nonnegative_int(value: object, *, field: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise DiscoveryValidationError(f"{field} must be a non-negative integer or null")
    return value


def _strict_record(record: Mapping[str, Any], *, required: set[str], optional: set[str], field: str) -> dict[str, Any]:
    if not isinstance(record, Mapping):
        raise DiscoveryValidationError(f"{field} must be a mapping")
    keys = set(record)
    forbidden = keys.intersection(_FORBIDDEN_RECORD_FIELDS)
    if forbidden:
        raise DiscoveryValidationError(f"{field} contains prohibited raw/secret fields: {sorted(forbidden)}")
    missing = required - keys
    unknown = keys - required - optional
    if missing:
        raise DiscoveryValidationError(f"{field} is missing required fields: {sorted(missing)}")
    if unknown:
        raise DiscoveryValidationError(f"{field} contains unknown fields: {sorted(unknown)}")
    return dict(record)


def utc_microsecond_text(value: object, *, field: str) -> str:
    if isinstance(value, str):
        match = _FRACTIONAL_SECONDS.search(value)
        if match is not None and len(match.group("fraction")) > 6:
            raise DiscoveryValidationError(
                f"{field} exceeds D2 v1 microsecond timestamp precision"
            )
    parsed = utc_datetime(value, field=field)
    return parsed.isoformat(timespec="microseconds").replace("+00:00", "Z")


def optional_utc_microsecond_text(value: object, *, field: str) -> str | None:
    if value is None:
        return None
    return utc_microsecond_text(value, field=field)


class ObservationKind(str, Enum):
    TRADE = "TRADE"
    ORDER_BOOK_SNAPSHOT = "ORDER_BOOK_SNAPSHOT"
    ORDER_BOOK_DELTA = "ORDER_BOOK_DELTA"
    OPEN_INTEREST = "OPEN_INTEREST"
    FUNDING = "FUNDING"
    LIQUIDATION = "LIQUIDATION"
    REFERENCE_PRICE = "REFERENCE_PRICE"


class Venue(str, Enum):
    OKX = "OKX"
    BINANCE = "BINANCE"
    HYPERLIQUID = "HYPERLIQUID"
    BYBIT = "BYBIT"
    BITGET = "BITGET"
    COINBASE = "COINBASE"
    KRAKEN = "KRAKEN"
    DERIBIT = "DERIBIT"
    FIXTURE = "FIXTURE"


class MarketType(str, Enum):
    SPOT = "SPOT"
    PERPETUAL = "PERPETUAL"
    FUTURE = "FUTURE"
    OPTION = "OPTION"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class BookSide(str, Enum):
    BID = "BID"
    ASK = "ASK"


class QuantityUnit(str, Enum):
    CONTRACTS = "CONTRACTS"
    BASE_ASSET = "BASE_ASSET"
    QUOTE_ASSET = "QUOTE_ASSET"
    USD = "USD"


class ReferenceType(str, Enum):
    MARK = "MARK"
    INDEX = "INDEX"
    SPOT_REFERENCE = "SPOT_REFERENCE"


class TimingProvenance(str, Enum):
    OBSERVED_LIVE = "OBSERVED_LIVE"
    EXCHANGE_ARCHIVE = "EXCHANGE_ARCHIVE"
    REST_HISTORICAL = "REST_HISTORICAL"
    SYNTHETIC_TEST = "SYNTHETIC_TEST"


@dataclass(frozen=True)
class BookLevel:
    price: float
    size: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "price", _number(self.price, field="book level price", positive=True))
        object.__setattr__(self, "size", _number(self.size, field="book level size", positive=True))

    def to_record(self) -> dict[str, Any]:
        return {"price": self.price, "size": self.size}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "BookLevel":
        return cls(**_strict_record(record, required={"price", "size"}, optional=set(), field="book level"))


@dataclass(frozen=True)
class BookUpdate:
    side: BookSide | str
    price: float
    size: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "side", _enum(self.side, BookSide, field="book side"))
        object.__setattr__(self, "price", _number(self.price, field="book update price", positive=True))
        object.__setattr__(self, "size", _number(self.size, field="book update size", nonnegative=True))

    def to_record(self) -> dict[str, Any]:
        return {"side": self.side.value, "price": self.price, "size": self.size}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "BookUpdate":
        return cls(**_strict_record(record, required={"side", "price", "size"}, optional=set(), field="book update"))


@dataclass(frozen=True)
class TradePayload:
    price: float
    size: float
    aggressor_side: Side | str | None = None
    trade_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "price", _number(self.price, field="trade.price", positive=True))
        object.__setattr__(self, "size", _number(self.size, field="trade.size", positive=True))
        if self.aggressor_side is not None:
            object.__setattr__(self, "aggressor_side", _enum(self.aggressor_side, Side, field="aggressor side"))
        object.__setattr__(self, "trade_id", require_optional_text(self.trade_id, field="trade.trade_id"))

    def to_record(self) -> dict[str, Any]:
        return {"price": self.price, "size": self.size, "aggressor_side": None if self.aggressor_side is None else self.aggressor_side.value, "trade_id": self.trade_id}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "TradePayload":
        return cls(**_strict_record(record, required={"price", "size"}, optional={"aggressor_side", "trade_id"}, field="trade payload"))


@dataclass(frozen=True)
class OrderBookSnapshotPayload:
    bids: tuple[BookLevel, ...] | list[BookLevel | Mapping[str, Any]]
    asks: tuple[BookLevel, ...] | list[BookLevel | Mapping[str, Any]]
    depth_limit: int | None = None

    def __post_init__(self) -> None:
        for name, descending in (("bids", True), ("asks", False)):
            raw = getattr(self, name)
            if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence) or not raw:
                raise DiscoveryValidationError(f"book snapshot {name} must contain at least one level")
            levels = tuple(value if isinstance(value, BookLevel) else BookLevel.from_record(value) for value in raw)
            prices = [level.price for level in levels]
            if len(prices) != len(set(prices)):
                raise DiscoveryValidationError(f"book snapshot {name} must not repeat a price")
            object.__setattr__(self, name, tuple(sorted(levels, key=lambda level: level.price, reverse=descending)))
        if self.depth_limit is not None and (type(self.depth_limit) is not int or self.depth_limit <= 0):
            raise DiscoveryValidationError("book snapshot depth_limit must be a positive integer or null")
        if self.depth_limit is not None and (len(self.bids) > self.depth_limit or len(self.asks) > self.depth_limit):
            raise DiscoveryValidationError("book snapshot contains more levels than depth_limit")

    def to_record(self) -> dict[str, Any]:
        return {"bids": [value.to_record() for value in self.bids], "asks": [value.to_record() for value in self.asks], "depth_limit": self.depth_limit}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OrderBookSnapshotPayload":
        return cls(**_strict_record(record, required={"bids", "asks"}, optional={"depth_limit"}, field="book snapshot payload"))


@dataclass(frozen=True)
class OrderBookDeltaPayload:
    updates: tuple[BookUpdate, ...] | list[BookUpdate | Mapping[str, Any]]

    def __post_init__(self) -> None:
        if isinstance(self.updates, (str, bytes)) or not isinstance(self.updates, Sequence) or not self.updates:
            raise DiscoveryValidationError("book delta updates must not be empty")
        updates = tuple(value if isinstance(value, BookUpdate) else BookUpdate.from_record(value) for value in self.updates)
        keys = [(value.side.value, value.price) for value in updates]
        if len(keys) != len(set(keys)):
            raise DiscoveryValidationError("book delta must not repeat a side/price level")
        object.__setattr__(self, "updates", tuple(sorted(updates, key=lambda value: (value.side.value, value.price))))

    def to_record(self) -> dict[str, Any]:
        return {"updates": [value.to_record() for value in self.updates]}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OrderBookDeltaPayload":
        return cls(**_strict_record(record, required={"updates"}, optional=set(), field="book delta payload"))


@dataclass(frozen=True)
class OpenInterestPayload:
    open_interest: float
    unit: QuantityUnit | str

    def __post_init__(self) -> None:
        object.__setattr__(self, "open_interest", _number(self.open_interest, field="open_interest", nonnegative=True))
        object.__setattr__(self, "unit", _enum(self.unit, QuantityUnit, field="quantity unit"))

    def to_record(self) -> dict[str, Any]:
        return {"open_interest": self.open_interest, "unit": self.unit.value}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OpenInterestPayload":
        return cls(**_strict_record(record, required={"open_interest", "unit"}, optional=set(), field="open-interest payload"))


@dataclass(frozen=True)
class FundingPayload:
    funding_rate: float
    funding_interval_seconds: int | None = None
    next_funding_time: str | datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "funding_rate", _number(self.funding_rate, field="funding_rate"))
        if self.funding_interval_seconds is not None and (type(self.funding_interval_seconds) is not int or self.funding_interval_seconds <= 0):
            raise DiscoveryValidationError("funding_interval_seconds must be a positive integer or null")
        object.__setattr__(self, "next_funding_time", optional_utc_microsecond_text(self.next_funding_time, field="next_funding_time"))

    def to_record(self) -> dict[str, Any]:
        return {"funding_rate": self.funding_rate, "funding_interval_seconds": self.funding_interval_seconds, "next_funding_time": self.next_funding_time}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "FundingPayload":
        return cls(**_strict_record(record, required={"funding_rate"}, optional={"funding_interval_seconds", "next_funding_time"}, field="funding payload"))


@dataclass(frozen=True)
class LiquidationPayload:
    side: Side | str
    price: float
    size: float
    unit: QuantityUnit | str

    def __post_init__(self) -> None:
        object.__setattr__(self, "side", _enum(self.side, Side, field="liquidation source side"))
        object.__setattr__(self, "price", _number(self.price, field="liquidation.price", positive=True))
        object.__setattr__(self, "size", _number(self.size, field="liquidation.size", positive=True))
        object.__setattr__(self, "unit", _enum(self.unit, QuantityUnit, field="quantity unit"))

    def to_record(self) -> dict[str, Any]:
        return {"side": self.side.value, "price": self.price, "size": self.size, "unit": self.unit.value}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "LiquidationPayload":
        return cls(**_strict_record(record, required={"side", "price", "size", "unit"}, optional=set(), field="liquidation payload"))


@dataclass(frozen=True)
class ReferencePricePayload:
    reference_type: ReferenceType | str
    price: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "reference_type", _enum(self.reference_type, ReferenceType, field="reference type"))
        object.__setattr__(self, "price", _number(self.price, field="reference price", positive=True))

    def to_record(self) -> dict[str, Any]:
        return {"reference_type": self.reference_type.value, "price": self.price}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "ReferencePricePayload":
        return cls(**_strict_record(record, required={"reference_type", "price"}, optional=set(), field="reference-price payload"))


ObservationPayload = TradePayload | OrderBookSnapshotPayload | OrderBookDeltaPayload | OpenInterestPayload | FundingPayload | LiquidationPayload | ReferencePricePayload


_PAYLOAD_TYPES: dict[ObservationKind, type[ObservationPayload]] = {
    ObservationKind.TRADE: TradePayload,
    ObservationKind.ORDER_BOOK_SNAPSHOT: OrderBookSnapshotPayload,
    ObservationKind.ORDER_BOOK_DELTA: OrderBookDeltaPayload,
    ObservationKind.OPEN_INTEREST: OpenInterestPayload,
    ObservationKind.FUNDING: FundingPayload,
    ObservationKind.LIQUIDATION: LiquidationPayload,
    ObservationKind.REFERENCE_PRICE: ReferencePricePayload,
}


@dataclass(frozen=True)
class SourceProvenance:
    timing_provenance: TimingProvenance | str
    source_name: str
    source_version: str
    acquisition_reference: str
    producer_identity: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "timing_provenance", _enum(self.timing_provenance, TimingProvenance, field="timing provenance"))
        for name in ("source_name", "source_version", "acquisition_reference"):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        object.__setattr__(self, "producer_identity", require_optional_text(self.producer_identity, field="producer_identity"))

    def to_record(self) -> dict[str, Any]:
        return {"timing_provenance": self.timing_provenance.value, "source_name": self.source_name, "source_version": self.source_version, "acquisition_reference": self.acquisition_reference, "producer_identity": self.producer_identity}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "SourceProvenance":
        return cls(**_strict_record(record, required={"timing_provenance", "source_name", "source_version", "acquisition_reference"}, optional={"producer_identity"}, field="source provenance"))


@dataclass(frozen=True)
class ObservationEnvelope:
    schema_version: int
    observation_kind: ObservationKind | str
    venue: Venue | str
    market_type: MarketType | str
    symbol: str
    instrument_id: str
    source_channel: str
    source_event_key: str
    exchange_event_time: str | datetime
    received_time: str | datetime | None
    available_time: str | datetime
    timing_provenance: TimingProvenance | str
    latency_sensitive_eligible: bool
    availability_rule: str
    payload: ObservationPayload | Mapping[str, Any]
    source_sequence: int | None = None
    source_ordinal: int | None = None
    observation_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(self, "observation_kind", _enum(self.observation_kind, ObservationKind, field="observation kind"))
        object.__setattr__(self, "venue", _enum(self.venue, Venue, field="venue"))
        object.__setattr__(self, "market_type", _enum(self.market_type, MarketType, field="market type"))
        object.__setattr__(self, "symbol", validate_normalized_symbol(self.symbol))
        for name in ("instrument_id", "source_channel", "source_event_key", "availability_rule"):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        object.__setattr__(self, "source_sequence", _optional_nonnegative_int(self.source_sequence, field="source_sequence"))
        object.__setattr__(self, "source_ordinal", _optional_nonnegative_int(self.source_ordinal, field="source_ordinal"))
        object.__setattr__(self, "exchange_event_time", utc_microsecond_text(self.exchange_event_time, field="exchange_event_time"))
        object.__setattr__(self, "received_time", optional_utc_microsecond_text(self.received_time, field="received_time"))
        object.__setattr__(self, "available_time", utc_microsecond_text(self.available_time, field="available_time"))
        object.__setattr__(self, "timing_provenance", _enum(self.timing_provenance, TimingProvenance, field="timing provenance"))
        if type(self.latency_sensitive_eligible) is not bool:
            raise DiscoveryValidationError("latency_sensitive_eligible must be boolean")
        if self.timing_provenance is TimingProvenance.OBSERVED_LIVE:
            if self.received_time is None:
                raise DiscoveryValidationError("OBSERVED_LIVE requires received_time")
            if not self.latency_sensitive_eligible:
                raise DiscoveryValidationError("OBSERVED_LIVE must declare latency-sensitive eligibility")
        elif self.timing_provenance in (TimingProvenance.EXCHANGE_ARCHIVE, TimingProvenance.REST_HISTORICAL):
            if self.latency_sensitive_eligible:
                raise DiscoveryValidationError("historical timing provenance cannot claim latency-sensitive eligibility")
        elif self.latency_sensitive_eligible and self.received_time is None:
            raise DiscoveryValidationError("latency-sensitive eligibility requires received_time")
        if self.received_time is not None and utc_datetime(self.available_time, field="available_time") < utc_datetime(self.received_time, field="received_time"):
            raise DiscoveryValidationError("available_time must not precede received_time")
        payload_type = _PAYLOAD_TYPES[self.observation_kind]
        if isinstance(self.payload, Mapping):
            payload = payload_type.from_record(self.payload)
        elif type(self.payload) is payload_type:
            payload = self.payload
        else:
            raise DiscoveryValidationError(f"payload is incompatible with {self.observation_kind.value}")
        object.__setattr__(self, "payload", payload)
        expected = semantic_id("observation", self.semantic_payload())
        if self.observation_id:
            supplied = validate_semantic_id(self.observation_id, prefix="observation", field="observation_id")
            if supplied != expected:
                raise DiscoveryValidationError("observation_id does not match canonical observation semantics")
        object.__setattr__(self, "observation_id", expected)

    @cached_property
    def instrument_identity(self) -> str:
        return instrument_identity(venue=self.venue.value, market_type=self.market_type.value, symbol=self.symbol, instrument_id=self.instrument_id)

    @cached_property
    def source_identity(self) -> str:
        return semantic_id("source-event", {"schema_version": self.schema_version, "observation_kind": self.observation_kind.value, "venue": self.venue.value, "market_type": self.market_type.value, "instrument_id": self.instrument_id, "source_channel": self.identity_source_channel, "source_event_key": self.source_event_key})

    @property
    def identity_source_channel(self) -> str:
        return f"trades.{self.instrument_id}.100ms" if self.venue is Venue.DERIBIT and self.observation_kind is ObservationKind.TRADE and self.source_channel == "public/get_last_trades_by_instrument" else self.source_channel

    @cached_property
    def immutable_market_semantic_fingerprint(self) -> str:
        """Identity of the native market fact, excluding local receipt provenance."""

        return canonical_sha256(
            {
                "schema_version": self.schema_version,
                "observation_kind": self.observation_kind.value,
                "venue": self.venue.value,
                "market_type": self.market_type.value,
                "symbol": self.symbol,
                "instrument_id": self.instrument_id,
                "source_channel": self.identity_source_channel,
                "source_event_key": self.source_event_key,
                "source_sequence": self.source_sequence,
                "exchange_event_time": self.exchange_event_time,
                "payload": self.payload.to_record(),
            }
        )

    @property
    def receipt_provenance(self) -> dict[str, Any]:
        return {
            "received_time": self.received_time,
            "available_time": self.available_time,
            "source_ordinal": self.source_ordinal,
            "observation_id": self.observation_id,
        }

    @cached_property
    def semantic_content_sha256(self) -> str:
        return canonical_sha256(self.semantic_payload())

    def semantic_payload(self) -> dict[str, Any]:
        return {"schema_version": self.schema_version, "observation_kind": self.observation_kind.value, "venue": self.venue.value, "market_type": self.market_type.value, "symbol": self.symbol, "instrument_id": self.instrument_id, "instrument_identity": self.instrument_identity, "source_channel": self.source_channel, "source_event_key": self.source_event_key, "source_sequence": self.source_sequence, "source_ordinal": self.source_ordinal, "exchange_event_time": self.exchange_event_time, "received_time": self.received_time, "available_time": self.available_time, "timing_provenance": self.timing_provenance.value, "latency_sensitive_eligible": self.latency_sensitive_eligible, "availability_rule": self.availability_rule, "payload": self.payload.to_record()}

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "observation_id": self.observation_id}

    def as_d1_causal_observation(self) -> CausalObservation:
        if self.received_time is None:
            raise DiscoveryValidationError("an observation without received_time cannot enter D1 latency-sensitive causal evaluation")
        return CausalObservation(schema_version=1, source_reference=self.observation_id, exchange_event_time=self.exchange_event_time, received_time=self.received_time, available_time=self.available_time)

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "ObservationEnvelope":
        values = _strict_record(
            record,
            required={"schema_version", "observation_id", "observation_kind", "venue", "market_type", "symbol", "instrument_id", "source_channel", "source_event_key", "exchange_event_time", "received_time", "available_time", "timing_provenance", "latency_sensitive_eligible", "availability_rule", "payload"},
            optional={"source_sequence", "source_ordinal", "instrument_identity"},
            field="observation envelope",
        )
        supplied_instrument_identity = values.pop("instrument_identity", None)
        observation = cls(**values)
        if supplied_instrument_identity is not None and supplied_instrument_identity != observation.instrument_identity:
            raise DiscoveryValidationError("instrument_identity does not match canonical instrument semantics")
        return observation
