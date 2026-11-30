from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Generic, TypeVar

from backtest.discovery.identity import canonical_json_bytes, canonical_sha256
from backtest.discovery.models import (
    DatasetSnapshot,
    FeatureSpec,
    HypothesisRecord,
    StudyManifest,
    T0Reference,
)
from backtest.discovery.validation import (
    DiscoveryValidationError,
    IdentityConflictError,
    JournalIntegrityError,
    require_text,
    validate_schema_version,
    validate_semantic_id,
    validate_sha256,
)


BACKTEST_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DISCOVERY_ARTIFACT_ROOT = BACKTEST_ROOT / "artifacts" / "discovery"
RecordT = TypeVar("RecordT")


class AppendOnlyJournal(Generic[RecordT]):
    """Hash-chained JSONL storage with fail-on-conflict identity semantics."""

    def __init__(
        self,
        path: Path,
        *,
        record_type: str,
        identity_field: str,
        loader: Callable[[Mapping[str, Any]], RecordT],
    ) -> None:
        self.path = Path(path).resolve()
        self.record_type = require_text(record_type, field="record_type")
        self.identity_field = require_text(identity_field, field="identity_field")
        if not callable(loader):
            raise DiscoveryValidationError("journal loader must be callable")
        self.loader = loader
        if self.path.exists() and not self.path.is_file():
            raise DiscoveryValidationError(f"journal path is not a file: {self.path}")

    def _read_envelopes(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        envelopes: list[dict[str, Any]] = []
        previous_digest: str | None = None
        for expected_sequence, line in enumerate(
            self.path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if not line.strip():
                raise JournalIntegrityError(
                    f"blank journal entry at sequence {expected_sequence}: {self.path}"
                )
            try:
                envelope = json.loads(line)
            except json.JSONDecodeError as exc:
                raise JournalIntegrityError(
                    f"invalid JSON at journal sequence {expected_sequence}: {self.path}"
                ) from exc
            required = {
                "schema_version",
                "sequence",
                "record_type",
                "record",
                "previous_entry_sha256",
                "entry_sha256",
            }
            if not isinstance(envelope, dict) or set(envelope) != required:
                raise JournalIntegrityError(
                    f"malformed journal envelope at sequence {expected_sequence}: {self.path}"
                )
            validate_schema_version(envelope["schema_version"])
            if envelope["sequence"] != expected_sequence:
                raise JournalIntegrityError(
                    f"journal sequence discontinuity at {expected_sequence}: {self.path}"
                )
            if envelope["record_type"] != self.record_type:
                raise JournalIntegrityError(
                    f"unexpected record type at sequence {expected_sequence}: {self.path}"
                )
            if envelope["previous_entry_sha256"] != previous_digest:
                raise JournalIntegrityError(
                    f"journal hash-chain predecessor mismatch at sequence {expected_sequence}: {self.path}"
                )
            actual_digest = validate_sha256(
                envelope["entry_sha256"], field="journal.entry_sha256"
            )
            digest_payload = {
                key: envelope[key]
                for key in (
                    "schema_version",
                    "sequence",
                    "record_type",
                    "record",
                    "previous_entry_sha256",
                )
            }
            expected_digest = canonical_sha256(digest_payload)
            if actual_digest != expected_digest:
                raise JournalIntegrityError(
                    f"journal entry digest mismatch at sequence {expected_sequence}: {self.path}"
                )
            if not isinstance(envelope["record"], dict):
                raise JournalIntegrityError(
                    f"journal record is not a mapping at sequence {expected_sequence}: {self.path}"
                )
            previous_digest = actual_digest
            envelopes.append(envelope)
        return envelopes

    def records(self) -> list[RecordT]:
        loaded: list[RecordT] = []
        identities: dict[str, bytes] = {}
        for envelope in self._read_envelopes():
            try:
                record = self.loader(envelope["record"])
            except DiscoveryValidationError:
                raise
            except Exception as exc:
                raise JournalIntegrityError(
                    f"invalid {self.record_type} record in {self.path}"
                ) from exc
            serialized = canonical_json_bytes(record.to_record())  # type: ignore[attr-defined]
            identity = str(getattr(record, self.identity_field))
            previous = identities.get(identity)
            if previous is not None and previous != serialized:
                raise IdentityConflictError(
                    f"journal contains conflicting {self.identity_field}={identity}"
                )
            if previous is None:
                identities[identity] = serialized
                loaded.append(record)
        return loaded

    def append(self, record: RecordT) -> RecordT:
        if not hasattr(record, "to_record") or not hasattr(record, self.identity_field):
            raise DiscoveryValidationError(
                f"{self.record_type} record lacks its public serialization/identity contract"
            )
        record_payload = record.to_record()  # type: ignore[attr-defined]
        identity = str(getattr(record, self.identity_field))
        envelopes = self._read_envelopes()
        for envelope in envelopes:
            existing = self.loader(envelope["record"])
            if str(getattr(existing, self.identity_field)) != identity:
                continue
            if canonical_json_bytes(existing.to_record()) == canonical_json_bytes(record_payload):  # type: ignore[attr-defined]
                return existing
            raise IdentityConflictError(
                f"refusing conflicting {self.identity_field}={identity} in append-only journal"
            )
        previous_digest = envelopes[-1]["entry_sha256"] if envelopes else None
        digest_payload = {
            "schema_version": 1,
            "sequence": len(envelopes) + 1,
            "record_type": self.record_type,
            "record": record_payload,
            "previous_entry_sha256": previous_digest,
        }
        envelope = {**digest_payload, "entry_sha256": canonical_sha256(digest_payload)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
            handle.write("\n")
        return record

    def get(self, identity: str) -> RecordT:
        for record in self.records():
            if str(getattr(record, self.identity_field)) == identity:
                return record
        raise KeyError(identity)


class HypothesisRegistry:
    def __init__(self, path: Path = DEFAULT_DISCOVERY_ARTIFACT_ROOT / "hypotheses.jsonl") -> None:
        self.journal = AppendOnlyJournal(
            path,
            record_type="hypothesis",
            identity_field="hypothesis_id",
            loader=HypothesisRecord.from_record,
        )

    def register(self, record: HypothesisRecord) -> HypothesisRecord:
        if not isinstance(record, HypothesisRecord):
            raise DiscoveryValidationError("HypothesisRegistry requires HypothesisRecord")
        return self.journal.append(record)

    def records(self) -> list[HypothesisRecord]:
        return self.journal.records()

    def get(self, hypothesis_id: str) -> HypothesisRecord:
        return self.journal.get(
            validate_semantic_id(hypothesis_id, prefix="hypothesis", field="hypothesis_id")
        )


class FeatureRegistry:
    def __init__(self, path: Path = DEFAULT_DISCOVERY_ARTIFACT_ROOT / "features.jsonl") -> None:
        self.journal = AppendOnlyJournal(
            path,
            record_type="feature",
            identity_field="feature_id",
            loader=FeatureSpec.from_record,
        )

    def register(self, record: FeatureSpec) -> FeatureSpec:
        if not isinstance(record, FeatureSpec):
            raise DiscoveryValidationError("FeatureRegistry requires FeatureSpec")
        return self.journal.append(record)

    def records(self) -> list[FeatureSpec]:
        return self.journal.records()

    def get(self, feature_id: str) -> FeatureSpec:
        return self.journal.get(
            validate_semantic_id(feature_id, prefix="feature", field="feature_id")
        )


class DatasetSnapshotRegistry:
    def __init__(self, path: Path = DEFAULT_DISCOVERY_ARTIFACT_ROOT / "datasets.jsonl") -> None:
        self.journal = AppendOnlyJournal(
            path,
            record_type="dataset-snapshot",
            identity_field="dataset_snapshot_id",
            loader=DatasetSnapshot.from_record,
        )

    def register(self, record: DatasetSnapshot) -> DatasetSnapshot:
        if not isinstance(record, DatasetSnapshot):
            raise DiscoveryValidationError("DatasetSnapshotRegistry requires DatasetSnapshot")
        return self.journal.append(record)

    def records(self) -> list[DatasetSnapshot]:
        return self.journal.records()

    def get(self, dataset_snapshot_id: str) -> DatasetSnapshot:
        return self.journal.get(
            validate_semantic_id(
                dataset_snapshot_id,
                prefix="dataset-snapshot",
                field="dataset_snapshot_id",
            )
        )


class StudyManifestRegistry:
    def __init__(self, path: Path = DEFAULT_DISCOVERY_ARTIFACT_ROOT / "studies.jsonl") -> None:
        self.journal = AppendOnlyJournal(
            path,
            record_type="study",
            identity_field="study_id",
            loader=StudyManifest.from_record,
        )

    def register(self, record: StudyManifest) -> StudyManifest:
        if not isinstance(record, StudyManifest):
            raise DiscoveryValidationError("StudyManifestRegistry requires StudyManifest")
        return self.journal.append(record)

    def records(self) -> list[StudyManifest]:
        return self.journal.records()

    def get(self, study_id: str) -> StudyManifest:
        return self.journal.get(
            validate_semantic_id(study_id, prefix="study", field="study_id")
        )


class T0ReferenceRegistry:
    def __init__(self, path: Path = DEFAULT_DISCOVERY_ARTIFACT_ROOT / "t0-references.jsonl") -> None:
        self.journal = AppendOnlyJournal(
            path,
            record_type="t0-reference",
            identity_field="t0_id",
            loader=T0Reference.from_record,
        )

    def register(self, record: T0Reference) -> T0Reference:
        if not isinstance(record, T0Reference):
            raise DiscoveryValidationError("T0ReferenceRegistry requires T0Reference")
        return self.journal.append(record)

    def records(self) -> list[T0Reference]:
        return self.journal.records()

    def get(self, t0_id: str) -> T0Reference:
        return self.journal.get(
            validate_semantic_id(t0_id, prefix="t0", field="t0_id")
        )
