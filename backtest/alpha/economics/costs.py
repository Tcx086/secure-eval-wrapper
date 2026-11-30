"""Entry-cost research using the existing deterministic execution arithmetic."""
import math

from backtest.alpha.search.contracts import require
from backtest.execution.simulator import ExecutionAssumptions, ExecutionSimulator
from backtest.factors.engine import time
from .contracts import CostObservation, CapacityEvidence, COMPONENTS


def accepted(quality, policy):
    return quality == "HEALTHY" or quality == "DEGRADED" and policy == "CONSERVATIVE"


def trade_reference(view, maximum_age, policy, *, exact_time=None):
    trade = view.values.get("TRADE") if view else None
    if trade is None or trade.payload is None or trade.stale or trade.age_microseconds > maximum_age or not accepted(trade.quality.value, policy): return None
    if exact_time is not None and trade.last_available_time != exact_time: return None
    return dict(price=trade.payload.price, available_time=trade.last_available_time, event_ids=sorted(trade.event_ids), quality=trade.quality.value)


def capacity_evidence(spec, liquidity, at, notional, quality_policy, impact_known):
    candidates = [r for r in liquidity if r.available_time <= at]
    latest = [r for r in candidates if r.available_time == max(v.available_time for v in candidates)] if candidates else []
    require(len(latest) <= 1, "ambiguous liquidity publications")
    row = latest[0] if latest else None
    reason = "MISSING_LIQUIDITY" if row is None else row.missing_reason
    if row:
        require(row.spec == spec.liquidity, "capacity metric unit/scope substitution")
        if (time(at)-time(row.window_end)).total_seconds()*1e6 > spec.liquidity.max_age_us: reason = "STALE_LIQUIDITY"
        elif not accepted(row.quality, quality_policy): reason = "QUALITY_REJECTED"
    value = row.value * spec.participation_rate if reason == "AVAILABLE" else None
    return CapacityEvidence(payload=dict(available_time=at, capacity_spec_id=spec.capacity_spec_id,
        liquidity_observation_id=row.liquidity_metric_observation_id if row else None,
        units=spec.liquidity.units, currency=spec.liquidity.currency, window_us=spec.liquidity.window_us,
        test_notional=notional, capacity_proxy=value, participation_rate=spec.participation_rate,
        status="MEASURED_PROXY" if value is not None else "INSUFFICIENT_EVIDENCE", missing_reason=reason,
        impact_status="MODELLED_SYNTHETIC_PROXY" if impact_known else "UNKNOWN",
        quality=row.quality if row else "INVALID", interpretation="CAPACITY_PROXY_NO_EXECUTABLE_DEPTH_GUARANTEE"))


def entry_cost(spec, feasibility, view, *, at, side, notional, source_id, reference_max_age_us):
    components = dict.fromkeys(COMPONENTS)
    components["other"] = spec.other_registered_bps
    if spec.impact_model == "FIXED_LINEAR_IMPACT_PROXY": components["impact"] = spec.impact_bps_at_unit * notional / spec.impact_unit_notional
    book = view.book if view else None
    book_reason = "MISSING_BOOK"
    reference = quote = None
    quality = "INVALID"
    if book:
        book_reason = "AVAILABLE"
        if book.trust != "LIVE" or book.best_bid is None or book.best_ask is None: book_reason = "UNTRUSTED_BOOK"
        elif book.stale or book.age_microseconds is None or book.age_microseconds > feasibility.book_max_age_us: book_reason = "STALE_BOOK"
        elif not accepted(book.quality.value, feasibility.quality_policy): book_reason = "QUALITY_REJECTED"
    if spec.fidelity == "L1_RESEARCH" and book_reason == "AVAILABLE":
        bid, ask = float(book.best_bid), float(book.best_ask)
        require(0 < bid <= ask and math.isfinite(bid+ask), "invalid trusted quote")
        reference = (bid+ask)/2
        quote = ask if side == 1 else bid if side == -1 else None
        quality = book.quality.value
        if quote is not None: components["spread"] = side*(quote-reference)/reference*10000
    elif spec.fidelity == "L0":
        trade = trade_reference(view, reference_max_age_us, feasibility.quality_policy)
        if trade: reference = quote = trade["price"]; quality = trade["quality"]
        book_reason = "L0_SPREAD_NOT_MODELLED"
    if quote is not None and side in {-1, 1}:
        # Hypothetical unit conversion is internal arithmetic only. This object is
        # never an OMS fill or execution evidence and never enters the ledger.
        calculation = ExecutionSimulator(ExecutionAssumptions(spec.fee_bps, spec.slippage_bps)).fill(
            order_side=side, quantity=notional/reference, reference_price=quote)
        components["slippage"] = side*(calculation.price-quote)/reference*10000
        components["fee"] = calculation.fee/notional*10000
    require(all(v is None or math.isfinite(v) and v >= -1e-9 for v in components.values()), "undefined cost arithmetic")
    components = {k: max(0., v) if v is not None else None for k,v in components.items()}
    unknown = [k for k in spec.required_components if components[k] is None]
    return CostObservation(payload=dict(available_time=at, source_alpha_observation_id=source_id,
        execution_cost_spec_id=spec.execution_cost_spec_id, units="BPS", test_notional=notional,
        notional_units=spec.notional_units, currency=spec.notional_currency, direction=side,
        reference_price=reference, crossing_price=quote, reference_semantics="ARRIVAL_MID" if spec.fidelity == "L1_RESEARCH" else "ARRIVAL_TRADE",
        components=components, total_known_cost=math.fsum(v for v in components.values() if v is not None),
        unknown_cost_components=unknown, cost_status="INCOMPLETE" if unknown else "COMPLETE", completeness_mode=spec.completeness,
        cost_scope=spec.cost_scope, book_status=book_reason, book=book.to_record() if book else None, quality=quality, fidelity=spec.fidelity))
