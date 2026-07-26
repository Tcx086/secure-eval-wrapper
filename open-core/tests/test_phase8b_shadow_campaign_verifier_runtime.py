from __future__ import annotations

import unittest
from dataclasses import replace

from secure_eval_wrapper.live.shadow_campaign_accounts import (
    synthetic_account_snapshot_for_event,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    iter_shadow_campaign_events,
)
from secure_eval_wrapper.live.shadow_campaign_verifier_runtime import (
    compare_actual_runtime_streams,
    execute_actual_same_run_id_conflict,
    execute_actual_runtime_sequence,
    persist_actual_runtime_partition,
)
from secure_eval_wrapper.live.shadow_repository import MemoryShadowRepository

from phase8b_shadow_test_support import TEST_REPOSITORY_SHA


class Phase8BShadowCampaignVerifierRuntimeTests(unittest.TestCase):
    def test_event_mutation_uses_real_persisted_decisions_and_diverges_at_suffix(self):
        events = tuple(iter_shadow_campaign_events(stop_index=6))
        accounts = tuple(
            synthetic_account_snapshot_for_event(event.event_index)
            for event in events
        )
        baseline = execute_actual_runtime_sequence(
            events, accounts, repository_sha=TEST_REPOSITORY_SHA
        )
        changed_ask = events[3].ask_price + events[3].tick_size
        changed = replace(
            events[3],
            ask_price=changed_ask,
            limit_price=(changed_ask if events[3].direction == "long" else events[3].limit_price),
        )
        mutated_events = (*events[:3], changed, *events[4:])
        mutated = execute_actual_runtime_sequence(
            mutated_events, accounts, repository_sha=TEST_REPOSITORY_SHA
        )

        self.assertEqual(baseline.row_count, 6)
        self.assertEqual(mutated.row_count, 6)
        self.assertEqual(baseline.event_sha256s[:3], mutated.event_sha256s[:3])
        self.assertEqual(baseline.input_sha256s[:3], mutated.input_sha256s[:3])
        self.assertEqual(baseline.decision_sha256s[:3], mutated.decision_sha256s[:3])
        self.assertEqual(baseline.chain_sha256s[:3], mutated.chain_sha256s[:3])
        self.assertNotEqual(baseline.event_sha256s[3], mutated.event_sha256s[3])
        self.assertNotEqual(baseline.input_sha256s[3], mutated.input_sha256s[3])
        self.assertNotEqual(baseline.decision_sha256s[3], mutated.decision_sha256s[3])
        self.assertTrue(
            all(
                left != right
                for left, right in zip(
                    baseline.chain_sha256s[3:], mutated.chain_sha256s[3:]
                )
            )
        )
        self.assertFalse(any(baseline.zero_authority_facts.values()))
        self.assertFalse(any(mutated.zero_authority_facts.values()))

    def test_expected_metadata_cannot_change_actual_runtime_bundle(self):
        event = next(iter_shadow_campaign_events(stop_index=1))
        snapshot = synthetic_account_snapshot_for_event(event.event_index)
        changed_expectation = replace(
            snapshot, expected_account_blockers=("expected_only",)
        )
        self.assertEqual(snapshot.snapshot_sha256, changed_expectation.snapshot_sha256)
        baseline = execute_actual_runtime_sequence(
            (event,), (snapshot,), repository_sha=TEST_REPOSITORY_SHA
        )
        mutated = execute_actual_runtime_sequence(
            (event,), (changed_expectation,), repository_sha=TEST_REPOSITORY_SHA
        )
        self.assertEqual(baseline.event_sha256s, mutated.event_sha256s)
        self.assertEqual(baseline.account_sha256s, mutated.account_sha256s)
        self.assertEqual(baseline.input_sha256s, mutated.input_sha256s)
        self.assertEqual(baseline.decision_sha256s, mutated.decision_sha256s)
        self.assertEqual(baseline.summary_sha256s, mutated.summary_sha256s)
        self.assertEqual(baseline.bundle_sha256s, mutated.bundle_sha256s)
        self.assertEqual(baseline.chain_sha256s, mutated.chain_sha256s)

    def test_repository_sha_subclasses_are_rejected_before_input_traversal(self):
        class EvilSha(str):
            callbacks = 0

            def __eq__(self, other):
                EvilSha.callbacks += 1
                raise AssertionError("forbidden repository SHA comparison executed")

        hostile = EvilSha(TEST_REPOSITORY_SHA)
        calls = (
            lambda: execute_actual_runtime_sequence((), (), repository_sha=hostile),
            lambda: compare_actual_runtime_streams((), (), repository_sha=hostile),
            lambda: persist_actual_runtime_partition(
                MemoryShadowRepository(), (), (), repository_sha=hostile
            ),
            lambda: execute_actual_same_run_id_conflict(
                None,
                None,
                None,
                None,
                repository_sha=hostile,
            ),
        )
        for call in calls:
            with self.subTest(call=call), self.assertRaises(TypeError):
                call()
        self.assertEqual(EvilSha.callbacks, 0)


if __name__ == "__main__":
    unittest.main()
