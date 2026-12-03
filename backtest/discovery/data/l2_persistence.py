from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from .capture_paths import l2_part_relative, python_temporary, l2_group_marker, compaction_job, compact_relative


FRAME_SCHEMA_VERSION = "exact-l2-frame-v1"
CONTROL_SCHEMA_VERSION = "l2-control-event-v1"
CHECKPOINT_VERSION = "trusted-l2-checkpoint-v1"
SPOOL_SCHEMA_VERSION = "l2-durable-spool-batch-v1"
I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1
U64_MAX = (1 << 64) - 1
PROTOCOL_VERSION = "l2-parquet-writer-v1"
COMPACTION_VERSION = "l2-compaction-commit-v1"
COMPACTION_HARD_ROWS = 700_000
COMPACTION_HARD_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
COMPACTION_HARD_SOURCE_PARTS = 2_048
COMPACTION_BATCH_ROWS = 10_000
COMPACTION_MAX_GROUPS = 4
DUCKDB_MEMORY_LIMIT = "1GB"
DUCKDB_THREADS = 2

FRAME_SCHEMA = pa.schema([
    ("schema_version", pa.string()), ("source_frame_id", pa.string()), ("fact_content_hash", pa.string()),
    ("venue", pa.string()), ("market_type", pa.string()), ("symbol", pa.string()), ("venue_symbol", pa.string()),
    ("source", pa.string()), ("event_type", pa.string()), ("cycle_id", pa.string()),
    ("stream_ordinal", pa.uint64()), ("local_frame_ordinal", pa.uint64()),
    ("exchange_event_time_native", pa.string()), ("exchange_event_time_unit", pa.string()),
    ("received_time", pa.timestamp("ms", tz="UTC")), ("available_time", pa.timestamp("ms", tz="UTC")),
    ("first_update_id", pa.int64()), ("final_update_id", pa.int64()), ("previous_final_update_id", pa.int64()),
    ("last_update_id", pa.int64()), ("seq_id", pa.int64()), ("prev_seq_id", pa.int64()),
    ("deprecated_checksum", pa.int64()), ("update_id", pa.int64()), ("cross_sequence", pa.int64()),
    ("bid_prices", pa.list_(pa.string())), ("bid_sizes", pa.list_(pa.string())),
    ("ask_prices", pa.list_(pa.string())), ("ask_sizes", pa.list_(pa.string())),
], metadata={b"microstructure.dataset_role": b"AUTHORITATIVE_EXACT_L2_FACTS", b"microstructure.schema_version": b"1"})

CONTROL_SCHEMA = pa.schema([
    ("schema_version", pa.string()), ("control_event_id", pa.string()), ("venue", pa.string()),
    ("market_type", pa.string()), ("symbol", pa.string()), ("venue_symbol", pa.string()), ("cycle_id", pa.string()),
    ("stream_ordinal", pa.uint64()), ("event_type", pa.string()), ("observed_time", pa.timestamp("ms", tz="UTC")),
    ("reason_code", pa.string()), ("related_source_frame_id", pa.string()), ("applied_through_source_frame_id", pa.string()),
], metadata={b"microstructure.dataset_role": b"AUTHORITATIVE_L2_CONTROL", b"microstructure.schema_version": b"1"})

CHECKPOINT_SCHEMA = pa.schema([
    ("derivation_version", pa.string()), ("venue", pa.string()), ("market_type", pa.string()),
    ("symbol", pa.string()), ("venue_symbol", pa.string()), ("cycle_id", pa.string()),
    ("checkpoint_time", pa.timestamp("ms", tz="UTC")), ("source_frame_id", pa.string()),
    ("source_fact_content_hash", pa.string()), ("source_stream_ordinal", pa.uint64()),
    ("latest_received_time", pa.timestamp("ms", tz="UTC")), ("latest_available_time", pa.timestamp("ms", tz="UTC")),
    ("native_sequence_watermark", pa.string()), ("book_content_hash", pa.string()),
    ("bid_prices", pa.list_(pa.string())), ("bid_sizes", pa.list_(pa.string())),
    ("ask_prices", pa.list_(pa.string())), ("ask_sizes", pa.list_(pa.string())),
], metadata={b"microstructure.dataset_role": b"DERIVED_ACCELERATION", b"microstructure.derivation_version": b"trusted-l2-checkpoint-v1"})

FRAME_FIELDS = frozenset(field.name for field in FRAME_SCHEMA)
CONTROL_FIELDS = frozenset(field.name for field in CONTROL_SCHEMA)
CHECKPOINT_FIELDS = frozenset(field.name for field in CHECKPOINT_SCHEMA)
CONTROL_EVENTS = {"CONNECT", "DISCONNECT", "BOOTSTRAP_START", "BOOTSTRAP_COMPLETE", "RESYNC_START", "RESYNC_COMPLETE"}
FaultHook = Callable[[str], None]


def read_spool(source: Path) -> tuple[dict[str, Any], str]:
    path = Path(source)
    if path.name.endswith(".tmp") or not path.is_file():
        raise ValueError("authoritative L2 spool must be a finalized file")
    raw = path.read_bytes()
    document = json.loads(raw.decode("utf-8"))
    if not isinstance(document, dict) or set(document) != {"schema_version", "batch_id", "created_at", "row_count", "records", "checkpoints"}:
        raise ValueError("L2 spool has unknown or missing fields")
    if document["schema_version"] != SPOOL_SCHEMA_VERSION or document["row_count"] != len(document["records"]) or not document["records"]:
        raise ValueError("invalid L2 spool envelope")
    identity = _hash_fields("microstructure.l2-spool-batch.v1", [
        ("created_at", document["created_at"]), ("records", document["records"]), ("checkpoints", document["checkpoints"]),
    ])
    if document["batch_id"] != f"l2-batch:{identity}":
        raise ValueError("L2 spool batch identity mismatch")
    _validate_records(document["records"], document["checkpoints"])
    return document, hashlib.sha256(raw).hexdigest()


def write_spool(source: Path, root: Path, *, fault_hook: FaultHook | None = None) -> dict[str, Any]:
    return write_spools([source], root, fault_hook=fault_hook)[0]


def write_spools(
    sources: Sequence[Path], root: Path, *, fault_hook: FaultHook | None = None,
    commit_index: dict[str, Path] | None = None,
) -> list[dict[str, Any]]:
    from .node_role import require_factual_write
    require_factual_write(root)
    if not sources:
        raise ValueError("at least one L2 spool is required")
    loaded = [(document, digest) for source in sources for document, digest in [read_spool(source)]]
    if len({document["batch_id"] for document, _ in loaded}) != len(loaded):
        raise ValueError("duplicate L2 spool in write request")
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    outputs: dict[str, dict[str, Any]] = {}
    pending: list[tuple[dict[str, Any], str]] = []
    for document, digest in loaded:
        committed = _committed_output(root, document, digest, commit_index)
        if committed:
            outputs[document["batch_id"]] = committed
        else:
            pending.append((document, digest))
    if not pending:
        return [outputs[document["batch_id"]] for document, _ in loaded]

    segments = [{"batch_id": document["batch_id"], "spool_sha256": digest, "rows_written": len(document["records"])} for document, digest in pending]
    group_hash = _hash_fields("microstructure.l2-parquet-group.v1", [("segments", segments)])
    records = [record for document, _ in pending for record in document["records"]]
    checkpoints = [checkpoint for document, _ in pending for checkpoint in document["checkpoints"]]
    frames = [record for record in records if record["schema_version"] == FRAME_SCHEMA_VERSION]
    controls = [record for record in records if record["schema_version"] == CONTROL_SCHEMA_VERSION]
    groups: list[tuple[str, pa.Schema, list[dict[str, Any]]]] = []
    groups.extend(_partition("frames", frames, FRAME_SCHEMA, "available_time"))
    groups.extend(_partition("controls", controls, CONTROL_SCHEMA, "observed_time"))
    groups.extend(_partition("checkpoints", checkpoints, CHECKPOINT_SCHEMA, "checkpoint_time"))
    files = [_publish_group(root, dataset, schema, group_records, group_hash, fault_hook) for dataset, schema, group_records in groups]
    marker = {
        "schema_version": "l2-parquet-group-commit-marker-v1", "group_id": f"l2-parquet-group:{group_hash}",
        "segments": segments, "files": files,
    }
    commit_path = l2_group_marker(root, group_hash)
    from .compaction_work import publication
    with publication(root, commit_path, fault_hook=fault_hook):
        _atomic_json(commit_path, marker)
    from .active_part_index import notify
    notify(root, commit_path)
    if commit_index is not None:
        for segment in segments:
            commit_index[segment["batch_id"]] = commit_path
    if fault_hook:
        fault_hook("after_commit_marker")
    for segment in segments:
        outputs[segment["batch_id"]] = _group_output(segment, marker, commit_path)
    return [outputs[document["batch_id"]] for document, _ in loaded]


def serve(spool_root: Path, root: Path, *, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout, stderr: TextIO = sys.stderr) -> int:
    from .node_role import require_factual_write
    require_factual_write(root)
    require_factual_write(spool_root)
    spool_root = Path(spool_root).resolve()
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    commit_index = _build_commit_index(root, _pending_batch_ids(spool_root))
    request_count = 0
    _protocol_write(stdout, {"protocol_version": PROTOCOL_VERSION, "state": "READY"})
    for line in stdin:
        request_id: str | None = None
        try:
            request_count += 1
            request = json.loads(line)
            request_id = request.get("request_id") if isinstance(request, dict) else None
            if not isinstance(request_id, str) or not request_id:
                raise ValueError("request_id is required")
            if request.get("protocol_version") != PROTOCOL_VERSION:
                raise ValueError("unsupported protocol_version")
            op = request.get("op")
            if op == "ping":
                if set(request) != {"protocol_version", "request_id", "op"}:
                    raise ValueError("ping has unknown or missing fields")
                result: Any = {"state": "READY", "metrics": _process_metrics(len(commit_index), request_count)}
            elif op == "shutdown":
                if set(request) != {"protocol_version", "request_id", "op"}:
                    raise ValueError("shutdown has unknown or missing fields")
                _protocol_write(stdout, _response(request_id, result={"state": "STOPPED"}))
                return 0
            elif op == "write_segments":
                if set(request) != {"protocol_version", "request_id", "op", "segment_paths"}:
                    raise ValueError("write_segments has unknown or missing fields")
                paths = request["segment_paths"]
                if not isinstance(paths, list) or not paths:
                    raise ValueError("write_segments requires at least one segment")
                if len(paths) > 25:
                    raise ValueError("write_segments accepts at most 25 segments")
                sources = [_spool_path(spool_root, value) for value in paths]
                with contextlib.redirect_stdout(stderr):
                    outputs = write_spools(sources, root, commit_index=commit_index)
                    for output in outputs:
                        commit_index.pop(output["batch_id"], None)
                    result = {"outputs": outputs, "metrics": _process_metrics(len(commit_index), request_count)}
            else:
                raise ValueError("unknown operation")
            _protocol_write(stdout, _response(request_id, result=result))
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError, pa.ArrowException) as exc:
            _protocol_write(stdout, _response(request_id, error=exc))
    return 0


def verify_dataset(root: Path, relative_paths: Sequence[str]) -> dict[str, int]:
    rows = 0
    for relative in relative_paths:
        target = _within(Path(root).resolve(), relative)
        parquet = pq.ParquetFile(target)
        role = (parquet.schema_arrow.metadata or {}).get(b"microstructure.dataset_role")
        if role not in {b"AUTHORITATIVE_EXACT_L2_FACTS", b"AUTHORITATIVE_L2_CONTROL", b"DERIVED_ACCELERATION"}:
            raise ValueError("unexpected L2 Parquet schema role")
        rows += parquet.metadata.num_rows
    return {"verified_files": len(relative_paths), "verified_rows": rows}


def replay_interval(root: Path, *, venue: str, venue_symbol: str, start_ms: int, end_ms: int,
                    authoritative: bool = False, metrics: dict | None = None, trace: list | None = None) -> list[dict[str, Any] | None]:
    from .l2_replay_reader import replay
    # Both modes bind to immutable active descriptors; no historical fact materialization.
    return replay(Path(root).resolve(), venue=venue, venue_symbol=venue_symbol,
                  start_ms=start_ms, end_ms=end_ms, metrics=metrics, trace=trace, authoritative=authoritative)


@contextlib.contextmanager
def _compaction_lock(root: Path, *, filename="worker.lock", blocking=False):
    """OS-owned maintenance lock; process death releases it without touching landing."""
    from .node_role import require_factual_write
    require_factual_write(root)
    directory = Path(root) / "compaction"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / filename).open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def compact_dataset(root: Path, *, target_bytes: int = 128 * 1024 * 1024,
                    target_rows: int = 700_000, force: bool = False,
                    through_hour: str | None = None,
                    max_groups: int = COMPACTION_MAX_GROUPS,
                    hard_rows: int = COMPACTION_HARD_ROWS,
                    hard_uncompressed_bytes: int = COMPACTION_HARD_UNCOMPRESSED_BYTES,
                    hard_source_parts: int = COMPACTION_HARD_SOURCE_PARTS,
                    memory_limit: str = DUCKDB_MEMORY_LIMIT,
                    threads: int = DUCKDB_THREADS,
                    fault_hook: FaultHook | None = None) -> dict[str, Any]:
    with _compaction_lock(root):
        from .active_part_index import ActivePartIndex
        with contextlib.closing(ActivePartIndex(root, fault_hook=fault_hook, planning=True)) as index:
            return _compact_dataset(root, target_bytes=target_bytes, target_rows=target_rows,
                                force=force, max_groups=max_groups, hard_rows=hard_rows,
                                hard_uncompressed_bytes=hard_uncompressed_bytes,
                                hard_source_parts=hard_source_parts, memory_limit=memory_limit,
                                threads=threads, fault_hook=fault_hook, index=index, through_hour=through_hour)


def _compact_dataset(
    root: Path,
    *,
    target_bytes: int = 128 * 1024 * 1024,
    target_rows: int = 700_000,
    force: bool = False,
    through_hour: str | None = None,
    max_groups: int = COMPACTION_MAX_GROUPS,
    hard_rows: int = COMPACTION_HARD_ROWS,
    hard_uncompressed_bytes: int = COMPACTION_HARD_UNCOMPRESSED_BYTES,
    hard_source_parts: int = COMPACTION_HARD_SOURCE_PARTS,
    memory_limit: str = DUCKDB_MEMORY_LIMIT,
    threads: int = DUCKDB_THREADS,
    fault_hook: FaultHook | None = None,
    index=None,
    scope_paths=None,
) -> dict[str, Any]:
    """Atomically replace eligible committed parts; the logical row set is deterministic."""
    if min(target_bytes, target_rows, max_groups, hard_rows, hard_uncompressed_bytes, hard_source_parts, threads) <= 0 or not memory_limit:
        raise ValueError("compaction targets must be positive")
    started = _process_metrics()
    root = Path(root).resolve()
    selected_at = datetime.now(timezone.utc).isoformat()
    if index is None:
        raise ValueError("compaction requires the maintenance-owned index")
    if fault_hook:
        fault_hook("compaction_during_resolution")
    from . import compaction_work as work
    protected = work.preparation_cutoff(root)
    timing_started = time.perf_counter_ns()
    publications_left = work.discover(index)
    lineage_resolution_ms = (time.perf_counter_ns() - timing_started) / 1_000_000
    timing_started = time.perf_counter_ns()
    # Full orphan discovery belongs only to explicit cold/migration recovery.
    # Normal crash recovery follows the bounded publication intents.
    if index.metrics["index_mode"] in {"COLD_REBUILD", "SCHEMA_MIGRATION"}:
        published = list(_compacted_files(root))
        unknown = [path for path in published if not index.committed_path(path)]
        cleanup_nodes = _resolve_compaction_lineage(root)[1] if unknown else {path.resolve(): {} for path in published}
        cleanup = _clean_uncommitted_compaction_work(root, cleanup_nodes, published=published)
    else:
        cleanup = _clean_uncommitted_compaction_work(root, {}, published=[])
    cleanup["published_uncommitted_removed"].extend(index.metrics.get("abandoned_outputs_removed", []))
    temp_cleanup_ms = (time.perf_counter_ns() - timing_started) / 1_000_000
    retirement_started = time.perf_counter_ns()
    recovered_retired, obsolete_committed_source_parts = index.retire(hard_source_parts * max_groups)
    recovery_retirement_ms = (time.perf_counter_ns() - retirement_started) / 1_000_000
    counts = index.counts()
    manifest = {"selected_at": selected_at, "landing_marker_count": counts["indexed_landing_marker_count"],
                "compaction_marker_count": counts["indexed_compaction_marker_count"],
                "active_parts": counts["active_part_count"], "sources": []}
    planning_started = time.perf_counter_ns()
    config = (target_bytes, target_rows, hard_rows, hard_uncompressed_bytes, hard_source_parts)
    skipped_buckets, oversized = work.prepare(index, config, scope_paths)
    if scope_paths is None:
        selections, nodes, selection_meta, current_hour = work.select(index, force=force, max_groups=max_groups, config=config, through_hour=through_hour, after_hour=protected["through_hour"])
    else:
        if not force or max_groups != 1 or not through_hour or len(scope_paths) > 32768:
            raise ValueError("invalid bounded preparation scope")
        selections, nodes, selection_meta, current_hour = work.select_scoped(index, config, through_hour)
    before_work = work.backlog(index, force, current_hour, protected["through_hour"] if scope_paths is None else "")
    eligible_group_count = before_work["outstanding_groups"]
    manifest["sources"] = [nodes[source] for _, sources in selections for source in sorted(sources)]
    selection_planning_ms = (time.perf_counter_ns() - planning_started) / 1_000_000
    verification_started = time.perf_counter_ns()
    work.verify_provenance(index, [path_identity(source.relative_to(root).as_posix(), windows=WINDOWS_LINEAGE)
                                   for _, sources in selections for source in sources])
    for _, sources in selections:
        for source in sources:
            _verify_file(source, nodes[source])
    selected_source_verification_ms = (time.perf_counter_ns() - verification_started) / 1_000_000
    if fault_hook:
        fault_hook("compaction_after_selection")
    outputs = []
    group_execution_ms = []
    source_retirement_ms = recovery_retirement_ms
    for dataset, sources in selections:
        group_started = time.perf_counter_ns()
        output = _compact_parts(root, dataset, sources, fault_hook,
                                bucket=selection_meta[tuple(str(path) for path in sources)],
                                memory_limit=memory_limit, threads=threads)
        group_execution_ms.append((time.perf_counter_ns() - group_started) / 1_000_000)
        try:
            index.apply([f"compaction/commits/{output['logical_hash']}.json"])
        except Exception:
            # The immutable commit remains valid; stop using this cache until recovery.
            index.metrics["index_degraded"] = True
        retirement_started = time.perf_counter_ns()
        _retire_compaction_group(root, output, sources, fault_hook)
        source_retirement_ms += (time.perf_counter_ns() - retirement_started) / 1_000_000
        if not index.metrics.get("index_degraded"):
            with index.db:
                index.db.executemany("DELETE FROM pending WHERE path=?", ((path_identity(source.relative_to(root).as_posix(), windows=WINDOWS_LINEAGE),) for source in sources))
        outputs.append(output)
        if index.metrics.get("index_degraded"):
            break
    # Acknowledge our own hints and any bounded concurrent publication delta.
    # A newly discovered source remains pending until a later metadata quantum.
    if not index.metrics.get("index_degraded"):
        index.incremental()
        publications_left = work.discover(index)
    with index.db:
        work.refresh_groups(index, config)
        index._seal()
    remaining = work.backlog(index, force, current_hour, protected["through_hour"] if scope_paths is None else "")
    feed_offset = index._meta("feed_offset")
    from .active_part_index import FEED_PATH
    feed = root / FEED_PATH
    hints_left = max(0, feed.stat().st_size - feed_offset) if feed.exists() else 0
    remaining.update(publication_backlog=publications_left, hint_bytes_remaining=hints_left)
    quiescent = not any(remaining[key] for key in ("outstanding_groups", "unplanned_parts", "publication_backlog", "hint_bytes_remaining"))
    if scope_paths is not None:
        # Consumed paths disappear from work_parts; compact outputs are terminal.
        left = work.select_scoped(index, config, through_hour)[0]
        pending = index.db.execute("SELECT count(*) FROM work_pending JOIN preparation_scope USING(path)").fetchone()[0]
        remaining = dict(outstanding_groups=len(left), unplanned_parts=pending, frontier_parts=len(scope_paths))
        quiescent = not left and not pending
    elif protected["pending"]:
        remaining["unfinished_preparation_hours"] = protected["pending"]
        quiescent = False
    ended = _process_metrics()
    return {
        "schema_version": "l2-compaction-result-v1",
        "input_manifest": manifest,
        "index": {**index.metrics, **index.counts(), "index_file_bytes": index.path.stat().st_size},
        "compactions": len(outputs),
        "maintenance_quiescent": force and not index.metrics.get("index_degraded") and quiescent and obsolete_committed_source_parts == 0,
        "work": remaining,
        "planning_progress": index.metrics.get("planner_sources_visited", 0) + index.metrics.get("new_marker_count", 0) + int(index.metrics.get("planner_cursor_advanced", False)),
        "selected_group_count": len(selections),
        "eligible_group_count": eligible_group_count,
        "max_groups": max_groups,
        "retired_source_parts": recovered_retired + sum(item["source_part_count"] for item in outputs),
        "obsolete_committed_source_parts": obsolete_committed_source_parts,
        "source_parts": sum(item["source_part_count"] for item in outputs),
        "output_parts": len(outputs),
        "input_rows": sum(item["input_rows"] for item in outputs),
        "output_rows": sum(item["output_rows"] for item in outputs),
        "duplicate_identities": sum(item["duplicate_identities"] for item in outputs),
        "duplicates_reconciled": sum(item["duplicates_reconciled"] for item in outputs),
        "logical_hashes": [item["logical_hash"] for item in outputs],
        "hard_bounds": {"rows": hard_rows, "uncompressed_bytes": hard_uncompressed_bytes, "source_parts": hard_source_parts,
                        "new_metadata_parts": work.MAX_NEW_PARTS, "planning_candidate_parts": max_groups * (hard_source_parts + 1) if scope_paths is None else len(scope_paths),
                        "source_parts_per_invocation": max_groups * hard_source_parts,
                        "marker_hints": 2 * work.MAX_MARKERS, "publication_intents": 2 * work.MAX_MARKERS,
                        "backlog_group_rows": 2 * (work.MAX_BACKLOG_GROUPS + 1)},
        "max_chunk_rows": max((item["input_rows"] for item in outputs), default=0),
        "max_chunk_uncompressed_bytes": max((item["input_uncompressed_bytes"] for item in outputs), default=0),
        "oversized_sources": oversized,
        "skipped_buckets": skipped_buckets,
        "duckdb": {"version": duckdb.__version__, "memory_limit": memory_limit, "threads": threads,
                   "temp_directory": (root / "compaction" / "temp").as_posix(), "progress_disabled": True},
        "spill_bytes": sum(item["spill_bytes"] for item in outputs),
        "cleanup": cleanup,
        "timing": {
            "lineage_resolution_ms": lineage_resolution_ms,
            "selection_planning_ms": selection_planning_ms,
            "selected_source_verification_ms": selected_source_verification_ms,
            "group_execution_ms": group_execution_ms,
            "logical_hash_ms": sum(item["timing"]["logical_hash_ms"] for item in outputs),
            "verification_ms": sum(item["timing"]["verification_ms"] for item in outputs),
            "commit_marker_ms": sum(item["timing"]["commit_marker_ms"] for item in outputs),
            "source_retirement_ms": source_retirement_ms,
            "temp_cleanup_ms": temp_cleanup_ms,
        },
        "metrics": {"pid": ended["pid"], "cpu_seconds": ended["cpu_seconds"], "rss_bytes": ended["rss_bytes"],
                    "peak_rss_bytes": ended["peak_rss_bytes"], "start_rss_bytes": started["rss_bytes"]},
    }


def _compact_parts(
    root: Path, dataset: str, sources: Sequence[Path], fault_hook: FaultHook | None, *,
    bucket: tuple[str, str] | None = None, memory_limit: str = DUCKDB_MEMORY_LIMIT, threads: int = DUCKDB_THREADS,
) -> dict[str, Any]:
    schema = {"frames": FRAME_SCHEMA, "controls": CONTROL_SCHEMA, "checkpoints": CHECKPOINT_SCHEMA}[dataset]
    identity = {"frames": "source_frame_id", "controls": "control_event_id", "checkpoints": "book_content_hash"}[dataset]
    if len(sources) < 2:
        raise ValueError("compaction requires at least two source parts")
    parquets = [pq.ParquetFile(source) for source in sources]
    for parquet in parquets:
        _verify_schema(parquet, schema)
    input_rows = sum(parquet.metadata.num_rows for parquet in parquets)
    input_uncompressed = sum(parquet.metadata.row_group(index).total_byte_size
                             for parquet in parquets for index in range(parquet.metadata.num_row_groups))
    del parquets
    time_field = "available_time" if dataset == "frames" else "observed_time" if dataset == "controls" else "checkpoint_time"
    ordinal = "stream_ordinal" if dataset != "checkpoints" else "source_stream_ordinal"
    if bucket is None:
        hour = _source_hour(sources[0], dataset)
        bucket = (hour or "unknown", "CLOSED_HOUR")
    hour, bucket_state = bucket
    job_temp = compaction_job(root, os.getpid(), time.time_ns())
    job_temp.mkdir(parents=True, exist_ok=False)
    temporary = job_temp / "output.parquet"
    connection = duckdb.connect(config={"memory_limit": memory_limit, "threads": str(threads), "preserve_insertion_order": "false"})
    spill_bytes = 0
    source_paths = [str(source) for source in sources]
    source_sql = "read_parquet(?, hive_partitioning=false)"
    ordered_sql = f"SELECT * FROM {source_sql} ORDER BY {time_field}, cycle_id, {ordinal}, {identity}"
    duplicate_identities = 0
    try:
        connection.execute("SET enable_progress_bar=false")
        connection.execute("SET enable_progress_bar_print=false")
        connection.execute("SET temp_directory=?", [str(job_temp / "spill")])
        if fault_hook:
            fault_hook("compaction_before_duckdb")
        duplicates = connection.execute(
            f"SELECT {identity}, count(*) FROM {source_sql} GROUP BY {identity} HAVING count(*) > 1", [source_paths]
        ).fetchall()
        duplicate_identities = len(duplicates)
        if duplicates:
            connection.register("duplicate_identities", pa.table({identity: [row[0] for row in duplicates]}))
            connection.execute(
                f"CREATE TEMP TABLE duplicate_rows AS SELECT DISTINCT source.* FROM {source_sql} AS source "
                f"JOIN duplicate_identities AS duplicate USING ({identity})", [source_paths]
            )
            conflict = connection.execute(
                f"SELECT {identity} FROM duplicate_rows GROUP BY {identity} HAVING count(*) > 1 LIMIT 1"
            ).fetchone()
            if conflict is not None:
                raise ValueError(f"compaction identity conflict: {identity}={conflict[0]}")
            ordered_sql = (
                f"SELECT * FROM (SELECT source.* FROM {source_sql} AS source "
                f"LEFT JOIN duplicate_identities AS duplicate USING ({identity}) WHERE duplicate.{identity} IS NULL "
                "UNION ALL SELECT * FROM duplicate_rows) "
                f"ORDER BY {time_field}, cycle_id, {ordinal}, {identity}"
            )
        writer = pq.ParquetWriter(temporary, schema, compression="zstd", use_dictionary=True,
                                  write_statistics=True, version="2.6")
        output_rows = 0
        try:
            reader = connection.execute(ordered_sql, [source_paths]).to_arrow_reader(batch_size=COMPACTION_BATCH_ROWS)
            for batch in reader:
                normalized = pa.Table.from_batches([batch]).cast(schema)
                writer.write_table(normalized, row_group_size=COMPACTION_BATCH_ROWS)
                output_rows += normalized.num_rows
        finally:
            writer.close()
        spill_bytes = _directory_bytes(job_temp / "spill")
        if fault_hook:
            fault_hook("compaction_during_duckdb")
    except BaseException:
        connection.close()
        shutil.rmtree(job_temp, ignore_errors=True)
        raise
    finally:
        connection.close()
    if not temporary.is_file():
        shutil.rmtree(job_temp, ignore_errors=True)
        raise ValueError("DuckDB compaction produced no output")
    try:
        with temporary.open("r+b") as handle:
            handle.flush()
            os.fsync(handle.fileno())
        timed = time.perf_counter_ns()
        logical_hash = _compaction_logical_hash(dataset, temporary, schema)
        logical_hash_ms = (time.perf_counter_ns() - timed) / 1_000_000
        timed = time.perf_counter_ns()
        _verify_compacted_file(temporary, schema, dataset, output_rows, logical_hash)
        if fault_hook:
            fault_hook("compaction_after_temp")
        relative = compact_relative(sources[0].relative_to(root).as_posix(), hour, logical_hash)
        target = _within(root, relative.as_posix())
        target.parent.mkdir(parents=True, exist_ok=True)
        from .compaction_work import publication
        commit_path = root / "compaction" / "commits" / f"{logical_hash}.json"
        # Maintenance ownership spans publication through marker commit. The intent
        # also names an orphan output so recovery need not enumerate old Parquet.
        with publication(root, commit_path, output=relative.as_posix()):
            pass  # Release the landing lock before potentially long output verification.
        if target.exists():
            _verify_compacted_file(target, schema, dataset, output_rows, logical_hash)
            temporary.unlink()
        else:
            os.replace(temporary, target)
            _fsync_directory(target.parent)
        verification_ms = (time.perf_counter_ns() - timed) / 1_000_000
    finally:
        shutil.rmtree(job_temp, ignore_errors=True)
    if fault_hook:
        fault_hook("compaction_after_publish")
        fault_hook("compaction_after_verification")
    output = {
        "relative_path": relative.as_posix(), "sha256": _sha256_file(target),
        "byte_size": target.stat().st_size, "row_count": output_rows, "dataset": dataset,
    }
    marker = {
        "schema_version": COMPACTION_VERSION,
        "logical_hash": logical_hash,
        "dataset": dataset,
        "sources": [source.relative_to(root).as_posix() for source in sorted(sources)],
        "output": output,
        "input_rows": input_rows,
        "input_uncompressed_bytes": input_uncompressed,
        "output_rows": output_rows,
        "duplicate_identities": duplicate_identities,
        "duplicates_reconciled": input_rows - output_rows,
        "engine": "duckdb",
        "duckdb_version": duckdb.__version__,
        "memory_limit": memory_limit,
        "temp_directory": (root / "compaction" / "temp").relative_to(root).as_posix(),
        "spill_bytes": spill_bytes,
        "time_bucket": hour,
        "bucket_state": bucket_state,
    }
    timed = time.perf_counter_ns()
    _atomic_json(root / "compaction" / "commits" / f"{logical_hash}.json", marker)
    from .active_part_index import notify
    notify(root, root / "compaction" / "commits" / f"{logical_hash}.json")
    commit_marker_ms = (time.perf_counter_ns() - timed) / 1_000_000
    if fault_hook:
        fault_hook("compaction_after_commit_before_retirement")
    return {**marker, "source_part_count": len(sources), "timing": {
        "logical_hash_ms": logical_hash_ms, "verification_ms": verification_ms, "commit_marker_ms": commit_marker_ms,
    }}


def _validate_records(records: list[dict[str, Any]], checkpoints: list[dict[str, Any]]) -> None:
    previous: dict[tuple[str, str, str], int] = {}
    for record in records:
        version = record.get("schema_version")
        expected = FRAME_FIELDS if version == FRAME_SCHEMA_VERSION else CONTROL_FIELDS if version == CONTROL_SCHEMA_VERSION else None
        if expected is None or set(record) != expected:
            raise ValueError("L2 record has unknown or missing fields")
        for field in ("venue", "market_type", "symbol", "venue_symbol", "cycle_id"):
            if not isinstance(record[field], str) or not record[field]:
                raise ValueError(f"invalid {field}")
        ordinal = _uint64(record["stream_ordinal"], "stream_ordinal")
        key = record["venue"], record["venue_symbol"], record["cycle_id"]
        if key in previous and ordinal <= previous[key]:
            raise ValueError("stream_ordinal must increase across frames and controls")
        previous[key] = ordinal
        if version == FRAME_SCHEMA_VERSION:
            _validate_frame(record)
        else:
            if record["event_type"] not in CONTROL_EVENTS:
                raise ValueError("invalid control event type")
            fields = ["venue", "market_type", "symbol", "venue_symbol", "cycle_id", "stream_ordinal", "event_type", "observed_time", "reason_code", "related_source_frame_id", "applied_through_source_frame_id"]
            if record["control_event_id"] != _hash_fields("microstructure.l2-control-event.v1", [(field, record[field]) for field in fields]):
                raise ValueError("control_event_id mismatch")
    for checkpoint in checkpoints:
        if set(checkpoint) != CHECKPOINT_FIELDS or checkpoint["derivation_version"] != CHECKPOINT_VERSION:
            raise ValueError("invalid checkpoint schema")
        _uint64(checkpoint["source_stream_ordinal"], "source_stream_ordinal")
        expected_hash = _hash_fields("microstructure.trusted-l2-book.v1", [
            ("bid_prices", checkpoint["bid_prices"]), ("bid_sizes", checkpoint["bid_sizes"]),
            ("ask_prices", checkpoint["ask_prices"]), ("ask_sizes", checkpoint["ask_sizes"]),
        ])
        if checkpoint["book_content_hash"] != expected_hash:
            raise ValueError("checkpoint content hash mismatch")


def _validate_frame(record: dict[str, Any]) -> None:
    if record["available_time"] < record["received_time"]:
        raise ValueError("available_time must be >= received_time")
    if len(record["bid_prices"]) != len(record["bid_sizes"]) or len(record["ask_prices"]) != len(record["ask_sizes"]):
        raise ValueError("L2 price/size vector length mismatch")
    content_fields = [
        "venue", "market_type", "symbol", "venue_symbol", "source", "event_type", "exchange_event_time_native", "exchange_event_time_unit",
        "first_update_id", "final_update_id", "previous_final_update_id", "last_update_id", "seq_id", "prev_seq_id", "deprecated_checksum",
        "update_id", "cross_sequence", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes",
    ]
    fact_hash = _hash_fields("microstructure.exact-l2-fact.v1", [(field, record[field]) for field in content_fields])
    if record["fact_content_hash"] != fact_hash:
        raise ValueError("fact_content_hash mismatch")
    occurrence_fields = ["venue", "market_type", "venue_symbol", "source", "event_type", "cycle_id", "stream_ordinal", "local_frame_ordinal", "received_time", "available_time", "fact_content_hash"]
    if record["source_frame_id"] != _hash_fields("microstructure.exact-l2-captured-occurrence.v1", [(field, record[field]) for field in occurrence_fields]):
        raise ValueError("source_frame_id mismatch")
    _uint64(record["local_frame_ordinal"], "local_frame_ordinal")
    for field in ("first_update_id", "final_update_id", "previous_final_update_id", "last_update_id", "seq_id", "prev_seq_id", "deprecated_checksum", "update_id", "cross_sequence"):
        if record[field] is not None:
            _int64(record[field], field)


def _partition(dataset: str, records: list[dict[str, Any]], schema: pa.Schema, time_field: str) -> list[tuple[str, pa.Schema, list[dict[str, Any]]]]:
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for record in records:
        date = datetime.fromtimestamp(record[time_field] / 1000, tz=timezone.utc).date().isoformat()
        groups.setdefault((record["venue"], record["symbol"], date), []).append(record)
    return [(dataset, schema, sorted(group, key=lambda row: (row.get("available_time", row.get("observed_time", row.get("checkpoint_time"))), row["cycle_id"], int(row.get("stream_ordinal", row.get("source_stream_ordinal")))))) for _, group in sorted(groups.items())]


def _publish_group(root: Path, dataset: str, schema: pa.Schema, records: list[dict[str, Any]], batch_hash: str, fault_hook: FaultHook | None) -> dict[str, Any]:
    first = records[0]
    time_field = "available_time" if dataset == "frames" else "observed_time" if dataset == "controls" else "checkpoint_time"
    date = datetime.fromtimestamp(first[time_field] / 1000, tz=timezone.utc).date().isoformat()
    minimum = records[0].get("stream_ordinal", records[0].get("source_stream_ordinal"))
    maximum = records[-1].get("stream_ordinal", records[-1].get("source_stream_ordinal"))
    relative = l2_part_relative(dataset, first['venue'], first['symbol'], date, minimum, maximum, batch_hash)
    target = _within(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = python_temporary(target)
    if temporary.exists():
        temporary.unlink()
    table = _table(records, schema)
    pq.write_table(table, temporary, compression="zstd", use_dictionary=["venue", "market_type", "symbol", "venue_symbol", "source", "event_type"], write_statistics=True, row_group_size=100_000, version="2.6")
    with temporary.open("r+b") as handle:
        handle.flush()
        os.fsync(handle.fileno())
    _verify_table(temporary, schema, table)
    if fault_hook:
        fault_hook("after_temp_file")
    if target.exists():
        _verify_table(target, schema, table)
        temporary.unlink()
    else:
        os.replace(temporary, target)
        _fsync_directory(target.parent)
    if fault_hook:
        fault_hook("after_parquet_publish")
    digest = _sha256_file(target)
    return {"relative_path": relative, "sha256": digest, "byte_size": target.stat().st_size, "row_count": len(records), "dataset": dataset}


def _table(records: list[dict[str, Any]], schema: pa.Schema) -> pa.Table:
    columns = []
    for field in schema:
        values = [record[field.name] for record in records]
        if pa.types.is_int64(field.type):
            values = [None if value is None else _int64(value, field.name) for value in values]
        elif pa.types.is_uint64(field.type):
            values = [_uint64(value, field.name) for value in values]
        columns.append(pa.array(values, type=field.type))
    return pa.Table.from_arrays(columns, schema=schema)


def _verify_table(path: Path, schema: pa.Schema, expected: pa.Table) -> None:
    parquet = pq.ParquetFile(path)
    _verify_schema(parquet, schema)
    if parquet.metadata.num_rows != expected.num_rows:
        raise ValueError("published L2 Parquet schema/row count mismatch")
    offset = 0
    for batch in parquet.iter_batches(batch_size=COMPACTION_BATCH_ROWS):
        if not pa.Table.from_batches([batch]).equals(expected.slice(offset, batch.num_rows)):
            raise ValueError("published L2 Parquet round trip changed exact facts")
        offset += batch.num_rows
    if offset != expected.num_rows:
        raise ValueError("published L2 Parquet round trip changed exact facts")


def _verify_schema(parquet: pq.ParquetFile, schema: pa.Schema) -> None:
    observed = parquet.schema_arrow
    same_types = all(_same_type(left.type, right.type) for left, right in zip(observed, schema, strict=True))
    if observed.names != schema.names or observed.metadata != schema.metadata or not same_types:
        raise ValueError("published L2 Parquet schema/row count mismatch")


def _same_type(left: pa.DataType, right: pa.DataType) -> bool:
    if pa.types.is_list(left) and pa.types.is_list(right):
        return left.value_type.equals(right.value_type)
    return left.equals(right)


def _verify_file(path: Path, item: Mapping[str, Any]) -> None:
    if not path.is_file() or path.stat().st_size != item["byte_size"] or _sha256_file(path) != item["sha256"]:
        raise ValueError("committed L2 Parquet file failed verification")
    if pq.ParquetFile(path).metadata.num_rows != item["row_count"]:
        raise ValueError("committed L2 Parquet row count mismatch")


def _output(marker: Mapping[str, Any], commit_path: Path) -> dict[str, Any]:
    return {
        "schema_version": "l2-parquet-landing-output-v1", "batch_id": marker["batch_id"],
        "spool_sha256": marker["spool_sha256"], "rows_written": marker["rows_written"], "files": marker["files"],
        "commit_marker": str(commit_path.resolve()), "commit_marker_sha256": _sha256_file(commit_path),
    }


def _group_output(segment: Mapping[str, Any], marker: Mapping[str, Any], commit_path: Path) -> dict[str, Any]:
    return {
        "schema_version": "l2-parquet-landing-output-v1", "batch_id": segment["batch_id"],
        "spool_sha256": segment["spool_sha256"], "rows_written": segment["rows_written"], "files": marker["files"],
        "commit_marker": str(commit_path.resolve()), "commit_marker_sha256": _sha256_file(commit_path),
    }


def _committed_output(
    root: Path, document: Mapping[str, Any], spool_sha256: str,
    commit_index: Mapping[str, Path] | None = None,
) -> dict[str, Any] | None:
    batch_hash = document["batch_id"].split(":", 1)[1]
    legacy_path = root / "commits" / f"{batch_hash}.json"
    if legacy_path.is_file():
        marker = json.loads(legacy_path.read_text(encoding="utf-8"))
        if marker["batch_id"] != document["batch_id"] or marker["spool_sha256"] != spool_sha256:
            raise ValueError("commit marker conflicts with spool batch")
        _verify_landing_retry(root, marker["files"])
        return _output(marker, legacy_path)
    candidates = ([commit_index[document["batch_id"]]] if commit_index is not None and document["batch_id"] in commit_index
                  else [] if commit_index is not None else (root / "commits").glob("group-*.json"))
    for commit_path in candidates:
        marker = json.loads(commit_path.read_text(encoding="utf-8"))
        for segment in marker.get("segments", []):
            if segment.get("batch_id") != document["batch_id"]:
                continue
            if segment.get("spool_sha256") != spool_sha256:
                raise ValueError("group commit marker conflicts with spool batch")
            _verify_landing_retry(root, marker["files"])
            return _group_output(segment, marker, commit_path)
    return None


def _verify_landing_retry(root: Path, files: Sequence[dict[str, Any]]) -> None:
    # Only recovery of an already committed batch needs lineage; new landing is O(batch).
    try:
        for item in files:
            _verify_file(root / item["relative_path"], item)
        return
    except (OSError, ValueError):
        active, nodes = _resolve_compaction_lineage(root)
        for item in files:
            source = _within(root, item["relative_path"])
            if nodes.get(source) != item:
                raise ValueError("landing retry descriptor conflicts with lineage")
            if source in active:
                _verify_file(source, item)
        for source in sorted(active):
            _verify_file(source, nodes[source])


def _build_commit_index(root: Path, batch_ids: set[str] | None = None) -> dict[str, Path]:
    index: dict[str, Path] = {}
    for commit_path in (root / "commits").glob("group-*.json"):
        marker = json.loads(commit_path.read_text(encoding="utf-8"))
        for segment in marker.get("segments", []):
            batch_id = segment.get("batch_id")
            if isinstance(batch_id, str) and (batch_ids is None or batch_id in batch_ids):
                index[batch_id] = commit_path
    return index


def _pending_batch_ids(spool_root: Path) -> set[str]:
    root = Path(spool_root)
    return {read_spool(path)[0]["batch_id"] for pattern in ("pending/*.json", "*/pending/*.json") for path in root.glob(pattern)}


def _protocol_write(stdout: TextIO, value: Mapping[str, Any]) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")), file=stdout, flush=True)


def _response(request_id: str | None, *, result: Any = None, error: Exception | None = None) -> dict[str, Any]:
    response: dict[str, Any] = {"protocol_version": PROTOCOL_VERSION, "request_id": request_id, "ok": error is None}
    if error is None:
        response["result"] = result
    else:
        response.update(error=str(error), error_type=type(error).__name__)
    return response


def _spool_path(root: Path, value: Any) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("segment path must be a non-empty string")
    target = Path(value).resolve()
    if target == root or root not in target.parents:
        raise ValueError("segment path escapes configured spool root")
    return target


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _WindowsProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _GET_CURRENT_PROCESS = ctypes.WinDLL("kernel32").GetCurrentProcess
    _GET_CURRENT_PROCESS.argtypes = []
    _GET_CURRENT_PROCESS.restype = wintypes.HANDLE
    _GET_PROCESS_MEMORY_INFO = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    _GET_PROCESS_MEMORY_INFO.argtypes = [wintypes.HANDLE, ctypes.POINTER(_WindowsProcessMemoryCounters), wintypes.DWORD]
    _GET_PROCESS_MEMORY_INFO.restype = wintypes.BOOL


def _process_metrics(commit_index_size: int = 0, request_count: int = 0) -> dict[str, int | float | str]:
    rss = peak_rss = 0
    if os.name == "nt":
        counters = _WindowsProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if _GET_PROCESS_MEMORY_INFO(_GET_CURRENT_PROCESS(), ctypes.byref(counters), counters.cb):
            rss = counters.WorkingSetSize
            peak_rss = counters.PeakWorkingSetSize
    elif sys.platform == "linux":
        # getrusage retains a pre-exec parent's high-water mark. /proc describes
        # this executable's address space, which is the measured worker scope.
        memory = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
        rss = int(memory["VmRSS"].split()[0]) * 1024
        peak_rss = int(memory["VmHWM"].split()[0]) * 1024
    else:
        import resource
        peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        rss = peak_rss
    pool = pa.default_memory_pool()
    return {
        "pid": os.getpid(), "cpu_seconds": time.process_time(), "rss_bytes": rss, "peak_rss_bytes": peak_rss,
        "pyarrow_version": pa.__version__, "arrow_memory_backend": pool.backend_name,
        "arrow_bytes_allocated": pool.bytes_allocated(), "arrow_max_memory": pool.max_memory(),
        "arrow_total_bytes_allocated": pool.total_bytes_allocated(), "arrow_num_allocations": pool.num_allocations(),
        "request_count": request_count, "commit_index_size": commit_index_size,
    }


def _atomic_json(target: Path, value: Any) -> None:
    from .node_role import require_factual_write
    require_factual_write(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = python_temporary(target)
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with temporary.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)
    _fsync_directory(target.parent)


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _hash_fields(domain: str, fields: Sequence[tuple[str, Any]]) -> str:
    digest = hashlib.sha256()
    for value in [domain, *[part for name, value in fields for part in (name, json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))]]:
        data = value.encode("utf-8")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _compaction_logical_hash(dataset: str, path: Path, schema: pa.Schema) -> str:
    """Preserve the v1 whole-list JSON identity with two bounded Parquet passes."""
    def encoded_rows():
        parquet = pq.ParquetFile(path)
        _verify_schema(parquet, schema)
        for batch in parquet.iter_batches(batch_size=COMPACTION_BATCH_ROWS):
            for row in batch.to_pylist():
                yield json.dumps(_json_rows([row])[0], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")

    row_count = pq.ParquetFile(path).metadata.num_rows
    rows_length = 2 + max(0, row_count - 1) + sum(len(row) for row in encoded_rows())
    digest = hashlib.sha256()
    for value in ("microstructure.l2-compaction-logical.v1", "dataset", json.dumps(dataset, ensure_ascii=False, sort_keys=True, separators=(",", ":")), "rows"):
        data = value.encode("utf-8")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    digest.update(rows_length.to_bytes(8, "big"))
    digest.update(b"[")
    for index, row in enumerate(encoded_rows()):
        if index:
            digest.update(b",")
        digest.update(row)
    digest.update(b"]")
    return digest.hexdigest()


def _verify_compacted_file(path: Path, schema: pa.Schema, dataset: str, rows: int, logical_hash: str) -> None:
    parquet = pq.ParquetFile(path)
    _verify_schema(parquet, schema)
    if parquet.metadata.num_rows != rows or _compaction_logical_hash(dataset, path, schema) != logical_hash:
        raise ValueError("published L2 Parquet round trip changed exact facts")


def _directory_bytes(directory: Path) -> int:
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file()) if directory.exists() else 0


def _compacted_files(root: Path):
    for dataset in ("l2", "controls", "checkpoints"):
        yield from (root / dataset).rglob("compact-*.parquet")


def _clean_uncommitted_compaction_work(root: Path, nodes: Mapping[Path, dict[str, Any]], *,
                                     published: Sequence[Path] | None = None) -> dict[str, Any]:
    """The compaction lock proves no job is live; immutable lineage proves what is committed."""
    removed_temp: list[str] = []
    temporary = root / "compaction" / "temp"
    if temporary.exists():
        for child in temporary.iterdir():
            removed_temp.append(child.relative_to(root).as_posix())
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    removed_published: list[str] = []
    for source in _compacted_files(root) if published is None else published:
        resolved = source.resolve()
        if resolved not in nodes:
            removed_published.append(source.relative_to(root).as_posix())
            source.unlink()
    return {"stale_temp_removed": removed_temp, "published_uncommitted_removed": removed_published}


def _source_hour(source: Path, dataset: str) -> str | None:
    return _source_metadata(source, dataset)[0]


def _source_metadata(source: Path, dataset: str) -> tuple[str | None, int, int]:
    schema = {"frames": FRAME_SCHEMA, "controls": CONTROL_SCHEMA, "checkpoints": CHECKPOINT_SCHEMA}[dataset]
    field = "available_time" if dataset == "frames" else "observed_time" if dataset == "controls" else "checkpoint_time"
    parquet = pq.ParquetFile(source)
    _verify_schema(parquet, schema)
    index = schema.get_field_index(field)
    bounds = []
    rows = parquet.metadata.num_rows
    uncompressed = sum(parquet.metadata.row_group(i).total_byte_size for i in range(parquet.metadata.num_row_groups))
    for group in range(parquet.metadata.num_row_groups):
        statistics = parquet.metadata.row_group(group).column(index).statistics
        if statistics is None or not statistics.has_min_max:
            return None, rows, uncompressed
        bounds.extend((statistics.min, statistics.max))
    del parquet
    hours = {value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H") for value in bounds if isinstance(value, datetime)}
    return (hours.pop() if len(hours) == 1 else None), rows, uncompressed


def _int64(value: Any, field: str) -> int:
    if not isinstance(value, str) or not value or value.lstrip("-").isdigit() is False:
        raise ValueError(f"L2_SCHEMA_INTEGER:{field}")
    parsed = int(value)
    if parsed < I64_MIN or parsed > I64_MAX:
        raise ValueError(f"L2_SCHEMA_INT64_RANGE:{field}")
    return parsed


def _uint64(value: Any, field: str) -> int:
    if not isinstance(value, str) or not value.isdigit():
        raise ValueError(f"L2_SCHEMA_UINT64:{field}")
    parsed = int(value)
    if parsed > U64_MAX:
        raise ValueError(f"L2_SCHEMA_UINT64_RANGE:{field}")
    return parsed


def _sha256_file(path: Path, *, maximum_bytes: int | None = None) -> str:
    if maximum_bytes is not None and maximum_bytes < 0:
        raise ValueError("invalid bounded hash capacity")
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024 if maximum_bytes is None else min(1024 * 1024, maximum_bytes-total+1)):
            total += len(chunk)
            if maximum_bytes is not None and total > maximum_bytes:
                raise ValueError("file exceeds bounded hash capacity")
            digest.update(chunk)
    return digest.hexdigest()


def _json_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{key: _millis(value) if isinstance(value, datetime) else value for key, value in row.items()} for row in rows]


def _within(root: Path, relative: str) -> Path:
    root = root.resolve()
    target = (root / relative).resolve()
    if target != root and root not in target.parents:
        raise ValueError("path escapes L2 dataset root")
    return target


def _read_matching(root: Path, venue: str, venue_symbol: str, *, committed: set[Path] | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not root.exists():
        return rows
    dataset_root = root.parent
    if committed is None:
        committed = _active_files(dataset_root)
    for source in root.rglob("*.parquet"):
        if source.resolve() not in committed:
            continue
        for row in pq.ParquetFile(source).read().to_pylist():
            if row["venue"] == venue and row["venue_symbol"] == venue_symbol:
                rows.append(row)
    return rows


WINDOWS_LINEAGE = os.name == "nt"


def path_identity(relative: str, *, windows: bool) -> str:
    """Match Path identity for canonical relative paths without changing their spelling."""
    return relative.lower() if windows else relative


def _lineage_path(root: Path, relative: str) -> Path:
    path = _within(root, relative)
    if path_identity(path.relative_to(root).as_posix(), windows=WINDOWS_LINEAGE) != path_identity(relative, windows=WINDOWS_LINEAGE):
        raise ValueError("COMPACTION_LINEAGE_CONFLICT: noncanonical path")
    return path


def _resolve_compaction_lineage(root: Path, *, landing_markers: Sequence[Path] | None = None,
                                compaction_markers: Sequence[Path] | None = None,
                                timing: dict[str, float] | None = None) -> tuple[set[Path], dict[Path, dict[str, Any]]]:
    """Resolve immutable commits without consulting historical file contents."""
    started = time.perf_counter()
    marker_read_parse_ms = 0.0

    def read_marker(path):
        nonlocal marker_read_parse_ms
        before = time.perf_counter()
        value = json.loads(path.read_text(encoding="utf-8"))
        marker_read_parse_ms += (time.perf_counter() - before) * 1000
        return value

    # Snapshot replacements first so every referenced landing marker is visible.
    if compaction_markers is None:
        compaction_markers = sorted((root / "compaction" / "commits").glob("*.json"))
    if landing_markers is None:
        landing_markers = sorted((root / "commits").glob("*.json"))
    active: set[Path] = set()
    nodes: dict[Path, dict[str, Any]] = {}

    def register(item: dict[str, Any]) -> Path:
        path = _lineage_path(root, item["relative_path"])
        if path.suffix != ".parquet" or item["dataset"] != _dataset_for_path(root, path):
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: invalid dataset descriptor")
        if path in nodes and nodes[path] != item:
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: incompatible file descriptors")
        nodes[path] = item
        return path

    for marker_path in landing_markers:
        marker = read_marker(marker_path)
        active.update(register(item) for item in marker["files"])

    sources_by_output: dict[Path, set[Path]] = {}
    consumer: dict[Path, Path] = {}
    for marker_path in compaction_markers:
        marker = read_marker(marker_path)
        if marker.get("schema_version") != COMPACTION_VERSION:
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: invalid compaction commit marker")
        output = register(marker["output"])
        sources = {_lineage_path(root, relative) for relative in marker["sources"]}
        if (not sources or len(sources) != len(marker["sources"]) or output in sources
                or output in active or output in sources_by_output):
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: reused output or invalid sources")
        if marker["dataset"] != nodes[output]["dataset"]:
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: output dataset mismatch")
        sources_by_output[output] = sources
        for source in sources:
            if source in consumer:
                raise ValueError("COMPACTION_LINEAGE_CONFLICT: source consumed twice")
            consumer[source] = output

    for source, output in consumer.items():
        if source not in nodes or nodes[source]["dataset"] != nodes[output]["dataset"]:
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: unknown source or dataset mismatch")

    remaining = {output: len(sources) for output, sources in sources_by_output.items()}
    ready = deque(sorted(active))
    applied = 0
    while ready:
        source = ready.popleft()
        output = consumer.get(source)
        if output is None:
            continue
        remaining[output] -= 1
        if remaining[output] == 0:
            active.difference_update(sources_by_output[output])
            active.add(output)
            ready.append(output)
            applied += 1
    if applied != len(sources_by_output):
        raise ValueError("COMPACTION_LINEAGE_CONFLICT: cyclic or unreachable replacement")
    if timing is not None:
        timing["marker_read_parse_ms"] = marker_read_parse_ms
        timing["lineage_graph_ms"] = (time.perf_counter() - started) * 1000 - marker_read_parse_ms
    return active, nodes


def _active_descriptors(root: Path, *, authoritative: bool = False):
    from .active_part_rebuild import authoritative_descriptors
    if authoritative:
        active, nodes = authoritative_descriptors(root)
    else:
        from .active_part_index import ActivePartIndex
        try:
            with _compaction_lock(root), contextlib.closing(ActivePartIndex(root, reconcile=True)) as index:
                active, nodes = index.active()
        except (OSError, sqlite3.Error):
            active, nodes = authoritative_descriptors(root)
    return active, nodes


def _active_files(root: Path, *, authoritative: bool = False) -> set[Path]:
    active, nodes = _active_descriptors(root, authoritative=authoritative)
    for path in sorted(active):
        _verify_file(path, nodes[path])
    return active


def _retire_compaction_group(root: Path, output: Mapping[str, Any], sources: Sequence[Path],
                             fault_hook: FaultHook | None = None) -> None:
    marker_path = root / "compaction" / "commits" / f"{output['logical_hash']}.json"
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    relative_sources = [source.relative_to(root).as_posix() for source in sorted(sources)]
    if (marker.get("schema_version") != COMPACTION_VERSION or marker.get("sources") != relative_sources
            or marker.get("output") != output["output"]):
        raise ValueError("COMPACTION_LINEAGE_CONFLICT: durable group marker mismatch")
    _verify_file(_within(root, marker["output"]["relative_path"]), marker["output"])
    for source in sources:
        source.unlink(missing_ok=True)
        if fault_hook:
            fault_hook("compaction_during_source_retirement")


def _retire_resolved_sources(active: set[Path], nodes: Mapping[Path, dict[str, Any]], *, max_parts: int,
                             fault_hook: FaultHook | None = None) -> tuple[int, int]:
    present = sorted(path for path in nodes.keys() - active if path.exists())
    if not present:
        return 0, 0
    # Resolved lineage proves every inactive node terminates at an active compacted output.
    for path in sorted(path for path in active if path.name.startswith("compact-")):
        _verify_file(path, nodes[path])
    selected = present[:max_parts]
    for path in selected:
        path.unlink()
        if fault_hook:
            fault_hook("compaction_during_source_retirement")
    return len(selected), len(present) - len(selected)


def _retire_committed_sources(root: Path, fault_hook: FaultHook | None = None) -> None:
    active, nodes = _resolve_compaction_lineage(root)
    # Administrative recovery verifies the entire current truth before broad retirement.
    for path in sorted(active):
        _verify_file(path, nodes[path])
    inactive = nodes.keys() - active
    for path in sorted(inactive):
        path.unlink(missing_ok=True)
        if fault_hook:
            fault_hook("compaction_during_source_retirement")


def _dataset_for_path(root: Path, source: Path) -> str:
    relative = source.relative_to(root).parts
    if relative[:2] == ("l2", "schema_v1"):
        return "frames"
    if relative and relative[0] in {"controls", "checkpoints"}:
        return relative[0]
    raise ValueError(f"unknown L2 dataset path: {source}")


def _millis(value: Any) -> int:
    if not isinstance(value, datetime):
        return int(value)
    delta = value.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000


def _decimal_zero(value: str) -> bool:
    return value.replace("0", "").replace(".", "").replace("-", "") == ""


def _view(state: dict[str, dict[str, str]], row: Mapping[str, Any]) -> dict[str, Any] | None:
    if not state["bids"] or not state["asks"]:
        return None
    return {
        "available_time": _millis(row.get("available_time", row.get("observed_time"))),
        "best_bid": max(state["bids"], key=Decimal),
        "best_ask": min(state["asks"], key=Decimal),
    }


def main(argv: Sequence[str] | None = None, *, stdout: TextIO = sys.stdout, stderr: TextIO = sys.stderr) -> int:
    parser = argparse.ArgumentParser(description="Exact L2 Parquet persistence bridge")
    sub = parser.add_subparsers(dest="command", required=True)
    write = sub.add_parser("write")
    write.add_argument("--input", type=Path, required=True)
    write.add_argument("--root", type=Path, required=True)
    verify = sub.add_parser("verify")
    verify.add_argument("--root", type=Path, required=True)
    verify.add_argument("--relative-path", action="append", required=True)
    compact = sub.add_parser("compact")
    compact.add_argument("--root", type=Path, required=True)
    compact.add_argument("--target-bytes", type=int, default=128 * 1024 * 1024)
    compact.add_argument("--target-rows", type=int, default=700_000)
    compact.add_argument("--max-groups", type=int, default=COMPACTION_MAX_GROUPS)
    compact.add_argument("--hard-rows", type=int, default=COMPACTION_HARD_ROWS)
    compact.add_argument("--hard-uncompressed-bytes", type=int, default=COMPACTION_HARD_UNCOMPRESSED_BYTES)
    compact.add_argument("--hard-source-parts", type=int, default=COMPACTION_HARD_SOURCE_PARTS)
    compact.add_argument("--memory-limit", default=DUCKDB_MEMORY_LIMIT)
    compact.add_argument("--threads", type=int, default=DUCKDB_THREADS)
    compact.add_argument("--force", action="store_true")
    server = sub.add_parser("serve")
    server.add_argument("--spool-root", type=Path, required=True)
    server.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            return serve(args.spool_root, args.root, stdin=sys.stdin, stdout=stdout, stderr=stderr)
        if args.command == "write":
            output = write_spool(args.input, args.root)
        elif args.command == "verify":
            output = verify_dataset(args.root, args.relative_path)
        else:
            start_metrics = _process_metrics()
            pa.set_cpu_count(1)
            output = compact_dataset(args.root, target_bytes=args.target_bytes, target_rows=args.target_rows, force=args.force,
                                     max_groups=args.max_groups,
                                     hard_rows=args.hard_rows, hard_uncompressed_bytes=args.hard_uncompressed_bytes,
                                     hard_source_parts=args.hard_source_parts, memory_limit=args.memory_limit, threads=args.threads)
            output["metrics"] = {**_process_metrics(), "start_rss_bytes": start_metrics["rss_bytes"]}
        print(json.dumps(output, ensure_ascii=False, sort_keys=True, separators=(",", ":")), file=stdout)
        return 0
    except (OSError, ValueError, json.JSONDecodeError, pa.ArrowException) as exc:
        print(json.dumps({"error": str(exc), "error_type": type(exc).__name__}, sort_keys=True), file=stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
