from __future__ import annotations

import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from uuid import uuid4

from secure_eval_wrapper.live.shadow_campaign_accounts import (
    synthetic_account_snapshot_for_event,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    iter_shadow_campaign_events,
)
from secure_eval_wrapper.live.shadow_campaign_models import campaign_event_id
from secure_eval_wrapper.live.migration_catalog import (
    CANONICAL_MIGRATION_ROWS,
)
from secure_eval_wrapper.live.shadow_campaign_runtime import (
    ShadowCampaignInjectedCrash,
    ShadowCampaignOperationFailure,
    ShadowCampaignRuntime,
    ShadowCampaignSpecConflict,
    campaign_scenario_for_event,
    derive_shadow_campaign_run_id,
)
from secure_eval_wrapper.live.shadow_campaign_verifier import (
    _bounded_inputs,
    _run_ids,
)
from secure_eval_wrapper.live.shadow_repository import (
    MIGRATION_0026_SHA256,
    PostgresShadowRepository,
    validate_shadow_campaign_database_name,
)


RUN = os.environ.get("RUN_POSTGRES_INTEGRATION", "").lower() == "true"
ROOT = Path(__file__).resolve().parents[2]
MIGRATOR = ROOT / "open-core" / "scripts" / "apply_postgres_migrations.py"
REPOSITORY_SHA = "a" * 40


@unittest.skipUnless(RUN, "requires real PostgreSQL 16")
class Phase8BShadowCampaignPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql

        suffix = uuid4().hex[:8]
        cls.databases = {
            "primary": validate_shadow_campaign_database_name(
                f"secure_eval_phase8b_shadow_campaign_p_{suffix}"
            ),
            "restart": validate_shadow_campaign_database_name(
                f"secure_eval_phase8b_shadow_campaign_r_{suffix}"
            ),
            "concurrent": validate_shadow_campaign_database_name(
                f"secure_eval_phase8b_shadow_campaign_c_{suffix}"
            ),
        }
        cls.base = {
            "host": os.environ["POSTGRES_HOST"],
            "port": int(os.environ["POSTGRES_PORT"]),
            "user": os.environ["POSTGRES_USER"],
            "password": os.environ["POSTGRES_PASSWORD"],
            "sslmode": os.environ.get("POSTGRES_SSLMODE", "disable"),
        }
        subprocess.run(
            [
                sys.executable,
                str(MIGRATOR),
                "--database",
                cls.databases["primary"],
                "--create-database",
            ],
            cwd=ROOT,
            env=os.environ.copy(),
            check=True,
            capture_output=True,
            text=True,
        )
        admin = psycopg.connect(**cls.base, dbname="postgres", autocommit=True)
        try:
            with admin.cursor() as cursor:
                for key in ("restart", "concurrent"):
                    cursor.execute(
                        sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                            sql.Identifier(cls.databases[key]),
                            sql.Identifier(cls.databases["primary"]),
                        )
                    )
        finally:
            admin.close()

    @classmethod
    def tearDownClass(cls):
        import psycopg
        from psycopg import sql

        admin = psycopg.connect(**cls.base, dbname="postgres", autocommit=True)
        try:
            with admin.cursor() as cursor:
                for name in cls.databases.values():
                    validate_shadow_campaign_database_name(name)
                    cursor.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname=%s AND pid<>pg_backend_pid()",
                        (name,),
                    )
                    cursor.execute(
                        sql.SQL("DROP DATABASE IF EXISTS {}").format(
                            sql.Identifier(name)
                        )
                    )
        finally:
            admin.close()

    @classmethod
    def connect(cls, key):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(
            **cls.base,
            dbname=cls.databases[key],
            row_factory=dict_row,
        )

    @classmethod
    def runtime(cls, key, spec, timeline):
        connection = cls.connect(key)
        repository = PostgresShadowRepository(
            connection,
            expected_database=cls.databases[key],
            expected_host=cls.base["host"],
        )
        return connection, ShadowCampaignRuntime(
            repository,
            REPOSITORY_SHA,
            spec=spec,
            account_timeline=timeline,
        )

    def setUp(self):
        for key in self.databases:
            connection = self.connect(key)
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "DELETE FROM audit.run_manifests "
                        "WHERE storage_ref='phase8b_shadow_assurance'"
                    )
                connection.commit()
            finally:
                connection.close()

    def test_2016_event_run_replay_restart_and_earliest_gap_resume(self):
        bounded_spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-2016-v1",
            segment_count=1,
            events_per_segment=2_016,
        )
        spec = replace(
            bounded_spec,
            equivalent_duration_days=7,
            window_labels=("7d",),
            window_event_counts=(2_016,),
        )
        connection, runtime = self.runtime("restart", spec, timeline)
        baseline = runtime.run()
        self.assertTrue(baseline.complete)
        self.assertEqual(baseline.persisted_count, 2_016)
        self.assertEqual(spec.equivalent_duration_days, 7)
        self.assertEqual(
            tuple(label for label, _ in baseline.window_result_hashes),
            ("7d",),
        )
        self.assertEqual(
            runtime.repository.row_counts()["audit.run_manifests"], 2_016
        )
        connection.close()

        connection, restarted = self.runtime("restart", spec, timeline)
        progress = restarted.inspect()
        replayed = restarted.replay()
        self.assertTrue(progress.complete)
        self.assertEqual(replayed.replay_count, 2_016)
        self.assertEqual(replayed.persisted_count, 0)
        self.assertEqual(
            replayed.campaign_result_sha256, baseline.campaign_result_sha256
        )
        run_ids = _run_ids(spec, timeline, REPOSITORY_SHA)
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM audit.run_manifests WHERE run_id=%s",
                (run_ids[1_008],),
            )
        connection.commit()
        connection.close()

        connection, gap_runtime = self.runtime("restart", spec, timeline)
        gap = gap_runtime.inspect()
        self.assertEqual(gap.first_missing_index, 1_008)
        self.assertEqual(gap.completed_prefix_count, 1_008)
        resumed = gap_runtime.resume()
        self.assertTrue(resumed.complete)
        self.assertEqual(resumed.persisted_count, 1)
        self.assertEqual(resumed.replay_count, 2_016 - 1_009)
        self.assertEqual(
            resumed.campaign_result_sha256, baseline.campaign_result_sha256
        )
        self.assertEqual(
            gap_runtime.repository.row_counts()["audit.run_manifests"], 2_016
        )
        connection.close()

    def test_same_campaign_id_different_spec_conflicts_without_new_rows(self):
        spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-conflict-v1",
            segment_count=1,
            events_per_segment=24,
        )
        connection, runtime = self.runtime("primary", spec, timeline)
        runtime.run()
        changed_segment = replace(
            spec.segments[0], seed=spec.segments[0].seed + 1
        )
        changed_spec = replace(spec, segments=(changed_segment,))
        with self.assertRaises(ShadowCampaignSpecConflict):
            ShadowCampaignRuntime(
                runtime.repository,
                REPOSITORY_SHA,
                spec=changed_spec,
                account_timeline=timeline,
            ).run()
        self.assertEqual(
            runtime.repository.row_counts()["audit.run_manifests"], 24
        )
        connection.close()

    def test_same_logical_event_rejects_changed_repository_authority(self):
        spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-logical-authority-v1",
            segment_count=1,
            events_per_segment=24,
        )
        connection, runtime = self.runtime("primary", spec, timeline)
        runtime.run()
        connection.close()

        connection = self.connect("primary")
        repository = PostgresShadowRepository(
            connection,
            expected_database=self.databases["primary"],
            expected_host=self.base["host"],
        )
        changed_repository_runtime = ShadowCampaignRuntime(
            repository,
            "b" * 40,
            spec=spec,
            account_timeline=timeline,
        )
        try:
            with self.assertRaises(ShadowCampaignSpecConflict):
                changed_repository_runtime.run()
            self.assertEqual(
                repository.row_counts()["audit.run_manifests"], 24
            )
        finally:
            connection.close()

    def test_canonical_extra_event_authority_is_never_ignored(self):
        spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-extra-authority-v1",
            segment_count=1,
            events_per_segment=24,
        )
        connection, runtime = self.runtime("primary", spec, timeline)
        runtime.run()
        event = next(iter_shadow_campaign_events(spec, stop_index=1))
        account = synthetic_account_snapshot_for_event(0, timeline)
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
            repository_sha=REPOSITORY_SHA,
            campaign_spec_sha256=spec.spec_sha256,
        )
        with runtime.repository.campaign_authority(spec.campaign_id):
            runtime._runtime.run_generated_fixture_event(
                campaign_scenario_for_event(extra_event, account),
                campaign_event_hash=extra_event.event_sha256,
                timeframe=extra_event.timeframe,
                shadow_run_id=extra_run_id,
            )
        self.assertEqual(
            runtime.repository.row_counts()["audit.run_manifests"], 25
        )
        with self.assertRaises(ShadowCampaignSpecConflict):
            runtime.inspect()
        with self.assertRaises(ShadowCampaignSpecConflict):
            runtime.verify()
        connection.close()

    def test_matching_campaign_corruption_fails_closed_without_repair(self):
        spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-corruption-v1",
            segment_count=1,
            events_per_segment=24,
        )
        connection, runtime = self.runtime("primary", spec, timeline)
        runtime.run()
        run_id = _run_ids(spec, timeline, REPOSITORY_SHA)[7]
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE audit.run_manifests SET manifest_jsonb="
                "jsonb_set(manifest_jsonb,'{bundle_hash}',to_jsonb(%s::text),false) "
                "WHERE run_id=%s",
                ("0" * 64, run_id),
            )
        connection.commit()
        for operation in (
            runtime.inspect,
            runtime.run,
            runtime.resume,
            runtime.replay,
        ):
            with self.subTest(operation=operation.__name__):
                with self.assertRaises(ShadowCampaignOperationFailure) as caught:
                    operation()
                self.assertEqual(
                    caught.exception.failure_stage, "repository_validation"
                )
                self.assertEqual(
                    caught.exception.progress["first_missing_index"], 7
                )
                self.assertEqual(caught.exception.progress["processed_event_count"], 0)
                self.assertEqual(caught.exception.progress["committed_row_count"], 0)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT manifest_jsonb->>'bundle_hash' AS bundle_hash "
                "FROM audit.run_manifests WHERE run_id=%s",
                (run_id,),
            )
            row = cursor.fetchone()
        connection.rollback()
        self.assertEqual(row["bundle_hash"], "0" * 64)
        self.assertEqual(runtime.repository.row_counts()["audit.run_manifests"], 24)
        connection.close()

    def test_exact_postgresql16_disposable_target_and_immutable_catalog(self):
        connection = self.connect("primary")
        try:
            repository = PostgresShadowRepository(
                connection,
                expected_database=self.databases["primary"],
                expected_host=self.base["host"],
            )
            self.assertEqual(repository.authoritative_storage, "PostgreSQL")
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT current_database() AS database_name, "
                    "current_setting('server_version_num')::integer "
                    "AS server_version_num"
                )
                identity = cursor.fetchone()
                cursor.execute(
                    "SELECT migration_id,filename,sha256::text AS sha256 "
                    "FROM audit.schema_migrations ORDER BY migration_id"
                )
                migrations = tuple(cursor.fetchall())
            connection.rollback()
            self.assertEqual(identity["database_name"], self.databases["primary"])
            self.assertGreaterEqual(identity["server_version_num"], 160_000)
            self.assertLess(identity["server_version_num"], 170_000)
            self.assertEqual(
                tuple(
                    (row["migration_id"], row["filename"], row["sha256"])
                    for row in migrations
                ),
                CANONICAL_MIGRATION_ROWS,
            )
            self.assertEqual(migrations[-1]["sha256"], MIGRATION_0026_SHA256)
        finally:
            connection.close()

    def test_two_connection_run_and_resume_are_idempotent(self):
        spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-concurrent-v1",
            segment_count=2,
            events_per_segment=12,
        )
        seed_connection, seed = self.runtime("concurrent", spec, timeline)
        seed.run(stop_index=5)
        seed_connection.close()
        left_connection, left = self.runtime("concurrent", spec, timeline)
        right_connection, right = self.runtime("concurrent", spec, timeline)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                run_future = pool.submit(left.run)
                resume_future = pool.submit(right.resume)
                outcomes = (run_future.result(), resume_future.result())
            self.assertTrue(all(result.complete for result in outcomes))
            self.assertEqual(
                outcomes[0].campaign_result_sha256,
                outcomes[1].campaign_result_sha256,
            )
            self.assertEqual(
                left.repository.row_counts()["audit.run_manifests"], 24
            )
        finally:
            left_connection.close()
            right_connection.close()

    def test_same_repository_instance_and_connection_serialize_two_threads(self):
        spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-one-connection-v1",
            segment_count=2,
            events_per_segment=12,
        )
        connection, left = self.runtime("concurrent", spec, timeline)
        right = ShadowCampaignRuntime(
            left.repository,
            REPOSITORY_SHA,
            spec=spec,
            account_timeline=timeline,
        )
        start = Barrier(2)

        def execute(operation):
            start.wait(timeout=10)
            return operation()

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = (
                    pool.submit(execute, left.run),
                    pool.submit(execute, right.resume),
                )
                outcomes = tuple(future.result(timeout=60) for future in futures)
            self.assertTrue(all(result.complete for result in outcomes))
            self.assertEqual(
                {result.campaign_result_sha256 for result in outcomes},
                {outcomes[0].campaign_result_sha256},
            )
            self.assertEqual(
                sorted(result.persisted_count for result in outcomes),
                [0, spec.event_count],
            )
            self.assertEqual(
                sorted(result.replay_count for result in outcomes),
                [0, spec.event_count],
            )
            self.assertEqual(
                left.repository.row_counts()["audit.run_manifests"],
                spec.event_count,
            )
        finally:
            connection.close()

    def test_two_connection_same_campaign_id_different_spec_has_one_authority(self):
        spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-concurrent-spec-v1",
            segment_count=2,
            events_per_segment=12,
        )
        changed_spec = replace(
            spec,
            segments=(
                replace(spec.segments[0], seed=spec.segments[0].seed + 1),
                spec.segments[1],
            ),
        )
        left_connection, left = self.runtime("concurrent", spec, timeline)
        right_connection, right = self.runtime(
            "concurrent", changed_spec, timeline
        )
        start = Barrier(2)

        def execute(candidate):
            start.wait(timeout=10)
            try:
                return "complete", candidate.run()
            except ShadowCampaignSpecConflict:
                return "conflict", None

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = (pool.submit(execute, left), pool.submit(execute, right))
                outcomes = tuple(future.result(timeout=60) for future in futures)
            self.assertCountEqual(
                (status for status, _ in outcomes),
                ("complete", "conflict"),
            )
            winning_result = next(
                result for status, result in outcomes if status == "complete"
            )
            self.assertIsNotNone(winning_result)
            self.assertTrue(winning_result.complete)
            winning_spec_sha256 = (
                spec.spec_sha256
                if outcomes[0][0] == "complete"
                else changed_spec.spec_sha256
            )
            self.assertEqual(
                left.repository.observed_campaign_spec_hashes(spec.campaign_id),
                frozenset({winning_spec_sha256}),
            )
            self.assertEqual(
                left.repository.row_counts()["audit.run_manifests"],
                spec.event_count,
            )
        finally:
            left_connection.close()
            right_connection.close()

    def test_campaign_postcommit_crash_recovers_in_fresh_process(self):
        spec, timeline = _bounded_inputs(
            campaign_id="phase8b-shadow-pg-crash-v1",
            segment_count=1,
            events_per_segment=12,
        )
        connection, runtime = self.runtime("primary", spec, timeline)
        with self.assertRaises(ShadowCampaignInjectedCrash) as caught:
            runtime.run(
                crash_at="after_event_bundle_commit",
                crash_event_index=4,
            )
        self.assertEqual(caught.exception.progress["committed_row_count"], 5)
        self.assertIs(caught.exception.progress["complete"], False)
        self.assertIsNone(caught.exception.progress["campaign_result_sha256"])
        self.assertEqual(caught.exception.progress["network_write_count"], 0)
        self.assertEqual(caught.exception.progress["production_write_count"], 0)
        connection.close()

        connection, restarted = self.runtime("primary", spec, timeline)
        self.assertEqual(restarted.inspect().first_missing_index, 5)
        recovered = restarted.resume()
        self.assertTrue(recovered.complete)
        replayed = restarted.replay()
        self.assertEqual(replayed.persisted_count, 0)
        self.assertEqual(replayed.replay_count, spec.event_count)
        self.assertEqual(
            replayed.campaign_result_sha256,
            recovered.campaign_result_sha256,
        )
        self.assertEqual(
            restarted.repository.row_counts()["audit.run_manifests"], 12
        )
        connection.close()


if __name__ == "__main__":
    unittest.main()
