"""Fixed-allowlist public evidence for the Phase 8B historical shadow campaign."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .identity import validate_git_commit_sha
from .migration_catalog import (
    CANONICAL_MIGRATION_ROWS,
    MIGRATION_0026_SHA256,
)
from .shadow_campaign_expected_hashes import EXPECTED_FULL_SEGMENT_HASHES
from .shadow_campaign_verifier import (
    CAMPAIGN_VERIFIER_VERSION,
    POSTGRESQL_CAMPAIGN_NOT_EXECUTED,
    PUBLIC_CAMPAIGN_BLOCKER_VOCABULARY,
    passed_campaign_case_count,
    run_historical_shadow_campaign_verifier,
    validate_historical_shadow_campaign_verifier_result,
)


ACCEPTED_SHADOW_BASELINE_MERGE_SHA = (
    "376aa35e5b8b77d67b24efca5bbc9fffc95137a5"
)

CAMPAIGN_PUBLIC_EVIDENCE_KEYS = (
    "schema_version",
    "operation",
    "status",
    "repository_sha",
    "accepted_shadow_baseline_merge_sha",
    "campaign_version",
    "verifier_version",
    "verifier_result_sha256",
    "corpus_generator_version",
    "corpus_spec_sha256",
    "corpus_generator_sha256",
    "synthetic_account_timeline_sha256",
    "timeframe",
    "equivalent_duration_days",
    "event_count",
    "segment_count",
    "segment_result_hashes",
    "window_result_hashes",
    "accepted_decision_count",
    "blocked_decision_count",
    "shadow_intent_count",
    "blocker_frequencies",
    "restart_cases_passed",
    "replay_cases_passed",
    "mutation_cases_passed",
    "anti_lookahead_cases_passed",
    "concurrency_cases_passed",
    "runtime_crash_cases_passed",
    "campaign_crash_cases_passed",
    "corrupted_bundle_rejections",
    "final_decision_chain_sha256",
    "campaign_result_sha256",
    "postgresql_campaign_classification",
    "postgresql_campaign_event_count",
    "public_network_smoke_executed",
    "operator_bootstrap_executed",
    "authenticated_proof_executed",
    "real_proof_authorization",
    "network_write_count",
    "production_transport_call_count",
    "authenticated_endpoint_call_count",
    "credential_read_count",
    "production_write_count",
    "production_submit_reachable",
    "production_cancel_reachable",
    "migration_count",
    "latest_migration",
    "migration_0026_sha256",
    "migration_0027_exists",
    "independent_audit_status",
    "evidence_payload_sha256",
)

_FORBIDDEN_KEY = re.compile(
    r"(?:api[-_]?key|secret|password|passphrase|"
    r"account[-_]?(?:fingerprint|uid)|real[-_]?(?:account[-_]?uid|uid)|"
    r"actual[-_]?(?:balance|position|order)|"
    r"raw[-_]?(?:balance|position|order|trade|market)|"
    r"postgres(?:ql)?[-_]?password|dsn|environment[-_]?dump|"
    r"private[-_]?(?:strategy|alpha)|proprietary[-_]?(?:strategy|signal))",
    re.I,
)
_FORBIDDEN_COMPONENT = re.compile(
    r"(?:^|_)(?:accounts?|account_?ids?|uids?|fingerprints?|"
    r"balances?|positions?|pending_?orders?|orders?|trades?|trade_?logs?|fills?|"
    r"equity|pnl|profits?|returns?|sharpe(?:_ratio)?|cagr|performance|edge|"
    r"win_?rate|api_?(?:keys?|tokens?)|private_?keys?|secrets?|passwords?|"
    r"passphrases?|credentials?|access_?tokens?|refresh_?tokens?|authorization|"
    r"cookies?|sessions?|database_?urls?|dsns?|usernames?|private|proprietary|"
    r"strateg(?:y|ies)|alphas?|params?|parameters?|features?|weights?|signals?)"
    r"(?:$|_)",
    re.I,
)
_SECRET_VALUE = re.compile(
    r"(?:authorization\s*[:=]|(?:api|access|private|refresh)[_-]?"
    r"(?:key|sign|token|passphrase)\s*[:=]|"
    r"bearer\s+[A-Za-z0-9._~+/=-]+)",
    re.I,
)
_LOCAL_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\[^\\]+[\\/]|/(?:home|users|tmp|root|workspace)(?:/|$)|"
    r"/var/private(?:/|$)|(?:^|[\\/])\.\.(?:[\\/]|$))",
    re.I,
)
_PRIVATE_STRATEGY = re.compile(
    r"(?:private\s+(?:strategy|alpha)|proprietary\s+(?:strategy|signal)|"
    r"expected\s+return|strategy\s+edge|\bsharpe\b|\bcagr\b)",
    re.I,
)
_HIGH_ENTROPY = re.compile(r"^[A-Za-z0-9+/=_-]{40,}$")
_JWT = re.compile(
    r"(?:^|[^A-Za-z0-9_-])[A-Za-z0-9_-]{8,}\."
    r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:$|[^A-Za-z0-9_-])"
)
_SAFE_PUBLIC_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

_CONCRETE_PATH_TYPE = type(Path())

def _case_count(verifier: Mapping[str, object], key: str) -> int:
    return passed_campaign_case_count(verifier, key)


def _derived_evidence_fields(verifier: Mapping[str, object]) -> dict[str, object]:
    zero = verifier["zero_write_facts"]
    if type(zero) is not dict:
        raise ValueError("campaign verifier zero-write facts are malformed")
    postgres = verifier["postgresql_campaign"]
    if type(postgres) is not dict:
        raise ValueError("campaign verifier PostgreSQL classification is malformed")
    return {
        "campaign_version": verifier["campaign_version"],
        "verifier_version": verifier["verifier_version"],
        "verifier_result_sha256": verifier["verifier_result_sha256"],
        "corpus_generator_version": verifier["corpus_generator_version"],
        "corpus_spec_sha256": verifier["corpus_spec_sha256"],
        "corpus_generator_sha256": verifier["corpus_generator_sha256"],
        "synthetic_account_timeline_sha256": verifier[
            "synthetic_account_timeline_sha256"
        ],
        "timeframe": verifier["timeframe"],
        "equivalent_duration_days": verifier["equivalent_duration_days"],
        "event_count": verifier["event_count"],
        "segment_count": verifier["segment_count"],
        "segment_result_hashes": verifier["segment_result_hashes"],
        "window_result_hashes": verifier["window_result_hashes"],
        "accepted_decision_count": verifier["accepted_decision_count"],
        "blocked_decision_count": verifier["blocked_decision_count"],
        "shadow_intent_count": verifier["shadow_intent_count"],
        "blocker_frequencies": verifier["blocker_frequencies"],
        "restart_cases_passed": _case_count(verifier, "restart_results"),
        "replay_cases_passed": _case_count(verifier, "replay_results"),
        "mutation_cases_passed": _case_count(verifier, "mutation_results"),
        "anti_lookahead_cases_passed": _case_count(
            verifier, "anti_lookahead_results"
        ),
        "concurrency_cases_passed": _case_count(verifier, "concurrency_results"),
        "runtime_crash_cases_passed": _case_count(
            verifier, "runtime_crash_results"
        ),
        "campaign_crash_cases_passed": _case_count(
            verifier, "campaign_crash_results"
        ),
        "corrupted_bundle_rejections": verifier["corrupted_bundle_rejections"],
        "final_decision_chain_sha256": verifier[
            "final_decision_chain_sha256"
        ],
        "campaign_result_sha256": verifier["campaign_result_sha256"],
        "postgresql_campaign_classification": postgres["classification"],
        "postgresql_campaign_event_count": postgres["event_count"],
        "network_write_count": zero["network_write_count"],
        "production_transport_call_count": zero[
            "production_transport_call_count"
        ],
        "authenticated_endpoint_call_count": zero[
            "authenticated_endpoint_call_count"
        ],
        "credential_read_count": zero["credential_read_count"],
        "production_write_count": zero["production_write_count"],
    }


def _migration_boundary() -> tuple[int, str, str, bool]:
    """Bind evidence to the actual normalized repository migration files."""

    migration_root = Path(__file__).resolve().parents[3] / "db" / "migrations"
    files = tuple(sorted(migration_root.glob("*.sql"), key=lambda path: path.name))
    rows = tuple(
        (
            path.stem,
            path.name,
            hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
        )
        for path in files
    )
    if rows != CANONICAL_MIGRATION_ROWS:
        raise PermissionError(
            "historical campaign evidence requires exact immutable migrations 0001-0026"
        )
    migration_0027_exists = any(row[0].startswith("0027") for row in rows)
    return (
        len(rows),
        rows[-1][0][:4],
        rows[-1][2],
        migration_0027_exists,
    )


def _validate_exact_json_tree(
    value: object,
    *,
    active_container_ids: set[int] | None = None,
) -> None:
    """Reject behavior-bearing JSON subclasses before any tree traversal."""

    value_type = type(value)
    if value_type in (str, int, bool) or value is None:
        return
    if value_type is float:
        if not math.isfinite(value):
            raise ValueError("campaign evidence JSON numbers must be finite")
        return
    if value_type not in (dict, list):
        raise TypeError("campaign evidence must use exact JSON value types")

    active = active_container_ids if active_container_ids is not None else set()
    identity = id(value)
    if identity in active:
        raise ValueError("campaign evidence JSON must not contain cycles")
    active.add(identity)
    try:
        if value_type is dict:
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("campaign evidence JSON keys must be exact text")
                _validate_exact_json_tree(item, active_container_ids=active)
        else:
            for item in value:
                _validate_exact_json_tree(item, active_container_ids=active)
    finally:
        active.remove(identity)


def canonical_public_historical_shadow_campaign_evidence_bytes(
    payload: Mapping[str, object],
) -> bytes:
    """Encode the one accepted artifact form: UTF-8, LF, and one final newline."""

    if type(payload) is not dict:
        raise TypeError("campaign evidence must use an exact JSON object")
    _validate_exact_json_tree(payload)
    return (json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def _reject_duplicate_json_object(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("campaign evidence JSON contains a duplicate key")
        value[key] = item
    return value


def _reject_non_json_constant(value: str) -> object:
    raise ValueError(f"campaign evidence JSON contains invalid constant: {value}")


def load_public_historical_shadow_campaign_evidence(
    path: str | Path,
) -> dict[str, object]:
    """Load only duplicate-free canonical artifact bytes from a local path."""

    if type(path) not in (str, _CONCRETE_PATH_TYPE):
        raise TypeError(
            "campaign evidence path must be exact text or an exact concrete Path"
        )
    raw = Path(path).read_bytes()
    try:
        payload = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_object,
            parse_constant=_reject_non_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("campaign evidence is not strict UTF-8 JSON") from exc
    if type(payload) is not dict:
        raise TypeError("campaign evidence must use an exact JSON object")
    if raw != canonical_public_historical_shadow_campaign_evidence_bytes(payload):
        raise ValueError(
            "campaign evidence bytes are not canonical UTF-8/LF with one final newline"
        )
    return payload


def build_public_historical_shadow_campaign_evidence(
    *, repository_sha: str
) -> dict[str, object]:
    """Run the executable verifier and build the exact public evidence record."""

    if type(repository_sha) is not str:
        raise TypeError("campaign evidence repository SHA must be exact text")
    repository_sha = validate_git_commit_sha(repository_sha)
    verifier = run_historical_shadow_campaign_verifier(repository_sha)
    validate_historical_shadow_campaign_verifier_result(
        verifier, repository_sha=repository_sha
    )
    derived = _derived_evidence_fields(verifier)
    migration_count, latest_migration, migration_0026_sha256, migration_0027_exists = _migration_boundary()
    core: dict[str, object] = {
        "schema_version": 1,
        "operation": "phase8b_historical_shadow_campaign",
        "status": "implemented_pending_independent_audit",
        "repository_sha": repository_sha,
        "accepted_shadow_baseline_merge_sha": ACCEPTED_SHADOW_BASELINE_MERGE_SHA,
        **derived,
        "public_network_smoke_executed": False,
        "operator_bootstrap_executed": False,
        "authenticated_proof_executed": False,
        "real_proof_authorization": "NO",
        "production_submit_reachable": False,
        "production_cancel_reachable": False,
        "migration_count": migration_count,
        "latest_migration": latest_migration,
        "migration_0026_sha256": migration_0026_sha256,
        "migration_0027_exists": migration_0027_exists,
        "independent_audit_status": "pending",
    }
    values = dict(core)
    values["evidence_payload_sha256"] = sha256_payload(core)
    payload = {key: values[key] for key in CAMPAIGN_PUBLIC_EVIDENCE_KEYS}
    _validate_public_historical_shadow_campaign_evidence_against_result(
        payload, verifier_result=verifier,
    )
    return payload


def _normalized_security_text(value: str) -> str:
    separated = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", value)
    return re.sub(r"[^a-z0-9]+", "_", separated.lower()).strip("_")


def _contains_forbidden_public_component(value: str) -> bool:
    return bool(
        _FORBIDDEN_KEY.search(value)
        or _FORBIDDEN_COMPONENT.search(_normalized_security_text(value))
        or _SECRET_VALUE.search(value)
        or _LOCAL_PATH.search(value)
        or _PRIVATE_STRATEGY.search(value)
        or _JWT.search(value)
    )


def _scan_public_value(value: object, *, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            # Root keys are already an exact immutable allowlist.  Blocker labels
            # are separately restricted to the fixed shared-policy vocabulary.
            key_is_schema_allowlisted = not path
            key_is_blocker_vocabulary = path == ("blocker_frequencies",)
            key_is_fixed_hash_catalog = path in {
                ("segment_result_hashes",),
                ("window_result_hashes",),
            }
            if (
                not key_is_schema_allowlisted
                and not key_is_blocker_vocabulary
                and not key_is_fixed_hash_catalog
                and _contains_forbidden_public_component(key_text)
            ):
                raise ValueError(
                    "forbidden historical campaign evidence key: "
                    + ".".join(path + (key_text,))
                )
            _scan_public_value(item, path=path + (key_text,))
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for index, item in enumerate(value):
            _scan_public_value(item, path=path + (str(index),))
        return
    if not isinstance(value, str):
        return
    if _SECRET_VALUE.search(value) or _JWT.search(value):
        raise ValueError("secret/JWT-shaped value in historical campaign evidence")
    if _LOCAL_PATH.search(value):
        raise ValueError("local path in historical campaign evidence")
    if _PRIVATE_STRATEGY.search(value):
        raise ValueError("private-strategy/performance claim in campaign evidence")
    if _FORBIDDEN_KEY.search(value) or _FORBIDDEN_COMPONENT.search(
        _normalized_security_text(value)
    ):
        raise ValueError("account/secret/private-shaped value in campaign evidence")
    key = path[-1] if path else ""
    parent = path[-2] if len(path) > 1 else ""
    classified = (
        key.endswith(("_sha", "_sha256", "_hash", "_classification"))
        or key in {
            "repository_sha", "campaign_version", "verifier_version",
            "corpus_generator_version",
        }
        or (parent.endswith("_result_hashes") and _SHA256.fullmatch(value))
    )
    if not classified and _HIGH_ENTROPY.fullmatch(value):
        raise ValueError("unclassified high-entropy value in campaign evidence")


def _validate_public_historical_shadow_campaign_evidence_against_result(
    payload: Mapping[str, object],
    *,
    verifier_result: Mapping[str, object],
) -> None:
    """Validate public fields against the result executed in this call chain."""

    if type(payload) is not dict:
        raise TypeError("campaign evidence must use an exact JSON object")
    if type(verifier_result) is not dict:
        raise TypeError("campaign verifier result must use an exact JSON object")
    _validate_exact_json_tree(payload)
    if tuple(payload.keys()) != CAMPAIGN_PUBLIC_EVIDENCE_KEYS:
        raise ValueError("campaign evidence keys/order differ from the fixed allowlist")
    core = {
        key: payload[key]
        for key in CAMPAIGN_PUBLIC_EVIDENCE_KEYS
        if key != "evidence_payload_sha256"
    }
    if payload["evidence_payload_sha256"] != sha256_payload(core):
        raise ValueError("campaign evidence payload hash mismatch")
    if type(payload["repository_sha"]) is not str:
        raise TypeError("campaign evidence repository SHA must be exact text")
    repository_sha = validate_git_commit_sha(payload["repository_sha"])
    validate_historical_shadow_campaign_verifier_result(
        verifier_result,
        repository_sha=repository_sha,
    )
    if verifier_result["repository_sha"] != repository_sha:
        raise ValueError("campaign verifier result is bound to another repository")
    verifier_core = {
        key: value for key, value in verifier_result.items()
        if key != "verifier_result_sha256"
    }
    if verifier_result.get("verifier_result_sha256") != sha256_payload(verifier_core):
        raise ValueError("campaign verifier result self-hash is invalid")
    derived = _derived_evidence_fields(verifier_result)
    if any(payload[key] != value for key, value in derived.items()):
        raise ValueError("campaign evidence claim differs from executable verifier")

    mapping_fields = {
        "segment_result_hashes", "window_result_hashes", "blocker_frequencies",
    }
    integer_fields = {
        "schema_version", "equivalent_duration_days", "event_count",
        "segment_count", "accepted_decision_count", "blocked_decision_count",
        "shadow_intent_count", "restart_cases_passed", "replay_cases_passed",
        "mutation_cases_passed", "anti_lookahead_cases_passed",
        "concurrency_cases_passed", "runtime_crash_cases_passed",
        "campaign_crash_cases_passed", "corrupted_bundle_rejections",
        "postgresql_campaign_event_count", "network_write_count",
        "production_transport_call_count", "authenticated_endpoint_call_count",
        "credential_read_count", "production_write_count", "migration_count",
    }
    boolean_fields = {
        "public_network_smoke_executed", "operator_bootstrap_executed",
        "authenticated_proof_executed", "production_submit_reachable",
        "production_cancel_reachable", "migration_0027_exists",
    }
    string_fields = set(CAMPAIGN_PUBLIC_EVIDENCE_KEYS) - {
        *mapping_fields, *integer_fields, *boolean_fields,
    }
    if any(type(payload[key]) is not dict for key in mapping_fields):
        raise TypeError("campaign evidence mapping fields must use exact JSON objects")
    if any(type(payload[key]) is not int for key in integer_fields):
        raise TypeError("campaign evidence integer fields must use exact integers")
    if any(type(payload[key]) is not bool for key in boolean_fields):
        raise TypeError("campaign evidence boolean fields must use exact booleans")
    if any(type(payload[key]) is not str for key in string_fields):
        raise TypeError("campaign evidence text fields must use exact strings")

    accepted = payload["accepted_decision_count"]
    blocked = payload["blocked_decision_count"]
    intent_count = payload["shadow_intent_count"]
    if (
        accepted < 0
        or blocked < 0
        or accepted + blocked != 25_920
        or not accepted <= intent_count <= 25_920
    ):
        raise ValueError("campaign evidence decision/intent totals are invalid")
    if (
        payload["equivalent_duration_days"] != 90
        or payload["event_count"] != 25_920
        or payload["segment_count"] != 12
        or payload["corrupted_bundle_rejections"] != 1
    ):
        raise ValueError("campaign evidence fixed scale/corruption facts are invalid")
    if (
        payload["schema_version"] != 1
        or payload["operation"] != "phase8b_historical_shadow_campaign"
        or payload["status"] != "implemented_pending_independent_audit"
        or payload["accepted_shadow_baseline_merge_sha"]
        != ACCEPTED_SHADOW_BASELINE_MERGE_SHA
        or payload["verifier_version"] != CAMPAIGN_VERIFIER_VERSION
        or payload["independent_audit_status"] != "pending"
    ):
        raise ValueError("campaign evidence status/identity is invalid")
    for key in (
        "verifier_result_sha256",
        "corpus_spec_sha256",
        "corpus_generator_sha256",
        "synthetic_account_timeline_sha256",
        "final_decision_chain_sha256",
        "campaign_result_sha256",
        "evidence_payload_sha256",
        "migration_0026_sha256",
    ):
        if _SHA256.fullmatch(payload[key]) is None:
            raise ValueError(f"{key} is not a canonical SHA-256 digest")
    for field in ("segment_result_hashes", "window_result_hashes"):
        hashes = payload[field]
        if not hashes:
            raise ValueError(f"{field} must be a non-empty ordered mapping")
        for digest in hashes.values():
            if type(digest) is not str or _SHA256.fullmatch(digest) is None:
                raise ValueError(f"{field} contains a non-SHA-256 value")
    if (
        payload["segment_count"] != len(EXPECTED_FULL_SEGMENT_HASHES)
        or tuple(payload["segment_result_hashes"])
        != tuple(EXPECTED_FULL_SEGMENT_HASHES)
    ):
        raise ValueError("campaign evidence segment hash vocabulary/order is invalid")
    if tuple(payload["window_result_hashes"]) != ("1d", "7d", "30d", "90d"):
        raise ValueError("campaign evidence window hash vocabulary/order is invalid")
    blockers = payload["blocker_frequencies"]
    if (
        tuple(blockers) != tuple(sorted(blockers))
        or any(
            type(name) is not str
            or name not in PUBLIC_CAMPAIGN_BLOCKER_VOCABULARY
            or _SAFE_PUBLIC_NAME.fullmatch(name) is None
            or type(count) is not int
            or not 1 <= count <= blocked
            for name, count in blockers.items()
        )
        or (blocked == 0) != (not blockers)
        or (blocked > 0 and sum(blockers.values()) < blocked)
    ):
        raise ValueError("campaign evidence blocker vocabulary/shape is invalid")
    exact_case_counts = {
        "restart_cases_passed": 14,
        "replay_cases_passed": 1,
        "mutation_cases_passed": 8,
        "anti_lookahead_cases_passed": 6,
        "concurrency_cases_passed": 10,
        "runtime_crash_cases_passed": 9,
        "campaign_crash_cases_passed": 10,
    }
    if any(
        type(payload[key]) is not int or payload[key] != value
        for key, value in exact_case_counts.items()
    ):
        raise ValueError("campaign evidence assurance counts differ from exact catalogs")

    actual_migration_boundary = _migration_boundary()

    if any(
        payload[key] is not False
        for key in (
            "public_network_smoke_executed",
            "operator_bootstrap_executed",
            "authenticated_proof_executed",
            "production_submit_reachable",
            "production_cancel_reachable",
            "migration_0027_exists",
        )
    ):
        raise PermissionError("campaign evidence reports forbidden authority")
    if payload["real_proof_authorization"] != "NO":
        raise PermissionError("real authenticated proof authorization must remain NO")
    if any(
        type(payload[key]) is not int or payload[key] != 0
        for key in (
            "network_write_count",
            "production_transport_call_count",
            "authenticated_endpoint_call_count",
            "credential_read_count",
            "production_write_count",
        )
    ):
        raise PermissionError("campaign evidence reports a write/auth/credential call")
    if (
        payload["postgresql_campaign_classification"]
        != POSTGRESQL_CAMPAIGN_NOT_EXECUTED
        or type(payload["postgresql_campaign_event_count"]) is not int
        or payload["postgresql_campaign_event_count"] != 0
    ):
        raise ValueError(
            "checked artifact must truthfully classify PostgreSQL as not executed"
        )
    if (
        actual_migration_boundary != (26, "0026", MIGRATION_0026_SHA256, False)
        or payload["migration_count"] != actual_migration_boundary[0]
        or payload["latest_migration"] != actual_migration_boundary[1]
        or payload["migration_0026_sha256"] != actual_migration_boundary[2]
        or payload["migration_0027_exists"] != actual_migration_boundary[3]
    ):
        raise ValueError("campaign evidence migration boundary mismatch")
    _scan_public_value(payload)


def validate_public_historical_shadow_campaign_evidence(
    payload: Mapping[str, object],
    *,
    verifier_result: Mapping[str, object] | None = None,
) -> None:
    """Re-run the verifier and compare every evidence field to executed facts.

    ``verifier_result`` remains an optional expected value for compatibility, but
    it can no longer replace verifier execution.
    """

    if type(payload) is not dict:
        raise TypeError("campaign evidence must use an exact JSON object")
    _validate_exact_json_tree(payload)
    repository_value = payload.get("repository_sha", "")
    if type(repository_value) is not str:
        raise TypeError("campaign evidence repository SHA must be exact text")
    repository_sha = validate_git_commit_sha(repository_value)
    if verifier_result is not None:
        validate_historical_shadow_campaign_verifier_result(
            verifier_result,
            repository_sha=repository_sha,
        )
    executed = run_historical_shadow_campaign_verifier(repository_sha)
    if verifier_result is not None:
        if verifier_result != executed:
            raise ValueError("caller-provided verifier result differs from re-execution")
    _validate_public_historical_shadow_campaign_evidence_against_result(
        payload,
        verifier_result=executed,
    )


__all__ = [
    "ACCEPTED_SHADOW_BASELINE_MERGE_SHA",
    "CAMPAIGN_PUBLIC_EVIDENCE_KEYS",
    "build_public_historical_shadow_campaign_evidence",
    "canonical_public_historical_shadow_campaign_evidence_bytes",
    "load_public_historical_shadow_campaign_evidence",
    "validate_public_historical_shadow_campaign_evidence",
]
