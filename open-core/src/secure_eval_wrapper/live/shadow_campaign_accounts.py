"""Deterministic synthetic account timeline for the historical shadow campaign."""

from __future__ import annotations

from decimal import Decimal
from typing import Mapping

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .shadow_campaign_corpus import (
    FULL_90D_CAMPAIGN_SPEC,
    _validate_campaign_spec_authority,
)
from .shadow_campaign_models import (
    ShadowCampaignSegment,
    ShadowCampaignSpec,
    SyntheticAccountTimelineSnapshot,
    _is_sealed_canonical_mapping,
    _validate_synthetic_account_snapshot_authority,
    synthetic_timeline_snapshot_id,
)


SHADOW_CAMPAIGN_ACCOUNT_TIMELINE_VERSION = (
    "phase8b-historical-shadow-synthetic-account-timeline-v1"
)

SYNTHETIC_ACCOUNT_TIMELINE_STATES = (
    "clean_flat",
    "near_maximum_order_notional",
    "low_quote_balance",
    "low_base_balance",
    "existing_spot_inventory",
    "pending_buy_pressure",
    "pending_sell_pressure",
    "reserved_notional_pressure",
    "daily_loss_guard_near_threshold",
    "daily_loss_guard_breached",
    "kill_switch_active",
    "recovery_to_clean_synthetic_state",
)

_RISK_LIMITS = {
    "profile": "guarded_live_shared",
    "maximum_order_notional": Decimal("1000"),
    "maximum_gross_exposure": Decimal("5000"),
    "maximum_daily_realized_loss": Decimal("500"),
}


def _balance(
    asset: str,
    total: str,
    available: str,
    reserved: str,
) -> Mapping[str, object]:
    return {
        "asset": asset,
        "total": Decimal(total),
        "available": Decimal(available),
        "reserved": Decimal(reserved),
    }


def _account_payload(
    *,
    quote_total: str = "10000",
    quote_available: str = "10000",
    quote_reserved: str = "0",
    base_total: str = "1",
    base_available: str = "1",
    base_reserved: str = "0",
    positions: tuple[Mapping[str, object], ...] = (),
    pending_orders: tuple[Mapping[str, object], ...] = (),
    reserved_notional: str = "0",
    daily_realized_pnl: str = "0",
    current_equity: str = "10000",
    high_watermark_equity: str = "10000",
    kill_switch_active: bool = False,
    requested_order_notional: str = "500",
    requested_side: str = "buy",
) -> Mapping[str, object]:
    """Build one public-safe account input without expected-result metadata."""

    return {
        "synthetic_account": True,
        "account_classification": "synthetic_spot",
        "balances": (
            _balance("USDT", quote_total, quote_available, quote_reserved),
            _balance("BTC", base_total, base_available, base_reserved),
        ),
        "positions": positions,
        "pending_orders": pending_orders,
        "reserved_notional": Decimal(reserved_notional),
        "permissions": ("shadow_decide", "synthetic_trade_profile"),
        "daily_realized_pnl": Decimal(daily_realized_pnl),
        "current_equity": Decimal(current_equity),
        "high_watermark_equity": Decimal(high_watermark_equity),
        "kill_switch_active": kill_switch_active,
        "risk_limits": _RISK_LIMITS,
        "campaign_decision_context": {
            "requested_order_notional": Decimal(requested_order_notional),
            "requested_side": requested_side,
        },
    }


def _position(quantity: str, notional: str) -> Mapping[str, object]:
    return {
        "instrument": "BTC-USDT",
        "instrument_type": "spot",
        "quantity": Decimal(quantity),
        "notional": Decimal(notional),
        "settlement_asset": "USDT",
    }


def _pending_order(
    side: str,
    quantity: str,
    reserved_notional: str,
) -> Mapping[str, object]:
    return {
        "instrument": "BTC-USDT",
        "side": side,
        "quantity": Decimal(quantity),
        "reserved_notional": Decimal(reserved_notional),
    }


def _state_payloads() -> tuple[tuple[str, Mapping[str, object], tuple[str, ...]], ...]:
    return (
        ("clean_flat", _account_payload(), ()),
        (
            "near_maximum_order_notional",
            _account_payload(requested_order_notional="999.9"),
            (),
        ),
        (
            "low_quote_balance",
            _account_payload(
                quote_total="25",
                quote_available="25",
                requested_order_notional="500",
                requested_side="buy",
            ),
            ("insufficient_quote_balance",),
        ),
        (
            "low_base_balance",
            _account_payload(
                base_total="0",
                base_available="0",
                requested_order_notional="500",
                requested_side="sell",
            ),
            ("insufficient_base_balance",),
        ),
        (
            "existing_spot_inventory",
            _account_payload(
                base_total="1.25",
                base_available="1.25",
                positions=(_position("0.25", "12500"),),
                requested_side="sell",
            ),
            (),
        ),
        (
            "pending_buy_pressure",
            _account_payload(
                quote_available="9200",
                quote_reserved="800",
                pending_orders=(_pending_order("buy", "0.016", "800"),),
                reserved_notional="800",
            ),
            (),
        ),
        (
            "pending_sell_pressure",
            _account_payload(
                base_available="0.85",
                base_reserved="0.15",
                pending_orders=(_pending_order("sell", "0.15", "7500"),),
                requested_side="sell",
            ),
            (),
        ),
        (
            "reserved_notional_pressure",
            _account_payload(
                quote_available="500",
                quote_reserved="9500",
                reserved_notional="9500",
            ),
            ("excessive_reserved_notional",),
        ),
        (
            "daily_loss_guard_near_threshold",
            _account_payload(
                daily_realized_pnl="-490",
                current_equity="9510",
                high_watermark_equity="10000",
            ),
            (),
        ),
        (
            "daily_loss_guard_breached",
            _account_payload(
                daily_realized_pnl="-510",
                current_equity="9490",
                high_watermark_equity="10000",
            ),
            ("maximum_daily_realized_loss",),
        ),
        (
            "kill_switch_active",
            _account_payload(kill_switch_active=True),
            ("kill_switch_not_armed",),
        ),
        (
            "recovery_to_clean_synthetic_state",
            _account_payload(),
            (),
        ),
    )


def _exact_spec_segments(
    spec: ShadowCampaignSpec,
) -> tuple[ShadowCampaignSegment, ...]:
    """Reject injected spec authority before reading campaign properties."""

    return _validate_campaign_spec_authority(spec)


def _exact_synthetic_account_timeline(
    timeline: tuple[SyntheticAccountTimelineSnapshot, ...],
) -> tuple[SyntheticAccountTimelineSnapshot, ...]:
    """Validate the outer tuple and every item before reading snapshot fields."""

    if type(timeline) is not tuple:
        raise TypeError("timeline must be an exact tuple")
    if not timeline:
        raise ValueError("timeline must contain synthetic timeline snapshots")
    if any(type(item) is not SyntheticAccountTimelineSnapshot for item in timeline):
        raise TypeError(
            "timeline must contain exact SyntheticAccountTimelineSnapshot values"
        )
    for item in timeline:
        _validate_synthetic_account_snapshot_authority(item)
    return timeline


def full_90d_synthetic_account_timeline(
    spec: ShadowCampaignSpec = FULL_90D_CAMPAIGN_SPEC,
) -> tuple[SyntheticAccountTimelineSnapshot, ...]:
    """Build 12 pre-determined synthetic snapshots, one per fixed segment."""

    segments = _exact_spec_segments(spec)
    definitions = _state_payloads()
    if len(segments) != len(definitions):
        raise ValueError("the full synthetic timeline requires exactly 12 segments")
    snapshots: list[SyntheticAccountTimelineSnapshot] = []
    for segment, (state_name, runtime_payload, blockers) in zip(
        segments, definitions
    ):
        snapshot_id = synthetic_timeline_snapshot_id(
            state_name=state_name,
            effective_start_event_index=segment.start_event_index,
            effective_end_event_index=segment.end_event_index_exclusive,
            runtime_payload=runtime_payload,
        )
        snapshots.append(
            SyntheticAccountTimelineSnapshot(
                snapshot_id=snapshot_id,
                state_name=state_name,
                effective_start_event_index=segment.start_event_index,
                effective_end_event_index=segment.end_event_index_exclusive,
                runtime_payload=runtime_payload,
                expected_account_blockers=blockers,
            )
        )
    return tuple(snapshots)


FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE = full_90d_synthetic_account_timeline()


def synthetic_account_timeline_sha256(
    timeline: tuple[SyntheticAccountTimelineSnapshot, ...] | None = None,
) -> str:
    """Hash ordered runtime snapshots and separately classified expectations."""

    if timeline is None:
        timeline = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
    values = _exact_synthetic_account_timeline(timeline)
    expected_start = 0
    for item in values:
        if item.effective_start_event_index != expected_start:
            raise ValueError("synthetic timeline ranges must be contiguous")
        expected_start = item.effective_end_event_index
    return sha256_payload(
        {
            "timeline_version": SHADOW_CAMPAIGN_ACCOUNT_TIMELINE_VERSION,
            "event_count": expected_start,
            "entries": tuple(item.timeline_entry_sha256 for item in values),
        }
    )


FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256 = synthetic_account_timeline_sha256(
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
)
SYNTHETIC_ACCOUNT_TIMELINE_HASH = (
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256
)


def synthetic_account_snapshot_for_event(
    event_index: int,
    timeline: tuple[SyntheticAccountTimelineSnapshot, ...] | None = None,
) -> SyntheticAccountTimelineSnapshot:
    """Return the one pre-determined risk input effective for an event index."""

    if type(event_index) is not int or event_index < 0:
        raise ValueError("event_index must be a non-negative integer")
    if timeline is None:
        timeline = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
    values = _exact_synthetic_account_timeline(timeline)
    for snapshot in values:
        if (
            snapshot.effective_start_event_index
            <= event_index
            < snapshot.effective_end_event_index
        ):
            return snapshot
    raise IndexError("event_index is outside the synthetic account timeline")


def scenario_account_payload(
    snapshot: SyntheticAccountTimelineSnapshot,
) -> dict[str, object]:
    """Return a detached list/dict projection for the existing fixture runtime parser."""

    if type(snapshot) is not SyntheticAccountTimelineSnapshot:
        raise TypeError(
            "snapshot must be the exact SyntheticAccountTimelineSnapshot type"
        )
    _validate_synthetic_account_snapshot_authority(snapshot)
    runtime_payload = object.__getattribute__(snapshot, "runtime_payload")

    def thaw(value: object) -> object:
        if _is_sealed_canonical_mapping(value):
            result: dict[str, object] = {}
            # A sealed mapping is an exact, module-owned mappingproxy; only
            # those values may be traversed at this projection boundary.
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("snapshot runtime payload keys must be exact strings")
                result[key] = thaw(item)
            return result
        if type(value) is tuple:
            return [thaw(item) for item in value]
        if value is None or type(value) in (str, bool, int, Decimal):
            return value
        raise TypeError(
            "snapshot runtime payload contains an unsupported injected value"
        )

    result = thaw(runtime_payload)
    if type(result) is not dict:
        raise AssertionError("synthetic runtime payload projection is not a mapping")
    return result


__all__ = [
    "FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE",
    "FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256",
    "SHADOW_CAMPAIGN_ACCOUNT_TIMELINE_VERSION",
    "SYNTHETIC_ACCOUNT_TIMELINE_HASH",
    "SYNTHETIC_ACCOUNT_TIMELINE_STATES",
    "full_90d_synthetic_account_timeline",
    "scenario_account_payload",
    "synthetic_account_snapshot_for_event",
    "synthetic_account_timeline_sha256",
]
