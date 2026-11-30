from __future__ import annotations

import json
from typing import Any, Iterable, Sequence

import pyarrow as pa

from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import DiscoveryValidationError, utc_datetime

from .facts import OptionObservation


TIMESTAMP_UNIT = "us"
TIMESTAMP_TIMEZONE = "UTC"

_SCHEMA_DESCRIPTOR = {
    "schema_version": 1,
    "timestamp_unit": TIMESTAMP_UNIT,
    "timestamp_timezone": TIMESTAMP_TIMEZONE,
    "fields": [
        "schema_version:int16", "observation_id:string", "observation_kind:string",
        "venue:string", "market_type:string", "symbol:string", "instrument_id:string",
        "instrument_identity:string", "source_transport:string", "source_channel:string",
        "source_event_key:string", "exchange_event_time:timestamp[us,UTC]",
        "received_time:timestamp[us,UTC]?", "available_time:timestamp[us,UTC]",
        "timing_provenance:string", "latency_sensitive_eligible:bool",
        "availability_rule:string", "payload_canonical_json:normalized-option-payload-union-v1",
    ],
}

OPTION_OBSERVATION_SCHEMA_IDENTITY = semantic_id("microstructure-schema", _SCHEMA_DESCRIPTOR)


def option_arrow_schema(*, semantic_content_identity: str | None = None) -> pa.Schema:
    metadata = {
        b"d2.schema_identity": OPTION_OBSERVATION_SCHEMA_IDENTITY.encode("ascii"),
        b"d2.timestamp_precision": b"microsecond",
        b"d2.semantic_family": b"normalized-option-factual-observation-v1",
        b"d4.payload_contract": b"normalized-option-payload-union-v1",
    }
    if semantic_content_identity is not None:
        metadata[b"d2.semantic_content_identity"] = semantic_content_identity.encode("ascii")
    return pa.schema([
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("observation_id", pa.string(), nullable=False),
        pa.field("observation_kind", pa.string(), nullable=False),
        pa.field("venue", pa.string(), nullable=False),
        pa.field("market_type", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("instrument_id", pa.string(), nullable=False),
        pa.field("instrument_identity", pa.string(), nullable=False),
        pa.field("source_transport", pa.string(), nullable=False),
        pa.field("source_channel", pa.string(), nullable=False),
        pa.field("source_event_key", pa.string(), nullable=False),
        pa.field("exchange_event_time", pa.timestamp(TIMESTAMP_UNIT, tz=TIMESTAMP_TIMEZONE), nullable=False),
        pa.field("received_time", pa.timestamp(TIMESTAMP_UNIT, tz=TIMESTAMP_TIMEZONE)),
        pa.field("available_time", pa.timestamp(TIMESTAMP_UNIT, tz=TIMESTAMP_TIMEZONE), nullable=False),
        pa.field("timing_provenance", pa.string(), nullable=False),
        pa.field("latency_sensitive_eligible", pa.bool_(), nullable=False),
        pa.field("availability_rule", pa.string(), nullable=False),
        pa.field("payload_canonical_json", pa.string(), nullable=False),
    ], metadata=metadata)


def canonical_option_order(value: OptionObservation) -> tuple[Any, ...]:
    return (
        value.available_time, value.exchange_event_time, value.received_time or "",
        value.observation_kind.value, value.instrument_id, value.source_event_key,
        value.observation_id,
    )


def options_to_table(
    observations: Sequence[OptionObservation] | Iterable[OptionObservation],
    *,
    semantic_content_identity: str,
) -> pa.Table:
    values = tuple(observations)
    if not values or any(not isinstance(value, OptionObservation) for value in values):
        raise DiscoveryValidationError("option Parquet conversion requires normalized option observations")
    rows = []
    for value in sorted(values, key=canonical_option_order):
        rows.append({
            "schema_version": value.schema_version,
            "observation_id": value.observation_id,
            "observation_kind": value.observation_kind.value,
            "venue": value.venue.value,
            "market_type": value.market_type.value,
            "symbol": value.symbol,
            "instrument_id": value.instrument_id,
            "instrument_identity": value.instrument_identity,
            "source_transport": value.source_transport,
            "source_channel": value.source_channel,
            "source_event_key": value.source_event_key,
            "exchange_event_time": utc_datetime(value.exchange_event_time, field="exchange_event_time"),
            "received_time": None if value.received_time is None else utc_datetime(value.received_time, field="received_time"),
            "available_time": utc_datetime(value.available_time, field="available_time"),
            "timing_provenance": value.timing_provenance.value,
            "latency_sensitive_eligible": value.latency_sensitive_eligible,
            "availability_rule": value.availability_rule,
            "payload_canonical_json": canonical_json_bytes(value.payload.to_record()).decode("utf-8"),
        })
    return pa.Table.from_pylist(rows, schema=option_arrow_schema(semantic_content_identity=semantic_content_identity))


def table_to_options(table: pa.Table) -> tuple[OptionObservation, ...]:
    metadata = table.schema.metadata or {}
    if metadata.get(b"d2.schema_identity", b"").decode("ascii", errors="ignore") != OPTION_OBSERVATION_SCHEMA_IDENTITY:
        raise DiscoveryValidationError("Parquet table has unknown option schema identity")
    result: list[OptionObservation] = []
    for row in table.to_pylist():
        try:
            payload = json.loads(row.pop("payload_canonical_json"))
        except (TypeError, json.JSONDecodeError) as exc:
            raise DiscoveryValidationError("option Parquet payload is not canonical JSON") from exc
        row.pop("instrument_identity")
        row["payload"] = payload
        result.append(OptionObservation.from_record(row))
    return tuple(result)
