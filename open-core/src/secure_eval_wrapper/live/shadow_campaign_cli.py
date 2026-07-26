"""Public-safe CLI for the deterministic Phase 8B historical shadow campaign."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from uuid import UUID

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .identity import resolve_runtime_repository_identity, validate_git_commit_sha
from .shadow_campaign_accounts import synthetic_account_snapshot_for_event
from .shadow_campaign_corpus import FULL_90D_CAMPAIGN_SPEC, iter_shadow_campaign_events
from .shadow_campaign_runtime import (
    _copy_shadow_campaign_failure_progress,
    ShadowCampaignProgress,
    ShadowCampaignOperationFailure,
    ShadowCampaignResult,
    ShadowCampaignSpecConflict,
    ShadowCampaignRuntime,
    ShadowCampaignInjectedCrash,
    derive_shadow_campaign_run_id,
)
from .shadow_models import ShadowSafetyFacts
from .shadow_repository import (
    PostgresShadowRepository,
    ShadowInjectedCrash,
    ShadowCampaignRepositoryCorruption,
    validate_shadow_campaign_database_name,
    validate_shadow_postgres_host,
)


_OPERATION = "phase8b_historical_shadow_campaign"
_CAMPAIGN_NAME = "full-90d"
_COMMANDS = ("plan", "run", "resume", "inspect", "verify")
_PLAN_SAMPLE_INDEXES = tuple(sorted(
    {0, 287, 2_015, 8_639, 25_919}
    | {segment.start_event_index for segment in FULL_90D_CAMPAIGN_SPEC.segments}
    | {
        segment.end_event_index_exclusive - 1
        for segment in FULL_90D_CAMPAIGN_SPEC.segments
    }
))
_CANONICAL_SEGMENT_IDS = tuple(
    segment.segment_id for segment in FULL_90D_CAMPAIGN_SPEC.segments
)
_CANONICAL_SEGMENT_SIZES = tuple(
    segment.event_count for segment in FULL_90D_CAMPAIGN_SPEC.segments
)
_CANONICAL_WINDOWS = tuple(FULL_90D_CAMPAIGN_SPEC.windows.items())

# Reviewed outputs of the shared public/synthetic validation and guarded-live
# policy path. CLI data may contain a subset; arbitrary vocabulary is rejected.
_REVIEWED_POLICY_BLOCKERS = frozenset(
    {
        "approval_notional", "ask_must_be_positive", "bid_must_be_positive",
        "conflicting_account_classification", "conflicting_public_sources",
        "crossed_bid_ask", "duplicate_public_response_rows",
        "duplicate_synthetic_position", "excessive_reserved_notional",
        "fixture_classification_mismatch", "fixture_market_data_forbidden",
        "incomplete_public_response", "insufficient_base_balance",
        "insufficient_quote_balance", "instrument_delisted",
        "instrument_not_allowed", "instrument_not_live", "kill_switch_not_armed",
        "malformed_account_snapshot", "malformed_public_response",
        "market_data_currency_mismatch", "market_data_future",
        "market_data_identity_mismatch", "market_data_instrument_mismatch",
        "market_data_invalid", "market_data_non_final", "market_data_price_missing",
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
    }
)
_OPERATION_FAILURE_STAGES = (
    "repository_validation",
    "event_execution",
    "final_repository_validation",
)
_FAILURE_COMBINATIONS = frozenset(
    {
        ("unknown", "argument_validation", "invalid_campaign_arguments"),
        ("plan", "planning", "campaign_plan_failed_closed"),
        ("unknown", "serialization", "campaign_result_serialization_failed"),
        *((
            command,
            "target_or_runtime",
            "campaign_operation_failed_closed",
        ) for command in _COMMANDS[1:]),
        *((
            command,
            "campaign_runtime",
            "campaign_runtime_interrupted",
        ) for command in _COMMANDS[1:]),
        *((
            command,
            stage,
            "campaign_operation_failed_closed",
        ) for command in _COMMANDS[1:] for stage in _OPERATION_FAILURE_STAGES),
        *((
            command,
            stage,
            "campaign_authority_conflict",
        ) for command in _COMMANDS[1:] for stage in (
            "event_execution", "final_repository_validation",
        )),
    }
)

_SAFETY_OUTPUT_KEYS = (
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
_CLI_PUBLIC_OUTPUT_KEY_ALLOWLISTS = frozenset(
    {
        (
            "operation", "command", "status", "commands", "campaigns",
            "password_argument_supported",
        ) + _SAFETY_OUTPUT_KEYS,
        (
            "operation", "command", "status", "campaign_id",
            "processed_event_count", "committed_row_count", "first_missing_index",
            "failure_stage", "blockers",
        ) + _SAFETY_OUTPUT_KEYS,
        (
            "operation", "command", "status", "campaign_id", "repository_sha",
            "campaign_spec_sha256", "corpus_generator_sha256", "event_count",
            "segment_count", "timeframe", "expected_run_id_count",
            "expected_run_id_set_sha256", "expected_deterministic_run_ids",
            "postgresql_version_required", "postgresql_host_rule",
            "postgresql_database_rule", "database_connection_attempted",
            "socket_opened",
        ) + _SAFETY_OUTPUT_KEYS,
        (
            "operation", "command", "status", "campaign_id",
            "campaign_spec_sha256", "repository_sha", "total_event_count",
            "processed_event_count", "committed_row_count",
            "completed_event_count", "missing_event_count", "first_missing_index",
            "accepted_decision_count", "blocked_decision_count",
            "shadow_intent_count", "blocker_frequencies", "segment_decision_counts",
            "segment_result_hashes", "window_result_hashes",
            "event_sequence_sha256", "final_decision_chain_sha256",
            "campaign_result_sha256", "persisted_count", "replay_count",
        ) + _SAFETY_OUTPUT_KEYS,
        (
            "operation", "command", "status", "campaign_id",
            "campaign_spec_sha256", "repository_sha", "total_event_count",
            "completed_event_count", "missing_event_count", "valid_bundle_count",
            "invalid_bundle_count", "first_missing_index", "segment_completion",
            "accepted_decision_count", "blocked_decision_count",
            "shadow_intent_count", "blocker_frequencies", "segment_decision_counts",
            "segment_result_hashes", "window_result_hashes",
            "event_sequence_sha256", "final_decision_chain_sha256",
            "campaign_result_sha256",
        ) + _SAFETY_OUTPUT_KEYS,
    }
)
_UNSAFE_PUBLIC_TEXT = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\[^\\]+[\\/]|"
    r"/(?:home|users|tmp|root|workspace|etc)(?:/|$)|/var/private(?:/|$)|"
    r"(?:postgres(?:ql)?|https?)://|"
    r"(?:authorization|password|passphrase|api[_ -]?key|bearer)[ \\t]*[:=])",
    re.I,
)
_UNSAFE_NESTED_KEY = re.compile(
    r"(?:user(?:name)?|dsn|secret|passphrase|api_?key|raw_?(?:market|account|trade)|"
    r"private_?(?:strategy|alpha)|actual_?(?:balance|position|order))",
    re.I,
)


def _mapping(
    value: object,
    keys: tuple[str, ...],
    name: str,
) -> dict[str, object]:
    if type(value) is not dict or tuple(value) != keys:
        raise ValueError(f"{name} differs from the fixed object schema")
    return value


def _array(value: object, name: str) -> list[object]:
    if type(value) is not list:
        raise ValueError(f"{name} must be an exact JSON array")
    return value


def _integer(
    value: object,
    name: str,
    *,
    maximum: int | None = None,
    positive: bool = False,
) -> int:
    if type(value) is not int or value < (1 if positive else 0):
        raise ValueError(f"{name} must be an exact non-negative integer")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} exceeds its fixed maximum")
    return value


def _text(value: object, name: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{name} must be non-empty text")
    return value


def _boolean(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be an exact boolean")
    return value


def _digest(value: object, name: str) -> str:
    text_value = _text(value, name)
    if re.fullmatch(r"[0-9a-f]{64}", text_value) is None:
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")
    return text_value


def _git_sha(value: object, name: str) -> str:
    text_value = _text(value, name)
    if re.fullmatch(r"[0-9a-f]{40}", text_value) is None:
        raise ValueError(f"{name} must be a lowercase full Git commit SHA")
    return text_value


def _uuid(value: object, name: str) -> str:
    text_value = _text(value, name)
    try:
        parsed = UUID(text_value)
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"{name} must be a canonical UUID") from exc
    if str(parsed) != text_value:
        raise ValueError(f"{name} must be a canonical UUID")
    return text_value


def _exact(value: object, expected: object, name: str) -> None:
    if type(value) is not type(expected) or value != expected:
        raise ValueError(f"{name} differs from its fixed value")


def _safety(payload: Mapping[str, object], *, require_zero: bool) -> None:
    counters = tuple(
        _integer(payload[key], key) for key in _SAFETY_OUTPUT_KEYS[:6]
    )
    for key in _SAFETY_OUTPUT_KEYS[6:]:
        if _boolean(payload[key], key) is not False:
            raise ValueError(f"{key} must remain false")
    if require_zero and any(counters):
        raise ValueError("historical campaign success must have zero safety counts")


def _blocker_frequencies(value: object, blocked_count: int) -> None:
    if type(value) is not dict:
        raise ValueError("blocker_frequencies must be an exact JSON object")
    keys = tuple(value)
    if keys != tuple(sorted(keys)):
        raise ValueError("blocker_frequencies must use sorted key order")
    total = 0
    for key, count in value.items():
        if type(key) is not str or key not in _REVIEWED_POLICY_BLOCKERS:
            raise ValueError("blocker_frequencies contains unreviewed vocabulary")
        total += _integer(count, f"blocker_frequencies.{key}", positive=True)
    if (blocked_count == 0) != (total == 0):
        raise ValueError("blocker_frequencies disagree with blocked decisions")
    if blocked_count and total < blocked_count:
        raise ValueError("blocker_frequencies undercount blocked decisions")


def _segment_counts(
    value: object,
    *,
    accepted_count: int,
    blocked_count: int,
    expected_segment_totals: tuple[int, ...],
) -> None:
    mapping = _mapping(value, _CANONICAL_SEGMENT_IDS, "segment_decision_counts")
    accepted_total = 0
    blocked_total = 0
    for segment_id, maximum, expected_total in zip(
        _CANONICAL_SEGMENT_IDS,
        _CANONICAL_SEGMENT_SIZES,
        expected_segment_totals,
    ):
        counts = _mapping(
            mapping[segment_id], ("accepted", "blocked"),
            f"segment_decision_counts.{segment_id}",
        )
        accepted = _integer(counts["accepted"], "segment accepted", maximum=maximum)
        blocked = _integer(counts["blocked"], "segment blocked", maximum=maximum)
        if accepted + blocked != expected_total:
            raise ValueError("segment decision counts disagree with segment completion")
        accepted_total += accepted
        blocked_total += blocked
    if accepted_total != accepted_count or blocked_total != blocked_count:
        raise ValueError("segment decision counts disagree with campaign totals")


def _hash_prefix(
    value: object,
    canonical_keys: tuple[str, ...],
    expected_length: int,
    name: str,
) -> None:
    if type(value) is not dict:
        raise ValueError(f"{name} must be an exact JSON object")
    if tuple(value) != canonical_keys[:expected_length]:
        raise ValueError(f"{name} must be the canonical completed prefix")
    for key, digest in value.items():
        _digest(digest, f"{name}.{key}")


def _prefix_lengths(first_missing_index: int | None) -> tuple[int, int]:
    prefix_count = (
        FULL_90D_CAMPAIGN_SPEC.event_count
        if first_missing_index is None
        else first_missing_index
    )
    segment_length = sum(
        segment.end_event_index_exclusive <= prefix_count
        for segment in FULL_90D_CAMPAIGN_SPEC.segments
    )
    window_length = sum(count <= prefix_count for _, count in _CANONICAL_WINDOWS)
    return segment_length, window_length


def _validate_help(payload: dict[str, object]) -> None:
    _exact(payload["operation"], _OPERATION, "operation")
    _exact(payload["command"], "help", "command")
    _exact(payload["status"], "available", "status")
    commands = _array(payload["commands"], "commands")
    campaigns = _array(payload["campaigns"], "campaigns")
    if tuple(commands) != _COMMANDS or campaigns != [_CAMPAIGN_NAME]:
        raise ValueError("help vocabulary differs from the fixed interface")
    if _boolean(payload["password_argument_supported"], "password support") is not False:
        raise ValueError("password arguments must remain unsupported")
    _safety(payload, require_zero=True)


def _validate_failure(payload: dict[str, object]) -> None:
    _exact(payload["operation"], _OPERATION, "operation")
    command = _text(payload["command"], "command")
    _exact(payload["status"], "blocked", "status")
    _exact(
        payload["campaign_id"], FULL_90D_CAMPAIGN_SPEC.campaign_id,
        "campaign_id",
    )
    _integer(
        payload["processed_event_count"],
        "processed_event_count",
        maximum=FULL_90D_CAMPAIGN_SPEC.event_count,
    )
    _integer(
        payload["committed_row_count"],
        "committed_row_count",
        maximum=FULL_90D_CAMPAIGN_SPEC.event_count,
    )
    first_missing = payload["first_missing_index"]
    if first_missing is not None:
        _integer(
            first_missing, "first_missing_index",
            maximum=FULL_90D_CAMPAIGN_SPEC.event_count - 1,
        )
    failure_stage = _text(payload["failure_stage"], "failure_stage")
    blockers = _array(payload["blockers"], "blockers")
    if len(blockers) != 1 or type(blockers[0]) is not str:
        raise ValueError("failure payload requires exactly one reviewed blocker")
    if (command, failure_stage, blockers[0]) not in _FAILURE_COMBINATIONS:
        raise ValueError("failure command, stage, or blocker is not reviewed")
    _safety(payload, require_zero=False)


def _validate_plan(payload: dict[str, object]) -> None:
    spec = FULL_90D_CAMPAIGN_SPEC
    for key, expected in (
        ("operation", _OPERATION), ("command", "plan"),
        ("status", "planned_no_connection"), ("campaign_id", spec.campaign_id),
        ("campaign_spec_sha256", spec.spec_sha256),
        ("corpus_generator_sha256", spec.corpus_generator_sha256),
        ("event_count", spec.event_count), ("segment_count", spec.segment_count),
        ("timeframe", spec.timeframe), ("expected_run_id_count", spec.event_count),
        ("postgresql_version_required", 16),
        ("postgresql_host_rule", "literal_loopback_only"),
        ("postgresql_database_rule", "secure_eval_phase8b_shadow_campaign_<safe_suffix>"),
        ("database_connection_attempted", False), ("socket_opened", False),
    ):
        _exact(payload[key], expected, key)
    _git_sha(payload["repository_sha"], "repository_sha")
    _digest(payload["expected_run_id_set_sha256"], "expected_run_id_set_sha256")
    samples = _array(payload["expected_deterministic_run_ids"], "run ID samples")
    if len(samples) != len(_PLAN_SAMPLE_INDEXES):
        raise ValueError("plan must expose exactly 26 deterministic run ID samples")
    for sample, expected_index in zip(samples, _PLAN_SAMPLE_INDEXES):
        row = _mapping(sample, ("event_index", "shadow_run_id"), "run ID sample")
        _exact(row["event_index"], expected_index, "sample event_index")
        _uuid(row["shadow_run_id"], "sample shadow_run_id")
    _safety(payload, require_zero=True)


def _validate_result(payload: dict[str, object]) -> None:
    spec = FULL_90D_CAMPAIGN_SPEC
    _exact(payload["operation"], _OPERATION, "operation")
    if _text(payload["command"], "command") not in ("run", "resume"):
        raise ValueError("result command is not reviewed")
    _exact(payload["campaign_id"], spec.campaign_id, "campaign_id")
    _exact(payload["campaign_spec_sha256"], spec.spec_sha256, "campaign spec")
    _git_sha(payload["repository_sha"], "repository_sha")
    _exact(payload["total_event_count"], spec.event_count, "total_event_count")
    total = spec.event_count
    processed = _integer(payload["processed_event_count"], "processed_event_count", maximum=total)
    committed = _integer(payload["committed_row_count"], "committed_row_count", maximum=total)
    completed = _integer(payload["completed_event_count"], "completed_event_count", maximum=total)
    _exact(payload["missing_event_count"], total - completed, "missing_event_count")
    first_missing = payload["first_missing_index"]
    if completed == total:
        if first_missing is not None:
            raise ValueError("complete result cannot have a first missing index")
        _exact(payload["status"], "complete", "status")
    else:
        _exact(first_missing, completed, "first_missing_index")
        _exact(payload["status"], "partial", "status")
    accepted = _integer(payload["accepted_decision_count"], "accepted count", maximum=completed)
    blocked = _integer(payload["blocked_decision_count"], "blocked count", maximum=completed)
    if accepted + blocked != completed:
        raise ValueError("decision totals disagree with completed events")
    intents = _integer(payload["shadow_intent_count"], "intent count", maximum=completed)
    if intents < accepted:
        raise ValueError("accepted decisions require hypothetical intents")
    _blocker_frequencies(payload["blocker_frequencies"], blocked)
    remaining = completed
    segment_totals = []
    for size in _CANONICAL_SEGMENT_SIZES:
        segment_total = min(size, remaining)
        segment_totals.append(segment_total)
        remaining -= segment_total
    _segment_counts(
        payload["segment_decision_counts"], accepted_count=accepted,
        blocked_count=blocked, expected_segment_totals=tuple(segment_totals),
    )
    segment_length, window_length = _prefix_lengths(first_missing)
    _hash_prefix(
        payload["segment_result_hashes"],
        _CANONICAL_SEGMENT_IDS,
        segment_length,
        "segment_result_hashes",
    )
    _hash_prefix(
        payload["window_result_hashes"],
        tuple(key for key, _ in _CANONICAL_WINDOWS),
        window_length,
        "window_result_hashes",
    )
    _digest(payload["event_sequence_sha256"], "event_sequence_sha256")
    _digest(payload["final_decision_chain_sha256"], "final_decision_chain_sha256")
    campaign_hash = payload["campaign_result_sha256"]
    if completed == total:
        _digest(campaign_hash, "campaign_result_sha256")
    elif campaign_hash is not None:
        raise ValueError("partial result cannot have a campaign result hash")
    persisted = _integer(payload["persisted_count"], "persisted_count", maximum=total)
    replayed = _integer(payload["replay_count"], "replay_count", maximum=total)
    if committed != persisted or processed != persisted + replayed or processed > completed:
        raise ValueError("operation persistence counts are inconsistent")
    _safety(payload, require_zero=True)


def _validate_progress(payload: dict[str, object]) -> None:
    spec = FULL_90D_CAMPAIGN_SPEC
    _exact(payload["operation"], _OPERATION, "operation")
    command = _text(payload["command"], "command")
    if command not in ("inspect", "verify"):
        raise ValueError("progress command is not reviewed")
    _exact(payload["campaign_id"], spec.campaign_id, "campaign_id")
    _exact(payload["campaign_spec_sha256"], spec.spec_sha256, "campaign spec")
    _git_sha(payload["repository_sha"], "repository_sha")
    _exact(payload["total_event_count"], spec.event_count, "total_event_count")
    total = spec.event_count
    completed = _integer(payload["completed_event_count"], "completed count", maximum=total)
    missing = _integer(payload["missing_event_count"], "missing count", maximum=total)
    valid = _integer(payload["valid_bundle_count"], "valid bundle count", maximum=total)
    invalid = _integer(payload["invalid_bundle_count"], "invalid bundle count", maximum=total)
    if completed != valid or missing != total - completed or invalid != 0:
        raise ValueError("progress bundle counts are inconsistent")
    first_missing = payload["first_missing_index"]
    complete = completed == total
    if complete:
        if first_missing is not None:
            raise ValueError("complete progress cannot have a first missing index")
        _exact(
            payload["status"],
            "verified" if command == "verify" else "complete",
            "status",
        )
    else:
        _integer(first_missing, "first_missing_index", maximum=total - 1)
        _exact(payload["status"], "incomplete", "status")
    completion = _mapping(
        payload["segment_completion"],
        _CANONICAL_SEGMENT_IDS,
        "segment_completion",
    )
    segment_totals = tuple(
        _integer(
            completion[segment_id],
            f"segment_completion.{segment_id}",
            maximum=size,
        )
        for segment_id, size in zip(_CANONICAL_SEGMENT_IDS, _CANONICAL_SEGMENT_SIZES)
    )
    if sum(segment_totals) != completed:
        raise ValueError("segment completion disagrees with completed events")
    accepted = _integer(
        payload["accepted_decision_count"], "accepted count", maximum=completed
    )
    blocked = _integer(
        payload["blocked_decision_count"], "blocked count", maximum=completed
    )
    if accepted + blocked != completed:
        raise ValueError("decision totals disagree with completed events")
    intents = _integer(
        payload["shadow_intent_count"], "intent count", maximum=completed
    )
    if intents < accepted:
        raise ValueError("accepted decisions require hypothetical intents")
    _blocker_frequencies(payload["blocker_frequencies"], blocked)
    _segment_counts(
        payload["segment_decision_counts"], accepted_count=accepted,
        blocked_count=blocked, expected_segment_totals=segment_totals,
    )
    segment_length, window_length = _prefix_lengths(first_missing)
    _hash_prefix(
        payload["segment_result_hashes"],
        _CANONICAL_SEGMENT_IDS,
        segment_length,
        "segment_result_hashes",
    )
    _hash_prefix(
        payload["window_result_hashes"],
        tuple(key for key, _ in _CANONICAL_WINDOWS),
        window_length,
        "window_result_hashes",
    )
    _digest(payload["event_sequence_sha256"], "event_sequence_sha256")
    _digest(payload["final_decision_chain_sha256"], "final_decision_chain_sha256")
    campaign_hash = payload["campaign_result_sha256"]
    if complete:
        _digest(campaign_hash, "campaign_result_sha256")
    elif campaign_hash is not None:
        raise ValueError("incomplete progress cannot have a campaign result hash")
    _safety(payload, require_zero=True)


def _validate_public_output(payload: Mapping[str, object]) -> None:
    if type(payload) is not dict or tuple(payload) not in _CLI_PUBLIC_OUTPUT_KEY_ALLOWLISTS:
        raise ValueError("campaign CLI output keys differ from the fixed allowlist")
    if "failure_stage" in payload:
        _validate_failure(payload)
    elif payload["command"] == "help":
        _validate_help(payload)
    elif payload["command"] == "plan":
        _validate_plan(payload)
    elif "processed_event_count" in payload:
        _validate_result(payload)
    else:
        _validate_progress(payload)


def _scan_public_output(value: object, *, nested: bool = False) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("campaign CLI output keys must be text")
            if nested and (
                _UNSAFE_NESTED_KEY.search(key) or _UNSAFE_PUBLIC_TEXT.search(key)
            ):
                raise ValueError("campaign CLI output contains an unsafe nested key")
            _scan_public_output(item, nested=True)
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for item in value:
            _scan_public_output(item, nested=True)
        return
    if isinstance(value, str) and _UNSAFE_PUBLIC_TEXT.search(value):
        raise ValueError("campaign CLI output contains unsafe text")


class CampaignCliUsageError(ValueError):
    """Argument failure that deliberately carries no caller-provided text."""


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - argparse dispatch
        raise CampaignCliUsageError("invalid historical campaign arguments")


def _postgres_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--postgres-database", required=True)
    parser.add_argument("--postgres-host", default="127.0.0.1")
    parser.add_argument("--postgres-port", type=int, default=5432)
    parser.add_argument("--postgres-user")
    parser.add_argument("--postgres-sslmode", default="disable")
    parser.add_argument("--repository-sha")
    parser.add_argument("--campaign", choices=(_CAMPAIGN_NAME,), default=_CAMPAIGN_NAME)


def _parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="secure-eval-live-shadow-campaign",
        add_help=False,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", add_help=False)
    plan.add_argument("--campaign", choices=(_CAMPAIGN_NAME,), default=_CAMPAIGN_NAME)
    plan.add_argument("--repository-sha", required=True)
    for name in ("run", "resume", "inspect", "verify"):
        _postgres_arguments(commands.add_parser(name, add_help=False))
    return parser


def _zero_facts() -> ShadowSafetyFacts:
    return ShadowSafetyFacts(network_read_count=0)


def _facts_payload(facts: ShadowSafetyFacts | None = None) -> dict[str, object]:
    facts = _zero_facts() if facts is None else facts
    return {
        "network_read_count": facts.network_read_count,
        "network_write_count": facts.network_write_count,
        "production_transport_call_count": facts.production_transport_call_count,
        "authenticated_endpoint_call_count": facts.authenticated_endpoint_call_count,
        "credential_read_count": facts.credential_read_count,
        "production_write_count": facts.production_write_count,
        "production_submit_reachable": False,
        "production_cancel_reachable": False,
        "real_account_data_used": False,
        "operator_database_accessed": False,
    }


def _segment_decision_counts_payload(
    values: Mapping[str, Mapping[str, int]],
) -> dict[str, dict[str, int]]:
    return {
        segment_id: {
            "accepted": values[segment_id]["accepted"],
            "blocked": values[segment_id]["blocked"],
        }
        for segment_id in _CANONICAL_SEGMENT_IDS
    }


def _help_payload() -> dict[str, object]:
    return {
        "operation": _OPERATION,
        "command": "help",
        "status": "available",
        "commands": list(_COMMANDS),
        "campaigns": [_CAMPAIGN_NAME],
        "password_argument_supported": False,
        **_facts_payload(),
    }


def _failure_payload(
    command: str,
    blocker: str,
    *,
    failure_stage: str,
    processed_event_count: int = 0,
    committed_row_count: int = 0,
    first_missing_index: int | None = 0,
) -> dict[str, object]:
    return {
        "operation": _OPERATION,
        "command": command,
        "status": "blocked",
        "campaign_id": FULL_90D_CAMPAIGN_SPEC.campaign_id,
        "processed_event_count": processed_event_count,
        "committed_row_count": committed_row_count,
        "first_missing_index": first_missing_index,
        "failure_stage": failure_stage,
        "blockers": [blocker],
        **_facts_payload(),
    }


def _failure_payload_from_progress(
    command: str,
    progress: Mapping[str, object],
    *,
    failure_stage: str = "campaign_runtime",
    blocker: str = "campaign_runtime_interrupted",
) -> dict[str, object]:
    """Project only fixed, validated counters from a structured runtime failure."""

    if (
        type(command) is not str
        or type(failure_stage) is not str
        or type(blocker) is not str
        or (command, failure_stage, blocker) not in _FAILURE_COMBINATIONS
    ):
        raise ValueError("campaign failure projection is not reviewed")
    if type(progress) is not dict:
        raise TypeError("campaign failure progress must be an exact mapping")
    counts: dict[str, int] = {}
    for key in (
        "processed_event_count",
        "committed_row_count",
        "network_read_count",
        "network_write_count",
        "production_transport_call_count",
        "authenticated_endpoint_call_count",
        "credential_read_count",
        "production_write_count",
    ):
        value = progress.get(key)
        if type(value) is not int or value < 0:
            raise ValueError("campaign failure progress contains an invalid counter")
        counts[key] = value
    first_missing_index = progress.get("first_missing_index")
    if first_missing_index is not None and (
        type(first_missing_index) is not int or first_missing_index < 0
    ):
        raise ValueError("campaign failure progress has an invalid missing index")
    payload = _failure_payload(
        command,
        blocker,
        failure_stage=failure_stage,
        processed_event_count=counts["processed_event_count"],
        committed_row_count=counts["committed_row_count"],
        first_missing_index=first_missing_index,
    )
    for key in _SAFETY_OUTPUT_KEYS[:6]:
        payload[key] = counts[key]
    for key in ("production_submit_reachable", "production_cancel_reachable"):
        value = progress.get(key)
        if type(value) is not bool:
            raise ValueError("campaign failure progress has an invalid authority fact")
        payload[key] = value
    for key in ("real_account_data_used", "operator_database_accessed"):
        value = progress.get(key)
        if type(value) is not bool:
            raise ValueError("campaign failure progress has an invalid data-authority fact")
        payload[key] = value
    return payload


def _serialization_failure_progress(
    payload: Mapping[str, object],
) -> tuple[int, int, int | None]:
    """Salvage only bounded scalar progress; never inspect unsafe nested data."""

    def bounded_integer(key: str, *, maximum: int) -> int | None:
        try:
            value = payload.get(key)
        except Exception:
            return None
        if type(value) is int and 0 <= value <= maximum:
            return value
        return None

    processed = bounded_integer(
        "processed_event_count", maximum=FULL_90D_CAMPAIGN_SPEC.event_count
    )
    if processed is None:
        processed = bounded_integer(
            "completed_event_count", maximum=FULL_90D_CAMPAIGN_SPEC.event_count
        )
    committed = bounded_integer(
        "committed_row_count", maximum=FULL_90D_CAMPAIGN_SPEC.event_count
    )
    try:
        first_missing = payload.get("first_missing_index")
    except Exception:
        first_missing = 0
    if first_missing is not None and (
        type(first_missing) is not int
        or not 0 <= first_missing < FULL_90D_CAMPAIGN_SPEC.event_count
    ):
        first_missing = 0
    return processed or 0, committed or 0, first_missing

def _emit(payload: Mapping[str, object]) -> bool:
    """Emit only JSON; discard serialization details on the failure path."""

    try:
        _validate_public_output(payload)
        _scan_public_output(payload)
        encoded = json.dumps(dict(payload), ensure_ascii=True, separators=(",", ":"))
    except Exception:
        processed_event_count, committed_row_count, first_missing_index = (
            _serialization_failure_progress(payload)
        )
        encoded = json.dumps(
            _failure_payload(
                "unknown",
                "campaign_result_serialization_failed",
                failure_stage="serialization",
                processed_event_count=processed_event_count,
                committed_row_count=committed_row_count,
                first_missing_index=first_missing_index,
            ),
            ensure_ascii=True,
            separators=(",", ":"),
        )
        print(encoded)
        return False
    print(encoded)
    return True


def _repository_sha(value: str | None) -> str:
    observed = resolve_runtime_repository_identity().observed_commit_sha
    if value is not None:
        reviewed = validate_git_commit_sha(value)
        if reviewed != observed:
            raise PermissionError(
                "historical campaign repository SHA differs from runtime identity"
            )
    return observed


def _connect(args):
    """Validate all target authority before importing a driver or opening a socket."""

    database = validate_shadow_campaign_database_name(args.postgres_database)
    host = validate_shadow_postgres_host(args.postgres_host)
    if (
        isinstance(args.postgres_port, bool)
        or not isinstance(args.postgres_port, int)
        or not 1 <= args.postgres_port <= 65_535
    ):
        raise PermissionError("historical campaign PostgreSQL port is invalid")
    if args.postgres_sslmode not in {"disable", "require", "verify-ca", "verify-full"}:
        raise PermissionError("historical campaign PostgreSQL sslmode is invalid")
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("historical campaign requires the postgres extra") from exc
    connect_arguments: dict[str, object] = {
        "host": host,
        "port": args.postgres_port,
        "dbname": database,
        "sslmode": args.postgres_sslmode,
    }
    if args.postgres_user:
        connect_arguments["user"] = args.postgres_user
    # No password parameter exists: authentication is delegated only to libpq.
    return database, host, psycopg.connect(**connect_arguments)


def _plan_payload(repository_sha: str) -> dict[str, object]:
    spec = FULL_90D_CAMPAIGN_SPEC
    run_id_chain = sha256_payload(
        {
            "operation": "phase8b-historical-shadow-run-id-set-v1",
            "repository_sha": repository_sha,
            "campaign_spec_sha256": spec.spec_sha256,
        }
    )
    samples: list[dict[str, object]] = []
    for event in iter_shadow_campaign_events(spec):
        account = synthetic_account_snapshot_for_event(event.event_index)
        run_id = derive_shadow_campaign_run_id(
            campaign_id=spec.campaign_id,
            event_index=event.event_index,
            event_sha256=event.event_sha256,
            synthetic_account_snapshot_sha256=account.snapshot_sha256,
            repository_sha=repository_sha,
            campaign_spec_sha256=spec.spec_sha256,
        )
        run_id_chain = sha256_payload(
            {
                "prior_sha256": run_id_chain,
                "event_index": event.event_index,
                "shadow_run_id": str(run_id),
            }
        )
        if event.event_index in _PLAN_SAMPLE_INDEXES:
            samples.append(
                {"event_index": event.event_index, "shadow_run_id": str(run_id)}
            )
    return {
        "operation": _OPERATION,
        "command": "plan",
        "status": "planned_no_connection",
        "campaign_id": spec.campaign_id,
        "repository_sha": repository_sha,
        "campaign_spec_sha256": spec.spec_sha256,
        "corpus_generator_sha256": spec.corpus_generator_sha256,
        "event_count": spec.event_count,
        "segment_count": spec.segment_count,
        "timeframe": spec.timeframe,
        "expected_run_id_count": spec.event_count,
        "expected_run_id_set_sha256": run_id_chain,
        "expected_deterministic_run_ids": samples,
        "postgresql_version_required": 16,
        "postgresql_host_rule": "literal_loopback_only",
        "postgresql_database_rule": (
            "secure_eval_phase8b_shadow_campaign_<safe_suffix>"
        ),
        "database_connection_attempted": False,
        "socket_opened": False,
        **_facts_payload(),
    }


def _result_payload(command: str, result: ShadowCampaignResult) -> dict[str, object]:
    return {
        "operation": _OPERATION,
        "command": command,
        "status": "complete" if result.complete else "partial",
        "campaign_id": result.campaign_id,
        "campaign_spec_sha256": result.campaign_spec_sha256,
        "repository_sha": result.repository_sha,
        "total_event_count": result.total_event_count,
        "processed_event_count": result.processed_event_count,
        "committed_row_count": result.committed_event_count,
        "completed_event_count": result.completed_event_count,
        "missing_event_count": result.total_event_count - result.completed_event_count,
        "first_missing_index": result.first_missing_index,
        "accepted_decision_count": result.accepted_decision_count,
        "blocked_decision_count": result.blocked_decision_count,
        "shadow_intent_count": result.shadow_intent_count,
        "blocker_frequencies": dict(sorted(result.blocker_frequencies.items())),
        "segment_decision_counts": _segment_decision_counts_payload(
            result.segment_decision_counts
        ),
        "segment_result_hashes": {
            key: value for key, value in result.segment_result_hashes
        },
        "window_result_hashes": {
            key: value for key, value in result.window_result_hashes
        },
        "event_sequence_sha256": result.event_sequence_sha256,
        "final_decision_chain_sha256": result.final_decision_chain_sha256,
        "campaign_result_sha256": result.campaign_result_sha256,
        "persisted_count": result.persisted_count,
        "replay_count": result.replay_count,
        **_facts_payload(result.safety_facts),
    }


def _progress_payload(command: str, progress: ShadowCampaignProgress) -> dict[str, object]:
    return {
        "operation": _OPERATION,
        "command": command,
        "status": "verified" if progress.complete and command == "verify" else (
            "complete" if progress.complete else "incomplete"
        ),
        "campaign_id": progress.campaign_id,
        "campaign_spec_sha256": progress.campaign_spec_sha256,
        "repository_sha": progress.repository_sha,
        "total_event_count": progress.total_event_count,
        "completed_event_count": progress.completed_event_count,
        "missing_event_count": progress.missing_event_count,
        "valid_bundle_count": progress.valid_bundle_count,
        "invalid_bundle_count": progress.invalid_bundle_count,
        "first_missing_index": progress.first_missing_index,
        "segment_completion": {
            segment_id: progress.segment_completion[segment_id]
            for segment_id in _CANONICAL_SEGMENT_IDS
        },
        "accepted_decision_count": progress.accepted_decision_count,
        "blocked_decision_count": progress.blocked_decision_count,
        "shadow_intent_count": progress.shadow_intent_count,
        "blocker_frequencies": dict(sorted(progress.blocker_frequencies.items())),
        "segment_decision_counts": _segment_decision_counts_payload(
            progress.segment_decision_counts
        ),
        "segment_result_hashes": {
            key: value for key, value in progress.segment_result_hashes
        },
        "window_result_hashes": {
            key: value for key, value in progress.window_result_hashes
        },
        "event_sequence_sha256": progress.event_sequence_sha256,
        "final_decision_chain_sha256": progress.decision_chain_sha256,
        "campaign_result_sha256": progress.campaign_result_sha256,
        **_facts_payload(progress.safety_facts),
    }


def _persistent_main(args) -> int:
    command = str(args.command)
    connection = None
    try:
        repository_sha = _repository_sha(args.repository_sha)
        database, host, connection = _connect(args)
        repository = PostgresShadowRepository(
            connection,
            expected_database=database,
            expected_host=host,
        )
        runtime = ShadowCampaignRuntime(repository, repository_sha)
        if command == "run":
            payload = _result_payload(command, runtime.run())
        elif command == "resume":
            payload = _result_payload(command, runtime.resume())
        elif command == "inspect":
            payload = _progress_payload(command, runtime.inspect())
        else:
            payload = _progress_payload(command, runtime.verify())
        emitted = _emit(payload)
        return 0 if emitted and payload["status"] in {"complete", "verified"} else 2
    except ShadowCampaignOperationFailure as exc:
        try:
            payload = _failure_payload_from_progress(
                command,
                _copy_shadow_campaign_failure_progress(exc.progress),
                failure_stage=exc.failure_stage,
                blocker="campaign_operation_failed_closed",
            )
        except Exception:
            payload = _failure_payload(
                command,
                "campaign_operation_failed_closed",
                failure_stage="target_or_runtime",
            )
        _emit(payload)
        return 2
    except ShadowCampaignSpecConflict as exc:
        try:
            if exc.progress is None or exc.failure_stage is None:
                raise ValueError("campaign conflict has no operation progress")
            payload = _failure_payload_from_progress(
                command,
                _copy_shadow_campaign_failure_progress(exc.progress),
                failure_stage=exc.failure_stage,
                blocker="campaign_authority_conflict",
            )
        except Exception:
            payload = _failure_payload(
                command,
                "campaign_operation_failed_closed",
                failure_stage="target_or_runtime",
            )
        _emit(payload)
        return 2
    except ShadowCampaignInjectedCrash as exc:
        try:
            payload = _failure_payload_from_progress(
                command,
                _copy_shadow_campaign_failure_progress(exc.progress),
            )
        except Exception:
            payload = _failure_payload(
                command,
                "campaign_operation_failed_closed",
                failure_stage="target_or_runtime",
            )
        _emit(payload)
        return 2
    except ShadowInjectedCrash as exc:
        try:
            payload = _failure_payload_from_progress(command, exc.progress)
        except Exception:
            payload = _failure_payload(
                command,
                "campaign_operation_failed_closed",
                failure_stage="target_or_runtime",
            )
        _emit(payload)
        return 2
    except ShadowCampaignRepositoryCorruption as exc:
        _emit(
            _failure_payload(
                command,
                "campaign_operation_failed_closed",
                failure_stage="target_or_runtime",
                processed_event_count=0,
                committed_row_count=0,
                first_missing_index=exc.first_invalid_event_index,
            )
        )
        return 2
    except Exception:
        _emit(
            _failure_payload(
                command,
                "campaign_operation_failed_closed",
                failure_stage="target_or_runtime",
            )
        )
        return 2
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--help"], ["-h"]):
        return 0 if _emit(_help_payload()) else 2
    try:
        args = _parser().parse_args(arguments)
        if args.command == "plan":
            payload = _plan_payload(validate_git_commit_sha(args.repository_sha))
            return 0 if _emit(payload) else 2
        return _persistent_main(args)
    except (CampaignCliUsageError, SystemExit):
        _emit(
            _failure_payload(
                "unknown",
                "invalid_campaign_arguments",
                failure_stage="argument_validation",
            )
        )
        return 2
    except Exception:
        _emit(
            _failure_payload(
                "plan",
                "campaign_plan_failed_closed",
                failure_stage="planning",
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main"]
