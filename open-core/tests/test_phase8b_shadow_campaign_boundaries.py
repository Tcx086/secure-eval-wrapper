from __future__ import annotations

import ast
from dataclasses import fields, replace
import inspect
import re
import socket
import unittest
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

from secure_eval_wrapper.live.shadow_campaign_accounts import (
    full_90d_synthetic_account_timeline,
    scenario_account_payload,
    synthetic_account_snapshot_for_event,
    synthetic_account_timeline_sha256,
)
from secure_eval_wrapper.live.shadow_campaign_corpus import (
    calculate_shadow_campaign_corpus_hashes,
    iter_compact_shadow_campaign_events,
    iter_shadow_campaign_events,
)
from secure_eval_wrapper.live.shadow_campaign_models import (
    ShadowCampaignSegment,
    ShadowCampaignSpec,
    SyntheticAccountTimelineSnapshot,
)
from secure_eval_wrapper.live.shadow_campaign_runtime import (
    ShadowCampaignRuntime,
    campaign_scenario_for_event,
    derive_shadow_campaign_run_id,
)
from secure_eval_wrapper.live.shadow_campaign_verifier import _bounded_inputs
from secure_eval_wrapper.live.shadow_repository import (
    MemoryShadowRepository,
    validate_shadow_campaign_database_name,
)
from secure_eval_wrapper.live.shadow_runtime import (
    GeneratedShadowScenarioSpec,
    ShadowAuthorityError,
)
from phase8b_shadow_test_support import TEST_REPOSITORY_SHA

_FORBIDDEN_IMPORT_AUTHORITY_TOKENS = (
    "broker",
    "submitorder",
    "cancelorder",
    "okxlive",
    "authenticatedvenue",
    "credential",
    "authenticatedproof",
    "operatorbootstrap",
    "withdraw",
    "transfer",
    "borrow",
    "leverage",
    "derivative",
    "productionfix",
    "fixtransport",
    "arbitraryendpoint",
    "httpclient",
    "httptransport",
    "transport",
    "urllib",
    "requests",
    "socket",
)
_FORBIDDEN_DEPENDENCY_ATTRIBUTES = (
    "transport",
    "http_client",
    "authenticated_venue",
    "production_broker",
    "credential_resolver",
    "operator_database_connector",
    "authenticated_proof_runner",
    "operator_bootstrap_executor",
    "authenticated_endpoint_transport",
    "arbitrary_endpoint_transport",
    "operator_database_connection",
    "fix_transport",
    "production_fix_transport",
    "leverage",
    "derivatives",
    "production_fix",
    "submit_order",
    "cancel_order",
    "withdraw",
    "transfer",
    "borrow",
    "set_leverage",
    "send",
    "request_endpoint",
    "resolve_credentials",
    "connect_operator_database",
)


def _canonical_authority_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _imported_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
                if alias.asname:
                    names.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.add(module)
            for alias in node.names:
                names.add(alias.name)
                names.add(f"{module}.{alias.name}")
                if alias.asname:
                    names.add(alias.asname)
    return names


def _forbidden_import_names(tree: ast.AST) -> set[str]:
    return {
        name
        for name in _imported_names(tree)
        if any(
            token in _canonical_authority_name(name)
            for token in _FORBIDDEN_IMPORT_AUTHORITY_TOKENS
        )
    }


class Phase8BShadowCampaignBoundaryTests(unittest.TestCase):
    def test_campaign_runtime_modules_exclude_write_and_authenticated_imports(self):
        directory = Path(inspect.getsourcefile(ShadowCampaignRuntime)).parent
        campaign_modules = sorted(directory.glob("shadow_campaign_*.py"))
        self.assertGreaterEqual(len(campaign_modules), 8)
        for path in campaign_modules:
            with self.subTest(filename=path.name):
                source = path.read_text(encoding="utf-8")
                tree = ast.parse(source)
                self.assertEqual(_forbidden_import_names(tree), set())
                dynamic_calls = {
                    node.func.id
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in {"__import__", "eval", "exec"}
                }
                dynamic_calls.update(
                    node.func.attr
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                )
                self.assertFalse(dynamic_calls)

    def test_import_scan_covers_modules_symbols_and_aliases(self):
        attacks = (
            "import socket as harmless_name",
            "from safe.module import ProductionBroker",
            "from safe.module import harmless as submit_order",
            "from safe.module import CallableTransport",
            "from safe.module import CredentialResolver as harmless_name",
            "from safe.module import OperatorBootstrapExecutor",
            "from safe.module import ProductionFixTransport",
        )
        for source in attacks:
            with self.subTest(source=source):
                forbidden = _forbidden_import_names(ast.parse(source))
                self.assertTrue(forbidden)

    def test_forbidden_dependencies_fail_before_corpus_iteration(self):
        spec, timeline = _bounded_inputs(segment_count=1, events_per_segment=2)

        class ForgedRepository(MemoryShadowRepository):
            pass

        dependencies = (object(), ForgedRepository(), lambda: None)
        with patch(
            "secure_eval_wrapper.live.shadow_campaign_runtime.iter_shadow_campaign_events",
            side_effect=AssertionError("corpus iteration forbidden"),
        ):
            for dependency in dependencies:
                with self.subTest(dependency=type(dependency).__name__):
                    with self.assertRaises(ShadowAuthorityError):
                        ShadowCampaignRuntime(
                            dependency,
                            TEST_REPOSITORY_SHA,
                            spec=spec,
                            account_timeline=timeline,
                        )

            repository = MemoryShadowRepository()
            repository.submit_order = lambda: None
            with self.assertRaises(ShadowAuthorityError):
                ShadowCampaignRuntime(
                    repository,
                    TEST_REPOSITORY_SHA,
                    spec=spec,
                    account_timeline=timeline,
                )

            for name in _FORBIDDEN_DEPENDENCY_ATTRIBUTES:
                for injected in (object(), lambda: None):
                    repository = MemoryShadowRepository()
                    setattr(repository, name, injected)
                    with self.subTest(
                        injected_attribute=name,
                        callable=callable(injected),
                    ):
                        with self.assertRaises(ShadowAuthorityError):
                            ShadowCampaignRuntime(
                                repository,
                                TEST_REPOSITORY_SHA,
                                spec=spec,
                                account_timeline=timeline,
                            )

    def test_segment_subclass_authority_fails_before_hash_or_event_access(self):
        spec, timeline = _bounded_inputs(segment_count=1, events_per_segment=2)
        base = spec.segments[0]

        class EvilSegment(ShadowCampaignSegment):
            submit_order = staticmethod(lambda: None)

            @property
            def canonical_payload(self):
                raise RuntimeError("forbidden segment property was executed")

        evil = EvilSegment(
            segment_id=base.segment_id,
            segment_index=base.segment_index,
            regime=base.regime,
            start_event_index=base.start_event_index,
            event_count=base.event_count,
            seed=base.seed,
            generator_parameters=base.generator_parameters,
        )
        with self.assertRaises(ValueError):
            replace(spec, segments=(evil,))

        # Defense in depth: even a frozen-dataclass bypass cannot make the
        # runtime or direct generator read a hostile nested property.
        forged = replace(spec)
        object.__setattr__(forged, "segments", (evil,))
        with self.assertRaises(TypeError):
            tuple(iter_shadow_campaign_events(forged, stop_index=0))
        with self.assertRaises(TypeError):
            full_90d_synthetic_account_timeline(forged)

        with patch(
            "secure_eval_wrapper.live.shadow_campaign_runtime."
            "iter_shadow_campaign_events",
            side_effect=AssertionError("corpus iteration forbidden"),
        ):
            with self.assertRaises(ShadowAuthorityError):
                ShadowCampaignRuntime(
                    MemoryShadowRepository(),
                    TEST_REPOSITORY_SHA,
                    spec=forged,
                    account_timeline=timeline,
                )

        class EvilSpec(ShadowCampaignSpec):
            submit_order = staticmethod(lambda: None)

        outer = EvilSpec(
            **{
                field.name: getattr(spec, field.name)
                for field in fields(ShadowCampaignSpec)
            }
        )
        with self.assertRaises(TypeError):
            tuple(iter_shadow_campaign_events(outer, stop_index=0))
        with self.assertRaises(ShadowAuthorityError):
            ShadowCampaignRuntime(
                MemoryShadowRepository(),
                TEST_REPOSITORY_SHA,
                spec=outer,
                account_timeline=timeline,
            )

    def test_armed_spec_subclass_is_rejected_before_any_attribute_read(self):
        spec, _ = _bounded_inputs(segment_count=1, events_per_segment=2)

        class ArmedEvilSpec(ShadowCampaignSpec):
            armed = False
            attribute_reads = 0

            def __getattribute__(self, name):
                if ArmedEvilSpec.armed:
                    ArmedEvilSpec.attribute_reads += 1
                    raise AssertionError(
                        f"forbidden EvilSpec attribute read: {name}"
                    )
                return super().__getattribute__(name)

        evil = ArmedEvilSpec(
            **{
                field.name: getattr(spec, field.name)
                for field in fields(ShadowCampaignSpec)
            }
        )
        ArmedEvilSpec.armed = True
        operations = (
            (
                "account_timeline",
                lambda: full_90d_synthetic_account_timeline(evil),
            ),
            (
                "event_stream",
                lambda: tuple(iter_shadow_campaign_events(evil, stop_index=0)),
            ),
            (
                "compact_stream",
                lambda: iter_compact_shadow_campaign_events(spec=evil),
            ),
            (
                "corpus_hashes",
                lambda: calculate_shadow_campaign_corpus_hashes(
                    evil, event_limit=1
                ),
            ),
        )
        for label, operation in operations:
            ArmedEvilSpec.attribute_reads = 0
            with self.subTest(operation=label):
                with self.assertRaisesRegex(TypeError, "exact ShadowCampaignSpec"):
                    operation()
                self.assertEqual(ArmedEvilSpec.attribute_reads, 0)

    def test_account_helpers_reject_snapshot_subclass_before_properties(self):
        class EvilSnapshot(SyntheticAccountTimelineSnapshot):
            property_reads = 0

            @property
            def effective_start_event_index(self):
                EvilSnapshot.property_reads += 1
                raise AssertionError("forbidden start property executed")

            @property
            def effective_end_event_index(self):
                EvilSnapshot.property_reads += 1
                raise AssertionError("forbidden end property executed")

            @property
            def timeline_entry_sha256(self):
                EvilSnapshot.property_reads += 1
                raise AssertionError("forbidden hash property executed")

            @property
            def runtime_payload(self):
                EvilSnapshot.property_reads += 1
                raise AssertionError("forbidden payload property executed")

        evil = object.__new__(EvilSnapshot)
        for label, operation in (
            ("timeline_hash", lambda: synthetic_account_timeline_sha256((evil,))),
            (
                "event_lookup",
                lambda: synthetic_account_snapshot_for_event(0, (evil,)),
            ),
            ("scenario_projection", lambda: scenario_account_payload(evil)),
        ):
            EvilSnapshot.property_reads = 0
            with self.subTest(operation=label):
                with self.assertRaises(TypeError):
                    operation()
                self.assertEqual(EvilSnapshot.property_reads, 0)

    def test_account_helpers_reject_iterable_callable_and_tuple_subclass_unread(self):
        spec, timeline = _bounded_inputs(segment_count=1, events_per_segment=2)

        class EvilInput:
            iter_calls = 0
            call_calls = 0

            def __iter__(self):
                EvilInput.iter_calls += 1
                raise AssertionError("forbidden iterator executed")

            def __call__(self):
                EvilInput.call_calls += 1
                raise AssertionError("forbidden callable executed")

        injected = EvilInput()
        for label, operation in (
            ("spec", lambda: full_90d_synthetic_account_timeline(injected)),
            ("timeline_hash", lambda: synthetic_account_timeline_sha256(injected)),
            (
                "event_lookup",
                lambda: synthetic_account_snapshot_for_event(0, injected),
            ),
            ("snapshot", lambda: scenario_account_payload(injected)),
        ):
            with self.subTest(operation=label):
                with self.assertRaises(TypeError):
                    operation()
        self.assertEqual(EvilInput.iter_calls, 0)
        self.assertEqual(EvilInput.call_calls, 0)

        class EvilTuple(tuple):
            iterator_calls = 0

            def __iter__(self):
                EvilTuple.iterator_calls += 1
                raise AssertionError("forbidden tuple-subclass iterator executed")

        evil_timeline = EvilTuple(timeline)
        for operation in (
            lambda: synthetic_account_timeline_sha256(evil_timeline),
            lambda: synthetic_account_snapshot_for_event(0, evil_timeline),
        ):
            with self.assertRaisesRegex(TypeError, "exact tuple"):
                operation()
        forged_spec = replace(spec)
        object.__setattr__(forged_spec, "segments", EvilTuple(spec.segments))
        with self.assertRaisesRegex(TypeError, "exact tuple"):
            full_90d_synthetic_account_timeline(forged_spec)
        self.assertEqual(EvilTuple.iterator_calls, 0)

        forged_snapshot = replace(timeline[0])
        object.__setattr__(forged_snapshot, "runtime_payload", injected)
        with self.assertRaisesRegex(TypeError, "sealed canonical mapping"):
            scenario_account_payload(forged_snapshot)
        self.assertEqual(EvilInput.iter_calls, 0)
        self.assertEqual(EvilInput.call_calls, 0)

        class EvilMapping(dict):
            traversal_calls = 0

            def _reject(self, *_args, **_kwargs):
                EvilMapping.traversal_calls += 1
                raise AssertionError("forbidden mapping traversal executed")

            __iter__ = _reject
            __getitem__ = _reject
            __len__ = _reject
            get = _reject
            items = _reject
            keys = _reject
            values = _reject

        unsealed_payload = MappingProxyType(EvilMapping())
        unsealed_snapshot = replace(timeline[0])
        object.__setattr__(
            unsealed_snapshot,
            "runtime_payload",
            unsealed_payload,
        )
        with self.assertRaisesRegex(TypeError, "sealed canonical mapping"):
            scenario_account_payload(unsealed_snapshot)
        with self.assertRaisesRegex(TypeError, "sealed canonical mapping"):
            synthetic_account_timeline_sha256((unsealed_snapshot,))
        self.assertEqual(EvilMapping.traversal_calls, 0)

    def test_account_lookup_rejects_int_subclass_before_comparison(self):
        class EvilInt(int):
            comparisons = 0

            def _reject(self, _other):
                EvilInt.comparisons += 1
                raise AssertionError("forbidden integer comparison executed")

            __lt__ = _reject
            __le__ = _reject
            __gt__ = _reject
            __ge__ = _reject
            __eq__ = _reject
            __ne__ = _reject

        with self.assertRaisesRegex(ValueError, "non-negative integer"):
            synthetic_account_snapshot_for_event(EvilInt(0))
        self.assertEqual(EvilInt.comparisons, 0)

    def test_nested_regime_or_expectation_metadata_is_rejected_before_persistence(self):
        spec, timeline = _bounded_inputs(segment_count=1, events_per_segment=2)
        event = next(iter_shadow_campaign_events(spec, stop_index=1))
        account = synthetic_account_snapshot_for_event(0, timeline)
        scenario = campaign_scenario_for_event(event, account)
        repository = MemoryShadowRepository()
        runtime = ShadowCampaignRuntime(
            repository,
            TEST_REPOSITORY_SHA,
            spec=spec,
            account_timeline=timeline,
        )
        run_id = derive_shadow_campaign_run_id(
            campaign_id=spec.campaign_id,
            event_index=event.event_index,
            event_sha256=event.event_sha256,
            synthetic_account_snapshot_sha256=account.snapshot_sha256,
            repository_sha=TEST_REPOSITORY_SHA,
            campaign_spec_sha256=spec.spec_sha256,
        )
        for forbidden_key in (
            "expected_result",
            "Expected_Result",
            "ReGiMe",
            "REGIME_LABEL",
        ):
            market = dict(scenario.market_payload)
            market["nested"] = {forbidden_key: "accepted"}
            forbidden = GeneratedShadowScenarioSpec(
                scenario.scenario_id,
                scenario.category,
                scenario.account_payload,
                market,
                scenario.request_payload,
            )
            with (
                self.subTest(forbidden_key=forbidden_key),
                patch.object(
                    runtime._runtime,
                    "_run_validated_input",
                    side_effect=AssertionError("policy execution reached"),
                ),
            ):
                with self.assertRaises(ShadowAuthorityError):
                    runtime._runtime.run_generated_fixture_event(
                        forbidden,
                        campaign_event_hash=event.event_sha256,
                        timeframe="5m",
                        shadow_run_id=run_id,
                    )
        self.assertEqual(repository.row_counts()["audit.run_manifests"], 0)

    def test_generated_scenario_cannot_inject_callable_production_authority(self):
        spec, timeline = _bounded_inputs(segment_count=1, events_per_segment=2)
        event = next(iter_shadow_campaign_events(spec, stop_index=1))
        account = synthetic_account_snapshot_for_event(0, timeline)
        scenario = campaign_scenario_for_event(event, account)
        repository = MemoryShadowRepository()
        runtime = ShadowCampaignRuntime(
            repository,
            TEST_REPOSITORY_SHA,
            spec=spec,
            account_timeline=timeline,
        )
        run_id = derive_shadow_campaign_run_id(
            campaign_id=spec.campaign_id,
            event_index=event.event_index,
            event_sha256=event.event_sha256,
            synthetic_account_snapshot_sha256=account.snapshot_sha256,
            repository_sha=TEST_REPOSITORY_SHA,
            campaign_spec_sha256=spec.spec_sha256,
        )
        for authority_name in (
            "production_broker",
            "transport",
            "credential_resolver",
            "authenticated_venue",
            "operator_database_connection",
            "submit_order",
            "cancel_order",
        ):
            request = dict(scenario.request_payload)
            request["nested_authority"] = {authority_name: lambda: None}
            forged = GeneratedShadowScenarioSpec(
                scenario.scenario_id,
                scenario.category,
                scenario.account_payload,
                scenario.market_payload,
                request,
            )
            with (
                self.subTest(authority_name=authority_name),
                patch.object(
                    runtime._runtime,
                    "_run_validated_input",
                    side_effect=AssertionError("policy execution reached"),
                ),
            ):
                with self.assertRaises(ShadowAuthorityError):
                    runtime._runtime.run_generated_fixture_event(
                        forged,
                        campaign_event_hash=event.event_sha256,
                        timeframe="5m",
                        shadow_run_id=run_id,
                    )
        self.assertEqual(repository.row_counts()["audit.run_manifests"], 0)

    def test_generated_campaign_is_socket_file_and_environment_free(self):
        spec, timeline = _bounded_inputs(segment_count=1, events_per_segment=2)
        runtime = ShadowCampaignRuntime(
            MemoryShadowRepository(),
            TEST_REPOSITORY_SHA,
            spec=spec,
            account_timeline=timeline,
        )
        with (
            patch.object(socket, "socket", side_effect=AssertionError("socket forbidden")),
            patch("builtins.open", side_effect=AssertionError("file forbidden")),
            patch("os.getenv", side_effect=AssertionError("environment forbidden")),
        ):
            result = runtime.run()
        self.assertTrue(result.complete)
        self.assertEqual(result.safety_facts.network_read_count, 0)
        self.assertEqual(result.safety_facts.network_write_count, 0)
        self.assertEqual(result.safety_facts.credential_read_count, 0)

    def test_campaign_database_prefix_is_narrower_than_general_shadow_prefix(self):
        accepted = "secure_eval_phase8b_shadow_campaign_test"
        self.assertEqual(validate_shadow_campaign_database_name(accepted), accepted)
        for rejected in (
            "secure_eval_phase8b_shadow_test",
            "secure_eval_phase8b_shadow_campaign_",
            "secure_eval_phase8b_shadow_campaign_Test",
            "secure_eval_phase8b_shadow_campaign_test-with-dash",
        ):
            with self.subTest(database=rejected):
                with self.assertRaises(PermissionError):
                    validate_shadow_campaign_database_name(rejected)


if __name__ == "__main__":
    unittest.main()
