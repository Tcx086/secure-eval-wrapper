from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backtest.engine.datasets import import_duckdb


def index_run(
    *,
    database_path: Path,
    run_id: str,
    manifest: dict[str, Any],
    params_by_strategy: dict[str, dict[str, Any]],
    trades: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    metrics: dict[str, Any],
    run_dir: Path,
) -> None:
    database_path = database_path.resolve()
    if not database_path.is_file():
        raise FileNotFoundError(f"research index does not exist: {database_path}")
    duckdb = import_duckdb()
    connection = duckdb.connect(str(database_path))
    try:
        connection.execute("BEGIN TRANSACTION")
        connection.execute(
            "INSERT OR REPLACE INTO runs VALUES (?, ?, ?, ?, ?)",
            [
                run_id,
                str(run_dir.resolve()),
                manifest["engine_version"],
                manifest["config_digest"],
                json.dumps(manifest, sort_keys=True, separators=(",", ":")),
            ],
        )
        for strategy in manifest["strategies"]:
            connection.execute(
                "INSERT OR REPLACE INTO strategies VALUES (?, ?, ?, ?)",
                [
                    strategy["strategy_id"], strategy["strategy_version"],
                    bool(strategy.get("simulation_eligible", True)),
                    json.dumps(strategy, sort_keys=True, separators=(",", ":")),
                ],
            )
            connection.execute(
                "DELETE FROM parameters WHERE run_id=? AND strategy_id=?",
                [run_id, strategy["strategy_id"]],
            )
            for name, value in sorted(params_by_strategy[strategy["strategy_id"]].items()):
                connection.execute(
                    "INSERT INTO parameters VALUES (?, ?, ?, ?)",
                    [run_id, strategy["strategy_id"], name, json.dumps(value, sort_keys=True)],
                )
        for dataset in manifest["datasets"]:
            connection.execute(
                "INSERT OR REPLACE INTO datasets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    dataset["dataset_id"], dataset["venue"], dataset["symbol"],
                    dataset["market_type"], dataset["interval"], str(dataset["start"]),
                    str(dataset["end"]), int(dataset["row_count"]), dataset["source"],
                    dataset["digest"], dataset["schema_version"], bool(dataset["native_interval"]),
                ],
            )
        connection.execute("DELETE FROM trades WHERE run_id=?", [run_id])
        for row in trades:
            connection.execute(
                "INSERT INTO trades VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run_id, row["trade_id"], row["strategy_id"], row["symbol"], row["side"],
                    row["entry_time"], row["exit_time"], row["entry_price"], row["exit_price"],
                    row["quantity"], row["gross_pnl"], row["fees"], row["net_pnl"],
                    row["entry_decision_id"], row["exit_decision_id"],
                ],
            )
        connection.execute("DELETE FROM fills WHERE run_id=?", [run_id])
        for row in fills:
            connection.execute(
                "INSERT INTO fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run_id, row["fill_id"], row["decision_id"], row["event_time"],
                    row["strategy_id"], row["symbol"], row["order_side"],
                    row["position_effect"], row["quantity"], row["price"],
                    row["notional"], row["fee"],
                ],
            )
        connection.execute("DELETE FROM metrics WHERE run_id=?", [run_id])
        for scope, values in metrics.items():
            for name, value in values.items():
                connection.execute(
                    "INSERT INTO metrics VALUES (?, ?, ?, ?)",
                    [run_id, scope, name, None if value is None else float(value)],
                )
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
