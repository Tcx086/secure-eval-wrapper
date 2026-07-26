from __future__ import annotations

import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch
from uuid import UUID

from secure_eval_wrapper.live.shadow_bundle import ShadowBundleValidationError
from secure_eval_wrapper.live.shadow_campaign_accounts import (
    synthetic_account_snapshot_for_event,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    FULL_90D_CAMPAIGN_SPEC,
    iter_shadow_campaign_events,
)
from secure_eval_wrapper.live.shadow_campaign_models import ShadowCampaignSpec
from secure_eval_wrapper.live.shadow_campaign_runtime import (
    CAMPAIGN_CRASH_POINTS,
    ShadowCampaignInjectedCrash,
    ShadowCampaignOperationFailure,
    ShadowCampaignRuntime,
    derive_shadow_campaign_run_id,
)
from secure_eval_wrapper.live.shadow_repository import (
    MemoryShadowRepository,
    ShadowMemoryStore,
    ShadowPostCommitCrash,
)
from secure_eval_wrapper.live.shadow_campaign_verifier import (
    _run_corruption_rejection,
)
from secure_eval_wrapper.live.shadow_runtime import RUNTIME_CRASH_POINTS
from phase8b_shadow_test_support import TEST_REPOSITORY_SHA


EVENT_COUNT = 12


def _small_spec() -> ShadowCampaignSpec:
    canonical = FULL_90D_CAMPAIGN_SPEC
    segment = replace(
        canonical.segments[0],
        segment_id="restart-test-segment",
        event_count=EVENT_COUNT,
    )
    return ShadowCampaignSpec(
        campaign_id="phase8b-shadow-restart-test-v1",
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


def _run_id(spec: ShadowCampaignSpec, event_index: int):
    event = next(
        iter_shadow_campaign_events(
            spec, start_index=event_index, stop_index=event_index + 1
        )
    )
    account = synthetic_account_snapshot_for_event(event_index)
    return derive_shadow_campaign_run_id(
        campaign_id=spec.campaign_id,
        event_index=event_index,
        event_sha256=event.event_sha256,
        synthetic_account_snapshot_sha256=account.snapshot_sha256,
        repository_sha=TEST_REPOSITORY_SHA,
        campaign_spec_sha256=spec.spec_sha256,
    )


def _fresh_restart_repository(source: MemoryShadowRepository) -> MemoryShadowRepository:
    with source.store.lock:
        bundles = deepcopy(source.store.bundles)
    restarted = MemoryShadowRepository(ShadowMemoryStore(bundles=bundles))
    with restarted.store.lock:
        if restarted.store.campaign_spec_bindings or restarted.store.campaign_locks:
            raise AssertionError("restart repository copied mutable authority caches")
        if any(
            restarted.store.bundles[run_id] is source.store.bundles[run_id]
            for run_id in bundles
        ):
            raise AssertionError("restart repository shares mutable bundle objects")
    return restarted


class Phase8BShadowCampaignRestartTests(unittest.TestCase):
    def test_campaign_postcommit_crash_resumes_from_first_uncommitted_event(self):
        self.assertEqual(len(CAMPAIGN_CRASH_POINTS), 10)
        self.assertEqual(len(RUNTIME_CRASH_POINTS), 9)
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        with self.assertRaises(ShadowCampaignInjectedCrash) as caught:
            campaign.run(
                crash_at="after_event_bundle_commit", crash_event_index=4
            )
        self.assertEqual(caught.exception.progress["committed_row_count"], 5)
        self.assertEqual(caught.exception.progress["first_missing_index"], 5)
        self.assertEqual(repository.row_counts()["audit.run_manifests"], 5)

        restarted_repository = _fresh_restart_repository(repository)
        restarted = ShadowCampaignRuntime(
            restarted_repository, TEST_REPOSITORY_SHA, spec=spec
        )
        self.assertIsNot(restarted_repository.store, store)
        progress = restarted.inspect()
        self.assertEqual(progress.completed_prefix_count, 5)
        self.assertEqual(progress.first_missing_index, 5)
        resumed = restarted.resume()
        self.assertTrue(resumed.complete)
        self.assertEqual(resumed.persisted_count, 7)
        self.assertEqual(resumed.replay_count, 0)
        self.assertEqual(len(restarted_repository.store.bundles), EVENT_COUNT)
        self.assertEqual(len(store.bundles), 5)

        clean = ShadowCampaignRuntime(
            MemoryShadowRepository(), TEST_REPOSITORY_SHA, spec=spec
        ).run()
        self.assertEqual(
            resumed.final_decision_chain_sha256,
            clean.final_decision_chain_sha256,
        )
        self.assertEqual(
            resumed.campaign_result_sha256, clean.campaign_result_sha256
        )

    def test_existing_runtime_postcommit_crash_remains_resumable(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        with self.assertRaises(ShadowPostCommitCrash):
            campaign.run(
                crash_at="after_transaction_commit_before_response",
                crash_event_index=4,
            )
        self.assertEqual(len(store.bundles), 5)
        restarted_repository = _fresh_restart_repository(repository)
        restarted = ShadowCampaignRuntime(
            restarted_repository, TEST_REPOSITORY_SHA, spec=spec
        )
        self.assertEqual(restarted.inspect().first_missing_index, 5)
        self.assertTrue(restarted.resume().complete)
        self.assertEqual(len(restarted_repository.store.bundles), EVENT_COUNT)
        self.assertEqual(len(store.bundles), 5)

    def test_sparse_gap_resumes_from_earliest_gap_without_duplicate_rows(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        baseline = campaign.run()
        missing_id = _run_id(spec, 3)
        with store.lock:
            del store.bundles[missing_id]
        restarted_repository = _fresh_restart_repository(repository)
        restarted = ShadowCampaignRuntime(
            restarted_repository, TEST_REPOSITORY_SHA, spec=spec
        )
        progress = restarted.inspect()
        self.assertEqual(progress.first_missing_index, 3)
        self.assertEqual(progress.completed_prefix_count, 3)
        self.assertEqual(progress.missing_event_count, 1)

        resumed = restarted.resume()
        self.assertTrue(resumed.complete)
        self.assertEqual(resumed.persisted_count, 1)
        self.assertEqual(resumed.replay_count, EVENT_COUNT - 4)
        self.assertEqual(len(restarted_repository.store.bundles), EVENT_COUNT)
        self.assertEqual(len(store.bundles), EVENT_COUNT - 1)
        self.assertEqual(
            resumed.campaign_result_sha256, baseline.campaign_result_sha256
        )

    def test_sparse_gap_crash_reports_actual_repository_first_missing(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        campaign.run()
        with store.lock:
            del store.bundles[_run_id(spec, 3)]

        restarted_repository = _fresh_restart_repository(repository)
        restarted = ShadowCampaignRuntime(
            restarted_repository, TEST_REPOSITORY_SHA, spec=spec
        )
        with self.assertRaises(ShadowCampaignInjectedCrash) as caught:
            restarted.resume(
                crash_at="after_event_bundle_commit",
                crash_event_index=3,
            )
        self.assertEqual(caught.exception.progress["committed_row_count"], 1)
        self.assertEqual(caught.exception.progress["replay_count"], 0)
        self.assertIsNone(caught.exception.progress["first_missing_index"])
        self.assertEqual(len(restarted_repository.store.bundles), EVENT_COUNT)
        self.assertEqual(len(store.bundles), EVENT_COUNT - 1)

    def test_complete_run_rescans_and_rejects_midrun_corruption(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        original_load = repository.load_bundle
        corrupted_once = False

        def corrupt_after_load(shadow_run_id):
            nonlocal corrupted_once
            bundle = original_load(shadow_run_id)
            if bundle is not None and not corrupted_once:
                corrupted_once = True
                with store.lock:
                    corrupted = dict(store.bundles[shadow_run_id])
                    corrupted["bundle_hash"] = "0" * 64
                    store.bundles[shadow_run_id] = corrupted
            return bundle

        with (
            patch.object(
                repository,
                "load_bundle",
                side_effect=corrupt_after_load,
            ),
            self.assertRaises(ShadowCampaignOperationFailure) as caught,
        ):
            campaign.run()
        self.assertEqual(
            caught.exception.failure_stage,
            "final_repository_validation",
        )
        self.assertEqual(len(store.bundles), EVENT_COUNT)

    def test_corruption_fails_closed_without_repair_or_aggregate_row(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        campaign.run()
        corrupt_id = _run_id(spec, 4)
        with store.lock:
            corrupted = dict(store.bundles[corrupt_id])
            corrupted["bundle_hash"] = "0" * 64
            store.bundles[corrupt_id] = corrupted
        row_count = repository.row_counts()["audit.run_manifests"]
        with self.assertRaises(ShadowCampaignOperationFailure) as inspect_failure:
            campaign.inspect()
        with self.assertRaises(ShadowCampaignOperationFailure) as resume_failure:
            campaign.resume()
        for failure in (inspect_failure.exception, resume_failure.exception):
            self.assertEqual(failure.failure_stage, "repository_validation")
            self.assertEqual(failure.progress["first_missing_index"], 4)
            self.assertEqual(failure.progress["processed_event_count"], 0)
            self.assertEqual(failure.progress["committed_row_count"], 0)
            self.assertEqual(failure.progress["replay_count"], 0)
            self.assertFalse(failure.progress["complete"])
        self.assertEqual(
            repository.row_counts()["audit.run_manifests"], row_count
        )
        self.assertEqual(store.bundles[corrupt_id]["bundle_hash"], "0" * 64)
        self.assertTrue(
            all(
                payload.get("operation") == "phase8b_shadow_assurance"
                for payload in store.bundles.values()
                if payload.get("status") == "complete"
            )
        )

    def test_verifier_rejects_corruption_with_exact_structured_progress(self):
        self.assertEqual(
            _run_corruption_rejection(TEST_REPOSITORY_SHA),
            1,
        )

    def test_row_key_corruption_is_structured_and_never_repaired(self):
        spec = _small_spec()
        store = ShadowMemoryStore()
        repository = MemoryShadowRepository(store)
        campaign = ShadowCampaignRuntime(
            repository, TEST_REPOSITORY_SHA, spec=spec
        )
        campaign.run()
        corrupt_id = _run_id(spec, 4)
        wrong_id = UUID("00000000-0000-5000-8000-00000000fffe")
        with store.lock:
            payload = store.bundles.pop(corrupt_id)
            store.bundles[wrong_id] = payload
        row_count = repository.row_counts()["audit.run_manifests"]

        with self.assertRaises(ShadowCampaignOperationFailure) as caught:
            campaign.inspect()

        failure = caught.exception
        self.assertEqual(failure.failure_stage, "repository_validation")
        self.assertEqual(failure.progress["first_missing_index"], 4)
        self.assertEqual(failure.progress["processed_event_count"], 0)
        self.assertEqual(failure.progress["committed_row_count"], 0)
        self.assertEqual(
            repository.row_counts()["audit.run_manifests"], row_count
        )
        self.assertNotIn(corrupt_id, store.bundles)
        self.assertIs(store.bundles[wrong_id], payload)


if __name__ == "__main__":
    unittest.main()
