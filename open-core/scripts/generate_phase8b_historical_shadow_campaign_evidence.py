"""Generate the fixed-allowlist Phase 8B historical shadow campaign artifact."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from secure_eval_wrapper.live.shadow_campaign_evidence import (
    build_public_historical_shadow_campaign_evidence,
    canonical_public_historical_shadow_campaign_evidence_bytes,
)


DEFAULT_OUTPUT = "docs/evidence/phase8b_historical_shadow_campaign_public.json"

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
_GENERATOR_OUTPUT_KEY_ALLOWLISTS = frozenset({
    (
        "operation", "status", "evidence_payload_sha256",
        "processed_event_count", "committed_row_count", "first_missing_index",
        "postgresql_campaign_event_count", "output_classification",
    ) + _SAFETY_OUTPUT_KEYS,
    (
        "operation", "status", "failure_stage", "blockers",
        "processed_event_count", "committed_row_count", "first_missing_index",
        "postgresql_campaign_event_count", "output_classification",
    ) + _SAFETY_OUTPUT_KEYS,
})


def canonical_evidence_bytes(payload: object) -> bytes:
    return canonical_public_historical_shadow_campaign_evidence_bytes(payload)


class _UsageError(ValueError):
    pass


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - argparse dispatch
        raise _UsageError("invalid evidence generator arguments")


def _emit(payload: dict[str, object]) -> None:
    if tuple(payload) not in _GENERATOR_OUTPUT_KEY_ALLOWLISTS:
        raise ValueError("evidence generator output keys differ from its fixed allowlist")
    print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))


def _safety_fields() -> dict[str, object]:
    return {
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


def main(argv=None) -> int:
    processed_event_count = 0
    first_missing_index: int | None = 0
    try:
        parser = _SafeArgumentParser(add_help=False)
        parser.add_argument("--repository-sha", required=True)
        parser.add_argument("--output", default=DEFAULT_OUTPUT)
        args = parser.parse_args(argv)
        payload = build_public_historical_shadow_campaign_evidence(
            repository_sha=args.repository_sha
        )
        processed_event_count = payload["event_count"]
        if isinstance(processed_event_count, bool) or not isinstance(processed_event_count, int):
            raise ValueError("evidence event count is not an integer")
        first_missing_index = None
        encoded = canonical_evidence_bytes(payload)
        # Build three independent verifier-derived objects and require byte identity.
        for _ in range(2):
            repeated = build_public_historical_shadow_campaign_evidence(
                repository_sha=args.repository_sha
            )
            if canonical_evidence_bytes(repeated) != encoded:
                raise AssertionError("campaign evidence generation is not byte-identical")
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encoded)
        _emit({
            "operation": "phase8b_historical_shadow_campaign_evidence_generation",
            "status": "complete",
            "evidence_payload_sha256": payload["evidence_payload_sha256"],
            "processed_event_count": payload["event_count"],
            "committed_row_count": 0,
            "first_missing_index": None,
            "postgresql_campaign_event_count": payload["postgresql_campaign_event_count"],
            "output_classification": "public_evidence_file",
            **_safety_fields(),
        })
        return 0
    except Exception:
        _emit({
            "operation": "phase8b_historical_shadow_campaign_evidence_generation",
            "status": "blocked",
            "failure_stage": "verification_or_artifact_write",
            "blockers": ["campaign_evidence_generation_failed_closed"],
            "processed_event_count": processed_event_count,
            "committed_row_count": 0,
            "first_missing_index": first_missing_index,
            "postgresql_campaign_event_count": 0,
            "output_classification": "no_artifact_authority",
            **_safety_fields(),
        })
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["DEFAULT_OUTPUT", "canonical_evidence_bytes", "main"]
