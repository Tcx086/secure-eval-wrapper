"""Admission is read-only; only the Parquet test writes disposable fixture facts."""
from pathlib import Path, PureWindowsPath
import hashlib
import json
import os
import pytest
import pyarrow.parquet as pq
from backtest.discovery.data import capture_paths as c, l2_persistence as p
from test_l2_persistence import _frame, _control, _checkpoint

DRIVE = PureWindowsPath("Z:", "/")


def root_of_length(length):
    return str(DRIVE / ("a" * (length-3)))


def config(root=str(DRIVE / "short"), rid="s"):
    return dict(roots=dict(dataset=root, state=root, run=root), run_id=rid,
                dataset_suffix=f"l2-data/{rid}/parquet", venues=["binance", "okx"], symbols=["BTCUSDT", "ETHUSDT"])


@pytest.mark.parametrize("length", [240, 250, 255, 259, 260, 261, 265])
def test_absolute_boundary_uses_worst_required_temp(length):
    base = config(root_of_length(4))
    expansion = c.admit(base, platform="win32")["candidate_length"] - 4
    report = c.admit(config(root_of_length(length-expansion)), platform="win32")
    assert report["candidate_length"] == length
    assert report["result"] == ("PASS" if length <= 259 else "FAIL")
    assert ".parquet.4294967295.tmp" in report["longest_expanded_candidate"]
    if length > 259:
        assert report["classification"] == "V2_PATH_BUDGET_EXCEEDED"
        assert report["failing_candidate_length"] == length
        assert report["limit"] == 259
        assert "acquisition was not started" in report["message"]
        assert report["root_budgets"]["dataset"]["maximum_safe_root_length"] == 259-expansion
        assert len(json.dumps(report)) < 8192


@pytest.mark.parametrize("root,rid,expected", [
    (root_of_length(52), "r"*19, "PASS"),
    (root_of_length(45), "r"*18, "PASS"),
    (root_of_length(103), "r"*37, "FAIL"),
    # Explicitly approved revised contract: full uint64/PID budget rejects this
    # historically short-ordinal root (264 at the worst checkpoint temporary).
    (root_of_length(67), "r"*25, "FAIL"),
    (root_of_length(4), "r"*128, "FAIL"),
])
def test_known_configurations(root, rid, expected):
    assert c.admit(config(root, rid), platform="win32")["result"] == expected


def test_exact_incident_and_repeated_id_budget():
    # Same lengths as the incident; exact host paths are in the Runtime tests.
    rid = "r"*37
    root = PureWindowsPath(root_of_length(65)) / rid
    final = root / "l2-data" / rid / "parquet" / c.l2_part_relative("controls", "binance", "BTCUSDT", "2026-10-04", 1, 2, "9d1eb04b9d50cc19")
    assert c.units(c.python_temporary(final, 5136)) == 265
    report = c.admit(config(str(root), rid), platform="win32")
    assert report["result"] == "FAIL"
    assert report["root_budgets"]["dataset"]["run_id_occurrences"] == 2
    assert report["root_budgets"]["dataset"]["maximum_safe_run_id_length"] < len(rid)


def test_temporary_can_fail_with_accepted_final():
    base = config(root_of_length(4))
    expansion = c.admit(base, platform="win32")["candidate_length"] - 4
    report = c.admit(config(root_of_length(260-expansion)), platform="win32")
    temporary = PureWindowsPath(report["longest_expanded_candidate"])
    final = temporary.with_name(temporary.name[1:].removesuffix(".4294967295.tmp"))
    assert c.units(final) < 260 and report["result"] == "FAIL"


def test_non_windows_and_utf16_and_invalid_components():
    assert c.admit(config("/tmp/" + "a"*200, "r"*128), platform="linux")["result"] == "PASS"
    assert c.units("😀") == 2
    assert c.admit(config(str(DRIVE / "CON")), platform="win32")["result"] == "FAIL"
    with pytest.raises(ValueError, match="extended/device"):
        c.admit(config("\\\\?\\" + str(DRIVE / "short")), platform="win32")


@pytest.mark.parametrize("venue,symbol,dataset", [
    ("binance", "BTCUSDT", "controls"), ("binance", "ETHUSDT", "frames"),
    ("okx", "BTCUSDT", "frames"), ("okx", "ETHUSDT", "controls"),
    ("binance", "ETHUSDT", "checkpoints"),
])
def test_real_publication_matches_shared_builder_and_preserves_bytes(tmp_path, monkeypatch, venue, symbol, dataset):
    row = _frame(str(c.U64_MAX)) if dataset == "frames" else _control(str(c.U64_MAX), "DISCONNECT", 1000) if dataset == "controls" else _checkpoint()
    row.update(venue=venue, symbol=symbol)
    if dataset == "checkpoints":
        row["source_stream_ordinal"] = str(c.U64_MAX)
    schema = {"frames": p.FRAME_SCHEMA, "controls": p.CONTROL_SCHEMA, "checkpoints": p.CHECKPOINT_SCHEMA}[dataset]
    digest = "f"*64
    relative = c.l2_part_relative(dataset, venue, symbol, "1970-01-01", c.U64_MAX, c.U64_MAX, digest)
    root = tmp_path / "data"
    expected = root / relative
    observed = []
    original_write = pq.write_table
    def write(table, target, **kwargs):
        observed.append(Path(target))
        return original_write(table, target, **kwargs)
    monkeypatch.setattr(pq, "write_table", write)
    stages = []
    def stage(name):
        stages.append(name)
        if name == "after_temp_file":
            assert c.python_temporary(expected).is_file() and not expected.exists()
    result = p._publish_group(root, dataset, schema, [row], digest, stage)
    assert result["relative_path"] == relative
    assert observed == [c.python_temporary(expected)]
    assert stages == ["after_temp_file", "after_parquet_publish"]
    assert expected.is_file() and not observed[0].exists()
    assert pq.ParquetFile(expected).read().schema == schema
    # Baseline publication options and table are unchanged: byte-for-byte output.
    baseline = tmp_path / "baseline.parquet"
    original_write(p._table([row], schema), baseline, compression="zstd", use_dictionary=["venue", "market_type", "symbol", "venue_symbol", "source", "event_type"], write_statistics=True, row_group_size=100_000, version="2.6")
    assert hashlib.sha256(expected.read_bytes()).hexdigest() == hashlib.sha256(baseline.read_bytes()).hexdigest() == result["sha256"]
    predicted = c.candidates(dict(roots=dict(dataset=str(root)), run_id="s", dataset_suffix="", venues=[venue], symbols=[symbol]), windows=os.name == "nt")
    assert str(c.python_temporary(expected, c.WINDOWS_PID_MAX)).replace("1970-01-01", "9999-12-31") in {r["path"] for r in predicted}
