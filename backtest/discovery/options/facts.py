from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import isfinite
from typing import Any, Mapping, Sequence

from backtest.discovery.data.identity import instrument_identity, validate_normalized_symbol
from backtest.discovery.data.models import MarketType, TimingProvenance, Venue, utc_microsecond_text
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    require_optional_text,
    require_text,
    utc_datetime,
    validate_schema_version,
    validate_semantic_id,
)


_FORBIDDEN_FIELDS = {
    "api_key", "authorization", "cookie", "credentials", "order_command",
    "raw_exchange_json", "raw_json", "raw_payload", "secret", "websocket_frame",
}


def _strict(record: Mapping[str, Any], *, required: set[str], optional: set[str], field: str) -> dict[str, Any]:
    if not isinstance(record, Mapping):
        raise DiscoveryValidationError(f"{field} must be a mapping")
    keys = set(record)
    forbidden = keys.intersection(_FORBIDDEN_FIELDS)
    if forbidden:
        raise DiscoveryValidationError(f"{field} contains prohibited raw/secret fields: {sorted(forbidden)}")
    missing = required - keys
    unknown = keys - required - optional
    if missing:
        raise DiscoveryValidationError(f"{field} is missing required fields: {sorted(missing)}")
    if unknown:
        raise DiscoveryValidationError(f"{field} contains unknown fields: {sorted(unknown)}")
    return dict(record)


def _enum(value: Any, kind: type[Enum], *, field: str) -> Enum:
    try:
        return kind(value)
    except (TypeError, ValueError) as exc:
        raise DiscoveryValidationError(f"unknown {field}={value!r}") from exc


def _number(value: Any, *, field: str, positive: bool = False, nonnegative: bool = False) -> float:
    if type(value) not in (int, float):
        raise DiscoveryValidationError(f"{field} must be a JSON number")
    result = float(value)
    if not isfinite(result):
        raise DiscoveryValidationError(f"{field} must be finite")
    if positive and result <= 0:
        raise DiscoveryValidationError(f"{field} must be positive")
    if nonnegative and result < 0:
        raise DiscoveryValidationError(f"{field} must be non-negative")
    return result


def _optional_number(value: Any, *, field: str, positive: bool = False, nonnegative: bool = False) -> float | None:
    if value is None:
        return None
    return _number(value, field=field, positive=positive, nonnegative=nonnegative)


def _optional_utc(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    return utc_microsecond_text(value, field=field)


class OptionObservationKind(str, Enum):
    OPTION_INSTRUMENT = "OPTION_INSTRUMENT"
    OPTION_BBO = "OPTION_BBO"
    OPTION_TRADE = "OPTION_TRADE"
    OPTION_OPEN_INTEREST = "OPTION_OPEN_INTEREST"
    OPTION_VOLUME = "OPTION_VOLUME"
    SOURCE_REPORTED_OPTION_METRICS = "SOURCE_REPORTED_OPTION_METRICS"
    UNDERLYING_SPOT_REFERENCE = "UNDERLYING_SPOT_REFERENCE"
    INDEX_REFERENCE = "INDEX_REFERENCE"
    MARK_REFERENCE = "MARK_REFERENCE"
    SETTLEMENT_REFERENCE = "SETTLEMENT_REFERENCE"
    FORWARD_REFERENCE = "FORWARD_REFERENCE"


class OptionType(str, Enum):
    CALL = "CALL"
    PUT = "PUT"


class ExerciseStyle(str, Enum):
    EUROPEAN = "EUROPEAN"
    AMERICAN = "AMERICAN"
    UNKNOWN = "UNKNOWN"


class SettlementType(str, Enum):
    CASH = "CASH"
    PHYSICAL = "PHYSICAL"
    UNKNOWN = "UNKNOWN"


class InstrumentStatus(str, Enum):
    LIVE = "LIVE"
    SUSPENDED = "SUSPENDED"
    EXPIRED = "EXPIRED"
    DELISTED = "DELISTED"
    UNKNOWN = "UNKNOWN"


class OptionPriceUnit(str, Enum):
    SETTLEMENT_CURRENCY = "SETTLEMENT_CURRENCY"
    USD = "USD"
    UNKNOWN = "UNKNOWN"


class OptionQuantityUnit(str, Enum):
    CONTRACTS = "CONTRACTS"
    BASE_ASSET = "BASE_ASSET"
    USD = "USD"
    UNKNOWN = "UNKNOWN"


class OptionReferenceType(str, Enum):
    UNDERLYING_SPOT = "UNDERLYING_SPOT"
    INDEX = "INDEX"
    MARK = "MARK"
    SETTLEMENT = "SETTLEMENT"
    FORWARD = "FORWARD"


class IvUnitConvention(str, Enum):
    DECIMAL = "DECIMAL"
    PERCENT = "PERCENT"
    UNKNOWN = "UNKNOWN"


class OptionQualityFlag(str, Enum):
    CROSSED_BBO = "CROSSED_BBO"
    ONE_SIDED_MARKET = "ONE_SIDED_MARKET"
    NO_BID_OR_ASK = "NO_BID_OR_ASK"
    ZERO_WIDTH_BBO = "ZERO_WIDTH_BBO"


@dataclass(frozen=True)
class OptionInstrumentPayload:
    underlying: str
    quote_currency: str | None
    settlement_currency: str | None
    expiry_time: str | None
    strike: float | None
    option_type: OptionType | str
    exercise_style: ExerciseStyle | str
    settlement_type: SettlementType | str
    contract_multiplier: float | None
    contract_value: float | None
    contract_unit: str | None
    listing_time: str | None
    delisting_time: str | None
    tick_size: float | None
    lot_size: float | None
    minimum_size: float | None
    status: InstrumentStatus | str

    def __post_init__(self) -> None:
        object.__setattr__(self, "underlying", require_text(self.underlying, field="underlying"))
        for name in ("quote_currency", "settlement_currency", "contract_unit"):
            object.__setattr__(self, name, require_optional_text(getattr(self, name), field=name))
        for name in ("expiry_time", "listing_time", "delisting_time"):
            object.__setattr__(self, name, _optional_utc(getattr(self, name), field=name))
        for name in ("strike", "contract_multiplier", "contract_value", "tick_size", "lot_size", "minimum_size"):
            object.__setattr__(self, name, _optional_number(getattr(self, name), field=name, positive=True))
        object.__setattr__(self, "option_type", _enum(self.option_type, OptionType, field="option_type"))
        object.__setattr__(self, "exercise_style", _enum(self.exercise_style, ExerciseStyle, field="exercise_style"))
        object.__setattr__(self, "settlement_type", _enum(self.settlement_type, SettlementType, field="settlement_type"))
        object.__setattr__(self, "status", _enum(self.status, InstrumentStatus, field="status"))

    def to_record(self) -> dict[str, Any]:
        return {
            "underlying": self.underlying, "quote_currency": self.quote_currency,
            "settlement_currency": self.settlement_currency, "expiry_time": self.expiry_time,
            "strike": self.strike, "option_type": self.option_type.value,
            "exercise_style": self.exercise_style.value, "settlement_type": self.settlement_type.value,
            "contract_multiplier": self.contract_multiplier, "contract_value": self.contract_value,
            "contract_unit": self.contract_unit, "listing_time": self.listing_time,
            "delisting_time": self.delisting_time, "tick_size": self.tick_size,
            "lot_size": self.lot_size, "minimum_size": self.minimum_size, "status": self.status.value,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OptionInstrumentPayload":
        fields = set(cls.__dataclass_fields__)
        return cls(**_strict(record, required=fields, optional=set(), field="option instrument payload"))


def bbo_quality_flags(bid: float | None, ask: float | None) -> tuple[OptionQualityFlag, ...]:
    if bid is None and ask is None:
        return (OptionQualityFlag.NO_BID_OR_ASK,)
    if bid is None or ask is None:
        return (OptionQualityFlag.ONE_SIDED_MARKET,)
    if ask < bid:
        return (OptionQualityFlag.CROSSED_BBO,)
    if ask == bid:
        return (OptionQualityFlag.ZERO_WIDTH_BBO,)
    return ()


@dataclass(frozen=True)
class OptionBboPayload:
    bid_price: float | None
    bid_size: float | None
    ask_price: float | None
    ask_size: float | None
    price_unit: OptionPriceUnit | str
    size_unit: OptionQuantityUnit | str
    source_mark_price: float | None
    quality_flags: Sequence[OptionQualityFlag | str]

    def __post_init__(self) -> None:
        for name in ("bid_price", "bid_size", "ask_price", "ask_size", "source_mark_price"):
            object.__setattr__(self, name, _optional_number(getattr(self, name), field=name, nonnegative=True))
        if (self.bid_price is None) != (self.bid_size is None) or (self.ask_price is None) != (self.ask_size is None):
            raise DiscoveryValidationError("BBO price and size must be present together per side")
        object.__setattr__(self, "price_unit", _enum(self.price_unit, OptionPriceUnit, field="price_unit"))
        object.__setattr__(self, "size_unit", _enum(self.size_unit, OptionQuantityUnit, field="size_unit"))
        flags = tuple(_enum(value, OptionQualityFlag, field="quality_flag") for value in self.quality_flags)
        if len(flags) != len(set(flags)) or flags != bbo_quality_flags(self.bid_price, self.ask_price):
            raise DiscoveryValidationError("BBO quality flags do not match factual quote state")
        object.__setattr__(self, "quality_flags", flags)

    def to_record(self) -> dict[str, Any]:
        return {
            "bid_price": self.bid_price, "bid_size": self.bid_size, "ask_price": self.ask_price,
            "ask_size": self.ask_size, "price_unit": self.price_unit.value,
            "size_unit": self.size_unit.value, "source_mark_price": self.source_mark_price,
            "quality_flags": [value.value for value in self.quality_flags],
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OptionBboPayload":
        fields = set(cls.__dataclass_fields__)
        return cls(**_strict(record, required=fields, optional=set(), field="option BBO payload"))


@dataclass(frozen=True)
class OptionTradePayload:
    native_trade_id: str
    price: float
    size: float
    price_unit: OptionPriceUnit | str
    size_unit: OptionQuantityUnit | str
    side: str | None
    block_trade: bool | None
    liquidation: bool | None
    combo_trade: bool | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "native_trade_id", require_text(self.native_trade_id, field="native_trade_id"))
        object.__setattr__(self, "price", _number(self.price, field="trade.price", positive=True))
        object.__setattr__(self, "size", _number(self.size, field="trade.size", positive=True))
        object.__setattr__(self, "price_unit", _enum(self.price_unit, OptionPriceUnit, field="price_unit"))
        object.__setattr__(self, "size_unit", _enum(self.size_unit, OptionQuantityUnit, field="size_unit"))
        if self.side not in (None, "BUY", "SELL"):
            raise DiscoveryValidationError("option trade side must be BUY, SELL, or null")
        for name in ("block_trade", "liquidation", "combo_trade"):
            if getattr(self, name) is not None and type(getattr(self, name)) is not bool:
                raise DiscoveryValidationError(f"{name} must be boolean or null")

    def to_record(self) -> dict[str, Any]:
        return {
            "native_trade_id": self.native_trade_id, "price": self.price, "size": self.size,
            "price_unit": self.price_unit.value, "size_unit": self.size_unit.value,
            "side": self.side, "block_trade": self.block_trade, "liquidation": self.liquidation,
            "combo_trade": self.combo_trade,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OptionTradePayload":
        fields = set(cls.__dataclass_fields__)
        return cls(**_strict(record, required=fields, optional=set(), field="option trade payload"))


@dataclass(frozen=True)
class OptionOpenInterestPayload:
    open_interest: float
    unit: OptionQuantityUnit | str
    currency: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "open_interest", _number(self.open_interest, field="open_interest", nonnegative=True))
        object.__setattr__(self, "unit", _enum(self.unit, OptionQuantityUnit, field="open_interest unit"))
        object.__setattr__(self, "currency", require_optional_text(self.currency, field="currency"))

    def to_record(self) -> dict[str, Any]:
        return {"open_interest": self.open_interest, "unit": self.unit.value, "currency": self.currency}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OptionOpenInterestPayload":
        return cls(**_strict(record, required={"open_interest", "unit", "currency"}, optional=set(), field="option open-interest payload"))


@dataclass(frozen=True)
class OptionVolumePayload:
    volume: float
    unit: OptionQuantityUnit | str
    currency: str | None
    period_seconds: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "volume", _number(self.volume, field="volume", nonnegative=True))
        object.__setattr__(self, "unit", _enum(self.unit, OptionQuantityUnit, field="volume unit"))
        object.__setattr__(self, "currency", require_optional_text(self.currency, field="currency"))
        if type(self.period_seconds) is not int or self.period_seconds <= 0:
            raise DiscoveryValidationError("period_seconds must be a positive integer")

    def to_record(self) -> dict[str, Any]:
        return {"volume": self.volume, "unit": self.unit.value, "currency": self.currency, "period_seconds": self.period_seconds}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OptionVolumePayload":
        return cls(**_strict(record, required={"volume", "unit", "currency", "period_seconds"}, optional=set(), field="option volume payload"))


@dataclass(frozen=True)
class SourceReportedOptionMetricsPayload:
    source_reported_iv_bid: float | None
    source_reported_iv_ask: float | None
    source_reported_iv_mark: float | None
    source_reported_delta: float | None
    source_reported_gamma: float | None
    source_reported_theta: float | None
    source_reported_vega: float | None
    source_model_convention: str
    iv_unit_convention: IvUnitConvention | str
    greek_unit_convention: str

    def __post_init__(self) -> None:
        for name in ("source_reported_iv_bid", "source_reported_iv_ask", "source_reported_iv_mark"):
            object.__setattr__(self, name, _optional_number(getattr(self, name), field=name, nonnegative=True))
        for name in ("source_reported_delta", "source_reported_gamma", "source_reported_theta", "source_reported_vega"):
            object.__setattr__(self, name, _optional_number(getattr(self, name), field=name))
        object.__setattr__(self, "source_model_convention", require_text(self.source_model_convention, field="source_model_convention"))
        object.__setattr__(self, "iv_unit_convention", _enum(self.iv_unit_convention, IvUnitConvention, field="iv_unit_convention"))
        object.__setattr__(self, "greek_unit_convention", require_text(self.greek_unit_convention, field="greek_unit_convention"))

    def to_record(self) -> dict[str, Any]:
        return {
            "source_reported_iv_bid": self.source_reported_iv_bid,
            "source_reported_iv_ask": self.source_reported_iv_ask,
            "source_reported_iv_mark": self.source_reported_iv_mark,
            "source_reported_delta": self.source_reported_delta,
            "source_reported_gamma": self.source_reported_gamma,
            "source_reported_theta": self.source_reported_theta,
            "source_reported_vega": self.source_reported_vega,
            "source_model_convention": self.source_model_convention,
            "iv_unit_convention": self.iv_unit_convention.value,
            "greek_unit_convention": self.greek_unit_convention,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "SourceReportedOptionMetricsPayload":
        fields = set(cls.__dataclass_fields__)
        return cls(**_strict(record, required=fields, optional=set(), field="source-reported option metrics payload"))


@dataclass(frozen=True)
class OptionReferencePayload:
    reference_type: OptionReferenceType | str
    price: float
    price_unit: str
    expiry_time: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reference_type", _enum(self.reference_type, OptionReferenceType, field="reference_type"))
        object.__setattr__(self, "price", _number(self.price, field="reference price", positive=True))
        object.__setattr__(self, "price_unit", require_text(self.price_unit, field="price_unit"))
        object.__setattr__(self, "expiry_time", _optional_utc(self.expiry_time, field="expiry_time"))

    def to_record(self) -> dict[str, Any]:
        return {"reference_type": self.reference_type.value, "price": self.price, "price_unit": self.price_unit, "expiry_time": self.expiry_time}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OptionReferencePayload":
        return cls(**_strict(record, required={"reference_type", "price", "price_unit", "expiry_time"}, optional=set(), field="option reference payload"))


OptionPayload = (
    OptionInstrumentPayload | OptionBboPayload | OptionTradePayload |
    OptionOpenInterestPayload | OptionVolumePayload |
    SourceReportedOptionMetricsPayload | OptionReferencePayload
)


_PAYLOAD_TYPES: dict[OptionObservationKind, type[OptionPayload]] = {
    OptionObservationKind.OPTION_INSTRUMENT: OptionInstrumentPayload,
    OptionObservationKind.OPTION_BBO: OptionBboPayload,
    OptionObservationKind.OPTION_TRADE: OptionTradePayload,
    OptionObservationKind.OPTION_OPEN_INTEREST: OptionOpenInterestPayload,
    OptionObservationKind.OPTION_VOLUME: OptionVolumePayload,
    OptionObservationKind.SOURCE_REPORTED_OPTION_METRICS: SourceReportedOptionMetricsPayload,
    OptionObservationKind.UNDERLYING_SPOT_REFERENCE: OptionReferencePayload,
    OptionObservationKind.INDEX_REFERENCE: OptionReferencePayload,
    OptionObservationKind.MARK_REFERENCE: OptionReferencePayload,
    OptionObservationKind.SETTLEMENT_REFERENCE: OptionReferencePayload,
    OptionObservationKind.FORWARD_REFERENCE: OptionReferencePayload,
}


_REFERENCE_KIND: dict[OptionObservationKind, OptionReferenceType] = {
    OptionObservationKind.UNDERLYING_SPOT_REFERENCE: OptionReferenceType.UNDERLYING_SPOT,
    OptionObservationKind.INDEX_REFERENCE: OptionReferenceType.INDEX,
    OptionObservationKind.MARK_REFERENCE: OptionReferenceType.MARK,
    OptionObservationKind.SETTLEMENT_REFERENCE: OptionReferenceType.SETTLEMENT,
    OptionObservationKind.FORWARD_REFERENCE: OptionReferenceType.FORWARD,
}


@dataclass(frozen=True)
class OptionObservation:
    schema_version: int
    observation_kind: OptionObservationKind | str
    venue: Venue | str
    market_type: MarketType | str
    symbol: str
    instrument_id: str
    source_transport: str
    source_channel: str
    source_event_key: str
    exchange_event_time: str
    received_time: str | None
    available_time: str
    timing_provenance: TimingProvenance | str
    latency_sensitive_eligible: bool
    availability_rule: str
    payload: OptionPayload | Mapping[str, Any]
    observation_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(self, "observation_kind", _enum(self.observation_kind, OptionObservationKind, field="observation_kind"))
        object.__setattr__(self, "venue", _enum(self.venue, Venue, field="venue"))
        object.__setattr__(self, "market_type", _enum(self.market_type, MarketType, field="market_type"))
        if self.market_type is not MarketType.OPTION:
            raise DiscoveryValidationError("OptionObservation requires market_type OPTION")
        object.__setattr__(self, "symbol", validate_normalized_symbol(self.symbol))
        for name in ("instrument_id", "source_transport", "source_channel", "source_event_key", "availability_rule"):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        object.__setattr__(self, "exchange_event_time", utc_microsecond_text(self.exchange_event_time, field="exchange_event_time"))
        object.__setattr__(self, "received_time", _optional_utc(self.received_time, field="received_time"))
        object.__setattr__(self, "available_time", utc_microsecond_text(self.available_time, field="available_time"))
        object.__setattr__(self, "timing_provenance", _enum(self.timing_provenance, TimingProvenance, field="timing_provenance"))
        if type(self.latency_sensitive_eligible) is not bool:
            raise DiscoveryValidationError("latency_sensitive_eligible must be boolean")
        if self.timing_provenance is TimingProvenance.OBSERVED_LIVE:
            if self.received_time is None or not self.latency_sensitive_eligible:
                raise DiscoveryValidationError("OBSERVED_LIVE requires received_time and latency eligibility")
        elif self.timing_provenance is TimingProvenance.SYNTHETIC_TEST and self.latency_sensitive_eligible:
            raise DiscoveryValidationError("SYNTHETIC_TEST cannot claim live latency eligibility")
        if self.received_time is not None and utc_datetime(self.available_time, field="available_time") < utc_datetime(self.received_time, field="received_time"):
            raise DiscoveryValidationError("available_time must not precede received_time")
        payload_type = _PAYLOAD_TYPES[self.observation_kind]
        if isinstance(self.payload, Mapping):
            payload = payload_type.from_record(self.payload)
        elif type(self.payload) is payload_type:
            payload = self.payload
        else:
            raise DiscoveryValidationError(f"payload is incompatible with {self.observation_kind.value}")
        if self.observation_kind in _REFERENCE_KIND and payload.reference_type is not _REFERENCE_KIND[self.observation_kind]:
            raise DiscoveryValidationError("reference payload type does not match observation kind")
        object.__setattr__(self, "payload", payload)
        expected = semantic_id("option-observation", self.semantic_payload())
        if self.observation_id:
            supplied = validate_semantic_id(self.observation_id, prefix="option-observation", field="observation_id")
            if supplied != expected:
                raise DiscoveryValidationError("option observation identity mismatch")
        object.__setattr__(self, "observation_id", expected)

    @property
    def instrument_identity(self) -> str:
        return instrument_identity(venue=self.venue.value, market_type=self.market_type.value, symbol=self.symbol, instrument_id=self.instrument_id)

    @property
    def source_identity(self) -> str:
        return semantic_id("option-source-event", {
            "venue": self.venue.value, "observation_kind": self.observation_kind.value,
            "instrument_id": self.instrument_id, "source_channel": self.source_channel,
            "source_event_key": self.source_event_key,
        })

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version, "observation_kind": self.observation_kind.value,
            "venue": self.venue.value, "market_type": self.market_type.value, "symbol": self.symbol,
            "instrument_id": self.instrument_id, "source_transport": self.source_transport,
            "source_channel": self.source_channel, "source_event_key": self.source_event_key,
            "exchange_event_time": self.exchange_event_time, "received_time": self.received_time,
            "available_time": self.available_time, "timing_provenance": self.timing_provenance.value,
            "latency_sensitive_eligible": self.latency_sensitive_eligible,
            "availability_rule": self.availability_rule, "payload": self.payload.to_record(),
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "observation_id": self.observation_id}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OptionObservation":
        fields = set(cls.__dataclass_fields__)
        return cls(**_strict(record, required=fields, optional=set(), field="option observation"))
