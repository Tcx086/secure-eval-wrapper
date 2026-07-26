from __future__ import annotations

import io
import json
import sys
import unittest
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from secure_eval_wrapper.live import shadow_campaign_cli
from secure_eval_wrapper.live.shadow_models import ShadowSafetyFacts
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    FULL_90D_CAMPAIGN_SPEC,
)
from secure_eval_wrapper.live.shadow_campaign_runtime import (
    ShadowCampaignInjectedCrash,
    ShadowCampaignOperationFailure,
    ShadowCampaignSpecConflict,
)


REPOSITORY_SHA = "e9729b446791d626c3b79e9ce109a98ec07cd71a"
SEGMENT_IDS = tuple(segment.segment_id for segment in FULL_90D_CAMPAIGN_SPEC.segments)
WINDOW_LABELS = tuple(FULL_90D_CAMPAIGN_SPEC.window_labels)
SEGMENT_COUNTS = {segment_id: {"accepted": 2_160, "blocked": 0} for segment_id in SEGMENT_IDS}


class _Connection:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _invoke(arguments: list[str]) -> tuple[int, dict[str, object]]:
    output = io.StringIO()
    with patch("sys.stdout", output):
        result = shadow_campaign_cli.main(arguments)
    lines = output.getvalue().splitlines()
    if len(lines) != 1:
        raise AssertionError("campaign CLI did not emit exactly one JSON record")
    return result, json.loads(lines[0])


def _emit_direct(payload: dict[str, object]) -> tuple[bool, dict[str, object]]:
    output = io.StringIO()
    with patch("sys.stdout", output):
        emitted = shadow_campaign_cli._emit(payload)
    lines = output.getvalue().splitlines()
    if len(lines) != 1:
        raise AssertionError("campaign CLI did not emit exactly one JSON record")
    return emitted, json.loads(lines[0])


def _result() -> SimpleNamespace:
    return SimpleNamespace(
        complete=True,
        campaign_id="phase8b-shadow-full-90d-v1",
        campaign_spec_sha256=FULL_90D_CAMPAIGN_SPEC.spec_sha256,
        repository_sha=REPOSITORY_SHA,
        total_event_count=25_920,
        processed_event_count=25_920,
        committed_event_count=25_920,
        completed_event_count=25_920,
        first_missing_index=None,
        accepted_decision_count=25_920,
        blocked_decision_count=0,
        shadow_intent_count=25_920,
        blocker_frequencies={},
        segment_decision_counts=SEGMENT_COUNTS,
        segment_result_hashes=tuple((segment_id, "b" * 64) for segment_id in SEGMENT_IDS),
        window_result_hashes=tuple((label, "c" * 64) for label in WINDOW_LABELS),
        event_sequence_sha256="d" * 64,
        final_decision_chain_sha256="e" * 64,
        campaign_result_sha256="f" * 64,
        persisted_count=25_920,
        replay_count=0,
        safety_facts=ShadowSafetyFacts(0),
    )


def _progress(*, complete: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        complete=complete,
        campaign_id="phase8b-shadow-full-90d-v1",
        campaign_spec_sha256=FULL_90D_CAMPAIGN_SPEC.spec_sha256,
        repository_sha=REPOSITORY_SHA,
        total_event_count=25_920,
        completed_event_count=25_920 if complete else 17,
        missing_event_count=0 if complete else 25_903,
        valid_bundle_count=25_920 if complete else 17,
        invalid_bundle_count=0,
        first_missing_index=None if complete else 17,
        segment_completion={
            segment_id: (2_160 if complete else (17 if index == 0 else 0))
            for index, segment_id in enumerate(SEGMENT_IDS)
        },
        accepted_decision_count=25_920 if complete else 17,
        blocked_decision_count=0,
        shadow_intent_count=25_920 if complete else 17,
        blocker_frequencies={},
        segment_decision_counts={
            segment_id: {
                "accepted": 2_160 if complete else (17 if index == 0 else 0),
                "blocked": 0,
            }
            for index, segment_id in enumerate(SEGMENT_IDS)
        },
        segment_result_hashes=(
            tuple((segment_id, "b" * 64) for segment_id in SEGMENT_IDS)
            if complete else ()
        ),
        window_result_hashes=(
            tuple((label, "c" * 64) for label in WINDOW_LABELS) if complete else ()
        ),
        event_sequence_sha256="d" * 64,
        decision_chain_sha256="e" * 64,
        campaign_result_sha256="f" * 64 if complete else None,
        safety_facts=ShadowSafetyFacts(0),
    )


class Phase8BShadowCampaignCliTests(unittest.TestCase):
    def test_real_console_entrypoint_uses_process_arguments(self):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["secure-eval-live-shadow-campaign", "--help"]),
            patch("sys.stdout", output),
        ):
            result = shadow_campaign_cli.main()
        self.assertEqual(result, 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["status"], "available")

    def test_help_is_one_public_safe_json_record(self):
        status, payload = _invoke(["--help"])
        self.assertEqual(status, 0)
        self.assertEqual(payload["commands"], ["plan", "run", "resume", "inspect", "verify"])
        self.assertIs(payload["password_argument_supported"], False)
        self.assertEqual(payload["network_write_count"], 0)

    def test_plan_is_socket_and_database_free_and_binds_all_expected_run_ids(self):
        fake_driver = SimpleNamespace(connect=Mock(side_effect=AssertionError("connect called")))
        with (
            patch.dict(sys.modules, {"psycopg": fake_driver}),
            patch("socket.socket", side_effect=AssertionError("socket opened")),
        ):
            status, payload = _invoke(
                ["plan", "--campaign", "full-90d", "--repository-sha", REPOSITORY_SHA]
            )
        self.assertEqual(status, 0)
        self.assertEqual(payload["status"], "planned_no_connection")
        self.assertEqual(payload["event_count"], 25_920)
        self.assertEqual(payload["segment_count"], 12)
        self.assertEqual(payload["expected_run_id_count"], 25_920)
        self.assertEqual(len(payload["expected_run_id_set_sha256"]), 64)
        samples = payload["expected_deterministic_run_ids"]
        self.assertEqual(len(samples), 26)
        self.assertEqual(
            [sample["event_index"] for sample in samples],
            list(shadow_campaign_cli._PLAN_SAMPLE_INDEXES),
        )
        self.assertTrue(
            all(
                str(UUID(sample["shadow_run_id"])) == sample["shadow_run_id"]
                for sample in samples
            )
        )
        self.assertIs(payload["database_connection_attempted"], False)
        self.assertIs(payload["socket_opened"], False)
        fake_driver.connect.assert_not_called()
        payload["expected_deterministic_run_ids"][0]["benign_note"] = "harmless"
        emitted, rejected = _emit_direct(payload)
        self.assertIs(emitted, False)
        self.assertEqual(rejected["blockers"], ["campaign_result_serialization_failed"])

    def test_password_argument_and_bad_targets_fail_before_connect_without_echo(self):
        cases = (
            ["run", "--postgres-password", "do-not-echo"],
            [
                "run", "--postgres-host", "localhost", "--postgres-database",
                "secure_eval_phase8b_shadow_campaign_test",
            ],
            ["run", "--postgres-host", "127.0.0.1", "--postgres-database", "secure_eval_phase8b"],
            ["run", "--postgres-host", "127.0.0.1", "--postgres-database", "secure_eval_wrapper"],
        )
        connect = Mock(side_effect=AssertionError("connect called"))
        with patch.dict(sys.modules, {"psycopg": SimpleNamespace(connect=connect)}):
            for arguments in cases:
                with self.subTest(arguments=arguments):
                    status, payload = _invoke(arguments)
                    self.assertEqual(status, 2)
                    self.assertEqual(payload["status"], "blocked")
                    self.assertEqual(payload["production_write_count"], 0)
                    self.assertNotIn("do-not-echo", json.dumps(payload))
        connect.assert_not_called()

    def test_persistent_repository_sha_mismatch_fails_before_connection_or_event_zero(self):
        connect = Mock(side_effect=AssertionError("connect called"))
        with (
            patch.object(
                shadow_campaign_cli,
                "resolve_runtime_repository_identity",
                return_value=SimpleNamespace(observed_commit_sha=REPOSITORY_SHA),
            ),
            patch.object(shadow_campaign_cli, "_connect", connect),
            patch.object(
                shadow_campaign_cli,
                "iter_shadow_campaign_events",
                side_effect=AssertionError("event zero reached"),
            ),
        ):
            status, payload = _invoke(
                [
                    "run",
                    "--repository-sha",
                    "1" * 40,
                    "--postgres-database",
                    "secure_eval_phase8b_shadow_campaign_cli_test",
                ]
            )
        self.assertEqual(status, 2)
        self.assertEqual(payload["failure_stage"], "target_or_runtime")
        self.assertEqual(payload["blockers"], ["campaign_operation_failed_closed"])
        connect.assert_not_called()

    def test_valid_connection_delegates_authentication_to_libpq(self):
        connection = _Connection()
        connect = Mock(return_value=connection)
        args = SimpleNamespace(
            postgres_database="secure_eval_phase8b_shadow_campaign_cli_test",
            postgres_host="::1",
            postgres_port=5432,
            postgres_user="synthetic_campaign_user",
            postgres_sslmode="disable",
        )
        with patch.dict(sys.modules, {"psycopg": SimpleNamespace(connect=connect)}):
            database, host, observed = shadow_campaign_cli._connect(args)
        self.assertEqual(database, args.postgres_database)
        self.assertEqual(host, "::1")
        self.assertIs(observed, connection)
        self.assertNotIn("password", connect.call_args.kwargs)
        self.assertEqual(connect.call_args.kwargs["dbname"], database)

    def test_persistent_commands_use_one_repository_and_fixed_safe_output(self):
        for command in ("run", "resume", "inspect", "verify"):
            with self.subTest(command=command):
                connection = _Connection()
                runtime = Mock()
                runtime.run.return_value = _result()
                runtime.resume.return_value = _result()
                runtime.inspect.return_value = _progress()
                runtime.verify.return_value = _progress()
                arguments = [
                    command,
                    "--campaign",
                    "full-90d",
                    "--repository-sha",
                    REPOSITORY_SHA,
                    "--postgres-host",
                    "127.0.0.1",
                    "--postgres-database",
                    "secure_eval_phase8b_shadow_campaign_cli_test",
                ]
                with (
                    patch.object(
                        shadow_campaign_cli,
                        "_connect",
                        return_value=(
                            "secure_eval_phase8b_shadow_campaign_cli_test",
                            "127.0.0.1",
                            connection,
                        ),
                    ),
                    patch.object(
                        shadow_campaign_cli,
                        "resolve_runtime_repository_identity",
                        return_value=SimpleNamespace(observed_commit_sha=REPOSITORY_SHA),
                    ),
                    patch.object(shadow_campaign_cli, "PostgresShadowRepository"),
                    patch.object(
                        shadow_campaign_cli,
                        "ShadowCampaignRuntime",
                        return_value=runtime,
                    ),
                ):
                    status, payload = _invoke(arguments)
                self.assertEqual(status, 0)
                self.assertTrue(connection.closed)
                self.assertEqual(payload["operation"], "phase8b_historical_shadow_campaign")
                self.assertEqual(
                    tuple(payload["segment_decision_counts"]), SEGMENT_IDS,
                )
                self.assertEqual(tuple(payload["segment_result_hashes"]), SEGMENT_IDS)
                self.assertEqual(tuple(payload["window_result_hashes"]), WINDOW_LABELS)
                self.assertEqual(payload["network_write_count"], 0)
                self.assertEqual(payload["credential_read_count"], 0)
                self.assertIs(payload["production_submit_reachable"], False)
                self.assertNotIn("postgres_user", payload)
                if command == "verify":
                    runtime.verify.assert_called_once_with()
                    runtime.inspect.assert_not_called()
                elif command == "inspect":
                    runtime.inspect.assert_called_once_with()
                    runtime.verify.assert_not_called()

    def test_runtime_failure_discards_exception_stack_path_and_database_details(self):
        connection = _Connection()
        with (
            patch.object(
                shadow_campaign_cli,
                "_connect",
                return_value=(
                    "secure_eval_phase8b_shadow_campaign_cli_test",
                    "127.0.0.1",
                    connection,
                ),
            ),
            patch.object(
                shadow_campaign_cli,
                "resolve_runtime_repository_identity",
                return_value=SimpleNamespace(observed_commit_sha=REPOSITORY_SHA),
            ),
            patch.object(
                shadow_campaign_cli,
                "PostgresShadowRepository",
                side_effect=RuntimeError("C:\\private\\password=secret database detail"),
            ),
        ):
            status, payload = _invoke(
                [
                    "inspect",
                    "--repository-sha",
                    REPOSITORY_SHA,
                    "--postgres-database",
                    "secure_eval_phase8b_shadow_campaign_cli_test",
                ]
            )
        encoded = json.dumps(payload)
        self.assertEqual(status, 2)
        self.assertNotIn("private", encoded.lower())
        self.assertNotIn("password", encoded.lower())
        self.assertNotIn("secure_eval_phase8b_shadow_campaign_cli_test", encoded)
        self.assertTrue(connection.closed)

    def test_structured_runtime_failure_preserves_truthful_public_counters(self):
        connection = _Connection()
        runtime = Mock()
        runtime.run.side_effect = ShadowCampaignInjectedCrash(
            "after_checkpoint_calculation",
            {
                "processed_event_count": 17,
                "committed_row_count": 17,
                "first_missing_index": 17,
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
        )
        with (
            patch.object(
                shadow_campaign_cli,
                "_connect",
                return_value=(
                    "secure_eval_phase8b_shadow_campaign_cli_test",
                    "127.0.0.1",
                    connection,
                ),
            ),
            patch.object(
                shadow_campaign_cli,
                "resolve_runtime_repository_identity",
                return_value=SimpleNamespace(observed_commit_sha=REPOSITORY_SHA),
            ),
            patch.object(shadow_campaign_cli, "PostgresShadowRepository"),
            patch.object(
                shadow_campaign_cli,
                "ShadowCampaignRuntime",
                return_value=runtime,
            ),
        ):
            status, payload = _invoke(
                [
                    "run",
                    "--repository-sha",
                    REPOSITORY_SHA,
                    "--postgres-database",
                    "secure_eval_phase8b_shadow_campaign_cli_test",
                ]
            )
        self.assertEqual(status, 2)
        self.assertEqual(payload["processed_event_count"], 17)
        self.assertEqual(payload["committed_row_count"], 17)
        self.assertEqual(payload["first_missing_index"], 17)
        self.assertEqual(payload["failure_stage"], "campaign_runtime")
        self.assertEqual(payload["blockers"], ["campaign_runtime_interrupted"])
        self.assertEqual(payload["network_write_count"], 0)
        self.assertTrue(connection.closed)

    def test_operation_failure_preserves_exact_runtime_stage_and_progress(self):
        progress = {
            "processed_event_count": 17,
            "committed_row_count": 16,
            "first_missing_index": 16,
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
        }
        for stage in (
            "repository_validation",
            "event_execution",
            "final_repository_validation",
        ):
            with self.subTest(stage=stage):
                connection = _Connection()
                runtime = Mock()
                runtime.run.side_effect = ShadowCampaignOperationFailure(
                    dict(progress), failure_stage=stage
                )
                with (
                    patch.object(
                        shadow_campaign_cli,
                        "_connect",
                        return_value=(
                            "secure_eval_phase8b_shadow_campaign_cli_test",
                            "127.0.0.1",
                            connection,
                        ),
                    ),
                    patch.object(
                        shadow_campaign_cli,
                        "resolve_runtime_repository_identity",
                        return_value=SimpleNamespace(
                            observed_commit_sha=REPOSITORY_SHA
                        ),
                    ),
                    patch.object(shadow_campaign_cli, "PostgresShadowRepository"),
                    patch.object(
                        shadow_campaign_cli,
                        "ShadowCampaignRuntime",
                        return_value=runtime,
                    ),
                ):
                    status, payload = _invoke([
                        "run",
                        "--repository-sha",
                        REPOSITORY_SHA,
                        "--postgres-database",
                        "secure_eval_phase8b_shadow_campaign_cli_test",
                    ])
                self.assertEqual(status, 2)
                self.assertEqual(payload["processed_event_count"], 17)
                self.assertEqual(payload["committed_row_count"], 16)
                self.assertEqual(payload["first_missing_index"], 16)
                self.assertEqual(payload["failure_stage"], stage)
                self.assertEqual(
                    payload["blockers"], ["campaign_operation_failed_closed"]
                )
                self.assertEqual(payload["network_write_count"], 0)
                self.assertTrue(connection.closed)

    def test_authority_conflict_preserves_nonzero_operation_progress(self):
        connection = _Connection()
        runtime = Mock()
        runtime.run.side_effect = ShadowCampaignSpecConflict(
            "public-safe authority conflict",
            progress={
                "processed_event_count": 6,
                "committed_row_count": 6,
                "first_missing_index": 6,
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
            failure_stage="event_execution",
        )
        with (
            patch.object(
                shadow_campaign_cli,
                "_connect",
                return_value=(
                    "secure_eval_phase8b_shadow_campaign_cli_test",
                    "127.0.0.1",
                    connection,
                ),
            ),
            patch.object(
                shadow_campaign_cli,
                "resolve_runtime_repository_identity",
                return_value=SimpleNamespace(observed_commit_sha=REPOSITORY_SHA),
            ),
            patch.object(shadow_campaign_cli, "PostgresShadowRepository"),
            patch.object(
                shadow_campaign_cli, "ShadowCampaignRuntime", return_value=runtime
            ),
        ):
            status, payload = _invoke([
                "run", "--repository-sha", REPOSITORY_SHA,
                "--postgres-database",
                "secure_eval_phase8b_shadow_campaign_cli_test",
            ])
        self.assertEqual(status, 2)
        self.assertEqual(
            (payload["processed_event_count"], payload["committed_row_count"],
             payload["first_missing_index"]),
            (6, 6, 6),
        )
        self.assertEqual(payload["failure_stage"], "event_execution")
        self.assertEqual(payload["blockers"], ["campaign_authority_conflict"])
        self.assertTrue(connection.closed)

    def test_unsealed_mapping_proxy_is_rejected_before_nested_callback(self):
        class EvilDict(dict):
            callbacks = 0

            def get(self, *args, **kwargs):
                EvilDict.callbacks += 1
                raise AssertionError("forbidden unsealed progress lookup executed")

        progress = EvilDict({
            "processed_event_count": 6,
            "committed_row_count": 6,
            "first_missing_index": 6,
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
        })
        with self.assertRaises(TypeError):
            shadow_campaign_cli._failure_payload_from_progress(
                "run", MappingProxyType(progress)
            )
        self.assertEqual(EvilDict.callbacks, 0)

    def test_public_output_allowlist_fails_closed_on_unsafe_nested_result(self):
        result = _result()
        result.blocker_frequencies = {"C:\\private\\raw-account.json": 1}
        output = io.StringIO()
        with patch("sys.stdout", output):
            emitted = shadow_campaign_cli._emit(
                shadow_campaign_cli._result_payload("run", result)
            )
        payload = json.loads(output.getvalue())
        self.assertIs(emitted, False)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["processed_event_count"], 25_920)
        self.assertEqual(payload["committed_row_count"], 25_920)
        self.assertIsNone(payload["first_missing_index"])
        self.assertNotIn("private", output.getvalue().lower())
        self.assertNotIn("raw-account", output.getvalue().lower())

    def test_recursive_schema_rejects_nested_extras_bool_integers_and_bad_vocab(self):
        mutations = []

        extra = shadow_campaign_cli._result_payload("run", _result())
        extra["segment_decision_counts"][SEGMENT_IDS[0]]["benign_note"] = 1
        mutations.append(("extra nested key", extra))

        bool_count = shadow_campaign_cli._result_payload("run", _result())
        bool_count["segment_decision_counts"][SEGMENT_IDS[0]]["accepted"] = True
        mutations.append(("bool as integer", bool_count))

        unreviewed = shadow_campaign_cli._result_payload("run", _result())
        unreviewed["blocker_frequencies"] = {"benign_policy_note": 1}
        mutations.append(("unreviewed blocker", unreviewed))

        malformed_hash = shadow_campaign_cli._result_payload("run", _result())
        malformed_hash["segment_result_hashes"][SEGMENT_IDS[0]] = "B" * 64
        mutations.append(("malformed hash", malformed_hash))

        wrong_order = shadow_campaign_cli._result_payload("run", _result())
        wrong_order["window_result_hashes"] = {
            "7d": "c" * 64,
            "1d": "c" * 64,
            "30d": "c" * 64,
            "90d": "c" * 64,
        }
        mutations.append(("wrong nested order", wrong_order))

        for name, payload in mutations:
            with self.subTest(name=name):
                emitted, rejected = _emit_direct(payload)
                self.assertIs(emitted, False)
                self.assertEqual(rejected["status"], "blocked")
                self.assertEqual(
                    rejected["blockers"],
                    ["campaign_result_serialization_failed"],
                )

    def test_failure_schema_rejects_bool_counter_and_unreviewed_stage(self):
        bool_counter = shadow_campaign_cli._failure_payload(
            "run",
            "campaign_operation_failed_closed",
            failure_stage="target_or_runtime",
        )
        bool_counter["processed_event_count"] = True
        unreviewed_stage = shadow_campaign_cli._failure_payload(
            "run",
            "campaign_operation_failed_closed",
            failure_stage="benign_stage",
        )
        for payload in (bool_counter, unreviewed_stage):
            emitted, rejected = _emit_direct(payload)
            self.assertIs(emitted, False)
            self.assertEqual(rejected["failure_stage"], "serialization")


if __name__ == "__main__":
    unittest.main()
