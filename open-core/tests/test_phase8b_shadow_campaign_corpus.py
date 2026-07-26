from __future__ import annotations

import os
import socket
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from itertools import islice
from unittest.mock import patch

from secure_eval_wrapper.live.shadow_campaign_accounts import (
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE,
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
    SYNTHETIC_ACCOUNT_TIMELINE_STATES,
    scenario_account_payload,
    synthetic_account_snapshot_for_event,
    synthetic_account_timeline_sha256,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    COMPACT_CAMPAIGN_MINIMUM_EVENT_COUNT,
    FULL_90D_CAMPAIGN_SPEC,
    FULL_90D_CAMPAIGN_SPEC_SHA256,
    SHADOW_CAMPAIGN_GENERATOR_SHA256,
    calculate_shadow_campaign_corpus_hashes,
    full_90d_campaign_spec,
    iter_compact_shadow_campaign_events,
    iter_shadow_campaign_events,
)
from secure_eval_wrapper.live.shadow_campaign_models import ShadowCampaignEvent
from secure_eval_wrapper.live.shadow_campaign_runtime import (
    campaign_scenario_for_event,
)


RUN_COMPACT = os.getenv("RUN_SHADOW_CAMPAIGN_COMPACT", "").lower() == "true"
RUN_FULL = os.getenv("RUN_SHADOW_CAMPAIGN_FULL", "").lower() == "true"


EXPECTED_REGIMES = (
    "quiet_range",
    "low_volatility_uptrend",
    "low_volatility_downtrend",
    "high_volatility_uptrend",
    "high_volatility_downtrend",
    "volatility_spike",
    "flash_drawdown_and_bounded_rebound",
    "deterministic_gap_sequence",
    "illiquid_wide_spread_conditions",
    "stale_missing_duplicate_out_of_order_sequence",
    "instrument_metadata_boundary_churn",
    "recovery_and_normalization",
)

EXPECTED_SEGMENT_HASHES = {
    "full-90d-segment-01-quiet-range": "34312c52eb7b722685376009a7a74d147550cce44ba85e768a323014ab00d0dc",
    "full-90d-segment-02-low-volatility-uptrend": "431077f03cc9c31a0e5305bf91f4bd0ec0ee4e871972e9bf6a31034a015ef24a",
    "full-90d-segment-03-low-volatility-downtrend": "c72358961f6f434bfbfacb3bf4496f25ac00e5f072ffaad53e151df43e61cc04",
    "full-90d-segment-04-high-volatility-uptrend": "16f851680db8310f59a893f441ed10a3820015a53d1c75ba7d20a561b42a52b4",
    "full-90d-segment-05-high-volatility-downtrend": "362fdf03af4eee6633f53ce9e0abb65e8a93f85134f5536027db0a00a2d76dc9",
    "full-90d-segment-06-volatility-spike": "80349e2c3a5c37a30914607f4fe957ed0a927d0e3e079d2c21317b96569327e8",
    "full-90d-segment-07-flash-drawdown-and-bounded-rebound": "219412b4ee724d5d0c93326634f833168871dea1767b88dad8b012f3ca75a81d",
    "full-90d-segment-08-deterministic-gap-sequence": "4cc780f8ac577fe9a3acc4736c6a3e195937971ee22385158638b321eac13479",
    "full-90d-segment-09-illiquid-wide-spread-conditions": "b8c1763af98d80f9aa777cd97f2993bdde1d2002f07aac7ccd2daccd34c51cef",
    "full-90d-segment-10-stale-missing-duplicate-out-of-order-sequence": "ff02d27289b3a7756faa654890cfa0944537b3b7b398911034f50d0e9fcd1770",
    "full-90d-segment-11-instrument-metadata-boundary-churn": "f6688ab95cb0e08c32c74738c903f2b74423243215cbc1e0f99b1a3ec226541b",
    "full-90d-segment-12-recovery-and-normalization": "8f3155743750afc9532ad60837f92bf29fbd664bc685211c2d12bb6e0abb283c",
}

EXPECTED_WINDOW_HASHES = {
    "1d": "eb3171e97569c582a5dc4e9c39c392f4db8d279032a98a387ba564c4e0747188",
    "7d": "baad30f6ecd49f184a2b68b16a09e9edb758933d454ad136590a50aaf1c429cc",
    "30d": "ecf548a22c2ddc125afdc00424a9fce4adb3ffd539cdb6eb167d625dc20d008c",
    "90d": "7a58d2a2984f8722bc3f13cc7f67a1b04d10e11ae21534d7665d2caf6f8eb9a2",
}

def _lineage_specs():
    canonical = FULL_90D_CAMPAIGN_SPEC
    prefix_segment = replace(
        canonical.segments[0],
        segment_id="identity-prefix-segment",
        event_count=4,
    )
    future_segment = replace(
        canonical.segments[1],
        segment_id="identity-future-a",
        start_event_index=4,
        event_count=4,
    )
    base = replace(
        canonical,
        campaign_id="phase8b-shadow-identity-a",
        campaign_version="identity-lineage-a",
        event_count=8,
        events_per_segment=4,
        equivalent_duration_days=1,
        segments=(prefix_segment, future_segment),
        window_labels=("prefix-a", "complete-a"),
        window_event_counts=(4, 8),
    )
    changed_future = replace(
        future_segment,
        segment_id="identity-future-b",
        regime="future-lineage-relabel",
        seed=future_segment.seed + 10_003,
    )
    variant = replace(
        base,
        campaign_id="phase8b-shadow-identity-b",
        campaign_version="identity-lineage-b",
        segments=(prefix_segment, changed_future),
        window_labels=("prefix-b", "complete-b"),
    )
    return base, variant


class Phase8BShadowCampaignCorpusTests(unittest.TestCase):
    def test_full_90d_spec_has_exact_scale_windows_and_named_regimes(self):
        spec = FULL_90D_CAMPAIGN_SPEC
        self.assertEqual(spec, full_90d_campaign_spec())
        self.assertEqual(spec.instrument, "BTC-USDT")
        self.assertEqual(spec.instrument_type, "spot")
        self.assertEqual(spec.timeframe, "5m")
        self.assertEqual(spec.equivalent_duration_days, 90)
        self.assertEqual(spec.event_count, 25_920)
        self.assertEqual(spec.segment_count, 12)
        self.assertEqual(spec.events_per_segment, 2_160)
        self.assertEqual(dict(spec.windows), {"1d": 288, "7d": 2_016, "30d": 8_640, "90d": 25_920})
        self.assertEqual(tuple(segment.regime for segment in spec.segments), EXPECTED_REGIMES)
        self.assertEqual(tuple(segment.start_index for segment in spec.segments), tuple(range(0, 25_920, 2_160)))
        self.assertEqual(len(set(spec.fixed_seeds)), 12)
        self.assertTrue(spec.repository_owned)
        self.assertFalse(spec.network_access_allowed)
        self.assertFalse(spec.credential_access_allowed)
        self.assertFalse(spec.user_file_access_allowed)
        self.assertEqual(
            SHADOW_CAMPAIGN_GENERATOR_SHA256,
            "99a930e21c1c0a08e10bc3fe1bab80afdccaf8706de0cb6c2fe3e81a602e4fee",
        )
        self.assertEqual(
            FULL_90D_CAMPAIGN_SPEC_SHA256,
            "2cc12c280c9a2c7bf59f118b77dded82498eb736bfa2a4ddaba8a97349ba9c0f",
        )

    def test_models_are_frozen_and_production_api_is_streaming(self):
        with self.assertRaises(FrozenInstanceError):
            FULL_90D_CAMPAIGN_SPEC.event_count = 1
        iterator = iter_shadow_campaign_events()
        self.assertNotIsInstance(iterator, (tuple, list))
        self.assertIs(iter(iterator), iterator)
        event = next(iterator)
        self.assertIsInstance(event, ShadowCampaignEvent)
        with self.assertRaises(FrozenInstanceError):
            event.event_index = 2

    def test_event_ids_hashes_slices_and_runtime_allowlist_are_stable(self):
        first = tuple(islice(iter_shadow_campaign_events(), 32))
        second = tuple(islice(iter_shadow_campaign_events(), 32))
        self.assertEqual(
            tuple((event.event_id, event.event_sha256) for event in first),
            tuple((event.event_id, event.event_sha256) for event in second),
        )
        self.assertEqual(len({event.event_id for event in first}), 32)
        sliced = tuple(iter_shadow_campaign_events(start_index=10, stop_index=20))
        self.assertEqual(
            tuple(event.event_sha256 for event in sliced),
            tuple(event.event_sha256 for event in first[10:20]),
        )
        expected_keys = {
            "provider",
            "instrument",
            "instrument_type",
            "timeframe",
            "bid",
            "ask",
            "last_price",
            "public_timestamp_utc",
            "decision_at_utc",
            "instrument_status",
            "settlement_asset",
            "tick_size",
            "lot_size",
            "minimum_quantity",
            "maximum_quantity",
            "direction",
            "quantity",
            "limit_price",
            "order_type",
            "quality_flags",
        }
        self.assertEqual(set(first[0].runtime_payload), expected_keys)
        self.assertNotIn("regime", first[0].runtime_payload)
        self.assertNotIn("expected_account_blockers", first[0].runtime_payload)

    def test_data_identity_and_prefix_hashes_ignore_campaign_lineage(self):
        base_spec, variant_spec = _lineage_specs()
        self.assertNotEqual(base_spec.spec_sha256, variant_spec.spec_sha256)

        base_events = tuple(iter_shadow_campaign_events(base_spec))
        variant_events = tuple(iter_shadow_campaign_events(variant_spec))
        self.assertEqual(
            tuple(event.event_id for event in base_events),
            tuple(event.event_id for event in variant_events),
        )
        self.assertEqual(
            tuple(event.event_sha256 for event in base_events[:4]),
            tuple(event.event_sha256 for event in variant_events[:4]),
        )
        self.assertNotEqual(
            base_events[4].event_sha256,
            variant_events[4].event_sha256,
        )

        base_prefix = calculate_shadow_campaign_corpus_hashes(
            base_spec, event_limit=4
        )
        variant_prefix = calculate_shadow_campaign_corpus_hashes(
            variant_spec, event_limit=4
        )
        self.assertEqual(
            base_prefix.event_sequence_sha256,
            variant_prefix.event_sequence_sha256,
        )
        self.assertEqual(
            dict(base_prefix.segment_hashes),
            dict(variant_prefix.segment_hashes),
        )
        self.assertNotEqual(
            base_prefix.campaign_result_sha256,
            variant_prefix.campaign_result_sha256,
        )

        event = base_events[0]
        relabeled = replace(
            event,
            campaign_id="unrelated-campaign-lineage",
            campaign_spec_sha256="f" * 64,
            corpus_generator_version="unrelated-generator-label",
            corpus_generator_sha256="e" * 64,
            segment_id="unrelated-segment-label",
            segment_index=99,
            segment_event_index=99,
        )
        self.assertEqual(relabeled.event_id, event.event_id)
        self.assertEqual(relabeled.event_sha256, event.event_sha256)
        self.assertEqual(
            set(event.canonical_payload),
            {
                "operation",
                "event_index",
                "event_id",
                "scheduled_at_utc",
                "market_timestamp_utc",
                "open_price",
                "high_price",
                "low_price",
                "close_price",
                "volume",
                "runtime_payload",
            },
        )
        with self.assertRaisesRegex(ValueError, "cannot be later"):
            replace(
                event,
                market_timestamp_utc=event.scheduled_at_utc
                + timedelta(minutes=5),
            )
    def test_market_timestamps_are_historical_and_gaps_remain_unavailable(self):
        expected_gap_indexes = {
            7 * FULL_90D_CAMPAIGN_SPEC.events_per_segment + offset
            for offset in (360, 720, 1_080, 1_440, 1_800)
        }
        observed_gap_indexes = set()
        for event in iter_shadow_campaign_events():
            self.assertLessEqual(
                event.market_timestamp_utc,
                event.scheduled_at_utc,
                msg=f"future market timestamp at event {event.event_index}",
            )
            self.assertLessEqual(
                event.runtime_payload["public_timestamp_utc"],
                event.runtime_payload["decision_at_utc"],
            )
            if "deterministic_source_gap" not in event.quality_flags:
                continue
            observed_gap_indexes.add(event.event_index)
            self.assertEqual(
                event.scheduled_at_utc - event.market_timestamp_utc,
                timedelta(minutes=15),
            )
            scenario = campaign_scenario_for_event(
                event,
                synthetic_account_snapshot_for_event(event.event_index),
            )
            self.assertIs(scenario.market_payload["response_complete"], False)
            self.assertEqual(
                scenario.market_payload["failure_kind"],
                "partial_page",
            )
        self.assertEqual(observed_gap_indexes, expected_gap_indexes)

    def test_generator_does_not_use_socket_environment_or_files(self):
        with (
            patch("builtins.open", side_effect=AssertionError("file access forbidden")),
            patch.object(socket, "socket", side_effect=AssertionError("socket forbidden")),
            patch("os.getenv", side_effect=AssertionError("environment forbidden")),
        ):
            events = tuple(islice(iter_shadow_campaign_events(), 24))
        self.assertEqual(len(events), 24)

    def test_synthetic_timeline_covers_all_states_and_exact_ranges(self):
        timeline = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
        self.assertEqual(len(timeline), 12)
        self.assertEqual(tuple(item.state_name for item in timeline), SYNTHETIC_ACCOUNT_TIMELINE_STATES)
        self.assertEqual(len({item.snapshot_id for item in timeline}), 12)
        self.assertEqual(len({item.snapshot_sha256 for item in timeline}), 12)
        for index, snapshot in enumerate(timeline):
            self.assertTrue(snapshot.synthetic_account)
            self.assertIs(snapshot.runtime_payload["synthetic_account"], True)
            self.assertEqual(snapshot.effective_start_event_index, index * 2_160)
            self.assertEqual(snapshot.effective_end_event_index, (index + 1) * 2_160)
            self.assertNotIn("expected_account_blockers", snapshot.runtime_payload)
            self.assertIs(synthetic_account_snapshot_for_event(index * 2_160), snapshot)
        self.assertIs(synthetic_account_snapshot_for_event(25_919), timeline[-1])
        with self.assertRaises(IndexError):
            synthetic_account_snapshot_for_event(25_920)
        self.assertEqual(
            FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
            "6984f7a02e809aa13e2a3c2b733d111aa6a86babaa9786012637db428b6c3a16",
        )
        self.assertEqual(
            synthetic_account_timeline_sha256(timeline),
            FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
        )

    def test_expectation_metadata_is_separate_from_runtime_account_hash(self):
        original = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[0]
        changed = replace(original, expected_account_blockers=("test_only_expected_blocker",))
        self.assertEqual(changed.snapshot_id, original.snapshot_id)
        self.assertEqual(changed.runtime_payload_sha256, original.runtime_payload_sha256)
        self.assertEqual(changed.snapshot_sha256, original.snapshot_sha256)
        self.assertNotEqual(changed.expected_metadata_sha256, original.expected_metadata_sha256)
        self.assertNotEqual(changed.timeline_entry_sha256, original.timeline_entry_sha256)
        detached = scenario_account_payload(original)
        self.assertIsInstance(detached["balances"], list)
        detached["balances"][0]["available"] = "0"
        self.assertNotEqual(detached["balances"][0]["available"], original.runtime_payload["balances"][0]["available"])

    @unittest.skipUnless(
        RUN_COMPACT,
        "set RUN_SHADOW_CAMPAIGN_COMPACT=true for the 1,440-event campaign",
    )
    def test_compact_1440_cross_platform_exact_hash(self):
        events = iter_compact_shadow_campaign_events(
            event_count=COMPACT_CAMPAIGN_MINIMUM_EVENT_COUNT
        )
        self.assertNotIsInstance(events, (tuple, list))
        self.assertEqual(sum(1 for _ in events), 1_440)
        first = calculate_shadow_campaign_corpus_hashes(event_limit=1_440)
        second = calculate_shadow_campaign_corpus_hashes(event_limit=1_440)
        self.assertEqual(first.as_dict(), second.as_dict())
        self.assertEqual(
            first.event_sequence_sha256,
            "c55054bdd7d604273f1dcdc09b6e56a9219cce16a13266d39585632266392c59",
        )
        self.assertEqual(
            first.campaign_result_sha256,
            "466933e0cff98515fa94042b94c254e778630a9457b9b2986dd250cb0e2a3b96",
        )
        self.assertEqual(dict(first.window_hashes), {"1d": EXPECTED_WINDOW_HASHES["1d"]})
        self.assertEqual(dict(first.segment_hashes), {})
        self.assertFalse(first.complete)

    @unittest.skipUnless(
        RUN_FULL,
        "set RUN_SHADOW_CAMPAIGN_FULL=true for the 25,920-event campaign",
    )
    def test_full_25920_segment_window_and_campaign_hashes(self):
        result = calculate_shadow_campaign_corpus_hashes()
        self.assertEqual(result.event_count, 25_920)
        self.assertTrue(result.complete)
        self.assertEqual(
            result.event_sequence_sha256,
            "7a58d2a2984f8722bc3f13cc7f67a1b04d10e11ae21534d7665d2caf6f8eb9a2",
        )
        self.assertEqual(dict(result.segment_hashes), EXPECTED_SEGMENT_HASHES)
        self.assertEqual(dict(result.window_hashes), EXPECTED_WINDOW_HASHES)
        self.assertEqual(
            result.campaign_result_sha256,
            "2f5c235c6cd4dca92d1938791aad73b869bc7183474dcc1937f50fa9e5da1ecc",
        )


if __name__ == "__main__":
    unittest.main()
