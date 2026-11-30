import json
import subprocess
import sys
from pathlib import Path

import pytest
import backtest.discovery.data.l2_persistence as p
from test_l2_persistence import _spool, _frame, _checkpoint


@pytest.fixture(scope="module")
def cases():
    repo = Path(__file__).resolve().parents[2]
    # Use the loader directly: the CLI opens an unrelated Unix IPC socket whose
    # path can exceed the host limit after another fixture selects a long TMPDIR.
    return json.loads(subprocess.check_output(["node", "--import", (repo / "runtime/node_modules/tsx/dist/loader.mjs").as_uri(), str(repo / "runtime/tests/fixtures/wave-a-differential.mts")], cwd=repo, text=True))


@pytest.mark.parametrize("name", ["D1", "D2", "D3", "D4", "D5", "D6"])
def test_production_differential(tmp_path, cases, name):
    case = next(c for c in cases if c["name"] == name)
    root = tmp_path / "dataset"
    p.write_spool(_spool(tmp_path / "spool.json", case["records"]), root)
    actual = p.replay_interval(root, venue=case["venue"], venue_symbol=case["venue_symbol"], start_ms=0, end_ms=2000)
    assert actual == case["expected"]
    trace = []
    p.replay_interval(root, venue=case["venue"], venue_symbol=case["venue_symbol"], start_ms=0, end_ms=2000, trace=trace)
    assert trace == case["decisions"]


@pytest.mark.parametrize("name", ["D1", "D2", "D3", "D4", "D5", "D6"])
def test_production_checkpoint_continuation(tmp_path, cases, name):
    case = next(c for c in cases if c["name"] == name)
    for index, checkpoint in enumerate(case["checkpoints"]):
        root = tmp_path / str(index)
        p.write_spool(_spool(tmp_path / f"{index}.json", case["records"], [checkpoint]), root)
        anchor = int(checkpoint["source_stream_ordinal"])
        trace = []
        actual = p.replay_interval(root, venue=case["venue"], venue_symbol=case["venue_symbol"], start_ms=1000+anchor, end_ms=2000, trace=trace)
        assert actual == case["expected"][anchor:]
        assert trace == case["decisions"][anchor:]


def test_checkpoint_cannot_precede_its_rest_source(tmp_path, cases):
    case = cases[0]
    root = tmp_path / "dataset"
    checkpoint = case["checkpoints"][0]
    p.write_spool(_spool(tmp_path / "cp.json", case["records"], [checkpoint]), root)
    actual = p.replay_interval(root, venue="binance", venue_symbol="BTCUSDT", start_ms=checkpoint["checkpoint_time"], end_ms=2000)
    assert actual == case["expected"][1:]


def test_fixed_window_avoids_unrelated_materialization(tmp_path, monkeypatch):
    root = tmp_path / "dataset"
    p.write_spool(_spool(tmp_path / "base.json", [_frame("1", event="snapshot", available_time=1000)], [_checkpoint()]), root)
    for n in range(3):
        rows = [_frame(str(100 + n * 1000 + i), available_time=100000 + i) for i in range(1000)]
        p.write_spool(_spool(tmp_path / f"other-{n}.json", rows, created_at=2000+n), root)
    original = p.pq.ParquetFile.read
    materialized = 0
    def counted(self, *args, **kwargs):
        nonlocal materialized
        table = original(self, *args, **kwargs)
        materialized += table.num_rows
        return table
    monkeypatch.setattr(p.pq.ParquetFile, "read", counted)
    p.replay_interval(root, venue="okx", venue_symbol="BTC-USDT-SWAP", start_ms=1000, end_ms=1001)
    assert materialized < 20, f"materialized {materialized} rows for a fixed one-row interval"


def test_replay_scale_fresh_process_rss(tmp_path):
    """Hold the window fixed while scaling old history and unrelated lanes 50x."""
    reports = []
    for count in (1000, 50000):
        root = tmp_path / str(count)
        frame = _frame("200000", event="snapshot", available_time=1000000)
        checkpoint = {**_checkpoint(), "checkpoint_time": 1000000, "source_frame_id": frame["source_frame_id"],
                      "source_fact_content_hash": frame["fact_content_hash"], "source_stream_ordinal": "200000",
                      "latest_received_time": 999999, "latest_available_time": 1000000}
        delta = _frame("200001", available_time=1000001, prev_seq_id="10")
        p.write_spool(_spool(tmp_path / f"base-{count}.json", [frame, delta], [checkpoint]), root)
        # Each descriptor is committed exactly as in production; fixture construction
        # is outside the fresh process whose RSS/row materialization is measured.
        for lane in ("old", "symbol", "venue"):
            rows = [_frame(str(i+1), available_time=i+1) for i in range(count)]
            for row in rows:
                if lane == "symbol":
                    row.update(symbol="ETHUSDT", venue_symbol="ETH-USDT-SWAP")
                elif lane == "venue":
                    row.update(venue="bybit", venue_symbol="BTCUSDT", seq_id=None, prev_seq_id=None,
                               deprecated_checksum=None, update_id=row["stream_ordinal"], cross_sequence=row["stream_ordinal"])
                content = ["venue", "market_type", "symbol", "venue_symbol", "source", "event_type", "exchange_event_time_native", "exchange_event_time_unit", "first_update_id", "final_update_id", "previous_final_update_id", "last_update_id", "seq_id", "prev_seq_id", "deprecated_checksum", "update_id", "cross_sequence", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes"]
                row["fact_content_hash"] = p._hash_fields("microstructure.exact-l2-fact.v1", [(f, row[f]) for f in content])
                occurrence = ["venue", "market_type", "venue_symbol", "source", "event_type", "cycle_id", "stream_ordinal", "local_frame_ordinal", "received_time", "available_time", "fact_content_hash"]
                row["source_frame_id"] = p._hash_fields("microstructure.exact-l2-captured-occurrence.v1", [(f, row[f]) for f in occurrence])
            p.write_spool(_spool(tmp_path / f"{lane}-{count}.json", rows, created_at=count), root)
        code = "import json,sys; from pathlib import Path; from backtest.discovery.data.l2_persistence import replay_interval; m={}; result=replay_interval(Path(sys.argv[1]),venue='okx',venue_symbol='BTC-USDT-SWAP',start_ms=1000000,end_ms=1000001,metrics=m); print(json.dumps({'result':result,**m}))"
        report = json.loads(subprocess.check_output([sys.executable, "-c", code, str(root)], cwd=Path(__file__).resolve().parents[2], text=True))
        reports.append(report)
    print("WAVE_A_SCALE=" + json.dumps(reports))
    assert reports[0]["result"] == reports[1]["result"] == [{"available_time": 1000001, "best_bid": "100.00", "best_ask": "101.00"}]
    assert [r["rows_materialized"] for r in reports] == [3, 3]
    assert [r["files_selected"] for r in reports] == [2, 2]
    assert reports[1]["rows_total"] > reports[0]["rows_total"] * 40
    assert reports[1]["peak_rss_bytes"] <= reports[0]["peak_rss_bytes"] + 32 * 1024**2
