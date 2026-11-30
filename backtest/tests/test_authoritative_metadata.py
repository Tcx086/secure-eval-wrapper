"""Marker authority, exact lineage equivalence, and disposable resolver state."""
import contextlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from backtest.discovery.data import l2_persistence as p, active_part_rebuild as r
from backtest.discovery.data.active_part_index import ActivePartIndex, INDEX_PATH, path_identity


def descriptor(name, dataset="frames"):
    prefix = "l2/schema_v1" if dataset == "frames" else dataset + "/schema_v1"
    return dict(relative_path=f"{prefix}/{name}.parquet", dataset=dataset, row_count=1, sha256=name)


def marker(root, name, value, compaction=False):
    path = root / ("compaction/commits" if compaction else "commits") / (name + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return path


def compact(root, name, sources, output):
    return marker(root, name, dict(schema_version=p.COMPACTION_VERSION, dataset=output["dataset"],
                                  sources=[x["relative_path"] for x in sources], output=output), True)


@pytest.mark.parametrize("levels", [0, 1, 3])
def test_exact_active_authority_multiple_datasets_and_chains(tmp_path, levels):
    for dataset in ("frames", "controls", "checkpoints"):
        for chain in range(2):
            source = descriptor(f"{chain}-0", dataset)
            marker(tmp_path, f"{dataset}-{chain}", {"files": [source]})
            for level in range(levels):
                output = descriptor(f"{chain}-{level+1}", dataset)
                compact(tmp_path, f"{dataset}-{chain}-{level}", [source], output)
                source = output
    active, nodes = p._resolve_compaction_lineage(tmp_path)
    assert p._active_descriptors(tmp_path, authoritative=True) == (active, {x: nodes[x] for x in active})
    assert len(active) == 6
    assert not (tmp_path / INDEX_PATH).exists()


@pytest.mark.parametrize("damage", ["twice", "reused", "unknown", "dataset", "source_dataset",
                                    "cycle", "unreachable", "conflict", "noncanonical"])
def test_old_new_conflict_classification(tmp_path, damage):
    a, b, c = [descriptor(x) for x in "abc"]
    marker(tmp_path, "a", {"files": [a]})
    compact(tmp_path, "b", [a], b)
    if damage == "twice":
        compact(tmp_path, "c", [a], c)
    elif damage == "reused":
        compact(tmp_path, "again", [a], b)
    elif damage == "unknown":
        compact(tmp_path, "c", [descriptor("missing")], c)
    elif damage == "dataset":
        path = compact(tmp_path, "c", [b], c)
        value = json.loads(path.read_text()); value["dataset"] = "controls"
        path.write_text(json.dumps(value))
    elif damage == "source_dataset":
        compact(tmp_path, "c", [b], descriptor("c", "controls"))
    elif damage in ("cycle", "unreachable"):
        d = descriptor("d")
        compact(tmp_path, "c", [d], c)
        compact(tmp_path, "d", [c], d)
        if damage == "unreachable":
            compact(tmp_path, "e", [c], descriptor("e"))
    elif damage == "conflict":
        marker(tmp_path, "conflict", {"files": [{**a, "row_count": 2}]})
    else:
        marker(tmp_path, "alias", {"files": [{**a, "relative_path": "l2/schema_v1/./a.parquet"}]})
    for resolve in (p._resolve_compaction_lineage, r.authoritative_descriptors):
        with pytest.raises(ValueError, match="COMPACTION_LINEAGE_CONFLICT"):
            resolve(tmp_path)


def test_cache_is_never_authority_and_temporary_cleanup_on_all_exits(tmp_path, monkeypatch):
    root, temporary = tmp_path / "facts", tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr(r.tempfile, "tempdir", str(temporary))
    path = marker(root, "a", {"files": [descriptor("a")]})
    cache = root / INDEX_PATH
    cache.parent.mkdir(parents=True); cache.write_bytes(b"untrusted cache")
    def snapshot():
        return {str(x.relative_to(root)): x.read_bytes() for x in root.rglob('*') if x.is_file()}
    before = snapshot()
    assert len(r.authoritative_descriptors(root)[0]) == 1
    assert snapshot() == before and not list(temporary.iterdir())
    path.write_text('{"files": [')
    before = snapshot()
    with pytest.raises(ValueError):
        r.authoritative_descriptors(root)
    assert snapshot() == before and not list(temporary.iterdir())


def test_standalone_path_alias_rejected_by_both_resolvers(tmp_path):
    marker(tmp_path, "alias", {"files": [{**descriptor("a"), "relative_path": "l2/schema_v1/./a.parquet"}]})
    for resolve in (p._resolve_compaction_lineage, r.authoritative_descriptors):
        with pytest.raises(ValueError, match="COMPACTION_LINEAGE_CONFLICT: noncanonical path"):
            resolve(tmp_path)


def test_descriptor_conflict_does_not_depend_on_hash(tmp_path, monkeypatch):
    from backtest.discovery.data import active_part_index as index
    monkeypatch.setattr(index, "_digest", lambda _: "collision")
    marker(tmp_path, "a", {"files": [descriptor("a")]})
    marker(tmp_path, "b", {"files": [{**descriptor("a"), "row_count": 2}]})
    with pytest.raises(ValueError, match="incompatible file descriptors"):
        r.authoritative_descriptors(tmp_path)


def test_path_identity_matches_platform_policy():
    lower = "l2/schema_v1/reviewcase.parquet"
    upper = "l2/schema_v1/REVIEWCASE.parquet"
    assert path_identity(lower, windows=True) == path_identity(upper, windows=True)
    assert path_identity(lower, windows=False) != path_identity(upper, windows=False)
    for left, right in ((lower, upper), ("l2/schema_v1/straße.parquet", "l2/schema_v1/strasse.parquet")):
        assert (path_identity(left, windows=True) == path_identity(right, windows=True)) == (PureWindowsPath(left) == PureWindowsPath(right))
        assert (path_identity(left, windows=False) == path_identity(right, windows=False)) == (PurePosixPath(left) == PurePosixPath(right))


def test_distinct_unicode_paths_stay_distinct(tmp_path):
    marker(tmp_path, "one", {"files": [descriptor("straße")]})
    marker(tmp_path, "two", {"files": [descriptor("strasse")]})
    with contextlib.closing(ActivePartIndex(tmp_path)) as index:
        assert len(index.active()[0]) == 2


@pytest.mark.parametrize("scenario", ["coexist", "wrong_case_source", "case_distinct_outputs"])
def test_explicit_posix_sql_identity_on_windows_host(tmp_path, monkeypatch, scenario):
    monkeypatch.setattr(p, "WINDOWS_LINEAGE", False)
    lower, upper = descriptor("foo"), descriptor("FOO")
    if scenario == "coexist":
        marker(tmp_path, "landing", {"files": [lower, upper]})
    elif scenario == "wrong_case_source":
        marker(tmp_path, "landing", {"files": [lower]})
        compact(tmp_path, "compact", [upper], descriptor("output"))
    else:
        marker(tmp_path, "landing", {"files": [descriptor("one"), descriptor("two")]})
        compact(tmp_path, "first", [descriptor("one")], lower)
        compact(tmp_path, "second", [descriptor("two")], upper)
    if scenario == "wrong_case_source":
        with pytest.raises(ValueError, match="unknown source"):
            ActivePartIndex(tmp_path)
    else:
        with contextlib.closing(ActivePartIndex(tmp_path)) as index:
            assert index.counts()["active_part_count"] == 2
            assert {row[0] for row in index.db.execute("SELECT path FROM parts WHERE descriptor IS NOT NULL")} == {lower["relative_path"], upper["relative_path"]}


@pytest.mark.skipif(os.name != "nt", reason="WindowsPath identity")
@pytest.mark.parametrize("scenario", ["conflict", "case_only_descriptor", "equivalent", "source_lower", "source_upper",
                                       "reused_output", "double_consumption", "chain", "independent"])
def test_case_alias_graph_matches_oracle(tmp_path, scenario):
    lower = descriptor("reviewcase")
    upper = {**lower, "relative_path": lower["relative_path"].replace("reviewcase", "REVIEWCASE")}
    output = descriptor("output")
    if scenario == "conflict":
        marker(tmp_path, "one", {"files": [lower]})
        marker(tmp_path, "two", {"files": [{**upper, "row_count": 2}]})
    elif scenario == "case_only_descriptor":
        marker(tmp_path, "one", {"files": [lower]})
        marker(tmp_path, "two", {"files": [upper]})
    elif scenario == "equivalent":
        marker(tmp_path, "one", {"files": [lower]})
        marker(tmp_path, "two", {"files": [lower]})
    elif scenario in ("source_lower", "source_upper"):
        landed, referenced = (lower, upper) if scenario == "source_lower" else (upper, lower)
        marker(tmp_path, "one", {"files": [landed]})
        compact(tmp_path, "compact", [referenced], output)
    elif scenario == "reused_output":
        marker(tmp_path, "one", {"files": [lower, descriptor("other")]})
        compact(tmp_path, "first", [lower], output)
        compact(tmp_path, "second", [descriptor("other")],
                {**output, "relative_path": output["relative_path"].replace("output", "OUTPUT")})
    elif scenario == "double_consumption":
        marker(tmp_path, "one", {"files": [lower]})
        compact(tmp_path, "first", [lower], output)
        compact(tmp_path, "second", [upper], descriptor("second"))
    elif scenario == "chain":
        marker(tmp_path, "one", {"files": [lower]})
        compact(tmp_path, "first", [upper], output)
        compact(tmp_path, "second", [{**output, "relative_path": output["relative_path"].upper()}], descriptor("final"))
    else:
        marker(tmp_path, "one", {"files": [lower, descriptor("distinct")]})
    failures = {"conflict", "case_only_descriptor", "reused_output", "double_consumption"}
    if scenario in failures:
        for resolve in (p._resolve_compaction_lineage, r.authoritative_descriptors):
            with pytest.raises(ValueError, match="COMPACTION_LINEAGE_CONFLICT"):
                resolve(tmp_path)
    else:
        old_active, old_nodes = p._resolve_compaction_lineage(tmp_path)
        assert r.authoritative_descriptors(tmp_path) == (old_active, {path: old_nodes[path] for path in old_active})
        with contextlib.closing(ActivePartIndex(tmp_path)) as index:
            assert index.active() == (old_active, {path: old_nodes[path] for path in old_active})
            if scenario in {"source_lower", "source_upper", "chain"}:
                assert index.committed_path(tmp_path / upper["relative_path"])


@pytest.mark.skipif(os.name != "nt", reason="WindowsPath identity")
def test_incremental_source_alias_matches_oracle(tmp_path):
    lower = descriptor("reviewcase")
    marker(tmp_path, "landing", {"files": [lower]})
    with contextlib.closing(ActivePartIndex(tmp_path)):
        pass
    compact(tmp_path, "compaction", [{**lower, "relative_path": lower["relative_path"].upper()}], descriptor("output"))
    old_active, old_nodes = p._resolve_compaction_lineage(tmp_path)
    with contextlib.closing(ActivePartIndex(tmp_path, reconcile=True)) as index:
        assert index.active() == (old_active, {path: old_nodes[path] for path in old_active})


@pytest.mark.skipif(os.name != "nt", reason="WindowsPath identity")
def test_existing_file_case_alias_stays_canonical(tmp_path):
    lower = descriptor("reviewcase")
    path = tmp_path / lower["relative_path"]
    path.parent.mkdir(parents=True)
    path.write_bytes(b"existing source")
    marker(tmp_path, "landing", {"files": [lower]})
    compact(tmp_path, "compaction", [{**lower, "relative_path": lower["relative_path"].replace("reviewcase", "REVIEWCASE")}], descriptor("output"))
    old_active, old_nodes = p._resolve_compaction_lineage(tmp_path)
    assert r.authoritative_descriptors(tmp_path) == (old_active, {path: old_nodes[path] for path in old_active})


def test_cached_io_failure_uses_bounded_marker_fallback(tmp_path, monkeypatch):
    marker(tmp_path, "a", {"files": [descriptor("a")]})
    monkeypatch.setattr(ActivePartIndex, "__init__", lambda *a, **kw: (_ for _ in ()).throw(OSError("cache unavailable")))
    monkeypatch.setattr(p, "_resolve_compaction_lineage", lambda *a, **kw: pytest.fail("unbounded fallback"))
    assert len(p._active_descriptors(tmp_path)[0]) == 1


def test_real_marker_edit_invalidates_saved_resume_identity(tmp_path, monkeypatch):
    from backtest.scripts import capacity_gate as gate
    root, evidence, prior = tmp_path / "facts", tmp_path / "evidence", tmp_path / "prior"
    evidence.mkdir(); prior.mkdir()
    path = marker(root, "a", {"files": [descriptor("a")]})
    (evidence / "validation-source.json").write_text('{}')
    (prior / "l2-authority-audit.json").write_text('{"files": []}')
    monkeypatch.setattr(gate, "ROOT", root)
    monkeypatch.setattr(gate, "EVIDENCE", evidence)
    monkeypatch.setattr(gate, "PRIOR", prior)
    saved = gate.identity({"window_minutes": 60})
    gate.save(evidence / "checkpoint.json", {"identity": saved, "completed": [{"exact_digest": "retained"}]})
    gate.check_resume(saved, gate.identity({"window_minutes": 60}))
    path.write_bytes(path.read_bytes() + b" ")
    changed = gate.identity({"window_minutes": 60})
    assert changed["authority_digest"] != saved["authority_digest"]
    with pytest.raises(ValueError, match="RESUME_IDENTITY_MISMATCH"):
        gate.check_resume(saved, changed)
    assert gate.read(evidence / "checkpoint.json")["completed"] == [{"exact_digest": "retained"}]
