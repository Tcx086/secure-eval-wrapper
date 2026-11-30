from __future__ import annotations

import os
import hashlib
import uuid
from pathlib import Path
from typing import Any, Mapping, Protocol

from backtest.discovery.identity import canonical_json_bytes, canonical_sha256
from backtest.discovery.validation import (
    DiscoveryValidationError,
    IdentityConflictError,
    validate_semantic_id,
)


ALLOWED_EVIDENCE_PREFIXES = {
    "ic-evidence",
    "candidate-redundancy-evidence",
    "market-crowding-proxy-evidence",
    "alpha-correlation-evidence",
}


class EvidenceContract(Protocol):
    evidence_id: str

    def to_record(self) -> Mapping[str, Any]: ...


class InformationDiagnosticsEvidenceRegistry:
    """Additive content-addressed evidence registry; existing records are never rewritten."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    @staticmethod
    def _atomic_no_clobber(target: Path, payload: bytes) -> None:
        """Publish complete bytes atomically; a concurrent winner is verified, never overwritten."""

        staging = target.parent / (
            f".{target.name}.{os.getpid()}.{hashlib.sha256(payload).hexdigest()[:12]}."
            f"{uuid.uuid4().hex}.tmp"
        )
        try:
            with staging.open("xb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(staging, target)
            except FileExistsError:
                if target.read_bytes() != payload:
                    raise IdentityConflictError(
                        "existing diagnostic evidence identity has conflicting bytes"
                    )
        finally:
            if staging.exists():
                staging.unlink()

    def register(self, evidence: EvidenceContract) -> Path:
        evidence_id = evidence.evidence_id
        if not isinstance(evidence_id, str) or ":" not in evidence_id:
            raise DiscoveryValidationError("diagnostic evidence requires a semantic evidence_id")
        prefix = evidence_id.split(":", 1)[0]
        if prefix not in ALLOWED_EVIDENCE_PREFIXES:
            raise DiscoveryValidationError(f"unsupported diagnostic evidence family={prefix!r}")
        validate_semantic_id(evidence_id, prefix=prefix, field="evidence_id")
        complete_record = dict(evidence.to_record())
        created_at = complete_record.pop("created_at", None)
        payload = canonical_json_bytes(complete_record) + b"\n"
        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / f"{evidence_id.replace(':', '--', 1)}.json"
        self._atomic_no_clobber(target, payload)
        if created_at is not None:
            audit = {
                "evidence_id": evidence_id,
                "created_at": created_at,
                "semantic_record_sha256": canonical_sha256(complete_record),
            }
            audit_root = self.root / "_audit"
            audit_root.mkdir(parents=True, exist_ok=True)
            audit_id = canonical_sha256(audit)
            self._atomic_no_clobber(
                audit_root / f"{audit_id}.json", canonical_json_bytes(audit) + b"\n"
            )
        return target
