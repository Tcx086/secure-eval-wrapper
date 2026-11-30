from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import pyarrow.parquet as pq

from backtest.discovery.identity import semantic_id
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile
from backtest.discovery.validation import DiscoveryValidationError, utc_datetime, utc_text

from .catalog import LandingCatalog
from .identity import resolve_relative_path
from .landing import LandedFile
from .schema import OBSERVATION_SCHEMA_IDENTITY, table_to_observations


@dataclass(frozen=True)
class DatasetSnapshotEvidence:
    """Versioned research-input identity binding facts and scoped quality evidence."""

    dataset_snapshot_id: str
    source_files: tuple[DatasetSourceFile, ...]
    schema_identity: str
    row_count: int
    coverage_start: str
    coverage_end: str
    quality_evidence_ids: tuple[str, ...]
    snapshot_evidence_id: str = ""

    def __post_init__(self) -> None:
        if not self.quality_evidence_ids:
            raise DiscoveryValidationError("snapshot evidence requires quality evidence identities")
        expected = semantic_id("dataset-snapshot-evidence", self.semantic_payload())
        if self.snapshot_evidence_id and self.snapshot_evidence_id != expected:
            raise DiscoveryValidationError("dataset snapshot evidence identity mismatch")
        object.__setattr__(self, "snapshot_evidence_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "contract_version": "DATASET_SNAPSHOT_EVIDENCE_V2",
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "source_files": [value.to_record() for value in self.source_files],
            "schema_identity": self.schema_identity,
            "row_count": self.row_count,
            "coverage": {"start": self.coverage_start, "end": self.coverage_end},
            "quality_evidence_ids": list(self.quality_evidence_ids),
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "snapshot_evidence_id": self.snapshot_evidence_id}


def build_snapshot_evidence(
    snapshot: DatasetSnapshot, *, quality_evidence_ids: Sequence[str]
) -> DatasetSnapshotEvidence:
    return DatasetSnapshotEvidence(
        snapshot.dataset_snapshot_id,
        tuple(snapshot.source_files),
        snapshot.schema_identity,
        int(snapshot.row_count or 0),
        snapshot.start_time,
        snapshot.end_time,
        tuple(sorted(set(quality_evidence_ids))),
    )


def _relevant_quality_ids(catalog: LandingCatalog, file: LandedFile, observations: Sequence) -> tuple[str, ...]:
    batch_report_id, report = catalog.quality_report_for_batch(file.landing_batch_id)
    lanes = {
        (value.venue.value, value.instrument_identity, value.source_channel)
        for value in observations
    }
    selected = tuple(
        lane.quality_report_id for lane in report.lanes if lane.lane_key in lanes
    )
    return selected or (batch_report_id,)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_landed_file(file: LandedFile, *, landing_root: Path) -> tuple:
    if file.schema_identity != OBSERVATION_SCHEMA_IDENTITY:
        from backtest.discovery.options.schema import OPTION_OBSERVATION_SCHEMA_IDENTITY
        from backtest.discovery.options.storage import verify_option_landed_file

        if file.schema_identity == OPTION_OBSERVATION_SCHEMA_IDENTITY:
            return verify_option_landed_file(file, landing_root=landing_root)
        raise DiscoveryValidationError(
            f"frozen dataset has unsupported schema identity: {file.schema_identity}"
        )
    path = resolve_relative_path(landing_root, file.relative_path)
    if not path.is_file():
        raise DiscoveryValidationError(f"frozen dataset file is missing: {file.relative_path}")
    if path.stat().st_size != file.byte_size:
        raise DiscoveryValidationError(f"frozen dataset file size mismatch: {file.relative_path}")
    if _sha256_file(path) != file.sha256:
        raise DiscoveryValidationError(f"frozen dataset file SHA256 mismatch: {file.relative_path}")
    try:
        parquet_file = pq.ParquetFile(path)
        metadata = parquet_file.schema_arrow.metadata or {}
        schema_identity = metadata.get(b"d2.schema_identity", b"").decode("ascii", errors="ignore")
        content_identity = metadata.get(b"d2.semantic_content_identity", b"").decode("ascii", errors="ignore")
        if schema_identity != file.schema_identity or schema_identity != OBSERVATION_SCHEMA_IDENTITY:
            raise DiscoveryValidationError(f"frozen dataset schema identity mismatch: {file.relative_path}")
        if content_identity != file.semantic_content_identity:
            raise DiscoveryValidationError(f"frozen dataset semantic content identity mismatch: {file.relative_path}")
        table = parquet_file.read()
        observations = table_to_observations(table)
    except DiscoveryValidationError:
        raise
    except Exception as exc:
        raise DiscoveryValidationError(f"frozen dataset file is not valid D2 Parquet: {file.relative_path}") from exc
    if len(observations) != file.row_count:
        raise DiscoveryValidationError(f"frozen dataset row count mismatch: {file.relative_path}")
    actual_content = semantic_id("observation-content", [value.to_record() for value in sorted(observations, key=lambda value: value.observation_id)])
    if actual_content != file.semantic_content_identity:
        raise DiscoveryValidationError(f"frozen dataset normalized semantics mismatch: {file.relative_path}")
    exchanges = [value.exchange_event_time for value in observations]
    available = [value.available_time for value in observations]
    if (min(exchanges), max(exchanges), min(available), max(available)) != (
        file.min_exchange_event_time,
        file.max_exchange_event_time,
        file.min_available_time,
        file.max_available_time,
    ):
        raise DiscoveryValidationError(f"frozen dataset time bounds mismatch: {file.relative_path}")
    if {value.observation_kind.value for value in observations} != {file.observation_kind}:
        raise DiscoveryValidationError(f"frozen dataset observation kind mismatch: {file.relative_path}")
    if tuple(sorted({value.venue.value for value in observations})) != file.venues or tuple(sorted({value.symbol for value in observations})) != file.symbols or tuple(sorted({value.market_type.value for value in observations})) != file.market_types:
        raise DiscoveryValidationError(f"frozen dataset coverage mismatch: {file.relative_path}")
    return observations


def freeze_dataset_snapshot(
    catalog: LandingCatalog,
    *,
    landing_root: Path,
    dataset_name: str,
    file_ids: Sequence[str],
    cataloged_at_utc: str,
    created_at_utc: str | None = None,
) -> DatasetSnapshot:
    """Freeze an explicit catalog file set into the existing D1 contract."""

    files = tuple(sorted(catalog.files_by_id(file_ids), key=lambda value: value.relative_path))
    verified = {
        file.file_id: verify_landed_file(file, landing_root=landing_root) for file in files
    }
    market_types = sorted({market_type for file in files for market_type in file.market_types})
    schema_identities = {file.schema_identity for file in files}
    if len(market_types) != 1:
        raise DiscoveryValidationError("D1 DatasetSnapshot requires one explicit market_type")
    if len(schema_identities) != 1:
        raise DiscoveryValidationError("a D2 v1 snapshot cannot mix schema identities")
    quality_evidence_ids = tuple(
        sorted(
            {
                quality_id
                for file in files
                for quality_id in _relevant_quality_ids(catalog, file, verified[file.file_id])
            }
        )
    )
    quality_reference = semantic_id(
        "dataset-quality-evidence",
        {
            "contract_version": 2,
            "files": [
                {
                    "file_id": file.file_id,
                    "quality_status": file.quality_status.value,
                    "quality_evidence_ids": list(
                        _relevant_quality_ids(catalog, file, verified[file.file_id])
                    ),
                }
                for file in files
            ],
            "quality_evidence_ids": list(quality_evidence_ids),
        },
    )
    snapshot = DatasetSnapshot(
        schema_version=1,
        dataset_name=dataset_name,
        dataset_kind="irregular-microstructure-events",
        symbols=sorted({symbol for file in files for symbol in file.symbols}),
        venues=sorted({venue for file in files for venue in file.venues}),
        market_type=market_types[0],
        start_time=min(file.min_exchange_event_time for file in files),
        end_time=max(file.max_exchange_event_time for file in files),
        source_files=[
            DatasetSourceFile(reference=file.relative_path, byte_size=file.byte_size, sha256=file.sha256)
            for file in files
        ],
        schema_identity=next(iter(schema_identities)),
        row_count=sum(file.row_count for file in files),
        created_at_utc=created_at_utc,
        cataloged_at_utc=utc_text(cataloged_at_utc, field="cataloged_at_utc"),
        data_quality_reference=quality_reference,
        identity_contract_version="DATASET_SNAPSHOT_QUALITY_BOUND_V2",
    )
    catalog.register_snapshot(snapshot, files)
    return snapshot


def verify_dataset_snapshot(
    snapshot: DatasetSnapshot,
    *,
    catalog: LandingCatalog,
    landing_root: Path,
) -> None:
    if not isinstance(snapshot, DatasetSnapshot):
        raise DiscoveryValidationError("snapshot verification requires a D1 DatasetSnapshot")
    files = catalog.snapshot_files(snapshot.dataset_snapshot_id)
    expected_sources = {
        source.reference: (source.byte_size, source.sha256) for source in snapshot.source_files
    }
    catalog_sources = {
        file.relative_path: (file.byte_size, file.sha256) for file in files
    }
    if expected_sources != catalog_sources:
        raise DiscoveryValidationError("D1 snapshot source files differ from the explicit catalog file set")
    for file in files:
        verify_landed_file(file, landing_root=landing_root)
    if snapshot.row_count != sum(file.row_count for file in files):
        raise DiscoveryValidationError("D1 snapshot row count differs from landed files")
    if utc_datetime(snapshot.start_time, field="snapshot.start_time") != utc_datetime(
        min(file.min_exchange_event_time for file in files), field="file.start_time"
    ) or utc_datetime(snapshot.end_time, field="snapshot.end_time") != utc_datetime(
        max(file.max_exchange_event_time for file in files), field="file.end_time"
    ):
        raise DiscoveryValidationError("D1 snapshot time range differs from landed files")
    schema_identities = {file.schema_identity for file in files}
    if schema_identities != {snapshot.schema_identity}:
        raise DiscoveryValidationError("D1 snapshot schema identity differs from landed files")
    market_types = {market_type for file in files for market_type in file.market_types}
    if market_types != {snapshot.market_type}:
        raise DiscoveryValidationError("D1 snapshot market type differs from landed files")
    if tuple(snapshot.symbols) != tuple(sorted({symbol for file in files for symbol in file.symbols})) or tuple(snapshot.venues) != tuple(sorted({venue for file in files for venue in file.venues})):
        raise DiscoveryValidationError("D1 snapshot coverage differs from landed files")
