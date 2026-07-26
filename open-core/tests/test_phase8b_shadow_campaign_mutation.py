from __future__ import annotations

import unittest
from datetime import timedelta
from decimal import Decimal

from secure_eval_wrapper.data_collection.hashing import sha256_payload
from secure_eval_wrapper.live.shadow_campaign_accounts import (
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE,
    scenario_account_payload,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import iter_shadow_campaign_events
from secure_eval_wrapper.live.shadow_campaign_models import (
    SyntheticAccountTimelineSnapshot,
    synthetic_timeline_snapshot_id,
)
from secure_eval_wrapper.live.shadow_campaign_verifier import (
    CASE_RESULT_SCHEMAS,
    _MUTATION_CASES,
    _run_mutation_matrix,
    passed_campaign_case_count,
)
from phase8b_shadow_test_support import TEST_REPOSITORY_SHA


MUTATION_INDEX = 20
EVENT_COUNT = 48
PARENT_CAMPAIGN_SHA256 = "f" * 64


def _decision_hash(event, snapshot) -> str:
    return sha256_payload(
        {
            "market_runtime_payload": event.runtime_payload,
            "synthetic_account_snapshot_sha256": snapshot.snapshot_sha256,
        }
    )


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


def _chain(events, base_snapshot, *, event_override=None, account_override=None):
    event_override = {} if event_override is None else event_override
    chain_hash = sha256_payload({"operation": "campaign-mutation-chain-v1"})
    event_hashes = []
    decision_hashes = []
    chain_hashes = []
    for event in events:
        selected_event = event_override.get(event.event_index, event)
        selected_account = (
            account_override
            if account_override is not None and event.event_index >= MUTATION_INDEX
            else base_snapshot
        )
        decision_hash = _decision_hash(selected_event, selected_account)
        chain_hash = sha256_payload(
            {
                "prior_chain_sha256": chain_hash,
                "event_sha256": selected_event.event_sha256,
                "account_snapshot_sha256": selected_account.snapshot_sha256,
                "decision_sha256": decision_hash,
            }
        )
        event_hashes.append(selected_event.event_sha256)
        decision_hashes.append(decision_hash)
        chain_hashes.append(chain_hash)
    return tuple(event_hashes), tuple(decision_hashes), tuple(chain_hashes)


class Phase8BShadowCampaignMutationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = tuple(iter_shadow_campaign_events(stop_index=EVENT_COUNT))
        cls.base_snapshot = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[0]
        cls.base_result = _chain(cls.events, cls.base_snapshot)

    def _assert_event_mutation(self, case_name, mutated_event):
        original_event = self.events[MUTATION_INDEX]
        self.assertEqual(mutated_event.event_id, original_event.event_id)
        self.assertNotEqual(mutated_event.event_sha256, original_event.event_sha256)
        mutated = _chain(
            self.events,
            self.base_snapshot,
            event_override={MUTATION_INDEX: mutated_event},
        )
        self._assert_prefix_and_suffix(case_name, mutated)
        self.assertEqual(
            self.events[MUTATION_INDEX].event_sha256,
            original_event.event_sha256,
        )
        return mutated

    def _assert_account_mutation(self, case_name, mutated_snapshot):
        self.assertEqual(
            mutated_snapshot.expected_account_blockers,
            self.base_snapshot.expected_account_blockers,
        )
        self.assertNotEqual(
            mutated_snapshot.snapshot_sha256,
            self.base_snapshot.snapshot_sha256,
        )
        mutated = _chain(
            self.events,
            self.base_snapshot,
            account_override=mutated_snapshot,
        )
        self._assert_prefix_and_suffix(case_name, mutated)
        return mutated

    def _assert_prefix_and_suffix(self, case_name, mutated):
        base_events, base_decisions, base_chain = self.base_result
        mutated_events, mutated_decisions, mutated_chain = mutated
        self.assertEqual(
            mutated_events[:MUTATION_INDEX], base_events[:MUTATION_INDEX]
        )
        self.assertEqual(
            mutated_decisions[:MUTATION_INDEX],
            base_decisions[:MUTATION_INDEX],
        )
        self.assertEqual(
            mutated_chain[:MUTATION_INDEX], base_chain[:MUTATION_INDEX]
        )
        self.assertNotEqual(
            mutated_decisions[MUTATION_INDEX],
            base_decisions[MUTATION_INDEX],
        )
        self.assertTrue(
            all(
                left != right
                for left, right in zip(
                    mutated_chain[MUTATION_INDEX:],
                    base_chain[MUTATION_INDEX:],
                )
            )
        )

        logical_run_id = sha256_payload(
            {
                "campaign_id": "mutation-conflict-test",
                "event_id": self.events[MUTATION_INDEX].event_id,
            }
        )
        authority = {logical_run_id: base_decisions[MUTATION_INDEX]}
        classification = (
            "replay"
            if authority[logical_run_id] == mutated_decisions[MUTATION_INDEX]
            else "conflict"
        )
        self.assertEqual(classification, "conflict")
        self.assertEqual(
            authority[logical_run_id], base_decisions[MUTATION_INDEX]
        )
        lineage = {
            "mutation_case": case_name,
            "parent_campaign_hash": base_chain[-1],
            "mutated_campaign_hash": mutated_chain[-1],
        }
        lineage["campaign_id"] = sha256_payload(lineage)
        self.assertEqual(lineage["parent_campaign_hash"], base_chain[-1])
        self.assertNotEqual(
            lineage["mutated_campaign_hash"], lineage["parent_campaign_hash"]
        )
        return lineage

    def test_price_mutation_preserves_prefix_and_diverges_suffix(self):
        original = self.events[MUTATION_INDEX]
        new_close = original.close_price + original.tick_size
        mutated = original.__class__(
            **{
                **{
                    field: getattr(original, field)
                    for field in original.__dataclass_fields__
                },
                "close_price": new_close,
                "high_price": max(original.high_price, new_close),
            }
        )
        self._assert_event_mutation("price", mutated)

    def test_timestamp_mutation_preserves_prefix_and_diverges_suffix(self):
        original = self.events[MUTATION_INDEX]
        values = {
            field: getattr(original, field) for field in original.__dataclass_fields__
        }
        values["market_timestamp_utc"] = original.market_timestamp_utc - timedelta(
            minutes=5
        )
        mutated = original.__class__(**values)
        self.assertLessEqual(mutated.market_timestamp_utc, mutated.scheduled_at_utc)
        self._assert_event_mutation("timestamp", mutated)

    def test_spread_mutation_preserves_prefix_and_diverges_suffix(self):
        original = self.events[MUTATION_INDEX]
        values = {
            field: getattr(original, field) for field in original.__dataclass_fields__
        }
        values["ask_price"] = original.ask_price + original.tick_size
        if original.direction == "long":
            values["limit_price"] = values["ask_price"]
        self._assert_event_mutation("spread", original.__class__(**values))

    def test_instrument_metadata_mutation_preserves_prefix_and_diverges_suffix(self):
        original = self.events[MUTATION_INDEX]
        values = {
            field: getattr(original, field) for field in original.__dataclass_fields__
        }
        values["instrument_status"] = "suspended"
        self._assert_event_mutation("instrument_metadata", original.__class__(**values))

    def test_synthetic_balance_mutation_preserves_prefix_and_diverges_suffix(self):
        payload = scenario_account_payload(self.base_snapshot)
        payload["balances"][0]["available"] = Decimal("9000")
        mutated = _snapshot_with_payload(self.base_snapshot, payload)
        self._assert_account_mutation("synthetic_balance", mutated)

    def test_kill_switch_mutation_preserves_prefix_and_diverges_suffix(self):
        payload = scenario_account_payload(self.base_snapshot)
        payload["kill_switch_active"] = True
        mutated = _snapshot_with_payload(self.base_snapshot, payload)
        self._assert_account_mutation("kill_switch", mutated)

    def test_pending_order_mutation_preserves_prefix_and_diverges_suffix(self):
        payload = scenario_account_payload(self.base_snapshot)
        payload["pending_orders"] = [
            {
                "instrument": "BTC-USDT",
                "side": "buy",
                "quantity": Decimal("0.001"),
                "reserved_notional": Decimal("50"),
            }
        ]
        payload["reserved_notional"] = Decimal("50")
        payload["balances"][0] = {
            "asset": "USDT",
            "total": Decimal("10000"),
            "available": Decimal("9950"),
            "reserved": Decimal("50"),
        }
        mutated = _snapshot_with_payload(self.base_snapshot, payload)
        self._assert_account_mutation("pending_order", mutated)

    def test_daily_loss_mutation_preserves_prefix_and_diverges_suffix(self):
        payload = scenario_account_payload(self.base_snapshot)
        payload["daily_realized_pnl"] = Decimal("-510")
        payload["current_equity"] = Decimal("9490")
        mutated = _snapshot_with_payload(self.base_snapshot, payload)
        self._assert_account_mutation("daily_loss", mutated)


class Phase8BShadowCampaignExecutableMutationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = _run_mutation_matrix(
            TEST_REPOSITORY_SHA,
            parent_campaign_sha256=PARENT_CAMPAIGN_SHA256,
        )

    def test_exact_mutation_catalog_executes_shared_runtime_and_canonical_lineage(self):
        self.assertEqual(
            tuple(result["case"] for result in self.results),
            _MUTATION_CASES,
        )
        self.assertEqual(
            passed_campaign_case_count(
                {"mutation_results": self.results}, "mutation_results"
            ),
            len(_MUTATION_CASES),
        )
        for result in self.results:
            with self.subTest(case=result["case"]):
                fact_keys, check_keys = CASE_RESULT_SCHEMAS[result["case"]]
                self.assertEqual(
                    tuple(result),
                    ("case", *fact_keys, "checks", "passed", "result_sha256"),
                )
                self.assertEqual(tuple(result["checks"]), check_keys)
                self.assertTrue(all(result["checks"].values()))
                self.assertTrue(result["checks"]["explicit_parent_mutation_lineage_bound"])
                self.assertTrue(
                    result["checks"]["no_mutated_campaign_authority_claimed"]
                )

    def test_mutation_lineages_are_distinct_and_parent_is_immutable(self):
        self.assertEqual(
            {result["parent_campaign_sha256"] for result in self.results},
            {PARENT_CAMPAIGN_SHA256},
        )
        self.assertEqual(
            len({result["parent_policy_chain_sha256"] for result in self.results}), 1
        )
        self.assertEqual(
            len({result["mutated_policy_chain_sha256"] for result in self.results}),
            len(_MUTATION_CASES),
        )
        self.assertEqual(
            len({result["mutation_lineage_sha256"] for result in self.results}),
            len(_MUTATION_CASES),
        )

    def test_parent_campaign_hash_must_be_an_exact_digest(self):
        for value in (None, True, "F" * 64, "f" * 63):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _run_mutation_matrix(
                    TEST_REPOSITORY_SHA,
                    parent_campaign_sha256=value,
                )



if __name__ == "__main__":
    unittest.main()
