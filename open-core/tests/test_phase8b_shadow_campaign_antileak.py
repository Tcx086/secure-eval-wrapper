from __future__ import annotations

import os
import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from itertools import islice

from secure_eval_wrapper.data_collection.hashing import sha256_payload
from secure_eval_wrapper.live.shadow_campaign_accounts import (
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE,
    synthetic_account_snapshot_for_event,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    FULL_90D_CAMPAIGN_SPEC,
    iter_shadow_campaign_events,
)
from secure_eval_wrapper.live.shadow_campaign_models import (
    SyntheticAccountTimelineSnapshot,
    synthetic_timeline_snapshot_id,
)
from secure_eval_wrapper.live.shadow_campaign_verifier import (
    _ANTI_LOOKAHEAD_CASES,
    _run_anti_lookahead_matrix,
    passed_campaign_case_count,
)
from secure_eval_wrapper.live.shadow_campaign_verifier_runtime import (
    compare_actual_runtime_streams,
)
from phase8b_shadow_test_support import TEST_REPOSITORY_SHA

RUN_FULL = os.getenv("RUN_SHADOW_CAMPAIGN_FULL", "").lower() == "true"


def _decision_hash(event, snapshot) -> str:
    """Hash exactly the historical runtime inputs, never labels or expectations."""

    return sha256_payload(
        {
            "market_runtime_payload": event.runtime_payload,
            "synthetic_account_snapshot_sha256": snapshot.snapshot_sha256,
        }
    )


def _ordered_hash(events) -> str:
    chain = sha256_payload({"operation": "campaign-antileak-ordered-events-v1"})
    for event in events:
        chain = sha256_payload(
            {"prior_sha256": chain, "event_sha256": event.event_sha256}
        )
    return chain


def _snapshot_with_payload(snapshot, payload) -> SyntheticAccountTimelineSnapshot:
    snapshot_id = synthetic_timeline_snapshot_id(
        state_name=snapshot.state_name,
        effective_start_event_index=snapshot.effective_start_event_index,
        effective_end_event_index=snapshot.effective_end_event_index,
        runtime_payload=payload,
    )
    return SyntheticAccountTimelineSnapshot(
        snapshot_id=snapshot_id,
        state_name=snapshot.state_name,
        effective_start_event_index=snapshot.effective_start_event_index,
        effective_end_event_index=snapshot.effective_end_event_index,
        runtime_payload=payload,
        expected_account_blockers=snapshot.expected_account_blockers,
    )


class Phase8BShadowCampaignAntiLookaheadTests(unittest.TestCase):
    def test_future_last_event_mutation_preserves_all_observed_prefix_decisions(self):
        prefix = tuple(islice(iter_shadow_campaign_events(), 512))
        prefix_decisions = tuple(
            _decision_hash(
                event,
                synthetic_account_snapshot_for_event(event.event_index),
            )
            for event in prefix
        )
        last = next(
            iter_shadow_campaign_events(
                start_index=FULL_90D_CAMPAIGN_SPEC.event_count - 1
            )
        )
        mutated_last = replace(
            last,
            ask_price=last.ask_price + last.tick_size,
            limit_price=(
                last.limit_price + last.tick_size
                if last.direction == "long"
                else last.limit_price
            ),
        )
        self.assertEqual(mutated_last.event_id, last.event_id)
        self.assertNotEqual(mutated_last.event_sha256, last.event_sha256)
        observed_after_future_mutation = tuple(
            _decision_hash(
                event,
                synthetic_account_snapshot_for_event(event.event_index),
            )
            for event in prefix
        )
        self.assertEqual(observed_after_future_mutation, prefix_decisions)

    def test_next_segment_mutation_preserves_current_segment_hash(self):
        current = tuple(
            iter_shadow_campaign_events(
                stop_index=FULL_90D_CAMPAIGN_SPEC.events_per_segment
            )
        )
        current_hash = _ordered_hash(current)
        next_event = next(
            iter_shadow_campaign_events(
                start_index=FULL_90D_CAMPAIGN_SPEC.events_per_segment,
                stop_index=FULL_90D_CAMPAIGN_SPEC.events_per_segment + 1,
            )
        )
        mutated_next = replace(
            next_event,
            volume=next_event.volume + Decimal("1"),
        )
        self.assertNotEqual(mutated_next.event_sha256, next_event.event_sha256)
        self.assertEqual(_ordered_hash(current), current_hash)

    def test_truncation_matches_full_prefix_and_inputs_are_never_future_dated(
        self,
    ):
        event_count = 777
        full_prefix = tuple(islice(iter_shadow_campaign_events(), event_count))
        truncated = tuple(iter_shadow_campaign_events(stop_index=event_count))
        self.assertEqual(
            tuple(event.event_sha256 for event in truncated),
            tuple(event.event_sha256 for event in full_prefix),
        )
        self.assertEqual(
            tuple(
                _decision_hash(
                    event,
                    synthetic_account_snapshot_for_event(event.event_index),
                )
                for event in truncated
            ),
            tuple(
                _decision_hash(
                    event,
                    synthetic_account_snapshot_for_event(event.event_index),
                )
                for event in full_prefix
            ),
        )
        self.assertTrue(
            all(
                event.market_timestamp_utc <= event.scheduled_at_utc
                for event in iter_shadow_campaign_events()
            )
        )

    def test_future_account_snapshot_mutation_preserves_historical_decisions(self):
        future = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[1]
        payload = {
            key: value for key, value in future.runtime_payload.items()
        }
        payload["current_equity"] = Decimal("9999")
        mutated_future = _snapshot_with_payload(future, payload)
        mutated_timeline = (
            FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[0],
            mutated_future,
            *FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[2:],
        )
        events = tuple(islice(iter_shadow_campaign_events(), 384))
        baseline = tuple(
            _decision_hash(
                event,
                synthetic_account_snapshot_for_event(
                    event.event_index, FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
                ),
            )
            for event in events
        )
        mutated = tuple(
            _decision_hash(
                event,
                synthetic_account_snapshot_for_event(
                    event.event_index, mutated_timeline
                ),
            )
            for event in events
        )
        self.assertNotEqual(mutated_future.snapshot_sha256, future.snapshot_sha256)
        self.assertEqual(mutated, baseline)

    def test_expected_blocker_metadata_never_enters_runtime_decision(self):
        event = next(iter_shadow_campaign_events())
        snapshot = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[0]
        mutated_expectation = replace(
            snapshot,
            expected_account_blockers=("future_expected_only",),
        )
        self.assertEqual(snapshot.snapshot_sha256, mutated_expectation.snapshot_sha256)
        self.assertNotEqual(
            snapshot.expected_metadata_sha256,
            mutated_expectation.expected_metadata_sha256,
        )
        self.assertEqual(
            _decision_hash(event, snapshot),
            _decision_hash(event, mutated_expectation),
        )

    def test_generation_order_is_irrelevant_after_canonical_event_ordering(self):
        canonical = tuple(iter_shadow_campaign_events(stop_index=288))
        generated_out_of_order = (
            *iter_shadow_campaign_events(start_index=192, stop_index=288),
            *iter_shadow_campaign_events(start_index=0, stop_index=96),
            *iter_shadow_campaign_events(start_index=96, stop_index=192),
        )
        reordered = tuple(sorted(generated_out_of_order, key=lambda item: item.event_index))
        self.assertNotEqual(
            tuple(item.event_index for item in generated_out_of_order),
            tuple(item.event_index for item in canonical),
        )
        self.assertEqual(
            tuple(item.event_sha256 for item in reordered),
            tuple(item.event_sha256 for item in canonical),
        )
        self.assertEqual(_ordered_hash(reordered), _ordered_hash(canonical))


class Phase8BShadowCampaignActualRuntimeAntiLookaheadTests(unittest.TestCase):
    def test_actual_shared_runtime_volume_only_future_mutation_preserves_policy_prefix(self):
        events = tuple(iter_shadow_campaign_events(stop_index=48))
        last = events[-1]
        changed_last = replace(last, volume=last.volume + Decimal("1"))

        def stream(values):
            for event in values:
                yield event, synthetic_account_snapshot_for_event(event.event_index)

        changed = (*events[:-1], changed_last)
        comparison = compare_actual_runtime_streams(
            stream(events),
            stream(changed),
            repository_sha=TEST_REPOSITORY_SHA,
        )
        self.assertEqual(comparison["left_event_count"], 48)
        self.assertEqual(comparison["right_event_count"], 48)
        self.assertEqual(comparison["shared_event_count"], 48)
        self.assertEqual(comparison["first_event_divergence_index"], 47)
        self.assertIsNone(comparison["first_account_divergence_index"])
        self.assertIsNone(comparison["first_input_divergence_index"])
        self.assertIsNone(comparison["first_decision_divergence_index"])
        self.assertEqual(comparison["first_chain_divergence_index"], 47)
        self.assertTrue(comparison["zero_authority"])

    @unittest.skipUnless(
        RUN_FULL,
        "set RUN_SHADOW_CAMPAIGN_FULL=true for the exact full anti-lookahead matrix",
    )
    def test_full_25920_event_actual_runtime_anti_lookahead_matrix(self):
        results = _run_anti_lookahead_matrix(TEST_REPOSITORY_SHA)
        self.assertEqual(
            tuple(result["case"] for result in results),
            _ANTI_LOOKAHEAD_CASES,
        )
        self.assertEqual(
            passed_campaign_case_count(
                {"anti_lookahead_results": results},
                "anti_lookahead_results",
            ),
            6,
        )
        future_last = results[0]
        self.assertEqual(future_last["prefix_event_count"], 25_919)
        self.assertTrue(
            future_last["checks"][
                "expected_account_blockers_observed_in_effective_ranges"
            ]
        )
        truncation = next(
            result for result in results if result["case"] == "truncation_prefix"
        )
        self.assertTrue(truncation["checks"]["full_stream_has_exact_campaign"])
        self.assertTrue(truncation["checks"]["truncated_stream_has_exact_prefix"])


if __name__ == "__main__":
    unittest.main()
