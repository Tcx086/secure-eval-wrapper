from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pyarrow.parquet as pq
import duckdb

from backtest.discovery.data.identity import resolve_relative_path, safe_partition_value
from backtest.discovery.data.landing import LandedFile, LandingResult
from backtest.discovery.data.models import SourceProvenance, TimingProvenance
from backtest.discovery.data.quality import QualityStatus, QualitySummary
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, IdentityConflictError, utc_datetime, utc_text, validate_semantic_id

from .facts import OptionBboPayload, OptionObservation
from .schema import OPTION_OBSERVATION_SCHEMA_IDENTITY, canonical_option_order, options_to_table, table_to_options


FailureHook = Callable[[str], None]

_KIND_PARTITION = {
    "OPTION_INSTRUMENT": "instrument", "OPTION_BBO": "bbo", "OPTION_TRADE": "trade",
    "OPTION_OPEN_INTEREST": "oi", "OPTION_VOLUME": "volume",
    "SOURCE_REPORTED_OPTION_METRICS": "source_metrics",
    "UNDERLYING_SPOT_REFERENCE": "spot_ref", "INDEX_REFERENCE": "index_ref",
    "MARK_REFERENCE": "mark_ref", "SETTLEMENT_REFERENCE": "settlement_ref",
    "FORWARD_REFERENCE": "forward_ref",
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def analyze_option_observations(observations: Sequence[OptionObservation]) -> tuple[tuple[OptionObservation, ...], QualitySummary]:
    if isinstance(observations, (str, bytes)) or not observations:
        raise DiscoveryValidationError("an option landing batch requires at least one observation")
    if any(not isinstance(value, OptionObservation) for value in observations):
        raise DiscoveryValidationError("option quality analysis accepts normalized option observations only")
    unique: dict[str, OptionObservation] = {}
    duplicate_identical = 0
    for value in observations:
        previous = unique.get(value.source_identity)
        if previous is None:
            unique[value.source_identity] = value
        elif previous.observation_id == value.observation_id:
            duplicate_identical += 1
        else:
            raise IdentityConflictError(f"option source identity {value.source_identity} has conflicting normalized content")
    values = tuple(sorted(unique.values(), key=lambda value: value.observation_id))
    crossed = time_violations = missing_receive = latency_ineligible = 0
    for value in values:
        exchange = utc_datetime(value.exchange_event_time, field="exchange_event_time")
        available = utc_datetime(value.available_time, field="available_time")
        received = None if value.received_time is None else utc_datetime(value.received_time, field="received_time")
        if isinstance(value.payload, OptionBboPayload) and value.payload.bid_price is not None and value.payload.ask_price is not None and value.payload.bid_price > value.payload.ask_price:
            crossed += 1
        if received is None and value.timing_provenance is not TimingProvenance.SYNTHETIC_TEST:
            missing_receive += 1
        if received is not None and received < exchange:
            time_violations += 1
        if available < exchange:
            time_violations += 1
        if value.timing_provenance is TimingProvenance.OBSERVED_LIVE and not value.latency_sensitive_eligible:
            latency_ineligible += 1
    diagnostics = duplicate_identical + crossed + time_violations + missing_receive + latency_ineligible
    summary = QualitySummary(
        rows=len(values), duplicate_identical_events=duplicate_identical,
        crossed_book_snapshots=crossed, time_order_violations=time_violations,
        missing_receive_times=missing_receive, latency_ineligible_observations=latency_ineligible,
        status=QualityStatus.DEGRADED if diagnostics else QualityStatus.HEALTHY,
    )
    return values, summary


@dataclass(frozen=True)
class OptionsLandingBatch:
    observations: Sequence[OptionObservation]
    source_provenance: SourceProvenance | Mapping[str, Any]
    created_at_utc: str
    landing_batch_id: str = ""
    quality: QualitySummary = field(init=False)
    semantic_content_identity: str = field(init=False)

    def __post_init__(self) -> None:
        provenance = self.source_provenance if isinstance(self.source_provenance, SourceProvenance) else SourceProvenance.from_record(self.source_provenance)
        object.__setattr__(self, "source_provenance", provenance)
        object.__setattr__(self, "created_at_utc", utc_text(self.created_at_utc, field="created_at_utc"))
        observations, quality = analyze_option_observations(self.observations)
        if any(value.timing_provenance is not provenance.timing_provenance for value in observations):
            raise DiscoveryValidationError("option batch provenance must match every observation")
        object.__setattr__(self, "observations", observations)
        object.__setattr__(self, "quality", quality)
        content_identity = semantic_id("observation-content", [value.to_record() for value in observations])
        object.__setattr__(self, "semantic_content_identity", content_identity)
        expected = semantic_id("landing-batch", self.semantic_payload())
        if self.landing_batch_id and validate_semantic_id(self.landing_batch_id, prefix="landing-batch", field="landing_batch_id") != expected:
            raise DiscoveryValidationError("option landing batch identity mismatch")
        object.__setattr__(self, "landing_batch_id", expected)

    @property
    def quality_report_id(self) -> str:
        return semantic_id("quality-report", {"schema_version": 1, "landing_batch_id": self.landing_batch_id, "quality": self.quality.to_record()})

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": 1, "schema_identity": OPTION_OBSERVATION_SCHEMA_IDENTITY,
            "semantic_content_identity": self.semantic_content_identity,
            "source_provenance": self.source_provenance.to_record(),
            "observation_ids": [value.observation_id for value in self.observations],
            "quality": self.quality.to_record(),
        }

    def registration_record(self) -> dict[str, Any]:
        exchanges = [value.exchange_event_time for value in self.observations]
        available = [value.available_time for value in self.observations]
        return {
            **self.semantic_payload(), "landing_batch_id": self.landing_batch_id,
            "observation_kinds": sorted({value.observation_kind.value for value in self.observations}),
            "venues": sorted({value.venue.value for value in self.observations}),
            "symbols": sorted({value.symbol for value in self.observations}),
            "market_types": sorted({value.market_type.value for value in self.observations}),
            "row_count": len(self.observations), "min_exchange_event_time": min(exchanges),
            "max_exchange_event_time": max(exchanges), "min_available_time": min(available),
            "max_available_time": max(available),
        }


class OptionsParquetLandingLayer:
    def __init__(self, root: Path, catalog: Any) -> None:
        self.root = Path(root).resolve()
        self.catalog = catalog

    def land(self, batch: OptionsLandingBatch, *, landed_at_utc: str, failure_hook: FailureHook | None = None) -> LandingResult:
        from backtest.discovery.data.node_role import require_factual_write
        require_factual_write(self.root)
        if not isinstance(batch, OptionsLandingBatch):
            raise DiscoveryValidationError("option landing requires a validated OptionsLandingBatch")
        landed_at = utc_text(landed_at_utc, field="landed_at_utc")
        existing = self.catalog.load_landing_result(batch.landing_batch_id)
        if existing is not None:
            if existing.semantic_content_identity != batch.semantic_content_identity:
                raise DiscoveryValidationError("catalog option batch identity has conflicting content")
            return existing
        self.root.mkdir(parents=True, exist_ok=True)
        batch_digest = batch.landing_batch_id.split(":", 1)[1]
        stage_root = resolve_relative_path(self.root, f".staging/{batch_digest[:12]}")
        stage_root.mkdir(parents=True, exist_ok=False)
        staged: list[tuple[Path, Path, LandedFile]] = []
        created_finals: list[Path] = []
        try:
            groups: dict[tuple[str, str, str, str], list[OptionObservation]] = {}
            for value in batch.observations:
                key = (value.observation_kind.value, value.venue.value, value.symbol, value.exchange_event_time[:10])
                groups.setdefault(key, []).append(value)
            for index, (key, observations) in enumerate(sorted(groups.items())):
                kind, venue, symbol, event_date = key
                content_identity = semantic_id("observation-content", [value.to_record() for value in sorted(observations, key=lambda value: value.observation_id)])
                digest = content_identity.split(":", 1)[1]
                relative = (
                    Path("options") / "observations" / "schema_v1"
                    / f"kind={_KIND_PARTITION[kind]}" / f"v={safe_partition_value(venue)}"
                    / f"s={safe_partition_value(symbol)}" / f"d={event_date}"
                    / f"part-{digest[:24]}.parquet"
                ).as_posix()
                final_path = resolve_relative_path(self.root, relative)
                stage_path = stage_root / f"{index:04d}.tmp"
                table = options_to_table(observations, semantic_content_identity=content_identity)
                pq.write_table(table, stage_path, compression="zstd", use_dictionary=False, write_statistics=True, data_page_version="1.0", version="2.6", coerce_timestamps="us", allow_truncated_timestamps=False)
                round_trip = table_to_options(pq.read_table(stage_path))
                if [value.to_record() for value in round_trip] != [value.to_record() for value in sorted(observations, key=canonical_option_order)]:
                    raise DiscoveryValidationError("option Parquet round trip changed normalized semantics")
                exchanges = [value.exchange_event_time for value in observations]
                available = [value.available_time for value in observations]
                metadata = LandedFile(
                    landing_batch_id=batch.landing_batch_id, relative_path=relative,
                    sha256=_sha256_file(stage_path), byte_size=stage_path.stat().st_size,
                    row_count=len(observations), schema_identity=OPTION_OBSERVATION_SCHEMA_IDENTITY,
                    semantic_content_identity=content_identity, observation_kind=kind,
                    venues=[venue], symbols=[symbol], market_types=["OPTION"],
                    min_exchange_event_time=min(exchanges), max_exchange_event_time=max(exchanges),
                    min_available_time=min(available), max_available_time=max(available),
                    quality_status=batch.quality.status,
                )
                staged.append((stage_path, final_path, metadata))
            if failure_hook:
                failure_hook("after_stage_validation")
            final_files: list[LandedFile] = []
            for stage_path, final_path, metadata in staged:
                final_path.parent.mkdir(parents=True, exist_ok=True)
                if final_path.exists():
                    if final_path.stat().st_size != metadata.byte_size or _sha256_file(final_path) != metadata.sha256:
                        raise DiscoveryValidationError(f"immutable option path exists with different bytes: {metadata.relative_path}")
                    stage_path.unlink()
                else:
                    os.rename(stage_path, final_path)
                    created_finals.append(final_path)
                final_files.append(metadata)
            if failure_hook:
                failure_hook("after_finalize_before_catalog")
            self.catalog.register_landing(batch, final_files, landed_at_utc=landed_at, failure_hook=failure_hook)
            completed = self.catalog.load_landing_result(batch.landing_batch_id)
            if completed is None:
                raise DiscoveryValidationError("catalog did not publish the option landing batch")
            return completed
        except Exception:
            for path in reversed(created_finals):
                if path.is_file():
                    path.unlink()
            raise
        finally:
            if stage_root.exists():
                shutil.rmtree(stage_root)


def verify_option_landed_file(file: LandedFile, *, landing_root: Path) -> tuple[OptionObservation, ...]:
    path = resolve_relative_path(landing_root, file.relative_path)
    if not path.is_file() or path.stat().st_size != file.byte_size or _sha256_file(path) != file.sha256:
        raise DiscoveryValidationError(f"frozen option dataset bytes mismatch: {file.relative_path}")
    parquet = pq.ParquetFile(path)
    metadata = parquet.schema_arrow.metadata or {}
    schema_identity = metadata.get(b"d2.schema_identity", b"").decode("ascii", errors="ignore")
    content_identity = metadata.get(b"d2.semantic_content_identity", b"").decode("ascii", errors="ignore")
    if schema_identity != OPTION_OBSERVATION_SCHEMA_IDENTITY or schema_identity != file.schema_identity:
        raise DiscoveryValidationError(f"frozen option schema identity mismatch: {file.relative_path}")
    if content_identity != file.semantic_content_identity:
        raise DiscoveryValidationError(f"frozen option content identity mismatch: {file.relative_path}")
    observations = table_to_options(parquet.read())
    if len(observations) != file.row_count:
        raise DiscoveryValidationError(f"frozen option row count mismatch: {file.relative_path}")
    actual_content = semantic_id("observation-content", [value.to_record() for value in sorted(observations, key=lambda value: value.observation_id)])
    if actual_content != file.semantic_content_identity:
        raise DiscoveryValidationError(f"frozen option normalized semantics mismatch: {file.relative_path}")
    if {value.observation_kind.value for value in observations} != {file.observation_kind}:
        raise DiscoveryValidationError(f"frozen option observation kind mismatch: {file.relative_path}")
    exchanges = [value.exchange_event_time for value in observations]
    available = [value.available_time for value in observations]
    if (min(exchanges), max(exchanges), min(available), max(available)) != (
        file.min_exchange_event_time, file.max_exchange_event_time,
        file.min_available_time, file.max_available_time,
    ):
        raise DiscoveryValidationError(f"frozen option time bounds mismatch: {file.relative_path}")
    if (
        tuple(sorted({value.venue.value for value in observations})) != file.venues
        or tuple(sorted({value.symbol for value in observations})) != file.symbols
        or tuple(sorted({value.market_type.value for value in observations})) != file.market_types
    ):
        raise DiscoveryValidationError(f"frozen option coverage mismatch: {file.relative_path}")
    return observations


def publish_option_analytical_views(*, catalog_path: Path, landing_root: Path) -> None:
    """Publish operational views; frozen research still uses an explicit snapshot file set."""

    catalog_file = Path(catalog_path).resolve()
    root = Path(landing_root).resolve()
    parquet_glob = (root / "options" / "observations" / "schema_v1" / "**" / "*.parquet").as_posix()
    escaped = parquet_glob.replace("'", "''")
    try:
        with duckdb.connect(str(catalog_file)) as connection:
            connection.execute(
                f"""
                CREATE OR REPLACE VIEW option_observation_files AS
                    SELECT * FROM dataset_files
                    WHERE schema_identity = '{OPTION_OBSERVATION_SCHEMA_IDENTITY}';
                CREATE OR REPLACE VIEW option_snapshot_files AS
                    SELECT sf.dataset_snapshot_id, sf.file_ordinal, f.*
                    FROM snapshot_files sf
                    JOIN option_observation_files f ON f.file_id = sf.file_id;
                CREATE OR REPLACE VIEW option_factual_observations AS
                    SELECT * FROM read_parquet(
                        '{escaped}', union_by_name = true, filename = true
                    );
                """
            )
    except Exception as exc:
        raise DiscoveryValidationError("could not publish DuckDB option analytical views") from exc
