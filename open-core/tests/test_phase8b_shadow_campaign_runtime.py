from __future__ import annotations

import socket
import unittest
from dataclasses import replace
from unittest.mock import patch

from secure_eval_wrapper.live.shadow_campaign_accounts import (
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE,
    synthetic_account_snapshot_for_event,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    FULL_90D_CAMPAIGN_SPEC,
    iter_shadow_campaign_events,
)
from secure_eval_wrapper.live.shadow_campaign_models import (
    ShadowCampaignSpec,
    synthetic_timeline_snapshot_id,
)
from secure_eval_wrapper.live.shadow_campaign_runtime import (
    ShadowCampaignRuntime,
    campaign_policy_chain_seed,
    campaign_policy_chain_sha256,
    campaign_policy_chain_step,
    campaign_policy_decision_sha256,
    campaign_policy_hash_projection,
    campaign_policy_input_sha256,
    campaign_policy_summary_sha256,
    campaign_scenario_for_event,
    derive_shadow_campaign_run_id,
)
from secure_eval_wrapper.live.shadow_repository import (
    MemoryShadowRepository,
    ShadowMemoryStore,
)
from secure_eval_wrapper.live.shadow_runtime import (
    GeneratedShadowScenarioSpec,
    ShadowAuthorityError,
)
from phase8b_shadow_test_support import TEST_REPOSITORY_SHA, runtime


EVENT_COUNT = 12


def _small_spec() -> ShadowCampaignSpec:
    canonical = FULL_90D_CAMPAIGN_SPEC
    segment = replace(
        canonical.segments[0],
        segment_id="runtime-test-segment",
        event_count=EVENT_COUNT,
    )
    return ShadowCampaignSpec(
        campaign_id="phase8b-shadow-runtime-test-v1",
        campaign_version=canonical.campaign_version,
        corpus_generator_version=canonical.corpus_generator_version,
        corpus_generator_sha256=canonical.corpus_generator_sha256,
        instrument=canonical.instrument,
        instrument_type=canonical.instrument_type,
        timeframe=canonical.timeframe,
        start_at_utc=canonical.start_at_utc,
        event_count=EVENT_COUNT,
        events_per_segment=EVENT_COUNT,
        equivalent_duration_days=1,
        segments=(segment,),
        window_labels=("test-window",),
        window_event_counts=(EVENT_COUNT,),
    )



def _lineage_specs() -> tuple[ShadowCampaignSpec, ShadowCampaignSpec]:
    canonical = FULL_90D_CAMPAIGN_SPEC
    prefix_segment = replace(
        canonical.segments[0],
        segment_id="runtime-policy-prefix",
        event_count=4,
    )
    future_segment = replace(
        canonical.segments[1],
        segment_id="runtime-policy-future-a",
        start_event_index=4,
        event_count=4,
    )
    base = replace(
        canonical,
        campaign_id="phase8b-shadow-policy-lineage-a",
        campaign_version="policy-lineage-a",
        event_count=8,
        events_per_segment=4,
        equivalent_duration_days=1,
        segments=(prefix_segment, future_segment),
        window_labels=("prefix-a", "complete-a"),
        window_event_counts=(4, 8),
    )
    variant = replace(
        base,
        campaign_id="phase8b-shadow-policy-lineage-b",
        campaign_version="policy-lineage-b",
        segments=(
            prefix_segment,
            replace(
                future_segment,
                segment_id="runtime-policy-future-b",
                regime="runtime-future-relabel",
                seed=future_segment.seed + 10_003,
            ),
        ),
        window_labels=("prefix-b", "complete-b"),
    )
    return base, variant
class Phase8BShadowCampaignRuntimeTests(unittest.TestCase):
    def test_generated_input_is_expectation_free_hash_bound_and_exact_5m(self):
        spec = _small_spec()
        event = next(iter_shadow_campaign_events(spec, stop_index=1))
        account = synthetic_account_snapshot_for_event(event.event_index)
        scenario = campaign_scenario_for_event(event, account)
        self.assertIs(type(scenario), GeneratedShadowScenarioSpec)
        self.assertIn(f":account:{account.snapshot_sha256}", scenario.scenario_id)
        self.assertEqual(scenario.request_payload["timeframe"], "5m")
        self.assertEqual(
            scenario.request_payload["campaign_event_hash"], event.event_sha256
        )
        self.assertFalse(
            {
                "regime",
                "regime_label",
                "segment_label",
                "expected_result",
                "expected_blockers",
                "expected_shadow_intent_count",
            }
            & (
                set(scenario.account_payload)
                | set(scenario.market_payload)
                | set(scenario.request_payload)
            )
        )

        store = ShadowMemoryStore()
        campaign = ShadowCampaignRuntime(
            MemoryShadowRepository(store), TEST_REPOSITORY_SHA, spec=spec
        )
        run_id = derive_shadow_campaign_run_id(
            campaign_id=spec.campaign_id,
            event_index=event.event_index,
            event_sha256=event.event_sha256,
            synthetic_account_snapshot_sha256=account.snapshot_sha256,
            repository_sha=TEST_REPOSITORY_SHA,
            campaign_spec_sha256=spec.spec_sha256,
        )
        self.assertEqual(
            run_id,
            derive_shadow_campaign_run_id(
                campaign_id=spec.campaign_id,
                event_index=event.event_index,
                event_sha256=event.event_sha256,
                synthetic_account_snapshot_sha256=account.snapshot_sha256,
                repository_sha=TEST_REPOSITORY_SHA,
                campaign_spec_sha256=spec.spec_sha256,
            ),
        )
        with self.assertRaises(ShadowAuthorityError):
            campaign._runtime.run_generated_fixture_event(
                scenario,
                campaign_event_hash="0" * 64,
                timeframe="5m",
                shadow_run_id=run_id,
            )
        with self.assertRaises(ShadowAuthorityError):
            campaign._runtime.run_generated_fixture_event(
                scenario,
                campaign_event_hash=event.event_sha256,
                timeframe="1m",
                shadow_run_id=run_id,
            )
        self.assertEqual(store.bundles, {})

    def test_full_small_campaign_uses_shared_runtime_without_mutating_timeline(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        timeline_hashes = tuple(
            snapshot.snapshot_sha256
            for snapshot in FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
        )
        mapping_identity = id(store.bundles)
        with patch.object(
            socket, "socket", side_effect=AssertionError("socket forbidden")
        ):
            result = campaign.run()
        self.assertTrue(result.complete)
        self.assertEqual(result.processed_event_count, EVENT_COUNT)
        self.assertEqual(result.persisted_count, EVENT_COUNT)
        self.assertEqual(result.replay_count, 0)
        segment_counts = {
            segment_id: dict(counts)
            for segment_id, counts in result.segment_decision_counts.items()
        }
        self.assertEqual(set(segment_counts), {"runtime-test-segment"})
        self.assertEqual(
            segment_counts["runtime-test-segment"],
            {"accepted": result.accepted_decision_count, "blocked": result.blocked_decision_count},
        )
        self.assertEqual(repository.row_counts(), {"audit.run_manifests": EVENT_COUNT})
        self.assertEqual(id(store.bundles), mapping_identity)
        self.assertTrue(
            all(
                bundle["operation"] == "phase8b_shadow_assurance"
                for bundle in store.bundles.values()
            )
        )
        self.assertEqual(result.safety_facts.network_read_count, 0)
        self.assertEqual(result.safety_facts.network_write_count, 0)
        self.assertEqual(result.safety_facts.credential_read_count, 0)
        self.assertEqual(
            timeline_hashes,
            tuple(
                snapshot.snapshot_sha256
                for snapshot in FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
            ),
        )

    def test_policy_chain_binds_synthetic_account_snapshot_identity(self):
        spec = _small_spec()
        repository = MemoryShadowRepository(ShadowMemoryStore())
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        campaign.run(stop_index=1)
        event = next(iter_shadow_campaign_events(spec, stop_index=1))
        account = synthetic_account_snapshot_for_event(0)
        run_id = derive_shadow_campaign_run_id(
            campaign_id=spec.campaign_id,
            event_index=event.event_index,
            event_sha256=event.event_sha256,
            synthetic_account_snapshot_sha256=account.snapshot_sha256,
            repository_sha=TEST_REPOSITORY_SHA,
            campaign_spec_sha256=spec.spec_sha256,
        )
        bundle = repository.load_bundle(run_id)
        changed_name = f"{account.state_name}-same-runtime"
        changed = replace(
            account,
            snapshot_id=synthetic_timeline_snapshot_id(
                state_name=changed_name,
                effective_start_event_index=account.effective_start_event_index,
                effective_end_event_index=account.effective_end_event_index,
                runtime_payload=account.runtime_payload,
            ),
            state_name=changed_name,
        )
        self.assertEqual(
            account.runtime_payload_sha256, changed.runtime_payload_sha256
        )
        self.assertNotEqual(account.snapshot_sha256, changed.snapshot_sha256)
        changed_repository = MemoryShadowRepository(ShadowMemoryStore())
        ShadowCampaignRuntime(
            changed_repository,
            TEST_REPOSITORY_SHA,
            spec=spec,
            account_timeline=(
                changed,
                *FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[1:],
            ),
        ).run(stop_index=1)
        changed_run_id = derive_shadow_campaign_run_id(
            campaign_id=spec.campaign_id,
            event_index=event.event_index,
            event_sha256=event.event_sha256,
            synthetic_account_snapshot_sha256=changed.snapshot_sha256,
            repository_sha=TEST_REPOSITORY_SHA,
            campaign_spec_sha256=spec.spec_sha256,
        )
        changed_bundle = changed_repository.load_bundle(changed_run_id)
        projection = campaign_policy_hash_projection(event, account, bundle)
        changed_projection = campaign_policy_hash_projection(
            event, changed, changed_bundle
        )
        self.assertEqual(projection, changed_projection)
        self.assertNotEqual(
            campaign_policy_chain_step(
                prior_chain_sha256=campaign_policy_chain_seed(),
                event=event,
                account=account,
                projection=projection,
                bundle=bundle,
            ),
            campaign_policy_chain_step(
                prior_chain_sha256=campaign_policy_chain_seed(),
                event=event,
                account=changed,
                projection=changed_projection,
                bundle=changed_bundle,
            ),
        )

    def test_policy_chain_ignores_lineage_while_authority_chain_binds_it(self):
        spec_a, spec_b = _lineage_specs()
        repository_a = MemoryShadowRepository(ShadowMemoryStore())
        repository_b = MemoryShadowRepository(ShadowMemoryStore())
        result_a = ShadowCampaignRuntime(
            repository_a,
            TEST_REPOSITORY_SHA,
            spec=spec_a,
        ).run(stop_index=4)
        result_b = ShadowCampaignRuntime(
            repository_b,
            TEST_REPOSITORY_SHA,
            spec=spec_b,
        ).run(stop_index=4)

        self.assertFalse(result_a.complete)
        self.assertFalse(result_b.complete)
        self.assertEqual(
            result_a.event_sequence_sha256,
            result_b.event_sequence_sha256,
        )
        self.assertNotEqual(
            dict(result_a.segment_hashes),
            dict(result_b.segment_hashes),
        )
        self.assertNotEqual(
            result_a.final_decision_chain_sha256,
            result_b.final_decision_chain_sha256,
        )

        chain_a = campaign_policy_chain_seed()
        chain_b = campaign_policy_chain_seed()
        events_a = tuple(iter_shadow_campaign_events(spec_a, stop_index=4))
        events_b = tuple(iter_shadow_campaign_events(spec_b, stop_index=4))
        for event_a, event_b in zip(events_a, events_b):
            self.assertEqual(event_a.event_id, event_b.event_id)
            self.assertEqual(event_a.event_sha256, event_b.event_sha256)
            account = synthetic_account_snapshot_for_event(event_a.event_index)
            run_id_a = derive_shadow_campaign_run_id(
                campaign_id=spec_a.campaign_id,
                event_index=event_a.event_index,
                event_sha256=event_a.event_sha256,
                synthetic_account_snapshot_sha256=account.snapshot_sha256,
                repository_sha=TEST_REPOSITORY_SHA,
                campaign_spec_sha256=spec_a.spec_sha256,
            )
            run_id_b = derive_shadow_campaign_run_id(
                campaign_id=spec_b.campaign_id,
                event_index=event_b.event_index,
                event_sha256=event_b.event_sha256,
                synthetic_account_snapshot_sha256=account.snapshot_sha256,
                repository_sha=TEST_REPOSITORY_SHA,
                campaign_spec_sha256=spec_b.spec_sha256,
            )
            self.assertNotEqual(run_id_a, run_id_b)
            bundle_a = repository_a.load_bundle(run_id_a)
            bundle_b = repository_b.load_bundle(run_id_b)
            self.assertNotEqual(
                bundle_a["decision"]["decision_hash"],
                bundle_b["decision"]["decision_hash"],
            )

            projection_a = campaign_policy_hash_projection(
                event_a,
                account,
                bundle_a,
            )
            projection_b = campaign_policy_hash_projection(
                event_b,
                account,
                bundle_b,
            )
            self.assertEqual(dict(projection_a), dict(projection_b))
            self.assertEqual(
                projection_a["policy_input_sha256"],
                campaign_policy_input_sha256(event_a, account),
            )
            self.assertEqual(
                projection_a["policy_decision_sha256"],
                campaign_policy_decision_sha256(
                    projection_a["policy_input_sha256"],
                    bundle_a,
                ),
            )
            self.assertEqual(
                projection_a["policy_summary_sha256"],
                campaign_policy_summary_sha256(
                    projection_a["policy_input_sha256"],
                    projection_a["policy_decision_sha256"],
                    bundle_a,
                ),
            )

            next_chain_a = campaign_policy_chain_step(
                prior_chain_sha256=chain_a,
                event=event_a,
                account=account,
                projection=projection_a,
                bundle=bundle_a,
            )
            next_chain_b = campaign_policy_chain_step(
                prior_chain_sha256=chain_b,
                event=event_b,
                account=account,
                projection=projection_b,
                bundle=bundle_b,
            )
            self.assertEqual(
                next_chain_a,
                campaign_policy_chain_sha256(
                    prior_chain_sha256=chain_a,
                    event=event_a,
                    account=account,
                    bundle=bundle_a,
                ),
            )
            self.assertEqual(next_chain_a, next_chain_b)
            if event_a.event_index == 0:
                tampered_projection = dict(projection_a)
                tampered_projection["accepted"] = not projection_a["accepted"]
                with self.assertRaisesRegex(ValueError, "not canonical"):
                    campaign_policy_chain_step(
                        prior_chain_sha256=chain_a,
                        event=event_a,
                        account=account,
                        projection=tampered_projection,
                        bundle=bundle_a,
                    )
            chain_a = next_chain_a
            chain_b = next_chain_b

        self.assertEqual(chain_a, chain_b)
        self.assertNotEqual(chain_a, result_a.final_decision_chain_sha256)
        self.assertNotEqual(chain_b, result_b.final_decision_chain_sha256)
    def test_dangerous_dependency_and_canonical_id_conflict_fail_before_iteration(self):
        spec = _small_spec()
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_runtime.iter_shadow_campaign_events",
            side_effect=AssertionError("corpus must not be initialized"),
        ):
            with self.assertRaises(ShadowAuthorityError):
                ShadowCampaignRuntime(object(), TEST_REPOSITORY_SHA, spec=spec)

        conflicting = replace(
            spec, campaign_id=FULL_90D_CAMPAIGN_SPEC.campaign_id
        )
        campaign = ShadowCampaignRuntime(
            MemoryShadowRepository(), TEST_REPOSITORY_SHA, spec=conflicting
        )
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_runtime.iter_shadow_campaign_events",
            side_effect=AssertionError("corpus must not be initialized"),
        ):
            with self.assertRaisesRegex(ValueError, "conflicts"):
                campaign.run()

    def test_canonical_campaign_rejects_a_mutated_first_claim_timeline(self):
        first = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[0]
        mutated = (
            replace(
                first,
                expected_account_blockers=("mutated_canonical_expectation",),
            ),
            *FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[1:],
        )
        with self.assertRaisesRegex(ValueError, "canonical synthetic account"):
            ShadowCampaignRuntime(
                MemoryShadowRepository(),
                TEST_REPOSITORY_SHA,
                spec=FULL_90D_CAMPAIGN_SPEC,
                account_timeline=mutated,
            )

    def test_repository_sha_subclasses_are_rejected_at_public_boundaries(self):
        class EvilSha(str):
            comparisons = 0

            def __eq__(self, other):
                EvilSha.comparisons += 1
                raise AssertionError("forbidden repository SHA comparison executed")

            def __hash__(self):
                EvilSha.comparisons += 1
                raise AssertionError("forbidden repository SHA hash executed")

        hostile = EvilSha(TEST_REPOSITORY_SHA)
        spec = _small_spec()
        event = next(iter_shadow_campaign_events(spec, stop_index=1))
        account = synthetic_account_snapshot_for_event(event.event_index)
        with self.assertRaises(TypeError):
            derive_shadow_campaign_run_id(
                campaign_id=spec.campaign_id,
                event_index=event.event_index,
                event_sha256=event.event_sha256,
                synthetic_account_snapshot_sha256=account.snapshot_sha256,
                repository_sha=hostile,
                campaign_spec_sha256=spec.spec_sha256,
            )
        with self.assertRaises(TypeError):
            ShadowCampaignRuntime(
                MemoryShadowRepository(),
                hostile,
                spec=spec,
            )
        valid_campaign = ShadowCampaignRuntime(
            MemoryShadowRepository(), TEST_REPOSITORY_SHA, spec=spec
        )
        result = valid_campaign.run(stop_index=0)
        progress = valid_campaign.inspect()
        for value in (result, progress):
            with self.subTest(value_type=type(value).__name__), self.assertRaises(
                TypeError
            ):
                replace(value, repository_sha=hostile)
        self.assertEqual(EvilSha.comparisons, 0)

    def test_crash_point_subclass_is_rejected_before_comparison(self):
        class EvilCrashPoint(str):
            comparisons = 0

            def __eq__(self, other):
                EvilCrashPoint.comparisons += 1
                raise AssertionError("forbidden crash-point comparison executed")

        campaign = ShadowCampaignRuntime(
            MemoryShadowRepository(),
            TEST_REPOSITORY_SHA,
            spec=_small_spec(),
        )
        with self.assertRaises(ValueError):
            campaign.run(stop_index=0, crash_at=EvilCrashPoint("before_first_event"))
        self.assertEqual(EvilCrashPoint.comparisons, 0)

    def test_legacy_fixture_hashes_are_unchanged(self):
        summary = runtime().run_fixture("clean_flat_account")
        self.assertEqual(
            summary.input_hash,
            "4582a068559a0df34d6d17749af97835cd6508a1a55e60607b3fd5559760f7de",
        )
        self.assertEqual(
            summary.decision_hash,
            "f4d621b7e2bd0ac67e889daec2bd7e2e80f25ebdc3945f9cc4500fba1c208188",
        )
        self.assertEqual(
            summary.summary_hash,
            "aa75096f4d7553698108d8f6685360c704242a670a10c6f8ace45575c5177f4e",
        )


if __name__ == "__main__":
    unittest.main()
