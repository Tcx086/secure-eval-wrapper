from __future__ import annotations

import hashlib
from pathlib import Path

import duckdb
import pandas as pd
import pytest
import yaml

from backtest.engine.datasets import DatasetCatalog
from backtest.engine.registry import load_strategy


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_external_strategy_registry_is_root_contained(tmp_path: Path) -> None:
    strategy_root = tmp_path / "strategies"
    package = strategy_root / "example"
    package.mkdir(parents=True)
    (package / "strategy.py").write_text(
        """
class ExampleStrategy:
    def __init__(self, params): self.params = params
    def describe(self):
        return {"strategy_id": "example", "strategy_version": "v1"}
    def reset(self, run_context=None): pass
    def on_frame(self, frame, portfolio): return ()

def create_strategy(params): return ExampleStrategy(params)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (package / "manifest.yaml").write_text(
        yaml.safe_dump({"strategy_version": "v1", "symbols": ["SYNTH-USD"], "primary_interval": "1m"}),
        encoding="utf-8",
    )
    (package / "params.yaml").write_text("threshold: 1\n", encoding="utf-8")
    registry = strategy_root / "registry.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "active": {
                    "example": {
                        "strategy_version": "v1",
                        "simulation_eligible": True,
                        "module": "example/strategy.py",
                        "manifest": "example/manifest.yaml",
                        "params": "example/params.yaml",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    loaded = load_strategy("example", registry, strategy_root)
    assert loaded.strategy_id == "example"
    assert loaded.params == {"threshold": 1}
    assert set(loaded.source_hashes) == {
        "example/strategy.py",
        "example/manifest.yaml",
        "example/params.yaml",
    }


def test_external_strategy_registry_rejects_escape(tmp_path: Path) -> None:
    strategy_root = tmp_path / "strategies"
    strategy_root.mkdir()
    registry = strategy_root / "registry.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "active": {
                    "escape": {
                        "strategy_version": "v1",
                        "simulation_eligible": True,
                        "module": "../outside.py",
                        "manifest": "../outside.yaml",
                        "params": "../outside-params.yaml",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    for name in ("outside.py", "outside.yaml", "outside-params.yaml"):
        (tmp_path / name).write_text("{}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="below strategy root"):
        load_strategy("escape", registry, strategy_root)


def test_external_dataset_catalog_loads_synthetic_parquet(tmp_path: Path) -> None:
    dataset = tmp_path / "synthetic.parquet"
    data = pd.DataFrame(
        {
            "open_time": pd.to_datetime(["2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z"]),
            "event_time": pd.to_datetime(["2026-01-01T00:01:00Z", "2026-01-01T00:02:00Z"]),
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [10.0, 11.0],
        }
    )
    data.to_parquet(dataset, index=False)
    catalog = tmp_path / "catalog.duckdb"
    connection = duckdb.connect(str(catalog))
    connection.execute(
        """
        CREATE TABLE datasets (
          dataset_id VARCHAR, venue VARCHAR, symbol VARCHAR, market_type VARCHAR,
          interval VARCHAR, start_ts TIMESTAMPTZ, end_ts TIMESTAMPTZ,
          row_count BIGINT, source VARCHAR, digest VARCHAR, schema_version INTEGER,
          path VARCHAR, format VARCHAR, native_interval BOOLEAN
        )
        """
    )
    connection.execute(
        "INSERT INTO datasets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            "synthetic-dataset",
            "fixture",
            "SYNTH-USD",
            "synthetic",
            "1m",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:02:00Z",
            2,
            "generated-test-fixture",
            _digest(dataset),
            1,
            dataset.name,
            "parquet",
            True,
        ],
    )
    connection.close()

    frames, identities = DatasetCatalog(catalog, tmp_path).load_frames(["synthetic-dataset"])
    assert len(frames) == 2
    assert frames[0].event_time == "2026-01-01T00:01:00Z"
    assert identities[0]["digest"] == _digest(dataset)


def test_external_dataset_catalog_rejects_root_escape(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.duckdb"
    connection = duckdb.connect(str(catalog))
    connection.execute(
        """
        CREATE TABLE datasets (
          dataset_id VARCHAR, venue VARCHAR, symbol VARCHAR, market_type VARCHAR,
          interval VARCHAR, start_ts TIMESTAMPTZ, end_ts TIMESTAMPTZ,
          row_count BIGINT, source VARCHAR, digest VARCHAR, schema_version INTEGER,
          path VARCHAR, format VARCHAR, native_interval BOOLEAN
        )
        """
    )
    outside = tmp_path.parent / "outside.csv"
    outside.write_text("open_time,event_time,open,high,low,close,volume\n", encoding="utf-8")
    connection.execute(
        "INSERT INTO datasets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            "escape",
            "fixture",
            "SYNTH-USD",
            "synthetic",
            "1m",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:01:00Z",
            0,
            "generated-test-fixture",
            _digest(outside),
            1,
            "../outside.csv",
            "csv",
            True,
        ],
    )
    connection.close()

    with pytest.raises(ValueError, match="escapes"):
        DatasetCatalog(catalog, tmp_path).load_frames(["escape"])
