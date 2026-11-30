from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pyarrow.parquet as pq

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    require_text,
    utc_datetime,
    utc_text,
    validate_semantic_id,
    validate_sha256,
)

from .identity import resolve_relative_path, safe_partition_value
from .models import ObservationEnvelope, SourceProvenance, utc_microsecond_text
from .quality import (
    BatchQualityReport,
    LaneQualitySummary,
    QualityStatus,
    QualitySummary,
    analyze_observations,
)
from .schema import OBSERVATION_SCHEMA_IDENTITY, observations_to_table, table_to_observations


FailureHook = Callable[[str], None]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class LandingBatch:
    observations: tuple[ObservationEnvelope, ...] | list[ObservationEnvelope]
    source_provenance: SourceProvenance | Mapping[str, Any]
    created_at_utc: str
    landing_batch_id: str = ""
    quality: QualitySummary = field(init=False)
    lane_quality: tuple[LaneQualitySummary, ...] = field(init=False)
    retransmission_audit: tuple[Mapping[str, Any], ...] = field(init=False)
    semantic_content_identity: str = field(init=False)

    def __post_init__(self) -> None:
        provenance = self.source_provenance if isinstance(self.source_provenance, SourceProvenance) else SourceProvenance.from_record(self.source_provenance)
        object.__setattr__(self, "source_provenance", provenance)
        object.__setattr__(self, "created_at_utc", utc_text(self.created_at_utc, field="created_at_utc"))
        analysis = analyze_observations(self.observations)
        if any(observation.timing_provenance is not provenance.timing_provenance for observation in analysis.observations):
            raise DiscoveryValidationError("batch source provenance must match every observation timing provenance")
        observations = tuple(sorted(analysis.observations, key=lambda value: value.observation_id))
        object.__setattr__(self, "observations", observations)
        object.__setattr__(self, "quality", analysis.summary)
        object.__setattr__(self, "lane_quality", analysis.lane_summaries)
        object.__setattr__(
            self,
            "retransmission_audit",
            tuple(value.to_record() for value in analysis.retransmission_audit),
        )
        content_identity = semantic_id("observation-content", [value.to_record() for value in observations])
        object.__setattr__(self, "semantic_content_identity", content_identity)
        expected = semantic_id("landing-batch", self.semantic_payload())
        if self.landing_batch_id:
            supplied = validate_semantic_id(self.landing_batch_id, prefix="landing-batch", field="landing_batch_id")
            if supplied != expected:
                raise DiscoveryValidationError("landing_batch_id does not match canonical batch semantics")
        object.__setattr__(self, "landing_batch_id", expected)

    @property
    def observation_kinds(self) -> tuple[str, ...]:
        return tuple(sorted({value.observation_kind.value for value in self.observations}))

    @property
    def venues(self) -> tuple[str, ...]:
        return tuple(sorted({value.venue.value for value in self.observations}))

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted({value.symbol for value in self.observations}))

    @property
    def market_types(self) -> tuple[str, ...]:
        return tuple(sorted({value.market_type.value for value in self.observations}))

    @property
    def quality_report_id(self) -> str:
        return semantic_id(
            "quality-report",
            {
                "landing_batch_id": self.landing_batch_id,
                "report": self.quality_report.to_record(),
            },
        )

    @property
    def quality_report(self) -> BatchQualityReport:
        return BatchQualityReport(self.quality, self.lane_quality)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "schema_identity": OBSERVATION_SCHEMA_IDENTITY,
            "semantic_content_identity": self.semantic_content_identity,
            "source_provenance": self.source_provenance.to_record(),
            "observation_ids": [value.observation_id for value in self.observations],
            "quality": self.quality_report.to_record(),
            "retransmission_audit": list(self.retransmission_audit),
        }

    def registration_record(self) -> dict[str, Any]:
        exchanges = [value.exchange_event_time for value in self.observations]
        available = [value.available_time for value in self.observations]
        return {
            **self.semantic_payload(),
            "landing_batch_id": self.landing_batch_id,
            "observation_kinds": list(self.observation_kinds),
            "venues": list(self.venues),
            "symbols": list(self.symbols),
            "market_types": list(self.market_types),
            "row_count": len(self.observations),
            "min_exchange_event_time": min(exchanges),
            "max_exchange_event_time": max(exchanges),
            "min_available_time": min(available),
            "max_available_time": max(available),
        }


@dataclass(frozen=True)
class LandedFile:
    landing_batch_id: str
    relative_path: str
    sha256: str
    byte_size: int
    row_count: int
    schema_identity: str
    semantic_content_identity: str
    observation_kind: str
    venues: tuple[str, ...] | list[str]
    symbols: tuple[str, ...] | list[str]
    market_types: tuple[str, ...] | list[str]
    min_exchange_event_time: str
    max_exchange_event_time: str
    min_available_time: str
    max_available_time: str
    quality_status: QualityStatus | str
    file_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "landing_batch_id", validate_semantic_id(self.landing_batch_id, prefix="landing-batch", field="landing_batch_id"))
        object.__setattr__(self, "relative_path", require_text(self.relative_path, field="relative_path").replace("\\", "/"))
        object.__setattr__(self, "sha256", validate_sha256(self.sha256, field="sha256"))
        if type(self.byte_size) is not int or self.byte_size < 0 or type(self.row_count) is not int or self.row_count <= 0:
            raise DiscoveryValidationError("landed file sizes/counts are invalid")
        object.__setattr__(self, "schema_identity", validate_semantic_id(self.schema_identity, prefix="microstructure-schema", field="schema_identity"))
        object.__setattr__(self, "semantic_content_identity", validate_semantic_id(self.semantic_content_identity, prefix="observation-content", field="semantic_content_identity"))
        for name in ("venues", "symbols", "market_types"):
            values = tuple(sorted(require_text(value, field=f"{name}[]") for value in getattr(self, name)))
            if not values or len(values) != len(set(values)):
                raise DiscoveryValidationError(f"{name} must be non-empty and unique")
            object.__setattr__(self, name, values)
        for name in ("min_exchange_event_time", "max_exchange_event_time", "min_available_time", "max_available_time"):
            object.__setattr__(
                self, name, utc_microsecond_text(getattr(self, name), field=name)
            )
        if utc_datetime(self.max_exchange_event_time, field="max_exchange_event_time") < utc_datetime(self.min_exchange_event_time, field="min_exchange_event_time") or utc_datetime(self.max_available_time, field="max_available_time") < utc_datetime(self.min_available_time, field="min_available_time"):
            raise DiscoveryValidationError("landed file time bounds are invalid")
        try:
            object.__setattr__(self, "quality_status", QualityStatus(self.quality_status))
        except (TypeError, ValueError) as exc:
            raise DiscoveryValidationError("unknown file quality status") from exc
        expected = semantic_id("dataset-file", self.semantic_payload())
        if self.file_id:
            supplied = validate_semantic_id(self.file_id, prefix="dataset-file", field="file_id")
            if supplied != expected:
                raise DiscoveryValidationError("file_id does not match canonical file metadata")
        object.__setattr__(self, "file_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "byte_size": self.byte_size,
            "row_count": self.row_count,
            "schema_identity": self.schema_identity,
            "semantic_content_identity": self.semantic_content_identity,
            "observation_kind": self.observation_kind,
            "venues": list(self.venues),
            "symbols": list(self.symbols),
            "market_types": list(self.market_types),
            "min_exchange_event_time": self.min_exchange_event_time,
            "max_exchange_event_time": self.max_exchange_event_time,
            "min_available_time": self.min_available_time,
            "max_available_time": self.max_available_time,
            "quality_status": self.quality_status.value,
        }

    def to_record(self) -> dict[str, Any]:
        return {
            **self.semantic_payload(),
            "landing_batch_id": self.landing_batch_id,
            "file_id": self.file_id,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "LandedFile":
        try:
            values = dict(record)
            if values.pop("schema_version", None) != 1:
                raise DiscoveryValidationError("unsupported landed-file schema_version")
            return cls(**values)
        except TypeError as exc:
            raise DiscoveryValidationError("malformed landed-file fields") from exc


@dataclass(frozen=True)
class LandingResult:
    landing_batch_id: str
    semantic_content_identity: str
    files: tuple[LandedFile, ...]
    quality: QualitySummary
    receipt_audit_ids: tuple[str, ...] = ()
    authoritative_observation_ids: tuple[str, ...] = ()
    authoritative_rows_by_lane: Mapping[str, int] = field(default_factory=dict)
    authoritative_watermarks_by_lane: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    retransmission_counts_by_lane: Mapping[str, int] = field(default_factory=dict)
    duplicate_identical_counts_by_lane: Mapping[str, int] = field(default_factory=dict)


class ParquetLandingLayer:
    def __init__(self, root: Path, catalog: Any) -> None:
        self.root = Path(root).resolve()
        self.catalog = catalog

    def land(
        self,
        batch: LandingBatch,
        *,
        landed_at_utc: str,
        retransmission_receipts: Sequence[tuple[Any, str]] = (),
        failure_hook: FailureHook | None = None,
    ) -> LandingResult:
        from .node_role import require_factual_write
        require_factual_write(self.root)
        if not isinstance(batch, LandingBatch):
            raise DiscoveryValidationError("landing requires a validated LandingBatch")
        landed_at = utc_text(landed_at_utc, field="landed_at_utc")
        existing = self.catalog.load_landing_result(batch.landing_batch_id)
        if existing is not None:
            if existing.semantic_content_identity != batch.semantic_content_identity:
                raise DiscoveryValidationError("catalog batch identity has conflicting content")
            return existing

        self.root.mkdir(parents=True, exist_ok=True)
        batch_digest = batch.landing_batch_id.split(":", 1)[1]
        stage_root = resolve_relative_path(self.root, f".staging/{batch_digest[:12]}")
        if stage_root.exists():
            shutil.rmtree(stage_root)
        stage_root.mkdir(parents=True, exist_ok=False)
        staged: list[tuple[Path, Path, LandedFile]] = []
        created_finals: list[Path] = []
        try:
            groups: dict[tuple[str, str, str, str, str], list[ObservationEnvelope]] = {}
            for observation in batch.observations:
                event_date = observation.exchange_event_time[:10]
                key = (observation.observation_kind.value, observation.venue.value, observation.market_type.value, observation.symbol, event_date)
                groups.setdefault(key, []).append(observation)
            for group_index, (key, observations) in enumerate(sorted(groups.items())):
                kind, venue, market_type, symbol, event_date = key
                content_identity = semantic_id("observation-content", [value.to_record() for value in sorted(observations, key=lambda value: value.observation_id)])
                digest = content_identity.split(":", 1)[1]
                relative = (
                    Path("observations")
                    / "schema_v1"
                    / kind
                    / f"venue={safe_partition_value(venue)}"
                    / f"symbol={safe_partition_value(symbol)}"
                    / f"event_date={event_date}"
                    / f"part-{digest[:32]}.parquet"
                ).as_posix()
                final_path = resolve_relative_path(self.root, relative)
                stage_path = stage_root / f"{group_index:04d}.tmp"
                table = observations_to_table(observations, semantic_content_identity=content_identity)
                pq.write_table(
                    table,
                    stage_path,
                    compression="zstd",
                    use_dictionary=False,
                    write_statistics=True,
                    data_page_version="1.0",
                    version="2.6",
                    coerce_timestamps="us",
                    allow_truncated_timestamps=False,
                )
                round_trip = table_to_observations(pq.read_table(stage_path))
                if [value.to_record() for value in round_trip] != [value.to_record() for value in sorted(observations, key=lambda value: (value.available_time, value.exchange_event_time, value.received_time or "", -1 if value.source_sequence is None else value.source_sequence, value.source_event_key, value.observation_id))]:
                    raise DiscoveryValidationError("Parquet round trip changed observation semantics")
                exchanges = [value.exchange_event_time for value in observations]
                available = [value.available_time for value in observations]
                metadata = LandedFile(
                    landing_batch_id=batch.landing_batch_id,
                    relative_path=relative,
                    sha256=_sha256_file(stage_path),
                    byte_size=stage_path.stat().st_size,
                    row_count=len(observations),
                    schema_identity=OBSERVATION_SCHEMA_IDENTITY,
                    semantic_content_identity=content_identity,
                    observation_kind=kind,
                    venues=[venue],
                    symbols=[symbol],
                    market_types=sorted({value.market_type.value for value in observations}),
                    min_exchange_event_time=min(exchanges),
                    max_exchange_event_time=max(exchanges),
                    min_available_time=min(available),
                    max_available_time=max(available),
                    quality_status=batch.quality.status,
                )
                staged.append((stage_path, final_path, metadata))
            if failure_hook is not None:
                failure_hook("after_stage_validation")

            final_files: list[LandedFile] = []
            for stage_path, final_path, metadata in staged:
                final_path.parent.mkdir(parents=True, exist_ok=True)
                if final_path.exists():
                    if final_path.stat().st_size != metadata.byte_size or _sha256_file(final_path) != metadata.sha256:
                        raise DiscoveryValidationError(f"immutable final path already exists with different bytes: {metadata.relative_path}")
                    stage_path.unlink()
                else:
                    os.rename(stage_path, final_path)
                    created_finals.append(final_path)
                final_files.append(metadata)
            if failure_hook is not None:
                failure_hook("after_finalize_before_catalog")
            self.catalog.register_landing(
                batch,
                final_files,
                landed_at_utc=landed_at,
                retransmission_receipts=retransmission_receipts,
                failure_hook=failure_hook,
            )
            completed = self.catalog.load_landing_result(batch.landing_batch_id)
            if completed is None:
                raise DiscoveryValidationError("catalog did not publish the completed landing batch")
            return completed
        except Exception:
            recoverable = getattr(self.catalog, "has_recoverable_landing", lambda _batch_id: False)(
                batch.landing_batch_id
            )
            if not recoverable:
                for path in reversed(created_finals):
                    if path.is_file():
                        path.unlink()
            raise
        finally:
            if stage_root.exists():
                shutil.rmtree(stage_root)
