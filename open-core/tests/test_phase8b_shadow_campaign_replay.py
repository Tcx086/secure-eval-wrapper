from __future__ import annotations

import unittest
from decimal import Decimal
from dataclasses import replace
from unittest.mock import patch

from secure_eval_wrapper.live.shadow_campaign_accounts import (
    synthetic_account_snapshot_for_event,
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    FULL_90D_CAMPAIGN_SPEC,
    iter_shadow_campaign_events,
)
from secure_eval_wrapper.live.shadow_campaign_models import (
    ShadowCampaignSpec,
    SyntheticAccountTimelineSnapshot,
    campaign_event_id,
    synthetic_timeline_snapshot_id,
)
from secure_eval_wrapper.live.shadow_campaign_runtime import (
    ShadowCampaignRuntime,
    ShadowCampaignSpecConflict,
    campaign_scenario_for_event,
    derive_shadow_campaign_run_id,
)
from secure_eval_wrapper.live.shadow_repository import (
    MemoryShadowRepository,
    ShadowCampaignPersistenceConflict,
    ShadowMemoryStore,
    ShadowPersistenceConflict,
)
from secure_eval_wrapper.live.shadow_runtime import GeneratedShadowScenarioSpec
from phase8b_shadow_test_support import TEST_REPOSITORY_SHA


EVENT_COUNT = 12


def _small_spec() -> ShadowCampaignSpec:
    canonical = FULL_90D_CAMPAIGN_SPEC
    segment = replace(
        canonical.segments[0],
        segment_id="replay-test-segment",
        event_count=EVENT_COUNT,
    )
    return ShadowCampaignSpec(
        campaign_id="phase8b-shadow-replay-test-v1",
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


def _context(spec: ShadowCampaignSpec, event_index: int = 0):
    event = next(
        iter_shadow_campaign_events(
            spec, start_index=event_index, stop_index=event_index + 1
        )
    )
    account = synthetic_account_snapshot_for_event(event_index)
    run_id = derive_shadow_campaign_run_id(
        campaign_id=spec.campaign_id,
        event_index=event_index,
        event_sha256=event.event_sha256,
        synthetic_account_snapshot_sha256=account.snapshot_sha256,
        repository_sha=TEST_REPOSITORY_SHA,
        campaign_spec_sha256=spec.spec_sha256,
    )
    return event, account, run_id


def _split_account_timeline(
    *, mutate_after_event: int | None = None
) -> tuple[SyntheticAccountTimelineSnapshot, ...]:
    first = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[0]
    split_index = 6
    prefix_payload = dict(first.runtime_payload)
    suffix_payload = dict(first.runtime_payload)
    if mutate_after_event is not None:
        if mutate_after_event != split_index:
            raise AssertionError("test timeline mutation index is fixed")
        suffix_payload["reserved_notional"] = Decimal("1")

    def snapshot(
        start: int, stop: int, payload: dict[str, object]
    ) -> SyntheticAccountTimelineSnapshot:
        snapshot_id = synthetic_timeline_snapshot_id(
            state_name=first.state_name,
            effective_start_event_index=start,
            effective_end_event_index=stop,
            runtime_payload=payload,
        )
        return replace(
            first,
            snapshot_id=snapshot_id,
            effective_start_event_index=start,
            effective_end_event_index=stop,
            runtime_payload=payload,
        )

    return (
        snapshot(0, split_index, prefix_payload),
        snapshot(
            split_index,
            first.effective_end_event_index,
            suffix_payload,
        ),
        *FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[1:],
    )


class Phase8BShadowCampaignReplayTests(unittest.TestCase):
    def test_replay_uses_persisted_bundle_summary_and_creates_no_rows(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        first = campaign.run()
        row_ids = frozenset(store.bundles)
        mapping_identity = id(store.bundles)
        second = campaign.replay()
        self.assertTrue(second.complete)
        self.assertEqual(second.persisted_count, 0)
        self.assertEqual(second.replay_count, EVENT_COUNT)
        self.assertEqual(frozenset(store.bundles), row_ids)
        self.assertEqual(id(store.bundles), mapping_identity)
        self.assertEqual(
            second.event_sequence_sha256, first.event_sequence_sha256
        )
        self.assertEqual(
            second.final_decision_chain_sha256,
            first.final_decision_chain_sha256,
        )
        self.assertEqual(
            second.campaign_result_sha256, first.campaign_result_sha256
        )

        event, account, run_id = _context(spec)
        canonical = repository.load_bundle(run_id)
        replay_summary = campaign._runtime.run_generated_fixture_event(
            campaign_scenario_for_event(event, account),
            campaign_event_hash=event.event_sha256,
            timeframe=event.timeframe,
            shadow_run_id=run_id,
        )
        self.assertTrue(replay_summary.replayed)
        self.assertNotEqual(
            replay_summary.summary_hash,
            canonical["summary"]["summary_hash"],
        )
        third = campaign.replay()
        self.assertEqual(
            third.final_decision_chain_sha256,
            first.final_decision_chain_sha256,
        )
        self.assertEqual(len(store.bundles), EVENT_COUNT)
        self.assertTrue(campaign.inspect().complete)

    def test_same_run_id_with_different_generated_input_is_a_conflict(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        campaign.run()
        event, account, run_id = _context(spec)
        original = repository.load_bundle(run_id)
        scenario = campaign_scenario_for_event(event, account)
        request = dict(scenario.request_payload)
        request["quantity"] = "0.0099"
        conflicting = GeneratedShadowScenarioSpec(
            scenario.scenario_id,
            scenario.category,
            scenario.account_payload,
            scenario.market_payload,
            request,
        )
        with self.assertRaises(ShadowPersistenceConflict):
            campaign._runtime.run_generated_fixture_event(
                conflicting,
                campaign_event_hash=event.event_sha256,
                timeframe=event.timeframe,
                shadow_run_id=run_id,
            )
        self.assertEqual(repository.load_bundle(run_id), original)
        self.assertEqual(len(store.bundles), EVENT_COUNT)

    def test_canonical_extra_event_authority_is_never_ignored(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        campaign.run()
        event, account, _ = _context(spec)
        extra_event = replace(
            event,
            event_index=99_999,
            event_id=campaign_event_id(event_index=99_999),
        )
        extra_run_id = derive_shadow_campaign_run_id(
            campaign_id=spec.campaign_id,
            event_index=extra_event.event_index,
            event_sha256=extra_event.event_sha256,
            synthetic_account_snapshot_sha256=account.snapshot_sha256,
            repository_sha=TEST_REPOSITORY_SHA,
            campaign_spec_sha256=spec.spec_sha256,
        )
        with repository.campaign_authority(spec.campaign_id):
            campaign._runtime.run_generated_fixture_event(
                campaign_scenario_for_event(extra_event, account),
                campaign_event_hash=extra_event.event_sha256,
                timeframe=extra_event.timeframe,
                shadow_run_id=extra_run_id,
            )
        self.assertEqual(len(store.bundles), EVENT_COUNT + 1)
        with self.assertRaises(ShadowCampaignSpecConflict):
            campaign.inspect()
        with self.assertRaises(ShadowCampaignSpecConflict):
            campaign.verify()

    def test_same_spec_rejects_changed_timeline_and_repository_at_divergence(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        baseline_runtime = ShadowCampaignRuntime(
            repository,
            TEST_REPOSITORY_SHA,
            spec=spec,
            account_timeline=_split_account_timeline(),
        )
        baseline_contexts = tuple(baseline_runtime._contexts(0, 7))
        baseline_runtime.run()
        row_ids = frozenset(store.bundles)

        changed_runtime = ShadowCampaignRuntime(
            MemoryShadowRepository(store),
            TEST_REPOSITORY_SHA,
            spec=spec,
            account_timeline=_split_account_timeline(
                mutate_after_event=6
            ),
        )
        changed_contexts = tuple(changed_runtime._contexts(0, 7))
        self.assertEqual(
            tuple(context.shadow_run_id for context in baseline_contexts[:6]),
            tuple(context.shadow_run_id for context in changed_contexts[:6]),
        )
        self.assertNotEqual(
            baseline_contexts[6].shadow_run_id,
            changed_contexts[6].shadow_run_id,
        )
        with self.assertRaises(ShadowCampaignSpecConflict):
            changed_runtime.run()
        self.assertEqual(frozenset(store.bundles), row_ids)
        self.assertNotIn(changed_contexts[6].shadow_run_id, store.bundles)

        changed_repository = ShadowCampaignRuntime(
            MemoryShadowRepository(store),
            "b" * 40,
            spec=spec,
            account_timeline=_split_account_timeline(),
        )
        with self.assertRaises(ShadowCampaignSpecConflict):
            changed_repository.run()
        self.assertEqual(frozenset(store.bundles), row_ids)

    def test_verify_reexecutes_and_rejects_self_consistent_tampering(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        baseline = campaign.run()
        event, account, run_id = _context(spec)
        canonical = repository.load_bundle(run_id)
        scenario = campaign_scenario_for_event(event, account)
        request = dict(scenario.request_payload)
        request["quantity"] = "0.0099"
        conflicting = GeneratedShadowScenarioSpec(
            scenario.scenario_id,
            scenario.category,
            scenario.account_payload,
            scenario.market_payload,
            request,
        )

        isolated_repository = MemoryShadowRepository()
        isolated_campaign = ShadowCampaignRuntime(
            isolated_repository, TEST_REPOSITORY_SHA, spec=spec
        )
        with isolated_repository.campaign_authority(spec.campaign_id):
            isolated_campaign._runtime.run_generated_fixture_event(
                conflicting,
                campaign_event_hash=event.event_sha256,
                timeframe=event.timeframe,
                shadow_run_id=run_id,
            )
        tampered = isolated_repository.load_bundle(run_id)
        self.assertIsNotNone(tampered)
        self.assertNotEqual(tampered["bundle_hash"], canonical["bundle_hash"])
        with store.lock:
            store.bundles[run_id] = tampered

        inspected = campaign.inspect()
        self.assertTrue(inspected.complete)
        self.assertNotEqual(
            inspected.decision_chain_sha256,
            baseline.final_decision_chain_sha256,
        )
        self.assertNotEqual(
            inspected.campaign_result_sha256, baseline.campaign_result_sha256
        )
        with self.assertRaises(ShadowPersistenceConflict):
            campaign.verify()

    def test_inflight_authority_conflict_preserves_six_commits_and_progress(self):
        spec = _small_spec()
        repository = MemoryShadowRepository(ShadowMemoryStore())
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        original = MemoryShadowRepository.persist_bundle
        calls = 0

        def conflict_on_seventh(instance, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 7:
                raise ShadowCampaignPersistenceConflict(
                    "injected public-safe logical authority conflict"
                )
            return original(instance, *args, **kwargs)

        with patch.object(
            MemoryShadowRepository,
            "persist_bundle",
            new=conflict_on_seventh,
        ):
            with self.assertRaises(ShadowCampaignSpecConflict) as raised:
                campaign.run()
        self.assertEqual(raised.exception.failure_stage, "event_execution")
        self.assertEqual(
            (
                raised.exception.progress["processed_event_count"],
                raised.exception.progress["committed_row_count"],
                raised.exception.progress["first_missing_index"],
            ),
            (6, 6, 6),
        )
        self.assertEqual(repository.row_counts()["audit.run_manifests"], 6)

    def test_same_campaign_id_different_spec_fails_before_event_generation(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        first_repository = MemoryShadowRepository(store)
        ShadowCampaignRuntime(
            first_repository, TEST_REPOSITORY_SHA, spec=spec
        ).run()
        changed_segment = replace(
            spec.segments[0], seed=spec.segments[0].seed + 1
        )
        conflicting_spec = replace(spec, segments=(changed_segment,))
        self.assertNotEqual(conflicting_spec.spec_sha256, spec.spec_sha256)

        fresh_process = ShadowCampaignRuntime(
            MemoryShadowRepository(store),
            TEST_REPOSITORY_SHA,
            spec=conflicting_spec,
        )
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_runtime.iter_shadow_campaign_events",
            side_effect=AssertionError("cross-spec guard must precede iteration"),
        ):
            with self.assertRaises(ShadowCampaignSpecConflict):
                fresh_process.run()
        self.assertEqual(len(store.bundles), EVENT_COUNT)
        self.assertEqual(
            first_repository.observed_campaign_spec_hashes(spec.campaign_id),
            frozenset({spec.spec_sha256}),
        )


if __name__ == "__main__":
    unittest.main()
