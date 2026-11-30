import contextlib
import json
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

from backtest.discovery.data import l2_persistence as p
from backtest.discovery.data.active_part_index import ActivePartIndex, FEED_PATH, INDEX_PATH, notify
from backtest.tests.test_l2_persistence import _control, _frame, _spool


def land(root, ordinal):
    return p.write_spool(_spool(root.parent / f"spool-{ordinal}.json", [_frame(str(ordinal))]), root)


def oracle(index):
    active, nodes = p._resolve_compaction_lineage(index.root)
    assert index.active() == (active, {path: nodes[path] for path in active})


def test_empty_landing_incremental_and_duplicate_hints(tmp_path, monkeypatch):
    root = tmp_path / "dataset"
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)
    first = land(root, 1)
    marker = next((root / "commits").glob("*.json"))
    notify(root, marker)
    notify(root, marker)
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)
        assert index.metrics["new_marker_count"] == 1
        assert index.metrics["old_markers_reparsed"] == 0
    original = ActivePartIndex._marker

    def no_old(self, relative):
        assert relative != marker.relative_to(root).as_posix()
        return original(self, relative)

    monkeypatch.setattr(ActivePartIndex, "_marker", no_old)
    land(root, 2)
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)
        assert len(index.active()[0]) == 2
        assert index.metrics["new_marker_count"] == 1
    assert first["files"]


def test_hint_io_failure_does_not_fail_landing(tmp_path, monkeypatch):
    root = tmp_path / "dataset"
    original = Path.open

    def blocked(path, *args, **kwargs):
        if path == root / FEED_PATH:
            raise PermissionError("derived feed unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", blocked)
    assert land(root, 1)["rows_written"] == 1
    monkeypatch.setattr(Path, "open", original)
    with contextlib.closing(ActivePartIndex(root, reconcile=True)) as index:
        oracle(index)


@pytest.mark.parametrize("damage", ["delete", "file", "schema", "row", "missing_hint", "truncated_feed"])
def test_rebuild_and_reconciliation(tmp_path, damage, monkeypatch):
    root = tmp_path / "dataset"
    land(root, 1)
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)
    if damage == "delete":
        (root / INDEX_PATH).unlink()
    elif damage == "file":
        (root / INDEX_PATH).write_bytes(b"corrupt cache")
    elif damage in {"schema", "row"}:
        with contextlib.closing(sqlite3.connect(root / INDEX_PATH)) as db, db:
            db.execute("PRAGMA user_version=0" if damage == "schema" else "UPDATE parts SET descriptor='{}'")
    elif damage == "missing_hint":
        monkeypatch.setattr("backtest.discovery.data.active_part_index.notify", lambda *args: None)
        land(root, 2)
        with contextlib.closing(ActivePartIndex(root)) as index:
            assert len(index.active()[0]) == 1
    else:
        (root / FEED_PATH).write_bytes(b'"commits/truncated')
        land(root, 2)
    with contextlib.closing(ActivePartIndex(root, reconcile=True)) as index:
        oracle(index)
    assert p._active_files(root) == p._active_files(root, authoritative=True)


def test_transaction_rollback(tmp_path):
    root = tmp_path / "dataset"
    with contextlib.closing(ActivePartIndex(root)):
        pass
    land(root, 1)

    def fail(stage):
        if stage == "index_before_commit":
            raise RuntimeError("crash")

    with pytest.raises(RuntimeError, match="crash"):
        ActivePartIndex(root, fault_hook=fail)
    with contextlib.closing(sqlite3.connect(root / INDEX_PATH)) as db, db:
        assert db.execute("SELECT count(*) FROM parts").fetchone()[0] == 0
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)


def test_process_death_rolls_back_index_transaction(tmp_path):
    root = tmp_path / "dataset"
    with contextlib.closing(ActivePartIndex(root)):
        pass
    land(root, 1)
    code = """import os, sys
from pathlib import Path
from backtest.discovery.data.active_part_index import ActivePartIndex
ActivePartIndex(Path(sys.argv[1]), fault_hook=lambda stage: os._exit(73) if stage == 'index_before_commit' else None)
"""
    assert subprocess.run([sys.executable, "-c", code, str(root)], check=False).returncode == 73
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)


def test_replay_equivalence_after_index_deletion(tmp_path):
    root = tmp_path / "dataset"
    rows = [_frame("1", event="snapshot", available_time=1000),
            _control("2", "BOOTSTRAP_COMPLETE", 1001), _frame("3", available_time=1002)]
    p.write_spool(_spool(tmp_path / "replay.json", rows), root)
    args = dict(venue="okx", venue_symbol="BTC-USDT-SWAP", start_ms=1000, end_ms=2000)
    expected = p.replay_interval(root, **args, authoritative=True)
    assert any(view is not None for view in expected)
    assert p.replay_interval(root, **args) == expected
    (root / INDEX_PATH).unlink()
    assert p.replay_interval(root, **args) == expected


def test_historical_marker_and_uncommitted_files(tmp_path):
    root = tmp_path / "dataset"
    output = land(root, 1)
    path = next((root / "commits").glob("*.json"))
    path.write_text(json.dumps({"schema_version": "l2-parquet-commit-marker-v1", "files": output["files"]}))
    (root / "uncommitted.parquet").write_bytes(b"not factual")
    (root / "output.tmp").write_bytes(b"not factual")
    with contextlib.closing(ActivePartIndex(root, reconcile=True)) as index:
        oracle(index)
        assert len(index.active()[0]) == 1


@pytest.mark.parametrize("stage", ["compaction_after_publish", "compaction_after_commit_before_retirement", "compaction_during_source_retirement"])
def test_compaction_crash_recovery_and_quiescence(tmp_path, stage):
    root = tmp_path / "dataset"
    land(root, 1)
    land(root, 2)

    def fail(observed):
        if observed == stage:
            raise RuntimeError(stage)

    with pytest.raises(RuntimeError, match=stage):
        p.compact_dataset(root, force=True, fault_hook=fail)
    result = p.compact_dataset(root, force=True)
    assert result["maintenance_quiescent"]
    assert result["obsolete_committed_source_parts"] == 0
    assert result["index"]["index_mode"] == "WARM_INCREMENTAL"
    assert result["index"]["old_markers_reparsed"] == 0
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)


def test_multigeneration_pending_retirement_and_historical_marker(tmp_path):
    root = tmp_path / "dataset"
    parts = [root / land(root, i)["files"][0]["relative_path"] for i in range(1, 4)]
    with contextlib.closing(ActivePartIndex(root)):
        pass
    first = p._compact_parts(root, "frames", parts[:2], None)
    second = p._compact_parts(root, "frames", [root / first["output"]["relative_path"], parts[2]], None)
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)
        retired, left = index.retire(100)
        assert retired == 4 and left == 0
    assert p._active_files(root) == {root / second["output"]["relative_path"]}


def test_landing_cannot_reintroduce_compaction_output(tmp_path):
    root = tmp_path / "dataset"
    land(root, 1)
    land(root, 2)
    result = p.compact_dataset(root, force=True)
    output = next((root / "compaction/commits").glob("*.json"))
    marker = root / "commits/reintroduced.json"
    marker.write_text(json.dumps({"files": [json.loads(output.read_text())["output"]]}))
    notify(root, marker)
    with pytest.raises(ValueError, match="COMPACTION_LINEAGE_CONFLICT"):
        p._resolve_compaction_lineage(root)
    with pytest.raises(ValueError, match="COMPACTION_LINEAGE_CONFLICT"):
        ActivePartIndex(root)
    assert result["maintenance_quiescent"]


@pytest.mark.parametrize("damage", ["missing", "hash", "descriptor"])
def test_corruption_never_authorizes_deletion(tmp_path, damage):
    root = tmp_path / "dataset"
    land(root, 1)
    marker = next((root / "commits").glob("*.json"))
    with contextlib.closing(ActivePartIndex(root)):
        pass
    before = set(root.rglob("*.parquet"))
    if damage == "missing":
        marker.unlink()
    elif damage == "hash":
        marker.write_bytes(marker.read_bytes() + b" ")
    else:
        with contextlib.closing(sqlite3.connect(root / INDEX_PATH)) as db, db:
            db.execute("UPDATE parts SET descriptor='{}'")
    if damage != "descriptor":
        with pytest.raises(ValueError, match="INDEX_RECONCILIATION"):
            p.compact_dataset(root, force=True)
    else:
        p.compact_dataset(root, force=True)
    assert set(root.rglob("*.parquet")) == before


def test_explicit_hash_audit_detects_preserved_timestamp_corruption(tmp_path):
    root = tmp_path / "dataset"
    land(root, 1)
    with contextlib.closing(ActivePartIndex(root)) as index:
        marker = next((root / "commits").glob("*.json"))
        stat = marker.stat()
        raw = marker.read_bytes()
        marker.write_bytes(raw.replace(b'"row_count":1', b'"row_count":2'))
        os.utime(marker, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with pytest.raises(ValueError, match="marker hash mismatch"):
            index.reconcile(verify_hashes=True)


def test_index_update_failure_preserves_commit(tmp_path, monkeypatch):
    root = tmp_path / "dataset"
    land(root, 1)
    land(root, 2)
    original = ActivePartIndex.apply

    def fail(self, relatives):
        if any(relative.startswith("compaction/") for relative in relatives):
            raise sqlite3.OperationalError("index unavailable")
        return original(self, relatives)

    monkeypatch.setattr(ActivePartIndex, "apply", fail)
    result = p.compact_dataset(root, force=True)
    assert result["index"]["index_degraded"] and not result["maintenance_quiescent"]
    assert len(p._active_files(root, authoritative=True)) == 1
    monkeypatch.setattr(ActivePartIndex, "apply", original)
    assert p.compact_dataset(root, force=True)["maintenance_quiescent"]


def test_reader_falls_back_and_periodic_cannot_claim_quiescence(tmp_path, monkeypatch):
    root = tmp_path / "dataset"
    land(root, 1)
    assert not p.compact_dataset(root)["maintenance_quiescent"]

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(ActivePartIndex, "__init__", unavailable)
    assert p._active_files(root) == p._active_files(root, authoritative=True)


def test_warm_compactor_never_enumerates_historical_marker_directories(tmp_path, monkeypatch):
    root = tmp_path / "dataset"
    land(root, 1)
    land(root, 2)
    p.compact_dataset(root, force=True)
    original = os.scandir

    def bounded(path):
        assert Path(path) not in {root, root / "commits", root / "compaction/commits"}
        return original(path)

    monkeypatch.setattr(os, "scandir", bounded)
    result = p.compact_dataset(root)
    assert result["index"]["old_markers_reparsed"] == 0
    assert result["index"]["index_mode"] == "WARM_INCREMENTAL"


def test_metadata_benchmark_stops_at_memory_budget(tmp_path, monkeypatch):
    from backtest.discovery.data import benchmark_active_part_index as benchmark
    root, report = tmp_path / "fixture", tmp_path / "result.json"
    original = p._within
    monkeypatch.setattr(sys, "argv", ["benchmark", "--root", str(root), "--markers", "600",
                                     "--report", str(report), "--max-rss-mib", "1"])
    monkeypatch.setattr(benchmark.shutil, "disk_usage", lambda path: SimpleNamespace(free=100 * 1024**3))
    with pytest.raises(MemoryError, match="RSS budget"):
        benchmark.main()
    assert "RSS budget" in json.loads(report.read_text())["error"]
    assert p._within is original
