from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

import pyarrow as pa
import pyarrow.parquet as pq
from .capture_paths import raw_relative

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, require_text, utc_text

from .identity import resolve_relative_path
from .models import ObservationEnvelope, SourceProvenance, TradePayload, Venue
from .schema import observations_to_table, table_to_observations

if TYPE_CHECKING:
    from .landing import FailureHook, LandingResult


SPOOL_SCHEMA_VERSION = "discovery-runtime-normalized-spool-batch-v1"
EVENT_SCHEMA_VERSION = "workstation-normalized-public-trade-v1"
SOURCE_FACT_SCHEMA_VERSION = "workstation-source-fact-v2"
AVAILABILITY_RULE = "WORKSTATION_POST_NORMALIZATION_CONTINUOUS_FEED_V1"
MAX_SPOOL_BYTES = 64 * 1024 * 1024
MAX_SPOOL_ROWS = 100_000

_BATCH_FIELDS = frozenset(
    {
        "schema_version",
        "batch_id",
        "created_at_utc",
        "runtime_instance_id",
        "producer_release_identity",
        "runtime_release_identity",
        "row_count",
        "source_coverage",
        "records",
    }
)
_EVENT_REQUIRED = frozenset(
    {
        "schema_version",
        "venue",
        "market_type",
        "symbol",
        "instrument_id",
        "source",
        "source_channel",
        "source_event_key",
        "exchange_event_time",
        "received_time",
        "available_time",
        "timing_provenance",
        "side",
        "price",
        "size",
    }
)
_EVENT_OPTIONAL = frozenset({"source_sequence", "source_ordinal", "producer_release_identity"})
_FACT_COMMON = frozenset({
    "schema_version", "source_family", "venue", "symbol", "instrument_id", "source",
    "source_channel", "source_event_key", "received_time", "available_time",
})
_FACT_FIELDS = {
    "option_trade": frozenset({"native_event_time", "underlying", "expiry_time", "strike", "option_type", "price", "amount", "direction", "trade_id", "trade_sequence"}),
    "option_instrument": frozenset({"snapshot_id", "native_event_time", "underlying", "expiry_time", "strike", "option_type", "creation_time", "active", "instrument_state", "settlement_period", "settlement_currency"}),
    "option_state": frozenset({"snapshot_id", "underlying", "expiry_time", "strike", "option_type", "open_interest", "mark_iv", "instrument_state", "mark_price", "underlying_price", "underlying_index"}),
    "market_state": frozenset({"snapshot_id", "funding", "open_interest", "premium", "mark_price", "oracle_price", "mark_oracle_spread"}),
}
_FACT_REQUIRED = {
    "option_trade": _FACT_FIELDS["option_trade"] - {"trade_sequence"},
    "option_instrument": frozenset({"underlying", "expiry_time", "strike", "option_type", "instrument_state"}),
    "option_state": _FACT_FIELDS["option_state"],
    "market_state": _FACT_FIELDS["market_state"],
}
_VENUE_MAP = {
    "binance": Venue.BINANCE.value,
    "hyperliquid": Venue.HYPERLIQUID.value,
    "okx": Venue.OKX.value,
    "bybit": Venue.BYBIT.value,
    "bitget": Venue.BITGET.value,
    "deribit": Venue.DERIBIT.value,
}
_MARKET_TYPE_MAP = {"perp": "PERPETUAL", "spot": "SPOT"}


@dataclass(frozen=True)
class ValidatedContinuousSpool:
    document: Mapping[str, Any]
    observations: tuple[ObservationEnvelope | Mapping[str, Any], ...]
    sources: tuple[str, ...]
    source_sha256: str
    source_size: int

    @property
    def batch_id(self) -> str:
        return str(self.document["batch_id"])


def read_continuous_spool(path: Path) -> ValidatedContinuousSpool:
    source = Path(path).resolve()
    if source.suffix == ".tmp" or source.name.endswith(".tmp"):
        raise DiscoveryValidationError("temporary spool files are never authoritative")
    if not source.is_file():
        raise DiscoveryValidationError("spool batch does not exist")
    size = source.stat().st_size
    if size <= 0 or size > MAX_SPOOL_BYTES:
        raise DiscoveryValidationError("spool batch size is outside the frozen consumer bound")
    raw = source.read_bytes()
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DiscoveryValidationError("spool batch must be one UTF-8 JSON document") from exc
    if not isinstance(document, Mapping) or set(document) != _BATCH_FIELDS:
        raise DiscoveryValidationError("spool batch has unknown or missing fields")
    if document["schema_version"] != SPOOL_SCHEMA_VERSION:
        raise DiscoveryValidationError("unsupported continuous spool schema")
    for field in ("runtime_instance_id", "producer_release_identity", "runtime_release_identity"):
        require_text(document[field], field=field)
    utc_text(document["created_at_utc"], field="created_at_utc")
    records = document["records"]
    if isinstance(records, (str, bytes)) or not isinstance(records, Sequence) or not records:
        raise DiscoveryValidationError("spool records must be a non-empty array")
    if len(records) > MAX_SPOOL_ROWS or document["row_count"] != len(records):
        raise DiscoveryValidationError("spool row_count is invalid")
    records_json = _raw_json_member(raw, "records")
    semantic_payload = {
        "schema_version": SPOOL_SCHEMA_VERSION,
        "producer_release_identity": document["producer_release_identity"],
        "runtime_release_identity": document["runtime_release_identity"],
        "row_count": len(records),
        "records_sha256": hashlib.sha256(records_json).hexdigest(),
    }
    batch_id = require_text(document["batch_id"], field="batch_id")
    if re.fullmatch(r"spool-batch:[0-9a-f]{32}|spool-batch:[0-9a-f]{64}", batch_id) is None:
        raise DiscoveryValidationError("spool batch_id is invalid")
    if len(batch_id.rsplit(":", 1)[1]) == 64 and batch_id != semantic_id("spool-batch", semantic_payload):
        raise DiscoveryValidationError("content-addressed spool batch_id does not match canonical content")
    observations = tuple(
        _validated_record(record, index)
        for index, record in enumerate(records)
    )
    sources = tuple(str(record["source"]) for record in records)
    actual_coverage = sorted(
        {
            _record_lane(record)
            for record in records
        }
    )
    if document["source_coverage"] != actual_coverage:
        raise DiscoveryValidationError("spool source_coverage does not match records")
    return ValidatedContinuousSpool(
        document=document,
        observations=observations,
        sources=sources,
        source_sha256=hashlib.sha256(raw).hexdigest(),
        source_size=size,
    )


def capture_continuous_spool(
    spool: ValidatedContinuousSpool,
    *,
    landing_root: Path,
) -> dict[str, Any]:
    """Persist every validated reception to raw Parquet without global identity state."""
    from .node_role import require_factual_write
    require_factual_write(landing_root)
    root = Path(landing_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    batch_digest = spool.batch_id.rsplit(":", 1)[1]
    stage_root = resolve_relative_path(root, f".staging/{batch_digest}")
    if stage_root.exists():
        shutil.rmtree(stage_root)
    stage_root.mkdir(parents=True)
    files: list[dict[str, Any]] = []
    rows_by_lane: dict[str, int] = {}
    watermarks_by_lane: dict[str, dict[str, str]] = {}
    groups: dict[tuple[str, str, str, str, str], list[int]] = {}
    for ordinal, observation in enumerate(spool.observations):
        if isinstance(observation, ObservationEnvelope):
            key = ("TRADE", observation.venue.value, observation.market_type.value, observation.symbol, observation.exchange_event_time[:10])
        else:
            key = (str(observation["source_family"]).upper(), str(observation["venue"]).upper(), "OPTION" if observation["venue"] == "deribit" else "STATE", str(observation["symbol"]), str(observation["available_time"])[:10])
        groups.setdefault(key, []).append(ordinal)
    try:
        for index, (key, ordinals) in enumerate(sorted(groups.items())):
            family, venue, market_type, symbol, event_date = key
            if family != "TRADE":
                records = sorted((spool.observations[ordinal] for ordinal in ordinals), key=lambda value: (str(value["available_time"]), str(value["received_time"]), str(value["source_event_key"])))
                relative = raw_relative(family, venue.lower(), market_type.lower(), symbol, event_date, batch_digest, index)
                final_path = resolve_relative_path(root, relative)
                stage_path = stage_root / f"{index:04d}.tmp"
                table = _source_facts_to_table(records, family.lower())
                pq.write_table(table, stage_path, compression="zstd", use_dictionary=False, write_statistics=True, data_page_version="1.0", version="2.6", coerce_timestamps="us", allow_truncated_timestamps=False)
                with stage_path.open("r+b") as handle:
                    handle.flush(); os.fsync(handle.fileno())
                digest = _sha256_file(stage_path); byte_size = stage_path.stat().st_size
                final_path.parent.mkdir(parents=True, exist_ok=True)
                if final_path.exists():
                    if final_path.stat().st_size != byte_size or _sha256_file(final_path) != digest:
                        raise DiscoveryValidationError(f"raw capture path has different bytes: {relative}")
                    stage_path.unlink()
                else:
                    os.replace(stage_path, final_path)
                captured = pq.ParquetFile(final_path).read()
                _verify_source_table(captured, family.lower())
                available = [str(value["available_time"]) for value in records]
                native = [str(value["native_event_time"]) for value in records if value.get("native_event_time") is not None]
                market = market_type.lower(); lane = f"{venue.lower()}|{market}|{symbol}|{family}"
                files.append({"relative_path": relative, "sha256": digest, "byte_size": byte_size, "row_count": len(records), "venue": venue.lower(), "market_type": market, "symbol": symbol, "observation_kind": family, "min_exchange_event_time": min(native) if native else None, "max_exchange_event_time": max(native) if native else None, "min_available_time": min(available), "max_available_time": max(available)})
                rows_by_lane[lane] = rows_by_lane.get(lane, 0) + len(records)
                watermark = watermarks_by_lane.setdefault(lane, {"min_available_time": min(available), "max_available_time": max(available)})
                watermark["min_available_time"] = min(watermark["min_available_time"], min(available)); watermark["max_available_time"] = max(watermark["max_available_time"], max(available))
                if native:
                    watermark["max_exchange_event_time"] = max(watermark.get("max_exchange_event_time", native[0]), max(native))
                continue
            paired = sorted(
                ((spool.observations[ordinal], spool.sources[ordinal]) for ordinal in ordinals),
                key=lambda value: (
                    value[0].available_time,
                    value[0].exchange_event_time,
                    value[0].received_time or "",
                    -1 if value[0].source_sequence is None else value[0].source_sequence,
                    value[0].source_event_key,
                    value[0].observation_id,
                ),
            )
            observations = [value[0] for value in paired]
            sources = [value[1] for value in paired]
            has_recovery = any(source != "websocket" for source in sources)
            market = "perp" if market_type == "PERPETUAL" else market_type.lower()
            lane = f"{venue.lower()}|{market}|{symbol}|TRADE"
            relative = raw_relative("TRADE", venue.lower(), market, symbol, event_date, batch_digest, index)
            final_path = resolve_relative_path(root, relative)
            stage_path = stage_root / f"{index:04d}.tmp"
            table = observations_to_table(observations)
            if str(spool.document["runtime_instance_id"]).startswith("trades:"):
                table = table.replace_schema_metadata({
                    **(table.schema.metadata or {}),
                    b"d2.producer_release_identity": str(spool.document["producer_release_identity"]).encode("utf-8"),
                    b"d2.runtime_release_identity": str(spool.document["runtime_release_identity"]).encode("utf-8"),
                    b"d2.source": b"mixed" if has_recovery else b"websocket",
                })
            if has_recovery:
                table = table.replace_schema_metadata({
                    **(table.schema.metadata or {}),
                    b"d2.raw_capture_provenance": b"source",
                }).append_column("source", pa.array(sources, type=pa.string()))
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
            with stage_path.open("r+b") as handle:
                handle.flush()
                os.fsync(handle.fileno())
            digest = _sha256_file(stage_path)
            byte_size = stage_path.stat().st_size
            final_path.parent.mkdir(parents=True, exist_ok=True)
            if final_path.exists():
                if final_path.stat().st_size != byte_size or _sha256_file(final_path) != digest:
                    raise DiscoveryValidationError(f"raw capture path has different bytes: {relative}")
                stage_path.unlink()
            else:
                os.replace(stage_path, final_path)
            captured = pq.ParquetFile(final_path).read()
            round_trip = table_to_observations(captured.select([name for name in captured.column_names if name != "source"]))
            if [value.to_record() for value in round_trip] != [value.to_record() for value in observations] or (has_recovery and captured.column("source").to_pylist() != sources):
                raise DiscoveryValidationError("raw Parquet round trip changed captured facts")
            exchanges = [value.exchange_event_time for value in observations]
            available = [value.available_time for value in observations]
            files.append(
                {
                    "relative_path": relative,
                    "sha256": digest,
                    "byte_size": byte_size,
                    "row_count": len(observations),
                    "venue": venue.lower(),
                    "market_type": market,
                    "symbol": symbol,
                    "observation_kind": "TRADE",
                    "min_exchange_event_time": min(exchanges),
                    "max_exchange_event_time": max(exchanges),
                    "min_available_time": min(available),
                    "max_available_time": max(available),
                }
            )
            rows_by_lane[lane] = rows_by_lane.get(lane, 0) + len(observations)
            watermark = watermarks_by_lane.get(lane)
            if watermark is None:
                watermarks_by_lane[lane] = {
                    "min_available_time": min(available),
                    "max_available_time": max(available),
                    "max_exchange_event_time": max(exchanges),
                }
            else:
                watermark["min_available_time"] = min(watermark["min_available_time"], min(available))
                watermark["max_available_time"] = max(watermark["max_available_time"], max(available))
                watermark["max_exchange_event_time"] = max(watermark["max_exchange_event_time"], max(exchanges))
        return {
            "schema_version": "raw-capture-landing-output-v1",
            "spool_batch_id": spool.batch_id,
            "spool_sha256": spool.source_sha256,
            "rows_written": len(spool.observations),
            "rows_by_lane": dict(sorted(rows_by_lane.items())),
            "watermarks_by_lane": dict(sorted(watermarks_by_lane.items())),
            "files": files,
        }
    finally:
        if stage_root.exists():
            shutil.rmtree(stage_root)


def verify_capture_files(landing_root: Path, relative_paths: Sequence[str]) -> dict[str, int]:
    rows = 0
    for relative in relative_paths:
        path = resolve_relative_path(Path(landing_root).resolve(), relative)
        captured = pq.ParquetFile(path).read()
        family = (captured.schema.metadata or {}).get(b"d2.source_family")
        if family is not None:
            _verify_source_table(captured, family.decode("ascii"))
            rows += captured.num_rows
            continue
        if (captured.schema.metadata or {}).get(b"d2.raw_capture_provenance") == b"source":
            sources = captured.column("source").to_pylist()
            if any(value not in {"websocket", "rest"} for value in sources):
                raise DiscoveryValidationError("raw Parquet source provenance is invalid")
            captured = captured.select([name for name in captured.column_names if name != "source"])
        rows += len(table_to_observations(captured))
    return {"verified_files": len(relative_paths), "verified_rows": rows}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _raw_json_member(raw: bytes, name: str) -> bytes:
    """Return one canonical JSON member value without reserializing its numbers."""

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DiscoveryValidationError("spool batch must be UTF-8") from exc
    marker = json.dumps(name, ensure_ascii=False) + ":"
    marker_at = text.find(marker)
    if marker_at < 0:
        raise DiscoveryValidationError(f"spool batch is missing {name}")
    start = marker_at + len(marker)
    if start >= len(text) or text[start] not in "[{":
        raise DiscoveryValidationError(f"spool batch {name} must be a JSON container")
    opening = text[start]
    closing = "]" if opening == "[" else "}"
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        character = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == opening:
            depth += 1
        elif character == closing:
            depth -= 1
            if depth == 0:
                return text[start:index + 1].encode("utf-8")
    raise DiscoveryValidationError(f"spool batch {name} is not terminated")


def land_continuous_spool(
    spool: ValidatedContinuousSpool,
    *,
    landing_root: Path,
    catalog_path: Path,
    landed_at_utc: str,
) -> LandingResult:
    from .catalog import LandingCatalog

    return _land_continuous_spool(
        spool,
        landing_root=landing_root,
        catalog=LandingCatalog(Path(catalog_path)),
        landed_at_utc=landed_at_utc,
    )


def land_continuous_spool_v2(
    spool: ValidatedContinuousSpool,
    *,
    landing_root: Path,
    catalog_root: Path,
    landed_at_utc: str,
    identity_partitions: int = 16,
    failure_hook: FailureHook | None = None,
) -> LandingResult:
    from .sharded_catalog import ShardedLandingCatalog

    catalog = ShardedLandingCatalog(
        Path(catalog_root),
        landing_root=landing_root,
        identity_partitions=identity_partitions,
    )
    catalog.recover()
    result = _land_continuous_spool(
        spool,
        landing_root=landing_root,
        catalog=catalog,
        landed_at_utc=landed_at_utc,
        failure_hook=failure_hook,
    )
    if result.files and catalog.journal_state(result.landing_batch_id) != "COMMITTED":
        raise DiscoveryValidationError("Storage-v2 landing did not reach final COMMITTED state")
    return result


def _land_continuous_spool(
    spool: ValidatedContinuousSpool,
    *,
    landing_root: Path,
    catalog: Any,
    landed_at_utc: str,
    failure_hook: FailureHook | None = None,
) -> LandingResult:
    from .landing import LandingBatch, LandingResult, ParquetLandingLayer
    from .quality import QualityStatus, QualitySummary

    provenance = SourceProvenance(
        timing_provenance="OBSERVED_LIVE",
        source_name="WORKSTATION_NORMALIZED_PUBLIC_FEED",
        source_version=EVENT_SCHEMA_VERSION,
        acquisition_reference=f"{spool.batch_id}|sha256:{spool.source_sha256}",
        producer_identity=(
            f"{spool.document['producer_release_identity']}|"
            f"{spool.document['runtime_release_identity']}"
        ),
    )
    requested_batch = LandingBatch(
        observations=spool.observations,
        source_provenance=provenance,
        created_at_utc=spool.document["created_at_utc"],
    )
    existing_requested = catalog.load_landing_result(requested_batch.landing_batch_id)
    if existing_requested is not None:
        return existing_requested
    unique_observations = requested_batch.observations
    classifications = catalog.classify_existing_receptions(unique_observations)
    new_source_identities = {
        observation.source_identity
        for observation, classification in zip(unique_observations, classifications, strict=True)
        if classification is None
    }
    new_observations = [
        observation
        for observation, classification in zip(unique_observations, classifications, strict=True)
        if classification is None
    ]
    catalog_retransmissions = [
        (
            observation,
            classification,
        )
        for observation, classification in zip(unique_observations, classifications, strict=True)
        if classification is not None
    ]
    observations_by_id = {
        observation.observation_id: observation for observation in spool.observations
    }
    intra_batch_retransmissions = [
        (
            observations_by_id[str(audit["retransmission_receipt"]["observation_id"])],
            str(audit["classification"]),
        )
        for audit in requested_batch.retransmission_audit
        if audit["source_identity"] in new_source_identities
    ]

    reused_requested_batch = False
    if new_observations:
        reused_requested_batch = len(new_observations) == len(unique_observations)
        batch = requested_batch if reused_requested_batch else LandingBatch(
            observations=new_observations,
            source_provenance=provenance,
            created_at_utc=spool.document["created_at_utc"],
        )
        landed = ParquetLandingLayer(Path(landing_root), catalog).land(
            batch,
            landed_at_utc=landed_at_utc,
            retransmission_receipts=[*catalog_retransmissions, *intra_batch_retransmissions],
            failure_hook=failure_hook,
        )
        landing_batch_id = landed.landing_batch_id
        receipt_ids = landed.receipt_audit_ids
    else:
        landing_batch_id = semantic_id(
            "receipt-only-landing",
            {
                "spool_batch_id": spool.batch_id,
                "source_identities": sorted(value.source_identity for value, _ in catalog_retransmissions),
            },
        )
        landed = LandingResult(
            landing_batch_id,
            semantic_id("observation-content", []),
            (),
            QualitySummary(rows=0, status=QualityStatus.HEALTHY),
        )
        receipt_ids = catalog.register_retransmission_receipts(
            [*catalog_retransmissions, *intra_batch_retransmissions],
            landing_batch_id=landing_batch_id,
            acquisition_reference=f"{spool.batch_id}|sha256:{spool.source_sha256}",
            producer_identity=provenance.producer_identity,
        )
    audited_receptions = [*catalog_retransmissions, *intra_batch_retransmissions]
    extra_quality_receptions = catalog_retransmissions if reused_requested_batch else audited_receptions
    retransmission_events = sum(
        classification == "RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE"
        for _, classification in extra_quality_receptions
    )
    duplicate_events = sum(
        classification == "DUPLICATE_IDENTICAL_RECEPTION"
        for _, classification in extra_quality_receptions
    )
    retransmissions_by_lane = dict(landed.retransmission_counts_by_lane)
    duplicates_by_lane = dict(landed.duplicate_identical_counts_by_lane)
    for observation, classification in extra_quality_receptions:
        lane = _runtime_lane(observation)
        if classification == "RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE":
            retransmissions_by_lane[lane] = retransmissions_by_lane.get(lane, 0) + 1
        elif classification == "DUPLICATE_IDENTICAL_RECEPTION":
            duplicates_by_lane[lane] = duplicates_by_lane.get(lane, 0) + 1
    quality_record = landed.quality.to_record(include_status=False)
    quality_record["retransmission_events"] = int(quality_record["retransmission_events"]) + retransmission_events
    quality_record["duplicate_identical_events"] = int(quality_record["duplicate_identical_events"]) + duplicate_events
    quality = QualitySummary(
        **quality_record,
        status=QualityStatus.DEGRADED if sum(
            value
            for name, value in quality_record.items()
            if name not in {"rows", "exchange_clock_ahead_events", "retransmission_events"}
        ) else QualityStatus.HEALTHY,
    )
    return LandingResult(
        landed.landing_batch_id,
        landed.semantic_content_identity,
        landed.files,
        quality,
        receipt_ids,
        landed.authoritative_observation_ids,
        landed.authoritative_rows_by_lane,
        landed.authoritative_watermarks_by_lane,
        dict(sorted(retransmissions_by_lane.items())),
        dict(sorted(duplicates_by_lane.items())),
    )


def _runtime_lane(observation: ObservationEnvelope) -> str:
    symbol = "".join(
        character for character in observation.symbol.upper() if character.isalnum()
    )
    market = "perp" if observation.market_type.value == "PERPETUAL" else observation.market_type.value.lower()
    return f"{observation.venue.value.lower()}|{market}|{symbol}|{observation.observation_kind.value}"


def _validated_record(record: Any, ordinal: int) -> ObservationEnvelope | Mapping[str, Any]:
    if isinstance(record, Mapping) and record.get("schema_version") == SOURCE_FACT_SCHEMA_VERSION:
        return _source_fact(record, ordinal)
    return _observation(record, ordinal)


def _record_lane(record: Any) -> str:
    if record.get("schema_version") == EVENT_SCHEMA_VERSION:
        return f"{record['venue']}|{record['market_type']}|{record['symbol']}|TRADE"
    market = "option" if record["venue"] == "deribit" else "state"
    return f"{record['venue']}|{market}|{record['symbol']}|{str(record['source_family']).upper()}"


def _source_fact(record: Mapping[str, Any], ordinal: int) -> Mapping[str, Any]:
    family = record.get("source_family")
    allowed = _FACT_FIELDS.get(family)
    if allowed is None or not (_FACT_COMMON | _FACT_REQUIRED[family]).issubset(record) or not set(record).issubset(_FACT_COMMON | allowed):
        raise DiscoveryValidationError(f"records[{ordinal}] has invalid source-family fields")
    if record["venue"] not in {"deribit", "hyperliquid"} or record["symbol"] not in {"BTC", "ETH"} or record["source"] not in {"websocket", "rest"}:
        raise DiscoveryValidationError(f"records[{ordinal}] has invalid source-family envelope")
    if (family == "market_state") != (record["venue"] == "hyperliquid"):
        raise DiscoveryValidationError(f"records[{ordinal}] has mismatched source family and venue")
    received = utc_text(record["received_time"], field="received_time")
    available = utc_text(record["available_time"], field="available_time")
    if datetime.fromisoformat(available.replace("Z", "+00:00")) < datetime.fromisoformat(received.replace("Z", "+00:00")):
        raise DiscoveryValidationError("available_time must not precede received_time")
    for field in ("instrument_id", "source_channel", "source_event_key"):
        require_text(record[field], field=field)
    for field in ("native_event_time", "expiry_time", "creation_time"):
        if record.get(field) is not None:
            utc_text(record[field], field=field)
    quantitative = {"strike", "price", "amount", "open_interest", "mark_iv", "mark_price", "underlying_price", "funding", "premium", "oracle_price", "mark_oracle_spread"}
    for field in quantitative & set(record):
        value = record[field]
        if value is not None and (type(value) not in {int, float} or not float(value) == float(value)):
            raise DiscoveryValidationError(f"records[{ordinal}].{field} must be numeric")
    return dict(record)


def _source_facts_to_table(records: Sequence[Mapping[str, Any]], family: str) -> pa.Table:
    fields = sorted(_FACT_COMMON | _FACT_FIELDS[family])
    timestamp_fields = {"received_time", "available_time", "native_event_time", "expiry_time", "creation_time"}
    integer_fields = {"trade_sequence"}; float_fields = {"strike", "price", "amount", "open_interest", "mark_iv", "mark_price", "underlying_price", "funding", "premium", "oracle_price", "mark_oracle_spread"}; boolean_fields = {"active"}
    schema_fields = []
    for field in fields:
        kind = pa.timestamp("us", tz="UTC") if field in timestamp_fields else pa.int64() if field in integer_fields else pa.float64() if field in float_fields else pa.bool_() if field in boolean_fields else pa.string()
        schema_fields.append(pa.field(field, kind, nullable=field not in _FACT_COMMON))
    schema = pa.schema(schema_fields, metadata={b"d2.source_family": family.encode("ascii"), b"d2.timestamp_precision": b"microsecond"})
    rows = []
    for record in records:
        row = dict(record)
        for field in timestamp_fields & set(row):
            if row[field] is not None:
                row[field] = datetime.fromisoformat(str(row[field]).replace("Z", "+00:00"))
        rows.append(row)
    return pa.Table.from_pylist(rows, schema=schema)


def _verify_source_table(table: pa.Table, family: str) -> None:
    if family not in _FACT_FIELDS or table.num_rows <= 0:
        raise DiscoveryValidationError("raw source-family Parquet is invalid")
    for row in table.select(["received_time", "available_time"]).to_pylist():
        if row["available_time"] < row["received_time"]:
            raise DiscoveryValidationError("source-family Parquet violates causal timing")


def _observation(record: Any, ordinal: int) -> ObservationEnvelope:
    if not isinstance(record, Mapping):
        raise DiscoveryValidationError(f"records[{ordinal}] must be an object")
    keys = set(record)
    if not _EVENT_REQUIRED.issubset(keys) or not keys.issubset(_EVENT_REQUIRED | _EVENT_OPTIONAL):
        raise DiscoveryValidationError(f"records[{ordinal}] has unknown or missing fields")
    if record["schema_version"] != EVENT_SCHEMA_VERSION:
        raise DiscoveryValidationError(f"records[{ordinal}] has unsupported schema_version")
    venue = record["venue"]
    if venue not in _VENUE_MAP:
        raise DiscoveryValidationError(f"records[{ordinal}] has unsupported venue")
    market_type = _MARKET_TYPE_MAP.get(record["market_type"]) if isinstance(record["market_type"], str) else None
    if market_type is None or record["source"] not in {"websocket", "rest"}:
        raise DiscoveryValidationError(f"records[{ordinal}] is not a supported public market fact")
    if record["timing_provenance"] != "OBSERVED_LIVE":
        raise DiscoveryValidationError(f"records[{ordinal}] has invalid timing provenance")
    sequence = record.get("source_sequence")
    source_ordinal = record.get("source_ordinal")
    for field, value in (("source_sequence", sequence), ("source_ordinal", source_ordinal)):
        if value is not None and (type(value) is not int or value < 0):
            raise DiscoveryValidationError(f"records[{ordinal}].{field} must be a non-negative integer")
    side = record["side"]
    if side not in {"buy", "sell"}:
        raise DiscoveryValidationError(f"records[{ordinal}] has invalid side")
    return ObservationEnvelope(
        schema_version=1,
        observation_kind="TRADE",
        venue=_VENUE_MAP[venue],
        market_type=market_type,
        symbol=record["symbol"],
        instrument_id=record["instrument_id"],
        source_channel=record["source_channel"],
        source_event_key=record["source_event_key"],
        source_sequence=sequence,
        source_ordinal=source_ordinal,
        exchange_event_time=record["exchange_event_time"],
        received_time=record["received_time"],
        available_time=record["available_time"],
        timing_provenance="OBSERVED_LIVE",
        latency_sensitive_eligible=True,
        availability_rule=AVAILABILITY_RULE,
        payload=TradePayload(
            price=record["price"],
            size=record["size"],
            aggressor_side=side.upper(),
            trade_id=record["source_event_key"],
        ),
    )


def main(argv: Sequence[str] | None = None, *, stdout: TextIO = sys.stdout, stderr: TextIO = sys.stderr) -> int:
    parser = argparse.ArgumentParser(description="F0 strict continuous trade spool bridge")
    sub = parser.add_subparsers(dest="command", required=True)
    capture = sub.add_parser("capture")
    capture.add_argument("--input", type=Path, required=True)
    capture.add_argument("--landing-root", type=Path, required=True)
    verify_capture = sub.add_parser("verify-capture-files")
    verify_capture.add_argument("--relative-path", action="append", required=True)
    verify_capture.add_argument("--landing-root", type=Path, required=True)
    land = sub.add_parser("land")
    land.add_argument("--input", type=Path, required=True)
    land.add_argument("--landing-root", type=Path, required=True)
    land.add_argument("--catalog", type=Path, required=True)
    land.add_argument("--catalog-layout", choices=("monolithic", "sharded_v2"), default="monolithic")
    land.add_argument("--landed-at-utc", required=True)
    freeze = sub.add_parser("freeze")
    freeze.add_argument("--request", type=Path, required=True)
    freeze.add_argument("--landing-root", type=Path, required=True)
    freeze.add_argument("--catalog", type=Path, required=True)
    verify = sub.add_parser("verify")
    verify.add_argument("--snapshot", type=Path, required=True)
    verify.add_argument("--landing-root", type=Path, required=True)
    verify.add_argument("--catalog", type=Path, required=True)
    verify_files = sub.add_parser("verify-files")
    verify_files.add_argument("--file-id", action="append", required=True)
    verify_files.add_argument("--landing-root", type=Path, required=True)
    verify_files.add_argument("--catalog", type=Path, required=True)
    verify_files.add_argument("--catalog-layout", choices=("monolithic", "sharded_v2"), default="monolithic")
    monitor = sub.add_parser("monitor-observations")
    monitor.add_argument("--snapshot", type=Path, action="append", required=True)
    monitor.add_argument("--landing-root", type=Path, required=True)
    monitor.add_argument("--catalog", type=Path, required=True)
    evidence = sub.add_parser("monitor-evidence")
    evidence.add_argument("--snapshot", type=Path, action="append", required=True)
    evidence.add_argument("--landing-root", type=Path, required=True)
    evidence.add_argument("--catalog", type=Path, required=True)
    evidence.add_argument("--cutoff-time", required=True)
    evidence.add_argument("--prior-processed-watermark")
    evidence.add_argument("--minimum-samples", type=int, required=True)
    evidence.add_argument("--bootstrap-iterations", type=int, default=2_000)
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            output = capture_continuous_spool(
                read_continuous_spool(args.input), landing_root=args.landing_root
            )
        elif args.command == "verify-capture-files":
            output = verify_capture_files(args.landing_root, args.relative_path)
        elif args.command == "land":
            from .catalog import LandingCatalog

            spool = read_continuous_spool(args.input)
            if args.catalog_layout == "sharded_v2":
                result = land_continuous_spool_v2(
                    spool,
                    landing_root=args.landing_root,
                    catalog_root=args.catalog,
                    landed_at_utc=args.landed_at_utc,
                )
                from .sharded_catalog import ShardedLandingCatalog

                catalog = ShardedLandingCatalog(args.catalog, landing_root=args.landing_root)
            else:
                result = land_continuous_spool(
                    spool,
                    landing_root=args.landing_root,
                    catalog_path=args.catalog,
                    landed_at_utc=args.landed_at_utc,
                )
                catalog = LandingCatalog(args.catalog)
            if result.files:
                quality_report_id, _ = catalog.quality_report_for_batch(result.landing_batch_id)
            else:
                quality_report_id = semantic_id(
                    "quality-report",
                    {
                        "landing_batch_id": result.landing_batch_id,
                        "quality": result.quality.to_record(),
                        "receipt_audit_ids": list(result.receipt_audit_ids),
                    },
                )
            file_records = [file.to_record() for file in result.files]
            authoritative_acceptance = {
                "spool_batch_id": spool.batch_id,
                "authoritative_observation_ids": list(result.authoritative_observation_ids),
                "authoritative_rows_by_lane": dict(result.authoritative_rows_by_lane),
                "authoritative_watermarks_by_lane": {
                    lane: dict(value)
                    for lane, value in result.authoritative_watermarks_by_lane.items()
                },
            }
            output_payload = {
                "schema_version": "d2-continuous-landing-output-v2",
                "spool_batch_id": spool.batch_id,
                "spool_sha256": spool.source_sha256,
                "landing_batch_id": result.landing_batch_id,
                "semantic_content_identity": result.semantic_content_identity,
                "authoritative_acceptance_identity": semantic_id(
                    "authoritative-acceptance", authoritative_acceptance
                ),
                **{key: value for key, value in authoritative_acceptance.items() if key != "spool_batch_id"},
                "retransmission_counts_by_lane": dict(result.retransmission_counts_by_lane),
                "duplicate_identical_counts_by_lane": dict(result.duplicate_identical_counts_by_lane),
                "quality": result.quality.to_record(),
                "quality_report_id": quality_report_id,
                "receipt_audit_ids": list(result.receipt_audit_ids),
                "files": file_records,
                **({"commit_state": "COMMITTED"} if args.catalog_layout == "sharded_v2" else {}),
            }
            output = {
                **output_payload,
                "landing_output_identity": semantic_id(
                    "d2-continuous-landing-output", output_payload
                ),
            }
        elif args.command == "verify-files":
            from .catalog import LandingCatalog
            from .snapshot import verify_landed_file

            if args.catalog_layout == "sharded_v2":
                from .sharded_catalog import ShardedLandingCatalog

                catalog = ShardedLandingCatalog(args.catalog, landing_root=args.landing_root)
            else:
                catalog = LandingCatalog(args.catalog)
            files = catalog.files_by_id(args.file_id)
            rows = sum(len(verify_landed_file(file, landing_root=args.landing_root)) for file in files)
            output = {"verified_files": len(files), "verified_rows": rows}
        elif args.command == "freeze":
            from .catalog import LandingCatalog
            from .snapshot import freeze_dataset_snapshot, verify_dataset_snapshot

            catalog = LandingCatalog(args.catalog)
            request = json.loads(args.request.read_text(encoding="utf-8"))
            if not isinstance(request, Mapping) or set(request) != {"dataset_name", "file_ids", "cataloged_at_utc", "created_at_utc"}:
                raise DiscoveryValidationError("snapshot request has unknown or missing fields")
            snapshot = freeze_dataset_snapshot(
                catalog,
                landing_root=args.landing_root,
                dataset_name=request["dataset_name"],
                file_ids=request["file_ids"],
                cataloged_at_utc=request["cataloged_at_utc"],
                created_at_utc=request["created_at_utc"],
            )
            verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=args.landing_root)
            output = snapshot.to_record()
        elif args.command == "verify":
            from backtest.discovery.models import DatasetSnapshot

            from .catalog import LandingCatalog
            from .snapshot import verify_dataset_snapshot

            catalog = LandingCatalog(args.catalog)
            snapshot = DatasetSnapshot.from_record(json.loads(args.snapshot.read_text(encoding="utf-8")))
            verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=args.landing_root)
            output = {"dataset_snapshot_id": snapshot.dataset_snapshot_id, "verified": True}
        elif args.command == "monitor-observations":
            from backtest.discovery.models import DatasetSnapshot

            from .catalog import LandingCatalog
            from .snapshot import verify_dataset_snapshot, verify_landed_file

            catalog = LandingCatalog(args.catalog)
            buckets: dict[int, dict[str, Any]] = {}
            snapshot_ids: list[str] = []
            for snapshot_path in args.snapshot:
                snapshot = DatasetSnapshot.from_record(
                    json.loads(snapshot_path.read_text(encoding="utf-8"))
                )
                verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=args.landing_root)
                snapshot_ids.append(snapshot.dataset_snapshot_id)
                for file in catalog.snapshot_files(snapshot.dataset_snapshot_id):
                    for observation in verify_landed_file(file, landing_root=args.landing_root):
                        if (
                            not isinstance(observation, ObservationEnvelope)
                            or observation.venue is not Venue.OKX
                            or observation.symbol.replace("/", "").replace("-", "") != "BTCUSDT"
                            or not isinstance(observation.payload, TradePayload)
                        ):
                            continue
                        at = datetime.fromisoformat(observation.available_time.replace("Z", "+00:00"))
                        bucket = int(at.timestamp()) // 300 * 300
                        current = buckets.get(bucket)
                        ordering = (observation.available_time, observation.observation_id)
                        if current is None:
                            bucket_start = datetime.fromtimestamp(bucket, tz=timezone.utc)
                            bucket_end = datetime.fromtimestamp(bucket + 300, tz=timezone.utc)
                            current = {
                                "venue": "OKX",
                                "symbol": "BTCUSDT",
                                "bucket_start": bucket_start.isoformat().replace("+00:00", "Z"),
                                "bucket_end": bucket_end.isoformat().replace("+00:00", "Z"),
                                "feature_evaluation_time": bucket_end.isoformat().replace("+00:00", "Z"),
                                "feature_available_time": observation.available_time,
                                "available_time": observation.available_time,
                                "price": observation.payload.price,
                                "source_event_key": f"aggregate:{bucket}",
                                "trade_count": 0,
                                "_ordering": ordering,
                            }
                            buckets[bucket] = current
                        current["trade_count"] += 1
                        if observation.available_time > current["feature_available_time"]:
                            current["feature_available_time"] = observation.available_time
                            current["available_time"] = observation.available_time
                        if ordering >= current["_ordering"]:
                            current["price"] = observation.payload.price
                            current["_ordering"] = ordering
            observations = []
            for _, value in sorted(buckets.items()):
                value.pop("_ordering", None)
                observations.append(value)
            output = {
                "schema_version": "candidate-monitor-observations-v1",
                "snapshot_ids": sorted(snapshot_ids),
                "aggregation": "FIVE_MINUTE_TRADE_COUNT_AND_LAST_FACTUAL_PRICE",
                "observations": observations,
            }
        else:
            from backtest.discovery.models import DatasetSnapshot
            from backtest.discovery.research.forward_shadow import measure_forward_shadow

            from .catalog import LandingCatalog
            from .snapshot import verify_dataset_snapshot, verify_landed_file

            catalog = LandingCatalog(args.catalog)
            snapshot_ids: list[str] = []
            all_observations: list[ObservationEnvelope] = []
            for snapshot_path in args.snapshot:
                snapshot = DatasetSnapshot.from_record(
                    json.loads(snapshot_path.read_text(encoding="utf-8"))
                )
                verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=args.landing_root)
                snapshot_ids.append(snapshot.dataset_snapshot_id)
                for file in catalog.snapshot_files(snapshot.dataset_snapshot_id):
                    all_observations.extend(
                        value
                        for value in verify_landed_file(file, landing_root=args.landing_root)
                        if isinstance(value, ObservationEnvelope)
                    )
            output = measure_forward_shadow(
                all_observations,
                snapshot_ids=snapshot_ids,
                cutoff_time=args.cutoff_time,
                prior_processed_watermark=args.prior_processed_watermark,
                minimum_samples=args.minimum_samples,
                bootstrap_iterations=args.bootstrap_iterations,
            )
        print(json.dumps(output, sort_keys=True), file=stdout)
        return 0
    except (DiscoveryValidationError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
