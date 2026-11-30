from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Sequence

import duckdb
import pyarrow as pa

from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import DatasetSnapshot
from backtest.discovery.validation import DiscoveryValidationError, IdentityConflictError, utc_text

from .landing import LandedFile, LandingBatch, LandingResult
from .quality import BatchQualityReport, QualitySummary, parse_quality_report


def _json(value: Any) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def _compact_market_token(value: str) -> str:
    return "".join(character for character in value.upper() if character.isalnum())


def _runtime_lane_from_file(file: LandedFile) -> str:
    if len(file.venues) != 1 or len(file.symbols) != 1 or len(file.market_types) != 1:
        raise DiscoveryValidationError("authoritative landing file must resolve to exactly one runtime lane")
    market = "perp" if file.market_types[0].upper() == "PERPETUAL" else file.market_types[0].lower()
    return f"{file.venues[0].lower()}|{market}|{_compact_market_token(file.symbols[0])}|{file.observation_kind}"


def _quality_lane_matches_runtime_lane(lane_summary: Any, runtime_lane: str) -> bool:
    venue, _market, symbol, _kind = runtime_lane.split("|")
    return (
        lane_summary.venue.lower() == venue
        and symbol in _compact_market_token(lane_summary.instrument_identity)
    )


class LandingCatalog:
    """Transactional DuckDB metadata catalog; observation rows remain in Parquet."""

    def __init__(self, path: Path) -> None:
        from .node_role import require_factual_write
        require_factual_write(path)
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> duckdb.DuckDBPyConnection:
        from .node_role import require_factual_write
        require_factual_write(self.path)
        connection = duckdb.connect(str(self.path))
        connection.execute("SET enable_progress_bar = false")
        connection.execute("SET enable_progress_bar_print = false")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS landing_batches (
                    landing_batch_id VARCHAR PRIMARY KEY,
                    semantic_content_identity VARCHAR NOT NULL,
                    schema_identity VARCHAR NOT NULL,
                    row_count BIGINT NOT NULL,
                    quality_status VARCHAR NOT NULL,
                    batch_record_json VARCHAR NOT NULL,
                    created_at_utc VARCHAR NOT NULL,
                    landed_at_utc VARCHAR NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dataset_files (
                    file_id VARCHAR PRIMARY KEY,
                    landing_batch_id VARCHAR NOT NULL,
                    relative_path VARCHAR NOT NULL UNIQUE,
                    sha256 VARCHAR NOT NULL,
                    byte_size BIGINT NOT NULL,
                    row_count BIGINT NOT NULL,
                    schema_identity VARCHAR NOT NULL,
                    semantic_content_identity VARCHAR NOT NULL,
                    observation_kind VARCHAR NOT NULL,
                    quality_status VARCHAR NOT NULL,
                    file_record_json VARCHAR NOT NULL
                );
                CREATE TABLE IF NOT EXISTS quality_reports (
                    quality_report_id VARCHAR PRIMARY KEY,
                    landing_batch_id VARCHAR NOT NULL UNIQUE,
                    quality_status VARCHAR NOT NULL,
                    report_json VARCHAR NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch_files (
                    landing_batch_id VARCHAR NOT NULL,
                    file_id VARCHAR NOT NULL,
                    file_ordinal BIGINT NOT NULL,
                    PRIMARY KEY (landing_batch_id, file_id),
                    UNIQUE (landing_batch_id, file_ordinal)
                );
                CREATE TABLE IF NOT EXISTS event_identities (
                    source_identity VARCHAR PRIMARY KEY,
                    observation_id VARCHAR NOT NULL,
                    landing_batch_id VARCHAR NOT NULL,
                    immutable_market_semantic_fingerprint VARCHAR,
                    authoritative_received_time VARCHAR,
                    authoritative_available_time VARCHAR
                );
                CREATE TABLE IF NOT EXISTS event_receipts (
                    receipt_id VARCHAR PRIMARY KEY,
                    source_identity VARCHAR NOT NULL,
                    immutable_market_semantic_fingerprint VARCHAR NOT NULL,
                    observation_id VARCHAR NOT NULL,
                    landing_batch_id VARCHAR NOT NULL,
                    classification VARCHAR NOT NULL,
                    receipt_record_json VARCHAR NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dataset_snapshots (
                    dataset_snapshot_id VARCHAR PRIMARY KEY,
                    snapshot_record_json VARCHAR NOT NULL
                );
                CREATE TABLE IF NOT EXISTS snapshot_files (
                    dataset_snapshot_id VARCHAR NOT NULL,
                    file_id VARCHAR NOT NULL,
                    file_ordinal BIGINT NOT NULL,
                    PRIMARY KEY (dataset_snapshot_id, file_id),
                    UNIQUE (dataset_snapshot_id, file_ordinal)
                );
                """
            )
            connection.execute("ALTER TABLE event_identities ADD COLUMN IF NOT EXISTS immutable_market_semantic_fingerprint VARCHAR")
            connection.execute("ALTER TABLE event_identities ADD COLUMN IF NOT EXISTS authoritative_received_time VARCHAR")
            connection.execute("ALTER TABLE event_identities ADD COLUMN IF NOT EXISTS authoritative_available_time VARCHAR")

    def classify_existing_receptions(self, observations: Sequence[Any]) -> tuple[str | None, ...]:
        """Classify a batch of native identities with one catalog connection and query."""

        if not observations:
            return ()
        incoming = pa.table({
            "ordinal": range(len(observations)),
            "source_identity": [value.source_identity for value in observations],
            "observation_id": [value.observation_id for value in observations],
        })
        with self._connect() as connection:
            connection.register("_d2_reception_batch", incoming)
            try:
                rows = connection.execute(
                    """
                    SELECT incoming.ordinal, existing.observation_id,
                           existing.immutable_market_semantic_fingerprint,
                           EXISTS (
                               SELECT 1 FROM event_receipts receipt
                               WHERE receipt.source_identity = incoming.source_identity
                                 AND receipt.observation_id = incoming.observation_id
                           )
                    FROM _d2_reception_batch incoming
                    LEFT JOIN event_identities existing USING (source_identity)
                    ORDER BY incoming.ordinal
                    """
                ).fetchall()
            finally:
                connection.unregister("_d2_reception_batch")
        output: list[str | None] = []
        for observation, (_, existing_id, existing_fingerprint, known_receipt) in zip(observations, rows, strict=True):
            if existing_id is None:
                output.append(None)
            elif existing_id == observation.observation_id or known_receipt:
                output.append("DUPLICATE_IDENTICAL_RECEPTION")
            elif existing_fingerprint is None:
                raise IdentityConflictError(
                    "legacy catalog identity lacks immutable market fingerprint; differing receipt fails closed"
                )
            elif existing_fingerprint != observation.immutable_market_semantic_fingerprint:
                raise IdentityConflictError(
                    "source event identity conflicts with previously cataloged immutable market content"
                )
            else:
                output.append("RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE")
        return tuple(output)

    def register_retransmission_receipts(
        self,
        receptions: Sequence[tuple[Any, str]],
        *,
        landing_batch_id: str,
        acquisition_reference: str,
        producer_identity: str | None,
    ) -> tuple[str, ...]:
        if not receptions:
            return ()
        with self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                receipt_ids = self._register_receipts(
                    connection,
                    receptions,
                    landing_batch_id=landing_batch_id,
                    acquisition_reference=acquisition_reference,
                    producer_identity=producer_identity,
                )
                connection.execute("COMMIT")
                return receipt_ids
            except Exception:
                connection.execute("ROLLBACK")
                raise

    @staticmethod
    def _register_receipts(
        connection: duckdb.DuckDBPyConnection,
        receptions: Sequence[tuple[Any, str]],
        *,
        landing_batch_id: str,
        acquisition_reference: str,
        producer_identity: str | None,
    ) -> tuple[str, ...]:
        if not receptions:
            return ()
        records = []
        for observation, classification in receptions:
            fingerprint = getattr(observation, "immutable_market_semantic_fingerprint", observation.observation_id)
            record = {
                "schema_version": 1,
                "source_identity": observation.source_identity,
                "immutable_market_semantic_fingerprint": fingerprint,
                "observation_id": observation.observation_id,
                "received_time": observation.received_time,
                "available_time": observation.available_time,
                "source_ordinal": getattr(observation, "source_ordinal", None),
                "landing_batch_id": landing_batch_id,
                "acquisition_reference": acquisition_reference,
                "producer_identity": producer_identity,
                "classification": classification,
            }
            records.append((semantic_id("event-receipt", record), observation, fingerprint, classification, _json(record)))
        unique = {receipt_id: (observation, fingerprint, classification, record) for receipt_id, observation, fingerprint, classification, record in records}
        receipts = pa.table({
            "receipt_id": list(unique),
            "source_identity": [value[0].source_identity for value in unique.values()],
            "immutable_market_semantic_fingerprint": [value[1] for value in unique.values()],
            "observation_id": [value[0].observation_id for value in unique.values()],
            "landing_batch_id": [landing_batch_id] * len(unique),
            "classification": [value[2] for value in unique.values()],
            "receipt_record_json": [value[3] for value in unique.values()],
            "received_time": [value[0].received_time for value in unique.values()],
            "available_time": [value[0].available_time for value in unique.values()],
        })
        connection.register("_d2_receipt_batch", receipts)
        try:
            conflict = connection.execute(
                """
                SELECT 1 FROM _d2_receipt_batch incoming
                JOIN event_receipts existing USING (receipt_id)
                WHERE existing.receipt_record_json <> incoming.receipt_record_json
                LIMIT 1
                """
            ).fetchone()
            if conflict is not None:
                raise IdentityConflictError("event receipt audit identity collision")
            connection.execute(
                """
                INSERT INTO event_receipts
                SELECT incoming.receipt_id, incoming.source_identity,
                       incoming.immutable_market_semantic_fingerprint,
                       incoming.observation_id, incoming.landing_batch_id,
                       incoming.classification, incoming.receipt_record_json
                FROM _d2_receipt_batch incoming
                ANTI JOIN event_receipts existing USING (receipt_id)
                """
            )
            connection.execute(
                """
                WITH candidates AS (
                    SELECT source_identity, observation_id, received_time, available_time
                    FROM _d2_receipt_batch
                    UNION ALL
                    SELECT existing.source_identity, existing.observation_id,
                           existing.authoritative_received_time, existing.authoritative_available_time
                    FROM event_identities existing
                    SEMI JOIN _d2_receipt_batch incoming USING (source_identity)
                ), earliest AS (
                    SELECT *, row_number() OVER (
                        PARTITION BY source_identity
                        ORDER BY coalesce(received_time, available_time), available_time, observation_id
                    ) AS ordinal
                    FROM candidates
                )
                UPDATE event_identities existing
                SET observation_id = earliest.observation_id,
                    authoritative_received_time = earliest.received_time,
                    authoritative_available_time = earliest.available_time
                FROM earliest
                WHERE earliest.ordinal = 1 AND existing.source_identity = earliest.source_identity
                """
            )
        finally:
            connection.unregister("_d2_receipt_batch")
        return tuple(sorted(unique))

    def load_landing_result(self, landing_batch_id: str) -> LandingResult | None:
        with self._connect() as connection:
            batch_row = connection.execute(
                "SELECT semantic_content_identity, batch_record_json FROM landing_batches WHERE landing_batch_id = ?",
                [landing_batch_id],
            ).fetchone()
            if batch_row is None:
                return None
            quality_row = connection.execute(
                "SELECT report_json FROM quality_reports WHERE landing_batch_id = ?", [landing_batch_id]
            ).fetchone()
            file_rows = connection.execute(
                """
                SELECT f.file_record_json
                FROM batch_files bf
                JOIN dataset_files f ON f.file_id = bf.file_id
                WHERE bf.landing_batch_id = ?
                ORDER BY bf.file_ordinal
                """,
                [landing_batch_id],
            ).fetchall()
            receipt_rows = connection.execute(
                """
                SELECT receipt_id FROM event_receipts
                WHERE landing_batch_id = ? AND classification <> 'AUTHORITATIVE_FIRST_RECEPTION'
                ORDER BY receipt_id
                """,
                [landing_batch_id],
            ).fetchall()
        if quality_row is None or not file_rows:
            raise DiscoveryValidationError("catalog contains an incomplete landing batch")
        report = parse_quality_report(json.loads(quality_row[0]))
        quality = report.transport
        files = tuple(LandedFile.from_record(json.loads(row[0])) for row in file_rows)
        batch_record = json.loads(batch_row[1])
        rows_by_lane: dict[str, int] = {}
        watermarks_by_lane: dict[str, dict[str, str]] = {}
        for file in files:
            lane = _runtime_lane_from_file(file)
            rows_by_lane[lane] = rows_by_lane.get(lane, 0) + file.row_count
            existing = watermarks_by_lane.get(lane)
            candidate = {
                "min_available_time": file.min_available_time,
                "max_available_time": file.max_available_time,
                "max_exchange_event_time": file.max_exchange_event_time,
            }
            if existing is None:
                watermarks_by_lane[lane] = candidate
            else:
                existing["min_available_time"] = min(existing["min_available_time"], candidate["min_available_time"])
                existing["max_available_time"] = max(existing["max_available_time"], candidate["max_available_time"])
                existing["max_exchange_event_time"] = max(existing["max_exchange_event_time"], candidate["max_exchange_event_time"])
        retransmissions: dict[str, int] = {}
        duplicates: dict[str, int] = {}
        for lane_summary in report.lanes:
            matching = [lane for lane in rows_by_lane if _quality_lane_matches_runtime_lane(lane_summary, lane)]
            if len(matching) != 1:
                continue
            lane = matching[0]
            if lane_summary.summary.retransmission_events:
                retransmissions[lane] = lane_summary.summary.retransmission_events
            if lane_summary.summary.duplicate_identical_events:
                duplicates[lane] = lane_summary.summary.duplicate_identical_events
        return LandingResult(
            landing_batch_id,
            batch_row[0],
            files,
            quality,
            tuple(row[0] for row in receipt_rows),
            tuple(sorted(batch_record.get("observation_ids", ()))),
            dict(sorted(rows_by_lane.items())),
            dict(sorted(watermarks_by_lane.items())),
            dict(sorted(retransmissions.items())),
            dict(sorted(duplicates.items())),
        )

    def register_landing(
        self,
        batch: LandingBatch,
        files: Sequence[LandedFile],
        *,
        landed_at_utc: str,
        retransmission_receipts: Sequence[tuple[Any, str]] = (),
        failure_hook: Callable[[str], None] | None = None,
    ) -> None:
        if not files or sum(value.row_count for value in files) != len(batch.observations):
            raise DiscoveryValidationError("landing file row counts do not match batch row count")
        landed_at = utc_text(landed_at_utc, field="landed_at_utc")
        batch_record = batch.registration_record()
        with self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                existing = connection.execute(
                    "SELECT batch_record_json FROM landing_batches WHERE landing_batch_id = ?",
                    [batch.landing_batch_id],
                ).fetchone()
                if existing is not None:
                    if existing[0] != _json(batch_record):
                        raise IdentityConflictError("landing batch identity conflicts with catalog content")
                    existing_files = connection.execute(
                        """
                        SELECT f.file_record_json
                        FROM batch_files bf
                        JOIN dataset_files f ON f.file_id = bf.file_id
                        WHERE bf.landing_batch_id = ?
                        ORDER BY bf.file_ordinal
                        """,
                        [batch.landing_batch_id],
                    ).fetchall()
                    loaded_files = [LandedFile.from_record(json.loads(row[0])) for row in existing_files]
                    requested_files = sorted(files, key=lambda item: item.relative_path)
                    if [value.semantic_payload() for value in loaded_files] != [value.semantic_payload() for value in requested_files]:
                        raise IdentityConflictError("landing batch file set conflicts with catalog content")
                    connection.execute("COMMIT")
                    return
                connection.execute(
                    "INSERT INTO landing_batches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [batch.landing_batch_id, batch.semantic_content_identity, batch_record["schema_identity"], len(batch.observations), batch.quality.status.value, _json(batch_record), batch.created_at_utc, landed_at],
                )
                quality_report = getattr(batch, "quality_report", None)
                quality_record = (
                    quality_report.to_record()
                    if quality_report is not None
                    else batch.quality.to_record()
                )
                connection.execute(
                    "INSERT INTO quality_reports VALUES (?, ?, ?, ?)",
                    [batch.quality_report_id, batch.landing_batch_id, batch.quality.status.value, _json(quality_record)],
                )
                for ordinal, file in enumerate(sorted(files, key=lambda value: value.relative_path)):
                    existing_file = connection.execute(
                        "SELECT file_record_json FROM dataset_files WHERE file_id = ? OR relative_path = ?",
                        [file.file_id, file.relative_path],
                    ).fetchone()
                    if existing_file is not None:
                        catalog_file = LandedFile.from_record(json.loads(existing_file[0]))
                        if catalog_file.semantic_payload() != file.semantic_payload():
                            raise IdentityConflictError("dataset file identity/path conflicts with catalog content")
                    else:
                        catalog_file = file
                        connection.execute(
                            "INSERT INTO dataset_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            [file.file_id, file.landing_batch_id, file.relative_path, file.sha256, file.byte_size, file.row_count, file.schema_identity, file.semantic_content_identity, file.observation_kind, file.quality_status.value, _json(file.to_record())],
                        )
                    connection.execute(
                        "INSERT INTO batch_files VALUES (?, ?, ?)",
                        [batch.landing_batch_id, catalog_file.file_id, ordinal],
                    )
                event_rows = pa.table({
                    "source_identity": [value.source_identity for value in batch.observations],
                    "observation_id": [value.observation_id for value in batch.observations],
                    "landing_batch_id": [batch.landing_batch_id] * len(batch.observations),
                    "immutable_market_semantic_fingerprint": [getattr(value, "immutable_market_semantic_fingerprint", value.observation_id) for value in batch.observations],
                    "authoritative_received_time": [value.received_time for value in batch.observations],
                    "authoritative_available_time": [value.available_time for value in batch.observations],
                })
                connection.register("_d2_landing_event_rows", event_rows)
                try:
                    conflict = connection.execute(
                        """
                        SELECT 1
                        FROM _d2_landing_event_rows incoming
                        JOIN event_identities existing USING (source_identity)
                        WHERE (
                            existing.immutable_market_semantic_fingerprint IS NULL
                            AND incoming.observation_id <> existing.observation_id
                        ) OR (
                            existing.immutable_market_semantic_fingerprint IS NOT NULL
                            AND incoming.immutable_market_semantic_fingerprint <> existing.immutable_market_semantic_fingerprint
                        )
                        LIMIT 1
                        """
                    ).fetchone()
                    if conflict is not None:
                        raise IdentityConflictError(
                            "source event identity conflicts with a previously cataloged observation"
                        )
                    connection.execute(
                        """
                        INSERT INTO event_identities (
                            source_identity, observation_id, landing_batch_id,
                            immutable_market_semantic_fingerprint,
                            authoritative_received_time, authoritative_available_time
                        )
                        SELECT incoming.source_identity, incoming.observation_id, incoming.landing_batch_id,
                               incoming.immutable_market_semantic_fingerprint,
                               incoming.authoritative_received_time,
                               incoming.authoritative_available_time
                        FROM _d2_landing_event_rows incoming
                        ANTI JOIN event_identities existing USING (source_identity)
                        """
                    )
                    self._register_receipts(
                        connection,
                        [(value, "AUTHORITATIVE_FIRST_RECEPTION") for value in batch.observations],
                        landing_batch_id=batch.landing_batch_id,
                        acquisition_reference=batch.source_provenance.acquisition_reference,
                        producer_identity=batch.source_provenance.producer_identity,
                    )
                    self._register_receipts(
                        connection,
                        retransmission_receipts,
                        landing_batch_id=batch.landing_batch_id,
                        acquisition_reference=batch.source_provenance.acquisition_reference,
                        producer_identity=batch.source_provenance.producer_identity,
                    )
                finally:
                    connection.unregister("_d2_landing_event_rows")
                if failure_hook is not None:
                    failure_hook("during_catalog_transaction")
                connection.execute("COMMIT")
            except Exception as exc:
                connection.execute("ROLLBACK")
                if isinstance(exc, (DiscoveryValidationError, IdentityConflictError)):
                    raise
                if isinstance(exc, duckdb.ConstraintException):
                    raise IdentityConflictError("DuckDB catalog identity constraint failed") from exc
                raise

    def file_by_id(self, file_id: str) -> LandedFile:
        with self._connect() as connection:
            row = connection.execute("SELECT file_record_json FROM dataset_files WHERE file_id = ?", [file_id]).fetchone()
        if row is None:
            raise KeyError(file_id)
        return LandedFile.from_record(json.loads(row[0]))

    def files_by_id(self, file_ids: Sequence[str]) -> tuple[LandedFile, ...]:
        if not file_ids or len(file_ids) != len(set(file_ids)):
            raise DiscoveryValidationError("snapshot file_ids must be an explicit non-empty unique set")
        requested = pa.table({"ordinal": range(len(file_ids)), "file_id": file_ids})
        with self._connect() as connection:
            connection.register("_d2_requested_files", requested)
            try:
                rows = connection.execute(
                    """
                    SELECT files.file_record_json
                    FROM _d2_requested_files requested
                    LEFT JOIN dataset_files files USING (file_id)
                    ORDER BY requested.ordinal
                    """
                ).fetchall()
            finally:
                connection.unregister("_d2_requested_files")
        if any(row[0] is None for row in rows):
            raise KeyError(next(file_id for file_id, row in zip(file_ids, rows, strict=True) if row[0] is None))
        return tuple(LandedFile.from_record(json.loads(row[0])) for row in rows)

    def quality_report_for_batch(self, landing_batch_id: str) -> tuple[str, BatchQualityReport]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT quality_report_id, report_json FROM quality_reports WHERE landing_batch_id = ?",
                [landing_batch_id],
            ).fetchone()
        if row is None:
            raise DiscoveryValidationError("landing batch is missing its quality report")
        return row[0], parse_quality_report(json.loads(row[1]))

    def register_snapshot(self, snapshot: DatasetSnapshot, files: Sequence[LandedFile]) -> None:
        ordered = tuple(sorted(files, key=lambda value: value.relative_path))
        if not ordered:
            raise DiscoveryValidationError("snapshot requires an explicit file set")
        with self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                existing = connection.execute(
                    "SELECT snapshot_record_json FROM dataset_snapshots WHERE dataset_snapshot_id = ?",
                    [snapshot.dataset_snapshot_id],
                ).fetchone()
                if existing is not None:
                    loaded = DatasetSnapshot.from_record(json.loads(existing[0]))
                    if loaded.semantic_payload() != snapshot.semantic_payload():
                        raise IdentityConflictError("dataset snapshot identity conflicts with catalog content")
                    previous_files = connection.execute(
                        "SELECT file_id FROM snapshot_files WHERE dataset_snapshot_id = ? ORDER BY file_ordinal",
                        [snapshot.dataset_snapshot_id],
                    ).fetchall()
                    if [row[0] for row in previous_files] != [value.file_id for value in ordered]:
                        raise IdentityConflictError("dataset snapshot explicit file set conflicts")
                    connection.execute("COMMIT")
                    return
                connection.execute(
                    "INSERT INTO dataset_snapshots VALUES (?, ?)",
                    [snapshot.dataset_snapshot_id, _json(snapshot.to_record())],
                )
                for ordinal, file in enumerate(ordered):
                    connection.execute(
                        "INSERT INTO snapshot_files VALUES (?, ?, ?)",
                        [snapshot.dataset_snapshot_id, file.file_id, ordinal],
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def snapshot_files(self, dataset_snapshot_id: str) -> tuple[LandedFile, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT f.file_record_json
                FROM snapshot_files sf
                JOIN dataset_files f ON f.file_id = sf.file_id
                WHERE sf.dataset_snapshot_id = ?
                ORDER BY sf.file_ordinal
                """,
                [dataset_snapshot_id],
            ).fetchall()
        if not rows:
            raise KeyError(dataset_snapshot_id)
        return tuple(LandedFile.from_record(json.loads(row[0])) for row in rows)
