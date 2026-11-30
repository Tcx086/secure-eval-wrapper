from __future__ import annotations

import csv
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import duckdb

from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import DiscoveryValidationError

from .catalog import LandingCatalog
from .landing import LandedFile, LandingBatch, ParquetLandingLayer
from .models import ObservationEnvelope, SourceProvenance, TradePayload
from .snapshot import freeze_dataset_snapshot, verify_dataset_snapshot


OKX_HISTORY_CATALOG_URL = (
    "https://www.okx.com/api/v5/public/market-data-history?module=1&instType=SWAP"
    "&instFamilyList=BTC-USDT&dateAggrType=monthly"
)
NATIVE_HEADER = (
    "instrument_name",
    "trade_id",
    "side",
    "price",
    "size",
    "created_time",
)
INSTRUMENT = "BTC-USDT-SWAP"
SYMBOL = "BTCUSDT"
SOURCE_CHANNEL = "OKX_PUBLIC_MARKET_DATA_HISTORY_TRADES_MONTHLY"
SAMPLE_MODULUS = 32
REPLAY_ANCHOR = "2026-08-14T06:00:00.000000Z"
SOURCE_COVERAGE_START = "2026-05-31T16:00:00.000000Z"
SOURCE_COVERAGE_END_EXCLUSIVE = "2026-07-31T16:00:00.000000Z"
AVAILABILITY_RULE = (
    "NON_LATENCY_HISTORICAL_REPLAY: available_time equals fixed post-acquisition "
    "replay anchor 2026-08-14T06:00:00Z plus elapsed exchange-event time since "
    "2026-05-31T16:00:00Z (the 2026-06-01 UTC+8 archive boundary); received_time is absent"
)


@dataclass(frozen=True)
class ArchiveSpec:
    filename: str
    url: str
    catalog_size_mb: str
    start_ms: int
    end_ms_exclusive: int


ARCHIVES = (
    ArchiveSpec(
        "BTC-USDT-SWAP-trades-2026-06.zip",
        "https://static.okx.com/cdn/okex/traderecords/trades/monthly/202606/"
        "BTC-USDT-SWAP-trades-2026-06.zip?v=999",
        "635.89",
        1_780_243_200_000,
        1_782_835_200_000,
    ),
    ArchiveSpec(
        "BTC-USDT-SWAP-trades-2026-07.zip",
        "https://static.okx.com/cdn/okex/traderecords/trades/monthly/202607/"
        "BTC-USDT-SWAP-trades-2026-07.zip?v=999",
        "371.29",
        1_782_835_200_000,
        1_785_513_600_000,
    ),
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json_create_only(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = canonical_json_bytes(value) + b"\n"
    if path.exists():
        if path.read_bytes() != payload:
            raise DiscoveryValidationError(f"immutable artifact already exists with different bytes: {path}")
        return
    path.write_bytes(payload)


def _utc_ms(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")


def _parse_native_row(row: Sequence[str], *, path: Path, row_number: int) -> tuple[int, str, float, float, int]:
    if len(row) != len(NATIVE_HEADER):
        raise DiscoveryValidationError(f"{path.name} row {row_number} has {len(row)} fields")
    instrument, native_id, side, raw_price, raw_size, raw_time = row
    if instrument != INSTRUMENT:
        raise DiscoveryValidationError(f"{path.name} row {row_number} has wrong instrument")
    try:
        trade_id = int(native_id)
        price = float(raw_price)
        size = float(raw_size)
        created_ms = int(raw_time)
    except ValueError as exc:
        raise DiscoveryValidationError(f"{path.name} row {row_number} has invalid numeric data") from exc
    if trade_id < 0 or side not in {"buy", "sell"}:
        raise DiscoveryValidationError(f"{path.name} row {row_number} has invalid ID/side semantics")
    if not math.isfinite(price) or not math.isfinite(size) or price <= 0 or size <= 0:
        raise DiscoveryValidationError(f"{path.name} row {row_number} has invalid price/size")
    return trade_id, side, price, size, created_ms


def _native_csv_path(native_root: Path, spec: ArchiveSpec) -> Path:
    return native_root / spec.filename.replace(".zip", ".csv")


def qa_official_archives(
    *,
    archive_root: Path,
    native_root: Path,
    metadata_root: Path,
    acquisition_time_utc: str,
) -> dict[str, Any]:
    """Validate every native row before any D2 observation is constructed."""

    archive_root = Path(archive_root).resolve()
    native_root = Path(native_root).resolve()
    metadata_root = Path(metadata_root).resolve()
    file_reports: list[dict[str, Any]] = []
    previous_global_id: int | None = None
    total_rows = total_gaps = total_missing_ids = total_time_regressions = 0
    global_min_time: int | None = None
    global_max_time: int | None = None
    for spec in ARCHIVES:
        archive = archive_root / spec.filename
        native = _native_csv_path(native_root, spec)
        if not archive.is_file() or not native.is_file():
            raise DiscoveryValidationError(f"official archive/container is missing: {spec.filename}")
        rows = gaps = missing_ids = time_regressions = 0
        minimum_time: int | None = None
        maximum_time: int | None = None
        prior_time: int | None = None
        first_id: int | None = None
        last_id: int | None = None
        with native.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            try:
                header = tuple(next(reader))
            except StopIteration as exc:
                raise DiscoveryValidationError(f"empty native archive: {native.name}") from exc
            if header != NATIVE_HEADER:
                raise DiscoveryValidationError(f"unexpected native schema in {native.name}: {header}")
            for row_number, row in enumerate(reader, start=2):
                trade_id, _side, _price, _size, created_ms = _parse_native_row(
                    row, path=native, row_number=row_number
                )
                if not spec.start_ms <= created_ms < spec.end_ms_exclusive:
                    raise DiscoveryValidationError(
                        f"{native.name} row {row_number} falls outside official month coverage"
                    )
                if previous_global_id is not None:
                    if trade_id <= previous_global_id:
                        raise DiscoveryValidationError(
                            f"native trade IDs are duplicated or regress at {native.name} row {row_number}"
                        )
                    if trade_id > previous_global_id + 1:
                        gaps += 1
                        missing_ids += trade_id - previous_global_id - 1
                if prior_time is not None and created_ms < prior_time:
                    time_regressions += 1
                previous_global_id = trade_id
                prior_time = created_ms
                first_id = trade_id if first_id is None else first_id
                last_id = trade_id
                minimum_time = created_ms if minimum_time is None else min(minimum_time, created_ms)
                maximum_time = created_ms if maximum_time is None else max(maximum_time, created_ms)
                rows += 1
        if rows == 0 or minimum_time is None or maximum_time is None:
            raise DiscoveryValidationError(f"official archive contains no factual rows: {native.name}")
        global_min_time = minimum_time if global_min_time is None else min(global_min_time, minimum_time)
        global_max_time = maximum_time if global_max_time is None else max(global_max_time, maximum_time)
        total_rows += rows
        total_gaps += gaps
        total_missing_ids += missing_ids
        total_time_regressions += time_regressions
        file_reports.append(
            {
                "archive_filename": spec.filename,
                "source_url": spec.url,
                "archive_byte_size": archive.stat().st_size,
                "archive_sha256": _sha256(archive),
                "original_compression_container": "ZIP containing one CSV",
                "native_csv_filename": native.name,
                "native_csv_byte_size": native.stat().st_size,
                "native_csv_sha256": _sha256(native),
                "native_rows": rows,
                "first_native_trade_id": first_id,
                "last_native_trade_id": last_id,
                "native_id_gap_transitions": gaps,
                "native_ids_missing_across_gaps": missing_ids,
                "duplicate_native_ids": 0,
                "timestamp_regressions": time_regressions,
                "coverage_start": _utc_ms(minimum_time),
                "coverage_end": _utc_ms(maximum_time),
            }
        )
    assert global_min_time is not None and global_max_time is not None
    qa = {
        "schema_version": "d5-okx-native-source-qa-v1",
        "status": "PASS",
        "validation_precedes_d2_normalization": True,
        "venue": "OKX",
        "market_type": "PERPETUAL",
        "instrument": INSTRUMENT,
        "source_dataset_channel": SOURCE_CHANNEL,
        "native_schema": list(NATIVE_HEADER),
        "native_event_id_semantics": "OKX native trade_id; strictly increasing in the acquired instrument archives",
        "native_timestamp_semantics": "created_time Unix epoch milliseconds",
        "side_semantics": "side is the taker/aggressor trade side documented by OKX",
        "total_native_rows": total_rows,
        "duplicate_native_ids": 0,
        "native_id_gap_transitions": total_gaps,
        "native_ids_missing_across_gaps": total_missing_ids,
        "timestamp_regressions": total_time_regressions,
        "invalid_numeric_rows": 0,
        "invalid_symbol_rows": 0,
        "invalid_side_rows": 0,
        "coverage_start": _utc_ms(global_min_time),
        "coverage_end": _utc_ms(global_max_time),
        "files": file_reports,
    }
    manifest = {
        "schema_version": "d5-okx-historical-source-provenance-v1",
        "catalog_reference": OKX_HISTORY_CATALOG_URL,
        "catalog_query_policy": "monthly complete files for deterministic 2026-06-01 through 2026-07-31 UTC+8 archive range",
        "download_acquisition_timestamp": acquisition_time_utc,
        "venue": "OKX",
        "market_type": "PERPETUAL",
        "instrument": INSTRUMENT,
        "source_dataset_channel": SOURCE_CHANNEL,
        "native_schema": list(NATIVE_HEADER),
        "native_event_id_semantics": qa["native_event_id_semantics"],
        "native_timestamp_semantics": qa["native_timestamp_semantics"],
        "side_semantics": qa["side_semantics"],
        "coverage_range": {"start": SOURCE_COVERAGE_START, "end_exclusive": SOURCE_COVERAGE_END_EXCLUSIVE},
        "normalization_selection": {
            "policy": "NATIVE_TRADE_ID_MODULUS_EQUALS_ZERO",
            "modulus": SAMPLE_MODULUS,
            "fixed_before_outcome_exposure": True,
            "purpose": "research-size systematic factual sample with native identities across the full contiguous range",
        },
        "files": file_reports,
    }
    manifest_id = semantic_id("source-provenance", manifest)
    manifest = {**manifest, "source_provenance_id": manifest_id}
    _write_json_create_only(metadata_root / "source-qa.json", qa)
    _write_json_create_only(metadata_root / "source-provenance.json", manifest)
    return {"qa": qa, "source_provenance": manifest}


def _iter_selected(native: Path, *, skip_event_dates: frozenset[str] = frozenset()) -> Iterable[ObservationEnvelope]:
    replay_anchor_ms = int(datetime.fromisoformat(REPLAY_ANCHOR.replace("Z", "+00:00")).timestamp() * 1000)
    coverage_start_ms = int(datetime.fromisoformat(SOURCE_COVERAGE_START.replace("Z", "+00:00")).timestamp() * 1000)
    with native.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        header = tuple(next(reader))
        if header != NATIVE_HEADER:
            raise DiscoveryValidationError(f"unexpected native schema in {native.name}")
        for row_number, row in enumerate(reader, start=2):
            trade_id, side, price, size, created_ms = _parse_native_row(
                row, path=native, row_number=row_number
            )
            if trade_id % SAMPLE_MODULUS:
                continue
            event_time = _utc_ms(created_ms)
            if event_time[:10] in skip_event_dates:
                continue
            available_time = _utc_ms(replay_anchor_ms + created_ms - coverage_start_ms)
            yield ObservationEnvelope(
                schema_version=1,
                observation_kind="TRADE",
                venue="OKX",
                market_type="PERPETUAL",
                symbol=SYMBOL,
                instrument_id=INSTRUMENT,
                source_channel=SOURCE_CHANNEL,
                source_event_key=f"trade:{trade_id}",
                source_sequence=trade_id,
                source_ordinal=None,
                exchange_event_time=event_time,
                received_time=None,
                available_time=available_time,
                timing_provenance="EXCHANGE_ARCHIVE",
                latency_sensitive_eligible=False,
                availability_rule=AVAILABILITY_RULE,
                payload=TradePayload(
                    price=price,
                    size=size,
                    aggressor_side="BUY" if side == "buy" else "SELL",
                    trade_id=str(trade_id),
                ),
            )


def normalize_and_freeze(
    *,
    native_root: Path,
    metadata_root: Path,
    landing_root: Path,
    catalog_path: Path,
    audit_time_utc: str,
) -> dict[str, Any]:
    """Land the predeclared systematic sample and freeze it before research exposure."""

    metadata_root = Path(metadata_root).resolve()
    qa_path = metadata_root / "source-qa.json"
    provenance_path = metadata_root / "source-provenance.json"
    if not qa_path.is_file() or json.loads(qa_path.read_text(encoding="utf-8"))["status"] != "PASS":
        raise DiscoveryValidationError("full native-source QA must pass before D2 normalization")
    provenance_sha = _sha256(provenance_path)
    provenance = SourceProvenance(
        timing_provenance="EXCHANGE_ARCHIVE",
        source_name="OKX official public market-data-history trade archive",
        source_version="monthly-trades-v1-systematic-1-in-32",
        acquisition_reference=f"sha256:{provenance_sha}",
        producer_identity=None,
    )
    catalog = LandingCatalog(Path(catalog_path))
    layer = ParquetLandingLayer(Path(landing_root), catalog)
    with duckdb.connect(str(Path(catalog_path).resolve()), read_only=True) as connection:
        existing_records = [json.loads(row[0]) for row in connection.execute(
            "SELECT file_record_json FROM dataset_files ORDER BY relative_path"
        ).fetchall()]
    landed_files = [LandedFile.from_record(value) for value in existing_records]
    selected_rows = sum(value.row_count for value in landed_files)
    completed_dates = frozenset(
        part.split("=", 1)[1]
        for value in landed_files
        for part in Path(value.relative_path).parts
        if part.startswith("event_date=")
    )
    current_day: str | None = None
    daily: list[ObservationEnvelope] = []

    def flush() -> None:
        nonlocal selected_rows, daily
        if not daily:
            return
        batch = LandingBatch(daily, provenance, audit_time_utc)
        result = layer.land(batch, landed_at_utc=audit_time_utc)
        landed_files.extend(result.files)
        selected_rows += len(batch.observations)
        daily = []

    for spec in ARCHIVES:
        native = _native_csv_path(Path(native_root), spec)
        for observation in _iter_selected(native, skip_event_dates=completed_dates):
            day = observation.exchange_event_time[:10]
            if current_day is not None and day != current_day:
                flush()
            current_day = day
            daily.append(observation)
    flush()
    if selected_rows < 1_000_000:
        raise DiscoveryValidationError("predeclared sample did not reach research-size factual scale")
    unique_files = {value.file_id: value for value in landed_files}
    # Sixty-one complete UTC+8 archive days touch 62 UTC dates because the
    # first and last D2 event_date partitions are partial UTC calendar days.
    if len(unique_files) != 62:
        raise DiscoveryValidationError(f"expected 62 immutable UTC-date D2 files, found {len(unique_files)}")
    snapshot = freeze_dataset_snapshot(
        catalog,
        landing_root=Path(landing_root),
        dataset_name="campaign-001-btc-okx-perpetual-trades-2026-06-07-systematic-1-in-32",
        file_ids=sorted(unique_files),
        cataloged_at_utc=audit_time_utc,
        created_at_utc=audit_time_utc,
    )
    verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=Path(landing_root))
    snapshot_record = snapshot.to_record()
    report = {
        "schema_version": "d5-d2-normalization-report-v1",
        "status": "PASS",
        "dataset_snapshot": snapshot_record,
        "dataset_snapshot_verified": True,
        "selected_rows": selected_rows,
        "selection_modulus": SAMPLE_MODULUS,
        "landing_file_count": len(unique_files),
        "timing_provenance": "EXCHANGE_ARCHIVE",
        "received_time": None,
        "latency_sensitive_eligible": False,
        "availability_rule": AVAILABILITY_RULE,
        "replay_anchor": REPLAY_ANCHOR,
        "source_provenance_sha256": provenance_sha,
        "files": [value.to_record() for value in sorted(unique_files.values(), key=lambda item: item.relative_path)],
    }
    _write_json_create_only(metadata_root / "dataset-snapshot.json", snapshot_record)
    _write_json_create_only(metadata_root / "normalization-report.json", report)
    return report


def snapshot_from_record(path: Path):
    from backtest.discovery.models import DatasetSnapshot

    return DatasetSnapshot.from_record(json.loads(Path(path).read_text(encoding="utf-8")))
