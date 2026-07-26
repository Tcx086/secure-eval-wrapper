"""PostgreSQL-authoritative persistence for isolated Phase 8B shadow runs."""
from __future__ import annotations

import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from threading import RLock, local
from typing import Mapping
from uuid import UUID

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .migration_catalog import (
    MIGRATION_0026_SHA256,
    validate_migration_catalog_rows,
)
from .shadow_bundle import (
    ShadowBundleValidationError,
    decode_and_validate_shadow_bundle,
    validate_shadow_bundle_payload,
    validate_shadow_manifest_row,
)
from .shadow_campaign_models import campaign_event_id
from .shadow_models import SHADOW_RUNTIME_VERSION, ShadowDecisionRecord


SHADOW_DATABASE_PREFIX = "secure_eval_phase8b_shadow_"
SHADOW_CAMPAIGN_DATABASE_PREFIX = "secure_eval_phase8b_shadow_campaign_"
SHADOW_CAMPAIGN_SCENARIO_PREFIX = "phase8b-shadow-campaign:"
LOCAL_SHADOW_POSTGRES_HOSTS = frozenset({"127.0.0.1", "::1"})
PERSISTENCE_CRASH_POINTS = frozenset({
    "after_decision_persist_before_summary",
    "before_transaction_commit",
    "after_transaction_commit_before_response",
})


class ShadowPersistenceConflict(RuntimeError):
    pass


class ShadowCampaignPersistenceConflict(ShadowPersistenceConflict):
    """One campaign ID cannot acquire two specification authorities."""


class ShadowCampaignRepositoryCorruption(ShadowCampaignPersistenceConflict):
    """A committed row failed canonical validation at a public-safe index."""

    def __init__(self, first_invalid_event_index: int | None) -> None:
        self.first_invalid_event_index = first_invalid_event_index
        super().__init__("campaign repository contains an invalid committed row")


class ShadowInjectedCrash(RuntimeError):
    def __init__(self, crash_point: str) -> None:
        self.crash_point = crash_point
        super().__init__(f"injected Phase 8B shadow crash at {crash_point}")


class ShadowPostCommitCrash(ShadowInjectedCrash):
    """The caller lost the response, but PostgreSQL committed a complete bundle."""


def validate_shadow_database_name(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(
        r"secure_eval_phase8b_shadow_[a-z0-9][a-z0-9_]{0,29}", value
    ) is None:
        raise PermissionError(
            "shadow persistence requires an explicit disposable "
            "secure_eval_phase8b_shadow_<suffix> database"
        )
    return value


def validate_shadow_campaign_database_name(value: str) -> str:
    if type(value) is not str or re.fullmatch(
        r"secure_eval_phase8b_shadow_campaign_[a-z0-9][a-z0-9_]{0,20}",
        value,
    ) is None:
        raise PermissionError(
            "historical shadow campaign persistence requires an explicit disposable "
            "secure_eval_phase8b_shadow_campaign_<suffix> database"
        )
    validate_shadow_database_name(value)
    return value


def validate_shadow_campaign_id(value: str) -> str:
    if type(value) is not str or re.fullmatch(
        r"[a-z0-9][a-z0-9_-]{0,95}", value
    ) is None:
        raise ValueError("shadow campaign ID must use safe lowercase text")
    return value


def shadow_campaign_scenario_prefix(campaign_id: str) -> str:
    return (
        f"{SHADOW_CAMPAIGN_SCENARIO_PREFIX}"
        f"{validate_shadow_campaign_id(campaign_id)}:spec:"
    )


def shadow_campaign_spec_from_scenario_id(
    scenario_id: object, campaign_id: str
) -> str | None:
    identity = shadow_campaign_event_identity_from_scenario_id(scenario_id)
    if identity is None or identity[0] != validate_shadow_campaign_id(campaign_id):
        return None
    return identity[1]


def shadow_campaign_event_index_from_id(event_id: object) -> int:
    """Validate and decode one canonical lineage-independent event ID."""

    if type(event_id) is not str:
        raise ShadowBundleValidationError("campaign event ID must be text")
    match = re.fullmatch(
        r"shadow-campaign-event-([0-9]+)-([0-9a-f]{16})", event_id
    )
    if match is None:
        raise ShadowBundleValidationError("campaign event ID is malformed")
    event_index = int(match.group(1))
    if event_id != campaign_event_id(event_index=event_index):
        raise ShadowBundleValidationError(
            "campaign event ID disagrees with its deterministic index authority"
        )
    return event_index


def shadow_campaign_identity_from_scenario_id(
    scenario_id: object,
) -> tuple[str, str] | None:
    """Return an exact campaign/spec identity for campaign-owned scenarios."""

    if type(scenario_id) is not str or not scenario_id.startswith(
        SHADOW_CAMPAIGN_SCENARIO_PREFIX
    ):
        return None
    campaign_id, separator, remainder = scenario_id[
        len(SHADOW_CAMPAIGN_SCENARIO_PREFIX) :
    ].partition(":spec:")
    if separator != ":spec:":
        raise ShadowBundleValidationError("campaign scenario ID is malformed")
    validate_shadow_campaign_id(campaign_id)
    spec_sha256, event_separator, event_suffix = remainder.partition(":event:")
    if (
        event_separator != ":event:"
        or not event_suffix
        or len(spec_sha256) != 64
        or any(character not in "0123456789abcdef" for character in spec_sha256)
    ):
        raise ShadowBundleValidationError(
            "campaign scenario ID has malformed specification authority"
        )
    parts = event_suffix.split(":")
    if (
        len(parts) != 4
        or re.fullmatch(
            r"shadow-campaign-event-[0-9]+-[0-9a-f]{16}", parts[0]
        )
        is None
        or len(parts[1]) != 64
        or any(character not in "0123456789abcdef" for character in parts[1])
        or parts[2] != "account"
        or len(parts[3]) != 64
        or any(character not in "0123456789abcdef" for character in parts[3])
    ):
        raise ShadowBundleValidationError(
            "campaign scenario ID has malformed logical-event authority"
        )
    shadow_campaign_event_index_from_id(parts[0])
    return campaign_id, spec_sha256



def shadow_campaign_event_identity_from_scenario_id(
    scenario_id: object,
) -> tuple[str, str, str] | None:
    """Return the incremental campaign/spec/logical-event authority."""

    identity = shadow_campaign_identity_from_scenario_id(scenario_id)
    if identity is None:
        return None
    event_id = str(scenario_id).split(":event:", 1)[1].split(":", 1)[0]
    return identity[0], identity[1], event_id


def _campaign_event_index_from_untrusted_payload(payload: object) -> int | None:
    """Best-effort public-safe index extraction without trusting row contents."""

    try:
        if not isinstance(payload, Mapping):
            return None
        decision = payload.get("decision")
        if not isinstance(decision, Mapping):
            return None
        identity = shadow_campaign_event_identity_from_scenario_id(
            decision.get("scenario_id")
        )
        if identity is None:
            return None
        return shadow_campaign_event_index_from_id(identity[2])
    except (ShadowBundleValidationError, TypeError, ValueError):
        return None


@dataclass(slots=True)
class _CampaignAuthorityState:
    campaign_id: str
    spec_hashes: set[str] = field(default_factory=set)
    logical_events: dict[
        tuple[str, str], tuple[str, str]
    ] = field(default_factory=dict)


def _record_campaign_bundle_authority(
    state: _CampaignAuthorityState,
    bundle: Mapping[str, object],
) -> None:
    decision = bundle["decision"]
    identity = shadow_campaign_event_identity_from_scenario_id(
        decision["scenario_id"]
    )
    if identity is None or identity[0] != state.campaign_id:
        return
    _, spec_sha256, event_id = identity
    logical_key = (spec_sha256, event_id)
    authority = (str(decision["shadow_run_id"]), str(decision["scenario_id"]))
    existing = state.logical_events.get(logical_key)
    if existing is not None and existing != authority:
        raise ShadowCampaignPersistenceConflict(
            "campaign logical event already has a different authoritative bundle"
        )
    state.spec_hashes.add(spec_sha256)
    state.logical_events[logical_key] = authority

def validate_shadow_postgres_host(value: str) -> str:
    if type(value) is not str or value not in LOCAL_SHADOW_POSTGRES_HOSTS:
        raise PermissionError(
            "shadow persistence requires literal loopback host 127.0.0.1 or ::1"
        )
    return value


def _json_value(value):
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_value(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    return value


def shadow_decision_payload(decision: ShadowDecisionRecord) -> dict[str, object]:
    intent = decision.shadow_intent
    return {
        "shadow_run_id": str(decision.shadow_run_id),
        "scenario_id": decision.scenario_id,
        "input_hash": decision.input_hash,
        "market_snapshot_hash": decision.market_snapshot_hash,
        "synthetic_account_snapshot_hash": decision.synthetic_account_snapshot_hash,
        "configuration_hash": decision.configuration_hash,
        "preflight_hash": decision.preflight_hash,
        "approval_hash": decision.approval_hash,
        "manifest_hash": decision.manifest_hash,
        "live_risk_decision_hash": decision.live_risk_decision_hash,
        "accepted": decision.accepted,
        "blockers": list(decision.blockers),
        "shadow_intent": None if intent is None else _json_value({
            name: getattr(intent, name) for name in intent.__dataclass_fields__
        }),
        "shadow_intent_hash": None if intent is None else intent.record_hash,
        "safety_facts": _json_value({
            name: getattr(decision.safety_facts, name)
            for name in decision.safety_facts.__dataclass_fields__
        }),
        "safety_facts_hash": decision.safety_facts.record_hash,
        "data_provenance": _json_value(decision.data_provenance.public_payload()),
        "data_provenance_hash": decision.data_provenance.record_hash,
        "repository_commit_sha": decision.repository_commit_sha,
        "parent_input_hash": decision.parent_input_hash,
        "decision_hash": decision.decision_hash,
    }


def shadow_bundle_payload(decision: ShadowDecisionRecord) -> dict[str, object]:
    decision_payload = shadow_decision_payload(decision)
    safety = decision.safety_facts
    summary_core = {
        "shadow_run_id": str(decision.shadow_run_id),
        "scenario_id": decision.scenario_id,
        "input_hash": decision.input_hash,
        "decision_hash": decision.decision_hash,
        "manifest_hash": decision.manifest_hash,
        "accepted": decision.accepted,
        "blockers": list(decision.blockers),
        "shadow_intent_count": int(decision.shadow_intent is not None),
        "network_read_count": safety.network_read_count,
        "network_write_count": safety.network_write_count,
        "production_transport_call_count": safety.production_transport_call_count,
        "authenticated_endpoint_call_count": safety.authenticated_endpoint_call_count,
        "credential_read_count": safety.credential_read_count,
        "production_write_count": safety.production_write_count,
        "production_submit_reachable": safety.production_submit_reachable,
        "production_cancel_reachable": safety.production_cancel_reachable,
        "real_account_data_used": safety.real_account_data_used,
        "operator_database_accessed": safety.operator_database_accessed,
        "authenticated_proof_executed": safety.authenticated_proof_executed,
        "data_provenance_hash": decision.data_provenance.record_hash,
    }
    core = {
        "schema_version": 1,
        "operation": "phase8b_shadow_assurance",
        "status": "complete",
        "runtime_version": SHADOW_RUNTIME_VERSION,
        "decision": decision_payload,
        "summary": {
            **summary_core,
            "summary_hash": sha256_payload(summary_core),
        },
    }
    result = {**core, "bundle_hash": sha256_payload(core)}
    validate_shadow_bundle_payload(result)
    return result


def _preparing_payload(decision: ShadowDecisionRecord) -> dict[str, object]:
    return {
        "schema_version": 1,
        "operation": "phase8b_shadow_assurance",
        "status": "preparing",
        "decision": shadow_decision_payload(decision),
    }


@dataclass
class ShadowMemoryStore:
    bundles: dict[UUID, dict[str, object]] = field(default_factory=dict)
    campaign_spec_bindings: dict[str, str] = field(default_factory=dict)
    lock: RLock = field(default_factory=RLock)
    campaign_locks: dict[str, RLock] = field(default_factory=dict)


class MemoryShadowRepository:
    """Transaction-shaped offline repository used by socket-free suites."""

    authoritative_storage = "memory_test_double"

    def __init__(self, store: ShadowMemoryStore | None = None) -> None:
        self.store = ShadowMemoryStore() if store is None else store
        self._campaign_authority_local = local()

    def _active_campaign_authority(
        self, campaign_id: str
    ) -> _CampaignAuthorityState | None:
        states = getattr(self._campaign_authority_local, "states", None)
        return None if states is None else states.get(campaign_id)

    def _scan_campaign_authorities_locked(
        self, campaign_id: str
    ) -> _CampaignAuthorityState:
        state = _CampaignAuthorityState(campaign_id)
        for run_id, payload in self.store.bundles.items():
            try:
                bundle = validate_shadow_bundle_payload(payload)
                if str(run_id) != str(bundle["decision"]["shadow_run_id"]):
                    raise ShadowBundleValidationError(
                        "memory campaign row key disagrees with bundle authority"
                    )
                _record_campaign_bundle_authority(state, bundle)
            except (
                ShadowBundleValidationError,
                ShadowCampaignPersistenceConflict,
            ) as exc:
                raise ShadowCampaignRepositoryCorruption(
                    _campaign_event_index_from_untrusted_payload(payload)
                ) from exc
        return state

    def _synchronize_campaign_spec_cache(
        self, campaign_id: str, state: _CampaignAuthorityState
    ) -> None:
        if len(state.spec_hashes) == 1:
            self.store.campaign_spec_bindings[campaign_id] = next(
                iter(state.spec_hashes)
            )
        else:
            self.store.campaign_spec_bindings.pop(campaign_id, None)

    @contextmanager
    def campaign_authority(self, campaign_id: str):
        """Serialize one campaign and cache its incremental logical authorities."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        states = getattr(self._campaign_authority_local, "states", None)
        if states is None:
            states = {}
            self._campaign_authority_local.states = states
        if campaign_id in states:
            yield
            return
        with self.store.lock:
            campaign_lock = self.store.campaign_locks.setdefault(
                campaign_id, RLock()
            )
        with campaign_lock:
            with self.store.lock:
                state = self._scan_campaign_authorities_locked(campaign_id)
                self._synchronize_campaign_spec_cache(campaign_id, state)
            states[campaign_id] = state
            try:
                yield
            finally:
                states.pop(campaign_id, None)

    def refresh_campaign_authority(
        self, campaign_id: str
    ) -> frozenset[str]:
        """Rescan all rows while the campaign guard is held."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        if self._active_campaign_authority(campaign_id) is None:
            raise ShadowCampaignPersistenceConflict(
                "campaign authority refresh requires the campaign guard"
            )
        with self.store.lock:
            state = self._scan_campaign_authorities_locked(campaign_id)
            self._synchronize_campaign_spec_cache(campaign_id, state)
            self._campaign_authority_local.states[campaign_id] = state
        return frozenset(state.spec_hashes)
    def persist_bundle(
        self,
        decision: ShadowDecisionRecord,
        *,
        crash_at: str | None = None,
    ) -> bool:
        if crash_at is not None and crash_at not in PERSISTENCE_CRASH_POINTS:
            raise ValueError("unknown persistence crash point")
        final = shadow_bundle_payload(decision)
        campaign_identity = shadow_campaign_event_identity_from_scenario_id(
            final["decision"]["scenario_id"]
        )
        with self.store.lock:
            existing = self.store.bundles.get(decision.shadow_run_id)
            if existing is not None:
                existing = validate_shadow_bundle_payload(existing)
                if existing.get("bundle_hash") != final["bundle_hash"]:
                    raise ShadowPersistenceConflict(
                        "same shadow run ID has a different authoritative payload"
                    )
                return True
            state: _CampaignAuthorityState | None = None
            if campaign_identity is not None:
                campaign_id, campaign_spec_sha256, event_id = campaign_identity
                state = self._active_campaign_authority(campaign_id)
                if state is None:
                    raise ShadowCampaignPersistenceConflict(
                        "new campaign bundles require the campaign authority guard"
                    )
                if state.spec_hashes - {campaign_spec_sha256}:
                    raise ShadowCampaignPersistenceConflict(
                        "campaign ID is already bound to a different specification"
                    )
                logical_key = (campaign_spec_sha256, event_id)
                authority = (
                    str(decision.shadow_run_id),
                    str(final["decision"]["scenario_id"]),
                )
                observed = state.logical_events.get(logical_key)
                if observed is not None and observed != authority:
                    raise ShadowCampaignPersistenceConflict(
                        "campaign logical event already has a different "
                        "authoritative bundle"
                    )
            if crash_at in {
                "after_decision_persist_before_summary",
                "before_transaction_commit",
            }:
                # The in-memory double models transactional rollback: neither
                # pre-commit crash point can expose a partial or final row.
                raise ShadowInjectedCrash(crash_at)
            self.store.bundles[decision.shadow_run_id] = final
            if state is not None:
                _record_campaign_bundle_authority(state, final)
                self._synchronize_campaign_spec_cache(
                    state.campaign_id, state
                )
        if crash_at == "after_transaction_commit_before_response":
            raise ShadowPostCommitCrash(crash_at)
        return False

    def load_bundle(self, shadow_run_id: UUID) -> dict[str, object] | None:
        with self.store.lock:
            payload = self.store.bundles.get(shadow_run_id)
            return None if payload is None else validate_shadow_bundle_payload(payload)

    def iter_expected_bundles(
        self,
        shadow_run_ids: tuple[UUID, ...],
        *,
        batch_size: int = 256,
    ):
        if type(shadow_run_ids) is not tuple or any(
            type(run_id) is not UUID for run_id in shadow_run_ids
        ):
            raise TypeError("expected shadow run IDs must be an exact UUID tuple")
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= 1024
        ):
            raise ValueError("shadow read batch_size must be between 1 and 1024")
        for start in range(0, len(shadow_run_ids), batch_size):
            run_ids = shadow_run_ids[start : start + batch_size]
            with self.store.lock:
                payloads = tuple(self.store.bundles.get(run_id) for run_id in run_ids)
            for payload in payloads:
                yield (
                    None
                    if payload is None
                    else validate_shadow_bundle_payload(payload)
                )

    def observed_campaign_spec_hashes(
        self, campaign_id: str, *, batch_size: int = 256
    ) -> frozenset[str]:
        """Return spec authorities from the guarded global bundle scan."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= 1024
        ):
            raise ValueError("shadow read batch_size must be between 1 and 1024")
        state = self._active_campaign_authority(campaign_id)
        if state is not None:
            return frozenset(state.spec_hashes)
        with self.campaign_authority(campaign_id):
            state = self._active_campaign_authority(campaign_id)
            if state is None:
                raise AssertionError("campaign guard did not install authority state")
            return frozenset(state.spec_hashes)

    def iter_campaign_event_authorities(
        self, campaign_id: str, campaign_spec_sha256: str
    ):
        """Stream guarded logical-event authorities for one campaign spec."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        state = self._active_campaign_authority(campaign_id)
        if state is None:
            raise ShadowCampaignPersistenceConflict(
                "campaign event authority iteration requires the campaign guard"
            )
        for (spec_sha256, event_id), authority in state.logical_events.items():
            if spec_sha256 == campaign_spec_sha256:
                yield event_id, authority[0], authority[1]

    def campaign_event_authority(
        self, campaign_id: str, campaign_spec_sha256: str, event_id: str
    ) -> tuple[str, str] | None:
        """Return one guarded logical-event authority in constant time."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        state = self._active_campaign_authority(campaign_id)
        if state is None:
            raise ShadowCampaignPersistenceConflict(
                "campaign event authority lookup requires the campaign guard"
            )
        return state.logical_events.get((campaign_spec_sha256, event_id))

    def row_counts(self) -> Mapping[str, int]:
        with self.store.lock:
            return {"audit.run_manifests": len(self.store.bundles)}


class PostgresShadowRepository:
    """Use the existing generic audit manifest as one atomic shadow bundle."""

    authoritative_storage = "PostgreSQL"

    def __init__(
        self,
        connection,
        *,
        expected_database: str,
        expected_host: str,
    ) -> None:
        self.expected_host = validate_shadow_postgres_host(expected_host)
        self.connection = connection
        self.expected_database = validate_shadow_database_name(expected_database)
        self._campaign_authority_state: _CampaignAuthorityState | None = None
        self._campaign_authority_depth = 0
        self._campaign_operation_lock = RLock()
        self._verify_target()

    _ROW_COLUMNS = (
        "run_id",
        "run_mode",
        "data_sha256",
        "config_sha256",
        "code_sha256",
        "artifact_sha256",
        "storage_ref",
        "manifest_jsonb",
    )
    _ROW_SELECT = (
        "run_id,run_mode,data_sha256,config_sha256,code_sha256,"
        "artifact_sha256,storage_ref,manifest_jsonb"
    )

    @staticmethod
    def _value(row, key: str, index: int):
        return row[key] if isinstance(row, Mapping) else row[index]

    @classmethod
    def _manifest_row(cls, row) -> dict[str, object]:
        return {
            name: cls._value(row, name, index)
            for index, name in enumerate(cls._ROW_COLUMNS)
        }

    def _verify_target(self) -> None:
        try:
            connection_host = str(
                getattr(getattr(self.connection, "info", None), "host", "")
            )
            if connection_host != self.expected_host:
                raise PermissionError("shadow connection host identity mismatch")
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT current_database(), "
                    "current_setting('server_version_num')::integer"
                )
                row = cursor.fetchone()
                actual_database = str(self._value(row, "current_database", 0))
                version = int(self._value(row, "current_setting", 1))
                if actual_database != self.expected_database:
                    raise PermissionError("shadow connection database identity mismatch")
                validate_shadow_database_name(actual_database)
                if not 160000 <= version < 170000:
                    raise PermissionError("Phase 8B shadow persistence requires exact PostgreSQL 16")
                cursor.execute(
                    "SELECT migration_id,filename,sha256::text FROM audit.schema_migrations "
                    "ORDER BY migration_id"
                )
                rows = tuple(cursor.fetchall())
                catalog = tuple(
                    (
                        str(self._value(item, "migration_id", 0)),
                        str(self._value(item, "filename", 1)),
                        str(self._value(item, "sha256", 2)),
                    )
                    for item in rows
                )
                validate_migration_catalog_rows(catalog)
                cursor.execute("SELECT to_regclass('audit.run_manifests')")
                row = cursor.fetchone()
                if self._value(row, "to_regclass", 0) is None:
                    raise PermissionError("generic audit manifest storage is unavailable")
                cursor.execute(
                    "SELECT count(*) FROM audit.run_manifests "
                    "WHERE run_mode IS DISTINCT FROM 'simulation' "
                    "OR storage_ref IS DISTINCT FROM 'phase8b_shadow_assurance' "
                    "OR manifest_jsonb->>'operation' IS DISTINCT FROM 'phase8b_shadow_assurance' "
                    "OR manifest_jsonb->>'status' IS DISTINCT FROM 'complete'"
                )
                row = cursor.fetchone()
                if int(self._value(row, "count", 0)):
                    raise PermissionError(
                        "shadow database contains non-shadow audit manifest rows"
                    )
                # Validate existing JSON authorities in bounded keyset pages.  A
                # fresh-process resume may open a database with 25,920+ bundles;
                # target verification must not materialize them all at once.
                last_run_id: UUID | None = None
                while True:
                    if last_run_id is None:
                        cursor.execute(
                            f"SELECT {self._ROW_SELECT} FROM audit.run_manifests "
                            "WHERE storage_ref='phase8b_shadow_assurance' "
                            "ORDER BY run_id LIMIT 256"
                        )
                    else:
                        cursor.execute(
                            f"SELECT {self._ROW_SELECT} FROM audit.run_manifests "
                            "WHERE storage_ref='phase8b_shadow_assurance' "
                            "AND run_id>%s ORDER BY run_id LIMIT 256",
                            (last_run_id,),
                        )
                    manifest_rows = tuple(cursor.fetchall())
                    for manifest_row in manifest_rows:
                        raw_row = self._manifest_row(manifest_row)
                        try:
                            validate_shadow_manifest_row(raw_row)
                        except ShadowBundleValidationError as exc:
                            raise ShadowCampaignRepositoryCorruption(
                                _campaign_event_index_from_untrusted_payload(
                                    raw_row.get("manifest_jsonb")
                                )
                            ) from exc
                    if len(manifest_rows) < 256:
                        break
                    last_run_id = UUID(
                        str(self._value(manifest_rows[-1], "run_id", 0))
                    )
                cursor.execute(
                    "SELECT table_schema,table_name FROM information_schema.tables "
                    "WHERE table_type='BASE TABLE' "
                    "AND table_schema NOT IN ('pg_catalog','information_schema') "
                    "ORDER BY table_schema,table_name"
                )
                for item in cursor.fetchall():
                    schema = str(self._value(item, "table_schema", 0))
                    table = str(self._value(item, "table_name", 1))
                    if (schema, table) in {
                        ("audit", "schema_migrations"),
                        ("audit", "run_manifests"),
                    }:
                        continue
                    if re.fullmatch(r"[a-z][a-z0-9_]*", schema) is None or re.fullmatch(
                        r"[a-z][a-z0-9_]*", table
                    ) is None:
                        raise PermissionError("shadow database exposes an unsafe table identity")
                    cursor.execute(f'SELECT EXISTS (SELECT 1 FROM "{schema}"."{table}")')
                    row = cursor.fetchone()
                    if bool(self._value(row, "exists", 0)):
                        raise PermissionError(
                            "shadow database contains non-shadow authoritative application rows"
                        )
        finally:
            self.connection.rollback()

    def _scan_campaign_authorities(
        self, campaign_id: str, *, batch_size: int = 256
    ) -> _CampaignAuthorityState:
        state = _CampaignAuthorityState(campaign_id)
        last_run_id: UUID | None = None
        while True:
            rows = ()
            try:
                with self.connection.cursor() as cursor:
                    if last_run_id is None:
                        cursor.execute(
                            f"SELECT {self._ROW_SELECT} FROM audit.run_manifests "
                            "WHERE storage_ref='phase8b_shadow_assurance' "
                            "ORDER BY run_id LIMIT %s",
                            (batch_size,),
                        )
                    else:
                        cursor.execute(
                            f"SELECT {self._ROW_SELECT} FROM audit.run_manifests "
                            "WHERE storage_ref='phase8b_shadow_assurance' "
                            "AND run_id>%s ORDER BY run_id LIMIT %s",
                            (last_run_id, batch_size),
                        )
                    rows = tuple(cursor.fetchall())
            finally:
                self.connection.rollback()
            if not rows:
                break
            for row in rows:
                raw_row = self._manifest_row(row)
                try:
                    bundle = validate_shadow_manifest_row(raw_row)
                    _record_campaign_bundle_authority(state, bundle)
                except (
                    ShadowBundleValidationError,
                    ShadowCampaignPersistenceConflict,
                ) as exc:
                    raise ShadowCampaignRepositoryCorruption(
                        _campaign_event_index_from_untrusted_payload(
                            raw_row.get("manifest_jsonb")
                        )
                    ) from exc
            last_run_id = UUID(str(self._manifest_row(rows[-1])["run_id"]))
        return state

    @contextmanager
    def campaign_authority(self, campaign_id: str):
        """Serialize one connection operation before taking its session lock."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        with self._campaign_operation_lock:
            with self._campaign_authority_session(campaign_id):
                yield

    @contextmanager
    def _campaign_authority_session(self, campaign_id: str):
        """Hold one session lock and cache logical-event bindings."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        active = self._campaign_authority_state
        if active is not None:
            if active.campaign_id != campaign_id:
                raise ShadowCampaignPersistenceConflict(
                    "one PostgreSQL connection cannot guard two campaigns"
                )
            self._campaign_authority_depth += 1
            try:
                yield
            finally:
                self._campaign_authority_depth -= 1
            return
        acquired = False
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_lock(hashtextextended(%s,0))",
                    (campaign_id,),
                )
                cursor.fetchone()
            self.connection.rollback()
            acquired = True
            self._campaign_authority_state = self._scan_campaign_authorities(
                campaign_id
            )
            self._campaign_authority_depth = 1
            yield
        finally:
            self._campaign_authority_state = None
            self._campaign_authority_depth = 0
            if acquired:
                try:
                    with self.connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT pg_advisory_unlock(hashtextextended(%s,0))",
                            (campaign_id,),
                        )
                        row = cursor.fetchone()
                        if not bool(self._value(row, "pg_advisory_unlock", 0)):
                            raise ShadowCampaignPersistenceConflict(
                                "campaign advisory lock authority was lost"
                            )
                finally:
                    self.connection.rollback()

    def refresh_campaign_authority(
        self, campaign_id: str, *, batch_size: int = 256
    ) -> frozenset[str]:
        """Rescan all rows while the session campaign guard is held."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        active = self._campaign_authority_state
        if active is None or active.campaign_id != campaign_id:
            raise ShadowCampaignPersistenceConflict(
                "campaign authority refresh requires the campaign guard"
            )
        active = self._scan_campaign_authorities(
            campaign_id, batch_size=batch_size
        )
        self._campaign_authority_state = active
        return frozenset(active.spec_hashes)

    def persist_bundle(
        self,
        decision: ShadowDecisionRecord,
        *,
        crash_at: str | None = None,
    ) -> bool:
        if crash_at is not None and crash_at not in PERSISTENCE_CRASH_POINTS:
            raise ValueError("unknown persistence crash point")
        final = shadow_bundle_payload(decision)
        validate_shadow_bundle_payload(final)
        campaign_identity = shadow_campaign_event_identity_from_scenario_id(
            final["decision"]["scenario_id"]
        )
        state: _CampaignAuthorityState | None = None
        if campaign_identity is not None:
            campaign_id, campaign_spec_sha256, event_id = campaign_identity
            active = self._campaign_authority_state
            if active is None:
                existing = self.load_bundle(decision.shadow_run_id)
                if existing is None:
                    raise ShadowCampaignPersistenceConflict(
                        "new campaign bundles require the campaign authority guard"
                    )
                if existing.get("bundle_hash") != final["bundle_hash"]:
                    raise ShadowPersistenceConflict(
                        "same shadow run ID has a different authoritative payload"
                    )
                return True
            if active.campaign_id != campaign_id:
                raise ShadowCampaignPersistenceConflict(
                    "active campaign guard has a different identity"
                )
            if active.spec_hashes - {campaign_spec_sha256}:
                raise ShadowCampaignPersistenceConflict(
                    "campaign ID is already bound to a different specification"
                )
            logical_key = (campaign_spec_sha256, event_id)
            authority = (
                str(decision.shadow_run_id),
                str(final["decision"]["scenario_id"]),
            )
            observed = active.logical_events.get(logical_key)
            if observed is not None and observed != authority:
                raise ShadowCampaignPersistenceConflict(
                    "campaign logical event already has a different "
                    "authoritative bundle"
                )
            state = active
        preparing = _preparing_payload(decision)
        inserted = False
        with self.connection.transaction():
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO audit.run_manifests "
                    "(run_id,run_mode,data_sha256,config_sha256,code_sha256,"
                    "artifact_sha256,seed,storage_ref,manifest_jsonb,created_at_utc) "
                    "VALUES (%s,'simulation',%s,%s,%s,%s,0,%s,%s::jsonb,%s) "
                    "ON CONFLICT (run_id) DO NOTHING RETURNING run_id",
                    (
                        decision.shadow_run_id,
                        decision.input_hash,
                        decision.configuration_hash,
                        sha256_payload(
                            {
                                "repository_commit_sha": (
                                    decision.repository_commit_sha
                                )
                            }
                        ),
                        final["bundle_hash"],
                        "phase8b_shadow_assurance",
                        json.dumps(
                            preparing,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        datetime.fromisoformat("2026-07-18T00:00:00+00:00"),
                    ),
                )
                inserted = cursor.fetchone() is not None
                if not inserted:
                    cursor.execute(
                        f"SELECT {self._ROW_SELECT} FROM audit.run_manifests "
                        "WHERE run_id=%s FOR SHARE",
                        (decision.shadow_run_id,),
                    )
                    row = cursor.fetchone()
                    payload = validate_shadow_manifest_row(self._manifest_row(row))
                    if payload.get("bundle_hash") != final["bundle_hash"]:
                        raise ShadowPersistenceConflict(
                            "same shadow run ID has a different authoritative payload"
                        )
                    if state is not None:
                        _record_campaign_bundle_authority(state, final)
                    return True
                if crash_at == "after_decision_persist_before_summary":
                    raise ShadowInjectedCrash(crash_at)
                cursor.execute(
                    "UPDATE audit.run_manifests SET manifest_jsonb=%s::jsonb "
                    "WHERE run_id=%s AND artifact_sha256=%s",
                    (
                        json.dumps(final, sort_keys=True, separators=(",", ":")),
                        decision.shadow_run_id,
                        final["bundle_hash"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise ShadowPersistenceConflict(
                        "shadow bundle finalization lost authority"
                    )
                if crash_at == "before_transaction_commit":
                    raise ShadowInjectedCrash(crash_at)
        if state is not None:
            _record_campaign_bundle_authority(state, final)
        if inserted and crash_at == "after_transaction_commit_before_response":
            raise ShadowPostCommitCrash(crash_at)
        return False

    def load_bundle(self, shadow_run_id: UUID) -> dict[str, object] | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {self._ROW_SELECT} FROM audit.run_manifests "
                "WHERE run_id=%s AND storage_ref='phase8b_shadow_assurance'",
                (shadow_run_id,),
            )
            row = cursor.fetchone()
        self.connection.rollback()
        if row is None:
            return None
        return validate_shadow_manifest_row(self._manifest_row(row))

    def iter_expected_bundles(
        self,
        shadow_run_ids: tuple[UUID, ...],
        *,
        batch_size: int = 256,
    ):
        if type(shadow_run_ids) is not tuple or any(
            type(run_id) is not UUID for run_id in shadow_run_ids
        ):
            raise TypeError("expected shadow run IDs must be an exact UUID tuple")
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= 1024
        ):
            raise ValueError("shadow read batch_size must be between 1 and 1024")
        for start in range(0, len(shadow_run_ids), batch_size):
            run_ids = shadow_run_ids[start : start + batch_size]
            rows = ()
            try:
                with self.connection.cursor() as cursor:
                    cursor.execute(
                        f"SELECT {self._ROW_SELECT} FROM audit.run_manifests "
                        "WHERE storage_ref='phase8b_shadow_assurance' "
                        "AND run_id = ANY(%s::uuid[])",
                        (list(run_ids),),
                    )
                    rows = tuple(cursor.fetchall())
            finally:
                self.connection.rollback()
            by_run_id: dict[UUID, dict[str, object]] = {}
            for row in rows:
                manifest_row = self._manifest_row(row)
                run_id = UUID(str(manifest_row["run_id"]))
                if run_id in by_run_id:
                    raise ShadowBundleValidationError(
                        "campaign repository returned duplicate run IDs"
                    )
                by_run_id[run_id] = validate_shadow_manifest_row(manifest_row)
            for run_id in run_ids:
                yield by_run_id.get(run_id)

    def observed_campaign_spec_hashes(
        self, campaign_id: str, *, batch_size: int = 256
    ) -> frozenset[str]:
        """Return spec authorities from the session-locked global scan."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= 1024
        ):
            raise ValueError("shadow read batch_size must be between 1 and 1024")
        active = self._campaign_authority_state
        if active is not None:
            if active.campaign_id != campaign_id:
                raise ShadowCampaignPersistenceConflict(
                    "active campaign guard has a different identity"
                )
            return frozenset(active.spec_hashes)
        with self.campaign_authority(campaign_id):
            active = self._campaign_authority_state
            if active is None:
                raise AssertionError("campaign guard did not install authority state")
            return frozenset(active.spec_hashes)

    def iter_campaign_event_authorities(
        self, campaign_id: str, campaign_spec_sha256: str
    ):
        """Stream session-guarded logical-event authorities for one spec."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        active = self._campaign_authority_state
        if active is None or active.campaign_id != campaign_id:
            raise ShadowCampaignPersistenceConflict(
                "campaign event authority iteration requires the campaign guard"
            )
        for (spec_sha256, event_id), authority in active.logical_events.items():
            if spec_sha256 == campaign_spec_sha256:
                yield event_id, authority[0], authority[1]

    def campaign_event_authority(
        self, campaign_id: str, campaign_spec_sha256: str, event_id: str
    ) -> tuple[str, str] | None:
        """Return one session-guarded logical-event authority in constant time."""

        campaign_id = validate_shadow_campaign_id(campaign_id)
        active = self._campaign_authority_state
        if active is None or active.campaign_id != campaign_id:
            raise ShadowCampaignPersistenceConflict(
                "campaign event authority lookup requires the campaign guard"
            )
        return active.logical_events.get((campaign_spec_sha256, event_id))

    def row_counts(self) -> Mapping[str, int]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM audit.run_manifests "
                "WHERE storage_ref='phase8b_shadow_assurance'"
            )
            row = cursor.fetchone()
            count = int(self._value(row, "count", 0))
        self.connection.rollback()
        return {"audit.run_manifests": count}


__all__ = [
    "LOCAL_SHADOW_POSTGRES_HOSTS",
    "MIGRATION_0026_SHA256",
    "MemoryShadowRepository",
    "PERSISTENCE_CRASH_POINTS",
    "PostgresShadowRepository",
    "SHADOW_CAMPAIGN_DATABASE_PREFIX",
    "SHADOW_CAMPAIGN_SCENARIO_PREFIX",
    "SHADOW_DATABASE_PREFIX",
    "ShadowBundleValidationError",
    "ShadowCampaignPersistenceConflict",
    "ShadowCampaignRepositoryCorruption",
    "ShadowInjectedCrash",
    "ShadowMemoryStore",
    "ShadowPersistenceConflict",
    "ShadowPostCommitCrash",
    "shadow_bundle_payload",
    "shadow_campaign_event_index_from_id",
    "shadow_campaign_event_identity_from_scenario_id",
    "shadow_campaign_identity_from_scenario_id",
    "shadow_campaign_scenario_prefix",
    "shadow_campaign_spec_from_scenario_id",
    "shadow_decision_payload",
    "decode_and_validate_shadow_bundle",
    "validate_shadow_bundle_payload",
    "validate_shadow_campaign_database_name",
    "validate_shadow_campaign_id",
    "validate_shadow_database_name",
    "validate_shadow_manifest_row",
    "validate_shadow_postgres_host",
]
