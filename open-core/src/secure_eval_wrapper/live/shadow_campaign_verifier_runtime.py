"""Actual shared-runtime observations used by the campaign verifier.

This module deliberately contains no expected outcomes.  It executes exact generated
5-minute inputs through :class:`ShadowAssuranceRuntime`, reloads each canonical bundle
from the repository, and derives an ordered chain from persisted runtime facts.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from itertools import zip_longest
from types import MappingProxyType
from typing import Iterable, Mapping, Sequence

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .identity import RuntimeRepositoryIdentity, validate_git_commit_sha
from .shadow_campaign_models import (
    ShadowCampaignEvent,
    SyntheticAccountTimelineSnapshot,
)
from .shadow_campaign_runtime import (
    campaign_policy_chain_seed,
    campaign_policy_chain_sha256,
    campaign_policy_hash_projection,
    campaign_scenario_for_event,
    derive_shadow_campaign_run_id,
)
from .shadow_repository import MemoryShadowRepository, ShadowPersistenceConflict
from .shadow_runtime import FixtureShadowMarketSource, ShadowAssuranceRuntime

def _exact_repository_sha(value: str) -> str:
    if type(value) is not str:
        raise TypeError("verifier runtime repository SHA must be exact text")
    return validate_git_commit_sha(value)


@dataclass(frozen=True, slots=True)
class ActualRuntimeSequence:
    """Canonical facts observed from one ordered shared-runtime traversal."""

    event_sha256s: tuple[str, ...]
    account_sha256s: tuple[str, ...]
    input_sha256s: tuple[str, ...]
    decision_sha256s: tuple[str, ...]
    summary_sha256s: tuple[str, ...]
    bundle_sha256s: tuple[str, ...]
    chain_sha256s: tuple[str, ...]
    accepted: tuple[bool, ...]
    blockers: tuple[tuple[str, ...], ...]
    row_count: int
    zero_authority_facts: Mapping[str, object]

    def __post_init__(self) -> None:
        lengths = {
            len(self.event_sha256s),
            len(self.account_sha256s),
            len(self.input_sha256s),
            len(self.decision_sha256s),
            len(self.summary_sha256s),
            len(self.bundle_sha256s),
            len(self.chain_sha256s),
            len(self.accepted),
            len(self.blockers),
        }
        if lengths != {self.row_count}:
            raise ValueError("actual runtime sequence fields have inconsistent lengths")
        object.__setattr__(
            self,
            "zero_authority_facts",
            MappingProxyType(dict(self.zero_authority_facts)),
        )

    @property
    def final_chain_sha256(self) -> str:
        if not self.chain_sha256s:
            raise ValueError("empty runtime sequence has no final chain")
        return self.chain_sha256s[-1]

    @property
    def policy_input_sha256s(self) -> tuple[str, ...]:
        return self.input_sha256s

    @property
    def policy_decision_sha256s(self) -> tuple[str, ...]:
        return self.decision_sha256s

    @property
    def policy_summary_sha256s(self) -> tuple[str, ...]:
        return self.summary_sha256s

    @property
    def policy_chain_sha256s(self) -> tuple[str, ...]:
        return self.chain_sha256s

    @property
    def final_policy_chain_sha256(self) -> str:
        return self.final_chain_sha256


def execute_actual_runtime_sequence(
    events: Sequence[ShadowCampaignEvent],
    accounts: Sequence[SyntheticAccountTimelineSnapshot],
    *,
    repository_sha: str,
) -> ActualRuntimeSequence:
    """Execute ordered generated inputs and observe canonical persisted decisions."""

    repository_sha = _exact_repository_sha(repository_sha)
    if isinstance(events, (str, bytes, bytearray)) or not isinstance(events, Sequence):
        raise TypeError("actual runtime events must be a sequence")
    if isinstance(accounts, (str, bytes, bytearray)) or not isinstance(
        accounts, Sequence
    ):
        raise TypeError("actual runtime accounts must be a sequence")
    if not events or len(events) != len(accounts):
        raise ValueError("actual runtime events/accounts must be non-empty and aligned")
    if any(type(event) is not ShadowCampaignEvent for event in events):
        raise TypeError("actual runtime sequence contains an unsupported event")
    if any(
        type(account) is not SyntheticAccountTimelineSnapshot for account in accounts
    ):
        raise TypeError("actual runtime sequence contains an unsupported account")
    if any(event.timeframe != "5m" for event in events):
        raise ValueError("actual runtime verifier requires exact 5m events")
    if any(
        later.event_index <= earlier.event_index
        for earlier, later in zip(events, events[1:])
    ):
        raise ValueError("actual runtime verifier events must be strictly ordered")
    campaign_ids = {event.campaign_id for event in events}
    campaign_spec_hashes = {event.campaign_spec_sha256 for event in events}
    if len(campaign_ids) != 1 or len(campaign_spec_hashes) != 1:
        raise ValueError(
            "actual runtime verifier sequence must use one campaign authority"
        )

    repository = MemoryShadowRepository()
    identity = RuntimeRepositoryIdentity(repository_sha, "git_checkout")
    runtime = ShadowAssuranceRuntime(
        repository=repository,
        market_source=FixtureShadowMarketSource(),
        identity_resolver=lambda: identity,
    )
    event_hashes: list[str] = []
    account_hashes: list[str] = []
    input_hashes: list[str] = []
    decision_hashes: list[str] = []
    summary_hashes: list[str] = []
    bundle_hashes: list[str] = []
    chain_hashes: list[str] = []
    accepted: list[bool] = []
    blockers: list[tuple[str, ...]] = []
    chain = campaign_policy_chain_seed()
    campaign_id = next(iter(campaign_ids))
    with repository.campaign_authority(campaign_id):
        for event, account in zip(events, accounts):
            scenario = campaign_scenario_for_event(event, account)
            run_id = derive_shadow_campaign_run_id(
                campaign_id=event.campaign_id,
                event_index=event.event_index,
                event_sha256=event.event_sha256,
                synthetic_account_snapshot_sha256=account.snapshot_sha256,
                repository_sha=repository_sha,
                campaign_spec_sha256=event.campaign_spec_sha256,
            )
            observed = runtime.run_generated_fixture_event(
                scenario,
                campaign_event_hash=event.event_sha256,
                timeframe=event.timeframe,
                shadow_run_id=run_id,
            )
            bundle = repository.load_bundle(run_id)
            if bundle is None:
                raise AssertionError(
                    "actual runtime verifier observed no persisted bundle"
                )
            decision = bundle["decision"]
            summary = bundle["summary"]
            if (
                observed.input_hash != decision["input_hash"]
                or observed.decision_hash != decision["decision_hash"]
                or observed.accepted != decision["accepted"]
                or tuple(observed.blockers) != tuple(decision["blockers"])
                or observed.shadow_intent_count
                != summary["shadow_intent_count"]
            ):
                raise AssertionError(
                    "runtime response differs from its canonical bundle"
                )
            projection = campaign_policy_hash_projection(event, account, bundle)
            event_hashes.append(event.event_sha256)
            account_hashes.append(account.snapshot_sha256)
            input_hashes.append(str(projection["policy_input_sha256"]))
            decision_hashes.append(str(projection["policy_decision_sha256"]))
            summary_hashes.append(str(projection["policy_summary_sha256"]))
            bundle_hashes.append(str(bundle["bundle_hash"]))
            accepted.append(projection["accepted"] is True)
            event_blockers = tuple(str(value) for value in projection["blockers"])
            blockers.append(event_blockers)
            chain = campaign_policy_chain_sha256(
                prior_chain_sha256=chain,
                event=event,
                account=account,
                bundle=bundle,
            )
            chain_hashes.append(chain)

    row_count = repository.row_counts()["audit.run_manifests"]
    facts = {
        "network_read_count": 0,
        "network_write_count": 0,
        "production_transport_call_count": 0,
        "authenticated_endpoint_call_count": 0,
        "credential_read_count": 0,
        "production_write_count": 0,
        "production_submit_reachable": False,
        "production_cancel_reachable": False,
    }
    for run_id in tuple(repository.store.bundles):
        bundle = repository.load_bundle(run_id)
        if bundle is None:
            raise AssertionError("actual runtime bundle disappeared during verification")
        summary = bundle["summary"]
        for key in facts:
            observed_value = summary[key]
            if observed_value not in (0, False):
                raise PermissionError(
                    "actual runtime verifier observed forbidden authority"
                )
    return ActualRuntimeSequence(
        event_sha256s=tuple(event_hashes),
        account_sha256s=tuple(account_hashes),
        input_sha256s=tuple(input_hashes),
        decision_sha256s=tuple(decision_hashes),
        summary_sha256s=tuple(summary_hashes),
        bundle_sha256s=tuple(bundle_hashes),
        chain_sha256s=tuple(chain_hashes),
        accepted=tuple(accepted),
        blockers=tuple(blockers),
        row_count=row_count,
        zero_authority_facts=facts,
    )


def compare_actual_runtime_streams(
    left_inputs: Iterable[
        tuple[ShadowCampaignEvent, SyntheticAccountTimelineSnapshot]
    ],
    right_inputs: Iterable[
        tuple[ShadowCampaignEvent, SyntheticAccountTimelineSnapshot]
    ],
    *,
    repository_sha: str,
) -> Mapping[str, object]:
    """Compare two real shared-runtime streams without retaining input objects."""

    repository_sha = _exact_repository_sha(repository_sha)
    if isinstance(left_inputs, (str, bytes, bytearray)) or isinstance(
        right_inputs, (str, bytes, bytearray)
    ):
        raise TypeError("runtime comparison inputs must be event/account iterables")
    left_iterator = iter(left_inputs)
    right_iterator = iter(right_inputs)
    try:
        first_left = next(left_iterator)
        first_right = next(right_iterator)
    except StopIteration as exc:
        raise ValueError("runtime comparison streams must both be non-empty") from exc

    def validate_pair(value: object):
        if (
            not isinstance(value, tuple)
            or len(value) != 2
            or type(value[0]) is not ShadowCampaignEvent
            or type(value[1]) is not SyntheticAccountTimelineSnapshot
        ):
            raise TypeError("runtime comparison item has the wrong exact types")
        event, account = value
        if event.timeframe != "5m":
            raise ValueError("runtime comparison requires exact 5m events")
        return event, account

    first_left_event, _ = validate_pair(first_left)
    first_right_event, _ = validate_pair(first_right)
    left_campaign = first_left_event.campaign_id
    right_campaign = first_right_event.campaign_id
    left_spec = first_left_event.campaign_spec_sha256
    right_spec = first_right_event.campaign_spec_sha256
    left_repository = MemoryShadowRepository()
    right_repository = MemoryShadowRepository()
    identity = RuntimeRepositoryIdentity(repository_sha, "git_checkout")
    left_runtime = ShadowAssuranceRuntime(
        repository=left_repository,
        market_source=FixtureShadowMarketSource(),
        identity_resolver=lambda: identity,
    )
    right_runtime = ShadowAssuranceRuntime(
        repository=right_repository,
        market_source=FixtureShadowMarketSource(),
        identity_resolver=lambda: identity,
    )
    chain_seed = campaign_policy_chain_seed()
    left_chain = chain_seed
    right_chain = chain_seed
    observed_blockers = ({}, {})
    counts = [0, 0]
    shared_count = 0
    divergence = {
        "event": None,
        "account": None,
        "input": None,
        "decision": None,
        "chain": None,
    }
    sentinel = object()

    def execute_one(repository, runtime, item, campaign_id, spec_hash, chain):
        event, account = validate_pair(item)
        if (
            event.campaign_id != campaign_id
            or event.campaign_spec_sha256 != spec_hash
        ):
            raise ValueError("runtime comparison stream changed campaign authority")
        run_id = derive_shadow_campaign_run_id(
            campaign_id=event.campaign_id,
            event_index=event.event_index,
            event_sha256=event.event_sha256,
            synthetic_account_snapshot_sha256=account.snapshot_sha256,
            repository_sha=repository_sha,
            campaign_spec_sha256=event.campaign_spec_sha256,
        )
        observed = runtime.run_generated_fixture_event(
            campaign_scenario_for_event(event, account),
            campaign_event_hash=event.event_sha256,
            timeframe=event.timeframe,
            shadow_run_id=run_id,
        )
        bundle = repository.load_bundle(run_id)
        if bundle is None:
            raise AssertionError("runtime comparison produced no canonical row")
        decision = bundle["decision"]
        summary = bundle["summary"]
        if (
            observed.input_hash != decision["input_hash"]
            or observed.decision_hash != decision["decision_hash"]
            or observed.accepted != decision["accepted"]
            or tuple(observed.blockers) != tuple(decision["blockers"])
        ):
            raise AssertionError("runtime comparison response differs from its row")
        for key in (
            "network_read_count", "network_write_count",
            "production_transport_call_count", "authenticated_endpoint_call_count",
            "credential_read_count", "production_write_count",
            "production_submit_reachable", "production_cancel_reachable",
        ):
            if summary[key] not in (0, False):
                raise PermissionError("runtime comparison observed forbidden authority")
        projection = campaign_policy_hash_projection(event, account, bundle)
        next_chain = campaign_policy_chain_sha256(
            prior_chain_sha256=chain,
            event=event,
            account=account,
            bundle=bundle,
        )
        return event, account, projection, next_chain

    with ExitStack() as stack:
        stack.enter_context(left_repository.campaign_authority(left_campaign))
        stack.enter_context(right_repository.campaign_authority(right_campaign))
        # Chain the already-peeked items without materializing either suffix.
        def restored(first, remainder):
            yield first
            yield from remainder
        stream = zip_longest(
            restored(first_left, left_iterator),
            restored(first_right, right_iterator),
            fillvalue=sentinel,
        )
        for ordinal, (left_item, right_item) in enumerate(stream):
            left_observed = right_observed = None
            if left_item is not sentinel:
                left_observed = execute_one(
                    left_repository, left_runtime, left_item,
                    left_campaign, left_spec, left_chain,
                )
                left_chain = left_observed[3]
                counts[0] += 1
                left_account = left_observed[1]
                observed_blockers[0].setdefault(
                    left_account.runtime_payload_sha256, set()
                ).update(left_observed[2]["blockers"])
            if right_item is not sentinel:
                right_observed = execute_one(
                    right_repository, right_runtime, right_item,
                    right_campaign, right_spec, right_chain,
                )
                right_chain = right_observed[3]
                counts[1] += 1
                right_account = right_observed[1]
                observed_blockers[1].setdefault(
                    right_account.runtime_payload_sha256, set()
                ).update(right_observed[2]["blockers"])
            if left_observed is None or right_observed is None:
                continue
            shared_count += 1
            left_event, left_account, left_projection, left_observed_chain = left_observed
            right_event, right_account, right_projection, right_observed_chain = right_observed
            comparisons = {
                "event": left_event.event_sha256 == right_event.event_sha256,
                "account": left_account.runtime_payload_sha256 == right_account.runtime_payload_sha256,
                "input": left_projection["policy_input_sha256"] == right_projection["policy_input_sha256"],
                "decision": left_projection["policy_decision_sha256"] == right_projection["policy_decision_sha256"],
                "chain": left_observed_chain == right_observed_chain,
            }
            for name, equal in comparisons.items():
                if not equal and divergence[name] is None:
                    divergence[name] = ordinal
    if left_repository.row_counts()["audit.run_manifests"] != counts[0]:
        raise AssertionError("left comparison authority count differs from stream")
    if right_repository.row_counts()["audit.run_manifests"] != counts[1]:
        raise AssertionError("right comparison authority count differs from stream")
    return MappingProxyType({
        "left_event_count": counts[0],
        "right_event_count": counts[1],
        "shared_event_count": shared_count,
        "first_event_divergence_index": divergence["event"],
        "first_account_divergence_index": divergence["account"],
        "first_input_divergence_index": divergence["input"],
        "first_decision_divergence_index": divergence["decision"],
        "first_chain_divergence_index": divergence["chain"],
        "left_final_chain_sha256": left_chain,
        "right_final_chain_sha256": right_chain,
        "zero_authority": True,
        "left_observed_blockers_by_account_runtime_sha256": MappingProxyType({
            key: tuple(sorted(value))
            for key, value in sorted(observed_blockers[0].items())
        }),
        "right_observed_blockers_by_account_runtime_sha256": MappingProxyType({
            key: tuple(sorted(value))
            for key, value in sorted(observed_blockers[1].items())
        }),
    })


def persist_actual_runtime_partition(
    repository: MemoryShadowRepository,
    events: Sequence[ShadowCampaignEvent],
    accounts: Sequence[SyntheticAccountTimelineSnapshot],
    *,
    repository_sha: str,
) -> Mapping[str, object]:
    """Persist one real, possibly non-contiguous campaign event partition."""

    repository_sha = _exact_repository_sha(repository_sha)
    if type(repository) is not MemoryShadowRepository:
        raise TypeError("partition verifier requires the exact memory repository")
    if isinstance(events, (str, bytes, bytearray)) or not isinstance(events, Sequence):
        raise TypeError("partition events must be a sequence")
    if isinstance(accounts, (str, bytes, bytearray)) or not isinstance(
        accounts, Sequence
    ):
        raise TypeError("partition accounts must be a sequence")
    if not events or len(events) != len(accounts):
        raise ValueError("partition events/accounts must be non-empty and aligned")
    if any(type(event) is not ShadowCampaignEvent for event in events):
        raise TypeError("partition contains an unsupported event")
    if any(
        type(account) is not SyntheticAccountTimelineSnapshot
        for account in accounts
    ):
        raise TypeError("partition contains an unsupported account")
    if any(event.timeframe != "5m" for event in events):
        raise ValueError("partition verifier requires exact 5m events")
    if any(
        later.event_index <= earlier.event_index
        for earlier, later in zip(events, events[1:])
    ):
        raise ValueError("partition events must be strictly ordered")
    campaign_ids = {event.campaign_id for event in events}
    campaign_spec_hashes = {event.campaign_spec_sha256 for event in events}
    if len(campaign_ids) != 1 or len(campaign_spec_hashes) != 1:
        raise ValueError("partition must use one campaign authority")

    identity = RuntimeRepositoryIdentity(repository_sha, "git_checkout")
    runtime = ShadowAssuranceRuntime(
        repository=repository,
        market_source=FixtureShadowMarketSource(),
        identity_resolver=lambda: identity,
    )
    committed = 0
    replayed = 0
    campaign_id = next(iter(campaign_ids))
    with repository.campaign_authority(campaign_id):
        for event, account in zip(events, accounts):
            run_id = derive_shadow_campaign_run_id(
                campaign_id=event.campaign_id,
                event_index=event.event_index,
                event_sha256=event.event_sha256,
                synthetic_account_snapshot_sha256=account.snapshot_sha256,
                repository_sha=repository_sha,
                campaign_spec_sha256=event.campaign_spec_sha256,
            )
            observed = runtime.run_generated_fixture_event(
                campaign_scenario_for_event(event, account),
                campaign_event_hash=event.event_sha256,
                timeframe=event.timeframe,
                shadow_run_id=run_id,
            )
            bundle = repository.load_bundle(run_id)
            if bundle is None:
                raise AssertionError("partition event produced no canonical bundle")
            decision = bundle["decision"]
            summary = bundle["summary"]
            if (
                observed.input_hash != decision["input_hash"]
                or observed.decision_hash != decision["decision_hash"]
                or observed.accepted != decision["accepted"]
                or tuple(observed.blockers) != tuple(decision["blockers"])
                or observed.shadow_intent_count != summary["shadow_intent_count"]
            ):
                raise AssertionError("partition response differs from canonical row")
            replayed += int(observed.replayed)
            committed += int(not observed.replayed)
            for key in (
                "network_read_count", "network_write_count",
                "production_transport_call_count", "authenticated_endpoint_call_count",
                "credential_read_count", "production_write_count",
                "production_submit_reachable", "production_cancel_reachable",
            ):
                if summary[key] not in (0, False):
                    raise PermissionError("partition observed forbidden authority")
    return MappingProxyType({
        "event_indices": tuple(event.event_index for event in events),
        "event_count": len(events),
        "committed_count": committed,
        "replay_count": replayed,
        "campaign_spec_sha256": next(iter(campaign_spec_hashes)),
        "zero_authority": True,
    })


def execute_actual_same_run_id_conflict(
    base_event: ShadowCampaignEvent,
    base_account: SyntheticAccountTimelineSnapshot,
    mutated_event: ShadowCampaignEvent,
    mutated_account: SyntheticAccountTimelineSnapshot,
    *,
    repository_sha: str,
) -> Mapping[str, object]:
    """Prove that a forced logical-run collision cannot overwrite authority."""

    repository_sha = _exact_repository_sha(repository_sha)
    for event in (base_event, mutated_event):
        if type(event) is not ShadowCampaignEvent:
            raise TypeError("same-run conflict event must use the exact campaign type")
    for account in (base_account, mutated_account):
        if type(account) is not SyntheticAccountTimelineSnapshot:
            raise TypeError("same-run conflict account must use the exact timeline type")
    if (
        base_event.campaign_id != mutated_event.campaign_id
        or base_event.campaign_spec_sha256
        != mutated_event.campaign_spec_sha256
        or base_event.event_index != mutated_event.event_index
    ):
        raise ValueError("same-run conflict inputs must describe one logical event")
    if (
        base_event.event_sha256 == mutated_event.event_sha256
        and base_account.snapshot_sha256 == mutated_account.snapshot_sha256
    ):
        raise ValueError("same-run conflict requires a changed runtime input")

    repository = MemoryShadowRepository()
    identity = RuntimeRepositoryIdentity(repository_sha, "git_checkout")
    runtime = ShadowAssuranceRuntime(
        repository=repository,
        market_source=FixtureShadowMarketSource(),
        identity_resolver=lambda: identity,
    )
    base_run_id = derive_shadow_campaign_run_id(
        campaign_id=base_event.campaign_id,
        event_index=base_event.event_index,
        event_sha256=base_event.event_sha256,
        synthetic_account_snapshot_sha256=base_account.snapshot_sha256,
        repository_sha=repository_sha,
        campaign_spec_sha256=base_event.campaign_spec_sha256,
    )
    with repository.campaign_authority(base_event.campaign_id):
        runtime.run_generated_fixture_event(
            campaign_scenario_for_event(base_event, base_account),
            campaign_event_hash=base_event.event_sha256,
            timeframe=base_event.timeframe,
            shadow_run_id=base_run_id,
        )
        original = repository.load_bundle(base_run_id)
        if original is None:
            raise AssertionError("same-run conflict baseline did not persist")
        conflict = False
        try:
            runtime.run_generated_fixture_event(
                campaign_scenario_for_event(mutated_event, mutated_account),
                campaign_event_hash=mutated_event.event_sha256,
                timeframe=mutated_event.timeframe,
                shadow_run_id=base_run_id,
            )
        except ShadowPersistenceConflict:
            conflict = True
        after = repository.load_bundle(base_run_id)
    if (
        not conflict
        or after is None
        or repository.row_counts()["audit.run_manifests"] != 1
        or after["bundle_hash"] != original["bundle_hash"]
    ):
        raise AssertionError("same-run mutation did not fail atomically")
    return MappingProxyType(
        {
            "explicit_conflict": True,
            "single_authoritative_row": True,
            "original_bundle_preserved": True,
            "original_bundle_sha256": original["bundle_hash"],
        }
    )


__all__ = [
    "ActualRuntimeSequence",
    "compare_actual_runtime_streams",
    "execute_actual_runtime_sequence",
    "execute_actual_same_run_id_conflict",
    "persist_actual_runtime_partition",
]
