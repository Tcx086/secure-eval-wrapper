"""Offline certification harness. Calls the unchanged authoritative replay API.

Evidence is outside the checkout; input Parquet and immutable markers are read-only.
SQLite stores scalar event digests, never full payloads or completed-window outputs.
"""
import argparse
import cProfile
import gc
import hashlib
import inspect
import json
import os
from pathlib import Path
import pstats
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime

import psutil
import pyarrow as pa

from backtest.discovery.data import l2_persistence as persistence
from backtest.discovery.data.l2_replay_reader import replay

COMMIT = "f542e0f7319cfda3670e6798631dd0463687cb8d"
PRIOR = EVIDENCE = ROOT = None  # Explicit offline CLI inputs; tests bind isolated fixtures.
REPO = Path(__file__).resolve().parents[2]
PROCESS = psutil.Process()
MIN_FREE_BYTES = 4 * 1024**3


def disk_preflight():
    """Require scratch headroom on each volume before a fresh validation."""
    scratch = Path(tempfile.gettempdir())
    stale = sorted(str(path) for path in (*scratch.glob("l2-authority-*"), *EVIDENCE.glob("*.tmp"),
                                          *EVIDENCE.glob("*.sqlite-*"),
                                          *(path for path in (EVIDENCE / "temp").rglob("*") if path.is_file())))
    volumes = {os.stat(path).st_dev: path for path in (EVIDENCE, scratch)}
    free = {str(path): shutil.disk_usage(path).free for path in volumes.values()}
    if any(available < MIN_FREE_BYTES for available in free.values()):
        raise ValueError(f"CAPACITY_TEMP_DISK_BELOW_4_GIB: {free}; stale={stale}")
    return {"free_bytes": free, "stale_previous_capacity_temp": stale}


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def save(path, value):
    path = Path(path)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2), encoding="utf-8")
    os.replace(temp, path)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      default=lambda x: persistence._millis(x) if isinstance(x, datetime) else str(x)).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def file_hash(path):
    return persistence._sha256_file(Path(path))


def deep_size(obj, seen=None):
    seen = set() if seen is None else seen
    if id(obj) in seen:
        return 0
    seen.add(id(obj))
    size = sys.getsizeof(obj)
    if isinstance(obj, dict):
        size += sum(deep_size(k, seen) + deep_size(v, seen) for k, v in obj.items())
    elif isinstance(obj, (list, tuple, set)):
        size += sum(deep_size(v, seen) for v in obj)
    return size


def book_state(book):
    latest = book.latest or {}
    fields = ("cycle_id", "stream_ordinal", "venue", "venue_symbol", "symbol", "source",
              "received_time", "available_time", "final_update_id", "seq_id", "update_id", "cross_sequence")
    state = {"trust": book.trust, "book_hash": book.content_hash(),
            "latest": {k: latest.get(k) for k in fields},
            "buffer_digest": digest(book.buffer), "buffer_count": len(book.buffer),
            "bootstrap_cycle": book.bootstrap_cycle if book.venue == "binance" else None,
            "overflow": book.overflow}
    return json.loads(encode(state))


def memory():
    info = PROCESS.memory_info()
    if os.name == "nt":
        peak = info.peak_wset
    else:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    return {"rss": info.rss, "peak_rss": peak,
            "private": getattr(info, "private", None), "arrow_allocated": pa.total_allocated_bytes(),
            "arrow_high_water": pa.default_memory_pool().max_memory()}


def identity(config):
    """Hash factual inputs and source on every process start/resume; fail closed."""
    source = read(EVIDENCE / "validation-source.json")
    actual = {name: file_hash(REPO / name) for name in source}
    if actual != source:
        raise ValueError("SOURCE_CHANGED")
    authority = hashlib.sha256()
    count = 0
    for folder in (ROOT / "commits", ROOT / "compaction/commits"):
        for path in sorted(folder.glob("*.json")):
            authority.update(encode([path.relative_to(ROOT).as_posix(), file_hash(path)]))
            count += 1
    for item in read(PRIOR / "l2-authority-audit.json")["files"]:
        path = ROOT / item["relative_path"]
        current = file_hash(path)
        if current != item["sha256"]:
            raise ValueError("AUTHORITY_FILE_CHANGED")
        authority.update(encode([item["relative_path"], current]))
    commit = subprocess.check_output(["git", "-c", "safe.directory=" + REPO.as_posix(),
                                      "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()
    return {"source_commit": commit, "source_digest": digest(actual),
            "authority_digest": authority.hexdigest(), "marker_count": count,
            "harness_digest": file_hash(__file__), "config_digest": digest(config)}


def check_resume(saved, current):
    if saved != current:
        raise ValueError("RESUME_IDENTITY_MISMATCH")


def open_reference(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA cache_size=-4096")
    db.execute("CREATE TABLE IF NOT EXISTS facts (ordinal INTEGER PRIMARY KEY, t INTEGER, payload TEXT, decision TEXT, output TEXT, rejected INTEGER, kind TEXT)")
    return db


class Trace:
    def __init__(self, db, *, reference, start=0, end=0, expected=0):
        self.db, self.reference, self.start, self.end = db, reference, start, end
        self.count = self.rejected = 0
        self.batch = []
        self.trace_hash = hashlib.sha256()
        self.exact_hash = hashlib.sha256()
        self.last = None
        self.first_ordinal = self.last_ordinal = None
        self.final_state = None
        self.components = {}
        self.profile = cProfile.Profile()
        self.profiled = False
        self.profile_events = 0
        self.expected = expected
        self.cursor = None if reference else db.execute(
            "SELECT ordinal,t,payload,decision,output,rejected,kind FROM facts WHERE t>=? AND t<=? ORDER BY ordinal", (start, end))

    def append(self, decision):
        frame = inspect.currentframe().f_back
        try:
            assert frame.f_code.co_name == "replay"
            local = frame.f_locals
            row, book = local["row"], local["book"]
            ordinal = int(row["stream_ordinal"])
            fact = (ordinal, row["replay_time"], digest(row), digest(decision),
                    digest(book.view(row["replay_time"])), int(not decision["accepted"]), row["event_type"])
            if self.reference:
                self.batch.append(fact)
                if len(self.batch) == 512:
                    self.flush()
            else:
                expected = self.cursor.fetchone()
                if fact != expected:
                    raise AssertionError({"equivalence_mismatch": ordinal, "actual": fact, "expected": expected})
            if self.last_ordinal is not None and ordinal <= self.last_ordinal:
                raise AssertionError("NON_MONOTONIC_STREAM_ORDINAL")
            self.first_ordinal = ordinal if self.first_ordinal is None else self.first_ordinal
            self.last_ordinal = ordinal
            self.count += 1
            self.rejected += not decision["accepted"]
            self.trace_hash.update(json.dumps(decision, sort_keys=True).encode())
            self.exact_hash.update(encode(fact))
            self.last = decision
            if self.count == 1:
                descriptors = local["descriptors"]
                sample = list(descriptors.items())[:1000]
                self.components = {"authority_entries": len(descriptors),
                    "authority_dict_shallow_bytes": sys.getsizeof(descriptors),
                    "authority_sample_1000_deep_bytes": deep_size(sample),
                    "locator_batch_limit": 512, "trace_retained_decisions": 1}
            if self.count % 10000 == 0 or self.count == self.expected:
                self.components.update(book_deep_bytes=deep_size(book.__dict__),
                    book_levels=sum(len(x) for x in book.sides.values()),
                    row_group_cache=local["payload_group"].cache_info()._asdict(),
                    parquet_metadata_entries=len(local["metadata"]),
                    parquet_footer_bytes=sum(x.serialized_size for x in local["metadata"].values()),
                    row_offsets_deep_bytes=deep_size(local["row_offsets"]), memory=memory())
                self.final_state = book_state(book)
                save(EVIDENCE / "current-progress.json", {"pid": os.getpid(), "created": PROCESS.create_time(),
                     "events": self.count, "reference": self.reference, "start": self.start, "end": self.end,
                     "at": time.time(), "memory": memory()})
            # Bounded cProfile samples of real dense traffic; not whole-run profiler overhead.
            if self.reference and self.count in (10000, 100000):
                self.profile.enable(); self.profiled = True
            elif self.reference and self.count in (11000, 101000):
                self.profile.disable(); self.profiled = False; self.profile_events += 1000
            if self.count == self.expected:
                self.final_state = book_state(book)
        finally:
            del frame

    def flush(self):
        self.db.executemany("INSERT INTO facts VALUES (?,?,?,?,?,?,?)", self.batch)
        self.db.commit()
        self.batch.clear()

    def summary(self):
        self.profile.disable()
        if self.reference:
            self.flush()
        else:
            assert self.cursor.fetchone() is None, "MISSING_WINDOW_EVENTS"
        return {"count": self.count, "rejected": self.rejected, "trace_digest": self.trace_hash.hexdigest(),
                "exact_digest": self.exact_hash.hexdigest(), "first_ordinal": self.first_ordinal,
                "last_ordinal": self.last_ordinal, "last": self.last, "final_state": self.final_state,
                "components": self.components}


def lane_name(lane):
    return lane.replace("|", "-")


def baseline(lane):
    venue, symbol = lane.split("|")
    tag = lane_name(lane)
    config = {"mode": "baseline", "lane": lane, "duckdb": "256MB", "threads": 1}
    ident = identity(config)
    db_path = EVIDENCE / f"reference-{tag}.sqlite"
    if db_path.exists():
        raise ValueError("REFERENCE_ALREADY_EXISTS: inspect recorded owner/result")
    audited = read(PRIOR / "l2-authority-audit.json")["lanes"][lane]
    end = max(audited["frames"]["last_time_ms"], audited["controls"]["last_time_ms"])
    count = audited["frames"]["rows"] + audited["controls"]["rows"]
    db = open_reference(db_path)
    trace = Trace(db, reference=True, expected=count)
    metrics = {}
    started = time.perf_counter()
    output = replay(ROOT, venue=venue, venue_symbol=symbol, start_ms=0, end_ms=end,
                    authoritative=True, metrics=metrics, trace=trace)
    runtime = time.perf_counter() - started
    result = trace.summary()
    assert len(output) == result["count"] == count
    assert result["trace_digest"] == read(PRIOR / f"replay-{tag}.json")["full_trace"]["trace_sha256"]
    sample = output[:1000]
    result.update(identity=ident, lane=lane, end=end, result="PASS", runtime_seconds=runtime,
                  metrics=metrics, retained_output_count=len(output), output_list_bytes=sys.getsizeof(output),
                  output_sample_count=len(sample), output_sample_deep_bytes=deep_size(sample),
                  decision_sample_deep_bytes=deep_size(trace.last), memory_with_output=memory())
    profile = pstats.Stats(trace.profile)
    result["profile"] = {"sample_events": trace.profile_events, "sample_seconds": profile.total_tt,
        "top_cumulative": [{"function": str(k), "calls": v[1], "self_seconds": v[2], "cumulative_seconds": v[3]}
                           for k, v in sorted(profile.stats.items(), key=lambda item: item[1][3], reverse=True)[:35]]}
    trace.profile.dump_stats(str(EVIDENCE / f"profile-{tag}.pstats"))
    del sample, output
    gc.collect()
    result["memory_after_release"] = memory()
    db.execute("CREATE INDEX facts_time ON facts(t)")
    db.commit(); db.close()
    result["reference_digest"] = file_hash(db_path)
    result["reference_bytes"] = db_path.stat().st_size
    save(EVIDENCE / f"baseline-{tag}.json", result)


def plan_windows(db, minutes, end):
    start = db.execute("SELECT min(t) FROM facts").fetchone()[0]
    boundaries = [start]
    requested = list(range(start + minutes * 60000, end + 1, minutes * 60000))
    adjustments = []
    for target in requested:
        actual = target
        # A temporal inversion must stay inside one ordinal-contiguous window.
        # Move the cut past the entire crossing prefix, never discard/reorder facts.
        while True:
            last = db.execute("SELECT max(ordinal) FROM facts WHERE t<?", (actual,)).fetchone()[0]
            maximum = db.execute("SELECT max(t) FROM facts WHERE ordinal<=?", (last,)).fetchone()[0]
            if maximum < actual:
                break
            actual = maximum + 1
        if boundaries[-1] < actual <= end:
            boundaries.append(actual)
        adjustments.append({"requested": target, "effective": actual})
    boundaries.append(end + 1)
    return list(zip(boundaries, [x - 1 for x in boundaries[1:]])), adjustments


def windowed(lane, minutes, segment, stop_after=None):
    venue, symbol = lane.split("|")
    tag = lane_name(lane)
    reference = read(EVIDENCE / f"baseline-{tag}.json")
    config = {"lane": lane, "window_minutes": minutes, "segment": segment, "duckdb": "256MB", "threads": 1,
              "reference_digest": reference["reference_digest"]}
    ident = identity(config)
    assert ident["source_digest"] == reference["identity"]["source_digest"]
    assert ident["authority_digest"] == reference["identity"]["authority_digest"]
    db_path = EVIDENCE / f"reference-{tag}.sqlite"
    assert file_hash(db_path) == config["reference_digest"], "REFERENCE_CHANGED"
    db = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    db.execute("PRAGMA cache_size=-4096")
    windows, adjustments = plan_windows(db, minutes, reference["end"])
    progress_path = EVIDENCE / f"windows-{tag}-{minutes}-segment{segment}.json"
    if progress_path.exists():
        progress = read(progress_path)
        check_resume(progress["identity"], ident)
        assert progress["windows"] == [list(x) for x in windows]
    else:
        progress = {"identity": ident, "lane": lane, "minutes": minutes, "segment": segment,
                    "windows": windows, "boundary_adjustments": adjustments, "completed": [], "result": "RUNNING"}
    progress.setdefault("processes", []).append({"pid": os.getpid(), "created": PROCESS.create_time(), "resume_index": len(progress["completed"])})
    save(progress_path, progress)
    for index in range(len(progress["completed"]), len(windows)):
        start, end = windows[index]
        expected = db.execute("SELECT count(*) FROM facts WHERE t>=? AND t<=?", (start, end)).fetchone()[0]
        trace = Trace(db, reference=False, start=start, end=end, expected=expected)
        metrics = {}; boundary = {}

        def view(book, at):
            frame = inspect.currentframe().f_back
            try:
                # Canonical callback may emit one synthetic strict S(t-) seed.
                if book is frame.f_locals.get("boundary"):
                    boundary.update(at=at, state=book_state(book), anchor=frame.f_locals["anchor"], provenance="canonical_strict_checkpoint_seed")
            finally:
                del frame
            return None

        before = memory(); started = time.perf_counter()
        output = replay(ROOT, venue=venue, venue_symbol=symbol, start_ms=start, end_ms=end,
                        authoritative=True, metrics=metrics, trace=trace, view=view)
        runtime = time.perf_counter() - started
        result = trace.summary()
        assert result["count"] == expected
        assert all(x is None for x in output)
        if progress["completed"]:
            assert result["first_ordinal"] > progress["completed"][-1]["last_ordinal"], "WINDOW_ORDER_CHANGED"
        result.update(index=index, start=start, end=end, runtime_seconds=runtime, metrics=metrics,
                      memory_before=before, memory_before_release=memory(), boundary=boundary,
                      output_pointer_list_bytes=sys.getsizeof(output), retained_full_event_objects=0)
        del output, trace
        gc.collect()
        result["memory_after_release"] = memory()
        result["completed_output_objects_retained"] = 0
        assert result["memory_before_release"]["peak_rss"] <= read(EVIDENCE / "budgets.json")["hard_review_bytes"], "RSS_HARD_BUDGET"
        progress["completed"].append(result)
        save(progress_path, progress)
        if stop_after is not None and len(progress["completed"]) >= stop_after:
            db.close()
            return
    assert sum(x["count"] for x in progress["completed"]) == reference["count"]
    assert sum(x["rejected"] for x in progress["completed"]) == reference["rejected"]
    assert progress["completed"][-1]["final_state"] == reference["final_state"], "FINAL_BOOK_MISMATCH"
    progress.update(result="PASS", runtime_seconds=sum(x["runtime_seconds"] for x in progress["completed"]),
                    exact_event_payload_decision_output_equivalence=True,
                    final_state_equivalent=True, checkpoint_tail_equivalent=True,
                    memory_final=memory())
    save(progress_path, progress)
    db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["baseline", "windows"])
    parser.add_argument("lane")
    parser.add_argument("--prior", type=Path, required=True, help="Existing reference evidence directory")
    parser.add_argument("--evidence", type=Path, required=True, help="Existing output evidence directory outside the checkout")
    parser.add_argument("--root", type=Path, required=True, help="Read-only factual Parquet root")
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--segment", type=int, default=0)
    parser.add_argument("--stop-after", type=int)
    args = parser.parse_args()
    PRIOR, EVIDENCE, ROOT = (value.resolve(strict=True) for value in (args.prior, args.evidence, args.root))
    if not all(value.is_dir() for value in (PRIOR, EVIDENCE, ROOT)) or EVIDENCE.is_relative_to(REPO):
        parser.error("inputs must be directories and evidence must be outside the checkout")
    print(json.dumps({"temp_disk_preflight": disk_preflight()}), flush=True)
    if args.mode == "baseline":
        baseline(args.lane)
    else:
        windowed(args.lane, args.minutes, args.segment, args.stop_after)
