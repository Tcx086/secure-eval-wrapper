from __future__ import annotations

from collections.abc import Mapping
import unittest
from pathlib import Path

from secure_eval_wrapper.live.shadow_campaign_corpus import (
    GENERATOR_IMPLEMENTATION_HASH,
    FULL_90D_CAMPAIGN_SPEC,
    SHADOW_CAMPAIGN_GENERATOR_SHA256,
    calculate_shadow_campaign_corpus_hashes,
)
from secure_eval_wrapper.live.shadow_campaign_expected_hashes import (
    EXPECTED_COMPACT_CORPUS_RESULT_SHA256,
    EXPECTED_COMPACT_EVENT_COUNT,
    EXPECTED_COMPACT_EVENT_SEQUENCE_SHA256,
    EXPECTED_FULL_HASH_MANIFEST_SHA256,
    EXPECTED_FULL_SEGMENT_HASHES,
    EXPECTED_FULL_WINDOW_HASHES,
    EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256,
    EXPECTED_GENERATOR_SOURCE_SHA256S,
    EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
    calculate_generator_source_sha256s,
    normalized_source_sha256,
    validate_expected_corpus_results,
    validate_expected_hash_manifest,
    validate_generator_source_implementation,
)
from secure_eval_wrapper.live.shadow_campaign_models import (
    campaign_event_id,
    synthetic_timeline_snapshot_id,
)



class Phase8BShadowCampaignManifestTests(unittest.TestCase):
    def test_committed_manifest_has_exact_required_cardinalities_and_compact_hashes(self):
        self.assertEqual(len(EXPECTED_FULL_SEGMENT_HASHES), 12)
        self.assertEqual(tuple(EXPECTED_FULL_WINDOW_HASHES), ("1d", "7d", "30d", "90d"))
        self.assertEqual(EXPECTED_COMPACT_EVENT_COUNT, 1_440)
        self.assertEqual(
            EXPECTED_COMPACT_EVENT_SEQUENCE_SHA256,
            "c55054bdd7d604273f1dcdc09b6e56a9219cce16a13266d39585632266392c59",
        )
        self.assertEqual(
            EXPECTED_COMPACT_CORPUS_RESULT_SHA256,
            "466933e0cff98515fa94042b94c254e778630a9457b9b2986dd250cb0e2a3b96",
        )
        self.assertEqual(
            validate_expected_hash_manifest(), EXPECTED_FULL_HASH_MANIFEST_SHA256
        )

    def test_real_normalized_source_hash_matches_the_committed_implementation(self):
        self.assertEqual(
            dict(calculate_generator_source_sha256s()),
            dict(EXPECTED_GENERATOR_SOURCE_SHA256S),
        )
        self.assertEqual(
            validate_generator_source_implementation(),
            EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256,
        )
        self.assertEqual(
            GENERATOR_IMPLEMENTATION_HASH,
            EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256,
        )
        self.assertNotEqual(
            GENERATOR_IMPLEMENTATION_HASH, SHADOW_CAMPAIGN_GENERATOR_SHA256
        )

    def test_source_normalization_is_cross_platform_and_mutation_sensitive(self):
        lf = b"alpha = 1\nbeta = 2\n"
        self.assertEqual(normalized_source_sha256(lf), normalized_source_sha256(lf.replace(b"\n", b"\r\n")))
        self.assertEqual(normalized_source_sha256(lf), normalized_source_sha256(b"\xef\xbb\xbf" + lf))
        self.assertNotEqual(normalized_source_sha256(lf), normalized_source_sha256(lf.replace(b"2", b"3")))

    def test_compact_execution_matches_committed_hashes(self):
        compact = calculate_shadow_campaign_corpus_hashes(event_limit=1_440)
        self.assertEqual(compact.event_count, EXPECTED_COMPACT_EVENT_COUNT)
        self.assertEqual(
            compact.event_sequence_sha256, EXPECTED_COMPACT_EVENT_SEQUENCE_SHA256
        )
        self.assertEqual(
            compact.campaign_result_sha256, EXPECTED_COMPACT_CORPUS_RESULT_SHA256
        )
        self.assertEqual(FULL_90D_CAMPAIGN_SPEC.event_count, 25_920)
        self.assertEqual(
            EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
            "6984f7a02e809aa13e2a3c2b733d111aa6a86babaa9786012637db428b6c3a16",
        )
    def test_identity_helpers_reject_subclasses_before_running_overrides(self):
        class EvilInt(int):
            comparisons = 0

            def __lt__(self, other):
                EvilInt.comparisons += 1
                raise AssertionError("forbidden integer comparison executed")

        with self.assertRaises(ValueError):
            campaign_event_id(event_index=EvilInt(1))
        self.assertEqual(EvilInt.comparisons, 0)

        class EvilText(str):
            strips = 0

            def strip(self, *args, **kwargs):
                EvilText.strips += 1
                raise AssertionError("forbidden text method executed")

        with self.assertRaises(ValueError):
            synthetic_timeline_snapshot_id(
                state_name=EvilText("clean"),
                effective_start_event_index=0,
                effective_end_event_index=1,
                runtime_payload={},
            )
        self.assertEqual(EvilText.strips, 0)

        class EvilMapping(Mapping):
            iterations = 0

            def __iter__(self):
                EvilMapping.iterations += 1
                raise AssertionError("forbidden mapping iteration executed")

            def __len__(self):
                return 1

            def __getitem__(self, key):
                raise AssertionError("forbidden mapping read executed")

        with self.assertRaises(ValueError):
            synthetic_timeline_snapshot_id(
                state_name="clean",
                effective_start_event_index=0,
                effective_end_event_index=1,
                runtime_payload=EvilMapping(),
            )
        self.assertEqual(EvilMapping.iterations, 0)

    def test_expected_hash_helpers_reject_executable_input_objects_unread(self):
        class EvilResult:
            property_reads = 0

            @property
            def event_count(self):
                EvilResult.property_reads += 1
                raise AssertionError("forbidden result property executed")

        with self.assertRaises(TypeError):
            validate_expected_corpus_results(
                campaign_spec_sha256="a" * 64,
                synthetic_account_timeline_sha256="b" * 64,
                corpus_generator_sha256="c" * 64,
                full_result=EvilResult(),
                compact_result=EvilResult(),
            )
        self.assertEqual(EvilResult.property_reads, 0)

        class EvilDigest(str):
            comparisons = 0

            def __ne__(self, other):
                EvilDigest.comparisons += 1
                raise AssertionError("forbidden digest comparison executed")

        with self.assertRaises(TypeError):
            validate_expected_corpus_results(
                campaign_spec_sha256=EvilDigest("a" * 64),
                synthetic_account_timeline_sha256="b" * 64,
                corpus_generator_sha256="c" * 64,
                full_result=EvilResult(),
                compact_result=EvilResult(),
            )
        self.assertEqual(EvilDigest.comparisons, 0)

        class EvilPathLike:
            conversions = 0

            def __fspath__(self):
                EvilPathLike.conversions += 1
                raise AssertionError("forbidden path conversion executed")

        with self.assertRaises(TypeError):
            calculate_generator_source_sha256s(EvilPathLike())
        self.assertEqual(EvilPathLike.conversions, 0)

        source_directory = (
            Path(__file__).resolve().parents[1]
            / "src/secure_eval_wrapper/live"
        )
        self.assertEqual(
            dict(calculate_generator_source_sha256s(source_directory)),
            dict(calculate_generator_source_sha256s()),
        )


if __name__ == "__main__":
    unittest.main()
