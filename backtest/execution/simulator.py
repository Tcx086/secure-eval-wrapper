from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from backtest.engine.contracts import Intent
from backtest.discovery.validation import utc_datetime


@dataclass(frozen=True)
class ArrivedOrder:
    """An already priced execution request; no candle provenance is implied."""
    strategy_id: str
    strategy_version: str
    symbol: str
    event_time: str
    intent: Intent
    reference_price: float
    decision_id: str
    reason: str
    quantity_fraction: float = 1.0
    notional_scale: float = 1.0

    def __post_init__(self):
        utc_datetime(self.event_time, field="execution arrival")
        object.__setattr__(self, "intent", Intent(self.intent))
        if not isfinite(self.reference_price) or self.reference_price <= 0:
            raise ValueError("arrival reference price must be finite and positive")
        if not isfinite(self.quantity_fraction) or not 0 < self.quantity_fraction <= 1:
            raise ValueError("invalid arrival quantity fraction")
        if not isfinite(self.notional_scale) or self.notional_scale <= 0:
            raise ValueError("invalid arrival notional scale")


@dataclass(frozen=True)
class ExecutionAssumptions:
    fee_bps: float
    slippage_bps: float

    def __post_init__(self):
        if not isfinite(self.fee_bps) or self.fee_bps < 0:
            raise ValueError("fee_bps must be finite and nonnegative")
        if not isfinite(self.slippage_bps) or not 0 <= self.slippage_bps < 10000:
            raise ValueError("slippage_bps must be finite and in [0, 10000)")


@dataclass(frozen=True)
class SimulatedFill:
    order_side: int
    quantity: float
    price: float
    notional: float
    fee: float


class ExecutionSimulator:
    def __init__(self, assumptions: ExecutionAssumptions) -> None:
        self.assumptions = assumptions

    def fill(self, *, order_side: int, quantity: float, reference_price: float) -> SimulatedFill:
        if order_side not in (-1, 1):
            raise ValueError("order_side must be -1 or +1")
        if not isfinite(quantity) or not isfinite(reference_price) or quantity <= 0 or reference_price <= 0:
            raise ValueError("quantity and reference_price must be finite and positive")
        slippage = self.assumptions.slippage_bps / 10000.0
        price = float(reference_price) * (1.0 + order_side * slippage)
        notional = float(quantity) * price
        fee = notional * self.assumptions.fee_bps / 10000.0
        if not all(isfinite(v) for v in (price, notional, fee)) or price <= 0 or notional <= 0:
            raise ValueError("execution arithmetic overflow or underflow")
        return SimulatedFill(order_side, float(quantity), price, notional, fee)
