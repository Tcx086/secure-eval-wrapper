import contextlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from backtest.discovery.data import l2_persistence as p
from backtest.discovery.data.active_part_index import ActivePartIndex, INDEX_PATH
from backtest.discovery.data.active_part_rebuild import REBUILD_PATH, rebuild
from backtest.discovery.data.benchmark_active_part_index import fixture
from backtest.tests.test_active_part_index import oracle


def cold(root, hook=None):
    index = ActivePartIndex.__new__(ActivePartIndex)
    index.root, index.path, index.p = root.resolve(), root / INDEX_PATH, p
    index.metrics, index.fault_hook = {"markers_parsed": 0}, hook
    return index


def test_resume_without_reparse_and_exact_publication(tmp_path, monkeypatch):
    root = tmp_path / "fixture"
    fixture(root, 12)
    index = cold(root)
    assert not rebuild(index, batch_size=3, max_batches=1)
    with contextlib.closing(sqlite3.connect(root / REBUILD_PATH)) as db:
        processed = {r[0] for r in db.execute("SELECT path FROM markers")}
    original = ActivePartIndex._marker

    def fresh(self, relative):
        assert relative not in processed
        return original(self, relative)

    monkeypatch.setattr(ActivePartIndex, "_marker", fresh)
    index = cold(root)
    assert rebuild(index, batch_size=3)
    with contextlib.closing(index):
        oracle(index)
    assert not (root / REBUILD_PATH).exists()


@pytest.mark.parametrize("stage", ["rebuild_before_batch_commit", "rebuild_after_batch_commit", "rebuild_before_publish"])
def test_process_death_preserves_live_index_and_resumes(tmp_path, stage):
    root = tmp_path / "fixture"
    fixture(root, 12)
    with contextlib.closing(ActivePartIndex(root)):
        pass
    before = (root / INDEX_PATH).read_bytes()
    code = '''import os,sys
from pathlib import Path
from backtest.tests.test_active_part_rebuild import cold
from backtest.discovery.data.active_part_rebuild import rebuild
rebuild(cold(Path(sys.argv[1]), lambda stage: os._exit(73) if stage == sys.argv[2] else None),batch_size=3)
'''
    assert subprocess.run([sys.executable, "-c", code, str(root), stage]).returncode == 73
    assert (root / INDEX_PATH).read_bytes() == before
    index = cold(root)
    assert rebuild(index, batch_size=3)
    with contextlib.closing(index):
        oracle(index)


@pytest.mark.parametrize("damage", ["unknown", "twice", "cycle", "descriptor", "dataset", "alias"])
def test_invalid_lineage_fails_closed(tmp_path, damage):
    root = tmp_path / "fixture"
    fixture(root, 12)
    with contextlib.closing(ActivePartIndex(root)):
        pass
    before = (root / INDEX_PATH).read_bytes()
    path = next((root / "compaction/commits").glob("*.json"))
    marker = json.loads(path.read_text())
    if damage == "unknown":
        marker["sources"].append("l2/schema_v1/unknown.parquet")
    elif damage == "dataset":
        marker["dataset"] = "controls"
    elif damage == "alias":
        marker["sources"][0] = marker["sources"][0].replace("/part-", "/./part-")
    elif damage == "descriptor":
        landing = next((root / "commits").glob("*.json"))
        value = json.loads(landing.read_text())
        value["files"][0]["row_count"] = 99
        (root / "commits/conflict.json").write_text(json.dumps(value))
    elif damage == "twice":
        other = {**marker, "output": {**marker["output"], "relative_path": "l2/schema_v1/other.parquet"}}
        (path.parent / "other.json").write_text(json.dumps(other))
    else:
        other = {**marker, "sources": [marker["output"]["relative_path"]],
                 "output": {**marker["output"], "relative_path": "l2/schema_v1/other.parquet"}}
        marker["sources"] = [other["output"]["relative_path"]]
        (path.parent / "other.json").write_text(json.dumps(other))
    path.write_text(json.dumps(marker))
    with pytest.raises(ValueError, match="COMPACTION_LINEAGE_CONFLICT"):
        rebuild(cold(root), batch_size=3)
    assert (root / INDEX_PATH).read_bytes() == before


def test_changed_processed_marker_rejected(tmp_path):
    root = tmp_path / "fixture"
    fixture(root, 12)
    assert not rebuild(cold(root), batch_size=3, max_batches=1)
    path = root / "commits/000000000.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="processed marker changed"):
        rebuild(cold(root), batch_size=3)


def test_incompatible_partial_rebuild_is_discarded(tmp_path):
    root = tmp_path / "fixture"
    fixture(root, 12)
    assert not rebuild(cold(root), batch_size=3, max_batches=1)
    with contextlib.closing(sqlite3.connect(root / REBUILD_PATH)) as db, db:
        db.execute("UPDATE metadata SET value='1' WHERE key='rebuild_schema'")
    index = cold(root)
    assert rebuild(index, batch_size=3)
    with contextlib.closing(index):
        oracle(index)


@pytest.mark.parametrize('force_posix', [False, True])
def test_failed_atomic_publication_and_disposable_databases(tmp_path, monkeypatch, force_posix):
    if force_posix:
        from types import SimpleNamespace
        from backtest.discovery.data import compaction_work as work
        monkeypatch.setattr(work, 'os', SimpleNamespace(**(vars(work.os) | {'name': 'posix'})))
    root = tmp_path / "fixture"
    fixture(root, 12)
    with contextlib.closing(ActivePartIndex(root)) as index:
        expected = index.active()
    before = (root / INDEX_PATH).read_bytes()
    replace = os.replace

    def unavailable(*args):
        raise PermissionError("publication unavailable")

    monkeypatch.setattr(os, "replace", unavailable)
    with pytest.raises(PermissionError, match="publication unavailable"):
        rebuild(cold(root), batch_size=3)
    assert (root / INDEX_PATH).read_bytes() == before
    with contextlib.closing(ActivePartIndex(root)) as index:
        assert index.active() == expected
    monkeypatch.setattr(os, "replace", replace)
    index = cold(root)
    assert rebuild(index)
    index.close()
    # Both caches can be discarded without losing factual state.
    assert not rebuild(cold(root), batch_size=3, max_batches=1)
    (root / INDEX_PATH).unlink()
    (root / REBUILD_PATH).unlink()
    with contextlib.closing(ActivePartIndex(root)) as index:
        assert index.active() == expected


@pytest.mark.parametrize('damaged_token', [False, True])
def test_posix_generation_write_failure_is_retryable(tmp_path, monkeypatch, damaged_token):
    from types import SimpleNamespace
    from backtest.discovery.data import compaction_work as work
    monkeypatch.setattr(work, 'os', SimpleNamespace(**(vars(work.os) | {'name': 'posix'})))
    root = tmp_path / 'fixture'
    fixture(root, 12)
    token = root / work.INTENTS / work.DIRECTORY_TOKEN
    token.parent.mkdir(parents=True, exist_ok=True)
    if damaged_token:
        token.write_text('broken JSON')
    temporary = token.with_name(f'.{token.name}.{os.getpid()}.tmp')
    temporary.write_text('interrupted generation write')
    replace = os.replace

    def unavailable(*args):
        raise PermissionError('generation unavailable')

    monkeypatch.setattr(os, 'replace', unavailable)
    with pytest.raises(PermissionError, match='generation unavailable'):
        rebuild(cold(root))
    assert temporary.exists()
    monkeypatch.setattr(os, 'replace', replace)
    index = cold(root)
    assert rebuild(index)
    with contextlib.closing(index):
        oracle(index)
    generation = token.read_bytes()
    index = cold(root)
    assert rebuild(index)
    index.close()
    assert token.read_bytes() == generation and not temporary.exists()
