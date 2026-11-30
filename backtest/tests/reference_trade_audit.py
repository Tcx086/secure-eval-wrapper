"""Final audit of the existing raw trade dataset; no capture-time joins or dedup."""
from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

import pyarrow.parquet as pq

from backtest.discovery.data.schema import table_to_observations


def audit_trades(root: Path) -> dict:
    rows = duplicates = invalid = 0
    lanes: Counter[str] = Counter()
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="trade-audit-") as scratch:
        with closing(sqlite3.connect(str(Path(scratch) / "identities.sqlite"))) as identities:
            identities.execute("CREATE TABLE identities (venue TEXT, market TEXT, instrument TEXT, native_id TEXT, PRIMARY KEY (venue, market, instrument, native_id)) WITHOUT ROWID")
            for file in sorted(root.rglob("*.parquet")):
                try:
                    parquet = pq.ParquetFile(file)
                    metadata = parquet.schema_arrow.metadata or {}
                    if not metadata.get(b"d2.producer_release_identity") or metadata.get(b"d2.source") != b"websocket":
                        raise ValueError("missing authoritative producer/source provenance")
                    for batch in parquet.iter_batches(batch_size=1000):
                        import pyarrow as pa
                        observations = table_to_observations(pa.Table.from_batches([batch], schema=parquet.schema_arrow))
                        for observation in observations:
                            venue = observation.venue.value.lower()
                            if venue not in {"binance", "okx", "bybit"} or observation.market_type.value != "PERPETUAL" or observation.symbol not in {"BTCUSDT", "ETHUSDT"}:
                                raise ValueError("unexpected combined trade lane")
                            if observation.observation_kind.value != "TRADE" or not observation.source_event_key:
                                raise ValueError("invalid trade identity")
                            key = (venue, "perp", observation.instrument_id, observation.source_event_key)
                            try:
                                identities.execute("INSERT INTO identities VALUES (?, ?, ?, ?)", key)
                            except sqlite3.IntegrityError:
                                duplicates += 1
                            lanes[f"{venue}|perp|{observation.symbol}|TRADE"] += 1
                            rows += 1
                except Exception as error:
                    invalid += 1
                    errors.append(f"{file}: {error}")
    return {"result": "PASS" if rows and not duplicates and not invalid else "FAIL", "rows": rows,
            "duplicate_native_identities": duplicates, "invalid_files": invalid, "rows_by_lane": dict(lanes),
            "decimal_exactness_gap": True, "duplicate_policy": "retain_receptions_fail_readiness_if_nonzero", "errors": errors}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    print(json.dumps(audit_trades(parser.parse_args().root)))
