from __future__ import annotations

import unittest

from secure_eval_wrapper.data_collection.hashing import sha256_payload
from secure_eval_wrapper.live.shadow_campaign_verifier import (
    _run_concurrency_matrix,
)
from phase8b_shadow_test_support import TEST_REPOSITORY_SHA


EXPECTED_CASES = (
    "two_identical_campaign_starts",
    "run_and_resume",
    "two_resumes",
    "different_event_partitions",
    "same_campaign_id_different_spec",
    "different_campaign_ids_same_spec_shape",
    "inspect_reader_with_writer",
    "verifier_with_writer",
    "corrupted_scan_with_new_writer",
    "post_commit_response_loss_with_retry",
)


class Phase8BShadowCampaignConcurrencyTests(unittest.TestCase):
    def test_all_ten_concurrency_cases_execute_with_explicit_semantics(self):
        results = _run_concurrency_matrix(TEST_REPOSITORY_SHA)
        self.assertEqual(len(results), 10)
        self.assertEqual(tuple(result["case"] for result in results), EXPECTED_CASES)
        self.assertEqual(len({result["result_sha256"] for result in results}), 10)
        for result in results:
            with self.subTest(case=result["case"]):
                self.assertIs(result["passed"], True)
                self.assertTrue(result["checks"])
                self.assertTrue(all(result["checks"].values()))
                core = {
                    key: value
                    for key, value in result.items()
                    if key != "result_sha256"
                }
                self.assertEqual(result["result_sha256"], sha256_payload(core))

    def test_matrix_binds_required_conflict_and_isolation_cases(self):
        by_case = {
            result["case"]: result
            for result in _run_concurrency_matrix(TEST_REPOSITORY_SHA)
        }
        self.assertTrue(
            by_case["same_campaign_id_different_spec"]["checks"][
                "explicit_conflict"
            ]
        )
        self.assertTrue(
            by_case["different_campaign_ids_same_spec_shape"]["checks"][
                "authority_sets_disjoint"
            ]
        )
        self.assertTrue(
            by_case["corrupted_scan_with_new_writer"]["checks"][
                "new_writer_rejected"
            ]
        )
        self.assertTrue(
            by_case["corrupted_scan_with_new_writer"]["checks"]["no_overwrite"]
        )
        self.assertTrue(
            by_case["post_commit_response_loss_with_retry"]["checks"][
                "single_authoritative_row"
            ]
        )


if __name__ == "__main__":
    unittest.main()
