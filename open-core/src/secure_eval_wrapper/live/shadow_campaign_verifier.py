"""Executable assurance verifier for the historical shadow campaign.

The verifier derives every case result by executing deterministic code.  It accepts
no caller-supplied pass counts, never opens a socket or database, and runs the full
25,920-event baseline plus an exact full replay through ``ShadowCampaignRuntime``.
Full-scale restart, gap, truncation, and lookahead cases preserve exact campaign
semantics; only scale-independent fault cases use explicit bounded specifications.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import re
from threading import Barrier
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .identity import validate_git_commit_sha
from .shadow_campaign_accounts import (
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE,
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
    SYNTHETIC_ACCOUNT_TIMELINE_STATES,
    scenario_account_payload,
    synthetic_account_snapshot_for_event,
    synthetic_account_timeline_sha256,
)
from .shadow_campaign_corpus import (
    FULL_90D_CAMPAIGN_SPEC,
    SHADOW_CAMPAIGN_GENERATOR_SHA256,
    SHADOW_CAMPAIGN_GENERATOR_VERSION,
    SHADOW_CAMPAIGN_VERSION,
    calculate_shadow_campaign_corpus_hashes,
    iter_shadow_campaign_events,
)
from .shadow_campaign_expected_hashes import (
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
    normalized_source_sha256,
    validate_expected_corpus_results,
    validate_expected_hash_manifest,
    validate_generator_source_implementation,
)
from .shadow_campaign_models import (
    ShadowCampaignEvent,
    ShadowCampaignSegment,
    ShadowCampaignSpec,
    SyntheticAccountTimelineSnapshot,
    synthetic_timeline_snapshot_id,
)
from .shadow_repository import (
    MemoryShadowRepository,
    ShadowMemoryStore,
    ShadowPersistenceConflict,
)
from .shadow_campaign_verifier_runtime import (
    compare_actual_runtime_streams,
    execute_actual_runtime_sequence,
    execute_actual_same_run_id_conflict,
    persist_actual_runtime_partition,
)
from .shadow_runtime import RUNTIME_CRASH_POINTS


CAMPAIGN_VERIFIER_VERSION = "phase8b-historical-shadow-campaign-verifier-v1"
POSTGRESQL_CAMPAIGN_NOT_EXECUTED = (
    "POSTGRESQL_CAMPAIGN_NOT_EXECUTED_DURING_ARTIFACT_GENERATION"
)


def _verifier_source_implementation_sha256() -> str:
    source_root = Path(__file__).resolve().parent
    source_hashes = {
        name: normalized_source_sha256((source_root / name).read_bytes())
        for name in (
            "shadow_campaign_verifier.py",
            "shadow_campaign_verifier_runtime.py",
        )
    }
    return sha256_payload(
        {
            "operation": "phase8b-shadow-verifier-source-implementation-v1",
            "normalization": "utf8-bom-stripped-crlf-cr-to-lf-v1",
            "source_sha256s": source_hashes,
        }
    )


VERIFIER_IMPLEMENTATION_SHA256 = _verifier_source_implementation_sha256()

_RESTART_CHECKPOINTS = (
    1,
    17,
    288,
    2_016,
    4_320,
    8_640,
    12_960,
    17_280,
    21_600,
    25_919,
)
_EXPECTED_RUNTIME_CRASH_POINTS = (
    "market_snapshot_normalized",
    "synthetic_account_validated",
    "risk_evaluated",
    "approval_created",
    "manifest_created",
    "before_decision_persist",
    "after_decision_persist_before_summary",
    "before_transaction_commit",
    "after_transaction_commit_before_response",
)
_EXPECTED_CAMPAIGN_CRASH_POINTS = (
    "before_corpus_initialization",
    "after_campaign_spec_validation",
    "before_first_event",
    "after_event_bundle_commit",
    "before_checkpoint_calculation",
    "after_checkpoint_calculation",
    "before_segment_completion",
    "after_segment_completion",
    "before_final_campaign_hash",
    "after_final_hash_before_cli_response",
)
_RESTART_CASES = (
    *(f"restart_checkpoint_{value}" for value in _RESTART_CHECKPOINTS),
    "gap_at_beginning",
    "gap_in_middle",
    "multiple_gaps",
    "later_segment_complete_earlier_missing",
)
_REPLAY_CASES = ("exact_full_replay",)
_MUTATION_CASES = (
    "price",
    "timestamp",
    "spread",
    "instrument_metadata",
    "synthetic_balance",
    "kill_switch",
    "pending_order",
    "daily_loss",
)
_ANTI_LOOKAHEAD_CASES = (
    "future_last_event",
    "next_segment",
    "truncation_prefix",
    "future_account_snapshot",
    "expected_blocker_metadata",
    "canonical_generation_order",
)
_CONCURRENCY_CASES = (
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
_RUNTIME_CRASH_CASES = tuple(
    f"runtime_{point}" for point in _EXPECTED_RUNTIME_CRASH_POINTS
)
_CAMPAIGN_CRASH_CASES = tuple(
    f"campaign_{point}" for point in _EXPECTED_CAMPAIGN_CRASH_POINTS
)
CASE_CATALOGS = MappingProxyType(
    {
        "restart_results": _RESTART_CASES,
        "replay_results": _REPLAY_CASES,
        "mutation_results": _MUTATION_CASES,
        "anti_lookahead_results": _ANTI_LOOKAHEAD_CASES,
        "concurrency_results": _CONCURRENCY_CASES,
        "runtime_crash_results": _RUNTIME_CRASH_CASES,
        "campaign_crash_results": _CAMPAIGN_CRASH_CASES,
    }
)

_SPARSE_RESTART_GAPS = MappingProxyType({
    "gap_at_beginning": (0,),
    "gap_in_middle": (12_960,),
    "multiple_gaps": (288, 8_640, 21_600),
    "later_segment_complete_earlier_missing": (2_159,),
})

# The schema maps each immutable case ID to (ordered fact keys, sorted check keys).
# This is deliberately independent of caller data: self-hashing an ad-hoc all-true
# mapping must never turn it into executable verifier evidence.
def _build_case_result_schemas():
    schemas: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}

    def register(cases, facts, checks):
        fact_keys = tuple(facts)
        check_keys = tuple(sorted(checks))
        for case in cases:
            schemas[case] = (fact_keys, check_keys)

    register(
        _RESTART_CASES[: len(_RESTART_CHECKPOINTS)],
        (
            "checkpoint_event_count",
            "resumed_suffix_event_count",
            "first_missing_index",
            "final_campaign_sha256",
        ),
        (
            "exact_full_scale",
            "partial_run_processed_exact_checkpoint",
            "partial_run_committed_exact_checkpoint",
            "partial_run_replayed_nothing",
            "partial_run_completed_exact_prefix",
            "partial_store_has_exact_rows",
            "partial_run_not_falsely_complete",
            "fresh_process_scanned_full_campaign",
            "fresh_process_reconstructed_from_deep_copied_bundles",
            "fresh_process_detected_exact_prefix",
            "first_missing_is_exact_checkpoint",
            "full_suffix_processed",
            "full_suffix_committed",
            "no_duplicate_authority",
            "resume_complete",
            "final_hash_matches_uninterrupted",
        ),
    )
    register(
        tuple(_SPARSE_RESTART_GAPS),
        ("gaps", "first_missing_index", "resumed_from_event_index"),
        (
            "exact_full_scale",
            "full_repository_scanned",
            "all_non_gap_rows_present",
            "earliest_gap_selected",
            "later_rows_not_treated_as_prefix",
            "later_authority_was_present",
            "resume_processed_full_remaining_range",
            "only_gaps_committed",
            "later_rows_replayed",
            "resume_complete",
            "no_duplicate_authority",
            "final_hash_matches_uninterrupted",
        ),
    )
    register(
        _REPLAY_CASES,
        ("event_count", "campaign_result_sha256"),
        (
            "replay_complete", "all_events_replayed", "no_new_commits",
            "row_count_unchanged", "decision_chain_equal",
            "segment_hashes_equal", "window_hashes_equal",
            "segment_counts_equal", "campaign_hash_equal",
        ),
    )
    register(
        _MUTATION_CASES,
        (
            "mutation_index", "parent_campaign_sha256",
            "parent_policy_chain_sha256", "mutated_policy_chain_sha256",
            "mutation_lineage_sha256",
        ),
        (
            "actual_runtime_rows_complete",
            "logical_event_identity_stable",
            "event_data_hash_classified",
            "event_data_prefix_invariant",
            "policy_input_prefix_invariant",
            "policy_decision_prefix_invariant",
            "policy_summary_prefix_invariant",
            "policy_chain_prefix_invariant",
            "mutation_policy_input_diverged",
            "mutation_policy_decision_diverged",
            "mutation_policy_summary_diverged",
            "canonical_policy_suffix_chain_diverged",
            "temporal_input_not_future",
            "same_logical_run_conflicts",
            "single_authoritative_conflict_row",
            "old_campaign_not_overwritten",
            "explicit_parent_mutation_lineage_bound",
            "no_mutated_campaign_authority_claimed",
            "zero_authority",
        ),
    )
    anti = {
        "future_last_event": (
            ("prefix_event_count",),
            (
                "future_payload_changed", "all_prior_decisions_executed",
                "all_prior_inputs_unchanged", "all_prior_decisions_unchanged",
                "all_prior_chains_unchanged", "only_last_event_changed",
                "account_inputs_unchanged", "both_full_streams_complete",
                "exact_synthetic_account_state_catalog",
                "exact_synthetic_account_ranges",
                "all_accounts_explicitly_synthetic",
                "expected_account_blockers_observed_in_effective_ranges",
                "zero_authority",
            ),
        ),
        "next_segment": (
            ("current_segment_event_count",),
            (
                "next_segment_payload_changed",
                "actual_current_segment_inputs_unchanged",
                "actual_current_segment_decisions_unchanged",
                "actual_current_segment_chain_unchanged",
                "changed_next_event_diverged", "account_inputs_unchanged",
                "both_segments_complete", "zero_authority",
            ),
        ),
        "truncation_prefix": (
            ("event_count",),
            (
                "full_stream_has_exact_campaign",
                "truncated_stream_has_exact_prefix",
                "prefix_event_hashes_equal", "prefix_account_hashes_equal",
                "prefix_input_hashes_equal", "prefix_decision_hashes_equal",
                "prefix_runtime_chains_equal", "zero_authority",
            ),
        ),
        "future_account_snapshot": (
            ("historical_event_count",),
            (
                "future_snapshot_changed", "historical_inputs_unchanged",
                "historical_decisions_unchanged", "historical_chains_unchanged",
                "historical_events_unchanged", "future_account_diverged",
                "both_streams_complete", "zero_authority",
            ),
        ),
        "expected_blocker_metadata": (
            ("runtime_snapshot_sha256",),
            (
                "runtime_hash_unchanged", "metadata_hash_changed",
                "actual_input_unchanged", "actual_decision_unchanged",
                "actual_chain_unchanged",
            ),
        ),
        "canonical_generation_order": (
            ("canonical_event_count",),
            (
                "generation_order_changed", "canonical_order_equal",
                "actual_inputs_equal", "actual_decisions_equal",
                "actual_runtime_chains_equal",
            ),
        ),
    }
    for case, (facts, checks) in anti.items():
        register((case,), facts, checks)

    concurrency = {
        "two_identical_campaign_starts": (
            "both_complete", "one_authority_per_event",
            "final_hash_deterministic", "final_hash_matches_reference",
            "inspect_complete",
        ),
        "run_and_resume": (
            "both_complete", "one_authority_per_event",
            "final_hash_deterministic", "final_hash_matches_reference",
        ),
        "two_resumes": (
            "both_complete", "one_authority_per_event",
            "final_hash_deterministic", "final_hash_matches_reference",
        ),
        "different_event_partitions": (
            "partitions_are_disjoint", "partitions_cover_exact_campaign",
            "each_partition_persisted_exactly_once", "partition_authority_zero",
            "final_complete", "final_hash_deterministic",
            "one_authority_per_event",
        ),
        "same_campaign_id_different_spec": (
            "spec_hash_changed", "synchronized_before_campaign_authority",
            "exactly_one_complete", "explicit_conflict", "single_spec_authority",
            "winning_spec_is_one_contender", "winning_hash_matches_winning_spec",
            "one_authority_per_event", "no_overwrite",
        ),
        "different_campaign_ids_same_spec_shape": (
            "both_complete", "lineage_isolated", "authority_sets_disjoint",
        ),
        "inspect_reader_with_writer": (
            "writer_complete", "reader_scanned_exact_campaign",
            "reader_public_progress", "final_complete",
            "final_hash_deterministic", "one_authority_per_event",
        ),
        "verifier_with_writer": (
            "writer_complete", "concurrent_verifier_executed",
            "concurrent_verifier_canonical", "final_verifier_complete",
            "final_hash_deterministic", "one_authority_per_event",
        ),
        "corrupted_scan_with_new_writer": (
            "corruption_rejected", "new_writer_rejected",
            "corruption_public_progress_exact",
            "writer_public_progress_exact",
            "no_new_authority", "no_overwrite",
        ),
        "post_commit_response_loss_with_retry": (
            "response_loss_observed", "commit_precedes_retries",
            "both_retries_replayed", "both_retries_completed_prefix",
            "single_authoritative_row", "deterministic_retry_hash",
        ),
    }
    for case, checks in concurrency.items():
        register((case,), (), checks)

    register(
        _RUNTIME_CRASH_CASES,
        ("crash_point", "lifecycle_ordinal", "committed_after_crash"),
        (
            "injected_crash_observed", "exact_atomic_commitment",
            "target_run_presence_exact", "inspect_valid_exact",
            "inspect_prefix_exact", "inspect_missing_exact",
            "inspect_first_missing_exact", "resume_complete",
            "final_hash_matches", "exact_final_authority",
            "no_production_write",
        ),
    )
    register(
        _CAMPAIGN_CRASH_CASES,
        (
            "crash_point", "lifecycle_ordinal", "failure_progress_sha256",
            "committed_after_crash",
        ),
        (
            "injected_crash_observed", "exact_progress_schema",
            "exact_processed_count", "exact_committed_count",
            "exact_replay_count", "exact_first_missing",
            "exact_failure_result_hash", "no_false_complete",
            "public_safe_zero_authority", "committed_rows_canonical",
            "resume_complete", "final_hash_matches", "exact_final_authority",
            "no_production_write",
        ),
    )
    expected = frozenset(case for cases in CASE_CATALOGS.values() for case in cases)
    if frozenset(schemas) != expected:
        raise AssertionError("campaign case result schema catalog is incomplete")
    return MappingProxyType(schemas)


CASE_RESULT_SCHEMAS = _build_case_result_schemas()

# Fixed public vocabulary accepted from the shared fixture/preflight/risk policy.
# Evidence may contain a subset only; arbitrary caller-provided labels are rejected.
PUBLIC_CAMPAIGN_BLOCKER_VOCABULARY = frozenset({
    "approval_notional", "ask_must_be_positive", "bid_must_be_positive",
    "conflicting_account_classification", "conflicting_public_sources",
    "crossed_bid_ask", "duplicate_public_response_rows",
    "duplicate_synthetic_position", "excessive_reserved_notional",
    "fixture_classification_mismatch", "fixture_market_data_forbidden",
    "incomplete_public_response", "instrument_delisted",
    "instrument_not_allowed", "instrument_not_live",
    "insufficient_base_balance", "insufficient_quote_balance",
    "kill_switch_not_armed", "malformed_account_snapshot",
    "malformed_public_response", "market_data_currency_mismatch",
    "market_data_future", "market_data_identity_mismatch",
    "market_data_instrument_mismatch", "market_data_invalid",
    "market_data_non_final", "market_data_price_missing",
    "market_data_provider_mismatch", "market_data_quarantined",
    "market_data_series_fields_mismatch", "market_data_stale",
    "market_price_must_be_positive", "market_price_not_finite",
    "market_snapshot_unavailable", "maximum_cancellations_per_minute",
    "maximum_clock_skew", "maximum_daily_realized_loss",
    "maximum_daily_submitted_notional", "maximum_drawdown",
    "maximum_gross_exposure", "maximum_net_exposure",
    "maximum_open_order_count", "maximum_order_notional",
    "maximum_orders_per_minute", "maximum_position_notional_or_spot_short",
    "maximum_reference_price_deviation", "maximum_run_duration",
    "maximum_transport_failures", "missing_instrument_metadata",
    "negative_synthetic_balance", "only_limit_orders_allowed",
    "operational_classification_mismatch", "partial_public_response",
    "public_market_future_timestamp", "public_network_connection_failure",
    "public_network_rate_limit", "public_network_timeout",
    "public_provider_error", "public_response_replay",
    "quantity_above_maximum_after_rounding",
    "quantity_below_minimum_after_rounding", "quantity_must_be_positive",
    "quantity_not_finite", "reconciliation_blocked", "stale_account_snapshot",
    "stale_cached_response", "stale_market_data", "stale_reconciliation",
    "synthetic_derivative_exposure", "synthetic_permission_not_trade_enabled",
    "synthetic_short_position", "unacknowledged_order_age",
    "unknown_order_age", "wrong_instrument_type", "wrong_settlement_asset",
})
VERIFIER_RESULT_KEYS = (
    "schema_version",
    "operation",
    "status",
    "repository_sha",
    "campaign_version",
    "verifier_version",
    "verifier_implementation_sha256",
    "expected_hash_manifest_version",
    "expected_hash_manifest_sha256",
    "corpus_generator_version",
    "corpus_spec_sha256",
    "corpus_generator_sha256",
    "corpus_generator_descriptor_sha256",
    "generator_implementation_sha256",
    "synthetic_account_timeline_sha256",
    "timeframe",
    "equivalent_duration_days",
    "event_count",
    "segment_count",
    "event_sequence_sha256",
    "corpus_campaign_result_sha256",
    "corpus_segment_result_hashes",
    "corpus_window_result_hashes",
    "segment_result_hashes",
    "window_result_hashes",
    "accepted_decision_count",
    "blocked_decision_count",
    "segment_decision_counts",
    "shadow_intent_count",
    "blocker_frequencies",
    "final_decision_chain_sha256",
    "campaign_result_sha256",
    "restart_results",
    "restart_result_hashes",
    "replay_results",
    "replay_result_hashes",
    "mutation_results",
    "mutation_result_hashes",
    "anti_lookahead_results",
    "anti_lookahead_result_hashes",
    "concurrency_results",
    "concurrency_result_hashes",
    "runtime_crash_results",
    "runtime_crash_result_hashes",
    "campaign_crash_results",
    "campaign_crash_result_hashes",
    "corrupted_bundle_rejections",
    "zero_write_facts",
    "postgresql_campaign",
    "verifier_result_sha256",
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
def _runtime_api():
    # Lazy import lets evidence/schema tooling import verifier constants while a
    # campaign runtime change is being staged in the same source tree.
    from .shadow_campaign_runtime import (
        CAMPAIGN_CRASH_POINTS,
        ShadowCampaignInjectedCrash,
        ShadowCampaignRuntime,
        derive_shadow_campaign_run_id,
    )

    return (
        CAMPAIGN_CRASH_POINTS,
        ShadowCampaignInjectedCrash,
        ShadowCampaignRuntime,
        derive_shadow_campaign_run_id,
    )


def _validate_case_facts(case: str, facts: Mapping[str, object]) -> None:
    schema = CASE_RESULT_SCHEMAS.get(case)
    if schema is None:
        raise ValueError(f"unknown executable campaign verifier case: {case}")
    fact_keys, _ = schema
    if tuple(facts) != fact_keys:
        raise ValueError(f"verifier case {case} fact schema/order is invalid")
    for name, value in facts.items():
        if name == "gaps":
            if (
                type(value) is not tuple
                or not value
                or any(type(item) is not int or not 0 <= item < 25_920 for item in value)
                or tuple(sorted(set(value))) != value
            ):
                raise ValueError(f"verifier case {case} gaps are invalid")
        elif name == "crash_point":
            if type(value) is not str or not value:
                raise ValueError(f"verifier case {case} crash point is invalid")
        elif name.endswith("sha256"):
            if type(value) is not str or _SHA256.fullmatch(value) is None:
                raise ValueError(f"verifier case {case} contains a non-digest fact")
        elif type(value) is not int or not 0 <= value <= 25_920:
            raise ValueError(f"verifier case {case} contains an invalid integer fact")

    if case.startswith("restart_checkpoint_"):
        checkpoint = int(case.removeprefix("restart_checkpoint_"))
        if (
            facts["checkpoint_event_count"] != checkpoint
            or facts["resumed_suffix_event_count"] != 25_920 - checkpoint
            or facts["first_missing_index"] != checkpoint
        ):
            raise ValueError("restart checkpoint facts are inconsistent")
    elif case in _SPARSE_RESTART_GAPS:
        gaps = _SPARSE_RESTART_GAPS[case]
        if (
            facts["gaps"] != gaps
            or facts["first_missing_index"] != min(gaps)
            or facts["resumed_from_event_index"] != min(gaps)
        ):
            raise ValueError("sparse restart facts are inconsistent")
    elif case == "exact_full_replay" and facts["event_count"] != 25_920:
        raise ValueError("full replay event count is invalid")
    elif case in _MUTATION_CASES:
        if (
            facts["mutation_index"] != 20
            or facts["parent_policy_chain_sha256"] == facts["mutated_policy_chain_sha256"]
        ):
            raise ValueError("mutation lineage facts are invalid")
    elif case in _ANTI_LOOKAHEAD_CASES:
        expected = {
            "future_last_event": ("prefix_event_count", 25_919),
            "next_segment": ("current_segment_event_count", 2_160),
            "truncation_prefix": ("event_count", 777),
            "future_account_snapshot": ("historical_event_count", 2_160),
            "canonical_generation_order": ("canonical_event_count", 288),
        }.get(case)
        if expected is not None and facts[expected[0]] != expected[1]:
            raise ValueError("anti-lookahead scale fact is invalid")
    elif case in _RUNTIME_CRASH_CASES:
        point = case.removeprefix("runtime_")
        if (
            facts["crash_point"] != point
            or facts["lifecycle_ordinal"] != _EXPECTED_RUNTIME_CRASH_POINTS.index(point)
            or facts["committed_after_crash"] not in (0, 1)
        ):
            raise ValueError("runtime crash facts are invalid")
    elif case in _CAMPAIGN_CRASH_CASES:
        point = case.removeprefix("campaign_")
        if (
            facts["crash_point"] != point
            or facts["lifecycle_ordinal"] != _EXPECTED_CAMPAIGN_CRASH_POINTS.index(point)
            or facts["committed_after_crash"] > 12
        ):
            raise ValueError("campaign crash facts are invalid")


def _case_result(case: str, **facts: object) -> dict[str, object]:
    checks = facts.pop("checks", None)
    _validate_case_facts(case, facts)
    _, expected_check_keys = CASE_RESULT_SCHEMAS[case]
    if (
        type(checks) is not dict
        or tuple(sorted(checks)) != expected_check_keys
        or any(type(key) is not str for key in checks)
        or any(type(value) is not bool for value in checks.values())
    ):
        raise AssertionError(f"verifier case {case} check catalog/types are invalid")
    if not all(checks.values()):
        failed = tuple(key for key, value in checks.items() if not value)
        raise AssertionError(f"verifier case {case} failed checks: {failed}")
    core: dict[str, object] = {
        "case": case,
        **facts,
        "checks": {key: checks[key] for key in expected_check_keys},
        "passed": True,
    }
    return {**core, "result_sha256": sha256_payload(core)}


def _validate_exact_verifier_tree(
    value: object,
    *,
    active_container_ids: set[int] | None = None,
) -> None:
    """Reject behavior-bearing verifier subclasses before traversing the tree."""

    value_type = type(value)
    if value_type in (str, int, bool) or value is None:
        return
    if value_type not in (dict, tuple):
        raise TypeError("verifier results must use exact canonical value types")
    active = active_container_ids if active_container_ids is not None else set()
    identity = id(value)
    if identity in active:
        raise ValueError("verifier results must not contain cycles")
    active.add(identity)
    try:
        if value_type is dict:
            for item_key, item in value.items():
                if type(item_key) is not str:
                    raise TypeError("verifier result keys must be exact text")
                _validate_exact_verifier_tree(item, active_container_ids=active)
        else:
            for item in value:
                _validate_exact_verifier_tree(item, active_container_ids=active)
    finally:
        active.remove(identity)


def passed_campaign_case_count(verifier: Mapping[str, object], key: str) -> int:
    """Validate one exact executable catalog and return its fixed pass count."""

    if type(key) is not str:
        raise TypeError("verifier case catalog key must be exact text")
    if type(verifier) is not dict:
        raise TypeError("verifier result must be an exact mapping")
    _validate_exact_verifier_tree(verifier)
    if key not in CASE_CATALOGS:
        raise ValueError(f"unknown campaign verifier case catalog: {key}")
    if key not in verifier:
        raise ValueError(f"{key} is missing from the verifier result")
    values = verifier[key]
    if type(values) is not tuple:
        raise ValueError(f"{key} must contain executable verifier cases")
    _validate_exact_verifier_tree(values)
    expected_cases = CASE_CATALOGS[key]
    observed_cases = tuple(value["case"] for value in values)
    if observed_cases != expected_cases:
        raise ValueError(f"{key} differs from the exact ordered case catalog")
    for value in values:
        case = value["case"]
        fact_keys, expected_check_keys = CASE_RESULT_SCHEMAS[case]
        expected_keys = (
            "case", *fact_keys, "checks", "passed", "result_sha256"
        )
        if tuple(value) != expected_keys:
            raise ValueError(f"{key} contains an invalid nested key schema/order")
        facts = {name: value[name] for name in fact_keys}
        _validate_case_facts(case, facts)
        checks = value["checks"]
        if (
            type(checks) is not dict
            or tuple(checks) != expected_check_keys
            or any(item is not True for item in checks.values())
        ):
            raise ValueError(f"{key} contains unknown, caller-fed, or failed checks")
        if value["passed"] is not True:
            raise ValueError(f"{key} contains a non-passing case")
        result_hash = value.get("result_sha256")
        if type(result_hash) is not str or _SHA256.fullmatch(result_hash) is None:
            raise ValueError(f"{key} contains a non-digest result hash")
        core = {
            name: item
            for name, item in value.items()
            if name != "result_sha256"
        }
        if result_hash != sha256_payload(core):
            raise ValueError(f"{key} contains a forged or stale result hash")
    return len(values)


def _bounded_inputs(
    *,
    campaign_id: str = "phase8b-shadow-verifier-bounded-v1",
    segment_count: int = 2,
    events_per_segment: int = 6,
) -> tuple[ShadowCampaignSpec, tuple[SyntheticAccountTimelineSnapshot, ...]]:
    if not 1 <= segment_count <= 12 or events_per_segment <= 0:
        raise ValueError("bounded verifier dimensions are invalid")
    segments: list[ShadowCampaignSegment] = []
    timeline: list[SyntheticAccountTimelineSnapshot] = []
    for index in range(segment_count):
        source_segment = FULL_90D_CAMPAIGN_SPEC.segments[index]
        segment = replace(
            source_segment,
            segment_id=f"verifier-segment-{index + 1:02d}-{source_segment.regime}",
            segment_index=index,
            start_event_index=index * events_per_segment,
            event_count=events_per_segment,
        )
        segments.append(segment)
        source_snapshot = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[index]
        payload = scenario_account_payload(source_snapshot)
        start = index * events_per_segment
        end = start + events_per_segment
        snapshot_id = synthetic_timeline_snapshot_id(
            state_name=source_snapshot.state_name,
            effective_start_event_index=start,
            effective_end_event_index=end,
            runtime_payload=payload,
        )
        timeline.append(
            SyntheticAccountTimelineSnapshot(
                snapshot_id=snapshot_id,
                state_name=source_snapshot.state_name,
                effective_start_event_index=start,
                effective_end_event_index=end,
                runtime_payload=payload,
                expected_account_blockers=source_snapshot.expected_account_blockers,
            )
        )
    event_count = segment_count * events_per_segment
    spec = replace(
        FULL_90D_CAMPAIGN_SPEC,
        campaign_id=campaign_id,
        event_count=event_count,
        events_per_segment=events_per_segment,
        equivalent_duration_days=1,
        segments=tuple(segments),
        window_labels=("bounded",),
        window_event_counts=(event_count,),
    )
    return spec, tuple(timeline)


def _run_ids(
    spec: ShadowCampaignSpec,
    timeline: tuple[SyntheticAccountTimelineSnapshot, ...],
    repository_sha: str,
):
    _, _, _, derive_run_id = _runtime_api()
    result = []
    for event in iter_shadow_campaign_events(spec):
        snapshot = synthetic_account_snapshot_for_event(event.event_index, timeline)
        result.append(
            derive_run_id(
                campaign_id=spec.campaign_id,
                event_index=event.event_index,
                event_sha256=event.event_sha256,
                synthetic_account_snapshot_sha256=snapshot.snapshot_sha256,
                repository_sha=repository_sha,
                campaign_spec_sha256=spec.spec_sha256,
            )
        )
    return tuple(result)


def _clone_repository(
    source: MemoryShadowRepository,
    run_ids: Sequence,
) -> MemoryShadowRepository:
    with source.store.lock:
        bundles = {
            run_id: deepcopy(source.store.bundles[run_id])
            for run_id in run_ids
            if run_id in source.store.bundles
        }
    # Caches are never copied: the fresh repository must rebuild campaign
    # authority exclusively from canonical deep-copied bundles.
    return MemoryShadowRepository(ShadowMemoryStore(bundles=bundles))


def _bounded_baseline(repository_sha: str):
    _, _, runtime_type, _ = _runtime_api()
    spec, timeline = _bounded_inputs()
    repository = MemoryShadowRepository()
    runtime = runtime_type(
        repository, repository_sha, spec=spec, account_timeline=timeline
    )
    result = runtime.run()
    if not result.complete or result.completed_event_count != spec.event_count:
        raise AssertionError("bounded campaign baseline did not complete")
    return spec, timeline, repository, result, _run_ids(spec, timeline, repository_sha)


def _run_restart_matrix(repository_sha: str) -> tuple[dict[str, object], ...]:
    """Execute all exact full-size restart and sparse-gap recoveries."""

    _, _, runtime_type, _ = _runtime_api()
    spec = FULL_90D_CAMPAIGN_SPEC
    timeline = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
    baseline_repository = MemoryShadowRepository()
    baseline = runtime_type(
        baseline_repository,
        repository_sha,
        spec=spec,
        account_timeline=timeline,
    ).run()
    run_ids = _run_ids(spec, timeline, repository_sha)
    if (
        spec.event_count != 25_920
        or baseline.completed_event_count != 25_920
        or len(run_ids) != 25_920
        or baseline_repository.row_counts()["audit.run_manifests"] != 25_920
    ):
        raise AssertionError("restart baseline is not the exact 25,920-event campaign")

    results: list[dict[str, object]] = []
    for checkpoint in _RESTART_CHECKPOINTS:
        partial_repository = MemoryShadowRepository()
        partial = runtime_type(
            partial_repository,
            repository_sha,
            spec=spec,
            account_timeline=timeline,
        ).run(stop_index=checkpoint)
        partial_row_count = partial_repository.row_counts()["audit.run_manifests"]
        repository = _clone_repository(
            partial_repository, run_ids[:checkpoint]
        )
        with partial_repository.store.lock, repository.store.lock:
            fresh_process_reconstructed = (
                repository.store is not partial_repository.store
                and repository.store.campaign_spec_bindings == {}
                and repository.store.campaign_locks == {}
                and tuple(repository.store.bundles) == run_ids[:checkpoint]
                and all(
                    repository.store.bundles[run_id]
                    is not partial_repository.store.bundles[run_id]
                    for run_id in run_ids[:checkpoint]
                )
            )
        runtime = runtime_type(
            repository,
            repository_sha,
            spec=spec,
            account_timeline=timeline,
        )
        before = runtime.inspect()
        resumed = runtime.resume()
        suffix_count = spec.event_count - checkpoint
        results.append(
            _case_result(
                f"restart_checkpoint_{checkpoint}",
                checkpoint_event_count=checkpoint,
                resumed_suffix_event_count=suffix_count,
                first_missing_index=before.first_missing_index,
                final_campaign_sha256=resumed.campaign_result_sha256,
                checks={
                    "exact_full_scale": spec.event_count == 25_920,
                    "partial_run_processed_exact_checkpoint": (
                        partial.processed_event_count == checkpoint
                    ),
                    "partial_run_committed_exact_checkpoint": (
                        partial.committed_event_count == checkpoint
                    ),
                    "partial_run_replayed_nothing": partial.replay_count == 0,
                    "partial_run_completed_exact_prefix": (
                        partial.completed_event_count == checkpoint
                    ),
                    "partial_store_has_exact_rows": (
                        partial_row_count == checkpoint
                    ),
                    "partial_run_not_falsely_complete": (
                        partial.complete is False
                        and partial.campaign_result_sha256 is None
                        and partial.first_missing_index == checkpoint
                    ),
                    "fresh_process_scanned_full_campaign": (
                        before.scanned_event_count == 25_920
                    ),
                    "fresh_process_reconstructed_from_deep_copied_bundles": (
                        fresh_process_reconstructed
                    ),
                    "fresh_process_detected_exact_prefix": (
                        before.completed_prefix_count == checkpoint
                    ),
                    "first_missing_is_exact_checkpoint": (
                        before.first_missing_index == checkpoint
                    ),
                    "full_suffix_processed": (
                        resumed.processed_event_count == suffix_count
                    ),
                    "full_suffix_committed": (
                        resumed.committed_event_count == suffix_count
                    ),
                    "no_duplicate_authority": (
                        repository.row_counts()["audit.run_manifests"] == 25_920
                    ),
                    "resume_complete": resumed.complete,
                    "final_hash_matches_uninterrupted": (
                        resumed.campaign_result_sha256
                        == baseline.campaign_result_sha256
                    ),
                },
            )
        )
        del runtime, repository, partial_repository

    sparse = tuple(_SPARSE_RESTART_GAPS.items())
    for case, gaps in sparse:
        gap_set = frozenset(gaps)
        kept = tuple(
            run_id
            for index, run_id in enumerate(run_ids)
            if index not in gap_set
        )
        repository = _clone_repository(baseline_repository, kept)
        runtime = runtime_type(
            repository,
            repository_sha,
            spec=spec,
            account_timeline=timeline,
        )
        before = runtime.inspect()
        resumed = runtime.resume()
        expected_replays = spec.event_count - min(gaps) - len(gaps)
        results.append(
            _case_result(
                case,
                gaps=gaps,
                first_missing_index=before.first_missing_index,
                resumed_from_event_index=min(gaps),
                checks={
                    "exact_full_scale": spec.event_count == 25_920,
                    "full_repository_scanned": before.scanned_event_count == 25_920,
                    "all_non_gap_rows_present": (
                        before.valid_bundle_count == 25_920 - len(gaps)
                    ),
                    "earliest_gap_selected": before.first_missing_index == min(gaps),
                    "later_rows_not_treated_as_prefix": (
                        before.completed_prefix_count == min(gaps)
                    ),
                    "later_authority_was_present": (
                        before.valid_bundle_count > before.completed_prefix_count
                    ),
                    "resume_processed_full_remaining_range": (
                        resumed.processed_event_count
                        == 25_920 - min(gaps)
                    ),
                    "only_gaps_committed": (
                        resumed.committed_event_count == len(gaps)
                    ),
                    "later_rows_replayed": resumed.replay_count == expected_replays,
                    "resume_complete": resumed.complete,
                    "no_duplicate_authority": (
                        repository.row_counts()["audit.run_manifests"] == 25_920
                    ),
                    "final_hash_matches_uninterrupted": (
                        resumed.campaign_result_sha256
                        == baseline.campaign_result_sha256
                    ),
                },
            )
        )
        del runtime, repository, kept
    del baseline_repository
    return tuple(results)


def _snapshot_from_payload(
    source: SyntheticAccountTimelineSnapshot,
    payload: Mapping[str, object],
) -> SyntheticAccountTimelineSnapshot:
    snapshot_id = synthetic_timeline_snapshot_id(
        state_name=source.state_name,
        effective_start_event_index=source.effective_start_event_index,
        effective_end_event_index=source.effective_end_event_index,
        runtime_payload=payload,
    )
    return SyntheticAccountTimelineSnapshot(
        snapshot_id=snapshot_id,
        state_name=source.state_name,
        effective_start_event_index=source.effective_start_event_index,
        effective_end_event_index=source.effective_end_event_index,
        runtime_payload=payload,
        expected_account_blockers=source.expected_account_blockers,
    )


def _input_chain(
    events: Sequence[ShadowCampaignEvent],
    base_snapshot: SyntheticAccountTimelineSnapshot,
    *,
    repository_sha: str,
    mutation_index: int,
    event_override: ShadowCampaignEvent | None = None,
    account_override: SyntheticAccountTimelineSnapshot | None = None,
):
    selected_events = tuple(
        event_override
        if event_override is not None and event.event_index == mutation_index
        else event
        for event in events
    )
    selected_accounts = tuple(
        account_override
        if account_override is not None and event.event_index == mutation_index
        else base_snapshot
        for event in events
    )
    return execute_actual_runtime_sequence(
        selected_events,
        selected_accounts,
        repository_sha=repository_sha,
    )


def _event_values(event: ShadowCampaignEvent) -> dict[str, object]:
    return {
        name: getattr(event, name) for name in event.__dataclass_fields__
    }


def _run_mutation_matrix(
    repository_sha: str,
    *,
    parent_campaign_sha256: str,
) -> tuple[dict[str, object], ...]:
    if type(parent_campaign_sha256) is not str or _SHA256.fullmatch(
        parent_campaign_sha256
    ) is None:
        raise ValueError("parent campaign hash must be a lowercase SHA-256 digest")
    events = tuple(iter_shadow_campaign_events(stop_index=48))
    mutation_index = 20
    original = events[mutation_index]
    base_snapshot = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[0]
    base = _input_chain(
        events,
        base_snapshot,
        repository_sha=repository_sha,
        mutation_index=mutation_index,
    )
    mutations: list[
        tuple[
            str,
            ShadowCampaignEvent | None,
            SyntheticAccountTimelineSnapshot | None,
        ]
    ] = []

    values = _event_values(original)
    new_close = original.close_price + original.tick_size
    values.update(close_price=new_close, high_price=max(original.high_price, new_close))
    mutations.append(("price", ShadowCampaignEvent(**values), None))
    values = _event_values(original)
    values["market_timestamp_utc"] = original.market_timestamp_utc - timedelta(minutes=5)
    mutations.append(("timestamp", ShadowCampaignEvent(**values), None))
    values = _event_values(original)
    values["ask_price"] = original.ask_price + original.tick_size
    if original.direction == "long":
        values["limit_price"] = values["ask_price"]
    mutations.append(("spread", ShadowCampaignEvent(**values), None))
    values = _event_values(original)
    values["instrument_status"] = "suspended"
    mutations.append(("instrument_metadata", ShadowCampaignEvent(**values), None))

    payload = scenario_account_payload(base_snapshot)
    payload["balances"][0]["available"] = Decimal("9000")
    mutations.append(("synthetic_balance", None, _snapshot_from_payload(base_snapshot, payload)))
    payload = scenario_account_payload(base_snapshot)
    payload["kill_switch_active"] = True
    mutations.append(("kill_switch", None, _snapshot_from_payload(base_snapshot, payload)))
    payload = scenario_account_payload(base_snapshot)
    payload["pending_orders"] = [{
        "instrument": "BTC-USDT",
        "side": "buy",
        "quantity": Decimal("0.001"),
        "reserved_notional": Decimal("50"),
    }]
    payload["reserved_notional"] = Decimal("50")
    payload["balances"][0] = {
        "asset": "USDT",
        "total": Decimal("10000"),
        "available": Decimal("9950"),
        "reserved": Decimal("50"),
    }
    mutations.append(("pending_order", None, _snapshot_from_payload(base_snapshot, payload)))
    payload = scenario_account_payload(base_snapshot)
    payload["daily_realized_pnl"] = Decimal("-510")
    payload["current_equity"] = Decimal("9490")
    mutations.append(("daily_loss", None, _snapshot_from_payload(base_snapshot, payload)))

    results: list[dict[str, object]] = []
    lineage_ids: set[str] = set()
    for case, event_override, account_override in mutations:
        selected_event = event_override or original
        selected_account = account_override or base_snapshot
        is_event_mutation = event_override is not None
        mutated = _input_chain(
            events,
            base_snapshot,
            repository_sha=repository_sha,
            mutation_index=mutation_index,
            event_override=event_override,
            account_override=account_override,
        )
        conflict = execute_actual_same_run_id_conflict(
            original,
            base_snapshot,
            event_override or original,
            account_override or base_snapshot,
            repository_sha=repository_sha,
        )
        lineage_payload = {
            "operation": "phase8b-shadow-campaign-mutation-lineage-v2",
            "mutation_case": case,
            "parent_campaign_sha256": parent_campaign_sha256,
            "parent_policy_chain_sha256": base.final_policy_chain_sha256,
            "mutated_policy_chain_sha256": mutated.final_policy_chain_sha256,
            "parent_campaign_id": original.campaign_id,
            "parent_campaign_spec_sha256": original.campaign_spec_sha256,
            "mutation_event_sha256": selected_event.event_sha256,
            "mutation_account_sha256": selected_account.snapshot_sha256,
        }
        lineage_sha256 = sha256_payload(lineage_payload)
        lineage_ids.add(lineage_sha256)
        results.append(
            _case_result(
                case,
                mutation_index=mutation_index,
                parent_campaign_sha256=parent_campaign_sha256,
                parent_policy_chain_sha256=base.final_policy_chain_sha256,
                mutated_policy_chain_sha256=mutated.final_policy_chain_sha256,
                mutation_lineage_sha256=lineage_sha256,
                checks={
                    "actual_runtime_rows_complete": base.row_count == mutated.row_count == len(events),
                    "logical_event_identity_stable": selected_event.event_id == original.event_id,
                    "event_data_hash_classified": (
                        selected_event.event_sha256 != original.event_sha256
                    ) is is_event_mutation,
                    "event_data_prefix_invariant": mutated.event_sha256s[:mutation_index] == base.event_sha256s[:mutation_index],
                    "policy_input_prefix_invariant": mutated.policy_input_sha256s[:mutation_index] == base.policy_input_sha256s[:mutation_index],
                    "policy_decision_prefix_invariant": mutated.policy_decision_sha256s[:mutation_index] == base.policy_decision_sha256s[:mutation_index],
                    "policy_summary_prefix_invariant": mutated.policy_summary_sha256s[:mutation_index] == base.policy_summary_sha256s[:mutation_index],
                    "policy_chain_prefix_invariant": mutated.policy_chain_sha256s[:mutation_index] == base.policy_chain_sha256s[:mutation_index],
                    "mutation_policy_input_diverged": mutated.policy_input_sha256s[mutation_index] != base.policy_input_sha256s[mutation_index],
                    "mutation_policy_decision_diverged": mutated.policy_decision_sha256s[mutation_index] != base.policy_decision_sha256s[mutation_index],
                    "mutation_policy_summary_diverged": mutated.policy_summary_sha256s[mutation_index] != base.policy_summary_sha256s[mutation_index],
                    "canonical_policy_suffix_chain_diverged": all(
                        left != right
                        for left, right in zip(
                            mutated.policy_chain_sha256s[mutation_index:],
                            base.policy_chain_sha256s[mutation_index:],
                        )
                    ),
                    "temporal_input_not_future": selected_event.market_timestamp_utc <= selected_event.scheduled_at_utc,
                    "same_logical_run_conflicts": conflict["explicit_conflict"] is True,
                    "single_authoritative_conflict_row": conflict["single_authoritative_row"] is True,
                    "old_campaign_not_overwritten": conflict["original_bundle_preserved"] is True,
                    "explicit_parent_mutation_lineage_bound": (
                        lineage_sha256 == sha256_payload(lineage_payload)
                        and lineage_payload["parent_campaign_sha256"]
                        == parent_campaign_sha256
                        and lineage_payload["parent_campaign_id"]
                        == original.campaign_id
                        and lineage_payload["parent_campaign_spec_sha256"]
                        == original.campaign_spec_sha256
                    ),
                    "no_mutated_campaign_authority_claimed": (
                        "mutation_campaign_id" not in lineage_payload
                        and "mutated_campaign_sha256" not in lineage_payload
                    ),
                    "zero_authority": (
                        not any(base.zero_authority_facts.values())
                        and not any(mutated.zero_authority_facts.values())
                    ),
                },
            )
        )
    if len(lineage_ids) != len(_MUTATION_CASES):
        raise AssertionError("mutation cases do not have distinct lineage")
    return tuple(results)


def _ordered_event_hash(events: Sequence[ShadowCampaignEvent]) -> str:
    chain = sha256_payload({"operation": "verifier-antileak-events-v1"})
    for event in events:
        chain = sha256_payload(
            {"prior_sha256": chain, "event_sha256": event.event_sha256}
        )
    return chain


def _run_anti_lookahead_matrix(
    repository_sha: str,
) -> tuple[dict[str, object], ...]:
    """Prove prefix independence through actual shared-runtime decisions."""

    def stream_inputs(
        events,
        overrides: Mapping[int, SyntheticAccountTimelineSnapshot] | None = None,
    ):
        overrides = {} if overrides is None else overrides
        for event in events:
            yield (
                event,
                overrides.get(
                    event.event_index,
                    synthetic_account_snapshot_for_event(event.event_index),
                ),
            )

    def execute(events, overrides=None):
        values = tuple(events)
        accounts = tuple(account for _, account in stream_inputs(values, overrides))
        return execute_actual_runtime_sequence(
            values,
            accounts,
            repository_sha=repository_sha,
        )

    results: list[dict[str, object]] = []
    last = next(iter_shadow_campaign_events(start_index=25_919))
    values = _event_values(last)
    values["volume"] = last.volume + Decimal("1")
    changed_last = ShadowCampaignEvent(**values)

    def with_changed_last():
        for event in iter_shadow_campaign_events():
            yield changed_last if event.event_index == changed_last.event_index else event

    full_last = compare_actual_runtime_streams(
        stream_inputs(iter_shadow_campaign_events()),
        stream_inputs(with_changed_last()),
        repository_sha=repository_sha,
    )
    observed_by_account = full_last[
        "left_observed_blockers_by_account_runtime_sha256"
    ]
    results.append(_case_result("future_last_event", prefix_event_count=25_919, checks={
        "future_payload_changed": changed_last.event_sha256 != last.event_sha256,
        "all_prior_decisions_executed": full_last["shared_event_count"] == 25_920,
        "all_prior_inputs_unchanged": full_last["first_input_divergence_index"] is None,
        "all_prior_decisions_unchanged": full_last["first_decision_divergence_index"] is None,
        "all_prior_chains_unchanged": full_last["first_chain_divergence_index"] == 25_919,
        "only_last_event_changed": full_last["first_event_divergence_index"] == 25_919,
        "account_inputs_unchanged": full_last["first_account_divergence_index"] is None,
        "both_full_streams_complete": full_last["left_event_count"] == full_last["right_event_count"] == 25_920,
        "exact_synthetic_account_state_catalog": tuple(
            snapshot.state_name for snapshot in FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
        ) == SYNTHETIC_ACCOUNT_TIMELINE_STATES,
        "exact_synthetic_account_ranges": len(FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE) == 12 and all(
            snapshot.effective_start_event_index == segment.start_event_index
            and snapshot.effective_end_event_index == segment.end_event_index_exclusive
            for snapshot, segment in zip(
                FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE, FULL_90D_CAMPAIGN_SPEC.segments
            )
        ),
        "all_accounts_explicitly_synthetic": all(
            snapshot.synthetic_account is True
            and snapshot.runtime_payload.get("synthetic_account") is True
            for snapshot in FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
        ),
        "expected_account_blockers_observed_in_effective_ranges": all(
            set(snapshot.expected_account_blockers).issubset(
                observed_by_account.get(snapshot.runtime_payload_sha256, ())
            )
            for snapshot in FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
        ),
        "zero_authority": full_last["zero_authority"] is True,
    }))

    next_event = next(iter_shadow_campaign_events(start_index=2_160, stop_index=2_161))
    values = _event_values(next_event)
    values["volume"] = next_event.volume + Decimal("1")
    changed_next = ShadowCampaignEvent(**values)

    def segment_through(replacement):
        for event in iter_shadow_campaign_events(stop_index=2_161):
            yield replacement if event.event_index == replacement.event_index else event

    next_segment = compare_actual_runtime_streams(
        stream_inputs(iter_shadow_campaign_events(stop_index=2_161)),
        stream_inputs(segment_through(changed_next)),
        repository_sha=repository_sha,
    )
    results.append(_case_result("next_segment", current_segment_event_count=2_160, checks={
        "next_segment_payload_changed": changed_next.event_sha256 != next_event.event_sha256,
        "actual_current_segment_inputs_unchanged": next_segment["first_input_divergence_index"] is None,
        "actual_current_segment_decisions_unchanged": next_segment["first_decision_divergence_index"] is None,
        "actual_current_segment_chain_unchanged": next_segment["first_chain_divergence_index"] == 2_160,
        "changed_next_event_diverged": next_segment["first_event_divergence_index"] == 2_160,
        "account_inputs_unchanged": next_segment["first_account_divergence_index"] is None,
        "both_segments_complete": next_segment["left_event_count"] == next_segment["right_event_count"] == 2_161,
        "zero_authority": next_segment["zero_authority"] is True,
    }))

    truncation = compare_actual_runtime_streams(
        stream_inputs(iter_shadow_campaign_events()),
        stream_inputs(iter_shadow_campaign_events(stop_index=777)),
        repository_sha=repository_sha,
    )
    results.append(_case_result("truncation_prefix", event_count=777, checks={
        "full_stream_has_exact_campaign": truncation["left_event_count"] == 25_920,
        "truncated_stream_has_exact_prefix": truncation["right_event_count"] == truncation["shared_event_count"] == 777,
        "prefix_event_hashes_equal": truncation["first_event_divergence_index"] is None,
        "prefix_account_hashes_equal": truncation["first_account_divergence_index"] is None,
        "prefix_input_hashes_equal": truncation["first_input_divergence_index"] is None,
        "prefix_decision_hashes_equal": truncation["first_decision_divergence_index"] is None,
        "prefix_runtime_chains_equal": truncation["first_chain_divergence_index"] is None,
        "zero_authority": truncation["zero_authority"] is True,
    }))

    future_event = next(iter_shadow_campaign_events(start_index=2_160, stop_index=2_161))
    future = synthetic_account_snapshot_for_event(future_event.event_index)
    payload = scenario_account_payload(future)
    payload["current_equity"] = Decimal("9999")
    changed_future = _snapshot_from_payload(future, payload)
    future_account = compare_actual_runtime_streams(
        stream_inputs(iter_shadow_campaign_events(stop_index=2_161)),
        stream_inputs(
            iter_shadow_campaign_events(stop_index=2_161),
            {future_event.event_index: changed_future},
        ),
        repository_sha=repository_sha,
    )
    results.append(_case_result("future_account_snapshot", historical_event_count=2_160, checks={
        "future_snapshot_changed": changed_future.snapshot_sha256 != future.snapshot_sha256,
        "historical_inputs_unchanged": future_account["first_input_divergence_index"] == 2_160,
        "historical_decisions_unchanged": future_account["first_decision_divergence_index"] == 2_160,
        "historical_chains_unchanged": future_account["first_chain_divergence_index"] == 2_160,
        "historical_events_unchanged": future_account["first_event_divergence_index"] is None,
        "future_account_diverged": future_account["first_account_divergence_index"] == 2_160,
        "both_streams_complete": future_account["left_event_count"] == future_account["right_event_count"] == 2_161,
        "zero_authority": future_account["zero_authority"] is True,
    }))

    historical = FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE[0]
    changed_expectation = replace(historical, expected_account_blockers=("expected_only",))
    expectation_event = next(iter_shadow_campaign_events(stop_index=1))
    base_expectation = execute((expectation_event,), {expectation_event.event_index: historical})
    changed_expectation_result = execute((expectation_event,), {expectation_event.event_index: changed_expectation})
    results.append(_case_result("expected_blocker_metadata", runtime_snapshot_sha256=historical.snapshot_sha256, checks={
        "runtime_hash_unchanged": changed_expectation.snapshot_sha256 == historical.snapshot_sha256,
        "metadata_hash_changed": changed_expectation.expected_metadata_sha256 != historical.expected_metadata_sha256,
        "actual_input_unchanged": changed_expectation_result.input_sha256s == base_expectation.input_sha256s,
        "actual_decision_unchanged": changed_expectation_result.decision_sha256s == base_expectation.decision_sha256s,
        "actual_chain_unchanged": changed_expectation_result.chain_sha256s == base_expectation.chain_sha256s,
    }))

    canonical = tuple(iter_shadow_campaign_events(stop_index=288))
    out_of_order = (
        *iter_shadow_campaign_events(start_index=192, stop_index=288),
        *iter_shadow_campaign_events(start_index=0, stop_index=96),
        *iter_shadow_campaign_events(start_index=96, stop_index=192),
    )
    reordered = tuple(sorted(out_of_order, key=lambda item: item.event_index))
    canonical_result = execute(canonical)
    reordered_result = execute(reordered)
    results.append(_case_result("canonical_generation_order", canonical_event_count=len(canonical), checks={
        "generation_order_changed": tuple(item.event_index for item in out_of_order) != tuple(item.event_index for item in canonical),
        "canonical_order_equal": reordered_result.event_sha256s == canonical_result.event_sha256s,
        "actual_inputs_equal": reordered_result.input_sha256s == canonical_result.input_sha256s,
        "actual_decisions_equal": reordered_result.decision_sha256s == canonical_result.decision_sha256s,
        "actual_runtime_chains_equal": reordered_result.chain_sha256s == canonical_result.chain_sha256s,
    }))
    return tuple(results)


def _parallel(*functions: Callable[[], object]) -> tuple[object, ...]:
    with ThreadPoolExecutor(max_workers=len(functions)) as executor:
        futures = tuple(executor.submit(function) for function in functions)
        return tuple(future.result() for future in futures)


def _run_concurrency_matrix(repository_sha: str) -> tuple[dict[str, object], ...]:
    _, _, runtime_type, _ = _runtime_api()
    spec, timeline = _bounded_inputs(events_per_segment=3)
    expected_count = spec.event_count
    reference = runtime_type(
        MemoryShadowRepository(), repository_sha,
        spec=spec, account_timeline=timeline,
    ).run()
    results: list[dict[str, object]] = []

    repository = MemoryShadowRepository()
    left = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    right = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    outcomes = _parallel(left.run, right.run)
    final = left.inspect()
    results.append(_case_result("two_identical_campaign_starts", checks={
        "both_complete": all(item.complete for item in outcomes),
        "one_authority_per_event": repository.row_counts()["audit.run_manifests"] == expected_count,
        "final_hash_deterministic": len({item.campaign_result_sha256 for item in outcomes}) == 1,
        "final_hash_matches_reference": all(
            item.campaign_result_sha256 == reference.campaign_result_sha256
            for item in outcomes
        ),
        "inspect_complete": final.complete,
    }))

    repository = MemoryShadowRepository()
    seed = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    seed.run(stop_index=2)
    run_side = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    resume_side = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    outcomes = _parallel(run_side.run, resume_side.resume)
    results.append(_case_result("run_and_resume", checks={
        "both_complete": all(item.complete for item in outcomes),
        "one_authority_per_event": repository.row_counts()["audit.run_manifests"] == expected_count,
        "final_hash_deterministic": len({item.campaign_result_sha256 for item in outcomes}) == 1,
        "final_hash_matches_reference": all(
            item.campaign_result_sha256 == reference.campaign_result_sha256
            for item in outcomes
        ),
    }))

    repository = MemoryShadowRepository()
    runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline).run(stop_index=2)
    first = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    second = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    outcomes = _parallel(first.resume, second.resume)
    results.append(_case_result("two_resumes", checks={
        "both_complete": all(item.complete for item in outcomes),
        "one_authority_per_event": repository.row_counts()["audit.run_manifests"] == expected_count,
        "final_hash_deterministic": len({item.campaign_result_sha256 for item in outcomes}) == 1,
        "final_hash_matches_reference": all(
            item.campaign_result_sha256 == reference.campaign_result_sha256
            for item in outcomes
        ),
    }))

    repository = MemoryShadowRepository()
    all_partition_events = tuple(iter_shadow_campaign_events(spec))
    partition_events = (
        all_partition_events[::2],
        all_partition_events[1::2],
    )
    partition_accounts = tuple(
        tuple(
            synthetic_account_snapshot_for_event(event.event_index, timeline)
            for event in events
        )
        for events in partition_events
    )
    partition_start = Barrier(2)

    def persist_partition(index: int):
        partition_start.wait()
        return persist_actual_runtime_partition(
            repository,
            partition_events[index],
            partition_accounts[index],
            repository_sha=repository_sha,
        )

    outcomes = _parallel(
        lambda: persist_partition(0),
        lambda: persist_partition(1),
    )
    recovery = runtime_type(
        repository, repository_sha, spec=spec, account_timeline=timeline
    )
    final = recovery.verify()
    results.append(_case_result("different_event_partitions", checks={
        "partitions_are_disjoint": not (
            set(outcomes[0]["event_indices"]) & set(outcomes[1]["event_indices"])
        ),
        "partitions_cover_exact_campaign": sorted(
            (*outcomes[0]["event_indices"], *outcomes[1]["event_indices"])
        ) == list(range(expected_count)),
        "each_partition_persisted_exactly_once": all(
            item["committed_count"] == item["event_count"]
            and item["replay_count"] == 0 for item in outcomes
        ),
        "partition_authority_zero": all(
            item["zero_authority"] is True for item in outcomes
        ),
        "final_complete": final.complete,
        "final_hash_deterministic": (
            final.campaign_result_sha256 == reference.campaign_result_sha256
        ),
        "one_authority_per_event": repository.row_counts()["audit.run_manifests"] == expected_count,
    }))

    repository = MemoryShadowRepository()
    altered_segment = replace(
        spec.segments[0],
        generator_parameters={
            **dict(spec.segments[0].generator_parameters),
            "noise_ppm": 17,
        },
    )
    altered_spec = replace(spec, segments=(altered_segment, *spec.segments[1:]))
    from .shadow_campaign_runtime import (
        ShadowCampaignOperationFailure,
        ShadowCampaignSpecConflict,
    )

    left = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    right = runtime_type(repository, repository_sha, spec=altered_spec, account_timeline=timeline)
    altered_reference = runtime_type(
        MemoryShadowRepository(), repository_sha,
        spec=altered_spec, account_timeline=timeline,
    ).run()
    candidate_hashes = {
        spec.spec_sha256: reference.campaign_result_sha256,
        altered_spec.spec_sha256: altered_reference.campaign_result_sha256,
    }
    start_barrier = Barrier(2)

    def atomic_start(runtime):
        # Both contenders reach the operation boundary before either acquires
        # the repository's per-campaign authority lock.
        start_barrier.wait()
        try:
            return ("complete", runtime.run())
        except ShadowCampaignSpecConflict:
            return ("conflict", None)

    outcomes = _parallel(lambda: atomic_start(left), lambda: atomic_start(right))
    statuses = tuple(item[0] for item in outcomes)
    observed_specs = repository.observed_campaign_spec_hashes(spec.campaign_id)
    winner = next((item[1] for item in outcomes if item[0] == "complete"), None)
    winning_spec = next(iter(observed_specs)) if len(observed_specs) == 1 else None
    results.append(_case_result("same_campaign_id_different_spec", checks={
        "spec_hash_changed": altered_spec.spec_sha256 != spec.spec_sha256,
        "synchronized_before_campaign_authority": start_barrier.n_waiting == 0,
        "exactly_one_complete": statuses.count("complete") == 1,
        "explicit_conflict": statuses.count("conflict") == 1,
        "single_spec_authority": len(observed_specs) == 1,
        "winning_spec_is_one_contender": observed_specs <= {spec.spec_sha256, altered_spec.spec_sha256},
        "winning_hash_matches_winning_spec": (
            winner is not None
            and winning_spec is not None
            and winner.campaign_result_sha256 == candidate_hashes[winning_spec]
        ),
        "one_authority_per_event": repository.row_counts()["audit.run_manifests"] == expected_count,
        "no_overwrite": (
            len(observed_specs) == 1
            and repository.row_counts()["audit.run_manifests"] == expected_count
        ),
    }))

    other_spec = replace(spec, campaign_id=f"{spec.campaign_id}-independent")
    repository = MemoryShadowRepository()
    left = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    right = runtime_type(repository, repository_sha, spec=other_spec, account_timeline=timeline)
    outcomes = _parallel(left.run, right.run)
    results.append(_case_result("different_campaign_ids_same_spec_shape", checks={
        "both_complete": all(item.complete for item in outcomes),
        "lineage_isolated": outcomes[0].campaign_result_sha256 != outcomes[1].campaign_result_sha256,
        "authority_sets_disjoint": repository.row_counts()["audit.run_manifests"] == 2 * expected_count,
    }))

    repository = MemoryShadowRepository()
    writer = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    reader = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    reader_start = Barrier(2)
    outcomes = _parallel(
        lambda: (reader_start.wait(), writer.run())[1],
        lambda: (reader_start.wait(), reader.inspect())[1],
    )
    final = reader.verify()
    results.append(_case_result("inspect_reader_with_writer", checks={
        "writer_complete": outcomes[0].complete,
        "reader_scanned_exact_campaign": outcomes[1].scanned_event_count == expected_count,
        "reader_public_progress": (
            outcomes[1].invalid_bundle_count == 0
            and 0 <= outcomes[1].valid_bundle_count <= expected_count
        ),
        "final_complete": final.complete,
        "final_hash_deterministic": final.campaign_result_sha256 == reference.campaign_result_sha256,
        "one_authority_per_event": repository.row_counts()["audit.run_manifests"] == expected_count,
    }))

    repository = MemoryShadowRepository()
    writer = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    verifier = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    verifier_start = Barrier(2)
    outcomes = _parallel(
        lambda: (verifier_start.wait(), writer.run())[1],
        lambda: (verifier_start.wait(), verifier.verify())[1],
    )
    final = verifier.verify()
    results.append(_case_result("verifier_with_writer", checks={
        "writer_complete": outcomes[0].complete,
        "concurrent_verifier_executed": outcomes[1].scanned_event_count == expected_count,
        "concurrent_verifier_canonical": outcomes[1].invalid_bundle_count == 0,
        "final_verifier_complete": final.complete,
        "final_hash_deterministic": final.campaign_result_sha256 == reference.campaign_result_sha256,
        "one_authority_per_event": repository.row_counts()["audit.run_manifests"] == expected_count,
    }))

    repository = MemoryShadowRepository()
    runtime = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    runtime.run(stop_index=1)
    first_run_id = _run_ids(spec, timeline, repository_sha)[0]
    with repository.store.lock:
        broken = deepcopy(repository.store.bundles[first_run_id])
        broken["bundle_hash"] = "0" * 64
        repository.store.bundles[first_run_id] = broken
        corrupted_bytes = deepcopy(broken)
    scan_failure = None
    writer_failure = None
    writer_spec = replace(spec, campaign_id=f"{spec.campaign_id}-writer")
    writer = runtime_type(repository, repository_sha, spec=writer_spec, account_timeline=timeline)
    corrupted_start = Barrier(2)

    def exact_corruption_progress(exc):
        progress = exc.progress
        return (
            exc.failure_stage == "repository_validation"
            and progress["processed_event_count"] == 0
            and progress["committed_row_count"] == 0
            and progress["replay_count"] == 0
            and progress["first_missing_index"] == 0
            and progress["complete"] is False
            and progress["production_write_count"] == 0
            and progress["production_submit_reachable"] is False
            and progress["production_cancel_reachable"] is False
        )

    def corrupted_scan():
        nonlocal scan_failure
        corrupted_start.wait()
        try:
            runtime.verify()
        except ShadowCampaignOperationFailure as exc:
            scan_failure = exc

    def rejected_writer():
        nonlocal writer_failure
        corrupted_start.wait()
        try:
            writer.run()
        except ShadowCampaignOperationFailure as exc:
            writer_failure = exc

    _parallel(corrupted_scan, rejected_writer)
    results.append(_case_result("corrupted_scan_with_new_writer", checks={
        "corruption_rejected": scan_failure is not None,
        "new_writer_rejected": writer_failure is not None,
        "corruption_public_progress_exact": (
            scan_failure is not None and exact_corruption_progress(scan_failure)
        ),
        "writer_public_progress_exact": (
            writer_failure is not None and exact_corruption_progress(writer_failure)
        ),
        "no_new_authority": repository.row_counts()["audit.run_manifests"] == 1,
        "no_overwrite": repository.store.bundles[first_run_id] == corrupted_bytes,
    }))

    repository = MemoryShadowRepository()
    crash_runtime = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    response_lost = False
    try:
        crash_runtime.run(
            stop_index=1,
            crash_at="after_transaction_commit_before_response",
            crash_event_index=0,
        )
    except Exception as exc:
        response_lost = getattr(exc, "crash_point", None) == "after_transaction_commit_before_response"
    committed_before_retries = repository.row_counts()["audit.run_manifests"]
    first_retry = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    second_retry = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
    outcomes = _parallel(
        lambda: first_retry.run(stop_index=1),
        lambda: second_retry.run(stop_index=1),
    )
    results.append(_case_result("post_commit_response_loss_with_retry", checks={
        "response_loss_observed": response_lost,
        "commit_precedes_retries": committed_before_retries == 1,
        "both_retries_replayed": all(item.replay_count == 1 and item.committed_event_count == 0 for item in outcomes),
        "both_retries_completed_prefix": all(item.completed_event_count == 1 for item in outcomes),
        "single_authoritative_row": repository.row_counts()["audit.run_manifests"] == 1,
        "deterministic_retry_hash": len({item.final_decision_chain_sha256 for item in outcomes}) == 1,
    }))

    return tuple(results)


def _run_crash_matrices(repository_sha: str):
    campaign_points, campaign_crash_type, runtime_type, _ = _runtime_api()
    if tuple(RUNTIME_CRASH_POINTS) != _EXPECTED_RUNTIME_CRASH_POINTS:
        raise AssertionError("runtime crash point catalog/order changed")
    if tuple(campaign_points) != _EXPECTED_CAMPAIGN_CRASH_POINTS:
        raise AssertionError("campaign crash point catalog/order changed")
    spec, timeline = _bounded_inputs(events_per_segment=2)
    reference_repo = MemoryShadowRepository()
    reference = runtime_type(
        reference_repo, repository_sha, spec=spec, account_timeline=timeline
    ).run()
    run_ids = _run_ids(spec, timeline, repository_sha)

    runtime_results: list[dict[str, object]] = []
    for point_index, point in enumerate(RUNTIME_CRASH_POINTS):
        repository = MemoryShadowRepository()
        runtime = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
        crashed = False
        try:
            runtime.run(crash_at=point, crash_event_index=0)
        except Exception as exc:
            crashed = getattr(exc, "crash_point", None) == point
        committed_after_crash = repository.row_counts()["audit.run_manifests"]
        before = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline).inspect()
        post_commit = point == "after_transaction_commit_before_response"
        expected_rows = 1 if post_commit else 0
        target_present = repository.load_bundle(run_ids[0]) is not None
        recovered = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline).resume()
        runtime_results.append(_case_result(
            f"runtime_{point}",
            crash_point=point,
            lifecycle_ordinal=point_index,
            committed_after_crash=committed_after_crash,
            checks={
                "injected_crash_observed": crashed,
                "exact_atomic_commitment": committed_after_crash == expected_rows,
                "target_run_presence_exact": target_present is post_commit,
                "inspect_valid_exact": before.valid_bundle_count == expected_rows,
                "inspect_prefix_exact": before.completed_prefix_count == expected_rows,
                "inspect_missing_exact": before.missing_event_count == spec.event_count - expected_rows,
                "inspect_first_missing_exact": before.first_missing_index == expected_rows,
                "resume_complete": recovered.complete,
                "final_hash_matches": recovered.campaign_result_sha256 == reference.campaign_result_sha256,
                "exact_final_authority": repository.row_counts()["audit.run_manifests"] == spec.event_count,
                "no_production_write": recovered.safety_facts.production_write_count == 0,
            },
        ))

    campaign_expectations = {
        "before_corpus_initialization": (None, 0, 0, 0, 0, None),
        "after_campaign_spec_validation": (None, 0, 0, 0, 0, None),
        "before_first_event": (None, 0, 0, 0, 0, None),
        "after_event_bundle_commit": (0, 0, 1, 0, 1, None),
        "before_checkpoint_calculation": (0, 0, 1, 0, 1, None),
        "after_checkpoint_calculation": (0, 1, 1, 0, 1, None),
        "before_segment_completion": (1, 2, 2, 0, 2, None),
        "after_segment_completion": (1, 2, 2, 0, 2, None),
        "before_final_campaign_hash": (3, 4, 4, 0, None, None),
        "after_final_hash_before_cli_response": (
            3, 4, 4, 0, None, reference.campaign_result_sha256,
        ),
    }
    expected_progress_keys = (
        "campaign_id",
        "campaign_spec_sha256",
        "processed_event_count",
        "committed_row_count",
        "replay_count",
        "first_missing_index",
        "campaign_result_sha256",
        "network_read_count",
        "network_write_count",
        "production_transport_call_count",
        "authenticated_endpoint_call_count",
        "credential_read_count",
        "production_write_count",
        "production_submit_reachable",
        "production_cancel_reachable",
        "real_account_data_used",
        "operator_database_accessed",
        "complete",
    )
    campaign_results: list[dict[str, object]] = []
    for point_index, point in enumerate(campaign_points):
        crash_index, expected_processed, expected_committed, expected_replay, expected_first_missing, expected_result = campaign_expectations[point]
        repository = MemoryShadowRepository()
        runtime = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline)
        crashed = False
        progress = None
        try:
            runtime.run(crash_at=point, crash_event_index=crash_index)
        except campaign_crash_type as exc:
            crashed = exc.crash_point == point
            progress = dict(exc.progress)
        row_count = repository.row_counts()["audit.run_manifests"]
        canonical_rows = all(repository.load_bundle(run_id) is not None for run_id in run_ids[:row_count])
        recovered = runtime_type(repository, repository_sha, spec=spec, account_timeline=timeline).resume()
        public_zero_keys = (
            "network_read_count",
            "network_write_count",
            "production_transport_call_count",
            "authenticated_endpoint_call_count",
            "credential_read_count",
            "production_write_count",
            "production_submit_reachable",
            "production_cancel_reachable",
            "real_account_data_used",
            "operator_database_accessed",
        )
        campaign_results.append(_case_result(
            f"campaign_{point}",
            crash_point=point,
            lifecycle_ordinal=point_index,
            failure_progress_sha256=sha256_payload(progress),
            committed_after_crash=row_count,
            checks={
                "injected_crash_observed": crashed,
                "exact_progress_schema": isinstance(progress, dict) and tuple(progress) == expected_progress_keys,
                "exact_processed_count": progress is not None and progress["processed_event_count"] == expected_processed,
                "exact_committed_count": progress is not None and progress["committed_row_count"] == expected_committed and row_count == expected_committed,
                "exact_replay_count": progress is not None and progress["replay_count"] == expected_replay,
                "exact_first_missing": progress is not None and progress["first_missing_index"] == expected_first_missing,
                "exact_failure_result_hash": progress is not None and progress["campaign_result_sha256"] == expected_result,
                "no_false_complete": progress is not None and progress["complete"] is False,
                "public_safe_zero_authority": progress is not None and not any(progress[key] for key in public_zero_keys),
                "committed_rows_canonical": canonical_rows,
                "resume_complete": recovered.complete,
                "final_hash_matches": recovered.campaign_result_sha256 == reference.campaign_result_sha256,
                "exact_final_authority": repository.row_counts()["audit.run_manifests"] == spec.event_count,
                "no_production_write": recovered.safety_facts.production_write_count == 0,
            },
        ))
    return tuple(runtime_results), tuple(campaign_results)


def _run_corruption_rejection(repository_sha: str) -> int:
    from .shadow_campaign_runtime import ShadowCampaignOperationFailure

    _, _, runtime_type, _ = _runtime_api()
    spec, timeline, repository, _, run_ids = _bounded_baseline(repository_sha)
    with repository.store.lock:
        corrupted = deepcopy(repository.store.bundles[run_ids[0]])
        corrupted["decision"]["input_hash"] = "0" * 64
        repository.store.bundles[run_ids[0]] = corrupted
        expected_corrupted = deepcopy(corrupted)
    row_count = repository.row_counts()["audit.run_manifests"]
    try:
        runtime_type(
            repository, repository_sha, spec=spec, account_timeline=timeline
        ).inspect()
    except ShadowCampaignOperationFailure as exc:
        expected_progress = {
            "campaign_id": spec.campaign_id,
            "campaign_spec_sha256": spec.spec_sha256,
            "processed_event_count": 0,
            "committed_row_count": 0,
            "replay_count": 0,
            "first_missing_index": 0,
            "campaign_result_sha256": None,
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
            "complete": False,
        }
        if (
            type(exc) is not ShadowCampaignOperationFailure
            or exc.failure_stage != "repository_validation"
            or dict(exc.progress) != expected_progress
        ):
            raise AssertionError("corruption rejection was not exact and structured") from exc
    else:
        raise AssertionError("corrupted committed campaign bundle was accepted")
    with repository.store.lock:
        no_repair = repository.store.bundles[run_ids[0]] == expected_corrupted
    if (
        not no_repair
        or repository.row_counts()["audit.run_manifests"] != row_count
    ):
        raise AssertionError("corruption rejection repaired or rewrote authority")
    return 1


def _full_baseline_and_replay(repository_sha: str):
    _, _, runtime_type, _ = _runtime_api()
    repository = MemoryShadowRepository()
    runtime = runtime_type(repository, repository_sha)
    baseline = runtime.run()
    row_count = repository.row_counts()["audit.run_manifests"]
    if not baseline.complete or baseline.completed_event_count != 25_920 or row_count != 25_920:
        raise AssertionError("full historical campaign baseline did not complete")
    replay = runtime_type(repository, repository_sha).replay()
    row_count_after = repository.row_counts()["audit.run_manifests"]
    replay_case = _case_result("exact_full_replay", event_count=25_920, campaign_result_sha256=replay.campaign_result_sha256, checks={
        "replay_complete": replay.complete,
        "all_events_replayed": replay.replay_count == 25_920,
        "no_new_commits": replay.committed_event_count == 0,
        "row_count_unchanged": row_count_after == row_count,
        "decision_chain_equal": replay.final_decision_chain_sha256 == baseline.final_decision_chain_sha256,
        "segment_hashes_equal": replay.segment_result_hashes == baseline.segment_result_hashes,
        "window_hashes_equal": replay.window_result_hashes == baseline.window_result_hashes,
        "segment_counts_equal": replay.segment_decision_counts == baseline.segment_decision_counts,
        "campaign_hash_equal": replay.campaign_result_sha256 == baseline.campaign_result_sha256,
    })
    return baseline, replay, (replay_case,)


def _case_hashes(values: Sequence[Mapping[str, object]]) -> tuple[str, ...]:
    return tuple(str(value["result_sha256"]) for value in values)


def validate_historical_shadow_campaign_verifier_result(
    verifier: Mapping[str, object],
    *,
    repository_sha: str | None = None,
) -> None:
    """Reject incomplete, reordered, caller-fed, or cross-repository results."""

    if type(verifier) is not dict:
        raise TypeError("campaign verifier result must be a mapping")
    _validate_exact_verifier_tree(verifier)
    if tuple(verifier) != VERIFIER_RESULT_KEYS:
        raise ValueError("campaign verifier result keys/order differ from schema")
    if repository_sha is not None and type(repository_sha) is not str:
        raise TypeError("expected repository SHA must be exact text or None")
    expected_repository_sha = None if repository_sha is None else validate_git_commit_sha(repository_sha)
    if type(verifier["repository_sha"]) is not str:
        raise TypeError("campaign verifier repository SHA must be exact text")
    actual_repository_sha = validate_git_commit_sha(verifier["repository_sha"])
    if expected_repository_sha is not None and actual_repository_sha != expected_repository_sha:
        raise ValueError("campaign verifier result is bound to another repository")
    core = {key: verifier[key] for key in VERIFIER_RESULT_KEYS if key != "verifier_result_sha256"}
    if (
        type(verifier["verifier_result_sha256"]) is not str
        or _SHA256.fullmatch(verifier["verifier_result_sha256"]) is None
        or verifier["verifier_result_sha256"] != sha256_payload(core)
    ):
        raise ValueError("campaign verifier result self-hash is invalid")
    for key in (
        "schema_version", "equivalent_duration_days", "event_count",
        "segment_count", "corrupted_bundle_rejections",
    ):
        if type(verifier[key]) is not int:
            raise ValueError(f"{key} must be an exact integer, not bool/coercion")

    for key in (
        "verifier_implementation_sha256",
        "expected_hash_manifest_sha256",
        "corpus_spec_sha256",
        "corpus_generator_sha256",
        "corpus_generator_descriptor_sha256",
        "generator_implementation_sha256",
        "synthetic_account_timeline_sha256",
        "event_sequence_sha256",
        "corpus_campaign_result_sha256",
        "final_decision_chain_sha256",
        "campaign_result_sha256",
    ):
        if type(verifier[key]) is not str or _SHA256.fullmatch(verifier[key]) is None:
            raise ValueError(f"{key} is not a canonical SHA-256 digest")
    fixed = {
        "schema_version": 1,
        "operation": "phase8b_historical_shadow_campaign_verifier",
        "status": "passed",
        "campaign_version": SHADOW_CAMPAIGN_VERSION,
        "verifier_version": CAMPAIGN_VERIFIER_VERSION,
        "verifier_implementation_sha256": VERIFIER_IMPLEMENTATION_SHA256,
        "expected_hash_manifest_version": EXPECTED_FULL_HASH_MANIFEST_VERSION,
        "expected_hash_manifest_sha256": EXPECTED_FULL_HASH_MANIFEST_SHA256,
        "corpus_generator_version": SHADOW_CAMPAIGN_GENERATOR_VERSION,
        "corpus_spec_sha256": EXPECTED_FULL_CAMPAIGN_SPEC_SHA256,
        "corpus_generator_sha256": EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256,
        "corpus_generator_descriptor_sha256": EXPECTED_CORPUS_GENERATOR_SHA256,
        "generator_implementation_sha256": EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256,
        "synthetic_account_timeline_sha256": EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
        "timeframe": "5m",
        "equivalent_duration_days": 90,
        "event_count": 25_920,
        "segment_count": 12,
        "event_sequence_sha256": EXPECTED_FULL_EVENT_SEQUENCE_SHA256,
        "corpus_campaign_result_sha256": EXPECTED_FULL_CORPUS_RESULT_SHA256,
        "corpus_segment_result_hashes": dict(EXPECTED_FULL_SEGMENT_HASHES),
        "corpus_window_result_hashes": dict(EXPECTED_FULL_WINDOW_HASHES),
        "corrupted_bundle_rejections": 1,
    }
    if any(verifier[key] != value for key, value in fixed.items()):
        raise ValueError("campaign verifier fixed identity/hash field mismatch")
    segment_ids = tuple(EXPECTED_FULL_SEGMENT_HASHES)
    hash_catalogs = {
        "corpus_segment_result_hashes": segment_ids,
        "corpus_window_result_hashes": ("1d", "7d", "30d", "90d"),
        "segment_result_hashes": segment_ids,
        "window_result_hashes": ("1d", "7d", "30d", "90d"),
    }
    for field, expected_keys in hash_catalogs.items():
        values = verifier[field]
        if (
            type(values) is not dict
            or tuple(values) != expected_keys
            or any(
                type(value) is not str or _SHA256.fullmatch(value) is None
                for value in values.values()
            )
        ):
            raise ValueError(f"{field} has an invalid key catalog or digest")
    accepted = verifier["accepted_decision_count"]
    blocked = verifier["blocked_decision_count"]
    if (
        type(accepted) is not int
        or accepted < 0
        or type(blocked) is not int
        or blocked < 0
        or accepted + blocked != 25_920
    ):
        raise ValueError("global campaign decision counts are invalid")
    intent_count = verifier["shadow_intent_count"]
    if type(intent_count) is not int or not accepted <= intent_count <= 25_920:
        raise ValueError("campaign shadow intent count is invalid")
    blocker_frequencies = verifier["blocker_frequencies"]
    if (
        type(blocker_frequencies) is not dict
        or tuple(blocker_frequencies) != tuple(sorted(blocker_frequencies))
        or any(
            type(name) is not str
            or name not in PUBLIC_CAMPAIGN_BLOCKER_VOCABULARY
            or type(count) is not int
            or not 1 <= count <= blocked
            for name, count in blocker_frequencies.items()
        )
        or (blocked == 0) != (not blocker_frequencies)
        or (blocked > 0 and sum(blocker_frequencies.values()) < blocked)
    ):
        raise ValueError("campaign blocker vocabulary/counts are invalid")
    segment_counts = verifier["segment_decision_counts"]
    if type(segment_counts) is not dict or tuple(segment_counts) != segment_ids:
        raise ValueError("segment decision counts are incomplete or unordered")
    segment_accepted = 0
    segment_blocked = 0
    for counts, segment_spec in zip(
        segment_counts.values(), FULL_90D_CAMPAIGN_SPEC.segments
    ):
        if (
            type(counts) is not dict
            or tuple(counts) != ("accepted", "blocked")
            or type(counts["accepted"]) is not int
            or type(counts["blocked"]) is not int
            or counts["accepted"] < 0
            or counts["blocked"] < 0
            or counts["accepted"] + counts["blocked"] != segment_spec.event_count
        ):
            raise ValueError("segment decision count shape/total is invalid")
        segment_accepted += counts["accepted"]
        segment_blocked += counts["blocked"]
    if (segment_accepted, segment_blocked) != (accepted, blocked):
        raise ValueError("segment decision counts disagree with global totals")
    for result_key, expected_cases in CASE_CATALOGS.items():
        if passed_campaign_case_count(verifier, result_key) != len(expected_cases):
            raise ValueError(f"{result_key} pass count differs from exact catalog")
        hash_key = result_key.replace("_results", "_result_hashes")
        hashes = verifier[hash_key]
        if (
            type(hashes) is not tuple
            or len(hashes) != len(expected_cases)
            or any(
                type(value) is not str or _SHA256.fullmatch(value) is None
                for value in hashes
            )
            or hashes != tuple(
                value["result_sha256"] for value in verifier[result_key]
            )
        ):
            raise ValueError(f"{hash_key} differs from exact executable cases")
    if any(
        value["final_campaign_sha256"] != verifier["campaign_result_sha256"]
        for value in verifier["restart_results"]
        if value["case"].startswith("restart_checkpoint_")
    ):
        raise ValueError("restart results differ from the full campaign result")
    if (
        verifier["replay_results"][0]["campaign_result_sha256"]
        != verifier["campaign_result_sha256"]
    ):
        raise ValueError("replay result differs from the full campaign result")
    mutations = verifier["mutation_results"]
    if (
        {value["parent_campaign_sha256"] for value in mutations}
        != {verifier["campaign_result_sha256"]}
        or len({value["parent_policy_chain_sha256"] for value in mutations}) != 1
        or len({value["mutated_policy_chain_sha256"] for value in mutations})
        != len(_MUTATION_CASES)
        or len({value["mutation_lineage_sha256"] for value in mutations})
        != len(_MUTATION_CASES)
        or any(
            value["parent_policy_chain_sha256"] == value["mutated_policy_chain_sha256"]
            for value in mutations
        )
    ):
        raise ValueError("mutation lineage is incomplete or non-distinct")
    zero = verifier["zero_write_facts"]
    expected_zero_keys = (
        "network_read_count",
        "network_write_count",
        "production_transport_call_count",
        "authenticated_endpoint_call_count",
        "credential_read_count",
        "production_write_count",
        "production_submit_reachable",
        "production_cancel_reachable",
        "real_account_data_used",
        "operator_database_accessed",
    )
    zero_count_keys = expected_zero_keys[:6]
    zero_flag_keys = expected_zero_keys[6:]
    if (
        type(zero) is not dict
        or tuple(zero) != expected_zero_keys
        or any(type(zero[key]) is not int or zero[key] != 0 for key in zero_count_keys)
        or any(zero[key] is not False for key in zero_flag_keys)
    ):
        raise PermissionError("campaign verifier observed forbidden authority")
    postgres = verifier["postgresql_campaign"]
    if (
        type(postgres) is not dict
        or tuple(postgres)
        != ("classification", "event_count", "authoritative_storage_target")
        or type(postgres["classification"]) is not str
        or postgres["classification"] != POSTGRESQL_CAMPAIGN_NOT_EXECUTED
        or type(postgres["event_count"]) is not int
        or postgres["event_count"] != 0
        or type(postgres["authoritative_storage_target"]) is not str
        or postgres["authoritative_storage_target"] != "PostgreSQL_16"
    ):
        raise ValueError("campaign verifier PostgreSQL classification is invalid")


def _run_historical_shadow_campaign_verifier_uncached(
    repository_sha: str,
) -> dict[str, object]:
    baseline, replay, replay_results = _full_baseline_and_replay(repository_sha)
    full_corpus = calculate_shadow_campaign_corpus_hashes()
    compact_corpus = calculate_shadow_campaign_corpus_hashes(event_limit=1_440)
    validate_expected_hash_manifest()
    generator_implementation_sha256 = validate_generator_source_implementation()
    validate_expected_corpus_results(
        campaign_spec_sha256=FULL_90D_CAMPAIGN_SPEC.spec_sha256,
        synthetic_account_timeline_sha256=FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
        corpus_generator_sha256=SHADOW_CAMPAIGN_GENERATOR_SHA256,
        full_result=full_corpus,
        compact_result=compact_corpus,
    )
    if baseline.event_sequence_sha256 != EXPECTED_FULL_EVENT_SEQUENCE_SHA256:
        raise AssertionError("runtime event sequence differs from expected manifest")
    if replay.event_sequence_sha256 != baseline.event_sequence_sha256:
        raise AssertionError("full replay event sequence differs from baseline")
    if baseline.accepted_decision_count + baseline.blocked_decision_count != 25_920:
        raise AssertionError("campaign decision counts do not cover all events")

    restart_results = _run_restart_matrix(repository_sha)
    mutation_results = _run_mutation_matrix(
        repository_sha,
        parent_campaign_sha256=baseline.campaign_result_sha256,
    )
    anti_lookahead_results = _run_anti_lookahead_matrix(repository_sha)
    concurrency_results = _run_concurrency_matrix(repository_sha)
    runtime_crash_results, campaign_crash_results = _run_crash_matrices(repository_sha)
    corrupted_bundle_rejections = _run_corruption_rejection(repository_sha)

    zero_write_facts = {
        "network_read_count": baseline.safety_facts.network_read_count,
        "network_write_count": baseline.safety_facts.network_write_count,
        "production_transport_call_count": baseline.safety_facts.production_transport_call_count,
        "authenticated_endpoint_call_count": baseline.safety_facts.authenticated_endpoint_call_count,
        "credential_read_count": baseline.safety_facts.credential_read_count,
        "production_write_count": baseline.safety_facts.production_write_count,
        "production_submit_reachable": baseline.safety_facts.production_submit_reachable,
        "production_cancel_reachable": baseline.safety_facts.production_cancel_reachable,
        "real_account_data_used": baseline.safety_facts.real_account_data_used,
        "operator_database_accessed": baseline.safety_facts.operator_database_accessed,
    }
    if any(zero_write_facts.values()):
        raise PermissionError("historical campaign verifier observed forbidden authority")

    segment_decision_counts = {
        segment_id: {"accepted": counts["accepted"], "blocked": counts["blocked"]}
        for segment_id, counts in baseline.segment_decision_counts.items()
    }
    core: dict[str, object] = {
        "schema_version": 1,
        "operation": "phase8b_historical_shadow_campaign_verifier",
        "status": "passed",
        "repository_sha": repository_sha,
        "campaign_version": SHADOW_CAMPAIGN_VERSION,
        "verifier_version": CAMPAIGN_VERIFIER_VERSION,
        "verifier_implementation_sha256": VERIFIER_IMPLEMENTATION_SHA256,
        "expected_hash_manifest_version": EXPECTED_FULL_HASH_MANIFEST_VERSION,
        "expected_hash_manifest_sha256": EXPECTED_FULL_HASH_MANIFEST_SHA256,
        "corpus_generator_version": SHADOW_CAMPAIGN_GENERATOR_VERSION,
        "corpus_spec_sha256": FULL_90D_CAMPAIGN_SPEC.spec_sha256,
        "corpus_generator_sha256": generator_implementation_sha256,
        "corpus_generator_descriptor_sha256": SHADOW_CAMPAIGN_GENERATOR_SHA256,
        "generator_implementation_sha256": generator_implementation_sha256,
        "synthetic_account_timeline_sha256": FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE_SHA256,
        "timeframe": FULL_90D_CAMPAIGN_SPEC.timeframe,
        "equivalent_duration_days": FULL_90D_CAMPAIGN_SPEC.equivalent_duration_days,
        "event_count": baseline.completed_event_count,
        "segment_count": FULL_90D_CAMPAIGN_SPEC.segment_count,
        "event_sequence_sha256": baseline.event_sequence_sha256,
        "corpus_campaign_result_sha256": full_corpus.campaign_result_sha256,
        "corpus_segment_result_hashes": dict(full_corpus.segment_hashes),
        "corpus_window_result_hashes": dict(full_corpus.window_hashes),
        "segment_result_hashes": dict(baseline.segment_hashes),
        "window_result_hashes": dict(baseline.window_hashes),
        "accepted_decision_count": baseline.accepted_decision_count,
        "blocked_decision_count": baseline.blocked_decision_count,
        "segment_decision_counts": segment_decision_counts,
        "shadow_intent_count": baseline.shadow_intent_count,
        "blocker_frequencies": dict(sorted(baseline.blocker_frequencies.items())),
        "final_decision_chain_sha256": baseline.final_decision_chain_sha256,
        "campaign_result_sha256": baseline.campaign_result_sha256,
        "restart_results": restart_results,
        "restart_result_hashes": _case_hashes(restart_results),
        "replay_results": replay_results,
        "replay_result_hashes": _case_hashes(replay_results),
        "mutation_results": mutation_results,
        "mutation_result_hashes": _case_hashes(mutation_results),
        "anti_lookahead_results": anti_lookahead_results,
        "anti_lookahead_result_hashes": _case_hashes(anti_lookahead_results),
        "concurrency_results": concurrency_results,
        "concurrency_result_hashes": _case_hashes(concurrency_results),
        "runtime_crash_results": runtime_crash_results,
        "runtime_crash_result_hashes": _case_hashes(runtime_crash_results),
        "campaign_crash_results": campaign_crash_results,
        "campaign_crash_result_hashes": _case_hashes(campaign_crash_results),
        "corrupted_bundle_rejections": corrupted_bundle_rejections,
        "zero_write_facts": zero_write_facts,
        "postgresql_campaign": {
            "classification": POSTGRESQL_CAMPAIGN_NOT_EXECUTED,
            "event_count": 0,
            "authoritative_storage_target": "PostgreSQL_16",
        },
    }
    result = {**core, "verifier_result_sha256": sha256_payload(core)}
    validate_historical_shadow_campaign_verifier_result(result, repository_sha=repository_sha)
    return result


def run_historical_shadow_campaign_verifier(
    repository_sha: str,
) -> dict[str, object]:
    """Execute the exact campaign and every verifier matrix on each call."""

    if type(repository_sha) is not str:
        raise TypeError("campaign verifier repository SHA must be exact text")
    repository_sha = validate_git_commit_sha(repository_sha)
    result = _run_historical_shadow_campaign_verifier_uncached(repository_sha)
    return deepcopy(result)

__all__ = [
    "CAMPAIGN_VERIFIER_VERSION",
    "CASE_CATALOGS",
    "CASE_RESULT_SCHEMAS",
    "POSTGRESQL_CAMPAIGN_NOT_EXECUTED",
    "PUBLIC_CAMPAIGN_BLOCKER_VOCABULARY",
    "VERIFIER_IMPLEMENTATION_SHA256",
    "VERIFIER_RESULT_KEYS",
    "passed_campaign_case_count",
    "run_historical_shadow_campaign_verifier",
    "validate_historical_shadow_campaign_verifier_result",
]
