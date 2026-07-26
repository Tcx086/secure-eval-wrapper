from __future__ import annotations

import importlib.util
import json
import os
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from secure_eval_wrapper.data_collection.hashing import sha256_payload
from secure_eval_wrapper.live.shadow_campaign_evidence import (
    CAMPAIGN_PUBLIC_EVIDENCE_KEYS,
    _scan_public_value,
    build_public_historical_shadow_campaign_evidence,
    canonical_public_historical_shadow_campaign_evidence_bytes,
    load_public_historical_shadow_campaign_evidence,
    validate_public_historical_shadow_campaign_evidence,
)
from secure_eval_wrapper.live.shadow_campaign_expected_hashes import (
    EXPECTED_CORPUS_GENERATOR_SHA256,
    EXPECTED_FULL_CAMPAIGN_SPEC_SHA256,
    EXPECTED_FULL_CORPUS_RESULT_SHA256,
    EXPECTED_FULL_EVENT_SEQUENCE_SHA256,
    EXPECTED_FULL_HASH_MANIFEST_SHA256,
    EXPECTED_FULL_HASH_MANIFEST_VERSION,
    EXPECTED_FULL_SEGMENT_HASHES,
    EXPECTED_FULL_WINDOW_HASHES,
    EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256,
    EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
)
from secure_eval_wrapper.live.shadow_campaign_verifier import (
    CAMPAIGN_VERIFIER_VERSION,
    CASE_CATALOGS,
    CASE_RESULT_SCHEMAS,
    POSTGRESQL_CAMPAIGN_NOT_EXECUTED,
    PUBLIC_CAMPAIGN_BLOCKER_VOCABULARY,
    VERIFIER_IMPLEMENTATION_SHA256,
    VERIFIER_RESULT_KEYS,
    passed_campaign_case_count,
    run_historical_shadow_campaign_verifier,
    validate_historical_shadow_campaign_verifier_result,
)


REPOSITORY_SHA = "b" * 40
RUN_FULL = os.getenv("RUN_SHADOW_CAMPAIGN_FULL", "").lower() == "true"
CHECKED_EVIDENCE = (
    Path(__file__).resolve().parents[2]
    / "docs/evidence/phase8b_historical_shadow_campaign_public.json"
)


def _case(case: str) -> dict[str, object]:
    fact_keys, check_keys = CASE_RESULT_SCHEMAS[case]
    facts: dict[str, object]
    if case.startswith("restart_checkpoint_"):
        checkpoint = int(case.removeprefix("restart_checkpoint_"))
        facts = {
            "checkpoint_event_count": checkpoint,
            "resumed_suffix_event_count": 25_920 - checkpoint,
            "first_missing_index": checkpoint,
            "final_campaign_sha256": "1" * 64,
        }
    elif case in {
        "gap_at_beginning", "gap_in_middle", "multiple_gaps",
        "later_segment_complete_earlier_missing",
    }:
        gap_catalog = {
            "gap_at_beginning": (0,),
            "gap_in_middle": (12_960,),
            "multiple_gaps": (288, 8_640, 21_600),
            "later_segment_complete_earlier_missing": (2_159,),
        }
        gaps = gap_catalog[case]
        facts = {
            "gaps": gaps,
            "first_missing_index": min(gaps),
            "resumed_from_event_index": min(gaps),
        }
    elif case == "exact_full_replay":
        facts = {"event_count": 25_920, "campaign_result_sha256": "1" * 64}
    elif case in CASE_CATALOGS["mutation_results"]:
        facts = {
            "mutation_index": 20,
            "parent_campaign_sha256": "1" * 64,
            "parent_policy_chain_sha256": "e" * 64,
            "mutated_policy_chain_sha256": sha256_payload({"mutation": case}),
            "mutation_lineage_sha256": sha256_payload({"lineage": case}),
        }
    elif case == "future_last_event":
        facts = {"prefix_event_count": 25_919}
    elif case == "next_segment":
        facts = {"current_segment_event_count": 2_160}
    elif case == "truncation_prefix":
        facts = {"event_count": 777}
    elif case == "future_account_snapshot":
        facts = {"historical_event_count": 2_160}
    elif case == "expected_blocker_metadata":
        facts = {"runtime_snapshot_sha256": "8" * 64}
    elif case == "canonical_generation_order":
        facts = {"canonical_event_count": 288}
    elif case.startswith("runtime_"):
        point = case.removeprefix("runtime_")
        facts = {
            "crash_point": point,
            "lifecycle_ordinal": CASE_CATALOGS["runtime_crash_results"].index(case),
            "committed_after_crash": 0,
        }
    elif case.startswith("campaign_"):
        point = case.removeprefix("campaign_")
        facts = {
            "crash_point": point,
            "lifecycle_ordinal": CASE_CATALOGS["campaign_crash_results"].index(case),
            "failure_progress_sha256": "9" * 64,
            "committed_after_crash": 0,
        }
    else:
        facts = {}
    if tuple(facts) != fact_keys:
        raise AssertionError(f"test fixture facts differ for {case}")
    core: dict[str, object] = {
        "case": case,
        **facts,
        "checks": {name: True for name in check_keys},
        "passed": True,
    }
    return {**core, "result_sha256": sha256_payload(core)}


def _cases(key: str) -> tuple[dict[str, object], ...]:
    return tuple(_case(case) for case in CASE_CATALOGS[key])


def _verifier_result() -> dict[str, object]:
    case_results = {
        key: _cases(key)
        for key in CASE_CATALOGS
    }
    segment_ids = tuple(EXPECTED_FULL_SEGMENT_HASHES)
    segment_runtime_hashes = {
        segment_id: sha256_payload({"runtime_segment": segment_id})
        for segment_id in segment_ids
    }
    segment_decision_counts = {
        segment_id: {"accepted": 1_000, "blocked": 1_160}
        for segment_id in segment_ids
    }
    values: dict[str, object] = {
        "schema_version": 1,
        "operation": "phase8b_historical_shadow_campaign_verifier",
        "status": "passed",
        "repository_sha": REPOSITORY_SHA,
        "campaign_version": "phase8b-historical-shadow-campaign-v1",
        "verifier_version": CAMPAIGN_VERIFIER_VERSION,
        "verifier_implementation_sha256": VERIFIER_IMPLEMENTATION_SHA256,
        "expected_hash_manifest_version": EXPECTED_FULL_HASH_MANIFEST_VERSION,
        "expected_hash_manifest_sha256": EXPECTED_FULL_HASH_MANIFEST_SHA256,
        "corpus_generator_version": (
            "phase8b-historical-shadow-corpus-generator-v1"
        ),
        "corpus_spec_sha256": EXPECTED_FULL_CAMPAIGN_SPEC_SHA256,
        "corpus_generator_sha256": (
            EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256
        ),
        "corpus_generator_descriptor_sha256": (
            EXPECTED_CORPUS_GENERATOR_SHA256
        ),
        "generator_implementation_sha256": (
            EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256
        ),
        "synthetic_account_timeline_sha256": (
            EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256
        ),
        "timeframe": "5m",
        "equivalent_duration_days": 90,
        "event_count": 25_920,
        "segment_count": 12,
        "event_sequence_sha256": EXPECTED_FULL_EVENT_SEQUENCE_SHA256,
        "corpus_campaign_result_sha256": EXPECTED_FULL_CORPUS_RESULT_SHA256,
        "corpus_segment_result_hashes": dict(EXPECTED_FULL_SEGMENT_HASHES),
        "corpus_window_result_hashes": dict(EXPECTED_FULL_WINDOW_HASHES),
        "segment_result_hashes": segment_runtime_hashes,
        "window_result_hashes": {
            "1d": "a" * 64,
            "7d": "b" * 64,
            "30d": "c" * 64,
            "90d": "d" * 64,
        },
        "accepted_decision_count": 12_000,
        "blocked_decision_count": 13_920,
        "segment_decision_counts": segment_decision_counts,
        "shadow_intent_count": 12_000,
        "blocker_frequencies": {"kill_switch_not_armed": 13_920},
        "final_decision_chain_sha256": "7" * 64,
        "campaign_result_sha256": "1" * 64,
        "restart_results": case_results["restart_results"],
        "restart_result_hashes": tuple(
            value["result_sha256"]
            for value in case_results["restart_results"]
        ),
        "replay_results": case_results["replay_results"],
        "replay_result_hashes": tuple(
            value["result_sha256"]
            for value in case_results["replay_results"]
        ),
        "mutation_results": case_results["mutation_results"],
        "mutation_result_hashes": tuple(
            value["result_sha256"]
            for value in case_results["mutation_results"]
        ),
        "anti_lookahead_results": case_results["anti_lookahead_results"],
        "anti_lookahead_result_hashes": tuple(
            value["result_sha256"]
            for value in case_results["anti_lookahead_results"]
        ),
        "concurrency_results": case_results["concurrency_results"],
        "concurrency_result_hashes": tuple(
            value["result_sha256"]
            for value in case_results["concurrency_results"]
        ),
        "runtime_crash_results": case_results["runtime_crash_results"],
        "runtime_crash_result_hashes": tuple(
            value["result_sha256"]
            for value in case_results["runtime_crash_results"]
        ),
        "campaign_crash_results": case_results["campaign_crash_results"],
        "campaign_crash_result_hashes": tuple(
            value["result_sha256"]
            for value in case_results["campaign_crash_results"]
        ),
        "corrupted_bundle_rejections": 1,
        "zero_write_facts": {
            "network_read_count": 0,
            "network_write_count": 0,
            "production_transport_call_count": 0,
            "authenticated_endpoint_call_count": 0,
            "credential_read_count": 0,
            "production_write_count": 0,
            "production_submit_reachable": False,
            "production_cancel_reachable": False,
            "real_account_data_used": False,
            "operator_database_accessed": False,
        },
        "postgresql_campaign": {
            "classification": POSTGRESQL_CAMPAIGN_NOT_EXECUTED,
            "event_count": 0,
            "authoritative_storage_target": "PostgreSQL_16",
        },
    }
    core = {
        key: values[key]
        for key in VERIFIER_RESULT_KEYS
        if key != "verifier_result_sha256"
    }
    return {**core, "verifier_result_sha256": sha256_payload(core)}


def _rehash_evidence(payload: dict[str, object]) -> None:
    core = {
        key: payload[key]
        for key in CAMPAIGN_PUBLIC_EVIDENCE_KEYS
        if key != "evidence_payload_sha256"
    }
    payload["evidence_payload_sha256"] = sha256_payload(core)


def _rehash_verifier(payload: dict[str, object]) -> None:
    core = {
        key: payload[key]
        for key in VERIFIER_RESULT_KEYS
        if key != "verifier_result_sha256"
    }
    payload["verifier_result_sha256"] = sha256_payload(core)


class Phase8BShadowCampaignEvidenceTests(unittest.TestCase):
    def test_allowlist_counts_hash_and_truthful_postgresql_classification(self):
        verifier = _verifier_result()
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ) as executable:
            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )

        self.assertEqual(executable.call_count, 1)
        self.assertEqual(tuple(payload), CAMPAIGN_PUBLIC_EVIDENCE_KEYS)
        self.assertEqual(payload["event_count"], 25_920)
        self.assertEqual(payload["segment_count"], 12)
        self.assertEqual(payload["restart_cases_passed"], 14)
        self.assertEqual(payload["replay_cases_passed"], 1)
        self.assertEqual(payload["mutation_cases_passed"], 8)
        self.assertEqual(payload["anti_lookahead_cases_passed"], 6)
        self.assertEqual(payload["concurrency_cases_passed"], 10)
        self.assertEqual(payload["runtime_crash_cases_passed"], 9)
        self.assertEqual(payload["campaign_crash_cases_passed"], 10)
        self.assertEqual(
            payload["postgresql_campaign_classification"],
            POSTGRESQL_CAMPAIGN_NOT_EXECUTED,
        )
        self.assertEqual(payload["postgresql_campaign_event_count"], 0)
        self.assertEqual(payload["real_proof_authorization"], "NO")
        self.assertEqual(payload["independent_audit_status"], "pending")
        expected = {
            key: payload[key]
            for key in CAMPAIGN_PUBLIC_EVIDENCE_KEYS
            if key != "evidence_payload_sha256"
        }
        self.assertEqual(payload["evidence_payload_sha256"], sha256_payload(expected))

    def test_three_generations_are_byte_identical_with_ordered_keys(self):
        verifier = _verifier_result()
        payloads: list[dict[str, object]] = []
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            side_effect=lambda _sha: deepcopy(verifier),
        ):
            for _ in range(3):
                payloads.append(
                    build_public_historical_shadow_campaign_evidence(
                        repository_sha=REPOSITORY_SHA
                    )
                )
        encoded = tuple(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()
            for payload in payloads
        )
        self.assertEqual(encoded[0], encoded[1])
        self.assertEqual(encoded[1], encoded[2])
        self.assertTrue(
            all(tuple(payload) == CAMPAIGN_PUBLIC_EVIDENCE_KEYS for payload in payloads)
        )
        self.assertEqual(len({payload["verifier_result_sha256"] for payload in payloads}), 1)
        self.assertEqual(len({payload["campaign_result_sha256"] for payload in payloads}), 1)

    def test_artifact_generator_keeps_three_independent_build_calls(self):
        verifier = _verifier_result()
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ):
            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )
        script_path = (
            Path(__file__).resolve().parents[1]
            / "scripts/generate_phase8b_historical_shadow_campaign_evidence.py"
        )
        spec = importlib.util.spec_from_file_location(
            "phase8b_campaign_evidence_generator_test",
            script_path,
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "evidence.json"
            with patch.object(
                module,
                "build_public_historical_shadow_campaign_evidence",
                side_effect=lambda **_kwargs: deepcopy(payload),
            ) as build, patch.object(module, "_emit"):
                result = module.main([
                    "--repository-sha", REPOSITORY_SHA,
                    "--output", str(output),
                ])
            self.assertEqual(result, 0)
            self.assertEqual(build.call_count, 3)
            self.assertEqual(output.read_bytes(), module.canonical_evidence_bytes(payload))

    def test_artifact_loader_rejects_duplicate_keys_and_noncanonical_bytes(self):
        verifier = _verifier_result()
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ):
            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )
        canonical = canonical_public_historical_shadow_campaign_evidence_bytes(payload)
        self.assertTrue(canonical.endswith(b"\n"))
        self.assertFalse(canonical.endswith(b"\n\n"))
        self.assertNotIn(b"\r\n", canonical)
        for nonfinite in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(nonfinite=nonfinite), self.assertRaises(ValueError):
                canonical_public_historical_shadow_campaign_evidence_bytes(
                    {"value": nonfinite}
                )

        class EvilList(list):
            iterations = 0

            def __iter__(self):
                EvilList.iterations += 1
                raise AssertionError("forbidden nested list iteration executed")

        class EvilDict(dict):
            traversals = 0

            def items(self):
                EvilDict.traversals += 1
                raise AssertionError("forbidden nested mapping traversal executed")

        class EvilText(str):
            conversions = 0

            def encode(self, *args, **kwargs):
                EvilText.conversions += 1
                raise AssertionError("forbidden nested scalar conversion executed")

        for hostile in (EvilList([1]), EvilDict({"safe": "value"}), EvilText("value")):
            with self.subTest(hostile_type=type(hostile).__name__), self.assertRaises(TypeError):
                canonical_public_historical_shadow_campaign_evidence_bytes(
                    {"value": hostile}
                )
        self.assertEqual(EvilList.iterations, 0)
        self.assertEqual(EvilDict.traversals, 0)
        self.assertEqual(EvilText.conversions, 0)

        attributes = Path(__file__).resolve().parents[2] / ".gitattributes"
        self.assertIn(
            "docs/evidence/phase8b_historical_shadow_campaign_public.json text eol=lf",
            attributes.read_text(encoding="utf-8").splitlines(),
        )
        class EvilPathLike:
            conversions = 0

            def __fspath__(self):
                EvilPathLike.conversions += 1
                raise AssertionError("forbidden evidence path conversion executed")

        with self.assertRaises(TypeError):
            load_public_historical_shadow_campaign_evidence(EvilPathLike())
        self.assertEqual(EvilPathLike.conversions, 0)

        with TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "evidence.json"
            path.write_bytes(canonical)
            self.assertEqual(
                load_public_historical_shadow_campaign_evidence(path),
                payload,
            )
            last_wins = (
                b'{"repository_sha":"Authorization: Bearer '
                b'abcdefghijklmnopqrstuvwxyz","repository_sha":"'
                + REPOSITORY_SHA.encode("ascii")
                + b'"}\n'
            )
            self.assertEqual(
                json.loads(last_wins)["repository_sha"],
                REPOSITORY_SHA,
            )
            path.write_bytes(last_wins)
            with self.assertRaisesRegex(ValueError, "duplicate key"):
                load_public_historical_shadow_campaign_evidence(path)
            path.write_bytes(b'{"value":NaN}\n')
            with self.assertRaisesRegex(ValueError, "invalid constant"):
                load_public_historical_shadow_campaign_evidence(path)
            path.write_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            with self.assertRaisesRegex(ValueError, "not canonical"):
                load_public_historical_shadow_campaign_evidence(path)

    def test_validator_rejects_hostile_nested_json_before_traversal_or_hashing(self):
        verifier = _verifier_result()
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ):
            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )

        class EvilDict(dict):
            traversals = 0

            def items(self):
                EvilDict.traversals += 1
                raise AssertionError("forbidden nested mapping traversal executed")

        payload["segment_result_hashes"] = EvilDict(
            payload["segment_result_hashes"]
        )
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ), self.assertRaises(TypeError):
            validate_public_historical_shadow_campaign_evidence(payload)
        self.assertEqual(EvilDict.traversals, 0)

    def test_verifier_boundaries_reject_subclasses_before_callbacks(self):
        verifier = _verifier_result()

        class EvilCatalogKey(str):
            hashes = 0

            def __hash__(self):
                EvilCatalogKey.hashes += 1
                raise AssertionError("forbidden catalog-key hash executed")

        with self.assertRaises(TypeError):
            passed_campaign_case_count(verifier, EvilCatalogKey("restart_results"))
        self.assertEqual(EvilCatalogKey.hashes, 0)

        class EvilStoredKey(str):
            comparisons = 0

            __hash__ = str.__hash__

            def __eq__(self, other):
                EvilStoredKey.comparisons += 1
                raise AssertionError("forbidden stored-key comparison executed")

        hostile_key = EvilStoredKey("restart_results")
        hostile_key_verifier = {hostile_key: ()}
        EvilStoredKey.comparisons = 0
        with self.assertRaises(TypeError):
            passed_campaign_case_count(hostile_key_verifier, "restart_results")
        self.assertEqual(EvilStoredKey.comparisons, 0)

        class EvilCase(dict):
            lookups = 0

            def get(self, *args, **kwargs):
                EvilCase.lookups += 1
                raise AssertionError("forbidden case lookup executed")

        case_verifier = {
            "restart_results": (EvilCase(verifier["restart_results"][0]),)
        }
        with self.assertRaises(TypeError):
            passed_campaign_case_count(case_verifier, "restart_results")
        self.assertEqual(EvilCase.lookups, 0)

        class EvilTuple(tuple):
            iterations = 0

            def __iter__(self):
                EvilTuple.iterations += 1
                raise AssertionError("forbidden verifier tuple iteration executed")

        hostile_verifier = deepcopy(verifier)
        hostile_verifier["restart_results"] = EvilTuple(
            hostile_verifier["restart_results"]
        )
        with self.assertRaises(TypeError):
            validate_historical_shadow_campaign_verifier_result(
                hostile_verifier,
                repository_sha=REPOSITORY_SHA,
            )
        self.assertEqual(EvilTuple.iterations, 0)

        class EvilSha(str):
            comparisons = 0

            def __ne__(self, other):
                EvilSha.comparisons += 1
                raise AssertionError("forbidden SHA comparison executed")

        with self.assertRaises(TypeError):
            validate_historical_shadow_campaign_verifier_result(
                verifier,
                repository_sha=EvilSha(REPOSITORY_SHA),
            )
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier"
        ) as executable, self.assertRaises(TypeError):
            build_public_historical_shadow_campaign_evidence(
                repository_sha=EvilSha(REPOSITORY_SHA)
            )
        executable.assert_not_called()
        self.assertEqual(EvilSha.comparisons, 0)

    def test_pass_counts_and_case_hashes_cannot_be_caller_fed(self):
        verifier = _verifier_result()
        self.assertEqual(passed_campaign_case_count(verifier, "restart_results"), 14)

        stale = deepcopy(verifier)
        stale["restart_results"][0]["checks"]["executed"] = False
        with self.assertRaises(ValueError):
            passed_campaign_case_count(stale, "restart_results")

        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ):
            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )
            payload["restart_cases_passed"] = 999
            _rehash_evidence(payload)
            with self.assertRaises(ValueError):
                validate_public_historical_shadow_campaign_evidence(
                    payload, verifier_result=verifier
                )

    def test_self_hashed_unknown_fact_and_check_catalogs_are_rejected(self):
        for field in ("fact", "check"):
            with self.subTest(field=field):
                verifier = deepcopy(_verifier_result())
                result = verifier["restart_results"][0]
                if field == "fact":
                    fact_keys, _ = CASE_RESULT_SCHEMAS[result["case"]]
                    case_core = {
                        "case": result["case"],
                        **{name: result[name] for name in fact_keys},
                        "unexpected_account_fact": 0,
                        "checks": result["checks"],
                        "passed": True,
                    }
                else:
                    case_core = {
                        key: value
                        for key, value in result.items()
                        if key != "result_sha256"
                    }
                    case_core["checks"] = {
                        **case_core["checks"],
                        "caller_fed_success": True,
                    }
                forged = {
                    **case_core,
                    "result_sha256": sha256_payload(case_core),
                }
                values = list(verifier["restart_results"])
                values[0] = forged
                verifier["restart_results"] = tuple(values)
                verifier["restart_result_hashes"] = tuple(
                    value["result_sha256"]
                    for value in verifier["restart_results"]
                )
                _rehash_verifier(verifier)
                with self.assertRaises(ValueError):
                    validate_historical_shadow_campaign_verifier_result(
                        verifier,
                        repository_sha=REPOSITORY_SHA,
                    )

    def test_recursive_scanner_rejects_account_secret_strategy_and_path_shapes(self):
        malicious_keys = (
            "account", "balances", "positions", "pendingOrders", "equity",
            "pnl", "trade_log", "apiToken", "privateKey", "strategyParams",
            "expectedReturn", "sharpeRatio",
        )
        for key in malicious_keys:
            with self.subTest(key=key), self.assertRaises(ValueError):
                _scan_public_value({"nested": {key: "redacted"}})
        malicious_values = (
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
            "api_token=abcdefghijklmnopqrstuvwxyz0123456789",
            "C:\\Users\\operator\\private.json",
            "/home/operator/secret.json",
            "private strategy parameters",
            "expected return and strategy edge",
            "aaaaaaaa.bbbbbbbb.cccccccc",
            "A" * 48,
        )
        for value in malicious_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                _scan_public_value({"note": value})
        _scan_public_value({
            "blocker_frequencies": {
                name: 1 for name in sorted(PUBLIC_CAMPAIGN_BLOCKER_VOCABULARY)
            }
        })

    def test_rehashed_wrong_scalar_types_and_blocker_values_are_rejected(self):
        verifier = _verifier_result()
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ):
            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )
            payload["event_count"] = True
            _rehash_evidence(payload)
            with self.assertRaises((TypeError, ValueError)):
                validate_public_historical_shadow_campaign_evidence(payload)

            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )
            payload["blocker_frequencies"] = {
                "private_strategy_edge": -1,
            }
            _rehash_evidence(payload)
            with self.assertRaises(ValueError):
                validate_public_historical_shadow_campaign_evidence(payload)

    def test_false_postgresql_or_authority_claims_are_rejected(self):
        verifier = _verifier_result()
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ):
            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )
            payload["postgresql_campaign_classification"] = "POSTGRESQL_EXECUTED"
            payload["postgresql_campaign_event_count"] = 2_016
            _rehash_evidence(payload)
            with self.assertRaises(ValueError):
                validate_public_historical_shadow_campaign_evidence(
                    payload, verifier_result=verifier
                )

            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )
            payload["production_write_count"] = 1
            _rehash_evidence(payload)
            with self.assertRaises((PermissionError, ValueError)):
                validate_public_historical_shadow_campaign_evidence(
                    payload, verifier_result=verifier
                )

    def test_validator_reexecutes_even_when_caller_supplies_expected_result(self):
        verifier = _verifier_result()
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=verifier,
        ):
            payload = build_public_historical_shadow_campaign_evidence(
                repository_sha=REPOSITORY_SHA
            )
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_evidence."
            "run_historical_shadow_campaign_verifier",
            return_value=deepcopy(verifier),
        ) as executable:
            validate_public_historical_shadow_campaign_evidence(
                payload,
                verifier_result=verifier,
            )
        executable.assert_called_once_with(REPOSITORY_SHA)

    @unittest.skipUnless(
        RUN_FULL,
        "set RUN_SHADOW_CAMPAIGN_FULL=true for three uncached verifier runs",
    )
    def test_full_verifier_and_evidence_are_identical_across_three_runs(self):
        self.assertTrue(
            CHECKED_EVIDENCE.is_file(),
            "full verification requires the checked public evidence artifact",
        )
        repository_sha = REPOSITORY_SHA
        checked_payload = None
        verifiers: list[dict[str, object]] = []
        if CHECKED_EVIDENCE.exists():
            checked_payload = load_public_historical_shadow_campaign_evidence(
                CHECKED_EVIDENCE
            )
            repository_sha = checked_payload["repository_sha"]

            def execute_and_capture(candidate_sha: str):
                result = run_historical_shadow_campaign_verifier(candidate_sha)
                verifiers.append(result)
                return result

            with patch(
                "secure_eval_wrapper.live.shadow_campaign_evidence."
                "run_historical_shadow_campaign_verifier",
                side_effect=execute_and_capture,
            ) as strict_execution:
                validate_public_historical_shadow_campaign_evidence(checked_payload)
            strict_execution.assert_called_once_with(repository_sha)

        while len(verifiers) < 3:
            verifiers.append(
                run_historical_shadow_campaign_verifier(repository_sha)
            )
        self.assertEqual(verifiers[0], verifiers[1])
        self.assertEqual(verifiers[1], verifiers[2])

        payloads: list[dict[str, object]] = []
        for verifier in verifiers:
            with patch(
                "secure_eval_wrapper.live.shadow_campaign_evidence."
                "run_historical_shadow_campaign_verifier",
                return_value=verifier,
            ):
                payloads.append(
                    build_public_historical_shadow_campaign_evidence(
                        repository_sha=repository_sha
                    )
                )
        compact_bytes = tuple(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()
            for payload in payloads
        )
        self.assertEqual(compact_bytes[0], compact_bytes[1])
        self.assertEqual(compact_bytes[1], compact_bytes[2])
        if checked_payload is not None:
            self.assertEqual(payloads[0], checked_payload)
            artifact_bytes = (
                json.dumps(payloads[0], indent=2, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            self.assertEqual(artifact_bytes, CHECKED_EVIDENCE.read_bytes())


if __name__ == "__main__":
    unittest.main()
