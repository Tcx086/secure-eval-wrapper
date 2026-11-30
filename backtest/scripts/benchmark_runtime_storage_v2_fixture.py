from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import duckdb

from backtest.discovery.data.continuous_trade_spool import (
    land_continuous_spool_v2,
    read_continuous_spool,
)
from backtest.discovery.data.sharded_catalog import ShardedLandingCatalog
from backtest.scripts.benchmark_sharded_storage import (
    _partition_digest_sql,
    _write_spool,
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--identities", type=int, default=50_000_000)
    parser.add_argument("--rows", type=int, default=50_000)
    parser.add_argument("--chunk-rows", type=int, default=1_000_000)
    args = parser.parse_args()
    database_root = args.work_root / "database"
    catalog_root = database_root / "microstructure" / "factual-v2"
    landing_root = catalog_root / "parquet"
    catalog = ShardedLandingCatalog(catalog_root, landing_root=landing_root)
    existing = 0
    for path in catalog.identity_paths:
        with duckdb.connect(str(path), read_only=True) as connection:
            existing += connection.execute("SELECT count(*) FROM event_identities").fetchone()[0]
    if existing not in (0, args.identities):
        raise RuntimeError(f"fixture has {existing} identities, expected 0 or {args.identities}")

    setup_started = time.perf_counter()
    if existing == 0:
        quotient, remainder = divmod(args.identities, catalog.identity_partitions)
        for partition, path in enumerate(catalog.identity_paths):
            target = quotient + (partition < remainder)
            digest = _partition_digest_sql(partition, catalog.identity_partitions)
            inserted = 0
            with duckdb.connect(str(path)) as connection:
                connection.execute("SET enable_progress_bar = false")
                while inserted < target:
                    stop = min(target, inserted + args.chunk_rows)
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
            print(f"mature identity partition {partition + 1}/16 ready", file=sys.stderr, flush=True)
    setup_seconds = time.perf_counter() - setup_started

    spool_path = args.work_root / "direct-50k-spool.json"
    _write_spool(spool_path, args.rows)
    started = time.perf_counter()
    spool = read_continuous_spool(spool_path)
    result = land_continuous_spool_v2(
        spool,
        landing_root=landing_root,
        catalog_root=catalog_root,
        landed_at_utc="2026-08-20T06:01:01Z",
    )
    direct_ms = (time.perf_counter() - started) * 1_000
    output = {
        "mature_identities": args.identities,
        "setup_seconds": round(setup_seconds, 3),
        "direct_rows": args.rows,
        "direct_d2_ms": round(direct_ms, 3),
        "direct_rows_per_second": round(args.rows * 1_000 / direct_ms, 3),
        "journal_state": catalog.journal_state(result.landing_batch_id),
        "catalog_root": str(catalog_root),
        "landing_root": str(landing_root),
    }
    (args.work_root / "direct-d2-result.json").write_text(
        json.dumps(output, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(output, sort_keys=True))


if __name__ == "__main__":
    main()
