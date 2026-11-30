from __future__ import annotations

from dataclasses import dataclass
from collections import defaultdict
from typing import Any

from backtest.engine.contracts import PortfolioView


@dataclass
class Position:
    strategy_id: str
    symbol: str
    side: int
    quantity: float
    initial_quantity: float
    average_entry_price: float
    entry_time: str
    entry_decision_id: str
    entry_fee_remaining: float

    def view(self) -> PortfolioView:
        return PortfolioView(
            side=self.side,
            quantity=self.quantity,
            average_entry_price=self.average_entry_price,
            entry_time=self.entry_time,
            fraction_remaining=self.quantity / self.initial_quantity if self.initial_quantity else 0.0,
        )


class Ledger:
    def __init__(self, initial_equity: float) -> None:
        self.initial_equity = float(initial_equity)
        self.cash_pnl = 0.0
        self.cash_pnl_by_strategy: dict[str, float] = defaultdict(float)
        self.positions: dict[tuple[str, str], Position] = {}
        self.latest_prices: dict[tuple[str, str], float] = {}
        self.fills: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []
        self.equity: list[dict[str, Any]] = []
        self.turnover_notional = 0.0

    def view(self, strategy_id: str, symbol: str) -> PortfolioView:
        position = self.positions.get((strategy_id, symbol))
        return position.view() if position else PortfolioView()

    def mark(self, strategy_ids: list[str], symbol: str, price: float) -> None:
        for strategy_id in strategy_ids:
            self.latest_prices[(strategy_id, symbol)] = float(price)

    def account_equity(self, strategy_id: str | None = None) -> float:
        unrealized = 0.0
        for position in self.positions.values():
            if strategy_id is not None and position.strategy_id != strategy_id:
                continue
            price = self.latest_prices.get(
                (position.strategy_id, position.symbol), position.average_entry_price
            )
            unrealized += position.side * (price - position.average_entry_price) * position.quantity
        cash_pnl = self.cash_pnl if strategy_id is None else self.cash_pnl_by_strategy[strategy_id]
        return self.initial_equity + cash_pnl + unrealized

    def gross_exposure(self, strategy_id: str | None = None) -> float:
        return sum(
            abs(
                position.quantity
                * self.latest_prices.get(
                    (position.strategy_id, position.symbol), position.average_entry_price
                )
            )
            for position in self.positions.values()
            if strategy_id is None or position.strategy_id == strategy_id
        )

    def record_equity(self, event_time: str, strategy_ids: list[str]) -> None:
        for strategy_id in ["combined", *strategy_ids]:
            scope = None if strategy_id == "combined" else strategy_id
            equity = self.account_equity(scope)
            prior = [
                float(row["equity"]) for row in self.equity if row["strategy_id"] == strategy_id
            ]
            peak = max([self.initial_equity, equity, *prior])
            drawdown = equity / peak - 1.0 if peak else 0.0
            gross_exposure = self.gross_exposure(scope)
            exposure = gross_exposure / equity if equity > 0 else 0.0
            self.equity.append(
                {
                    "event_time": event_time,
                    "strategy_id": strategy_id,
                    "equity": equity,
                    "drawdown": drawdown,
                    "gross_exposure": gross_exposure,
                    "exposure_ratio": exposure,
                }
            )
