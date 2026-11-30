from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from backtest.discovery.data import (
    LandingBatch,
    ObservationEnvelope,
    QualityStatus,
    SourceProvenance,
    TradePayload,
    analyze_observations,
)
from backtest.discovery.research.forward_shadow import (
    HISTORICAL_FEATURE_IMPLEMENTATION,
    LIVE_FEATURE_IMPLEMENTATION,
    build_trade_intensity_features,
    historical_systematic_sampled_intensity,
    live_full_feed_intensity,
    measure_forward_shadow,
    spearman_rank_correlation,
)
from backtest.discovery.validation import IdentityConflictError


START = datetime(2026, 8, 15, tzinfo=timezone.utc)


def _trade(
    at: datetime,
    *,
    key: str,
    price: float,
    source_sequence: int | None = None,
    received_time: datetime | None = None,
    available_time: datetime | None = None,
    venue: str = "OKX",
    instrument_id: str = "BTC-USDT-SWAP",
    side: str = "BUY",
    size: float = 1.0,
) -> ObservationEnvelope:
    received = received_time or at
    available = available_time or received
    return ObservationEnvelope(
        schema_version=1,
        observation_kind="TRADE",
        venue=venue,
        market_type="PERPETUAL",
        symbol="BTC/USDT",
        instrument_id=instrument_id,
        source_channel="trades",
        source_event_key=key,
        source_sequence=source_sequence,
        exchange_event_time=at,
        received_time=received,
        available_time=available,
        timing_provenance="OBSERVED_LIVE",
        latency_sensitive_eligible=True,
        availability_rule="WORKSTATION_POST_NORMALIZATION_CONTINUOUS_FEED_V1",
        payload=TradePayload(price=price, size=size, aggressor_side=side, trade_id=key),
    )


def _series(minutes: int = 90) -> tuple[ObservationEnvelope, ...]:
    rows: list[ObservationEnvelope] = []
    sequence = 0
    for minute in range(minutes):
        count = 1 + (minute * 3) % 7
        price = 100.0 * np.exp((minute * minute) / 50_000)
        for ordinal in range(count):
            sequence += 1
            at = START + timedelta(minutes=minute, milliseconds=ordinal + 1)
            rows.append(
                _trade(
                    at,
                    key=f"trade-{sequence}",
                    price=float(price),
                    source_sequence=sequence,
                )
            )
    return tuple(rows)


def test_completed_five_minute_feature_uses_causal_aggregate_timestamp() -> None:
    rows = tuple(
        _trade(
            START + timedelta(minutes=minute, seconds=59, milliseconds=900),
            key=f"minute-{minute}",
            price=100 + minute,
            source_sequence=minute,
        )
        for minute in range(5)
    )
    feature = build_trade_intensity_features(
        rows, cutoff_time=(START + timedelta(minutes=5)).isoformat()
    )[0]
    assert feature.bucket_start == "2026-08-15T00:00:00Z"
    assert feature.bucket_end == "2026-08-15T00:05:00Z"
    assert feature.feature_evaluation_time == feature.bucket_end
    assert feature.feature_available_time == "2026-08-15T00:04:59.900000Z"
    assert feature.feature_available_time != feature.bucket_start
    assert feature.feature_available_time <= feature.feature_evaluation_time


def test_live_and_historical_trade_intensity_scaling_are_versioned_and_distinct() -> None:
    assert live_full_feed_intensity(320) == pytest.approx(320 / 300)
    assert historical_systematic_sampled_intensity(10) == pytest.approx(320 / 300)
    assert live_full_feed_intensity(10) == pytest.approx(10 / 300)
    assert "FULL_FEED" in LIVE_FEATURE_IMPLEMENTATION
    assert "1_IN_32" in HISTORICAL_FEATURE_IMPLEMENTATION


def test_forward_shadow_uses_spearman_and_horizon_separated_overlap_aware_evidence() -> None:
    assert spearman_rank_correlation([1, 2, 3, 4], [1, 4, 9, 100]) == pytest.approx(1.0)
    assert np.corrcoef([1, 2, 3, 4], [1, 4, 9, 100])[0, 1] < 0.9
    evidence = measure_forward_shadow(
        _series(),
        snapshot_ids=("dataset-snapshot:" + "1" * 64,),
        cutoff_time=(START + timedelta(minutes=90)).isoformat(),
        prior_processed_watermark=None,
        minimum_samples=10,
        bootstrap_iterations=100,
    )
    horizons = {value["horizon_seconds"]: value for value in evidence["horizon_evidence"]}
    assert set(horizons) == {300, 900}
    assert evidence["pooled_cross_horizon_effect"] is None
    assert all(value["effect_metric"] == "SPEARMAN_RANK_CORRELATION" for value in horizons.values())
    assert all(value["uncertainty"]["method"] == "BLOCK_BOOTSTRAP_RANK_PRODUCT" for value in horizons.values())
    assert all(value["overlap"]["overlap_ratio"] > 0 for value in horizons.values())
    assert evidence["candidate_state_transition"] == "PROHIBITED_MONITOR_ONLY"
    assert evidence["monitor_state"] == "MEASURED_NO_STABILITY_CLASSIFICATION"
    assert evidence["incremental_processing_state"] == "PRIOR_PROCESSED_WATERMARK_EXCLUSIVE"
    assert evidence["stale_control_state"] == "NOT_RUN_F1_PLUMBING_ONLY"
    assert evidence["causal_alignment_state"] == "PASSED"
    assert evidence["falsification_monitor_state"] == "NOT_RUN_F1_PLUMBING_ONLY"
    assert evidence["calendar_survival_state"] == "INSUFFICIENT_DATA"


def test_processed_watermark_is_incremental_and_late_data_cannot_reopen_history() -> None:
    first = measure_forward_shadow(
        _series(), snapshot_ids=("snapshot",),
        cutoff_time=(START + timedelta(minutes=90)).isoformat(),
        prior_processed_watermark=None, minimum_samples=10, bootstrap_iterations=20,
    )
    repeated = measure_forward_shadow(
        _series(), snapshot_ids=("snapshot",),
        cutoff_time=(START + timedelta(minutes=90)).isoformat(),
        prior_processed_watermark=first["processed_watermark"],
        minimum_samples=10, bootstrap_iterations=20,
    )
    assert repeated["new_evidence_range"] == {"start": None, "end": None}
    assert all(value["sample_count"] == 0 for value in repeated["horizon_evidence"])
    late = _trade(
        START + timedelta(minutes=10, seconds=30),
        key="late-reception-fact", price=500.0, source_sequence=99_999,
    )
    with_late = measure_forward_shadow(
        (*_series(), late), snapshot_ids=("snapshot-later",),
        cutoff_time=(START + timedelta(minutes=95)).isoformat(),
        prior_processed_watermark=first["processed_watermark"],
        minimum_samples=1, bootstrap_iterations=20,
    )
    assert with_late["new_evidence_range"]["start"] > first["processed_watermark"]


def test_reconnect_retransmission_preserves_earliest_receipt_and_real_conflict_fails_closed() -> None:
    market_time = datetime.fromisoformat("2026-08-15T03:01:53.739+00:00")
    first = _trade(
        market_time,
        key="268466653872807",
        price=63123,
        venue="HYPERLIQUID",
        instrument_id="BTC",
        size=0.00666,
        received_time=datetime.fromisoformat("2026-08-15T03:01:51.966+00:00"),
        available_time=datetime.fromisoformat("2026-08-15T03:01:51.966+00:00"),
    )
    replay = replace(
        first,
        received_time="2026-08-15T03:02:13.098Z",
        available_time="2026-08-15T03:02:13.099Z",
        observation_id="",
    )
    analysis = analyze_observations((first, replay))
    assert analysis.observations == (first,)
    assert analysis.summary.retransmission_events == 1
    assert analysis.summary.status is QualityStatus.HEALTHY
    assert analysis.retransmission_audit[0].classification == "RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE"
    reverse_order = analyze_observations((replay, first))
    assert reverse_order.observations == (first,)
    assert reverse_order.retransmission_audit[0].authoritative_receipt == first.receipt_provenance
    batch = LandingBatch(
        (first, replay),
        SourceProvenance("OBSERVED_LIVE", "fixture", "1", "reconnect-session"),
        "2026-08-15T03:02:14Z",
    )
    assert len(batch.observations) == 1 and len(batch.retransmission_audit) == 1

    collision = replace(
        replay,
        payload=TradePayload(
            price=63124, size=0.00666, aggressor_side="BUY", trade_id="268466653872807"
        ),
        observation_id="",
    )
    with pytest.raises(IdentityConflictError, match="immutable market semantic content"):
        analyze_observations((first, collision))


def test_exchange_clock_ahead_is_informational_only() -> None:
    observation = _trade(
        datetime.fromisoformat("2026-08-15T10:00:00.200+00:00"),
        key="clock-ahead", price=100,
        received_time=datetime.fromisoformat("2026-08-15T10:00:00.100+00:00"),
        available_time=datetime.fromisoformat("2026-08-15T10:00:00.101+00:00"),
    )
    quality = analyze_observations((observation,)).summary
    assert quality.exchange_clock_ahead_events == 1
    assert quality.time_order_violations == 0
    assert quality.quality_affecting_diagnostic_count == 0
    assert quality.informational_diagnostic_count == 1
    assert quality.status is QualityStatus.HEALTHY
