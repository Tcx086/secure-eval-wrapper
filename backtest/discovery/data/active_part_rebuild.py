"""Disk-backed cold recovery. The caller must hold the maintenance lock."""
import contextlib
import hashlib
import json
import os
import sqlite3
import time
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .active_part_index import VERSION, INDEX_PATH, _json, path_identity

REBUILD_PATH = INDEX_PATH.parent / "rebuild/active-parts-v1.rebuild.sqlite3"


def _canonical(index, relative):
    return index.p._lineage_path(index.root, relative)


def _read_batch(index, rows, readers):
    # Bound prefetch as well as transactions: a compaction marker can be large.
    with ThreadPoolExecutor(max_workers=readers) as pool:
        pending = deque()
        iterator = iter(rows)
        for row in iterator:
            pending.append((row, pool.submit(index._marker, row[0])))
            if len(pending) == readers:
                current, future = pending.popleft()
                yield current, future.result()
        while pending:
            current, future = pending.popleft()
            yield current, future.result()


def rebuild(index, *, batch_size=5000, max_batches=None, readers=2, temporary=None, retirement=True):
    """Commit finite batches; return False when more invocations are needed.

    SQLite's 64 MiB page cache and file-backed temporary tables replace the
    historical Python graph. The canonical database is replaced only at completion.
    """
    if batch_size < 1 or not 1 <= readers <= 8 or (max_batches is not None and max_batches < 1):
        raise ValueError("positive rebuild bounds required")
    temporary = Path(temporary) if temporary is not None else index.root / REBUILD_PATH
    if retirement:
        from .node_role import require_factual_write
        require_factual_write(temporary)
        require_factual_write(index.path)
    temporary.parent.mkdir(parents=True, exist_ok=True)
    if temporary.exists():
        with contextlib.closing(sqlite3.connect(temporary)) as probe:
            row = (probe.execute("SELECT value FROM metadata WHERE key='rebuild_schema'").fetchone()
                   if probe.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone() else None)
        if row and json.loads(row[0]) != VERSION:
            temporary.unlink()  # Derived, incompatible partial rebuild.
    previous = getattr(index, "db", None)
    db = sqlite3.connect(temporary)
    index.db = db
    published = False
    try:
        db.executescript("PRAGMA cache_size=-65536; PRAGMA temp_store=FILE; PRAGMA synchronous=FULL;")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone():
            with db:
                db.execute("BEGIN")
                for statement in (
                    "CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)",
                    "CREATE TABLE markers(path TEXT PRIMARY KEY,kind TEXT NOT NULL,digest TEXT NOT NULL,size INTEGER NOT NULL,mtime INTEGER NOT NULL,ctime INTEGER NOT NULL)",
                    "CREATE TABLE parts(path TEXT PRIMARY KEY,relative_path TEXT NOT NULL,fingerprint TEXT NOT NULL,descriptor TEXT,introduced_by TEXT NOT NULL,consumed_by TEXT)",
                    "CREATE INDEX active_parts ON parts(path) WHERE descriptor IS NOT NULL",
                    "CREATE TABLE pending(path TEXT PRIMARY KEY,marker TEXT NOT NULL)",
                    "CREATE TABLE queue(path TEXT PRIMARY KEY,kind TEXT,size INTEGER,mtime INTEGER,ctime INTEGER)",
                    "CREATE INDEX queue_order ON queue(kind DESC,path)",
                    "CREATE TABLE edges(source TEXT PRIMARY KEY,output TEXT NOT NULL,marker TEXT NOT NULL)",
                    "CREATE INDEX edges_output ON edges(output)",
                    "CREATE TABLE unresolved(path TEXT PRIMARY KEY)",
                ):
                    db.execute(statement)
                index._set("active_part_count", 0)
                if retirement:
                    index._work_schema()
                index._set("rebuild_schema", VERSION)
                index._set("generation", time.time_ns())
                index._set("phase", "ingest")
                index._set("batches", 0)
                checkpoint = index._feed_checkpoint()
                index._set("feed_offset", checkpoint[0])
                index._set("feed_tail", checkpoint[1])
                db.executemany("INSERT INTO queue VALUES (?,?,?,?,?)", index._enumerate())
        if index._meta("rebuild_schema") != VERSION:
            raise ValueError("INDEX_INVALID: incompatible rebuild schema")
        # Reconciliation checks filesystem identity, without reparsing old JSON.
        with db:
            db.execute("CREATE TEMP TABLE observed(path TEXT PRIMARY KEY,kind TEXT,size INTEGER,mtime INTEGER,ctime INTEGER)")
            db.executemany("INSERT INTO observed VALUES (?,?,?,?,?)", index._enumerate())
            if db.execute("SELECT 1 FROM markers m LEFT JOIN observed o USING(path) WHERE o.path IS NULL OR m.size != o.size OR m.mtime != o.mtime OR m.ctime != o.ctime LIMIT 1").fetchone():
                raise ValueError("INDEX_RECONCILIATION: processed marker changed or missing")
        index.metrics["spill_bytes"] = (db.execute("PRAGMA temp.page_count").fetchone()[0]
                                        * db.execute("PRAGMA temp.page_size").fetchone()[0])
        batches = 0
        while max_batches is None or batches < max_batches:
            phase = index._meta("phase")
            if phase == "ingest":
                rows = db.execute("SELECT path,kind,size,mtime,ctime FROM queue ORDER BY kind DESC,path LIMIT ?", (batch_size,)).fetchall()
                if not rows:
                    with db:
                        bad = db.execute("SELECT 1 FROM edges e LEFT JOIN parts s ON s.path=e.source JOIN parts o ON o.path=e.output WHERE s.path IS NULL OR json_extract(s.descriptor,'$.dataset') != json_extract(o.descriptor,'$.dataset') LIMIT 1").fetchone()
                        if bad:
                            raise ValueError("COMPACTION_LINEAGE_CONFLICT: unknown source or dataset mismatch")
                        index._set("phase", "resolve")
                    continue
                with db:
                    for (relative, kind, size, mtime, ctime), values in _read_batch(index, rows, readers):
                        marker, digest, actual_size, actual_mtime, actual_ctime = values
                        if (size, mtime, ctime) != (actual_size, actual_mtime, actual_ctime):
                            raise ValueError("INDEX_RECONCILIATION: queued marker changed")
                        if kind == "LANDING":
                            for item in marker["files"]:
                                _canonical(index, item["relative_path"])
                                index._register(item, relative)
                        else:
                            output, sources = marker["output"], marker["sources"]
                            source_keys = [path_identity(source, windows=index.p.WINDOWS_LINEAGE) for source in sources]
                            output_key = path_identity(output["relative_path"], windows=index.p.WINDOWS_LINEAGE)
                            if (marker.get("schema_version") != index.p.COMPACTION_VERSION or not sources
                                    or len(sources) != len(set(source_keys)) or output_key in source_keys
                                    or marker["dataset"] != output["dataset"]):
                                raise ValueError("COMPACTION_LINEAGE_CONFLICT: invalid compaction marker")
                            if db.execute("SELECT 1 FROM parts WHERE path=?", (output_key,)).fetchone():
                                raise ValueError("COMPACTION_LINEAGE_CONFLICT: reused output")
                            _canonical(index, output["relative_path"])
                            index._register(output, relative)
                            for source, source_key in zip(sources, source_keys):
                                _canonical(index, source)
                                if db.execute("SELECT 1 FROM edges WHERE source=?", (source_key,)).fetchone():
                                    raise ValueError("COMPACTION_LINEAGE_CONFLICT: source consumed twice")
                                db.execute("INSERT INTO edges VALUES (?,?,?)", (source_key, output_key, relative))
                            db.execute("INSERT INTO unresolved VALUES (?)", (output_key,))
                        db.execute("INSERT INTO markers VALUES (?,?,?,?,?,?)", (relative, kind, digest, size, mtime, ctime))
                        db.execute("DELETE FROM queue WHERE path=?", (relative,))
                    index._set("batches", index._meta("batches") + 1)
                    if index.fault_hook:
                        index.fault_hook("rebuild_before_batch_commit")
            elif phase == "resolve":
                with db:
                    rows = db.execute("SELECT u.path FROM unresolved u WHERE NOT EXISTS (SELECT 1 FROM edges e JOIN unresolved s ON s.path=e.source WHERE e.output=u.path) LIMIT ?", (batch_size,)).fetchall()
                    if not rows:
                        if db.execute("SELECT 1 FROM unresolved LIMIT 1").fetchone():
                            raise ValueError("COMPACTION_LINEAGE_CONFLICT: cyclic or unreachable replacement")
                        index._set("phase", "publish")
                        continue
                    db.executemany("DELETE FROM unresolved WHERE path=?", rows)
                    index._set("batches", index._meta("batches") + 1)
            else:
                with db:
                    db.execute("UPDATE parts SET descriptor=NULL, consumed_by=(SELECT marker FROM edges WHERE source=parts.path) WHERE path IN (SELECT source FROM edges)")
                    if retirement:
                        for source, marker, relative_path in db.execute("SELECT e.source,e.marker,p.relative_path FROM edges e JOIN parts p ON p.path=e.source"):
                            if (index.root / relative_path).exists():
                                db.execute("INSERT OR IGNORE INTO pending VALUES (?,?)", (source, marker))
                    # Same seal as the warm index, streamed instead of fetchall.
                    digest, count = hashlib.sha256(), 0
                    digest.update(b"[")
                    for row in db.execute("SELECT relative_path,descriptor,introduced_by FROM parts WHERE descriptor IS NOT NULL ORDER BY relative_path"):
                        digest.update(("," if count else "").encode() + _json(row).encode())
                        count += 1
                    digest.update(b"]")
                    index._set("active_digest", digest.hexdigest())
                    index._set("active_part_count", count)
                    for kind in ("landing", "compaction"):
                        index._set(kind + "_count", db.execute("SELECT count(*) FROM markers WHERE kind=?", (kind.upper(),)).fetchone()[0])
                    index._set("last_successful_reconcile_at", time.time())
                    index._set("cache_sealed", True)
                    db.execute(f"PRAGMA user_version={VERSION}")
                if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("INDEX_INVALID: rebuild integrity check failed")
                if index.fault_hook:
                    index.fault_hook("rebuild_before_publish")
                db.close()
                if previous is not None:
                    previous.close()
                os.replace(temporary, index.path)
                published = True
                return True
            batches += 1
            index.metrics["rebuild_batches"] = index._meta("batches")
            if index.fault_hook:
                index.fault_hook("rebuild_after_batch_commit")
        return False
    finally:
        db.close()
        index.db = sqlite3.connect(index.path) if published else previous


def authoritative_descriptors(root):
    """Reconstruct markers in disposable SQLite; never read or publish the cache.

    Only active descriptors escape this scope. Historical recovery callers retain
    the separate all-node resolver. Temporary state is removed on every exit.
    """
    from . import l2_persistence as p
    from .active_part_index import ActivePartIndex
    with tempfile.TemporaryDirectory(prefix="l2-authority-") as directory:
        index = ActivePartIndex.__new__(ActivePartIndex)
        index.root, index.p = Path(root).resolve(), p
        index.path = Path(directory) / "active.sqlite3"
        index.fault_hook, index.metrics = None, {"markers_parsed": 0}
        try:
            rebuild(index, temporary=Path(directory) / "rebuild.sqlite3", retirement=False)
            return index.active()
        finally:
            if getattr(index, "db", None) is not None:
                index.close()


def main():
    import argparse
    from . import l2_persistence as p
    from .active_part_index import ActivePartIndex
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument("--max-batches", type=int, default=1)
    parser.add_argument("--readers", type=int, default=2)
    args = parser.parse_args()
    index = ActivePartIndex.__new__(ActivePartIndex)
    index.root = args.root.resolve()
    index.path = index.root / INDEX_PATH
    index.p, index.fault_hook = p, None
    index.metrics = {"markers_parsed": 0}
    start = time.perf_counter()
    with p._compaction_lock(index.root):
        complete = rebuild(index, batch_size=args.batch_size, max_batches=args.max_batches, readers=args.readers)
    if index.db is not None:
        index.close()
    print(json.dumps({"complete": complete, **index.metrics, "wall_seconds": time.perf_counter() - start,
                      **p._process_metrics()}), flush=True)


if __name__ == "__main__":
    main()
