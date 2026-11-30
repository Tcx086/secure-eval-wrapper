"""Frozen old/new differential audit, including legacy partial-file accounting."""
from datetime import datetime, timezone
from pathlib import Path
import random
import struct

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from backtest.discovery.data.microstructure_trade_audit import audit_trades, _validated_columns
from backtest.discovery.data.schema import observation_arrow_schema, observations_to_table
from backtest.discovery.data.models import FundingPayload, TradePayload
from backtest.tests.reference_trade_audit import audit_trades as old_audit
from backtest.tests.test_microstructure_data import make_observation


def valid_row():
    return observations_to_table([make_observation(venue="BINANCE", symbol="BTCUSDT")]).to_pylist()[0]


def write(root, rows, name="a.parquet", metadata=None, schema=None):
    schema = schema or observation_arrow_schema()
    for index, field in enumerate(schema):
        if not field.nullable and any(row.get(field.name) is None for row in rows):
            schema = schema.set(index, field.with_nullable(True))
    provenance = {**(schema.metadata or {}), b"d2.producer_release_identity": b"fixture", b"d2.source": b"websocket"}
    if metadata is not None:
        provenance.update(metadata)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema.with_metadata(provenance)), root / name)


def equivalent(root, batch=16384):
    old, new = old_audit(root), audit_trades(root, batch_size=batch)
    assert new == old
    return new


@pytest.mark.parametrize("field,value", [
    ("source_event_key", None), ("source_event_key", ""), ("source_event_key", "\x1c\x85\u200a"),
    ("observation_kind", "FUNDING"), ("observation_kind", "unknown"),
    ("market_type", "SPOT"), ("venue", "FIXTURE"), ("venue", "unknown"), ("symbol", "SOLUSDT"),
    ("schema_version", 2), ("instrument_id", " "), ("source_channel", None), ("availability_rule", ""),
    ("source_sequence", -1), ("source_ordinal", -1), ("exchange_event_time", None), ("available_time", None),
    ("received_time", None), ("latency_sensitive_eligible", False), ("latency_sensitive_eligible", None),
    ("timing_provenance", "REST_HISTORICAL"), ("timing_provenance", "unknown"),
    ("observation_id", "observation:" + "0" * 64), ("observation_id", "bogus"),
    ("payload.price", 0), ("payload.price", float("nan")), ("payload.size", float("inf")),
    ("payload.size", -1), ("payload.aggressor_side", "unknown"), ("payload.trade_id", " "), ("payload", None),
    ("available_time", datetime(2025, 1, 1, tzinfo=timezone.utc)),
])
def test_invalid_fields_preserve_old_accounting(tmp_path, field, value):
    base = valid_row()
    rows = [{**base, "source_event_key": str(i), "observation_id": ""} for i in range(1105)]
    if "." in field:
        parent, child = field.split(".")
        rows[1004][parent] = {**rows[1004][parent], child: value}
    else:
        rows[1004][field] = value
    write(tmp_path, rows)
    result = equivalent(tmp_path)
    assert result["invalid_files"] == 1
    assert result["rows"] in (1000, 1004)


@pytest.mark.parametrize("metadata", [
    {b"d2.producer_release_identity": b""}, {b"d2.source": b"rest"},
    {b"d2.schema_identity": b"wrong"},
])
def test_metadata(tmp_path, metadata):
    write(tmp_path, [valid_row()], metadata=metadata)
    assert equivalent(tmp_path)["invalid_files"] == 1


def test_exact_duplicates_and_distinct_lanes(tmp_path):
    rows = []
    for venue in ("BINANCE", "OKX", "BYBIT"):
        for symbol in ("BTCUSDT", "ETHUSDT"):
            rows.append({**valid_row(), "venue": venue, "symbol": symbol, "instrument_id": symbol, "observation_id": ""})
    write(tmp_path, rows)
    assert equivalent(tmp_path)["result"] == "PASS"
    write(tmp_path, [rows[0], rows[0]], "b.parquet")
    report = equivalent(tmp_path, 4096)
    assert report["duplicate_native_identities"] == 2
    assert len(report["rows_by_lane"]) == 6


@pytest.mark.parametrize("change", ["missing", "extra", "malformed", "empty", "wrong-type", "missing-optional", "missing-ignored"])
def test_schema_and_empty_files(tmp_path, change):
    schema = observation_arrow_schema()
    rows = [valid_row()]
    if change == "malformed":
        (tmp_path / "a.parquet").write_bytes(b"not parquet")
    else:
        if change == "missing":
            schema = schema.remove(schema.get_field_index("source_event_key"))
        if change == "missing-optional":
            schema = schema.remove(schema.get_field_index("source_sequence"))
        if change == "missing-ignored":
            schema = schema.remove(schema.get_field_index("instrument_identity"))
        if change == "extra":
            schema = schema.append(pa.field("raw_json", pa.string()))
        if change == "wrong-type":
            schema = schema.set(schema.get_field_index("schema_version"), pa.field("schema_version", pa.string()))
            rows[0]["schema_version"] = "1"
        write(tmp_path, [] if change == "empty" else rows, schema=schema)
    equivalent(tmp_path)


@pytest.mark.parametrize("change", ["uppercase-digest", "ignored-instrument", "unicode", "historical", "synthetic", "null-id", "year-one"])
def test_valid_fast_path_matches_contract(tmp_path, change):
    row = valid_row()
    if change == "uppercase-digest":
        row["observation_id"] = "observation:" + row["observation_id"].split(":")[1].upper()
    elif change == "ignored-instrument":
        row["instrument_identity"] = "ignored by original Arrow converter"
    else:
        row["observation_id"] = None if change == "null-id" else ""
        if change == "unicode":
            row["instrument_id"] = 'a"\\\u00e9\n'
            row["payload"]["trade_id"] = "\x1cA\x1f"
        elif change == "historical":
            row.update(timing_provenance="EXCHANGE_ARCHIVE", latency_sensitive_eligible=False, received_time=None)
        elif change == "synthetic":
            row.update(timing_provenance="SYNTHETIC_TEST", latency_sensitive_eligible=False, received_time=None)
        elif change == "year-one":
            row["exchange_event_time"] = datetime(1, 1, 1, tzinfo=timezone.utc)
    write(tmp_path, [row])
    parquet = pq.ParquetFile(tmp_path / "a.parquet")
    _validated_columns(next(parquet.iter_batches()))
    assert equivalent(tmp_path)["result"] == "PASS"


def test_file_rollback_keeps_previous_file_duplicates(tmp_path):
    row = valid_row()
    write(tmp_path, [row])
    rows = [row] * 18000 + [{**row, "source_event_key": ""}]
    write(tmp_path, rows, "b.parquet")
    write(tmp_path, [row], "c.parquet")
    report = equivalent(tmp_path)
    assert report["rows"] == 18002
    assert report["duplicate_native_identities"] == 18001


def test_valid_nontrade_and_symbol_not_in_native_key(tmp_path):
    funding = make_observation(venue="BINANCE", symbol="BTCUSDT", observation_kind="FUNDING", payload=FundingPayload(.001))
    write(tmp_path, observations_to_table([funding]).to_pylist())
    assert "invalid trade identity" in equivalent(tmp_path)["errors"][0]
    row = {**valid_row(), "observation_id": ""}
    write(tmp_path, [row, {**row, "symbol": "ETHUSDT"}])
    assert equivalent(tmp_path)["duplicate_native_identities"] == 1


def test_missing_metadata_and_empty_dataset(tmp_path):
    assert equivalent(tmp_path)["result"] == "FAIL"
    pq.write_table(pa.Table.from_pylist([valid_row()], schema=observation_arrow_schema()), tmp_path / "a.parquet")
    assert equivalent(tmp_path)["invalid_files"] == 1


def test_invalid_utf8_in_discarded_instrument_identity(tmp_path):
    write(tmp_path, [valid_row()])
    table = pq.ParquetFile(tmp_path / "a.parquet").read()
    invalid = pa.Array.from_buffers(pa.string(), 1, [None, pa.py_buffer(struct.pack("<ii", 0, 1)), pa.py_buffer(b"\xff")])
    index = table.schema.get_field_index("instrument_identity")
    table = table.set_column(index, table.schema.field(index), invalid)
    pq.write_table(table, tmp_path / "a.parquet")
    assert equivalent(tmp_path)["invalid_files"] == 1


def test_seeded_canonical_hash_equivalence(tmp_path):
    randomizer = random.Random(43)
    observations = []
    for i in range(300):
        observations.append(make_observation(
            venue=randomizer.choice(["BINANCE", "OKX", "BYBIT"]), symbol=randomizer.choice(["BTCUSDT", "ETHUSDT"]),
            source_event_key=f"native-{i}", instrument_id=randomizer.choice(["A", "BTC-USDT-SWAP", 'unicode-\u00e9-\"-\\']),
            source_sequence=randomizer.choice([None, 0, 2**63-1]), source_ordinal=randomizer.choice([None, 0, 19]),
            payload=TradePayload(price=10.0**randomizer.randint(-250, 250), size=randomizer.random() + 1e-10,
                                 aggressor_side=randomizer.choice([None, "BUY", "SELL"]), trade_id=randomizer.choice([None, "id", "\u00e9\n"]))
        ))
    write(tmp_path, observations_to_table(observations).to_pylist())
    parquet = pq.ParquetFile(tmp_path / "a.parquet")
    _validated_columns(next(parquet.iter_batches()))
    assert equivalent(tmp_path)["result"] == "PASS"


def test_duplicate_separated_by_two_million_rows(tmp_path):
    row = {**valid_row(), "observation_id": "", "source_event_key": "first"}
    write(tmp_path, [row])
    schema = pq.ParquetFile(tmp_path / "a.parquet").schema_arrow
    with pq.ParquetWriter(tmp_path / "b.parquet", schema) as writer:
        for start in range(0, 2_000_000, 16384):
            count = min(16384, 2_000_000 - start)
            columns = [pa.array([row[field.name]] * count, type=field.type) for field in schema]
            index = schema.get_field_index("source_event_key")
            columns[index] = pa.array([str(i) for i in range(start, start + count)])
            writer.write_table(pa.Table.from_arrays(columns, schema=schema))
    write(tmp_path, [row], "c.parquet")
    report = equivalent(tmp_path)
    assert report["rows"] == 2_000_002
    assert report["duplicate_native_identities"] == 1
