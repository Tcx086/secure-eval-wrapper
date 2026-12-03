from __future__ import annotations

from dataclasses import dataclass, replace
from collections import defaultdict
from decimal import Decimal, localcontext
from copy import deepcopy
import json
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
    def __init__(self, initial_equity: float, *, exact=False) -> None:
        self.exact = exact
        self.number = (lambda v: Decimal(str(v))) if exact else float
        self.initial_equity = self.number(initial_equity)
        self.cash_pnl = self.number(0)
        self.cash_pnl_by_strategy: dict[str, float] = defaultdict(Decimal if exact else float)
        self.positions: dict[tuple[str, str], Position] = {}
        self.latest_prices: dict[tuple[str, str], float] = {}
        self.fills: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []
        self.equity: list[dict[str, Any]] = []
        self.turnover_notional = self.number(0)
        self.applied_fills = {}

    def view(self, strategy_id: str, symbol: str) -> PortfolioView:
        position = self.positions.get((strategy_id, symbol))
        return position.view() if position else PortfolioView()

    def mark(self, strategy_ids: list[str], symbol: str, price: float) -> None:
        for strategy_id in strategy_ids:
            self.latest_prices[(strategy_id, symbol)] = self.number(price)

    def account_equity(self, strategy_id: str | None = None) -> float:
        unrealized = self.number(0)
        for position in self.positions.values():
            if strategy_id is not None and position.strategy_id != strategy_id:
                continue
            if self.exact and (position.strategy_id, position.symbol) not in self.latest_prices:
                return None
            price = self.latest_prices.get(
                (position.strategy_id, position.symbol), position.average_entry_price
            )
            unrealized += position.side * (price - position.average_entry_price) * position.quantity
        cash_pnl = self.cash_pnl if strategy_id is None else self.cash_pnl_by_strategy[strategy_id]
        return self.initial_equity + cash_pnl + unrealized

    def gross_exposure(self, strategy_id: str | None = None) -> float:
        if self.exact and any((p.strategy_id, p.symbol) not in self.latest_prices
                             for p in self.positions.values()
                             if strategy_id is None or p.strategy_id == strategy_id):
            return None
        return sum((
            abs(
                position.quantity
                * self.latest_prices.get(
                    (position.strategy_id, position.symbol), position.average_entry_price
                )
            )
            for position in self.positions.values()
            if strategy_id is None or position.strategy_id == strategy_id
        ), self.number(0) if self.exact else 0)

    def record_equity(self, event_time: str, strategy_ids: list[str]) -> None:
        for strategy_id in ["combined", *strategy_ids]:
            scope = None if strategy_id == "combined" else strategy_id
            equity = self.account_equity(scope)
            prior = [
                self.number(row["equity"]) for row in self.equity
                if row["strategy_id"] == strategy_id and row["equity"] is not None
            ]
            gross_exposure = self.gross_exposure(scope)
            if equity is None:
                drawdown = exposure = None
            else:
                peak = max([self.initial_equity, equity, *prior])
                drawdown = equity / peak - 1 if peak else self.number(0)
                exposure = gross_exposure / equity if equity > 0 else self.number(0)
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

    def apply_priced_batch(self, records):
        """Atomic exact partial-fill accounting; never calls a price simulator."""
        if not self.exact or not records:
            raise ValueError("priced batches require an exact ledger and nonempty fills")
        with localcontext() as context:
            context.prec = 128
            return self._apply_priced_batch(records)

    def _apply_priced_batch(self, records):
        from backtest.engine.artifacts import canonical_digest
        from backtest.engine.contracts import stable_id
        from backtest.discovery.validation import utc_datetime

        records = deepcopy(records)
        ids = [r["fill_id"] for r in records]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate fill in transaction")
        digests = {r["fill_id"]: canonical_digest(r) for r in records}
        existing = [identity in self.applied_fills for identity in ids]
        if any(existing):
            if not all(existing) or any(self.applied_fills[k] != v for k, v in digests.items()):
                raise ValueError("conflicting or partially repeated fill transaction")
            return False
        owner, symbol = records[0]["strategy_id"], records[0]["symbol"]
        key = (owner, symbol)
        position = replace(self.positions[key]) if key in self.positions else None
        cash, turnover, trades = Decimal(0), Decimal(0), []
        for row in records:
            if (row["strategy_id"], row["symbol"]) != key or row["order_side"] not in {"buy", "sell"}:
                raise ValueError("priced batch must belong to one instrument account")
            utc_datetime(row["event_time"], field="fill time")
            for name in ("quantity", "price", "fee", "notional"):
                value = row[name]
                if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
                    raise ValueError("fill economics must be finite nonnegative Decimal values")
            quantity, price, fee = row["quantity"], row["price"], row["fee"]
            if quantity <= 0 or price <= 0 or row["notional"] != quantity * price:
                raise ValueError("invalid priced-fill quantity/notional")
            side = 1 if row["order_side"] == "buy" else -1
            if row["position_effect"] == "open":
                if position and position.side != side:
                    raise ValueError("entry cannot implicitly reverse an existing position")
                if position:
                    total = position.quantity + quantity
                    position.average_entry_price = (position.quantity * position.average_entry_price + quantity * price) / total
                    position.quantity = total
                    position.initial_quantity += quantity
                    position.entry_fee_remaining += fee
                else:
                    position = Position(owner, symbol, side, quantity, quantity, price,
                                        row["event_time"], row["decision_id"], fee)
                cash -= fee
            elif row["position_effect"] == "reduce":
                if not position or position.side == side or quantity > position.quantity:
                    raise ValueError("exit exceeds opposite inventory")
                allocated = position.entry_fee_remaining * quantity / position.quantity
                gross = position.side * (price - position.average_entry_price) * quantity
                cash += gross - fee
                row["position_effect"] = "close" if quantity == position.quantity else "reduce"
                trades.append(dict(trade_id=stable_id("strict-trade", {"fill": row["fill_id"]}),
                    strategy_id=owner, strategy_version=row["strategy_version"], symbol=symbol,
                    side="long" if position.side > 0 else "short",
                    entry_time=position.entry_time, exit_time=row["event_time"],
                    entry_price=position.average_entry_price, exit_price=price, quantity=quantity,
                    gross_pnl=gross, fees=allocated + fee, net_pnl=gross - allocated - fee,
                    exit_reason=row.get("reason", "IOC"), entry_decision_id=position.entry_decision_id,
                    exit_decision_id=row["decision_id"]))
                position.quantity -= quantity
                position.entry_fee_remaining -= allocated
                if position.quantity == 0:
                    position = None
            else:
                raise ValueError("unsupported priced-fill position effect")
            turnover += row["notional"]
        # All validation/arithmetic above used detached state. Publish once.
        if position is None:
            self.positions.pop(key, None)
        else:
            self.positions[key] = position
        self.cash_pnl += cash
        self.cash_pnl_by_strategy[owner] += cash
        self.turnover_notional += turnover
        self.fills.extend(records)
        self.trades.extend(trades)
        self.applied_fills.update(digests)
        return True


def exact_record(value):
    """Keep Decimal economic evidence as strings at JSON/Parquet boundaries."""
    def encode(item):
        if isinstance(item, Decimal):
            return str(item)
        raise TypeError(type(item).__name__)
    return json.loads(json.dumps(value, default=encode, allow_nan=False))
