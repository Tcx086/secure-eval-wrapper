"""Maintenance-only observation of the disposable active index."""
import contextlib
import datetime
import json
import sys
import time
from pathlib import Path

from .active_part_index import ActivePartIndex
from .l2_persistence import _compaction_lock, _process_metrics


def observe(root):
    started = time.perf_counter()
    # Acquire separately: only lock contention is SKIPPED_BUSY, never an index IO error.
    lock = _compaction_lock(Path(root))
    try:
        lock.__enter__()
    except (BlockingIOError, PermissionError) as error:
        if error.filename is not None:
            raise
        return {"lifecycle": "SKIPPED_BUSY"}
    try:
        with contextlib.closing(ActivePartIndex(Path(root), planning=True)) as index:
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            counts = index.counts()
            row = index.db.execute("SELECT value FROM metadata WHERE key='observer_state'").fetchone()
            previous = json.loads(row[0]) if row else {}
            advanced = index.metrics["index_mode"] == "WARM_INCREMENTAL" and index.metrics["new_marker_count"] > 0
            incremental = now if advanced else previous.get("last_incremental_update")
            with index.db:
                index._set("observer_state", {"last_incremental_update": incremental})
            reconcile = index._meta("last_successful_reconcile_at")
            metrics = _process_metrics()
            return {"authority": "DERIVED / REBUILDABLE", "lifecycle": "IDLE", "health": "HEALTHY",
                    "observed_at": now, "index_mode": index.metrics["index_mode"], **counts,
                    "index_file_bytes": index.path.stat().st_size, "last_incremental_update": incremental,
                    "last_successful_reconcile_at": datetime.datetime.fromtimestamp(reconcile, datetime.timezone.utc).isoformat() if reconcile else None,
                    "last_runtime_ms": (time.perf_counter() - started) * 1000,
                    "rss_bytes": metrics["rss_bytes"], "cpu_seconds": metrics["cpu_seconds"], "last_error": None}
    finally:
        lock.__exit__(None, None, None)


if __name__ == "__main__":
    print(json.dumps(observe(Path(sys.argv[1]))))
