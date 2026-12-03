"""One conservative, bounded liquidity overlay per simulation; never a factual book."""
from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
from decimal import Decimal, localcontext, ROUND_DOWN
import re

from backtest.discovery.validation import require_text, thaw_json
from backtest.engine.artifacts import canonical_digest
from backtest.engine.contracts import Intent, stable_id

STRICT_L2_PROFILE = "CONSERVATIVE_L2_IOC_V1"
ZERO = Decimal(0)


def decimal_value(value, *, positive=True):
    if not isinstance(value, str) or not re.fullmatch(r"\d+(?:\.\d+)?", value):
        raise ValueError("strict quantities/prices must be plain decimal strings")
    if len(value.replace(".", "")) > 24:
        raise ValueError("strict decimal precision bound exceeded")
    result = Decimal(value)
    if positive and result <= 0:
        raise ValueError("strict quantity/price must be positive")
    return result


def text(value):
    return format(value, "f")


@dataclass(frozen=True)
class LinearInstrumentSpec:
    instrument: str
    quantity_unit: str
    lot_size: str
    tick_size: str
    base_multiplier: str
    metadata_id: str

    def __post_init__(self):
        require_text(self.instrument, field="strict instrument")
        require_text(self.metadata_id, field="immutable metadata identity")
        if self.quantity_unit not in {"BASE", "CONTRACTS"}:
            raise ValueError("only explicitly denominated linear instruments are supported")
        for name in ("lot_size", "tick_size", "base_multiplier"):
            decimal_value(getattr(self, name))
        if self.quantity_unit == "BASE" and Decimal(self.base_multiplier) != 1:
            raise ValueError("base-unit quantity must have multiplier one")


@dataclass(frozen=True)
class LiquidityPlan:
    revision: int
    instrument: str
    side: str
    levels: tuple[tuple[Decimal, Decimal], ...]
    frontier: str


class SharedLiquidityBudget:
    def __init__(self, *, max_levels, max_events):
        self.max_levels, self.max_events = max_levels, max_events
        self.books = {}
        self.seen = {}
        self.revision = 0

    def observe(self, event, book, *, healthy):
        """Called after EACH native fact, including invalidation and recovery."""
        identity = event.instrument.identity
        digest = canonical_digest({"fact": thaw_json(event.fact.record), "quality": event.quality.value})
        if event.factual_id in self.seen:
            if self.seen[event.factual_id] != digest:
                raise ValueError("conflicting liquidity source identity")
            return
        if len(self.seen) >= self.max_events:
            raise ValueError("liquidity event bound exceeded")
        prior = self.books.get(identity, dict(seeded=False, usable=False, levels={}, frontier=""))
        usable = healthy and book.trust == "LIVE"
        levels = dict(prior["levels"])
        if usable:
            visible = {(side, price): decimal_value(value[1], positive=False)
                       for side in ("bids", "asks") for price, value in book.sides[side].items()}
            for _, price in visible:
                decimal_value(text(price))
            initial = not prior["seeded"]
            recovery = not prior["usable"] or event.fact.record["event_type"] == "snapshot"
            for key in levels.keys() | visible.keys():
                q = visible.get(key, ZERO)
                old_q, old_r = levels.get(key, (ZERO, ZERO))
                if initial:
                    remaining = q
                elif recovery:
                    remaining = min(old_r, q)
                else:
                    remaining = max(ZERO, min(q, old_r + q - old_q))
                levels[key] = (q, remaining)
            # Zero-size tombstones count against the bound. Never evict to make room.
            count = sum(len(b["levels"]) for k, b in self.books.items() if k != identity) + len(levels)
            if count > self.max_levels:
                raise ValueError("liquidity level/tombstone bound exceeded")
        self.books[identity] = dict(seeded=prior["seeded"] or usable, usable=usable,
                                    levels=levels, frontier=event.factual_id)
        self.seen[event.factual_id] = digest
        self.revision += 1

    def plan(self, instrument, *, side, quantity, lot, tick, limit=None, max_notional=None,
             capital_mark=None, fee_rate=ZERO):
        book = self.books.get(instrument)
        if side not in {"asks", "bids"} or not book or not book["usable"]:
            raise ValueError("liquidity requires a trusted native book")
        if quantity <= 0 or lot <= 0 or tick <= 0 or quantity % lot:
            raise ValueError("invalid quantity or lot/tick alignment")
        remaining = quantity
        claims = []
        for (_, price), (_, capacity) in sorted(
                ((k, v) for k, v in book["levels"].items() if k[0] == side),
                key=lambda kv: kv[0][1], reverse=side == "bids"):
            if not capacity:
                continue
            if price % tick:
                raise ValueError("native price is not aligned with declared tick metadata")
            if limit is not None and ((side == "asks" and price > limit) or (side == "bids" and price < limit)):
                break
            take = min(remaining, capacity)
            capital_price = price
            if capital_mark is not None and side == "bids":
                capital_price = 2 * capital_mark - price
            capital_price += price * fee_rate
            if max_notional is not None:
                take = min(take, max(ZERO, max_notional) / capital_price)
            take = (take / lot).to_integral_value(rounding=ROUND_DOWN) * lot
            if take:
                claims.append((price, take))
                remaining -= take
                if max_notional is not None:
                    max_notional -= capital_price * take
            if remaining == 0:
                break
        return LiquidityPlan(self.revision, instrument, side, tuple(claims), book["frontier"])

    def validate(self, plan):
        if plan.revision != self.revision:
            raise ValueError("stale liquidity reservation; replan against the shared budget")
        if len({price for price, _ in plan.levels}) != len(plan.levels):
            raise ValueError("duplicate level in liquidity plan")
        for price, quantity in plan.levels:
            if quantity <= 0 or quantity > self.books[plan.instrument]["levels"][(plan.side, price)][1]:
                raise ValueError("liquidity overconsumption")

    def commit(self, plan):
        self.validate(plan)
        for price, quantity in plan.levels:
            q, r = self.books[plan.instrument]["levels"][(plan.side, price)]
            self.books[plan.instrument]["levels"][(plan.side, price)] = (q, r - quantity)
        self.revision += 1

    def to_record(self):
        return {"profile": STRICT_L2_PROFILE, "revision": self.revision,
                "seen": dict(sorted(self.seen.items())),
                "books": {identity: {k: v for k, v in book.items() if k != "levels"} |
                          {"levels": [[side, text(price), text(q), text(r)]
                                      for (side, price), (q, r) in sorted(book["levels"].items())]}
                          for identity, book in sorted(self.books.items())}}


class StrictL2Executor:
    """Single-threaded IOC transactions in the existing causal replay scheduler."""
    def __init__(self, specs, budget, *, fee_bps, max_fills):
        self.specs = {s.instrument: s for s in specs}
        self.budget = budget
        self.fee_rate = Decimal(str(fee_bps)) / 10000
        self.max_fills = max_fills
        self.completed = {}

    def arrive(self, action, view, ledger):
        if action.action_id in self.completed:
            return deepcopy(self.completed[action.action_id])
        if len(self.completed) >= self.max_fills:
            raise ValueError("strict order receipt bound exceeded")
        with localcontext() as context:
            context.prec = 128
            return self._arrive(action, view, ledger)

    def _arrive(self, action, view, ledger):
        d = action.decision
        spec = self.specs.get(d.instrument.identity)
        if spec is None or d.instrument.market_type != "PERPETUAL":
            raise ValueError("missing supported linear perpetual instrument metadata")
        requested = decimal_value(d.quantity)
        lot, tick, multiplier = (decimal_value(v) for v in (spec.lot_size, spec.tick_size, spec.base_multiplier))
        limit = decimal_value(d.limit_price) if d.limit_price is not None else None
        if requested % lot or (limit is not None and limit % tick):
            raise ValueError("order quantity/limit must align with declared lot/tick")
        if d.intent not in {Intent.ENTER_LONG, Intent.ENTER_SHORT, Intent.EXIT, Intent.REDUCE}:
            raise ValueError("strict IOC reversals require explicit close then new order")
        row = {**action.to_record(), "execution_profile": STRICT_L2_PROFILE,
               "requested_quantity": text(requested), "filled_quantity": "0",
               "canceled_quantity": text(requested), "remaining_quantity": "0",
               "status": "CANCELED_IOC", "reason": "NO_FRESH_TRUSTED_DEPTH",
               "liquidity_claims": [], "metadata_id": spec.metadata_id,
               "quantity_unit": spec.quantity_unit, "economics_complete": False}
        current = view.instruments.get(d.instrument)
        position = ledger.positions.get((d.strategy_id, d.instrument.identity))
        if current and current.book.trust == "LIVE" and current.book.quality.value == "HEALTHY" and not current.book.stale:
            opening = d.intent in {Intent.ENTER_LONG, Intent.ENTER_SHORT}
            side = 1 if d.intent == Intent.ENTER_LONG else -1
            quantity, notional = requested, None
            if opening:
                if position and position.side != side:
                    raise ValueError("opposite inventory requires explicit close before new entry")
                equity, exposure = ledger.account_equity(), ledger.gross_exposure()
                if equity is None or exposure is None:
                    quantity = ZERO
                    row["reason"] = "UNAVAILABLE_CAPITAL_VALUATION"
                else:
                    notional = max(ZERO, equity - exposure) / multiplier
            elif position:
                side = -position.side
                quantity = min(quantity, position.quantity / multiplier)
                quantity = (quantity / lot).to_integral_value(rounding=ROUND_DOWN) * lot
            else:
                quantity = ZERO
                row["reason"] = "NO_POSITION"
            if quantity:
                plan = self.budget.plan(d.instrument.identity, side="asks" if side > 0 else "bids",
                    quantity=quantity, lot=lot, tick=tick, limit=limit, max_notional=notional,
                    capital_mark=(Decimal(current.book.best_bid) + Decimal(current.book.best_ask)) / 2,
                    fee_rate=self.fee_rate)
                if len(ledger.fills) + len(plan.levels) > self.max_fills:
                    raise ValueError("strict fill bound exceeded")
                records = []
                for index, (price, native_quantity) in enumerate(plan.levels):
                    base_quantity = native_quantity * multiplier
                    notional_value = base_quantity * price
                    claim = dict(price=text(price), quantity=text(native_quantity),
                                 side=plan.side, instrument=plan.instrument, frontier=plan.frontier)
                    records.append(dict(fill_id=stable_id("strict-fill", {"action": action.action_id, "level": index}),
                        decision_id=d.decision_id, event_time=action.arrival_time,
                        strategy_id=d.strategy_id, strategy_version=d.strategy_version,
                        symbol=d.instrument.identity, order_side="buy" if side > 0 else "sell",
                        position_effect="open" if opening else "reduce",
                        quantity=base_quantity, price=price, reference_price=price,
                        notional=notional_value, fee=notional_value * self.fee_rate,
                        slippage=ZERO, slippage_bps=ZERO, native_quantity=text(native_quantity),
                        quantity_unit=spec.quantity_unit, metadata_id=spec.metadata_id,
                        execution_profile=STRICT_L2_PROFILE, liquidity_claim=claim, reason=d.reason))
                self.budget.validate(plan)
                if records:
                    # Ledger prepares the complete batch before publishing any mutation.
                    # Replay checkpoints occur only after the whole cohort commits.
                    if not ledger.apply_priced_batch(records):
                        raise ValueError("unexpected duplicate fill without matching order receipt")
                    self.budget.commit(plan)
                amount = sum((q for p, q in plan.levels), ZERO)
                row.update(filled_quantity=text(amount), canceled_quantity=text(requested - amount),
                           status="FILLED" if amount == requested else "CANCELED_IOC",
                           reason="FILLED" if amount == requested else "IOC_REMAINDER",
                           liquidity_claims=[r["liquidity_claim"] for r in records])
        self.completed[action.action_id] = deepcopy(row)
        return row
