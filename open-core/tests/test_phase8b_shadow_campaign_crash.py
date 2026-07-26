from __future__ import annotations

import unittest

from secure_eval_wrapper.data_collection.hashing import sha256_payload
from secure_eval_wrapper.live.shadow_campaign_runtime import CAMPAIGN_CRASH_POINTS
from secure_eval_wrapper.live.shadow_campaign_verifier import (
    _EXPECTED_CAMPAIGN_CRASH_POINTS,
    _EXPECTED_RUNTIME_CRASH_POINTS,
    _run_crash_matrices,
    passed_campaign_case_count,
)
from secure_eval_wrapper.live.shadow_runtime import RUNTIME_CRASH_POINTS

from phase8b_shadow_test_support import TEST_REPOSITORY_SHA


class Phase8BShadowCampaignCrashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime_results, cls.campaign_results = _run_crash_matrices(
            TEST_REPOSITORY_SHA
        )

    def test_all_nine_shared_runtime_crash_points_recover_deterministically(self):
        self.assertEqual(tuple(RUNTIME_CRASH_POINTS), _EXPECTED_RUNTIME_CRASH_POINTS)
        self.assertEqual(len(self.runtime_results), 9)
        payload = {"runtime_crash_results": self.runtime_results}
        self.assertEqual(
            passed_campaign_case_count(payload, "runtime_crash_results"), 9
        )
        self.assertEqual(
            tuple(result["case"] for result in self.runtime_results),
            tuple(f"runtime_{point}" for point in RUNTIME_CRASH_POINTS),
        )

    def test_all_ten_campaign_crash_points_recover_deterministically(self):
        self.assertEqual(
            tuple(CAMPAIGN_CRASH_POINTS), _EXPECTED_CAMPAIGN_CRASH_POINTS
        )
        self.assertEqual(len(self.campaign_results), 10)
        payload = {"campaign_crash_results": self.campaign_results}
        self.assertEqual(
            passed_campaign_case_count(payload, "campaign_crash_results"), 10
        )
        self.assertEqual(
            tuple(result["case"] for result in self.campaign_results),
            tuple(f"campaign_{point}" for point in CAMPAIGN_CRASH_POINTS),
        )

    def test_each_crash_result_is_hash_bound_to_executed_checks(self):
        for result in (*self.runtime_results, *self.campaign_results):
            with self.subTest(case=result["case"]):
                core = {
                    key: value
                    for key, value in result.items()
                    if key != "result_sha256"
                }
                self.assertEqual(result["result_sha256"], sha256_payload(core))
                self.assertTrue(result["passed"])
                self.assertTrue(result["checks"])
                self.assertTrue(all(result["checks"].values()))


if __name__ == "__main__":
    unittest.main()
