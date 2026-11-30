from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

from backtest.discovery.data import continuous_trade_spool as continuous
from backtest.discovery.data import landing
from backtest.discovery.data.catalog import LandingCatalog
from backtest.discovery.identity import canonical_json_bytes, semantic_id


def _timed(timings: dict[str, float], name: str, function):
    def wrapper(*args, **kwargs):
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            timings[name] += (time.perf_counter() - started) * 1_000

    return wrapper


def _write_batch(source: Path, target: Path, rows: int) -> None:
    document = json.loads(source.read_text(encoding="utf-8"))
    seeds = document["records"]
    records = []
    for ordinal in range(rows):
        record = dict(seeds[ordinal % len(seeds)])
        record["source_event_key"] = f"{record['source_event_key']}:throughput-benchmark:{ordinal}"
        if "source_sequence" in record:
            record["source_sequence"] = ordinal
        if "source_ordinal" in record:
            record["source_ordinal"] = ordinal
        records.append(record)
    payload = {
        "schema_version": continuous.SPOOL_SCHEMA_VERSION,
        "producer_release_identity": document["producer_release_identity"],
        "runtime_release_identity": document["runtime_release_identity"],
        "row_count": rows,
        "records_sha256": hashlib.sha256(canonical_json_bytes(records)).hexdigest(),
    }
    output = {
        "schema_version": continuous.SPOOL_SCHEMA_VERSION,
        "batch_id": semantic_id("spool-batch", payload),
        "created_at_utc": document["created_at_utc"],
        "runtime_instance_id": "runtime-instance:throughput-benchmark",
        "producer_release_identity": payload["producer_release_identity"],
        "runtime_release_identity": payload["runtime_release_identity"],
        "row_count": rows,
        "source_coverage": sorted({
            f"{record['venue']}|{record['market_type']}|{record['symbol']}|TRADE"
            for record in records
        }),
        "records": records,
    }
    target.write_bytes(canonical_json_bytes(output) + b"\n")


def benchmark(source: Path, rows: int) -> dict[str, float | int]:
    timings: dict[str, float] = defaultdict(float)
    with tempfile.TemporaryDirectory(prefix=f"d2-landing-{rows}-") as directory:
        root = Path(directory)
        spool_path = root / "spool.json"
        _write_batch(source, spool_path, rows)
        catalog_path = root / "catalog.duckdb"
        landing_root = root / "landing"
        original_classify = LandingCatalog.classify_existing_receptions
        original_register = LandingCatalog.register_landing
        original_write = landing.pq.write_table
        original_read = landing.pq.read_table
        with (
            patch.object(LandingCatalog, "classify_existing_receptions", _timed(timings, "classification", original_classify)),
            patch.object(LandingCatalog, "register_landing", _timed(timings, "catalog", original_register)),
            patch.object(landing.pq, "write_table", _timed(timings, "parquet_write", original_write)),
            patch.object(landing.pq, "read_table", _timed(timings, "parquet_readback", original_read)),
        ):
            total_started = time.perf_counter()
            validation_started = time.perf_counter()
            spool = continuous.read_continuous_spool(spool_path)
            timings["validation"] += (time.perf_counter() - validation_started) * 1_000
            result = continuous.land_continuous_spool(
                spool,
                landing_root=landing_root,
                catalog_path=catalog_path,
                landed_at_utc="2026-08-16T22:00:00.000Z",
            )
            LandingCatalog(catalog_path).quality_report_for_batch(result.landing_batch_id)
            total_ms = (time.perf_counter() - total_started) * 1_000
        duckdb_ms = timings["classification"] + timings["catalog"]
        known_ms = duckdb_ms + timings["parquet_write"] + timings["parquet_readback"] + timings["duplicate_parquet_read"]
        return {
            "rows": rows,
            "files": len(result.files),
            "elapsed_ms": round(total_ms, 3),
            "rows_per_second": round(rows * 1_000 / total_ms, 3),
            "validation_dedup_ms": round(max(0.0, total_ms - known_ms), 3),
            "duckdb_classification_catalog_ms": round(duckdb_ms, 3),
            "parquet_write_ms": round(timings["parquet_write"], 3),
            "parquet_readback_ms": round(timings["parquet_readback"], 3),
            "duplicate_parquet_read_ms": round(timings["duplicate_parquet_read"], 3),
        }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--rows", type=int, nargs="+", default=[5_000, 50_000])
    args = parser.parse_args()
    for rows in args.rows:
        print(json.dumps(benchmark(args.source, rows), sort_keys=True))


if __name__ == "__main__":
    main()
