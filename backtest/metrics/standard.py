from __future__ import annotations

import math
from datetime import datetime, timezone
from statistics import mean, median, stdev
from typing import Any, Iterable


STANDARD_METRIC_NAMES = frozenset(
    {
        "signals",
        "accepted_signals",
        "trades",
        "long_trades",
        "short_trades",
        "gross_pnl",
        "fees",
        "slippage",
        "net_pnl",
        "return",
        "profit_factor",
        "maximum_drawdown",
        "sharpe",
        "turnover",
        "exposure",
        "win_rate",
        "average_win",
        "average_loss",
        "expectancy",
        "average_holding_time_seconds",
        "median_holding_time_seconds",
        "best_trade",
        "worst_trade",
        "longest_losing_streak",
        "longest_underwater_period_seconds",
        "ending_equity",
    }
)


def _utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _finite(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def _longest_losing_streak(pnls: Iterable[float]) -> int:
    longest = current = 0
    for pnl in pnls:
        if pnl < 0:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def _longest_underwater_seconds(equity: list[dict[str, Any]]) -> float:
    if not equity:
        return 0.0
    ordered = sorted(equity, key=lambda row: _utc(row["event_time"]))
    peak = float(ordered[0]["equity"])
    underwater_start: datetime | None = None
    longest = 0.0
    last_time = _utc(ordered[0]["event_time"])
    for row in ordered:
        timestamp = _utc(row["event_time"])
        value = float(row["equity"])
        last_time = timestamp
        if value >= peak:
            if underwater_start is not None:
                longest = max(longest, (timestamp - underwater_start).total_seconds())
                underwater_start = None
            peak = value
        elif underwater_start is None:
            underwater_start = timestamp
    if underwater_start is not None:
        longest = max(longest, (last_time - underwater_start).total_seconds())
    return float(longest)


def standardized_metrics(
    *,
    initial_equity: float,
    trades: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    equity: list[dict[str, Any]],
    signals: int | None = None,
    accepted_signals: int | None = None,
) -> dict[str, float | int | None]:
    """Compute the one shared baseline metric vocabulary.

    Slippage is reported separately but is already embedded in fill prices and
    therefore is not subtracted from net PnL a second time.
    """

    pnls = [float(row["net_pnl"]) for row in trades]
    gross_pnl = sum(float(row["gross_pnl"]) for row in trades)
    fees = sum(float(row.get("fee", 0.0)) for row in fills)
    slippage = sum(
        float(row.get("slippage", 0.0))
        if row.get("slippage") is not None
        else abs(float(row.get("notional", 0.0)))
        * abs(float(row.get("slippage_bps", 0.0)))
        / 10000.0
        for row in fills
    )
    net_pnl = sum(pnls)
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_wins = sum(wins)
    gross_losses = -sum(losses)
    if gross_losses > 0:
        profit_factor: float | None = gross_wins / gross_losses
    elif gross_wins > 0:
        profit_factor = None
    else:
        profit_factor = 0.0

    ordered_equity = sorted(equity, key=lambda row: _utc(row["event_time"]))
    equity_values = [float(row["equity"]) for row in ordered_equity]
    returns = [
        current / previous - 1.0
        for previous, current in zip(equity_values, equity_values[1:])
        if previous != 0
    ]
    sharpe = None
    if len(returns) >= 2 and stdev(returns) > 0:
        sharpe = mean(returns) / stdev(returns) * math.sqrt(len(returns))

    holding_seconds = [
        max(0.0, (_utc(row["exit_time"]) - _utc(row["entry_time"])).total_seconds())
        for row in trades
    ]
    maximum_drawdown = abs(
        min((float(row.get("drawdown", 0.0)) for row in ordered_equity), default=0.0)
    )
    turnover = (
        sum(abs(float(row.get("notional", 0.0))) for row in fills) / initial_equity
        if initial_equity
        else 0.0
    )
    exposure = (
        mean(float(row.get("exposure_ratio", 0.0)) for row in ordered_equity)
        if ordered_equity
        else 0.0
    )
    accepted_ids = {str(row.get("decision_id")) for row in fills if row.get("decision_id")}
    result: dict[str, float | int | None] = {
        "signals": int(signals if signals is not None else len(trades)),
        "accepted_signals": int(
            accepted_signals if accepted_signals is not None else len(accepted_ids)
        ),
        "trades": len(trades),
        "long_trades": sum(str(row.get("side", "")).lower() == "long" for row in trades),
        "short_trades": sum(str(row.get("side", "")).lower() == "short" for row in trades),
        "gross_pnl": float(gross_pnl),
        "fees": float(fees),
        "slippage": float(slippage),
        "net_pnl": float(net_pnl),
        "return": float(net_pnl / initial_equity) if initial_equity else 0.0,
        "profit_factor": _finite(profit_factor),
        "maximum_drawdown": float(maximum_drawdown),
        "sharpe": _finite(sharpe),
        "turnover": float(turnover),
        "exposure": float(exposure),
        "win_rate": float(len(wins) / len(pnls)) if pnls else 0.0,
        "average_win": float(mean(wins)) if wins else 0.0,
        "average_loss": float(mean(losses)) if losses else 0.0,
        "expectancy": float(mean(pnls)) if pnls else 0.0,
        "average_holding_time_seconds": float(mean(holding_seconds)) if holding_seconds else 0.0,
        "median_holding_time_seconds": float(median(holding_seconds)) if holding_seconds else 0.0,
        "best_trade": float(max(pnls)) if pnls else 0.0,
        "worst_trade": float(min(pnls)) if pnls else 0.0,
        "longest_losing_streak": _longest_losing_streak(pnls),
        "longest_underwater_period_seconds": _longest_underwater_seconds(ordered_equity),
        "ending_equity": float(equity_values[-1]) if equity_values else float(initial_equity),
    }
    if set(result) != STANDARD_METRIC_NAMES:
        raise AssertionError("standard metric implementation drifted from its declared vocabulary")
    return result


def reconcile_metrics(
    metrics: dict[str, float | int | None],
    *,
    initial_equity: float,
    trades: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    equity: list[dict[str, Any]],
    tolerance: float = 1e-9,
) -> None:
    expected = standardized_metrics(
        initial_equity=initial_equity, trades=trades, fills=fills, equity=equity
    )
    if set(metrics) != STANDARD_METRIC_NAMES:
        raise ValueError("baseline metric keys do not match the shared standard")
    for name, value in expected.items():
        actual = metrics[name]
        if value is None or actual is None:
            if value is not actual:
                raise ValueError(f"metric does not reconcile: {name}")
        elif isinstance(value, int):
            if int(actual) != value:
                raise ValueError(f"metric does not reconcile: {name}")
        elif not math.isclose(float(actual), float(value), rel_tol=tolerance, abs_tol=tolerance):
            raise ValueError(f"metric does not reconcile: {name}")
