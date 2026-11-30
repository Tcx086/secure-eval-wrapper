from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from backtest.discovery.data.research_capture import WINDOW_FILTER, freeze_research_capture


START = "2026-09-02T00:00:00.000Z"
END = "2026-09-09T00:00:00.000Z"
COMMIT = "824e9ca7465622fe8ac4cbc86f844e3d5c341eb5"


def test_mixed_family_freeze_filters_absolute_window_and_is_deterministic(tmp_path: Path) -> None:
    run_id = "research-freeze-test"
    state = tmp_path / "state" / run_id
    landing = tmp_path / "database" / "microstructure" / run_id / "raw-parquet"
    config = tmp_path / "research-first-capture-v2.json"
    config.write_text("{}\n", encoding="utf-8")
    state.mkdir(parents=True)
    landing.mkdir(parents=True)
    contract = {
        "schema_version": "research-run-contract-v1",
        "run_id": run_id,
        "config": str(config.resolve()),
        "config_identity": "config:test",
        "canonical_commit": COMMIT,
        "formal_start": START,
        "formal_end": END,
        "state_root": str(state.resolve()),
        "landing_root": str(landing.resolve()),
    }
    contract_path = state / "contract.json"
    contract_path.write_text(json.dumps(contract), encoding="utf-8")

    _write_trade(landing / "trade.parquet", [
        "2026-09-01T23:59:59.999Z",
        START,
        "2026-09-05T12:00:00.000Z",
        END,
    ])
    for family, venue, symbol in (
        ("option_trade", "DERIBIT", "BTC"),
        ("option_instrument", "DERIBIT", "BTC"),
        ("option_state", "DERIBIT", "ETH"),
        ("market_state", "HYPERLIQUID", "ETH"),
    ):
        _write_fact(landing / f"{family}.parquet", family, venue, symbol)

    first = freeze_research_capture(contract_path=contract_path, landing_root=landing, state_root=state)
    second = freeze_research_capture(contract_path=contract_path, landing_root=landing, state_root=state)
    assert first == second
    manifest = json.loads((state / "freeze" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_id"] == first["manifest_id"]
    assert manifest["canonical_commit"] == COMMIT
    assert manifest["config"]["identity"] == "config:test"
    assert manifest["timestamp_contract"] == "WORKSTATION_RECEIVED_THEN_AVAILABLE_V2"
    assert manifest["window_filter"] == WINDOW_FILTER
    assert manifest["row_counts"]["included"] == 6
    assert manifest["row_counts"]["excluded_before_start"] == 1
    assert manifest["row_counts"]["excluded_at_or_after_end"] == 1
    assert manifest["row_counts"]["family"] == {
        "MARKET_STATE": 1,
        "OPTION_INSTRUMENT": 1,
        "OPTION_STATE": 1,
        "OPTION_TRADE": 1,
        "TRADE": 2,
    }
    assert {item["family"] for item in manifest["family_snapshots"]} == {"TRADE", "OPTION_TRADE", "OPTION_INSTRUMENT", "OPTION_STATE", "MARKET_STATE"}
    report = json.loads((state / "reports" / "research-capture-report.json").read_text(encoding="utf-8"))
    assert report["result"] == "CAPTURE_COMPLETED"
    assert report["formal_research_window"]["semantics"] == "[formal_start, formal_end)"


def _write_trade(target: Path, times: list[str]) -> None:
    timestamps = [_utc(value) for value in times]
    table = pa.table({
        "available_time": pa.array(timestamps, type=pa.timestamp("us", tz="UTC")),
        "received_time": pa.array(timestamps, type=pa.timestamp("us", tz="UTC")),
        "observation_kind": ["TRADE"] * len(times),
        "venue": ["OKX"] * len(times),
        "symbol": ["BTCUSDT"] * len(times),
    })
    pq.write_table(table, target)


def _write_fact(target: Path, family: str, venue: str, symbol: str) -> None:
    timestamp = _utc("2026-09-05T12:00:00.000Z")
    table = pa.table({
        "available_time": pa.array([timestamp], type=pa.timestamp("us", tz="UTC")),
        "received_time": pa.array([timestamp], type=pa.timestamp("us", tz="UTC")),
        "source_family": [family],
        "venue": [venue],
        "source": ["rest"],
        "symbol": [symbol],
        "underlying": [symbol],
    }).replace_schema_metadata({b"d2.source_family": family.encode("ascii")})
    pq.write_table(table, target)


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
