"""Streaming orchestration for the deterministic historical shadow campaign.

The campaign deliberately reuses the accepted one-event shadow bundle. It does
not persist an aggregate row and it has no transport, credential, broker, submit,
cancel, account-mutation, or fill dependency.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping
from uuid import UUID

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .identity import RuntimeRepositoryIdentity, validate_git_commit_sha
from .shadow_bundle import validate_shadow_bundle_payload
from .shadow_campaign_accounts import (
    FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE,
    scenario_account_payload,
    synthetic_account_snapshot_for_event,
    synthetic_account_timeline_sha256,
)
from .shadow_campaign_corpus import (
    FULL_90D_CAMPAIGN_SPEC,
    _validate_campaign_spec_authority,
    iter_shadow_campaign_events,
)
from .shadow_campaign_models import (
    ShadowCampaignEvent,
    ShadowCampaignSpec,
    SyntheticAccountTimelineSnapshot,
    _validate_shadow_campaign_event_authority,
    _validate_synthetic_account_snapshot_authority,
)
from .shadow_models import ShadowSafetyFacts, shadow_uuid
from .shadow_repository import (
    MemoryShadowRepository,
    PostgresShadowRepository,
    ShadowCampaignPersistenceConflict,
    ShadowCampaignRepositoryCorruption,
    ShadowInjectedCrash,
    ShadowPersistenceConflict,
    ShadowPostCommitCrash,
    shadow_campaign_event_index_from_id,
    shadow_campaign_scenario_prefix,
    validate_shadow_campaign_database_name,
)
from .shadow_runtime import (
    FixtureShadowMarketSource,
    GeneratedShadowScenarioSpec,
    RUNTIME_CRASH_POINTS,
    ShadowAssuranceRuntime,
    ShadowAuthorityError,
)


SHADOW_CAMPAIGN_RUNTIME_VERSION = "phase8b-historical-shadow-campaign-runtime-v1"
SHADOW_CAMPAIGN_CHAIN_VERSION = (
    "phase8b-historical-shadow-authority-chain-v1"
)
SHADOW_CAMPAIGN_POLICY_CHAIN_VERSION = "phase8b-historical-shadow-policy-chain-v2"
CAMPAIGN_CRASH_POINTS = (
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

_EVENT_RUNTIME_KEYS = frozenset(
    {
        "provider",
        "instrument",
        "instrument_type",
        "timeframe",
        "bid",
        "ask",
        "last_price",
        "public_timestamp_utc",
        "decision_at_utc",
        "instrument_status",
        "settlement_asset",
        "tick_size",
        "lot_size",
        "minimum_quantity",
        "maximum_quantity",
        "direction",
        "quantity",
        "limit_price",
        "order_type",
        "quality_flags",
    }
)
_QUALITY_FLAGS = frozenset(
    {
        "deterministic_source_gap",
        "missing_observation",
        "out_of_order_timestamp",
        "duplicate_timestamp",
        "stale_timestamp",
        "instrument_metadata_churn",
        "tick_size_boundary",
        "lot_size_boundary",
        "instrument_status_boundary",
    }
)
_FORBIDDEN_DEPENDENCY_SYMBOLS = (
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


def _digest(value: str, name: str) -> str:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")
    return value


def _nonnegative(value: int, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _pairs(values, name: str) -> tuple[tuple[str, str], ...]:
    result = tuple(
        (str(key), _digest(value, f"{name} value")) for key, value in values
    )
    if len({key for key, _ in result}) != len(result):
        raise ValueError(f"{name} keys must be unique")
    return result


def _counts(values: Mapping[str, int]) -> Mapping[str, int]:
    result = {
        str(key): _nonnegative(value, f"count[{key}]")
        for key, value in values.items()
    }
    return MappingProxyType(dict(sorted(result.items())))


def _segment_decision_counts(
    values: Mapping[str, Mapping[str, int]],
) -> Mapping[str, Mapping[str, int]]:
    """Freeze the exact public per-segment accepted/blocked metric shape."""

    result: dict[str, Mapping[str, int]] = {}
    for segment_id, counts in values.items():
        if type(segment_id) is not str or not segment_id:
            raise ValueError("segment decision count keys must be non-empty strings")
        if not isinstance(counts, Mapping) or frozenset(counts) != {
            "accepted",
            "blocked",
        }:
            raise ValueError(
                "segment decision counts require exact accepted and blocked keys"
            )
        result[segment_id] = MappingProxyType(
            {
                "accepted": _nonnegative(counts["accepted"], "segment accepted"),
                "blocked": _nonnegative(counts["blocked"], "segment blocked"),
            }
        )
    return MappingProxyType(dict(sorted(result.items())))


def derive_shadow_campaign_run_id(
    *,
    campaign_id: str,
    event_index: int,
    event_sha256: str,
    synthetic_account_snapshot_sha256: str,
    repository_sha: str,
    campaign_spec_sha256: str,
) -> UUID:
    """Derive event authority without wall-clock, process, or machine inputs."""

    if type(repository_sha) is not str:
        raise TypeError("repository_sha must be exact text")
    if type(campaign_id) is not str or not campaign_id:
        raise ValueError("campaign_id must be non-empty")
    _nonnegative(event_index, "event_index")
    return shadow_uuid(
        "historical-campaign-event-run",
        {
            "campaign_id": campaign_id,
            "event_index": event_index,
            "event_sha256": _digest(event_sha256, "event_sha256"),
            "synthetic_account_snapshot_sha256": _digest(
                synthetic_account_snapshot_sha256,
                "synthetic_account_snapshot_sha256",
            ),
            "repository_sha": validate_git_commit_sha(repository_sha),
            "campaign_spec_sha256": _digest(
                campaign_spec_sha256, "campaign_spec_sha256"
            ),
        },
    )
_POLICY_INTENT_SEMANTIC_FIELDS = (
    "instrument",
    "side",
    "order_type",
    "quantity",
    "limit_price",
    "expected_notional",
    "risk_accepted",
    "blockers",
    "approval_result",
    "would_submit_classification",
    "shadow_only",
    "production_write_enabled",
    "submit_reachable",
    "cancel_reachable",
    "transport_called",
)


def _validated_policy_bundle(bundle: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(bundle, Mapping):
        raise TypeError("campaign policy bundle must be a mapping")
    return validate_shadow_bundle_payload(bundle)


def campaign_policy_input_sha256(
    event: ShadowCampaignEvent,
    account: SyntheticAccountTimelineSnapshot,
) -> str:
    """Hash only the exact point-in-time event and synthetic-account inputs."""

    _validate_shadow_campaign_event_authority(event)
    _validate_synthetic_account_snapshot_authority(account)
    event_payload = event.runtime_payload
    if frozenset(event_payload) != _EVENT_RUNTIME_KEYS:
        raise ValueError("campaign policy event runtime payload is not canonical")
    return sha256_payload(
        {
            "operation": "phase8b-shadow-campaign-policy-input-v1",
            "event_runtime_payload": event_payload,
            "account_runtime_payload": account.runtime_payload,
        }
    )


def _policy_decision_sha256(
    policy_input_sha256: str,
    bundle: Mapping[str, object],
) -> str:
    decision = bundle["decision"]
    intent = decision["shadow_intent"]
    semantic_intent = (
        None
        if intent is None
        else {
            field_name: (
                tuple(intent[field_name])
                if field_name == "blockers"
                else intent[field_name]
            )
            for field_name in _POLICY_INTENT_SEMANTIC_FIELDS
        }
    )
    return sha256_payload(
        {
            "operation": "phase8b-shadow-campaign-policy-decision-v1",
            "policy_input_sha256": _digest(
                policy_input_sha256, "policy_input_sha256"
            ),
            "accepted": decision["accepted"],
            "blockers": tuple(decision["blockers"]),
            "shadow_intent": semantic_intent,
        }
    )


def campaign_policy_decision_sha256(
    policy_input_sha256: str,
    bundle: Mapping[str, object],
) -> str:
    """Project a canonical bundle onto lineage-free policy decision semantics."""

    return _policy_decision_sha256(
        policy_input_sha256,
        _validated_policy_bundle(bundle),
    )


def _policy_summary_sha256(
    policy_input_sha256: str,
    policy_decision_sha256: str,
    bundle: Mapping[str, object],
) -> str:
    summary = bundle["summary"]
    return sha256_payload(
        {
            "operation": "phase8b-shadow-campaign-policy-summary-v1",
            "policy_input_sha256": _digest(
                policy_input_sha256, "policy_input_sha256"
            ),
            "policy_decision_sha256": _digest(
                policy_decision_sha256, "policy_decision_sha256"
            ),
            "accepted": summary["accepted"],
            "blockers": tuple(summary["blockers"]),
            "shadow_intent_count": summary["shadow_intent_count"],
        }
    )


def campaign_policy_summary_sha256(
    policy_input_sha256: str,
    policy_decision_sha256: str,
    bundle: Mapping[str, object],
) -> str:
    """Project a canonical bundle onto lineage-free policy summary semantics."""

    validated = _validated_policy_bundle(bundle)
    expected_decision_sha256 = _policy_decision_sha256(
        policy_input_sha256, validated
    )
    if policy_decision_sha256 != expected_decision_sha256:
        raise ValueError(
            "policy_decision_sha256 does not match the canonical policy decision"
        )
    return _policy_summary_sha256(
        policy_input_sha256,
        policy_decision_sha256,
        validated,
    )


def _campaign_policy_components(
    event: ShadowCampaignEvent,
    account: SyntheticAccountTimelineSnapshot,
    bundle: Mapping[str, object],
) -> tuple[dict[str, object], Mapping[str, object]]:
    validated = _validated_policy_bundle(bundle)
    if validated["decision"]["scenario_id"] != _scenario_id(event, account):
        raise ValueError("campaign policy bundle does not match the event context")
    input_sha256 = campaign_policy_input_sha256(event, account)
    decision_sha256 = _policy_decision_sha256(input_sha256, validated)
    summary_sha256 = _policy_summary_sha256(
        input_sha256,
        decision_sha256,
        validated,
    )
    decision = validated["decision"]
    summary = validated["summary"]
    projection = MappingProxyType(
        {
            "policy_input_sha256": input_sha256,
            "policy_decision_sha256": decision_sha256,
            "policy_summary_sha256": summary_sha256,
            "accepted": decision["accepted"],
            "blockers": tuple(decision["blockers"]),
            "shadow_intent_count": summary["shadow_intent_count"],
        }
    )
    return validated, projection


def campaign_policy_hash_projection(
    event: ShadowCampaignEvent,
    account: SyntheticAccountTimelineSnapshot,
    bundle: Mapping[str, object],
) -> Mapping[str, object]:
    """Return canonical lineage-free per-event policy hashes and outcome facts."""

    return _campaign_policy_components(event, account, bundle)[1]


def campaign_policy_chain_seed() -> str:
    """Return the lineage-free seed for a full-prefix campaign policy chain."""

    return sha256_payload({"operation": SHADOW_CAMPAIGN_POLICY_CHAIN_VERSION})


def _segment_policy_chain_seed() -> str:
    return sha256_payload(
        {"operation": "phase8b-historical-shadow-local-segment-policy-chain-v1"}
    )


def _campaign_policy_chain_step(
    *,
    prior_chain_sha256: str,
    event: ShadowCampaignEvent,
    account: SyntheticAccountTimelineSnapshot,
    bundle: Mapping[str, object],
    projection: Mapping[str, object],
) -> str:
    decision = bundle["decision"]
    return sha256_payload(
        {
            "prior_chain_sha256": _digest(
                prior_chain_sha256, "prior_chain_sha256"
            ),
            "event_sha256": event.event_sha256,
            "account_runtime_input_sha256": account.runtime_payload_sha256,
            "synthetic_account_snapshot_sha256": account.snapshot_sha256,
            "policy_input_sha256": projection["policy_input_sha256"],
            "policy_decision_sha256": projection["policy_decision_sha256"],
            "policy_summary_sha256": projection["policy_summary_sha256"],
            "blockers": projection["blockers"],
            "durable_provenance_sha256": decision["data_provenance_hash"],
            "safety_facts_sha256": decision["safety_facts_hash"],
        }
    )

def _campaign_authority_chain_seed() -> str:
    return sha256_payload({"operation": SHADOW_CAMPAIGN_CHAIN_VERSION})


def _segment_authority_chain_seed() -> str:
    return sha256_payload(
        {"operation": "phase8b-historical-shadow-local-segment-authority-chain-v1"}
    )


def _campaign_authority_chain_step(
    *,
    prior_chain_sha256: str,
    event: ShadowCampaignEvent,
    account: SyntheticAccountTimelineSnapshot,
    bundle: Mapping[str, object],
) -> str:
    """Bind the exact canonical shadow authorities required by the campaign."""

    validated = _validated_policy_bundle(bundle)
    if validated["decision"]["scenario_id"] != _scenario_id(event, account):
        raise ValueError("campaign authority bundle does not match the event context")
    decision = validated["decision"]
    summary = validated["summary"]
    return sha256_payload(
        {
            "prior_chain_sha256": _digest(
                prior_chain_sha256, "prior_chain_sha256"
            ),
            "event_sha256": event.event_sha256,
            "synthetic_account_snapshot_sha256": account.snapshot_sha256,
            "shadow_decision_sha256": decision["decision_hash"],
            "shadow_summary_sha256": summary["summary_hash"],
            "blockers": tuple(decision["blockers"]),
            "durable_provenance_sha256": decision["data_provenance_hash"],
            "safety_facts_sha256": decision["safety_facts_hash"],
        }
    )

def campaign_policy_chain_step(
    *,
    prior_chain_sha256: str,
    event: ShadowCampaignEvent,
    account: SyntheticAccountTimelineSnapshot,
    projection: Mapping[str, object],
    bundle: Mapping[str, object],
) -> str:
    """Advance one link after exact-checking a caller-supplied projection."""

    if not isinstance(projection, Mapping):
        raise TypeError("campaign policy projection must be a mapping")
    validated, expected_projection = _campaign_policy_components(
        event,
        account,
        bundle,
    )
    if dict(projection) != dict(expected_projection):
        raise ValueError("campaign policy projection is not canonical")
    return _campaign_policy_chain_step(
        prior_chain_sha256=prior_chain_sha256,
        event=event,
        account=account,
        bundle=validated,
        projection=expected_projection,
    )


def campaign_policy_chain_sha256(
    *,
    prior_chain_sha256: str,
    event: ShadowCampaignEvent,
    account: SyntheticAccountTimelineSnapshot,
    bundle: Mapping[str, object],
) -> str:
    """Advance a canonical policy chain by one validated event bundle."""

    validated, projection = _campaign_policy_components(event, account, bundle)
    return _campaign_policy_chain_step(
        prior_chain_sha256=prior_chain_sha256,
        event=event,
        account=account,
        bundle=validated,
        projection=projection,
    )


@dataclass(frozen=True, slots=True)
class ShadowCampaignProgress:
    campaign_id: str
    campaign_spec_sha256: str
    repository_sha: str
    total_event_count: int
    scanned_event_count: int
    completed_event_count: int
    completed_prefix_count: int
    missing_event_count: int
    valid_bundle_count: int
    invalid_bundle_count: int
    first_missing_index: int | None
    accepted_decision_count: int
    blocked_decision_count: int
    shadow_intent_count: int
    blocker_frequencies: Mapping[str, int]
    segment_completion: Mapping[str, int]
    segment_decision_counts: Mapping[str, Mapping[str, int]]
    segment_result_hashes: tuple[tuple[str, str], ...]
    window_result_hashes: tuple[tuple[str, str], ...]
    event_sequence_sha256: str
    decision_chain_sha256: str
    campaign_result_sha256: str | None
    safety_facts: ShadowSafetyFacts
    complete: bool
    progress_sha256: str = field(init=False)

    def __post_init__(self) -> None:
        if type(self.repository_sha) is not str:
            raise TypeError("campaign progress repository SHA must be exact text")
        validate_git_commit_sha(self.repository_sha)
        for name in (
            "total_event_count",
            "scanned_event_count",
            "completed_event_count",
            "completed_prefix_count",
            "missing_event_count",
            "valid_bundle_count",
            "invalid_bundle_count",
            "accepted_decision_count",
            "blocked_decision_count",
            "shadow_intent_count",
        ):
            _nonnegative(getattr(self, name), name)
        if self.first_missing_index is not None:
            _nonnegative(self.first_missing_index, "first_missing_index")
        object.__setattr__(
            self, "blocker_frequencies", _counts(self.blocker_frequencies)
        )
        object.__setattr__(
            self, "segment_completion", _counts(self.segment_completion)
        )
        object.__setattr__(
            self,
            "segment_decision_counts",
            _segment_decision_counts(self.segment_decision_counts),
        )
        object.__setattr__(
            self,
            "segment_result_hashes",
            _pairs(self.segment_result_hashes, "segment_result_hashes"),
        )
        object.__setattr__(
            self,
            "window_result_hashes",
            _pairs(self.window_result_hashes, "window_result_hashes"),
        )
        _digest(self.event_sequence_sha256, "event_sequence_sha256")
        _digest(self.decision_chain_sha256, "decision_chain_sha256")
        if self.campaign_result_sha256 is not None:
            _digest(self.campaign_result_sha256, "campaign_result_sha256")
        if set(self.segment_decision_counts) != set(self.segment_completion):
            raise ValueError(
                "segment decision counts must cover the segment completion map"
            )
        if sum(
            counts["accepted"] for counts in self.segment_decision_counts.values()
        ) != self.accepted_decision_count or sum(
            counts["blocked"] for counts in self.segment_decision_counts.values()
        ) != self.blocked_decision_count:
            raise ValueError("segment decision counts disagree with campaign totals")
        if (
            self.accepted_decision_count + self.blocked_decision_count
            != self.completed_event_count
        ):
            raise ValueError("campaign decision totals must cover completed events")
        if self.complete != (self.missing_event_count == 0):
            raise ValueError(
                "campaign progress completeness disagrees with missing rows"
            )
        if self.complete and self.campaign_result_sha256 is None:
            raise ValueError("complete campaign progress requires a result hash")
        core = {
            name: getattr(self, name)
            for name in self.__dataclass_fields__
            if name != "progress_sha256"
        }
        core["blocker_frequencies"] = dict(self.blocker_frequencies)
        core["segment_completion"] = dict(self.segment_completion)
        core["segment_decision_counts"] = {
            segment_id: dict(counts)
            for segment_id, counts in self.segment_decision_counts.items()
        }
        core["safety_facts"] = {
            name: getattr(self.safety_facts, name)
            for name in self.safety_facts.__dataclass_fields__
        }

        object.__setattr__(self, "progress_sha256", sha256_payload(core))

    @property
    def segment_hashes(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.segment_result_hashes))

    @property
    def window_hashes(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.window_result_hashes))


@dataclass(frozen=True, slots=True)
class ShadowCampaignResult:
    campaign_id: str
    campaign_spec_sha256: str
    repository_sha: str
    total_event_count: int
    processed_event_count: int
    committed_event_count: int
    completed_event_count: int
    first_missing_index: int | None
    accepted_decision_count: int
    blocked_decision_count: int
    shadow_intent_count: int
    blocker_frequencies: Mapping[str, int]
    segment_decision_counts: Mapping[str, Mapping[str, int]]
    persisted_count: int
    replay_count: int
    segment_result_hashes: tuple[tuple[str, str], ...]
    window_result_hashes: tuple[tuple[str, str], ...]
    event_sequence_sha256: str
    final_decision_chain_sha256: str
    campaign_result_sha256: str | None
    safety_facts: ShadowSafetyFacts
    complete: bool

    def __post_init__(self) -> None:
        if type(self.repository_sha) is not str:
            raise TypeError("campaign result repository SHA must be exact text")
        validate_git_commit_sha(self.repository_sha)
        for name in (
            "total_event_count",
            "processed_event_count",
            "committed_event_count",
            "completed_event_count",
            "accepted_decision_count",
            "blocked_decision_count",
            "shadow_intent_count",
            "persisted_count",
            "replay_count",
        ):
            _nonnegative(getattr(self, name), name)
        if self.first_missing_index is not None:
            _nonnegative(self.first_missing_index, "first_missing_index")
        object.__setattr__(
            self, "blocker_frequencies", _counts(self.blocker_frequencies)
        )
        object.__setattr__(
            self,
            "segment_decision_counts",
            _segment_decision_counts(self.segment_decision_counts),
        )
        object.__setattr__(
            self,
            "segment_result_hashes",
            _pairs(self.segment_result_hashes, "segment_result_hashes"),
        )
        object.__setattr__(
            self,
            "window_result_hashes",
            _pairs(self.window_result_hashes, "window_result_hashes"),
        )
        _digest(self.event_sequence_sha256, "event_sequence_sha256")
        _digest(self.final_decision_chain_sha256, "final_decision_chain_sha256")
        if self.campaign_result_sha256 is not None:
            _digest(self.campaign_result_sha256, "campaign_result_sha256")
        if sum(
            counts["accepted"] for counts in self.segment_decision_counts.values()
        ) != self.accepted_decision_count or sum(
            counts["blocked"] for counts in self.segment_decision_counts.values()
        ) != self.blocked_decision_count:
            raise ValueError("segment decision counts disagree with campaign totals")
        if (
            self.accepted_decision_count + self.blocked_decision_count
            != self.completed_event_count
        ):
            raise ValueError("campaign decision totals must cover completed events")
        if self.complete != (self.first_missing_index is None):
            raise ValueError(
                "campaign result completeness disagrees with first missing event"
            )
        if self.complete and self.campaign_result_sha256 is None:
            raise ValueError("complete campaign result requires a final hash")

    @property
    def segment_hashes(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.segment_result_hashes))

    @property
    def window_hashes(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.window_result_hashes))


ShadowCampaignRunResult = ShadowCampaignResult


_FAILURE_STAGES = (
    "repository_validation",
    "event_execution",
    "final_repository_validation",
)


class _FrozenFailureProgress(Mapping[str, object]):
    """Immutable exact-dict carrier with callback-free provenance checks."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, object]) -> None:
        if type(values) is not dict:
            raise TypeError("campaign failure progress must be an exact mapping")
        if any(type(key) is not str for key in values):
            raise TypeError("campaign failure progress keys must be exact text")
        object.__setattr__(self, "_values", dict(values))

    def __getitem__(self, key: str) -> object:
        return object.__getattribute__(self, "_values")[key]

    def __iter__(self):
        return iter(object.__getattribute__(self, "_values"))

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "_values"))


def _freeze_failure_progress(progress: Mapping[str, object]) -> Mapping[str, object]:
    return _FrozenFailureProgress(progress)


def _copy_shadow_campaign_failure_progress(
    progress: Mapping[str, object],
) -> dict[str, object]:
    """Copy only the module's exact, untampered immutable progress carrier."""

    if type(progress) is not _FrozenFailureProgress:
        raise TypeError("campaign failure progress carrier is not canonical")
    values = object.__getattribute__(progress, "_values")
    if type(values) is not dict:
        raise TypeError("campaign failure progress carrier was mutated")
    if any(type(key) is not str for key in values):
        raise TypeError("campaign failure progress keys must be exact text")
    return dict(values)


class ShadowCampaignSpecConflict(ValueError):
    """A campaign ID is already bound to a different persisted specification."""

    def __init__(
        self,
        message: str,
        *,
        progress: Mapping[str, object] | None = None,
        failure_stage: str | None = None,
    ) -> None:
        if type(message) is not str:
            raise TypeError("campaign conflict message must be exact text")
        if (progress is None) != (failure_stage is None):
            raise ValueError("campaign conflict progress and stage must be paired")
        if failure_stage is not None and (
            type(failure_stage) is not str or failure_stage not in _FAILURE_STAGES
        ):
            raise ValueError("campaign conflict failure stage is not reviewed")
        self.progress = (
            None if progress is None else _freeze_failure_progress(progress)
        )
        self.failure_stage = failure_stage
        super().__init__(message)


class ShadowCampaignInjectedCrash(RuntimeError):
    """Public-safe injected failure with truthful operation progress."""

    def __init__(self, crash_point: str, progress: Mapping[str, object]) -> None:
        if type(crash_point) is not str:
            raise TypeError("campaign crash point must be exact text")
        self.crash_point = crash_point
        self.progress = _freeze_failure_progress(progress)
        super().__init__(
            f"injected historical shadow campaign crash at {crash_point}"
        )


class ShadowCampaignOperationFailure(RuntimeError):
    """Public-safe campaign failure carrying repository-derived progress."""

    def __init__(
        self,
        progress: Mapping[str, object],
        *,
        failure_stage: str,
    ) -> None:
        if type(failure_stage) is not str or failure_stage not in _FAILURE_STAGES:
            raise ValueError("campaign operation failure stage is not reviewed")
        self.progress = _freeze_failure_progress(progress)
        self.failure_stage = failure_stage
        super().__init__("historical shadow campaign operation failed closed")


@dataclass(frozen=True, slots=True)
class _EventContext:
    event: ShadowCampaignEvent
    account: SyntheticAccountTimelineSnapshot
    shadow_run_id: UUID
    scenario_id: str


@dataclass(slots=True)
class _Accumulator:
    spec: ShadowCampaignSpec
    repository_sha: str
    event_sequence_sha256: str
    decision_chain_sha256: str
    event_count: int = 0
    accepted_count: int = 0
    blocked_count: int = 0
    intent_count: int = 0
    blocker_frequencies: dict[str, int] = field(default_factory=dict)
    segment_decision_counts: dict[str, dict[str, int]] = field(
        default_factory=dict
    )
    segment_result_hashes: list[tuple[str, str]] = field(default_factory=list)
    window_result_hashes: list[tuple[str, str]] = field(default_factory=list)
    current_segment_id: str | None = None
    current_segment_first_policy_chain_sha256: str | None = None
    current_segment_policy_chain_sha256: str | None = None
    current_segment_event_count: int = 0

    @classmethod
    def create(
        cls, spec: ShadowCampaignSpec, repository_sha: str
    ) -> "_Accumulator":
        return cls(
            spec=spec,
            repository_sha=repository_sha,
            event_sequence_sha256=sha256_payload(
                {
                    "operation": "phase8b-shadow-campaign-data-event-sequence-v2",
                }
            ),
            decision_chain_sha256=_campaign_authority_chain_seed(),
            segment_decision_counts={
                segment.segment_id: {"accepted": 0, "blocked": 0}
                for segment in spec.segments
            },
        )

    def record_bundle(
        self,
        context: _EventContext,
        bundle: Mapping[str, object],
    ) -> None:
        event = context.event
        if event.event_index != self.event_count:
            raise ValueError("campaign decision chain is not a contiguous prefix")
        validated_bundle, projection = _campaign_policy_components(
            event,
            context.account,
            bundle,
        )
        next_event_sequence_sha256 = sha256_payload(
            {
                "prior_sha256": self.event_sequence_sha256,
                "event_sha256": event.event_sha256,
            }
        )
        if self.current_segment_id is None:
            if event.segment_event_index != 0:
                raise ValueError("campaign segment does not begin at its first event")
            segment_chain_prior = _segment_authority_chain_seed()
        elif self.current_segment_id != event.segment_id:
            raise ValueError("prior campaign segment was not finalized")
        elif self.current_segment_policy_chain_sha256 is None:
            raise ValueError("campaign segment policy chain is unavailable")
        else:
            segment_chain_prior = self.current_segment_policy_chain_sha256

        next_decision_chain_sha256 = _campaign_authority_chain_step(
            prior_chain_sha256=self.decision_chain_sha256,
            event=event,
            account=context.account,
            bundle=validated_bundle,
        )
        next_segment_chain_sha256 = _campaign_authority_chain_step(
            prior_chain_sha256=segment_chain_prior,
            event=event,
            account=context.account,
            bundle=validated_bundle,
        )

        self.event_sequence_sha256 = next_event_sequence_sha256
        self.decision_chain_sha256 = next_decision_chain_sha256
        if self.current_segment_id is None:
            self.current_segment_id = event.segment_id
            self.current_segment_event_count = 0
            self.current_segment_first_policy_chain_sha256 = next_segment_chain_sha256
        self.current_segment_policy_chain_sha256 = next_segment_chain_sha256
        self.current_segment_event_count += 1
        self.event_count += 1

        blockers = tuple(projection["blockers"])
        accepted = bool(projection["accepted"])
        self.accepted_count += int(accepted)
        self.blocked_count += int(not accepted)
        decision_kind = "accepted" if accepted else "blocked"
        self.segment_decision_counts[event.segment_id][decision_kind] += 1
        self.intent_count += int(projection["shadow_intent_count"])
        for blocker in blockers:
            self.blocker_frequencies[blocker] = (
                self.blocker_frequencies.get(blocker, 0) + 1
            )
        windows = dict(self.spec.windows)
        for label, count in windows.items():
            if self.event_count == count:
                self.window_result_hashes.append(
                    (
                        label,
                        sha256_payload(
                            {
                                "window_label": label,
                                "event_count": count,
                                "final_decision_chain_sha256": self.decision_chain_sha256,
                            }
                        ),
                    )
                )

    def complete_segment(self, event: ShadowCampaignEvent) -> None:
        segment = self.spec.segments[event.segment_index]
        if (
            event.event_index + 1 != segment.end_event_index_exclusive
            or self.current_segment_id != segment.segment_id
            or self.current_segment_first_policy_chain_sha256 is None
            or self.current_segment_policy_chain_sha256 is None
            or self.current_segment_event_count != segment.event_count
        ):
            raise ValueError("campaign segment completion is not canonical")
        self.segment_result_hashes.append(
            (
                segment.segment_id,
                sha256_payload(
                    {
                        "operation": (
                            "phase8b-historical-shadow-segment-authority-result-v1"
                        ),
                        "segment_sha256": segment.segment_sha256,
                        "event_count": self.current_segment_event_count,
                        "first_segment_chain_sha256": (
                            self.current_segment_first_policy_chain_sha256
                        ),
                        "final_segment_chain_sha256": (
                            self.current_segment_policy_chain_sha256
                        ),
                    }
                ),
            )
        )
        self.current_segment_id = None
        self.current_segment_first_policy_chain_sha256 = None
        self.current_segment_policy_chain_sha256 = None
        self.current_segment_event_count = 0

    def campaign_result_sha256(self) -> str:
        if self.event_count != self.spec.event_count:
            raise ValueError("incomplete campaign has no final result hash")
        if len(self.segment_result_hashes) != self.spec.segment_count:
            raise ValueError("campaign segment hashes are incomplete")
        if len(self.window_result_hashes) != len(self.spec.window_labels):
            raise ValueError("campaign window hashes are incomplete")
        if sum(
            counts["accepted"] for counts in self.segment_decision_counts.values()
        ) != self.accepted_count or sum(
            counts["blocked"] for counts in self.segment_decision_counts.values()
        ) != self.blocked_count:
            raise ValueError("segment decision counts disagree with campaign totals")
        if self.accepted_count + self.blocked_count != self.event_count:
            raise ValueError(
                "campaign decision counts must cover the complete event sequence"
            )
        return sha256_payload(
            {
                "operation": "phase8b-historical-shadow-campaign-result-v1",
                "campaign_id": self.spec.campaign_id,
                "campaign_spec_sha256": self.spec.spec_sha256,
                "repository_sha": self.repository_sha,
                "event_count": self.event_count,
                "event_sequence_sha256": self.event_sequence_sha256,
                "accepted_decision_count": self.accepted_count,
                "blocked_decision_count": self.blocked_count,
                "shadow_intent_count": self.intent_count,
                "segment_decision_counts": {
                    segment_id: dict(counts)
                    for segment_id, counts in sorted(self.segment_decision_counts.items())
                },
                "blocker_frequencies": dict(sorted(self.blocker_frequencies.items())),
                "segment_result_hashes": tuple(self.segment_result_hashes),
                "window_result_hashes": tuple(self.window_result_hashes),
                "final_decision_chain_sha256": self.decision_chain_sha256,
                "safety_facts_sha256": ShadowSafetyFacts(0).record_hash,
            }
        )


def _scenario_id(
    event: ShadowCampaignEvent, account: SyntheticAccountTimelineSnapshot
) -> str:
    return (
        f"{shadow_campaign_scenario_prefix(event.campaign_id)}"
        f"{event.campaign_spec_sha256}:event:"
        f"{event.event_id}:{event.event_sha256}:account:{account.snapshot_sha256}"
    )


def campaign_scenario_for_event(
    event: ShadowCampaignEvent,
    account: SyntheticAccountTimelineSnapshot,
) -> GeneratedShadowScenarioSpec:
    """Adapt exact generated contracts to the accepted fixture runtime contract."""

    _validate_shadow_campaign_event_authority(event)
    _validate_synthetic_account_snapshot_authority(account)
    payload = dict(event.runtime_payload)
    if frozenset(payload) != _EVENT_RUNTIME_KEYS:
        raise ValueError("campaign event runtime payload fields are not canonical")
    flags = tuple(payload.pop("quality_flags"))
    if any(type(value) is not str for value in flags) or not set(flags) <= _QUALITY_FLAGS:
        raise ValueError("campaign event has unsupported quality flags")
    unavailable = bool(
        {"deterministic_source_gap", "missing_observation"}.intersection(flags)
    )
    duplicate = "duplicate_timestamp" in flags
    market_payload = {
        "provider": payload["provider"],
        "instrument": payload["instrument"],
        "instrument_type": payload["instrument_type"],
        "bid": payload["bid"],
        "ask": payload["ask"],
        "last_price": payload["last_price"],
        "public_timestamp_utc": payload["public_timestamp_utc"],
        "instrument_status": payload["instrument_status"],
        "settlement_asset": payload["settlement_asset"],
        "tick_size": payload["tick_size"],
        "lot_size": payload["lot_size"],
        "minimum_quantity": payload["minimum_quantity"],
        "maximum_quantity": payload["maximum_quantity"],
        "source_identity": "phase8b-historical-shadow-corpus-fixture-v1",
        "classification": "fixture",
        "network_read_count": 0,
        "response_rows": 2 if duplicate else 1,
        "metadata_present": True,
        "response_complete": not unavailable,
        "provider_code": "0",
        "replayed": False,
        "cached": False,
        "conflicting_sources": False,
        "fixture_declared_operational": False,
        "operational_declared_fixture": False,
        "failure_kind": "partial_page" if unavailable else None,
    }
    request_payload = {
        "direction": payload["direction"],
        "quantity": payload["quantity"],
        "limit_price": payload["limit_price"],
        "order_type": payload["order_type"],
        "instrument": payload["instrument"],
        "decision_at_utc": payload["decision_at_utc"],
        "timeframe": payload["timeframe"],
        "campaign_event_hash": event.event_sha256,
    }
    return GeneratedShadowScenarioSpec(
        _scenario_id(event, account),
        "market",
        scenario_account_payload(account),
        market_payload,
        request_payload,
    )


class ShadowCampaignRuntime:
    """Execute, inspect, replay, and resume canonical per-event shadow bundles."""

    def __init__(
        self,
        repository: MemoryShadowRepository | PostgresShadowRepository,
        repository_sha: str,
        *,
        spec: ShadowCampaignSpec = FULL_90D_CAMPAIGN_SPEC,
        account_timeline: tuple[SyntheticAccountTimelineSnapshot, ...] = (
            FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
        ),
    ) -> None:
        if type(repository_sha) is not str:
            raise TypeError("campaign repository SHA must be exact text")
        if type(repository) not in (MemoryShadowRepository, PostgresShadowRepository):
            raise ShadowAuthorityError("unsupported shadow campaign repository")
        if callable(repository):
            raise ShadowAuthorityError("shadow campaign repository cannot be callable")
        for name in _FORBIDDEN_DEPENDENCY_SYMBOLS:
            if hasattr(repository, name):
                raise ShadowAuthorityError(
                    "shadow campaign repository exposes forbidden authority"
                )
        if type(repository) is PostgresShadowRepository:
            validate_shadow_campaign_database_name(repository.expected_database)
        try:
            _validate_campaign_spec_authority(spec)
        except (TypeError, ValueError, PermissionError) as exc:
            raise ShadowAuthorityError(
                "campaign spec exposes non-canonical authority"
            ) from exc
        if type(account_timeline) is not tuple or not account_timeline or any(
            type(item) is not SyntheticAccountTimelineSnapshot
            for item in account_timeline
        ):
            raise TypeError(
                "campaign timeline must be an exact tuple of synthetic snapshots"
            )
        expected_start = 0
        for snapshot in account_timeline:
            _validate_synthetic_account_snapshot_authority(snapshot)
            if snapshot.effective_start_event_index != expected_start:
                raise ValueError("campaign account timeline has a gap or overlap")
            expected_start = snapshot.effective_end_event_index
        if expected_start < spec.event_count:
            raise ValueError("campaign account timeline does not cover the specification")
        self.repository = repository
        self.repository_sha = validate_git_commit_sha(repository_sha)
        self.spec = spec
        self.account_timeline = account_timeline
        self.account_timeline_sha256 = synthetic_account_timeline_sha256(
            account_timeline
        )
        if self.spec.campaign_id == FULL_90D_CAMPAIGN_SPEC.campaign_id:
            canonical_timeline_sha256 = synthetic_account_timeline_sha256(
                FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
            )
            if (
                self.account_timeline != FULL_90D_SYNTHETIC_ACCOUNT_TIMELINE
                or self.account_timeline_sha256 != canonical_timeline_sha256
            ):
                raise ValueError(
                    "canonical full campaign ID requires the canonical "
                    "synthetic account timeline"
                )
        self._identity = RuntimeRepositoryIdentity(
            self.repository_sha, "git_checkout"
        )
        self._runtime = ShadowAssuranceRuntime(
            repository=repository,
            market_source=FixtureShadowMarketSource(),
            identity_resolver=lambda: self._identity,
        )

    def _validate_spec(self) -> None:
        if (
            type(self.spec) is not ShadowCampaignSpec
            or self.spec.timeframe != "5m"
            or self.spec.network_access_allowed
            or self.spec.credential_access_allowed
            or self.spec.user_file_access_allowed
            or not self.spec.repository_owned
        ):
            raise PermissionError("historical shadow campaign spec is not safe")
        if self.spec.campaign_id == FULL_90D_CAMPAIGN_SPEC.campaign_id and (
            self.spec != FULL_90D_CAMPAIGN_SPEC
            or self.spec.spec_sha256 != FULL_90D_CAMPAIGN_SPEC.spec_sha256
        ):
            raise ValueError(
                "canonical full campaign ID conflicts with a different specification"
            )
        observed_spec_hashes = self.repository.observed_campaign_spec_hashes(
            self.spec.campaign_id
        )
        if observed_spec_hashes - {self.spec.spec_sha256}:
            # Persist also enforces this binding atomically, closing simultaneous
            # first-start races without adding an aggregate campaign row.
            raise ShadowCampaignSpecConflict(
                "campaign ID is already bound to a different persisted specification"
            )
        observed_count = 0
        maximum_observed_index = -1
        for event_id, _, _ in (
            self.repository.iter_campaign_event_authorities(
                self.spec.campaign_id, self.spec.spec_sha256
            )
        ):
            event_index = shadow_campaign_event_index_from_id(event_id)
            observed_count += 1
            maximum_observed_index = max(maximum_observed_index, event_index)
            if event_index >= self.spec.event_count:
                raise ShadowCampaignSpecConflict(
                    "campaign contains an event outside the specification"
                )
        matched_count = 0
        for context in self._contexts(0, maximum_observed_index + 1):
            authority = self.repository.campaign_event_authority(
                self.spec.campaign_id,
                self.spec.spec_sha256,
                context.event.event_id,
            )
            if authority is None:
                continue
            matched_count += 1
            run_id, scenario_id = authority
            if (
                str(context.shadow_run_id) != run_id
                or context.scenario_id != scenario_id
            ):
                raise ShadowCampaignSpecConflict(
                    "campaign logical event has a different persisted authority"
                )
        if matched_count != observed_count:
            raise ShadowCampaignSpecConflict(
                "campaign logical-event authority set is not canonical"
            )

    def _validate_stop(self, stop_index: int | None) -> int:
        if stop_index is None:
            return self.spec.event_count
        if (
            type(stop_index) is not int
            or not 0 <= stop_index <= self.spec.event_count
        ):
            raise ValueError("campaign stop_index is outside the specification")
        return stop_index

    def _contexts(self, start_index: int, stop_index: int):
        for expected_index, event in enumerate(
            iter_shadow_campaign_events(
                self.spec, start_index=start_index, stop_index=stop_index
            ),
            start=start_index,
        ):
            if type(event) is not ShadowCampaignEvent:
                raise TypeError("campaign generator yielded an unsupported event type")
            if (
                event.event_index != expected_index
                or event.campaign_id != self.spec.campaign_id
                or event.campaign_spec_sha256 != self.spec.spec_sha256
                or event.timeframe != self.spec.timeframe
            ):
                raise ValueError("campaign generator event identity mismatch")
            account = synthetic_account_snapshot_for_event(
                event.event_index, self.account_timeline
            )
            if type(account) is not SyntheticAccountTimelineSnapshot:
                raise TypeError("campaign timeline returned an unsupported snapshot")
            run_id = derive_shadow_campaign_run_id(
                campaign_id=self.spec.campaign_id,
                event_index=event.event_index,
                event_sha256=event.event_sha256,
                synthetic_account_snapshot_sha256=account.snapshot_sha256,
                repository_sha=self.repository_sha,
                campaign_spec_sha256=self.spec.spec_sha256,
            )
            yield _EventContext(
                event, account, run_id, _scenario_id(event, account)
            )

    def _loaded_contexts(self):
        batch: list[_EventContext] = []

        def load(values: tuple[_EventContext, ...]):
            run_ids = tuple(value.shadow_run_id for value in values)
            loader = getattr(self.repository, "iter_expected_bundles", None)
            if loader is None:
                bundles = tuple(
                    self.repository.load_bundle(run_id) for run_id in run_ids
                )
            else:
                bundles = tuple(loader(run_ids, batch_size=len(run_ids)))
            if len(bundles) != len(values):
                raise ValueError("campaign repository returned a truncated read batch")
            return zip(values, bundles)

        for context in self._contexts(0, self.spec.event_count):
            batch.append(context)
            if len(batch) == 256:
                yield from load(tuple(batch))
                batch.clear()
        if batch:
            yield from load(tuple(batch))

    def _validate_bundle(
        self, context: _EventContext, payload: object
    ) -> dict[str, object]:
        bundle = validate_shadow_bundle_payload(payload)
        decision = bundle["decision"]
        provenance = decision["data_provenance"]
        if (
            decision["shadow_run_id"] != str(context.shadow_run_id)
            or decision["scenario_id"] != context.scenario_id
            or decision["repository_commit_sha"] != self.repository_sha
            or provenance["classification"] != "fixture"
            or provenance["network_read_count"] != 0
        ):
            raise ValueError("canonical shadow bundle has wrong campaign authority")
        return bundle

    @staticmethod
    def _is_segment_end(spec: ShadowCampaignSpec, event: ShadowCampaignEvent) -> bool:
        return (
            event.event_index + 1
            == spec.segments[event.segment_index].end_event_index_exclusive
        )

    def _campaign_failure_progress(
        self,
        *,
        processed_count: int,
        committed_count: int,
        replay_count: int,
        first_missing_index: int | None,
        campaign_result_sha256: str | None = None,
    ) -> dict[str, object]:
        facts = ShadowSafetyFacts(0)
        return {
            "campaign_id": self.spec.campaign_id,
            "campaign_spec_sha256": self.spec.spec_sha256,
            "processed_event_count": processed_count,
            "committed_row_count": committed_count,
            "replay_count": replay_count,
            "first_missing_index": first_missing_index,
            "campaign_result_sha256": campaign_result_sha256,
            "network_read_count": facts.network_read_count,
            "network_write_count": facts.network_write_count,
            "production_transport_call_count": (
                facts.production_transport_call_count
            ),
            "authenticated_endpoint_call_count": (
                facts.authenticated_endpoint_call_count
            ),
            "credential_read_count": facts.credential_read_count,
            "production_write_count": facts.production_write_count,
            "production_submit_reachable": False,
            "production_cancel_reachable": False,
            "real_account_data_used": facts.real_account_data_used,
            "operator_database_accessed": facts.operator_database_accessed,
            "complete": False,
        }

    def _truthful_failure_progress(
        self,
        *,
        processed_count: int,
        committed_count: int,
        replay_count: int,
        fallback_first_missing_index: int | None,
        campaign_result_sha256: str | None = None,
    ) -> dict[str, object]:
        first_missing_index = fallback_first_missing_index
        try:
            progress, _ = self._scan_expected()
        except ShadowCampaignRepositoryCorruption as exc:
            if exc.first_invalid_event_index is not None:
                first_missing_index = exc.first_invalid_event_index
        except Exception:
            pass
        else:
            first_missing_index = progress.first_missing_index
            if campaign_result_sha256 is not None:
                campaign_result_sha256 = progress.campaign_result_sha256
        return self._campaign_failure_progress(
            processed_count=processed_count,
            committed_count=committed_count,
            replay_count=replay_count,
            first_missing_index=first_missing_index,
            campaign_result_sha256=campaign_result_sha256,
        )

    def _raise_campaign_crash(
        self,
        crash_point: str,
        *,
        processed_count: int,
        committed_count: int,
        replay_count: int,
        first_missing_index: int | None,
        campaign_result_sha256: str | None = None,
    ) -> None:
        if crash_point in {
            "before_corpus_initialization",
            "after_campaign_spec_validation",
            "before_first_event",
        }:
            progress = self._campaign_failure_progress(
                processed_count=processed_count,
                committed_count=committed_count,
                replay_count=replay_count,
                first_missing_index=first_missing_index,
                campaign_result_sha256=campaign_result_sha256,
            )
        else:
            progress = self._truthful_failure_progress(
                processed_count=processed_count,
                committed_count=committed_count,
                replay_count=replay_count,
                fallback_first_missing_index=first_missing_index,
                campaign_result_sha256=campaign_result_sha256,
            )
        raise ShadowCampaignInjectedCrash(crash_point, progress)

    def _repository_corruption_failure(
        self, exc: ShadowCampaignRepositoryCorruption
    ) -> ShadowCampaignOperationFailure:
        return ShadowCampaignOperationFailure(
            self._campaign_failure_progress(
                processed_count=0,
                committed_count=0,
                replay_count=0,
                first_missing_index=exc.first_invalid_event_index,
            ),
            failure_stage="repository_validation",
        )

    def _result(
        self,
        accumulator: _Accumulator,
        *,
        processed_count: int,
        committed_count: int,
        replay_count: int,
    ) -> ShadowCampaignResult:
        complete = accumulator.event_count == self.spec.event_count
        campaign_hash = (
            accumulator.campaign_result_sha256() if complete else None
        )
        return ShadowCampaignResult(
            campaign_id=self.spec.campaign_id,
            campaign_spec_sha256=self.spec.spec_sha256,
            repository_sha=self.repository_sha,
            total_event_count=self.spec.event_count,
            processed_event_count=processed_count,
            committed_event_count=committed_count,
            completed_event_count=accumulator.event_count,
            first_missing_index=None if complete else accumulator.event_count,
            accepted_decision_count=accumulator.accepted_count,
            blocked_decision_count=accumulator.blocked_count,
            shadow_intent_count=accumulator.intent_count,
            blocker_frequencies=accumulator.blocker_frequencies,
            segment_decision_counts=accumulator.segment_decision_counts,
            persisted_count=committed_count,
            replay_count=replay_count,
            segment_result_hashes=tuple(accumulator.segment_result_hashes),
            window_result_hashes=tuple(accumulator.window_result_hashes),
            event_sequence_sha256=accumulator.event_sequence_sha256,
            final_decision_chain_sha256=accumulator.decision_chain_sha256,
            campaign_result_sha256=campaign_hash,
            safety_facts=ShadowSafetyFacts(0),
            complete=complete,
        )

    def _execute(
        self,
        accumulator: _Accumulator,
        *,
        start_index: int,
        stop_index: int,
        crash_at: str | None,
        crash_event_index: int | None,
    ) -> ShadowCampaignResult:
        if crash_at is not None and type(crash_at) is not str:
            raise ValueError("campaign crash point must be exact text")
        if crash_at is not None and crash_at not in (
            *CAMPAIGN_CRASH_POINTS, *RUNTIME_CRASH_POINTS
        ):
            raise ValueError("unknown historical shadow campaign crash point")
        if crash_event_index is not None:
            if (
                type(crash_event_index) is not int
                or not start_index <= crash_event_index < stop_index
            ):
                raise ValueError("campaign crash_event_index is outside this operation")
        campaign_crash = crash_at if crash_at in CAMPAIGN_CRASH_POINTS else None
        runtime_crash = crash_at if crash_at in RUNTIME_CRASH_POINTS else None
        processed_count = 0
        committed_count = 0
        replay_count = 0
        if campaign_crash == "before_corpus_initialization":
            self._raise_campaign_crash(
                campaign_crash,
                processed_count=0,
                committed_count=0,
                replay_count=0,
                first_missing_index=start_index,
            )
        self._validate_spec()
        if campaign_crash == "after_campaign_spec_validation":
            self._raise_campaign_crash(
                campaign_crash,
                processed_count=0,
                committed_count=0,
                replay_count=0,
                first_missing_index=start_index,
            )
        if campaign_crash == "before_first_event" and start_index < stop_index:
            self._raise_campaign_crash(
                campaign_crash,
                processed_count=0,
                committed_count=0,
                replay_count=0,
                first_missing_index=start_index,
            )
        for context in self._contexts(start_index, stop_index):
            event = context.event
            target_event = (
                crash_event_index is None
                or crash_event_index == event.event_index
            )
            try:
                scenario = campaign_scenario_for_event(event, context.account)
                summary = self._runtime.run_generated_fixture_event(
                    scenario,
                    campaign_event_hash=event.event_sha256,
                    timeframe=event.timeframe,
                    shadow_run_id=context.shadow_run_id,
                    crash_at=runtime_crash if target_event else None,
                )
                if summary.replayed:
                    replay_count += 1
                else:
                    committed_count += 1
                bundle = self.repository.load_bundle(context.shadow_run_id)
                if bundle is None:
                    raise ValueError(
                        "campaign event committed no canonical shadow bundle"
                    )
                bundle = self._validate_bundle(context, bundle)
            except ShadowCampaignPersistenceConflict as exc:
                progress = self._truthful_failure_progress(
                    processed_count=processed_count,
                    committed_count=committed_count,
                    replay_count=replay_count,
                    fallback_first_missing_index=event.event_index,
                )
                raise ShadowCampaignSpecConflict(
                    "campaign ID or logical event already has a different "
                    "authoritative bundle",
                    progress=progress,
                    failure_stage="event_execution",
                ) from exc
            except ShadowInjectedCrash as exc:
                post_commit = isinstance(exc, ShadowPostCommitCrash)
                if post_commit:
                    committed_count += 1
                fallback_missing = event.event_index
                if post_commit:
                    fallback_missing = (
                        None
                        if event.event_index + 1 == self.spec.event_count
                        else event.event_index + 1
                    )
                exc.progress = self._truthful_failure_progress(
                    processed_count=processed_count,
                    committed_count=committed_count,
                    replay_count=replay_count,
                    fallback_first_missing_index=fallback_missing,
                )
                raise
            except Exception as exc:
                progress = self._truthful_failure_progress(
                    processed_count=processed_count,
                    committed_count=committed_count,
                    replay_count=replay_count,
                    fallback_first_missing_index=event.event_index,
                )
                raise ShadowCampaignOperationFailure(
                    progress, failure_stage="event_execution"
                ) from exc
            next_event_index = event.event_index + 1
            next_missing = (
                None if next_event_index == self.spec.event_count else next_event_index
            )
            if campaign_crash == "after_event_bundle_commit" and target_event:
                self._raise_campaign_crash(
                    campaign_crash,
                    processed_count=processed_count,
                    committed_count=committed_count,
                    replay_count=replay_count,
                    first_missing_index=next_missing,
                )
            if campaign_crash == "before_checkpoint_calculation" and target_event:
                self._raise_campaign_crash(
                    campaign_crash,
                    processed_count=processed_count,
                    committed_count=committed_count,
                    replay_count=replay_count,
                    first_missing_index=next_missing,
                )
            accumulator.record_bundle(context, bundle)
            processed_count += 1
            if campaign_crash == "after_checkpoint_calculation" and target_event:
                self._raise_campaign_crash(
                    campaign_crash,
                    processed_count=processed_count,
                    committed_count=committed_count,
                    replay_count=replay_count,
                    first_missing_index=next_missing,
                )
            if self._is_segment_end(self.spec, event):
                segment_target = crash_event_index is None or target_event
                if campaign_crash == "before_segment_completion" and segment_target:
                    self._raise_campaign_crash(
                        campaign_crash,
                        processed_count=processed_count,
                        committed_count=committed_count,
                        replay_count=replay_count,
                        first_missing_index=next_missing,
                    )
                accumulator.complete_segment(event)
                if campaign_crash == "after_segment_completion" and segment_target:
                    self._raise_campaign_crash(
                        campaign_crash,
                        processed_count=processed_count,
                        committed_count=committed_count,
                        replay_count=replay_count,
                        first_missing_index=next_missing,
                    )
        complete = accumulator.event_count == self.spec.event_count
        if complete and campaign_crash == "before_final_campaign_hash":
            self._raise_campaign_crash(
                campaign_crash,
                processed_count=processed_count,
                committed_count=committed_count,
                replay_count=replay_count,
                first_missing_index=None,
            )
        final_hash: str | None = None
        if complete:
            inflight_hash = accumulator.campaign_result_sha256()
            try:
                final_progress, validated_accumulator = self._scan_expected()
            except ShadowCampaignRepositoryCorruption as exc:
                raise ShadowCampaignOperationFailure(
                    self._campaign_failure_progress(
                        processed_count=processed_count,
                        committed_count=committed_count,
                        replay_count=replay_count,
                        first_missing_index=exc.first_invalid_event_index,
                    ),
                    failure_stage="final_repository_validation",
                ) from exc
            except ShadowCampaignPersistenceConflict as exc:
                progress = self._truthful_failure_progress(
                    processed_count=processed_count,
                    committed_count=committed_count,
                    replay_count=replay_count,
                    fallback_first_missing_index=None,
                )
                raise ShadowCampaignSpecConflict(
                    "campaign logical-event authority changed during execution",
                    progress=progress,
                    failure_stage="final_repository_validation",
                ) from exc
            except Exception as exc:
                raise ShadowCampaignOperationFailure(
                    self._campaign_failure_progress(
                        processed_count=processed_count,
                        committed_count=committed_count,
                        replay_count=replay_count,
                        first_missing_index=None,
                    ),
                    failure_stage="final_repository_validation",
                ) from exc
            if not final_progress.complete:
                raise ShadowCampaignOperationFailure(
                    self._campaign_failure_progress(
                        processed_count=processed_count,
                        committed_count=committed_count,
                        replay_count=replay_count,
                        first_missing_index=final_progress.first_missing_index,
                    ),
                    failure_stage="final_repository_validation",
                )
            if final_progress.campaign_result_sha256 != inflight_hash:
                raise ShadowCampaignOperationFailure(
                    self._campaign_failure_progress(
                        processed_count=processed_count,
                        committed_count=committed_count,
                        replay_count=replay_count,
                        first_missing_index=None,
                    ),
                    failure_stage="final_repository_validation",
                )
            accumulator = validated_accumulator
            final_hash = final_progress.campaign_result_sha256
        if complete and campaign_crash == "after_final_hash_before_cli_response":
            self._raise_campaign_crash(
                campaign_crash,
                processed_count=processed_count,
                committed_count=committed_count,
                replay_count=replay_count,
                first_missing_index=None,
                campaign_result_sha256=final_hash,
            )
        return self._result(
            accumulator,
            processed_count=processed_count,
            committed_count=committed_count,
            replay_count=replay_count,
        )

    def _reexecute_bundle(
        self, context: _EventContext
    ) -> dict[str, object]:
        """Recompute one bundle in an isolated O(1)-memory authority."""

        repository = MemoryShadowRepository()
        runtime = ShadowAssuranceRuntime(
            repository=repository,
            market_source=FixtureShadowMarketSource(),
            identity_resolver=lambda: self._identity,
        )
        with repository.campaign_authority(self.spec.campaign_id):
            scenario = campaign_scenario_for_event(
                context.event, context.account
            )
            runtime.run_generated_fixture_event(
                scenario,
                campaign_event_hash=context.event.event_sha256,
                timeframe=context.event.timeframe,
                shadow_run_id=context.shadow_run_id,
            )
            bundle = repository.load_bundle(context.shadow_run_id)
        if bundle is None:
            raise ShadowPersistenceConflict(
                "independent campaign reexecution produced no bundle"
            )
        return self._validate_bundle(context, bundle)

    def _scan_expected(
        self, *, reexecute: bool = False
    ) -> tuple[ShadowCampaignProgress, _Accumulator]:
        self.repository.refresh_campaign_authority(
            self.spec.campaign_id
        )
        self._validate_spec()
        accumulator = _Accumulator.create(self.spec, self.repository_sha)
        scanned = 0
        valid = 0
        missing = 0
        first_missing: int | None = None
        prefix_open = True
        accepted = 0
        blocked = 0
        intents = 0
        blockers: dict[str, int] = {}
        segment_decision_counts = {
            segment.segment_id: {"accepted": 0, "blocked": 0}
            for segment in self.spec.segments
        }
        segment_completion = {
            segment.segment_id: 0 for segment in self.spec.segments
        }
        for context, bundle in self._loaded_contexts():
            scanned += 1
            if bundle is None:
                missing += 1
                if first_missing is None:
                    first_missing = context.event.event_index
                prefix_open = False
                continue
            bundle = self._validate_bundle(context, bundle)
            if reexecute:
                reexecuted = self._reexecute_bundle(context)
                if bundle != reexecuted:
                    raise ShadowPersistenceConflict(
                        "persisted bundle differs from independent reexecution"
                    )
            valid += 1
            segment_completion[context.event.segment_id] += 1
            decision = bundle["decision"]
            summary = bundle["summary"]
            is_accepted = bool(decision["accepted"])
            accepted += int(is_accepted)
            blocked += int(not is_accepted)
            decision_kind = "accepted" if is_accepted else "blocked"
            segment_decision_counts[context.event.segment_id][
                decision_kind
            ] += 1
            intents += int(summary["shadow_intent_count"])
            for blocker in decision["blockers"]:
                blockers[blocker] = blockers.get(blocker, 0) + 1
            if prefix_open:
                accumulator.record_bundle(context, bundle)
                if self._is_segment_end(self.spec, context.event):
                    accumulator.complete_segment(context.event)
        complete = missing == 0
        campaign_hash = (
            accumulator.campaign_result_sha256() if complete else None
        )
        progress = ShadowCampaignProgress(
            campaign_id=self.spec.campaign_id,
            campaign_spec_sha256=self.spec.spec_sha256,
            repository_sha=self.repository_sha,
            total_event_count=self.spec.event_count,
            scanned_event_count=scanned,
            completed_event_count=valid,
            completed_prefix_count=accumulator.event_count,
            missing_event_count=missing,
            valid_bundle_count=valid,
            invalid_bundle_count=0,
            first_missing_index=first_missing,
            accepted_decision_count=accepted,
            blocked_decision_count=blocked,
            shadow_intent_count=intents,
            blocker_frequencies=blockers,
            segment_completion=segment_completion,
            segment_decision_counts=segment_decision_counts,
            segment_result_hashes=tuple(accumulator.segment_result_hashes),
            window_result_hashes=tuple(accumulator.window_result_hashes),
            event_sequence_sha256=accumulator.event_sequence_sha256,
            decision_chain_sha256=accumulator.decision_chain_sha256,
            campaign_result_sha256=campaign_hash,
            safety_facts=ShadowSafetyFacts(0),
            complete=complete,
        )
        return progress, accumulator

    def run(
        self,
        *,
        stop_index: int | None = None,
        crash_at: str | None = None,
        crash_event_index: int | None = None,
    ) -> ShadowCampaignResult:
        stop = self._validate_stop(stop_index)
        try:
            with self.repository.campaign_authority(self.spec.campaign_id):
                return self._execute(
                    _Accumulator.create(self.spec, self.repository_sha),
                    start_index=0,
                    stop_index=stop,
                    crash_at=crash_at,
                    crash_event_index=crash_event_index,
                )
        except ShadowCampaignRepositoryCorruption as exc:
            raise self._repository_corruption_failure(exc) from exc
        except ShadowCampaignPersistenceConflict as exc:
            raise ShadowCampaignSpecConflict(
                "campaign has a conflicting persisted authority"
            ) from exc

    def replay(
        self,
        *,
        stop_index: int | None = None,
        crash_at: str | None = None,
        crash_event_index: int | None = None,
    ) -> ShadowCampaignResult:
        return self.run(
            stop_index=stop_index,
            crash_at=crash_at,
            crash_event_index=crash_event_index,
        )

    def inspect(self) -> ShadowCampaignProgress:
        try:
            with self.repository.campaign_authority(self.spec.campaign_id):
                return self._scan_expected()[0]
        except ShadowCampaignRepositoryCorruption as exc:
            raise self._repository_corruption_failure(exc) from exc
        except ShadowCampaignPersistenceConflict as exc:
            raise ShadowCampaignSpecConflict(
                "campaign has a conflicting persisted authority"
            ) from exc

    def verify(self) -> ShadowCampaignProgress:
        """Reexecute every present event and compare its canonical bundle."""

        try:
            with self.repository.campaign_authority(self.spec.campaign_id):
                return self._scan_expected(reexecute=True)[0]
        except ShadowCampaignRepositoryCorruption as exc:
            raise self._repository_corruption_failure(exc) from exc
        except ShadowCampaignPersistenceConflict as exc:
            raise ShadowCampaignSpecConflict(
                "campaign has a conflicting persisted authority"
            ) from exc

    def resume(
        self,
        *,
        stop_index: int | None = None,
        crash_at: str | None = None,
        crash_event_index: int | None = None,
    ) -> ShadowCampaignResult:
        stop = self._validate_stop(stop_index)
        try:
            with self.repository.campaign_authority(self.spec.campaign_id):
                progress, accumulator = self._scan_expected()
                if progress.complete:
                    return self._result(
                        accumulator,
                        processed_count=0,
                        committed_count=0,
                        replay_count=0,
                    )
                start = progress.first_missing_index
                if start is None:
                    raise AssertionError(
                        "incomplete campaign lacks a first missing event"
                    )
                if stop < start:
                    raise ValueError(
                        "resume stop_index precedes the first missing event"
                    )
                return self._execute(
                    accumulator,
                    start_index=start,
                    stop_index=stop,
                    crash_at=crash_at,
                    crash_event_index=crash_event_index,
                )
        except ShadowCampaignRepositoryCorruption as exc:
            raise self._repository_corruption_failure(exc) from exc
        except ShadowCampaignPersistenceConflict as exc:
            raise ShadowCampaignSpecConflict(
                "campaign has a conflicting persisted authority"
            ) from exc


__all__ = [
    "CAMPAIGN_CRASH_POINTS",
    "SHADOW_CAMPAIGN_CHAIN_VERSION",
    "SHADOW_CAMPAIGN_POLICY_CHAIN_VERSION",
    "SHADOW_CAMPAIGN_RUNTIME_VERSION",
    "ShadowCampaignInjectedCrash",
    "ShadowCampaignOperationFailure",
    "ShadowCampaignProgress",
    "ShadowCampaignResult",
    "ShadowCampaignRunResult",
    "ShadowCampaignSpecConflict",
    "ShadowCampaignRuntime",
    "campaign_policy_chain_seed",
    "campaign_policy_chain_sha256",
    "campaign_policy_chain_step",
    "campaign_policy_decision_sha256",
    "campaign_policy_hash_projection",
    "campaign_policy_input_sha256",
    "campaign_policy_summary_sha256",
    "campaign_scenario_for_event",
    "derive_shadow_campaign_run_id",
]
