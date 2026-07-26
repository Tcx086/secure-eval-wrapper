"""Deterministic streaming corpus for the Phase 8B historical shadow campaign.

The generator is deliberately arithmetic-only: it has no network, environment,
credential, clock, filesystem, random-module, or machine-identity input.  The full
25,920-event corpus is yielded one event at a time and is never materialized by the
production API.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Decimal,
    localcontext,
)
from types import MappingProxyType
from typing import Mapping

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .shadow_campaign_expected_hashes import (
    EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256,
)
from .shadow_campaign_models import (
    ShadowCampaignCorpusHashes,
    ShadowCampaignEvent,
    ShadowCampaignSegment,
    ShadowCampaignSpec,
    _validate_shadow_campaign_segment_authority,
    campaign_event_id,
)


SHADOW_CAMPAIGN_GENERATOR_VERSION = (
    "phase8b-historical-shadow-corpus-generator-v1"
)
SHADOW_CAMPAIGN_VERSION = "phase8b-historical-shadow-campaign-v1"
FULL_90D_CAMPAIGN_ID = "phase8b-shadow-full-90d-v1"
FULL_90D_EVENT_COUNT = 25_920
FULL_90D_SEGMENT_COUNT = 12
FULL_90D_EVENTS_PER_SEGMENT = 2_160
COMPACT_CAMPAIGN_MINIMUM_EVENT_COUNT = 1_440
FULL_90D_WINDOW_EVENT_COUNTS = MappingProxyType(
    {"1d": 288, "7d": 2_016, "30d": 8_640, "90d": 25_920}
)

_GENERATOR_IMPLEMENTATION_PAYLOAD = MappingProxyType(
    {
        "generator_version": SHADOW_CAMPAIGN_GENERATOR_VERSION,
        "algorithm": "splitmix64-indexed-decimal-regime-walk",
        "arithmetic": "integer-and-decimal-only-local-context-precision-50",
        "time_source": "fixed-utc-start-plus-five-minute-event-index",
        "event_identity": "logical-index-and-point-in-time-data-only",
        "streaming": "single-pass-constant-event-memory",
        "external_inputs": (),
        "network_access": False,
        "environment_access": False,
        "credential_access": False,
        "user_file_access": False,
    }
)
SHADOW_CAMPAIGN_GENERATOR_SHA256 = sha256_payload(
    _GENERATOR_IMPLEMENTATION_PAYLOAD
)
# Concise aliases for evidence and orchestration callers.
GENERATOR_IMPLEMENTATION_HASH = EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256
CORPUS_GENERATOR_VERSION = SHADOW_CAMPAIGN_GENERATOR_VERSION

_REGIME_DEFINITIONS: tuple[tuple[str, int, Mapping[str, object]], ...] = (
    (
        "quiet_range",
        8_101_001,
        {"drift_ppm": Decimal("0"), "noise_ppm": 16, "range_ppm": 24, "spread_ppm": 8},
    ),
    (
        "low_volatility_uptrend",
        8_102_003,
        {"drift_ppm": Decimal("8"), "noise_ppm": 24, "range_ppm": 36, "spread_ppm": 10},
    ),
    (
        "low_volatility_downtrend",
        8_103_007,
        {"drift_ppm": Decimal("-8"), "noise_ppm": 24, "range_ppm": 36, "spread_ppm": 10},
    ),
    (
        "high_volatility_uptrend",
        8_104_009,
        {"drift_ppm": Decimal("18"), "noise_ppm": 220, "range_ppm": 280, "spread_ppm": 35},
    ),
    (
        "high_volatility_downtrend",
        8_105_013,
        {"drift_ppm": Decimal("-18"), "noise_ppm": 220, "range_ppm": 280, "spread_ppm": 35},
    ),
    (
        "volatility_spike",
        8_106_017,
        {"drift_ppm": Decimal("0"), "noise_ppm": 640, "range_ppm": 900, "spread_ppm": 70},
    ),
    (
        "flash_drawdown_and_bounded_rebound",
        8_107_019,
        {"drift_ppm": Decimal("0"), "noise_ppm": 90, "range_ppm": 180, "spread_ppm": 45},
    ),
    (
        "deterministic_gap_sequence",
        8_108_023,
        {"drift_ppm": Decimal("2"), "noise_ppm": 85, "range_ppm": 130, "spread_ppm": 30},
    ),
    (
        "illiquid_wide_spread_conditions",
        8_109_029,
        {"drift_ppm": Decimal("0"), "noise_ppm": 150, "range_ppm": 240, "spread_ppm": 2_500},
    ),
    (
        "stale_missing_duplicate_out_of_order_sequence",
        8_110_031,
        {"drift_ppm": Decimal("0"), "noise_ppm": 70, "range_ppm": 110, "spread_ppm": 40},
    ),
    (
        "instrument_metadata_boundary_churn",
        8_111_037,
        {"drift_ppm": Decimal("1"), "noise_ppm": 55, "range_ppm": 90, "spread_ppm": 28},
    ),
    (
        "recovery_and_normalization",
        8_112_041,
        {"drift_ppm": Decimal("1"), "noise_ppm": 30, "range_ppm": 45, "spread_ppm": 12},
    ),
)

_MASK_64 = (1 << 64) - 1
_MIX_INCREMENT = 0x9E3779B97F4A7C15
_ONE_MILLION = Decimal("1000000")
_INITIAL_PRICE = Decimal("50000.0")


def _segment(
    segment_index: int,
    regime: str,
    seed: int,
    parameters: Mapping[str, object],
) -> ShadowCampaignSegment:
    return ShadowCampaignSegment(
        segment_id=(
            f"full-90d-segment-{segment_index + 1:02d}-"
            f"{regime.replace('_', '-')}"
        ),
        segment_index=segment_index,
        regime=regime,
        start_event_index=segment_index * FULL_90D_EVENTS_PER_SEGMENT,
        event_count=FULL_90D_EVENTS_PER_SEGMENT,
        seed=seed,
        generator_parameters=parameters,
    )


def full_90d_campaign_spec() -> ShadowCampaignSpec:
    """Construct the canonical repository-owned 90-day campaign specification."""

    segments = tuple(
        _segment(index, regime, seed, parameters)
        for index, (regime, seed, parameters) in enumerate(_REGIME_DEFINITIONS)
    )
    return ShadowCampaignSpec(
        campaign_id=FULL_90D_CAMPAIGN_ID,
        campaign_version=SHADOW_CAMPAIGN_VERSION,
        corpus_generator_version=SHADOW_CAMPAIGN_GENERATOR_VERSION,
        corpus_generator_sha256=SHADOW_CAMPAIGN_GENERATOR_SHA256,
        instrument="BTC-USDT",
        instrument_type="spot",
        timeframe="5m",
        start_at_utc=datetime(2024, 1, 1, tzinfo=timezone.utc),
        event_count=FULL_90D_EVENT_COUNT,
        events_per_segment=FULL_90D_EVENTS_PER_SEGMENT,
        equivalent_duration_days=90,
        segments=segments,
        window_labels=tuple(FULL_90D_WINDOW_EVENT_COUNTS),
        window_event_counts=tuple(FULL_90D_WINDOW_EVENT_COUNTS.values()),
    )


FULL_90D_CAMPAIGN_SPEC = full_90d_campaign_spec()
FULL_90D_CAMPAIGN_SPEC_SHA256 = FULL_90D_CAMPAIGN_SPEC.spec_sha256


def _mix64(seed: int, index: int, salt: int = 0) -> int:
    """Index-addressable SplitMix64 output; independent of iteration/thread order."""

    value = (seed + ((index + 1) * _MIX_INCREMENT) + salt) & _MASK_64
    value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & _MASK_64
    value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & _MASK_64
    return (value ^ (value >> 31)) & _MASK_64


def _noise(seed: int, index: int, amplitude: int, *, salt: int = 0) -> int:
    if amplitude <= 0:
        return 0
    return int(_mix64(seed, index, salt) % (2 * amplitude + 1)) - amplitude


def _quantize_nearest(value: Decimal, quantum: Decimal) -> Decimal:
    return value.quantize(quantum, rounding=ROUND_HALF_EVEN)


def _quantize_floor(value: Decimal, quantum: Decimal) -> Decimal:
    return value.quantize(quantum, rounding=ROUND_FLOOR)


def _quantize_ceiling(value: Decimal, quantum: Decimal) -> Decimal:
    return value.quantize(quantum, rounding=ROUND_CEILING)


def _metadata(
    segment: ShadowCampaignSegment,
    offset: int,
) -> tuple[str, Decimal, Decimal, Decimal, Decimal, tuple[str, ...]]:
    status = "live"
    tick_size = Decimal("0.1")
    lot_size = Decimal("0.0001")
    minimum_quantity = Decimal("0.0001")
    maximum_quantity = Decimal("0.1")
    flags: list[str] = []
    if segment.regime == "instrument_metadata_boundary_churn":
        phase = (offset // 180) % 4
        flags.append("instrument_metadata_churn")
        if phase == 1:
            tick_size = Decimal("1")
            flags.append("tick_size_boundary")
        elif phase == 2:
            lot_size = Decimal("0.001")
            minimum_quantity = Decimal("0.001")
            flags.append("lot_size_boundary")
        elif phase == 3:
            status = "suspended" if offset % 180 < 12 else "live"
            flags.append("instrument_status_boundary")
    return (
        status,
        tick_size,
        lot_size,
        minimum_quantity,
        maximum_quantity,
        tuple(flags),
    )


def _source_time_and_flags(
    segment: ShadowCampaignSegment,
    offset: int,
    scheduled_at_utc: datetime,
) -> tuple[datetime, tuple[str, ...], bool]:
    flags: list[str] = []
    source_time = scheduled_at_utc
    missing = False
    if segment.regime == "deterministic_gap_sequence" and offset in {
        360,
        720,
        1_080,
        1_440,
        1_800,
    }:
        # Represent the unavailable interval with a lagging as-of timestamp.
        # A decision must never observe a source timestamp from its future.
        source_time -= timedelta(minutes=15)
        flags.append("deterministic_source_gap")
    if segment.regime == "stale_missing_duplicate_out_of_order_sequence" and offset:
        if offset % 503 == 0:
            flags.append("missing_observation")
            missing = True
        elif offset % 401 == 0:
            source_time -= timedelta(minutes=15)
            flags.append("out_of_order_timestamp")
        elif offset % 307 == 0:
            source_time -= timedelta(minutes=5)
            flags.append("duplicate_timestamp")
        elif offset % 211 == 0:
            source_time -= timedelta(minutes=30)
            flags.append("stale_timestamp")
    if source_time > scheduled_at_utc:
        raise ValueError(
            "generated market timestamp cannot be later than its decision time"
        )
    return source_time, tuple(flags), missing


def _return_ppm(segment: ShadowCampaignSegment, offset: int) -> Decimal:
    parameters = segment.generator_parameters
    drift = Decimal(parameters["drift_ppm"])
    noise = _noise(
        segment.seed,
        offset,
        int(parameters["noise_ppm"]),
        salt=0xA5A5,
    )
    result = drift + Decimal(noise)
    if segment.regime == "volatility_spike" and 1_020 <= offset < 1_140:
        result += Decimal(_noise(segment.seed, offset, 1_600, salt=0x5151))
    elif segment.regime == "flash_drawdown_and_bounded_rebound":
        if 720 <= offset < 732:
            result -= Decimal("3500")
        elif 732 <= offset < 804:
            result += Decimal("570")
    elif segment.regime == "deterministic_gap_sequence" and offset in {
        360,
        720,
        1_080,
        1_440,
        1_800,
    }:
        result += Decimal("1800" if (offset // 360) % 2 else "-1800")
    return result


def _generate_event(
    spec: ShadowCampaignSpec,
    segment: ShadowCampaignSegment,
    offset: int,
    previous_close: Decimal,
) -> ShadowCampaignEvent:
    event_index = segment.start_event_index + offset
    scheduled_at = spec.start_at_utc + timedelta(minutes=5 * event_index)
    source_time, source_flags, missing = _source_time_and_flags(
        segment, offset, scheduled_at
    )
    (
        status,
        tick_size,
        lot_size,
        minimum_quantity,
        maximum_quantity,
        metadata_flags,
    ) = _metadata(segment, offset)
    parameters = segment.generator_parameters

    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        open_price = _quantize_nearest(previous_close, tick_size)
        return_ppm = _return_ppm(segment, offset)
        unrounded_close = open_price * (_ONE_MILLION + return_ppm) / _ONE_MILLION
        close_price = _quantize_nearest(max(tick_size, unrounded_close), tick_size)
        range_ppm = int(parameters["range_ppm"]) + abs(
            _noise(segment.seed, offset, int(parameters["range_ppm"]), salt=0xB7B7)
        )
        range_amount = max(
            tick_size,
            max(open_price, close_price) * Decimal(range_ppm) / _ONE_MILLION,
        )
        high_price = _quantize_ceiling(
            max(open_price, close_price) + range_amount, tick_size
        )
        low_price = _quantize_floor(
            max(tick_size, min(open_price, close_price) - range_amount), tick_size
        )
        spread_ppm = int(parameters["spread_ppm"]) + abs(
            _noise(segment.seed, offset, max(1, int(parameters["spread_ppm"]) // 3), salt=0xC9C9)
        )
        half_spread = close_price * Decimal(spread_ppm) / (2 * _ONE_MILLION)
        bid_price = _quantize_floor(max(tick_size, close_price - half_spread), tick_size)
        ask_price = _quantize_ceiling(close_price + half_spread, tick_size)
        volume_units = 1_000 + int(_mix64(segment.seed, offset, 0xDADA) % 9_001)
        volume = Decimal(volume_units) / Decimal("1000")
        if segment.regime == "illiquid_wide_spread_conditions":
            volume = volume / Decimal("20")
        if missing:
            volume = Decimal("0")

        direction = "long" if ((event_index // 72) + segment.segment_index) % 2 == 0 else "short"
        quantity = Decimal("0.0198") if segment.segment_index == 1 else Decimal("0.01")
        if quantity < minimum_quantity:
            quantity = minimum_quantity
        limit_price = ask_price if direction == "long" else bid_price

    quality_flags = tuple(sorted(set(source_flags + metadata_flags)))
    event_id = campaign_event_id(event_index=event_index)
    return ShadowCampaignEvent(
        campaign_id=spec.campaign_id,
        campaign_spec_sha256=spec.spec_sha256,
        corpus_generator_version=spec.corpus_generator_version,
        corpus_generator_sha256=spec.corpus_generator_sha256,
        event_index=event_index,
        event_id=event_id,
        segment_id=segment.segment_id,
        segment_index=segment.segment_index,
        segment_event_index=offset,
        scheduled_at_utc=scheduled_at,
        market_timestamp_utc=source_time,
        provider="repository_fixture",
        instrument=spec.instrument,
        instrument_type=spec.instrument_type,
        timeframe=spec.timeframe,
        open_price=open_price,
        high_price=high_price,
        low_price=low_price,
        close_price=close_price,
        bid_price=bid_price,
        ask_price=ask_price,
        volume=volume,
        instrument_status=status,
        settlement_asset="USDT",
        tick_size=tick_size,
        lot_size=lot_size,
        minimum_quantity=minimum_quantity,
        maximum_quantity=maximum_quantity,
        direction=direction,
        quantity=quantity,
        limit_price=limit_price,
        order_type="limit",
        quality_flags=quality_flags,
    )


def _validate_campaign_spec_authority(
    spec: ShadowCampaignSpec,
) -> tuple[ShadowCampaignSegment, ...]:
    """Reject injected spec authority before reading any campaign property."""

    if type(spec) is not ShadowCampaignSpec:
        raise TypeError("spec must be the exact ShadowCampaignSpec type")
    for name in (
        "campaign_id",
        "campaign_version",
        "corpus_generator_version",
        "corpus_generator_sha256",
        "instrument",
        "instrument_type",
        "timeframe",
    ):
        if type(object.__getattribute__(spec, name)) is not str:
            raise TypeError(f"spec {name} must be exact text")
    if type(object.__getattribute__(spec, "start_at_utc")) is not datetime:
        raise TypeError("spec start_at_utc must be an exact datetime")
    for name in (
        "event_count",
        "events_per_segment",
        "equivalent_duration_days",
    ):
        if type(object.__getattribute__(spec, name)) is not int:
            raise TypeError(f"spec {name} must be an exact integer")
    for name in (
        "repository_owned",
        "network_access_allowed",
        "credential_access_allowed",
        "user_file_access_allowed",
    ):
        if type(object.__getattribute__(spec, name)) is not bool:
            raise TypeError(f"spec {name} must be an exact boolean")
    segments = object.__getattribute__(spec, "segments")
    if type(segments) is not tuple:
        raise TypeError("spec segments must use an exact tuple")
    if not segments or any(
        type(segment) is not ShadowCampaignSegment for segment in segments
    ):
        raise TypeError(
            "spec segments must contain exact ShadowCampaignSegment values"
        )
    for segment in segments:
        _validate_shadow_campaign_segment_authority(segment)
    labels = object.__getattribute__(spec, "window_labels")
    counts = object.__getattribute__(spec, "window_event_counts")
    if (
        type(labels) is not tuple
        or any(type(label) is not str for label in labels)
        or type(counts) is not tuple
        or any(type(count) is not int for count in counts)
    ):
        raise TypeError("spec windows must use exact tuple/scalar types")
    return segments


def iter_shadow_campaign_events(
    spec: ShadowCampaignSpec = FULL_90D_CAMPAIGN_SPEC,
    *,
    start_index: int = 0,
    stop_index: int | None = None,
) -> Iterator[ShadowCampaignEvent]:
    """Yield canonical events in order using constant event memory.

    ``stop_index`` is exclusive.  Reconstructing a later slice still walks the
    deterministic prefix internally so that every price equals the full campaign.
    """

    segments = _validate_campaign_spec_authority(spec)
    if type(start_index) is not int or start_index < 0:
        raise ValueError("start_index must be a non-negative integer")
    if stop_index is None:
        stop_index = spec.event_count
    if type(stop_index) is not int:
        raise ValueError("stop_index must be an integer")
    if not start_index <= stop_index <= spec.event_count:
        raise ValueError("campaign event slice is outside the specification")

    previous_close = _INITIAL_PRICE
    for segment in segments:
        for offset in range(segment.event_count):
            event = _generate_event(spec, segment, offset, previous_close)
            previous_close = event.close_price
            if event.event_index >= stop_index:
                return
            if event.event_index >= start_index:
                yield event


# Public semantic alias: both names return an iterator and never a full tuple.
stream_campaign_events = iter_shadow_campaign_events


def iter_compact_shadow_campaign_events(
    *,
    event_count: int = COMPACT_CAMPAIGN_MINIMUM_EVENT_COUNT,
    spec: ShadowCampaignSpec = FULL_90D_CAMPAIGN_SPEC,
) -> Iterator[ShadowCampaignEvent]:
    """Return the canonical full-spec prefix used by cross-platform CI."""

    _validate_campaign_spec_authority(spec)
    if (
        type(event_count) is not int
        or event_count < COMPACT_CAMPAIGN_MINIMUM_EVENT_COUNT
        or event_count > spec.event_count
    ):
        raise ValueError(
            "compact campaign event_count must be between 1,440 and the full campaign"
        )
    return iter_shadow_campaign_events(spec, stop_index=event_count)


def _sequence_seed() -> str:
    return sha256_payload(
        {
            "operation": "phase8b-shadow-campaign-data-event-sequence-v2",
        }
    )


def calculate_shadow_campaign_corpus_hashes(
    spec: ShadowCampaignSpec = FULL_90D_CAMPAIGN_SPEC,
    *,
    event_limit: int | None = None,
) -> ShadowCampaignCorpusHashes:
    """Calculate bounded aggregate hashes in one streaming traversal."""

    _validate_campaign_spec_authority(spec)
    if event_limit is None:
        event_limit = spec.event_count
    if (
        type(event_limit) is not int
        or not 1 <= event_limit <= spec.event_count
    ):
        raise ValueError("event_limit must be within the campaign")

    sequence_hash = _sequence_seed()
    current_segment: ShadowCampaignSegment | None = None
    segment_chain = ""
    segment_results: list[tuple[str, str]] = []
    window_results: list[tuple[str, str]] = []
    windows_by_count = {
        count: label for label, count in zip(spec.window_labels, spec.window_event_counts)
    }

    for event in iter_shadow_campaign_events(spec, stop_index=event_limit):
        sequence_hash = sha256_payload(
            {"prior_sha256": sequence_hash, "event_sha256": event.event_sha256}
        )
        segment = spec.segments[event.segment_index]
        if current_segment is None or current_segment.segment_id != segment.segment_id:
            current_segment = segment
            segment_chain = sha256_payload(
                {
                    "operation": "phase8b-shadow-campaign-local-segment-events-v2",
                }
            )
        segment_chain = sha256_payload(
            {"prior_sha256": segment_chain, "event_sha256": event.event_sha256}
        )
        processed_count = event.event_index + 1
        if processed_count == segment.end_event_index_exclusive:
            segment_results.append(
                (
                    segment.segment_id,
                    sha256_payload(
                        {
                            "operation": "phase8b-shadow-campaign-segment-data-result-v2",
                            "segment_sha256": segment.segment_sha256,
                            "event_count": segment.event_count,
                            "final_chain_sha256": segment_chain,
                        }
                    ),
                )
            )
        if processed_count in windows_by_count:
            window_results.append((windows_by_count[processed_count], sequence_hash))

    complete = event_limit == spec.event_count
    campaign_result = sha256_payload(
        {
            "operation": "phase8b-shadow-campaign-corpus-result-v1",
            "campaign_spec_sha256": spec.spec_sha256,
            "corpus_generator_sha256": spec.corpus_generator_sha256,
            "event_count": event_limit,
            "event_sequence_sha256": sequence_hash,
            "segment_result_hashes": tuple(segment_results),
            "window_result_hashes": tuple(window_results),
            "complete": complete,
        }
    )
    return ShadowCampaignCorpusHashes(
        event_count=event_limit,
        event_sequence_sha256=sequence_hash,
        segment_result_hashes=tuple(segment_results),
        window_result_hashes=tuple(window_results),
        campaign_result_sha256=campaign_result,
        complete=complete,
    )


__all__ = [
    "COMPACT_CAMPAIGN_MINIMUM_EVENT_COUNT",
    "CORPUS_GENERATOR_VERSION",
    "FULL_90D_CAMPAIGN_ID",
    "FULL_90D_CAMPAIGN_SPEC",
    "FULL_90D_CAMPAIGN_SPEC_SHA256",
    "FULL_90D_EVENT_COUNT",
    "FULL_90D_EVENTS_PER_SEGMENT",
    "FULL_90D_SEGMENT_COUNT",
    "FULL_90D_WINDOW_EVENT_COUNTS",
    "GENERATOR_IMPLEMENTATION_HASH",
    "SHADOW_CAMPAIGN_GENERATOR_SHA256",
    "SHADOW_CAMPAIGN_GENERATOR_VERSION",
    "SHADOW_CAMPAIGN_VERSION",
    "calculate_shadow_campaign_corpus_hashes",
    "full_90d_campaign_spec",
    "iter_compact_shadow_campaign_events",
    "iter_shadow_campaign_events",
    "stream_campaign_events",
]
