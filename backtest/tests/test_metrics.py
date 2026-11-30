from __future__ import annotations

import math

import pytest

from backtest.metrics.standard import (
    STANDARD_METRIC_NAMES,
    reconcile_metrics,
    standardized_metrics,
)


def fixture_rows():
    trades = [
        {
            "side": "long",
            "entry_time": "2026-01-01T00:00:00Z",
            "exit_time": "2026-01-01T01:00:00Z",
            "gross_pnl": 20.0,
            "net_pnl": 18.0,
        },
        {
            "side": "short",
            "entry_time": "2026-01-01T01:00:00Z",
            "exit_time": "2026-01-01T03:00:00Z",
            "gross_pnl": -5.0,
            "net_pnl": -6.0,
        },
    ]
    fills = [
        {"decision_id": "d1", "notional": 100.0, "fee": 1.0, "slippage": 0.5},
        {"decision_id": "d2", "notional": 200.0, "fee": 2.0, "slippage": 1.0},
    ]
    equity = [
        {"event_time": "2026-01-01T00:00:00Z", "equity": 1000.0, "drawdown": 0.0, "exposure_ratio": 0.0},
        {"event_time": "2026-01-01T01:00:00Z", "equity": 1018.0, "drawdown": 0.0, "exposure_ratio": 0.2},
        {"event_time": "2026-01-01T02:00:00Z", "equity": 1015.0, "drawdown": -3.0 / 1018.0, "exposure_ratio": 0.3},
        {"event_time": "2026-01-01T03:00:00Z", "equity": 1012.0, "drawdown": -6.0 / 1018.0, "exposure_ratio": 0.0},
    ]
    return trades, fills, equity


def test_standard_baseline_has_one_exact_vocabulary_and_reconciles() -> None:
    trades, fills, equity = fixture_rows()
    metrics = standardized_metrics(
        initial_equity=1000.0,
        trades=trades,
        fills=fills,
        equity=equity,
        signals=3,
        accepted_signals=2,
    )
    assert set(metrics) == STANDARD_METRIC_NAMES
    assert metrics["signals"] == 3
    assert metrics["accepted_signals"] == 2
    assert metrics["trades"] == 2
    assert metrics["long_trades"] == metrics["short_trades"] == 1
    assert metrics["gross_pnl"] == 15.0
    assert metrics["fees"] == 3.0
    assert metrics["slippage"] == 1.5
    assert metrics["net_pnl"] == 12.0
    assert metrics["return"] == 0.012
    assert metrics["profit_factor"] == 3.0
    assert metrics["maximum_drawdown"] == pytest.approx(6.0 / 1018.0)
    assert metrics["average_holding_time_seconds"] == 5400.0
    assert metrics["median_holding_time_seconds"] == 5400.0
    assert metrics["longest_losing_streak"] == 1
    assert metrics["longest_underwater_period_seconds"] == 3600.0
    assert metrics["sharpe"] is None or math.isfinite(metrics["sharpe"])


def test_reconciliation_rejects_private_metric_drift() -> None:
    trades, fills, equity = fixture_rows()
    metrics = standardized_metrics(
        initial_equity=1000.0, trades=trades, fills=fills, equity=equity
    )
    reconcile_metrics(
        metrics,
        initial_equity=1000.0,
        trades=trades,
        fills=fills,
        equity=equity,
    )
    metrics["net_pnl"] = 999.0
    with pytest.raises(ValueError, match="net_pnl"):
        reconcile_metrics(
            metrics,
            initial_equity=1000.0,
            trades=trades,
            fills=fills,
            equity=equity,
        )


def test_empty_sample_is_finite_and_explicit() -> None:
    metrics = standardized_metrics(initial_equity=1000.0, trades=[], fills=[], equity=[])
    assert set(metrics) == STANDARD_METRIC_NAMES
    assert metrics["trades"] == 0
    assert metrics["profit_factor"] == 0.0
    assert metrics["sharpe"] is None
    assert metrics["ending_equity"] == 1000.0
