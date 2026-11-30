"""Final audit of the existing raw trade dataset; no capture-time joins or dedup."""
from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
import hashlib
from collections import Counter
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .identity import instrument_identity
from .schema import OBSERVATION_SCHEMA_IDENTITY, observation_arrow_schema, table_to_observations


AUDIT_BATCH_SIZE = 16384
_SCHEMA = observation_arrow_schema()
_TRADE_FIELDS = ("price", "size", "aggressor_side", "trade_id")
# Exactly the characters Python str.strip treats as whitespace.
_NONSPACE = "[^\\x09-\\x0d\\x1c-\\x20\\x85\\xa0\\x{1680}\\x{2000}-\\x{200a}\\x{2028}\\x{2029}\\x{202f}\\x{205f}\\x{3000}]"


@lru_cache(maxsize=256)
def _instrument(venue, market, symbol, native):
    return instrument_identity(venue=venue, market_type=market, symbol=symbol, instrument_id=native)


def _validated_columns(batch):
    """Fast acceptance only; any uncertainty replays the original file validator."""
    batch.validate(full=True)  # Includes UTF-8 in fields decoded, then discarded, by the old converter.
    columns = dict(zip(batch.schema.names, batch.columns))
    columns.pop("instrument_identity", None)  # The original Arrow converter discards this field.
    def require(mask):
        if not pc.all(pc.fill_null(mask, False)).as_py():
            raise ValueError("legacy validation required")
    def allowed(name, values):
        require(pc.is_in(columns[name], value_set=pa.array(values)))
    allowed("schema_version", [1])
    allowed("observation_kind", ["TRADE"])
    allowed("venue", ["BINANCE", "OKX", "BYBIT"])
    allowed("market_type", ["PERPETUAL"])
    allowed("symbol", ["BTCUSDT", "ETHUSDT"])
    for name in ("instrument_id", "source_channel", "source_event_key", "availability_rule"):
        require(pc.match_substring_regex(columns[name], _NONSPACE))
    for name in ("source_sequence", "source_ordinal"):
        require(pc.fill_null(pc.greater_equal(columns[name], 0), True))
    for name in ("exchange_event_time", "available_time", "received_time"):
        values = pc.cast(columns[name], pa.int64())
        valid = pc.and_(pc.greater_equal(values, -62135596800000000), pc.less_equal(values, 253402300799999999))
        require(pc.fill_null(valid, name == "received_time"))
    allowed("timing_provenance", ["OBSERVED_LIVE", "EXCHANGE_ARCHIVE", "REST_HISTORICAL", "SYNTHETIC_TEST"])
    eligible = columns["latency_sensitive_eligible"]
    require(pc.is_valid(eligible))
    live = pc.equal(columns["timing_provenance"], "OBSERVED_LIVE")
    historical = pc.is_in(columns["timing_provenance"], value_set=pa.array(["EXCHANGE_ARCHIVE", "REST_HISTORICAL"]))
    require(pc.or_(pc.invert(live), eligible))
    require(pc.or_(pc.invert(historical), pc.invert(eligible)))
    require(pc.or_(pc.invert(pc.or_(live, eligible)), pc.is_valid(columns["received_time"])))
    require(pc.fill_null(pc.greater_equal(columns["available_time"], columns["received_time"]), True))
    payload = columns.pop("payload")
    require(pc.is_valid(payload))
    for field in payload.type:
        if field.name not in _TRADE_FIELDS and payload.field(field.name).null_count != len(payload):
            raise ValueError("legacy validation required")
    for name in ("price", "size"):
        values = payload.field(name)
        require(pc.and_(pc.is_finite(values), pc.greater(values, 0)))
    side = payload.field("aggressor_side")
    require(pc.or_(pc.is_null(side), pc.is_in(side, value_set=pa.array(["BUY", "SELL"]))))
    require(pc.fill_null(pc.match_substring_regex(payload.field("trade_id"), _NONSPACE), True))
    # Schema gate guarantees UTC microseconds; avoid per-value pytz conversion.
    for name in ("exchange_event_time", "received_time", "available_time"):
        timestamp = pc.cast(pc.cast(columns[name], pa.timestamp("us")), pa.string())
        columns[name] = pc.binary_join_element_wise(pc.replace_substring(timestamp, pattern=" ", replacement="T"), "Z", "")
    values = {name: column.to_pylist() for name, column in columns.items()}
    payloads = zip(*(payload.field(name).to_pylist() for name in _TRADE_FIELDS))
    names = list(values)
    for items, trade in zip(zip(*(values[name] for name in names)), payloads):
        record = dict(zip(names, items))
        supplied = record.pop("observation_id")
        record["instrument_identity"] = _instrument(record["venue"], record["market_type"], record["symbol"], record["instrument_id"])
        record["payload"] = dict(zip(_TRADE_FIELDS, trade))
        # Arrow types and the checks above prove this is the canonical JSON domain.
        # Keep stdlib float formatting, Unicode, sorted keys and all semantic fields.
        encoded = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        expected = "observation:" + hashlib.sha256(encoded).hexdigest()
        if supplied and (not supplied.startswith("observation:") or supplied.lower() != expected):
            raise ValueError("legacy validation required")
    return values


def _legacy_file(parquet, identities, lanes):
    """Preserve 1,000-row validation atomicity and exact legacy failure messages."""
    rows = duplicates = 0
    try:
        for batch in parquet.iter_batches(batch_size=1000):
            observations = table_to_observations(pa.Table.from_batches([batch], schema=parquet.schema_arrow))
            for observation in observations:
                venue = observation.venue.value.lower()
                if venue not in {"binance", "okx", "bybit"} or observation.market_type.value != "PERPETUAL" or observation.symbol not in {"BTCUSDT", "ETHUSDT"}:
                    raise ValueError("unexpected combined trade lane")
                if observation.observation_kind.value != "TRADE" or not observation.source_event_key:
                    raise ValueError("invalid trade identity")
                try:
                    identities.execute("INSERT INTO identities VALUES (?, ?, ?, ?)", (venue, "perp", observation.instrument_id, observation.source_event_key))
                except sqlite3.IntegrityError:
                    duplicates += 1
                lanes[f"{venue}|perp|{observation.symbol}|TRADE"] += 1
                rows += 1
    except Exception as error:
        return rows, duplicates, error
    return rows, duplicates, None


def audit_trades(root: Path, *, batch_size: int = AUDIT_BATCH_SIZE) -> dict:
    if type(batch_size) is not int or not 1 <= batch_size <= 65536:
        raise ValueError("audit batch_size must be between 1 and 65536")
    rows = duplicates = invalid = 0
    lanes: Counter[str] = Counter()
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="trade-audit-") as scratch:
        with closing(sqlite3.connect(str(Path(scratch) / "identities.sqlite"))) as identities:
            identities.execute("PRAGMA cache_size=-16384")
            identities.execute("PRAGMA temp_store=FILE")
            identities.execute("PRAGMA mmap_size=0")
            identities.execute("CREATE TABLE identities (venue TEXT, market TEXT, instrument TEXT, native_id TEXT, PRIMARY KEY (venue, market, instrument, native_id)) WITHOUT ROWID")
            identities.execute("BEGIN")
            for file in sorted(root.rglob("*.parquet")):
                parquet = None
                try:
                    parquet = pq.ParquetFile(file)
                    metadata = parquet.schema_arrow.metadata or {}
                    if not metadata.get(b"d2.producer_release_identity") or metadata.get(b"d2.source") != b"websocket":
                        raise ValueError("missing authoritative producer/source provenance")
                    identities.execute("SAVEPOINT audit_file")
                    previous = rows, duplicates, lanes.copy()
                    try:
                        if not parquet.schema_arrow.equals(_SCHEMA, check_metadata=False) or metadata.get(b"d2.schema_identity") != OBSERVATION_SCHEMA_IDENTITY.encode("ascii"):
                            raise ValueError("legacy validation required")
                        # Decode all pages to preserve unreadable-file detection, but
                        # never materialize irrelevant union payloads as Python objects.
                        for batch in parquet.iter_batches(batch_size=batch_size):
                            values = _validated_columns(batch)
                            venues = [venue.lower() for venue in values["venue"]]
                            before = identities.total_changes
                            identities.executemany("INSERT OR IGNORE INTO identities VALUES (?, 'perp', ?, ?)", zip(venues, values["instrument_id"], values["source_event_key"]))
                            duplicates += batch.num_rows - (identities.total_changes - before)
                            lanes.update(f"{venue}|perp|{symbol}|TRADE" for venue, symbol in zip(venues, values["symbol"]))
                            rows += batch.num_rows
                    except Exception:
                        identities.execute("ROLLBACK TO audit_file")
                        rows, duplicates, lanes = previous
                        added, repeated, error = _legacy_file(parquet, identities, lanes)
                        rows += added
                        duplicates += repeated
                        if error is not None:
                            raise error
                    finally:
                        identities.execute("RELEASE audit_file")
                except Exception as error:
                    invalid += 1
                    errors.append(f"{file}: {error}")
                finally:
                    if parquet is not None:
                        parquet.close()
    return {"result": "PASS" if rows and not duplicates and not invalid else "FAIL", "rows": rows,
            "duplicate_native_identities": duplicates, "invalid_files": invalid, "rows_by_lane": dict(lanes),
            "decimal_exactness_gap": True, "duplicate_policy": "retain_receptions_fail_readiness_if_nonzero", "errors": errors}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    print(json.dumps(audit_trades(parser.parse_args().root)))
