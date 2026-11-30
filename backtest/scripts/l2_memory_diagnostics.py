from __future__ import annotations

import argparse
import gc
import json
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from backtest.discovery.data import l2_persistence as p
from backtest.discovery.data.capture_paths import admit


CHECKPOINTS = (0, 1_000, 2_500, 5_000, 7_500, 10_000)


def admit_dataset(root: Path) -> None:
    report = admit(dict(roots=dict(dataset=str(root.resolve())), run_id="diagnostic",
                        dataset_suffix="", venues=["okx"], symbols=["BTCUSDT"]))
    if report["result"] != "PASS":
        raise ValueError(json.dumps(report))


def frame(value: int) -> dict[str, object]:
    ordinal = str(value + 1)
    row: dict[str, object] = {
        "schema_version": p.FRAME_SCHEMA_VERSION, "source_frame_id": "", "fact_content_hash": "", "venue": "okx",
        "market_type": "perpetual", "symbol": "BTCUSDT", "venue_symbol": "BTC-USDT-SWAP", "source": "websocket",
        "event_type": "delta", "cycle_id": "diagnostic", "stream_ordinal": ordinal, "local_frame_ordinal": ordinal,
        "exchange_event_time_native": str(1_700_000_000_000 + value), "exchange_event_time_unit": "ms",
        "received_time": 1_700_000_000_000 + value, "available_time": 1_700_000_000_001 + value,
        "first_update_id": None, "final_update_id": None, "previous_final_update_id": None, "last_update_id": None,
        "seq_id": str(value + 10), "prev_seq_id": str(value + 9), "deprecated_checksum": "0", "update_id": None,
        "cross_sequence": None, "bid_prices": ["3500.010"], "bid_sizes": ["1.2300"],
        "ask_prices": ["3500.020"], "ask_sizes": ["2.000"],
    }
    content = ["venue", "market_type", "symbol", "venue_symbol", "source", "event_type", "exchange_event_time_native", "exchange_event_time_unit",
               "first_update_id", "final_update_id", "previous_final_update_id", "last_update_id", "seq_id", "prev_seq_id", "deprecated_checksum",
               "update_id", "cross_sequence", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes"]
    row["fact_content_hash"] = p._hash_fields("microstructure.exact-l2-fact.v1", [(name, row[name]) for name in content])
    occurrence = ["venue", "market_type", "venue_symbol", "source", "event_type", "cycle_id", "stream_ordinal", "local_frame_ordinal", "received_time", "available_time", "fact_content_hash"]
    row["source_frame_id"] = p._hash_fields("microstructure.exact-l2-captured-occurrence.v1", [(name, row[name]) for name in occurrence])
    return row


def spool(path: Path, value: int) -> tuple[Path, str]:
    record = frame(value); created = 1_700_000_000_000 + value
    identity = p._hash_fields("microstructure.l2-spool-batch.v1", [("created_at", created), ("records", [record]), ("checkpoints", [])])
    document = {"schema_version": p.SPOOL_SCHEMA_VERSION, "batch_id": f"l2-batch:{identity}", "created_at": created,
                "row_count": 1, "records": [record], "checkpoints": []}
    path.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    return path, document["batch_id"]


def metadata_verify(path: Path, schema: pa.Schema, expected: pa.Table) -> None:
    parquet = pq.ParquetFile(path); observed = parquet.schema_arrow
    if observed.names != schema.names or observed.metadata != schema.metadata or parquet.metadata.num_rows != expected.num_rows:
        raise ValueError("diagnostic metadata mismatch")


def top_growth(snapshot: tracemalloc.Snapshot, baseline: tracemalloc.Snapshot) -> list[dict[str, object]]:
    output = []
    for stat in snapshot.compare_to(baseline, "lineno")[:30]:
        frame0 = stat.traceback[0]
        output.append({"filename": frame0.filename, "line": frame0.lineno, "size_diff": stat.size_diff, "count_diff": stat.count_diff})
    return output


def writer(args: argparse.Namespace) -> None:
    root = args.root.resolve(); spool_root = root / "spool"; dataset = root / "dataset"
    admit_dataset(dataset)
    spool_root.mkdir(parents=True, exist_ok=False); dataset.mkdir(parents=True)
    if args.variant == "V5":
        pa.set_memory_pool(pa.system_memory_pool())
    if args.variant == "V2":
        p._verify_table = metadata_verify
    index: dict[str, Path] = {}; latencies = []
    tracemalloc.start(); baseline = tracemalloc.take_snapshot(); started = time.perf_counter(); points = []
    for value in range(args.requests + 1):
        if value in CHECKPOINTS or value == args.requests:
            current, peak = tracemalloc.get_traced_memory(); metrics = p._process_metrics(len(index), value)
            points.append({"requests": value, **metrics, "tracemalloc_current_bytes": current, "tracemalloc_peak_bytes": peak,
                           "gc_tracked_objects": len(gc.get_objects()), "top_growth": top_growth(tracemalloc.take_snapshot(), baseline)})
        if value == args.requests:
            break
        source, batch_id = spool(spool_root / f"{value:08d}.json", value)
        request_started = time.perf_counter_ns()
        p.write_spools([source], dataset, commit_index=index)
        latencies.append((time.perf_counter_ns() - request_started) / 1e6)
        source.unlink()
        if args.variant != "V0":
            index.pop(batch_id, None)
        if (value + 1) % 1_000 == 0:
            if args.variant == "V3": gc.collect()
            if args.variant == "V4": pa.default_memory_pool().release_unused()
    elapsed = time.perf_counter() - started
    result = {"schema_version": "l2-writer-memory-diagnostic-v1", "variant": args.variant, "requests": args.requests,
              "points": points, "rss_slope_bytes_per_request": (points[-1]["rss_bytes"] - points[0]["rss_bytes"]) / args.requests,
              "python_slope_bytes_per_request": (points[-1]["tracemalloc_current_bytes"] - points[0]["tracemalloc_current_bytes"]) / args.requests,
              "throughput_requests_per_second": args.requests / elapsed, "landing_latency_ms": summarize(latencies)}
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in ("variant", "requests", "rss_slope_bytes_per_request", "python_slope_bytes_per_request", "throughput_requests_per_second")}))


def matrix(args: argparse.Namespace) -> None:
    admit_dataset(args.root / "V0" / "dataset")
    args.root.mkdir(parents=True, exist_ok=False); results = []
    for variant in ("V0", "V1", "V2", "V3", "V4", "V5"):
        output = args.root / f"{variant}.json"
        command = [sys.executable, __file__, "writer", "--variant", variant, "--requests", str(args.requests),
                   "--root", str(args.root / variant), "--output", str(output)]
        subprocess.run(command, check=True)
        results.append(json.loads(output.read_text(encoding="utf-8")))
    args.output.write_text(json.dumps({"schema_version": "l2-writer-memory-matrix-v1", "variants": results}, indent=2) + "\n", encoding="utf-8")


def prepare_compactor(args: argparse.Namespace) -> None:
    root = args.root.resolve(); target = root / "l2/schema_v1/venue=okx/symbol=BTCUSDT/date=2026-09-05"
    admit_dataset(root)
    target.mkdir(parents=True, exist_ok=False)
    source_files = ([Path(path) for path in json.loads((args.source / "input.json").read_text())["parts"]]
                    if (args.source / "input.json").is_file()
                    else [path for path in sorted(p._active_files(args.source.resolve())) if p._dataset_for_path(args.source.resolve(), path) == "frames"])
    if not source_files: raise ValueError("no retained frame inputs")
    writers: dict[int, pq.ParquetWriter] = {}; written = 0; pass_number = 0
    try:
        while written < args.rows:
            before = written
            for source in source_files:
                for batch in pq.ParquetFile(source).iter_batches(batch_size=10_000):
                    if written >= args.rows: break
                    batch = batch.slice(0, min(batch.num_rows, args.rows - written))
                    part = written // 50_000
                    writer0 = writers.get(part)
                    if writer0 is None:
                        writer0 = pq.ParquetWriter(target / f"input-{part:03d}.parquet", p.FRAME_SCHEMA, compression="zstd")
                        writers[part] = writer0
                    writer0.write_batch(batch); written += batch.num_rows
                if written >= args.rows: break
            if written == before: raise ValueError("retained inputs yielded no rows")
            pass_number += 1
    finally:
        for writer0 in writers.values(): writer0.close()
    inputs = sorted(target.glob("input-*.parquet"))
    (root / "input.json").write_text(json.dumps({"rows": written, "input_bytes": sum(path.stat().st_size for path in inputs),
                                                  "parts": [str(path) for path in inputs], "passes": pass_number}, indent=2) + "\n")


def compact(args: argparse.Namespace) -> None:
    admit_dataset(args.root)
    root = args.root.resolve(); manifest = json.loads((root / "input.json").read_text())
    sources = [Path(value) for value in manifest["parts"]]; start = p._process_metrics(); cpu = time.process_time(); wall = time.perf_counter()
    groups = []; selected = []; selected_rows = 0
    for source in sources:
        rows = pq.ParquetFile(source).metadata.num_rows
        if selected and selected_rows + rows > args.max_job_rows:
            groups.append(selected); selected = []; selected_rows = 0
        selected.append(source); selected_rows += rows
    if selected: groups.append(selected)
    if any(len(group) < 2 for group in groups): raise ValueError("diagnostic group requires at least two source parts")
    results = [p._compact_parts(root, "frames", group, None, bucket=("2026-09-05T00", "CLOSED_HOUR"), memory_limit=args.memory_limit)
               for group in groups]
    end = p._process_metrics(); output = {**manifest, "start_rss": start["rss_bytes"], "peak_rss": end["peak_rss_bytes"],
      "end_rss": end["rss_bytes"], "cpu_seconds": time.process_time() - cpu, "runtime_seconds": time.perf_counter() - wall,
      "peak_bytes_per_row": end["peak_rss_bytes"] / manifest["rows"], "peak_memory_per_input_byte": end["peak_rss_bytes"] / manifest["input_bytes"],
      "memory_limit": args.memory_limit, "temp_directory": str(root / "compaction/temp"),
      "spill_bytes": sum(result["spill_bytes"] for result in results), "output_parts": len(results),
      "largest_job_rows": max(result["input_rows"] for result in results),
      "output_bytes": sum(result["output"]["byte_size"] for result in results),
      "output_rows": sum(result["output_rows"] for result in results)}
    args.output.write_text(json.dumps(output, indent=2) + "\n"); print(json.dumps(output))


def summarize(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    def at(ratio: float) -> float: return ordered[min(len(ordered) - 1, int(len(ordered) * ratio))]
    return {"p50": at(.5), "p95": at(.95), "p99": at(.99), "max": ordered[-1]}


def main() -> None:
    parser = argparse.ArgumentParser(); commands = parser.add_subparsers(dest="command", required=True)
    writer0 = commands.add_parser("writer"); writer0.add_argument("--variant", choices=[f"V{i}" for i in range(6)], required=True)
    writer0.add_argument("--requests", type=int, default=10_000); writer0.add_argument("--root", type=Path, required=True); writer0.add_argument("--output", type=Path, required=True)
    matrix0 = commands.add_parser("matrix"); matrix0.add_argument("--requests", type=int, default=10_000); matrix0.add_argument("--root", type=Path, required=True); matrix0.add_argument("--output", type=Path, required=True)
    prepare = commands.add_parser("prepare-compactor"); prepare.add_argument("--source", type=Path, required=True); prepare.add_argument("--root", type=Path, required=True); prepare.add_argument("--rows", type=int, required=True)
    compact0 = commands.add_parser("compact"); compact0.add_argument("--root", type=Path, required=True); compact0.add_argument("--output", type=Path, required=True)
    compact0.add_argument("--memory-limit", default="1GB"); compact0.add_argument("--max-job-rows", type=int, default=700_000)
    args = parser.parse_args()
    {"writer": writer, "matrix": matrix, "prepare-compactor": prepare_compactor, "compact": compact}[args.command](args)


if __name__ == "__main__": main()
