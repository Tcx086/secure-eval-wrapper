"""Disposable compactor cache. Immutable JSON markers remain the authority."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

from .l2_persistence import path_identity
from .capture_paths import INDEX_PATH, FEED_PATH

VERSION = 4


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def notify(root: Path, marker: Path) -> None:
    """One bounded append after publication; never fail a factual commit."""
    from .linux_storage import admit_paths
    admit_paths([root / FEED_PATH])
    try:
        feed = root / FEED_PATH
        feed.parent.mkdir(parents=True, exist_ok=True)
        data = (_json(marker.relative_to(root).as_posix()) + "\n").encode()
        if len(data) > 4096:
            return
        with feed.open("ab", buffering=0) as handle:
            handle.write(data)
    except (OSError, ValueError):
        pass


class ActivePartIndex:
    """Caller owns the dataset maintenance lock, including during rebuild."""

    def __init__(self, root: Path, *, reconcile=False, fault_hook=None, planning=False):
        from .node_role import require_factual_write
        require_factual_write(root)
        from . import l2_persistence as p
        self.p = p
        self.root = Path(root).resolve()
        self.path = self.root / INDEX_PATH
        self.fault_hook = fault_hook
        self.planning = planning
        self.metrics = {"index_mode": "WARM_INCREMENTAL", "old_markers_reparsed": 0,
                        "new_marker_count": 0, "markers_parsed": 0, "reconciliation_ms": 0,
                        "new_marker_discovery_ms": 0, "incremental_update_ms": 0}
        start = time.perf_counter()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.db = sqlite3.connect(self.path)
            if self.db.execute("PRAGMA user_version").fetchone()[0] == 2 and planning:
                self.db.close()
                raise RuntimeError("INDEX_MIGRATION_REQUIRED: explicitly rebuild the legacy index before maintenance")
            if self.db.execute("PRAGMA user_version").fetchone()[0] != VERSION:
                raise sqlite3.DatabaseError("index schema incompatible")
            if not self._meta("cache_sealed"):
                raise ValueError("INDEX_INVALID: unsealed derived state")
            self._meta("work_pending_count")
            self.db.execute("SELECT g.group_key,w.path,q.path FROM work_groups g,work_parts w,work_pending q LIMIT 0")
            from .compaction_work import directory_identity
            if directory_identity(self.root) != self._meta("publication_directory_identity"):
                raise ValueError("PUBLICATION_FRONTIER_INVALID: directory lost or replaced")
            if not planning:
                self.active()
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError):
            if hasattr(self, "db"):
                self.db.close()
            if planning:
                # Large recovery is an explicit resumable administrative operation.
                from itertools import islice
                if sum(1 for _ in islice(self._enumerate(), 2049)) > 2048:
                    raise ValueError("INDEX_REBUILD_REQUIRED: run active_part_rebuild before maintenance")
            self.rebuild()
        self.metrics["index_load_ms"] = (time.perf_counter() - start) * 1000
        try:
            if reconcile:
                self.reconcile()
            else:
                self.incremental()
            self.metrics.update(self.counts())
            self.metrics["index_file_bytes"] = self.path.stat().st_size
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    def _meta(self, key):
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        if row is None:
            raise ValueError("INDEX_INVALID: missing metadata")
        return json.loads(row[0])

    def _set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, _json(value)))

    def _seal(self):
        start = time.perf_counter()
        self._set("active_digest", None)
        self._set("cache_sealed", True)
        self.metrics["active_set_update_ms"] = self.metrics.get("active_set_update_ms", 0) + (time.perf_counter() - start) * 1000

    def active(self):
        start = time.perf_counter()
        rows = self.db.execute("SELECT relative_path, descriptor, introduced_by FROM parts WHERE descriptor IS NOT NULL ORDER BY relative_path").fetchall()
        digest = self._meta("active_digest")
        if ((digest is not None and _digest(_json(rows).encode()) != digest)
                or len(rows) != self._meta("active_part_count")):
            raise ValueError("INDEX_INVALID: active descriptor mismatch")
        if digest is None:
            for descriptor, fingerprint in self.db.execute("SELECT descriptor,fingerprint FROM parts WHERE descriptor IS NOT NULL"):
                if _digest(descriptor.encode()) != fingerprint:
                    raise ValueError("INDEX_INVALID: active descriptor mismatch")
        nodes = {self.p._within(self.root, relative): json.loads(descriptor) for relative, descriptor, _ in rows}
        self.metrics["active_set_load_ms"] = (time.perf_counter() - start) * 1000
        return set(nodes), nodes

    def _work_schema(self):
        from .compaction_work import create_schema
        create_schema(self)

    def counts(self):
        return {"indexed_landing_marker_count": self._meta("landing_count"),
                "indexed_compaction_marker_count": self._meta("compaction_count"),
                "active_part_count": self._meta("active_part_count")}

    def _marker(self, relative):
        start = time.perf_counter()
        path = self.p._within(self.root, relative)
        if path.parent not in (self.root / "commits", self.root / "compaction/commits") or path.suffix != ".json":
            raise ValueError("INDEX_INVALID: invalid marker path")
        raw = path.read_bytes()
        stat = path.stat()
        self.metrics["markers_parsed"] += 1
        marker = json.loads(raw)
        self.metrics["marker_read_parse_ms"] = self.metrics.get("marker_read_parse_ms", 0) + (time.perf_counter() - start) * 1000
        return marker, _digest(raw), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def _enumerate(self):
        count = 0
        for directory, kind in (("compaction/commits", "COMPACTION"), ("commits", "LANDING")):
            elapsed = 0.0
            path = self.root / directory
            if path.exists():
                with os.scandir(path) as entries:
                    while True:
                        start = time.perf_counter()
                        entry = next(entries, None)
                        if entry is None:
                            elapsed += time.perf_counter() - start
                            break
                        row = None
                        if entry.name.endswith(".json") and entry.is_file():
                            stat = entry.stat()
                            count += 1
                            row = (f"{directory}/{entry.name}", kind, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                        elapsed += time.perf_counter() - start
                        if row is not None:
                            yield row
            self.metrics[f"{kind.lower()}_marker_enumeration_ms"] = elapsed * 1000
        self.metrics["names_enumerated"] = count

    def _feed_checkpoint(self):
        try:
            with (self.root / FEED_PATH).open("rb") as handle:
                handle.seek(0, 2)
                end = handle.tell()
                handle.seek(max(0, end - 128))
                tail = handle.read()
                return end, _digest(tail) if end else ""
        except FileNotFoundError:
            return 0, ""

    def rebuild(self):
        start = time.perf_counter()
        self.metrics["index_mode"] = "COLD_REBUILD"
        from .active_part_rebuild import rebuild
        rebuild(self)
        self.metrics["cold_rebuild_ms"] = (time.perf_counter() - start) * 1000

    def _register(self, item, marker):
        path = self.p._lineage_path(self.root, item["relative_path"])
        if path.suffix != ".parquet" or item["dataset"] != self.p._dataset_for_path(self.root, path):
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: invalid dataset descriptor")
        encoded = _json(item)
        digest = _digest(encoded.encode())
        key = path_identity(item["relative_path"], windows=self.p.WINDOWS_LINEAGE)
        previous = self.db.execute("SELECT fingerprint,introduced_by,descriptor FROM parts WHERE path=?", (key,)).fetchone()
        # Rebuild retains descriptors until graph validation completes: compare
        # their contents exactly, including when fingerprints happen to match.
        if previous and (json.loads(previous[2]) != item if previous[2] is not None else previous[0] != digest):
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: incompatible file descriptors")
        if previous and marker.startswith("commits/") and previous[1].startswith("compaction/"):
            raise ValueError("COMPACTION_LINEAGE_CONFLICT: reused output")
        if not previous:
            self.db.execute("INSERT INTO parts VALUES (?,?,?,?,?,NULL)", (key, item["relative_path"], digest, encoded, marker))

    def apply(self, relatives):
        start = time.perf_counter()
        # Batches are bounded by the caller/feed. Historical tombstones contain only
        # fingerprints and marker pointers, needed to reject reused retired paths.
        fresh = []
        for relative in dict.fromkeys(relatives):
            if not self.db.execute("SELECT 1 FROM markers WHERE path=?", (relative,)).fetchone():
                fresh.append((relative, self._marker(relative)))
        if not fresh:
            return
        transaction_start = time.perf_counter()
        with self.db:
            landing_count = self._meta("landing_count")
            compaction_count = self._meta("compaction_count")
            for relative, (marker, *identity) in fresh:
                if relative.startswith("commits/"):
                    for item in marker["files"]:
                        self._register(item, relative)
                    self.db.execute("INSERT INTO markers VALUES (?,?,?,?,?,?)", (relative, "LANDING", *identity))
                    landing_count += 1
            pending = [(relative, values) for relative, values in fresh if relative.startswith("compaction/commits/")]
            while pending:
                deferred = []
                for relative, (marker, *identity) in pending:
                    output = marker["output"]
                    sources = marker["sources"]
                    for source in sources:
                        self.p._lineage_path(self.root, source)
                    source_keys = [path_identity(source, windows=self.p.WINDOWS_LINEAGE) for source in sources]
                    output_key = path_identity(output["relative_path"], windows=self.p.WINDOWS_LINEAGE)
                    if (marker.get("schema_version") != self.p.COMPACTION_VERSION or not sources
                            or len(sources) != len(set(source_keys)) or output_key in source_keys
                            or marker["dataset"] != output["dataset"]):
                        raise ValueError("COMPACTION_LINEAGE_CONFLICT: invalid compaction marker")
                    source_rows = [self.db.execute("SELECT descriptor FROM parts WHERE path=?", (source,)).fetchone() for source in source_keys]
                    if any(row is None for row in source_rows):
                        deferred.append((relative, (marker, *identity)))
                        continue
                    if any(row[0] is None or json.loads(row[0])["dataset"] != output["dataset"] for row in source_rows):
                        raise ValueError("COMPACTION_LINEAGE_CONFLICT: consumed source or dataset mismatch")
                    if self.db.execute("SELECT 1 FROM parts WHERE path=?", (output_key,)).fetchone():
                        raise ValueError("COMPACTION_LINEAGE_CONFLICT: reused output")
                    self._register(output, relative)
                    self.db.executemany("UPDATE parts SET descriptor=NULL, consumed_by=? WHERE path=?", ((relative, source) for source in source_keys))
                    self.db.executemany("INSERT INTO pending VALUES (?,?)",
                                        ((key, relative) for source, key in zip(sources, source_keys) if (self.root / source).exists()))
                    self.db.execute("INSERT INTO markers VALUES (?,?,?,?,?,?)", (relative, "COMPACTION", *identity))
                    compaction_count += 1
                if len(deferred) == len(pending):
                    raise ValueError("COMPACTION_LINEAGE_CONFLICT: unknown or cyclic source")
                pending = deferred
            self._set("landing_count", landing_count)
            self._set("compaction_count", compaction_count)
            self._seal()
            if self.fault_hook:
                self.fault_hook("index_before_commit")
        self.metrics["new_marker_count"] += len(fresh)
        self.metrics["index_transaction_ms"] = self.metrics.get("index_transaction_ms", 0) + (time.perf_counter() - transaction_start) * 1000
        self.metrics["incremental_update_ms"] += (time.perf_counter() - start) * 1000

    def incremental(self):
        start = time.perf_counter()
        feed = self.root / FEED_PATH
        offset = self._meta("feed_offset")
        if not feed.exists():
            if offset:
                self.reconcile()
            return
        with feed.open("rb") as handle:
            handle.seek(max(0, offset - 128))
            tail = handle.read(min(offset, 128))
            if offset and _digest(tail) != self._meta("feed_tail"):
                self.reconcile()
                return
            handle.seek(offset)
            relatives = []
            # ponytail: 2048 hints / 4 MiB per tick; reconciliation drains missed hints.
            total = 0
            while total < 4 * 1024 * 1024 and len(relatives) < 2048:
                line = handle.readline(4097)
                if not line:
                    break
                if not line.endswith(b"\n") or len(line) > 4096:
                    self.reconcile()
                    return
                try:
                    relative = json.loads(line)
                    if not isinstance(relative, str):
                        raise ValueError("invalid hint")
                except (ValueError, UnicodeDecodeError):
                    self.reconcile()
                    return
                relatives.append(relative)
                total += len(line)
            end = handle.tell()
            handle.seek(max(0, end - 128))
            tail = handle.read(min(end, 128))
        self.metrics["new_marker_discovery_ms"] += (time.perf_counter() - start) * 1000
        try:
            self.apply(relatives)
        except (ValueError, OSError):
            # A compaction hint can arrive after a missed landing hint.
            self.reconcile()
            return
        with self.db:
            self._set("feed_offset", end)
            self._set("feed_tail", _digest(tail) if end else "")

    def reconcile(self, *, verify_hashes=False):
        if getattr(self, "planning", False):
            raise ValueError("INDEX_RECONCILIATION_REQUIRED: run explicit marker reconciliation before maintenance")
        start = time.perf_counter()
        self.metrics["index_mode"] = "RECONCILE" if "cold_rebuild_ms" not in self.metrics else "COLD_REBUILD"
        checkpoint = self._feed_checkpoint()
        with self.db:
            self.db.execute("CREATE TEMP TABLE IF NOT EXISTS observed(path TEXT PRIMARY KEY, kind TEXT, size INTEGER, mtime INTEGER, ctime INTEGER)")
            self.db.execute("DELETE FROM observed")
            self.db.executemany("INSERT INTO observed VALUES (?,?,?,?,?)", self._enumerate())
            if self.db.execute("SELECT path FROM markers WHERE path NOT IN (SELECT path FROM observed) LIMIT 1").fetchone():
                raise ValueError("INDEX_RECONCILIATION: indexed marker missing")
        fresh = [row[0] for row in self.db.execute(
            "SELECT observed.path FROM observed LEFT JOIN markers USING(path) WHERE markers.path IS NULL")]
        changed = self.db.execute(
            "SELECT observed.path, markers.digest FROM observed JOIN markers USING(path) "
            "WHERE ? OR observed.size != markers.size OR observed.mtime != markers.mtime OR observed.ctime != markers.ctime",
            (verify_hashes,))
        for relative, digest in changed:
            self.metrics["old_markers_reparsed"] += 1
            if self._marker(relative)[1] != digest:
                raise ValueError("INDEX_RECONCILIATION: marker hash mismatch")
        self.apply(fresh)
        # Validate exact active descriptors against their immutable provenance.
        by_marker = {}
        for relative, descriptor, marker in self.db.execute("SELECT relative_path,descriptor,introduced_by FROM parts WHERE descriptor IS NOT NULL"):
            by_marker.setdefault(marker, []).append((relative, json.loads(descriptor)))
        for relative, items in by_marker.items():
            marker, digest, *_ = self._marker(relative)
            self.metrics["old_markers_reparsed"] += 1
            if digest != self.db.execute("SELECT digest FROM markers WHERE path=?", (relative,)).fetchone()[0]:
                raise ValueError("INDEX_RECONCILIATION: marker hash mismatch")
            descriptors = marker["files"] if relative.startswith("commits/") else [marker["output"]]
            if any(item not in descriptors for _, item in items):
                raise ValueError("INDEX_RECONCILIATION: active descriptor mismatch")
        with self.db:
            self._set("last_successful_reconcile_at", time.time())
            self._set("feed_offset", checkpoint[0])
            self._set("feed_tail", checkpoint[1])
        self.metrics["missing_markers_found"] = len(fresh)
        self.metrics["reconciliation_ms"] += (time.perf_counter() - start) * 1000

    def retire(self, limit):
        retired = 0
        verified = set()
        markers = {}
        completed = []
        for source_key, source, marker_path in self.db.execute("SELECT pending.path,parts.relative_path,pending.marker FROM pending JOIN parts USING(path) ORDER BY pending.path LIMIT ?", (limit,)).fetchall():
            current = source_key
            seen = set()
            while True:
                if current in seen:
                    raise ValueError("COMPACTION_LINEAGE_CONFLICT: retirement cycle")
                seen.add(current)
                if marker_path not in markers:
                    markers[marker_path] = self._marker(marker_path)
                marker, digest, *_ = markers[marker_path]
                known = self.db.execute("SELECT digest FROM markers WHERE path=?", (marker_path,)).fetchone()
                if (not known or known[0] != digest or marker.get("schema_version") != self.p.COMPACTION_VERSION
                        or current not in (path_identity(source, windows=self.p.WINDOWS_LINEAGE) for source in marker["sources"])):
                    raise ValueError("COMPACTION_LINEAGE_CONFLICT: retirement authority mismatch")
                output = marker["output"]
                current = path_identity(output["relative_path"], windows=self.p.WINDOWS_LINEAGE)
                row = self.db.execute("SELECT descriptor,consumed_by FROM parts WHERE path=?", (current,)).fetchone()
                if not row:
                    raise ValueError("COMPACTION_LINEAGE_CONFLICT: retirement terminal missing")
                if row[0] is not None:
                    if json.loads(row[0]) != output:
                        raise ValueError("COMPACTION_LINEAGE_CONFLICT: retirement descriptor mismatch")
                    if current not in verified:
                        self.p._verify_file(self.p._within(self.root, output["relative_path"]), output)
                        verified.add(current)
                    break
                marker_path = row[1]
            target = self.p._within(self.root, source)
            if target.exists():
                target.unlink()
                retired += 1
                if self.fault_hook:
                    self.fault_hook("compaction_during_source_retirement")
            completed.append((source_key,))
        with self.db:
            self.db.executemany("DELETE FROM pending WHERE path=?", completed)
        return retired, self.db.execute("SELECT count(*) FROM pending").fetchone()[0]

    def committed_path(self, path):
        return self.db.execute("SELECT 1 FROM parts WHERE path=?", (path_identity(path.relative_to(self.root).as_posix(), windows=self.p.WINDOWS_LINEAGE),)).fetchone() is not None
