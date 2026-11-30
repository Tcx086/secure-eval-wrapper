from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

import pyarrow as pa

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, utc_datetime

from .models import (
    FundingPayload,
    LiquidationPayload,
    ObservationEnvelope,
    ObservationKind,
    OpenInterestPayload,
    OrderBookDeltaPayload,
    OrderBookSnapshotPayload,
    ReferencePricePayload,
    TradePayload,
)


TIMESTAMP_UNIT = "us"
TIMESTAMP_TIMEZONE = "UTC"

_SCHEMA_DESCRIPTOR = {
    "schema_version": 1,
    "timestamp_unit": TIMESTAMP_UNIT,
    "timestamp_timezone": TIMESTAMP_TIMEZONE,
    "fields": [
        "schema_version:int16",
        "observation_id:string",
        "observation_kind:string",
        "venue:string",
        "market_type:string",
        "symbol:string",
        "instrument_id:string",
        "instrument_identity:string",
        "source_channel:string",
        "source_event_key:string",
        "source_sequence:int64?",
        "source_ordinal:int64?",
        "exchange_event_time:timestamp[us,UTC]",
        "received_time:timestamp[us,UTC]?",
        "available_time:timestamp[us,UTC]",
        "timing_provenance:string",
        "latency_sensitive_eligible:bool",
        "availability_rule:string",
        "payload:governed-observation-union-v1",
    ],
}

OBSERVATION_SCHEMA_IDENTITY = semantic_id("microstructure-schema", _SCHEMA_DESCRIPTOR)


def observation_arrow_schema(*, semantic_content_identity: str | None = None) -> pa.Schema:
    level = pa.struct([pa.field("price", pa.float64(), nullable=False), pa.field("size", pa.float64(), nullable=False)])
    update = pa.struct([pa.field("side", pa.string(), nullable=False), pa.field("price", pa.float64(), nullable=False), pa.field("size", pa.float64(), nullable=False)])
    payload = pa.struct(
        [
            pa.field("price", pa.float64()),
            pa.field("size", pa.float64()),
            pa.field("aggressor_side", pa.string()),
            pa.field("trade_id", pa.string()),
            pa.field("bids", pa.list_(level)),
            pa.field("asks", pa.list_(level)),
            pa.field("depth_limit", pa.int32()),
            pa.field("updates", pa.list_(update)),
            pa.field("open_interest", pa.float64()),
            pa.field("unit", pa.string()),
            pa.field("funding_rate", pa.float64()),
            pa.field("funding_interval_seconds", pa.int64()),
            pa.field("next_funding_time", pa.timestamp(TIMESTAMP_UNIT, tz=TIMESTAMP_TIMEZONE)),
            pa.field("side", pa.string()),
            pa.field("reference_type", pa.string()),
        ]
    )
    metadata = {
        b"d2.schema_identity": OBSERVATION_SCHEMA_IDENTITY.encode("ascii"),
        b"d2.timestamp_precision": b"microsecond",
        b"d2.payload_contract": b"normalized-factual-observation-v1",
    }
    if semantic_content_identity is not None:
        metadata[b"d2.semantic_content_identity"] = semantic_content_identity.encode("ascii")
    return pa.schema(
        [
            pa.field("schema_version", pa.int16(), nullable=False),
            pa.field("observation_id", pa.string(), nullable=False),
            pa.field("observation_kind", pa.string(), nullable=False),
            pa.field("venue", pa.string(), nullable=False),
            pa.field("market_type", pa.string(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("instrument_id", pa.string(), nullable=False),
            pa.field("instrument_identity", pa.string(), nullable=False),
            pa.field("source_channel", pa.string(), nullable=False),
            pa.field("source_event_key", pa.string(), nullable=False),
            pa.field("source_sequence", pa.int64()),
            pa.field("source_ordinal", pa.int64()),
            pa.field("exchange_event_time", pa.timestamp(TIMESTAMP_UNIT, tz=TIMESTAMP_TIMEZONE), nullable=False),
            pa.field("received_time", pa.timestamp(TIMESTAMP_UNIT, tz=TIMESTAMP_TIMEZONE)),
            pa.field("available_time", pa.timestamp(TIMESTAMP_UNIT, tz=TIMESTAMP_TIMEZONE), nullable=False),
            pa.field("timing_provenance", pa.string(), nullable=False),
            pa.field("latency_sensitive_eligible", pa.bool_(), nullable=False),
            pa.field("availability_rule", pa.string(), nullable=False),
            pa.field("payload", payload, nullable=False),
        ],
        metadata=metadata,
    )


def canonical_observation_order(observation: ObservationEnvelope) -> tuple[Any, ...]:
    return (
        observation.available_time,
        observation.exchange_event_time,
        observation.received_time or "",
        -1 if observation.source_sequence is None else observation.source_sequence,
        observation.source_event_key,
        observation.observation_id,
    )


def _payload_to_arrow(payload: object) -> dict[str, Any]:
    result: dict[str, Any] = {
        "price": None,
        "size": None,
        "aggressor_side": None,
        "trade_id": None,
        "bids": None,
        "asks": None,
        "depth_limit": None,
        "updates": None,
        "open_interest": None,
        "unit": None,
        "funding_rate": None,
        "funding_interval_seconds": None,
        "next_funding_time": None,
        "side": None,
        "reference_type": None,
    }
    if isinstance(payload, TradePayload):
        result.update(price=payload.price, size=payload.size, aggressor_side=None if payload.aggressor_side is None else payload.aggressor_side.value, trade_id=payload.trade_id)
    elif isinstance(payload, OrderBookSnapshotPayload):
        result.update(bids=[level.to_record() for level in payload.bids], asks=[level.to_record() for level in payload.asks], depth_limit=payload.depth_limit)
    elif isinstance(payload, OrderBookDeltaPayload):
        result.update(updates=[update.to_record() for update in payload.updates])
    elif isinstance(payload, OpenInterestPayload):
        result.update(open_interest=payload.open_interest, unit=payload.unit.value)
    elif isinstance(payload, FundingPayload):
        result.update(
            funding_rate=payload.funding_rate,
            funding_interval_seconds=payload.funding_interval_seconds,
            next_funding_time=None
            if payload.next_funding_time is None
            else utc_datetime(payload.next_funding_time, field="next_funding_time"),
        )
    elif isinstance(payload, LiquidationPayload):
        result.update(side=payload.side.value, price=payload.price, size=payload.size, unit=payload.unit.value)
    elif isinstance(payload, ReferencePricePayload):
        result.update(reference_type=payload.reference_type.value, price=payload.price)
    else:
        raise DiscoveryValidationError("unsupported normalized observation payload")
    return result


def observations_to_table(
    observations: Sequence[ObservationEnvelope] | Iterable[ObservationEnvelope],
    *,
    semantic_content_identity: str | None = None,
) -> pa.Table:
    values = tuple(observations)
    if not values or any(not isinstance(value, ObservationEnvelope) for value in values):
        raise DiscoveryValidationError("Parquet conversion requires normalized observations")
    rows = []
    for observation in sorted(values, key=canonical_observation_order):
        rows.append(
            {
                "schema_version": observation.schema_version,
                "observation_id": observation.observation_id,
                "observation_kind": observation.observation_kind.value,
                "venue": observation.venue.value,
                "market_type": observation.market_type.value,
                "symbol": observation.symbol,
                "instrument_id": observation.instrument_id,
                "instrument_identity": observation.instrument_identity,
                "source_channel": observation.source_channel,
                "source_event_key": observation.source_event_key,
                "source_sequence": observation.source_sequence,
                "source_ordinal": observation.source_ordinal,
                "exchange_event_time": utc_datetime(
                    observation.exchange_event_time, field="exchange_event_time"
                ),
                "received_time": None
                if observation.received_time is None
                else utc_datetime(observation.received_time, field="received_time"),
                "available_time": utc_datetime(
                    observation.available_time, field="available_time"
                ),
                "timing_provenance": observation.timing_provenance.value,
                "latency_sensitive_eligible": observation.latency_sensitive_eligible,
                "availability_rule": observation.availability_rule,
                "payload": _payload_to_arrow(observation.payload),
            }
        )
    return pa.Table.from_pylist(rows, schema=observation_arrow_schema(semantic_content_identity=semantic_content_identity))


def _payload_from_arrow(kind: ObservationKind, payload: Mapping[str, Any]) -> dict[str, Any]:
    if kind is ObservationKind.TRADE:
        return {"price": payload["price"], "size": payload["size"], "aggressor_side": payload["aggressor_side"], "trade_id": payload["trade_id"]}
    if kind is ObservationKind.ORDER_BOOK_SNAPSHOT:
        return {"bids": payload["bids"], "asks": payload["asks"], "depth_limit": payload["depth_limit"]}
    if kind is ObservationKind.ORDER_BOOK_DELTA:
        return {"updates": payload["updates"]}
    if kind is ObservationKind.OPEN_INTEREST:
        return {"open_interest": payload["open_interest"], "unit": payload["unit"]}
    if kind is ObservationKind.FUNDING:
        return {"funding_rate": payload["funding_rate"], "funding_interval_seconds": payload["funding_interval_seconds"], "next_funding_time": payload["next_funding_time"]}
    if kind is ObservationKind.LIQUIDATION:
        return {"side": payload["side"], "price": payload["price"], "size": payload["size"], "unit": payload["unit"]}
    if kind is ObservationKind.REFERENCE_PRICE:
        return {"reference_type": payload["reference_type"], "price": payload["price"]}
    raise DiscoveryValidationError("unsupported observation kind in Arrow table")


def table_to_observations(table: pa.Table) -> tuple[ObservationEnvelope, ...]:
    metadata = table.schema.metadata or {}
    if metadata.get(b"d2.schema_identity", b"").decode("ascii", errors="ignore") != OBSERVATION_SCHEMA_IDENTITY:
        raise DiscoveryValidationError("Parquet table has unknown D2 schema identity")
    result: list[ObservationEnvelope] = []
    for row in table.to_pylist():
        kind = ObservationKind(row["observation_kind"])
        record = {key: value for key, value in row.items() if key != "instrument_identity"}
        record["payload"] = _payload_from_arrow(kind, row["payload"])
        result.append(ObservationEnvelope.from_record(record))
    return tuple(result)
