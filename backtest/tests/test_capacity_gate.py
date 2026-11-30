"""Focused tests for certification partitioning and fail-closed resume."""
import sqlite3
import json
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backtest.scripts import capacity_gate as gate
from backtest.tests.test_l2_persistence import _frame, _control
from backtest.tests.test_replay_boundary_causality import checkpoint, land


def test_capacity_cli_requires_paths_and_reports_native_peak():
    result = subprocess.run([sys.executable, gate.__file__, "baseline", "binance|BTCUSDT"], capture_output=True, text=True)
    assert result.returncode == 2
    assert all(flag in result.stderr for flag in ("--prior", "--evidence", "--root"))
    assert gate.memory()["peak_rss"] > 0


def test_disk_preflight_checks_space_and_stale_files(tmp_path, monkeypatch):
    evidence, scratch = tmp_path / "evidence", tmp_path / "scratch"
    evidence.mkdir(); scratch.mkdir()
    monkeypatch.setattr(gate, "EVIDENCE", evidence)
    monkeypatch.setattr(gate.tempfile, "gettempdir", lambda: str(scratch))
    monkeypatch.setattr(gate.shutil, "disk_usage", lambda _: SimpleNamespace(free=gate.MIN_FREE_BYTES))
    assert all(free >= gate.MIN_FREE_BYTES for free in gate.disk_preflight()["free_bytes"].values())
    monkeypatch.setattr(gate.shutil, "disk_usage", lambda _: SimpleNamespace(free=gate.MIN_FREE_BYTES - 1))
    with pytest.raises(ValueError, match="CAPACITY_TEMP_DISK_BELOW_4_GIB"):
        gate.disk_preflight()
    monkeypatch.setattr(gate.shutil, "disk_usage", lambda _: SimpleNamespace(free=gate.MIN_FREE_BYTES))
    (scratch / "l2-authority-abandoned").mkdir()
    assert str(scratch / "l2-authority-abandoned") in gate.disk_preflight()["stale_previous_capacity_temp"]


def test_final_book_state_survives_progress_json_roundtrip(tmp_path):
    from backtest.discovery.data.l2_reconstruction import ReplayBook
    book = ReplayBook("okx")
    book.latest = {"available_time":datetime(2026,9,23,tzinfo=timezone.utc)}
    state = gate.book_state(book)
    gate.save(tmp_path/"progress.json", {"final_state":state})
    assert gate.read(tmp_path/"progress.json")["final_state"] == state
    assert isinstance(state["latest"]["available_time"], int)


@pytest.mark.parametrize("timezone", ["America/New_York", "Asia/Tokyo", "UTC"])
def test_replay_window_is_utc_independent_of_host_zone(tmp_path, monkeypatch, timezone):
    import duckdb
    connect = duckdb.connect
    def zoned_connection():
        db = connect()
        db.execute("SET TimeZone=?", [timezone])
        return db
    monkeypatch.setattr(duckdb,"connect",zoned_connection)
    root = land(tmp_path,[_frame("1",event="snapshot",available_time=900),
                         _frame("2",available_time=1100,prev_seq_id="10",seq_id="11")],[])
    trace = []
    views = gate.replay(root,venue="okx",venue_symbol="BTC-USDT-SWAP",start_ms=0,end_ms=998,
                        trace=trace,authoritative=True)
    assert len(trace) == len(views) == 1
    assert views[0]["available_time"] == 900


def test_window_cut_cannot_reorder_nonmonotonic_availability():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE facts(ordinal INTEGER,t INTEGER)")
    db.executemany("INSERT INTO facts VALUES (?,?)", [(1,0),(2,61000),(3,59000),(4,63000),(5,120001)])
    windows, changes = gate.plan_windows(db, 1, 120001)
    assert windows == [(0,61000),(61001,119999),(120000,120001)]
    assert changes[0] == {"requested":60000,"effective":61001}
    assert [r[0] for start,end in windows for r in db.execute(
        "SELECT ordinal FROM facts WHERE t>=? AND t<=? ORDER BY ordinal", (start,end))] == [1,2,3,4,5]


def test_nonmonotonic_window_boundary_replays_exactly(tmp_path, monkeypatch):
    rows = [_frame(str(i+1),event="snapshot" if i==0 else "delta",available_time=at,
                   prev_seq_id=str(9+i) if i else "-1",seq_id=str(10+i))
            for i,at in enumerate([1000,62000,60000,64000,121001])]
    root = land(tmp_path,rows,[])
    monkeypatch.setattr(gate,"EVIDENCE",tmp_path)
    db = gate.open_reference(tmp_path/'reference.sqlite')
    full = gate.Trace(db,reference=True,expected=5)
    gate.replay(root,venue="okx",venue_symbol="BTC-USDT-SWAP",start_ms=0,end_ms=121001,trace=full,authoritative=True)
    expected = full.summary()
    windows, changes = gate.plan_windows(db,1,121001)
    assert changes[0]["effective"] == 62001
    count = 0
    for start,end in windows:
        n=db.execute("SELECT count(*) FROM facts WHERE t>=? AND t<=?",(start,end)).fetchone()[0]
        trace=gate.Trace(db,reference=False,start=start,end=end,expected=n)
        gate.replay(root,venue="okx",venue_symbol="BTC-USDT-SWAP",start_ms=start,end_ms=end,
                    trace=trace,view=lambda book,at: None,authoritative=True)
        result=trace.summary(); count+=result["count"]
    assert count==5 and result["final_state"]==expected["final_state"]


@pytest.mark.parametrize("field", ["authority_digest","source_digest","source_commit","config_digest","harness_digest"])
def test_resume_rejects_each_changed_identity(field):
    original = {name:"same" for name in ("authority_digest","source_digest","source_commit","config_digest","harness_digest")}
    gate.check_resume(original, dict(original))
    with pytest.raises(ValueError, match="RESUME_IDENTITY_MISMATCH"):
        gate.check_resume(original, {**original,field:"changed"})


@pytest.mark.parametrize("cut", [999,1000,1001,1199,1200,1201,1300,1400,1401,1500,1501])
def test_exact_boundary_digests_controls_checkpoints_replacement(tmp_path, monkeypatch, cut):
    source = _frame("1",event="snapshot",available_time=900)
    update = _frame("2",available_time=1100,prev_seq_id="10",seq_id="11",bid_sizes=["3.0"])
    replacement = _frame("5",event="snapshot",available_time=1400,bid_prices=["99.0"],ask_prices=["101.0"])
    rows = [source,update,_control("3","DISCONNECT",1200),_control("4","RESYNC_START",1300),
            replacement,_control("6","RESYNC_COMPLETE",1401),
            _frame("7",available_time=1500,prev_seq_id="10",seq_id="11",bid_prices=["99.0"],bid_sizes=["5.0"])]
    root = land(tmp_path,rows,[checkpoint(source,created=1000)])
    monkeypatch.setattr(gate,"EVIDENCE",tmp_path)
    db = gate.open_reference(tmp_path/'reference.sqlite')
    full = gate.Trace(db,reference=True,expected=len(rows))
    gate.replay(root,venue="okx",venue_symbol="BTC-USDT-SWAP",start_ms=0,end_ms=1600,trace=full,authoritative=True)
    expected = full.summary()
    counts = rejects = 0
    final = None
    for start,end in ((0,cut-1),(cut,1600)):
        count = db.execute("SELECT count(*) FROM facts WHERE t>=? AND t<=?",(start,end)).fetchone()[0]
        trace = gate.Trace(db,reference=False,start=start,end=end,expected=count)
        gate.replay(root,venue="okx",venue_symbol="BTC-USDT-SWAP",start_ms=start,end_ms=end,
                    trace=trace,view=lambda book,at: None,authoritative=True)
        result = trace.summary()
        counts += result["count"]; rejects += result["rejected"]
        final = result["final_state"] or final
    assert counts == expected["count"] and rejects == expected["rejected"]
    assert final == expected["final_state"]
