from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

from backtest.discovery.data.continuous_trade_spool import (
    EVENT_SCHEMA_VERSION,
    SPOOL_SCHEMA_VERSION,
    land_continuous_spool_v2,
    read_continuous_spool,
)
from backtest.discovery.data.sharded_catalog import ShardedLandingCatalog
from backtest.discovery.identity import canonical_json_bytes, semantic_id


VENUES = ("binance", "hyperliquid", "okx", "bybit", "bitget", "deribit")


def _utc(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _write_spool(path: Path, rows: int) -> None:
    base = datetime(2026, 8, 20, 6, tzinfo=timezone.utc)
    records = []
    for ordinal in range(rows):
        venue = VENUES[ordinal % len(VENUES)]
        exchange = base + timedelta(microseconds=ordinal)
        records.append(
            {
                "schema_version": EVENT_SCHEMA_VERSION,
                "venue": venue,
                "market_type": "perp",
                "symbol": "BTCUSDT",
                "instrument_id": "BTC-PERPETUAL" if venue == "deribit" else "BTCUSDT",
                "source": "websocket",
                "source_channel": "trades",
                "source_event_key": f"storage-v2-{ordinal}",
                "source_sequence": ordinal // len(VENUES),
                "source_ordinal": ordinal,
                "exchange_event_time": _utc(exchange),
                "received_time": _utc(exchange + timedelta(milliseconds=10)),
                "available_time": _utc(exchange + timedelta(milliseconds=11)),
                "timing_provenance": "OBSERVED_LIVE",
                "side": "buy" if ordinal % 2 == 0 else "sell",
                "price": 60_000 + ordinal % 100,
                "size": 1,
            }
        )
    records_bytes = canonical_json_bytes(records)
    payload = {
        "schema_version": SPOOL_SCHEMA_VERSION,
        "producer_release_identity": "workstation-release:storage-v2-benchmark",
        "runtime_release_identity": "runtime-release:storage-v2-benchmark",
        "row_count": rows,
        "records_sha256": hashlib.sha256(records_bytes).hexdigest(),
    }
    document = {
        "schema_version": SPOOL_SCHEMA_VERSION,
        "batch_id": semantic_id("spool-batch", payload),
        "created_at_utc": "2026-08-20T06:01:00Z",
        "runtime_instance_id": "runtime-instance:storage-v2-benchmark",
        "producer_release_identity": payload["producer_release_identity"],
        "runtime_release_identity": payload["runtime_release_identity"],
        "row_count": rows,
        "source_coverage": [f"{venue}|perp|BTCUSDT|TRADE" for venue in sorted(VENUES)],
        "records": records,
    }
    path.write_bytes(canonical_json_bytes(document) + b"\n")


def benchmark_landing(
    rows: int,
    work_dir: Path,
    *,
    identity_partitions: int = 16,
) -> dict[str, float | int | str]:
    with tempfile.TemporaryDirectory(prefix="storage-v2-landing-", dir=work_dir) as directory:
        root = Path(directory)
        spool_path = root / "spool.json"
        _write_spool(spool_path, rows)
        started = time.perf_counter()
        validation_started = time.perf_counter()
        spool = read_continuous_spool(spool_path)
        validation_ms = (time.perf_counter() - validation_started) * 1_000
        landing_started = time.perf_counter()
        result = land_continuous_spool_v2(
            spool,
            landing_root=root / "landing",
            catalog_root=root / "catalog",
            landed_at_utc="2026-08-20T06:01:01Z",
            identity_partitions=identity_partitions,
        )
        landing_ms = (time.perf_counter() - landing_started) * 1_000
        complete_ms = (time.perf_counter() - started) * 1_000
        catalog = ShardedLandingCatalog(
            root / "catalog",
            landing_root=root / "landing",
            identity_partitions=identity_partitions,
        )
        catalog.quality_report_for_batch(result.landing_batch_id)
        return {
            "benchmark": "complete_storage_v2_landing",
            "rows": rows,
            "files": len(result.files),
            "validation_ms": round(validation_ms, 3),
            "landing_ms": round(landing_ms, 3),
            "complete_ms": round(complete_ms, 3),
            "rows_per_second": round(rows * 1_000 / complete_ms, 3),
            "journal_state": catalog.journal_state(result.landing_batch_id),
            "identity_partitions": identity_partitions,
        }


@dataclass(frozen=True)
class IdentityProbe:
    source_identity: str
    observation_id: str
    immutable_market_semantic_fingerprint: str


def _identity_hex_sql(value: str = "i") -> str:
    return (
        f"printf('%016x%016x%016x%016x', hash({value}), hash({value} + 1), "
        f"hash({value} + 2), hash({value} + 3))"
    )


def _probe_latency(catalog: ShardedLandingCatalog, count: int = 50_000) -> tuple[float, float]:
    missing = [
        IdentityProbe(
            f"source-event:{(1 << 255) + ordinal:064x}",
            f"observation:{(1 << 255) + ordinal:064x}",
            f"{ordinal:064x}",
        )
        for ordinal in range(count)
    ]
    started = time.perf_counter()
    classifications = catalog.classify_existing_receptions(missing)
    miss_ms = (time.perf_counter() - started) * 1_000
    if any(value is not None for value in classifications):
        raise RuntimeError("missing identity probe unexpectedly matched")
    rows = []
    for path in catalog.identity_paths:
        with duckdb.connect(str(path), read_only=True) as connection:
            rows.extend(
                connection.execute(
                    """
                    SELECT source_identity, observation_id, immutable_market_semantic_fingerprint
                    FROM event_identities LIMIT ?
                    """,
                    [count - len(rows)],
                ).fetchall()
            )
        if len(rows) == count:
            break
    existing = [IdentityProbe(*value) for value in rows]
    started = time.perf_counter()
    classifications = catalog.classify_existing_receptions(existing)
    hit_ms = (time.perf_counter() - started) * 1_000
    if any(value != "DUPLICATE_IDENTICAL_RECEPTION" for value in classifications):
        raise RuntimeError("existing identity probe was not classified as duplicate")
    return miss_ms, hit_ms


def benchmark_identity(counts: list[int], work_dir: Path, chunk_rows: int) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="storage-v2-identity-", dir=work_dir) as directory:
        catalog = ShardedLandingCatalog(Path(directory) / "catalog", identity_partitions=1)
        measurements = []
        inserted = 0
        total_started = time.perf_counter()
        digest = _identity_hex_sql()
        for target in counts:
            if target <= inserted:
                raise ValueError("identity counts must be strictly increasing")
            with duckdb.connect(str(catalog.identity_path)) as connection:
                connection.execute("SET enable_progress_bar = false")
                while inserted < target:
                    stop = min(target, inserted + chunk_rows)
                    connection.execute(
                        f"""
                        INSERT INTO event_identities
                        SELECT 'source-event:' || {digest},
                               'observation:' || {digest},
                               'landing-batch:scale', 'scale', {digest},
                               '2026-08-20T00:00:00.000000Z',
                               '2026-08-20T00:00:00.000000Z'
                        FROM range(?, ?) rows(i)
                        """,
                        [inserted, stop],
                    )
                    inserted = stop
                connection.execute("CHECKPOINT")
            miss_ms, hit_ms = _probe_latency(catalog)
            elapsed = time.perf_counter() - total_started
            measurements.append(
                {
                    "identities": target,
                    "exact_count": target,
                    "elapsed_seconds": round(elapsed, 3),
                    "database_bytes": catalog.identity_path.stat().st_size,
                    "classify_50k_miss_ms": round(miss_ms, 3),
                    "classify_50k_hit_ms": round(hit_ms, 3),
                }
            )
        return {
            "benchmark": "single_global_identity_index",
            "physical_layout": "one DuckDB identity index; no hash partitions",
            "measurements": measurements,
        }


def _partition_digest_sql(partition: int, partitions: int) -> str:
    value = f"(i * {partitions} + {partition})"
    return f"printf('%016x%016x%016x%016x', {value}, {value}, {value}, {value})"


def benchmark_partition_candidate(
    partitions: int,
    identities: int,
    rows: int,
    work_dir: Path,
    chunk_rows: int,
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(
        prefix=f"storage-v2-{partitions}-way-", dir=work_dir
    ) as directory:
        root = Path(directory)
        catalog = ShardedLandingCatalog(
            root / "catalog",
            landing_root=root / "landing",
            identity_partitions=partitions,
        )
        setup_started = time.perf_counter()
        quotient, remainder = divmod(identities, partitions)
        for partition, path in enumerate(catalog.identity_paths):
            target = quotient + (partition < remainder)
            digest = _partition_digest_sql(partition, partitions)
            inserted = 0
            with duckdb.connect(str(path)) as connection:
                connection.execute("SET enable_progress_bar = false")
                while inserted < target:
                    stop = min(target, inserted + chunk_rows)
                    connection.execute(
                        f"""
                        INSERT INTO event_identities
                        SELECT 'source-event:' || {digest},
                               'observation:' || {digest},
                               'landing-batch:scale', 'scale', {digest},
                               '2026-08-20T00:00:00.000000Z',
                               '2026-08-20T00:00:00.000000Z'
                        FROM range(?, ?) rows(i)
                        """,
                        [inserted, stop],
                    )
                    inserted = stop
                connection.execute("CHECKPOINT")
        setup_seconds = time.perf_counter() - setup_started

        spool_path = root / "spool.json"
        _write_spool(spool_path, rows)
        complete_started = time.perf_counter()
        validation_started = time.perf_counter()
        spool = read_continuous_spool(spool_path)
        validation_ms = (time.perf_counter() - validation_started) * 1_000
        landing_started = time.perf_counter()
        result = land_continuous_spool_v2(
            spool,
            landing_root=root / "landing",
            catalog_root=root / "catalog",
            landed_at_utc="2026-08-20T06:01:01Z",
            identity_partitions=partitions,
        )
        landing_ms = (time.perf_counter() - landing_started) * 1_000
        complete_ms = (time.perf_counter() - complete_started) * 1_000

        hit_started = time.perf_counter()
        classifications = catalog.classify_existing_receptions(spool.observations)
        classify_hit_ms = (time.perf_counter() - hit_started) * 1_000
        if any(value != "DUPLICATE_IDENTICAL_RECEPTION" for value in classifications):
            raise RuntimeError("landed identity probe was not classified as duplicate")

        exact_identities = 0
        receipt_count = 0
        touched = 0
        for path in catalog.identity_paths:
            with duckdb.connect(str(path), read_only=True) as connection:
                identity_count, receipts = connection.execute(
                    "SELECT (SELECT count(*) FROM event_identities), "
                    "(SELECT count(*) FROM event_receipts)"
                ).fetchone()
            exact_identities += identity_count
            receipt_count += receipts
            touched += receipts > 0
        return {
            "benchmark": "partitioned_global_identity_candidate",
            "identity_partitions": partitions,
            "mature_identities": identities,
            "exact_identities_after_landing": exact_identities,
            "receipts_after_landing": receipt_count,
            "identity_partitions_touched_by_50k": touched,
            "setup_seconds": round(setup_seconds, 3),
            "database_bytes": sum(path.stat().st_size for path in catalog.identity_paths),
            "rows": rows,
            "files": len(result.files),
            "validation_ms": round(validation_ms, 3),
            "landing_ms": round(landing_ms, 3),
            "complete_ms": round(complete_ms, 3),
            "rows_per_second": round(rows * 1_000 / complete_ms, 3),
            "classify_landed_50k_hit_ms": round(classify_hit_ms, 3),
            "journal_state": catalog.journal_state(result.landing_batch_id),
        }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("landing", "identity", "partition-candidate"))
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--rows", type=int, default=50_000)
    parser.add_argument("--identity-counts", type=int, nargs="+", default=[20_000_000, 50_000_000])
    parser.add_argument("--chunk-rows", type=int, default=1_000_000)
    parser.add_argument("--partitions", type=int, choices=(1, 16, 64), default=16)
    args = parser.parse_args()
    args.work_dir.mkdir(parents=True, exist_ok=True)
    if args.mode == "landing":
        output = benchmark_landing(
            args.rows,
            args.work_dir,
            identity_partitions=args.partitions,
        )
    elif args.mode == "identity":
        output = benchmark_identity(args.identity_counts, args.work_dir, args.chunk_rows)
    else:
        output = benchmark_partition_candidate(
            args.partitions,
            args.identity_counts[-1],
            args.rows,
            args.work_dir,
            args.chunk_rows,
        )
    print(json.dumps(output, sort_keys=True))


if __name__ == "__main__":
    main()
