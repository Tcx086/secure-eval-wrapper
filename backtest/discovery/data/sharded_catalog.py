from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Sequence

import duckdb
import pyarrow as pa

from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import DiscoveryValidationError, IdentityConflictError, utc_datetime, utc_text

from .catalog import _quality_lane_matches_runtime_lane, _runtime_lane_from_file
from .identity import resolve_relative_path
from .landing import LandedFile, LandingBatch, LandingResult, _sha256_file
from .models import utc_microsecond_text
from .quality import QualitySummary, parse_quality_report


_STATES = ("PREPARED", "SHARD_COMMITTED", "IDENTITY_COMMITTED", "COMMITTED")


def _json(value: Any) -> str:
    return canonical_json_bytes(value).decode("utf-8")


@dataclass(frozen=True)
class ShardRoute:
    shard_id: str
    start_available_time: str
    end_available_time: str
    relative_path: str


def route_available_time(value: str) -> ShardRoute:
    at = utc_datetime(value, field="available_time")
    start = at.replace(hour=at.hour // 6 * 6, minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=6)
    shard_id = start.strftime("%Y%m%dT%HZ")
    return ShardRoute(
        shard_id,
        start.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        end.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        f"shards/{start:%Y/%m/%d/%H}.duckdb",
    )


def route_landing_batch(batch: LandingBatch) -> ShardRoute:
    if not isinstance(batch, LandingBatch):
        raise DiscoveryValidationError("shard routing requires a validated LandingBatch")
    return route_available_time(max(value.available_time for value in batch.observations))


def _string_array(values: Sequence[str | None]) -> pa.Array:
    return pa.array(values, type=pa.string())


class ShardedLandingCatalog:
    """6-hour metadata shards with a slim partitioned identity index and recovery journal."""

    def __init__(
        self,
        root: Path,
        *,
        landing_root: Path | None = None,
        identity_partitions: int = 16,
    ) -> None:
        if identity_partitions not in (1, 16, 64):
            raise DiscoveryValidationError("identity_partitions must be 1, 16, or 64")
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.landing_root = None if landing_root is None else Path(landing_root).resolve()
        self.manifest_path = self.root / "manifest.duckdb"
        self.identity_partitions = identity_partitions
        self.identity_paths = (
            (self.root / "identity.duckdb",)
            if identity_partitions == 1
            else tuple(
                self.root / "identity" / f"part-{ordinal:02d}.duckdb"
                for ordinal in range(identity_partitions)
            )
        )
        self.identity_path = self.identity_paths[0]
        self._initialize()

    @staticmethod
    def _connect(path: Path, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = duckdb.connect(str(path), read_only=read_only)
        connection.execute("SET enable_progress_bar = false")
        connection.execute("SET enable_progress_bar_print = false")
        return connection

    def _initialize(self) -> None:
        with self._connect(self.manifest_path) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS catalog_config (
                    key VARCHAR PRIMARY KEY,
                    value VARCHAR NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shards (
                    shard_id VARCHAR PRIMARY KEY,
                    start_available_time VARCHAR NOT NULL,
                    end_available_time VARCHAR NOT NULL,
                    relative_path VARCHAR NOT NULL UNIQUE,
                    min_available_time VARCHAR NOT NULL,
                    max_available_time VARCHAR NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch_journal (
                    landing_batch_id VARCHAR PRIMARY KEY,
                    shard_id VARCHAR NOT NULL,
                    state VARCHAR NOT NULL,
                    batch_record_json VARCHAR NOT NULL,
                    files_json VARCHAR NOT NULL,
                    quality_report_id VARCHAR NOT NULL,
                    quality_record_json VARCHAR NOT NULL,
                    landed_at_utc VARCHAR NOT NULL,
                    last_error VARCHAR
                );
                CREATE TABLE IF NOT EXISTS pending_identities (
                    landing_batch_id VARCHAR NOT NULL,
                    source_identity VARCHAR NOT NULL,
                    observation_id VARCHAR NOT NULL,
                    immutable_market_semantic_fingerprint VARCHAR NOT NULL,
                    authoritative_received_time VARCHAR,
                    authoritative_available_time VARCHAR NOT NULL,
                    PRIMARY KEY (landing_batch_id, source_identity)
                );
                CREATE TABLE IF NOT EXISTS pending_receipts (
                    landing_batch_id VARCHAR NOT NULL,
                    receipt_id VARCHAR NOT NULL,
                    source_identity VARCHAR NOT NULL,
                    immutable_market_semantic_fingerprint VARCHAR NOT NULL,
                    observation_id VARCHAR NOT NULL,
                    classification VARCHAR NOT NULL,
                    receipt_record_json VARCHAR NOT NULL,
                    received_time VARCHAR,
                    available_time VARCHAR NOT NULL,
                    PRIMARY KEY (landing_batch_id, receipt_id)
                );
                """
            )
            configured = connection.execute(
                "SELECT value FROM catalog_config WHERE key = 'identity_partitions'"
            ).fetchone()
            if configured is None:
                connection.execute(
                    "INSERT INTO catalog_config VALUES ('identity_partitions', ?)",
                    [str(self.identity_partitions)],
                )
            elif configured[0] != str(self.identity_partitions):
                raise DiscoveryValidationError(
                    f"catalog uses {configured[0]} identity partitions, not {self.identity_partitions}"
                )
        for path in self.identity_paths:
            with self._connect(path) as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS event_identities (
                        source_identity VARCHAR PRIMARY KEY,
                        observation_id VARCHAR NOT NULL,
                        landing_batch_id VARCHAR NOT NULL,
                        shard_id VARCHAR NOT NULL,
                        immutable_market_semantic_fingerprint VARCHAR NOT NULL,
                        authoritative_received_time VARCHAR,
                        authoritative_available_time VARCHAR NOT NULL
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
                    """
                )

    def _identity_partition(self, source_identity: str) -> int:
        if self.identity_partitions == 1:
            return 0
        digest = source_identity.rpartition(":")[2]
        try:
            return int(digest[:16], 16) % self.identity_partitions
        except ValueError:
            return int.from_bytes(
                hashlib.sha256(source_identity.encode("utf-8")).digest()[:8], "big"
            ) % self.identity_partitions

    def _partition_table(self, table: pa.Table) -> dict[int, pa.Table]:
        indices: dict[int, list[int]] = {}
        for ordinal, source_identity in enumerate(table["source_identity"].to_pylist()):
            indices.setdefault(self._identity_partition(source_identity), []).append(ordinal)
        return {
            partition: table.take(pa.array(ordinals, type=pa.int64()))
            for partition, ordinals in indices.items()
        }

    def _shard_path(self, route: ShardRoute) -> Path:
        return resolve_relative_path(self.root, route.relative_path)

    def _initialize_shard(self, path: Path) -> None:
        with self._connect(path) as connection:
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
                """
            )

    @staticmethod
    def _receipt_row(
        observation: Any,
        classification: str,
        *,
        landing_batch_id: str,
        acquisition_reference: str,
        producer_identity: str | None,
    ) -> dict[str, str | None]:
        fingerprint = observation.immutable_market_semantic_fingerprint
        record = {
            "schema_version": 1,
            "source_identity": observation.source_identity,
            "immutable_market_semantic_fingerprint": fingerprint,
            "observation_id": observation.observation_id,
            "received_time": observation.received_time,
            "available_time": observation.available_time,
            "source_ordinal": observation.source_ordinal,
            "landing_batch_id": landing_batch_id,
            "acquisition_reference": acquisition_reference,
            "producer_identity": producer_identity,
            "classification": classification,
        }
        return {
            "receipt_id": semantic_id("event-receipt", record),
            "source_identity": observation.source_identity,
            "immutable_market_semantic_fingerprint": fingerprint,
            "observation_id": observation.observation_id,
            "classification": classification,
            "receipt_record_json": _json(record),
            "received_time": observation.received_time,
            "available_time": observation.available_time,
        }

    def classify_existing_receptions(self, observations: Sequence[Any]) -> tuple[str | None, ...]:
        if not observations:
            return ()
        grouped: dict[int, list[tuple[int, Any]]] = {}
        for ordinal, observation in enumerate(observations):
            grouped.setdefault(self._identity_partition(observation.source_identity), []).append(
                (ordinal, observation)
            )
        by_ordinal: dict[int, tuple[Any, ...]] = {}
        for partition, values in grouped.items():
            incoming = pa.table(
                {
                    "ordinal": [value[0] for value in values],
                    "source_identity": _string_array([value[1].source_identity for value in values]),
                    "observation_id": _string_array([value[1].observation_id for value in values]),
                }
            )
            with self._connect(self.identity_paths[partition]) as connection:
                connection.register("_d2_v2_reception_batch", incoming)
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
                        FROM _d2_v2_reception_batch incoming
                        LEFT JOIN event_identities existing USING (source_identity)
                        ORDER BY incoming.ordinal
                        """
                    ).fetchall()
                finally:
                    connection.unregister("_d2_v2_reception_batch")
            by_ordinal.update((int(value[0]), value) for value in rows)
        output: list[str | None] = []
        for ordinal, observation in enumerate(observations):
            _, existing_id, existing_fingerprint, known_receipt = by_ordinal[ordinal]
            if existing_id is None:
                output.append(None)
            elif existing_id == observation.observation_id or known_receipt:
                output.append("DUPLICATE_IDENTICAL_RECEPTION")
            elif existing_fingerprint != observation.immutable_market_semantic_fingerprint:
                raise IdentityConflictError(
                    "source event identity conflicts with previously cataloged immutable market content"
                )
            else:
                output.append("RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE")
        return tuple(output)

    def _prepare(
        self,
        batch: LandingBatch,
        files: Sequence[LandedFile],
        *,
        landed_at_utc: str,
        retransmission_receipts: Sequence[tuple[Any, str]],
    ) -> None:
        route = route_landing_batch(batch)
        batch_record = {**batch.registration_record(), "created_at_utc": batch.created_at_utc}
        file_records = [value.to_record() for value in sorted(files, key=lambda value: value.relative_path)]
        quality_record = batch.quality_report.to_record()
        identity_rows = pa.table(
            {
                "landing_batch_id": _string_array([batch.landing_batch_id] * len(batch.observations)),
                "source_identity": _string_array([value.source_identity for value in batch.observations]),
                "observation_id": _string_array([value.observation_id for value in batch.observations]),
                "immutable_market_semantic_fingerprint": _string_array(
                    [value.immutable_market_semantic_fingerprint for value in batch.observations]
                ),
                "authoritative_received_time": _string_array([value.received_time for value in batch.observations]),
                "authoritative_available_time": _string_array([value.available_time for value in batch.observations]),
            }
        )
        receipts = [
            self._receipt_row(
                value,
                "AUTHORITATIVE_FIRST_RECEPTION",
                landing_batch_id=batch.landing_batch_id,
                acquisition_reference=batch.source_provenance.acquisition_reference,
                producer_identity=batch.source_provenance.producer_identity,
            )
            for value in batch.observations
        ]
        receipts.extend(
            self._receipt_row(
                value,
                classification,
                landing_batch_id=batch.landing_batch_id,
                acquisition_reference=batch.source_provenance.acquisition_reference,
                producer_identity=batch.source_provenance.producer_identity,
            )
            for value, classification in retransmission_receipts
        )
        unique_receipts: dict[str, dict[str, str | None]] = {}
        for receipt in receipts:
            receipt_id = str(receipt["receipt_id"])
            previous = unique_receipts.get(receipt_id)
            if previous is not None and previous != receipt:
                raise IdentityConflictError("event receipt audit identity collision")
            unique_receipts[receipt_id] = receipt
        receipt_rows = pa.table(
            {
                "landing_batch_id": _string_array([batch.landing_batch_id] * len(unique_receipts)),
                "receipt_id": _string_array(list(unique_receipts)),
                "source_identity": _string_array([str(value["source_identity"]) for value in unique_receipts.values()]),
                "immutable_market_semantic_fingerprint": _string_array(
                    [str(value["immutable_market_semantic_fingerprint"]) for value in unique_receipts.values()]
                ),
                "observation_id": _string_array([str(value["observation_id"]) for value in unique_receipts.values()]),
                "classification": _string_array([str(value["classification"]) for value in unique_receipts.values()]),
                "receipt_record_json": _string_array([str(value["receipt_record_json"]) for value in unique_receipts.values()]),
                "received_time": _string_array([value["received_time"] for value in unique_receipts.values()]),
                "available_time": _string_array([str(value["available_time"]) for value in unique_receipts.values()]),
            }
        )
        expected = (
            route.shard_id,
            _json(batch_record),
            _json(file_records),
            batch.quality_report_id,
            _json(quality_record),
        )
        with self._connect(self.manifest_path) as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                existing = connection.execute(
                    """
                    SELECT shard_id, batch_record_json, files_json,
                           quality_report_id, quality_record_json
                    FROM batch_journal WHERE landing_batch_id = ?
                    """,
                    [batch.landing_batch_id],
                ).fetchone()
                if existing is not None:
                    if tuple(existing) != expected:
                        raise IdentityConflictError("landing batch journal identity conflicts with requested content")
                    connection.execute("COMMIT")
                    return
                connection.execute(
                    "INSERT INTO batch_journal VALUES (?, ?, 'PREPARED', ?, ?, ?, ?, ?, NULL)",
                    [batch.landing_batch_id, *expected, utc_text(landed_at_utc, field="landed_at_utc")],
                )
                connection.register("_d2_v2_pending_identities", identity_rows)
                connection.register("_d2_v2_pending_receipts", receipt_rows)
                try:
                    connection.execute("INSERT INTO pending_identities SELECT * FROM _d2_v2_pending_identities")
                    connection.execute("INSERT INTO pending_receipts SELECT * FROM _d2_v2_pending_receipts")
                finally:
                    connection.unregister("_d2_v2_pending_identities")
                    connection.unregister("_d2_v2_pending_receipts")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def _journal(self, landing_batch_id: str) -> tuple[Any, ...]:
        with self._connect(self.manifest_path) as connection:
            row = connection.execute(
                """
                SELECT shard_id, state, batch_record_json, files_json,
                       quality_report_id, quality_record_json, landed_at_utc
                FROM batch_journal WHERE landing_batch_id = ?
                """,
                [landing_batch_id],
            ).fetchone()
        if row is None:
            raise KeyError(landing_batch_id)
        return row

    def _set_state(self, landing_batch_id: str, state: str) -> None:
        if state not in _STATES:
            raise ValueError(state)
        with self._connect(self.manifest_path) as connection:
            connection.execute(
                "UPDATE batch_journal SET state = ?, last_error = NULL WHERE landing_batch_id = ?",
                [state, landing_batch_id],
            )

    def _record_error(self, landing_batch_id: str, error: Exception) -> None:
        with self._connect(self.manifest_path) as connection:
            connection.execute(
                "UPDATE batch_journal SET last_error = ? WHERE landing_batch_id = ?",
                [f"{type(error).__name__}: {error}", landing_batch_id],
            )

    def _commit_shard(self, landing_batch_id: str) -> None:
        shard_id, _, batch_json, files_json, quality_report_id, quality_json, landed_at = self._journal(landing_batch_id)
        batch_record = json.loads(batch_json)
        files = [LandedFile.from_record(value) for value in json.loads(files_json)]
        route = route_available_time(batch_record["max_available_time"])
        if route.shard_id != shard_id:
            raise DiscoveryValidationError("journal shard does not match batch max available_time")
        path = self._shard_path(route)
        self._initialize_shard(path)
        with self._connect(path) as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                existing = connection.execute(
                    "SELECT batch_record_json FROM landing_batches WHERE landing_batch_id = ?",
                    [landing_batch_id],
                ).fetchone()
                if existing is not None:
                    if existing[0] != batch_json:
                        raise IdentityConflictError("shard landing batch conflicts with journal content")
                    stored = connection.execute(
                        """
                        SELECT f.file_record_json FROM batch_files bf
                        JOIN dataset_files f USING (file_id)
                        WHERE bf.landing_batch_id = ? ORDER BY bf.file_ordinal
                        """,
                        [landing_batch_id],
                    ).fetchall()
                    if [json.loads(value[0]) for value in stored] != [value.to_record() for value in files]:
                        raise IdentityConflictError("shard file set conflicts with journal content")
                else:
                    connection.execute(
                        "INSERT INTO landing_batches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            landing_batch_id,
                            batch_record["semantic_content_identity"],
                            batch_record["schema_identity"],
                            batch_record["row_count"],
                            batch_record["quality"]["transport"]["status"],
                            batch_json,
                            batch_record["created_at_utc"],
                            landed_at,
                        ],
                    )
                    connection.execute(
                        "INSERT INTO quality_reports VALUES (?, ?, ?, ?)",
                        [quality_report_id, landing_batch_id, batch_record["quality"]["transport"]["status"], quality_json],
                    )
                    for ordinal, file in enumerate(files):
                        connection.execute(
                            "INSERT INTO dataset_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            [
                                file.file_id,
                                landing_batch_id,
                                file.relative_path,
                                file.sha256,
                                file.byte_size,
                                file.row_count,
                                file.schema_identity,
                                file.semantic_content_identity,
                                file.observation_kind,
                                file.quality_status.value,
                                _json(file.to_record()),
                            ],
                        )
                        connection.execute(
                            "INSERT INTO batch_files VALUES (?, ?, ?)",
                            [landing_batch_id, file.file_id, ordinal],
                        )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        with self._connect(self.manifest_path) as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                existing = connection.execute(
                    "SELECT min_available_time, max_available_time FROM shards WHERE shard_id = ?",
                    [route.shard_id],
                ).fetchone()
                if existing is None:
                    connection.execute(
                        "INSERT INTO shards VALUES (?, ?, ?, ?, ?, ?)",
                        [
                            route.shard_id,
                            route.start_available_time,
                            route.end_available_time,
                            route.relative_path,
                            batch_record["min_available_time"],
                            batch_record["max_available_time"],
                        ],
                    )
                else:
                    connection.execute(
                        "UPDATE shards SET min_available_time = ?, max_available_time = ? WHERE shard_id = ?",
                        [
                            min(existing[0], batch_record["min_available_time"]),
                            max(existing[1], batch_record["max_available_time"]),
                            route.shard_id,
                        ],
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    @staticmethod
    def _apply_receipts(connection: duckdb.DuckDBPyConnection, table: str) -> None:
        conflict = connection.execute(
            f"""
            SELECT 1 FROM {table} incoming
            JOIN event_receipts existing USING (receipt_id)
            WHERE existing.receipt_record_json <> incoming.receipt_record_json
            LIMIT 1
            """
        ).fetchone()
        if conflict is not None:
            raise IdentityConflictError("event receipt audit identity collision")
        connection.execute(
            f"""
            INSERT INTO event_receipts
            SELECT incoming.receipt_id, incoming.source_identity,
                   incoming.immutable_market_semantic_fingerprint,
                   incoming.observation_id, incoming.landing_batch_id,
                   incoming.classification, incoming.receipt_record_json
            FROM {table} incoming
            ANTI JOIN event_receipts existing USING (receipt_id)
            """
        )
        connection.execute(
            f"""
            WITH candidates AS (
                SELECT source_identity, observation_id, received_time, available_time
                FROM {table}
                UNION ALL
                SELECT existing.source_identity, existing.observation_id,
                       existing.authoritative_received_time, existing.authoritative_available_time
                FROM event_identities existing
                SEMI JOIN {table} incoming USING (source_identity)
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

    def _commit_identity(self, landing_batch_id: str) -> None:
        shard_id, *_ = self._journal(landing_batch_id)
        with self._connect(self.manifest_path) as manifest:
            identities = manifest.execute(
                """
                SELECT source_identity, observation_id, landing_batch_id,
                       immutable_market_semantic_fingerprint,
                       authoritative_received_time, authoritative_available_time
                FROM pending_identities WHERE landing_batch_id = ?
                """,
                [landing_batch_id],
            ).to_arrow_table()
            receipts = manifest.execute(
                """
                SELECT receipt_id, source_identity, immutable_market_semantic_fingerprint,
                       observation_id, landing_batch_id, classification, receipt_record_json,
                       received_time, available_time
                FROM pending_receipts WHERE landing_batch_id = ?
                """,
                [landing_batch_id],
            ).to_arrow_table()
        if not identities.num_rows or not receipts.num_rows:
            raise DiscoveryValidationError("journal is missing pending global identity rows")
        identities_by_partition = self._partition_table(identities)
        receipts_by_partition = self._partition_table(receipts)
        for partition, identity_rows in identities_by_partition.items():
            with self._connect(self.identity_paths[partition], read_only=True) as connection:
                connection.register("_d2_v2_identity_preflight", identity_rows)
                try:
                    conflict = connection.execute(
                        """
                        SELECT 1 FROM _d2_v2_identity_preflight incoming
                        JOIN event_identities existing USING (source_identity)
                        WHERE existing.immutable_market_semantic_fingerprint <>
                                  incoming.immutable_market_semantic_fingerprint
                           OR existing.landing_batch_id <> incoming.landing_batch_id
                        LIMIT 1
                        """
                    ).fetchone()
                finally:
                    connection.unregister("_d2_v2_identity_preflight")
            if conflict is not None:
                raise IdentityConflictError(
                    "source event identity conflicts with a committed authoritative landing"
                )
        for partition in sorted(identities_by_partition.keys() | receipts_by_partition.keys()):
            identity_rows = identities_by_partition.get(partition, identities.slice(0, 0))
            receipt_rows = receipts_by_partition.get(partition, receipts.slice(0, 0))
            with self._connect(self.identity_paths[partition]) as connection:
                connection.execute("BEGIN TRANSACTION")
                connection.register("_d2_v2_identity_commit", identity_rows)
                connection.register("_d2_v2_receipt_commit", receipt_rows)
                try:
                    conflict = connection.execute(
                        """
                        SELECT 1 FROM _d2_v2_identity_commit incoming
                        JOIN event_identities existing USING (source_identity)
                        WHERE existing.immutable_market_semantic_fingerprint <>
                                  incoming.immutable_market_semantic_fingerprint
                           OR existing.landing_batch_id <> incoming.landing_batch_id
                        LIMIT 1
                        """
                    ).fetchone()
                    if conflict is not None:
                        raise IdentityConflictError(
                            "source event identity conflicts with a committed authoritative landing"
                        )
                    connection.execute(
                        """
                        INSERT INTO event_identities
                        SELECT incoming.source_identity, incoming.observation_id,
                               incoming.landing_batch_id, ?,
                               incoming.immutable_market_semantic_fingerprint,
                               incoming.authoritative_received_time,
                               incoming.authoritative_available_time
                        FROM _d2_v2_identity_commit incoming
                        ANTI JOIN event_identities existing USING (source_identity)
                        """,
                        [shard_id],
                    )
                    self._apply_receipts(connection, "_d2_v2_receipt_commit")
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
                finally:
                    connection.unregister("_d2_v2_identity_commit")
                    connection.unregister("_d2_v2_receipt_commit")

    def _finish(self, landing_batch_id: str) -> None:
        with self._connect(self.manifest_path) as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    "UPDATE batch_journal SET state = 'COMMITTED', last_error = NULL WHERE landing_batch_id = ?",
                    [landing_batch_id],
                )
                connection.execute("DELETE FROM pending_identities WHERE landing_batch_id = ?", [landing_batch_id])
                connection.execute("DELETE FROM pending_receipts WHERE landing_batch_id = ?", [landing_batch_id])
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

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
        self._prepare(
            batch,
            files,
            landed_at_utc=landed_at_utc,
            retransmission_receipts=retransmission_receipts,
        )
        try:
            if failure_hook is not None:
                failure_hook("v2_after_prepare")
            self._commit_shard(batch.landing_batch_id)
            self._set_state(batch.landing_batch_id, "SHARD_COMMITTED")
            if failure_hook is not None:
                failure_hook("v2_after_shard_commit")
            self._commit_identity(batch.landing_batch_id)
            self._set_state(batch.landing_batch_id, "IDENTITY_COMMITTED")
            if failure_hook is not None:
                failure_hook("v2_after_identity_commit")
            self._finish(batch.landing_batch_id)
            if failure_hook is not None:
                failure_hook("v2_after_commit")
        except Exception as exc:
            self._record_error(batch.landing_batch_id, exc)
            raise

    def has_recoverable_landing(self, landing_batch_id: str) -> bool:
        with self._connect(self.manifest_path) as connection:
            return connection.execute(
                "SELECT 1 FROM batch_journal WHERE landing_batch_id = ?",
                [landing_batch_id],
            ).fetchone() is not None

    def _verify_journal_files(self, landing_batch_id: str) -> None:
        if self.landing_root is None:
            raise DiscoveryValidationError("recovery requires landing_root")
        _, _, _, files_json, *_ = self._journal(landing_batch_id)
        for record in json.loads(files_json):
            file = LandedFile.from_record(record)
            path = resolve_relative_path(self.landing_root, file.relative_path)
            if not path.is_file() or path.stat().st_size != file.byte_size or _sha256_file(path) != file.sha256:
                raise DiscoveryValidationError(f"recovery cannot verify authoritative Parquet {file.relative_path}")

    def recover(self) -> tuple[str, ...]:
        with self._connect(self.manifest_path) as connection:
            batch_ids = [
                value[0]
                for value in connection.execute(
                    "SELECT landing_batch_id FROM batch_journal WHERE state <> 'COMMITTED' ORDER BY landing_batch_id"
                ).fetchall()
            ]
        recovered: list[str] = []
        for landing_batch_id in batch_ids:
            try:
                self._verify_journal_files(landing_batch_id)
                state = self.journal_state(landing_batch_id)
                if state == "PREPARED":
                    self._commit_shard(landing_batch_id)
                    self._set_state(landing_batch_id, "SHARD_COMMITTED")
                    state = "SHARD_COMMITTED"
                if state == "SHARD_COMMITTED":
                    self._commit_identity(landing_batch_id)
                    self._set_state(landing_batch_id, "IDENTITY_COMMITTED")
                    state = "IDENTITY_COMMITTED"
                if state == "IDENTITY_COMMITTED":
                    self._finish(landing_batch_id)
                recovered.append(landing_batch_id)
            except Exception as exc:
                self._record_error(landing_batch_id, exc)
                raise
        return tuple(recovered)

    def journal_state(self, landing_batch_id: str) -> str:
        with self._connect(self.manifest_path) as connection:
            row = connection.execute(
                "SELECT state FROM batch_journal WHERE landing_batch_id = ?",
                [landing_batch_id],
            ).fetchone()
        if row is None:
            raise KeyError(landing_batch_id)
        return row[0]

    def load_landing_result(self, landing_batch_id: str) -> LandingResult | None:
        with self._connect(self.manifest_path) as manifest:
            row = manifest.execute(
                """
                SELECT journal.shard_id, journal.batch_record_json, shards.relative_path
                FROM batch_journal journal JOIN shards USING (shard_id)
                WHERE journal.landing_batch_id = ? AND journal.state = 'COMMITTED'
                """,
                [landing_batch_id],
            ).fetchone()
        if row is None:
            return None
        _, batch_json, relative_path = row
        path = resolve_relative_path(self.root, relative_path)
        with self._connect(path, read_only=True) as connection:
            batch_row = connection.execute(
                "SELECT semantic_content_identity FROM landing_batches WHERE landing_batch_id = ?",
                [landing_batch_id],
            ).fetchone()
            quality_row = connection.execute(
                "SELECT report_json FROM quality_reports WHERE landing_batch_id = ?",
                [landing_batch_id],
            ).fetchone()
            file_rows = connection.execute(
                """
                SELECT files.file_record_json FROM batch_files
                JOIN dataset_files files USING (file_id)
                WHERE batch_files.landing_batch_id = ? ORDER BY batch_files.file_ordinal
                """,
                [landing_batch_id],
            ).fetchall()
        if batch_row is None or quality_row is None or not file_rows:
            raise DiscoveryValidationError("committed shard contains an incomplete landing batch")
        receipt_ids = []
        for identity_path in self.identity_paths:
            with self._connect(identity_path, read_only=True) as identity:
                receipt_ids.extend(
                    value[0]
                    for value in identity.execute(
                        """
                        SELECT receipt_id FROM event_receipts
                        WHERE landing_batch_id = ? AND classification <> 'AUTHORITATIVE_FIRST_RECEPTION'
                        """,
                        [landing_batch_id],
                    ).fetchall()
                )
        batch_record = json.loads(batch_json)
        report = parse_quality_report(json.loads(quality_row[0]))
        files = tuple(LandedFile.from_record(json.loads(value[0])) for value in file_rows)
        rows_by_lane: dict[str, int] = {}
        watermarks_by_lane: dict[str, dict[str, str]] = {}
        for file in files:
            lane = _runtime_lane_from_file(file)
            rows_by_lane[lane] = rows_by_lane.get(lane, 0) + file.row_count
            candidate = {
                "min_available_time": file.min_available_time,
                "max_available_time": file.max_available_time,
                "max_exchange_event_time": file.max_exchange_event_time,
            }
            current = watermarks_by_lane.get(lane)
            if current is None:
                watermarks_by_lane[lane] = candidate
            else:
                current["min_available_time"] = min(current["min_available_time"], candidate["min_available_time"])
                current["max_available_time"] = max(current["max_available_time"], candidate["max_available_time"])
                current["max_exchange_event_time"] = max(current["max_exchange_event_time"], candidate["max_exchange_event_time"])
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
            report.transport,
            tuple(sorted(receipt_ids)),
            tuple(sorted(batch_record["observation_ids"])),
            dict(sorted(rows_by_lane.items())),
            dict(sorted(watermarks_by_lane.items())),
            dict(sorted(retransmissions.items())),
            dict(sorted(duplicates.items())),
        )

    def quality_report_for_batch(self, landing_batch_id: str) -> tuple[str, Any]:
        with self._connect(self.manifest_path) as manifest:
            row = manifest.execute(
                """
                SELECT journal.quality_report_id, journal.quality_record_json
                FROM batch_journal journal
                WHERE journal.landing_batch_id = ? AND journal.state = 'COMMITTED'
                """,
                [landing_batch_id],
            ).fetchone()
        if row is None:
            raise DiscoveryValidationError("landing batch is missing its committed quality report")
        return row[0], parse_quality_report(json.loads(row[1]))

    def files_by_id(self, file_ids: Sequence[str]) -> tuple[LandedFile, ...]:
        if not file_ids or len(file_ids) != len(set(file_ids)):
            raise DiscoveryValidationError("snapshot file_ids must be an explicit non-empty unique set")
        with self._connect(self.manifest_path, read_only=True) as connection:
            shard_paths = [value[0] for value in connection.execute(
                "SELECT relative_path FROM shards ORDER BY start_available_time"
            ).fetchall()]
        found: dict[str, LandedFile] = {}
        for relative_path in shard_paths:
            with self._connect(resolve_relative_path(self.root, relative_path), read_only=True) as connection:
                rows = connection.execute(
                    "SELECT file_id, file_record_json FROM dataset_files WHERE file_id IN (SELECT unnest(?))",
                    [list(file_ids)],
                ).fetchall()
            found.update((file_id, LandedFile.from_record(json.loads(record))) for file_id, record in rows)
        missing = next((file_id for file_id in file_ids if file_id not in found), None)
        if missing is not None:
            raise KeyError(missing)
        return tuple(found[file_id] for file_id in file_ids)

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
        records = [
            self._receipt_row(
                value,
                classification,
                landing_batch_id=landing_batch_id,
                acquisition_reference=acquisition_reference,
                producer_identity=producer_identity,
            )
            for value, classification in receptions
        ]
        unique = {str(value["receipt_id"]): value for value in records}
        rows = pa.table(
            {
                "receipt_id": _string_array(list(unique)),
                "source_identity": _string_array([str(value["source_identity"]) for value in unique.values()]),
                "immutable_market_semantic_fingerprint": _string_array(
                    [str(value["immutable_market_semantic_fingerprint"]) for value in unique.values()]
                ),
                "observation_id": _string_array([str(value["observation_id"]) for value in unique.values()]),
                "landing_batch_id": _string_array([landing_batch_id] * len(unique)),
                "classification": _string_array([str(value["classification"]) for value in unique.values()]),
                "receipt_record_json": _string_array([str(value["receipt_record_json"]) for value in unique.values()]),
                "received_time": _string_array([value["received_time"] for value in unique.values()]),
                "available_time": _string_array([str(value["available_time"]) for value in unique.values()]),
            }
        )
        for partition, receipt_rows in sorted(self._partition_table(rows).items()):
            with self._connect(self.identity_paths[partition]) as connection:
                connection.execute("BEGIN TRANSACTION")
                connection.register("_d2_v2_receipt_only", receipt_rows)
                try:
                    conflict = connection.execute(
                        """
                        SELECT 1 FROM _d2_v2_receipt_only incoming
                        LEFT JOIN event_identities existing USING (source_identity)
                        WHERE existing.source_identity IS NULL
                           OR existing.immutable_market_semantic_fingerprint <>
                              incoming.immutable_market_semantic_fingerprint
                        LIMIT 1
                        """
                    ).fetchone()
                    if conflict is not None:
                        raise IdentityConflictError("receipt references an unknown or conflicting source identity")
                    self._apply_receipts(connection, "_d2_v2_receipt_only")
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
                finally:
                    connection.unregister("_d2_v2_receipt_only")
        return tuple(sorted(unique))

    def shards_for_available_range(self, start: str, end: str) -> tuple[ShardRoute, ...]:
        start_text = utc_microsecond_text(start, field="start_available_time")
        end_text = utc_microsecond_text(end, field="end_available_time")
        if utc_datetime(end_text, field="end_available_time") < utc_datetime(start_text, field="start_available_time"):
            raise DiscoveryValidationError("available_time range is reversed")
        with self._connect(self.manifest_path, read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT shard_id, start_available_time, end_available_time, relative_path
                FROM shards
                WHERE start_available_time <= ? AND end_available_time > ?
                  AND min_available_time <= ? AND max_available_time >= ?
                ORDER BY start_available_time
                """,
                [end_text, start_text, end_text, start_text],
            ).fetchall()
        return tuple(ShardRoute(*value) for value in rows)

    def files_for_available_range(self, start: str, end: str) -> tuple[LandedFile, ...]:
        start_text = utc_microsecond_text(start, field="start_available_time")
        end_text = utc_microsecond_text(end, field="end_available_time")
        records: list[LandedFile] = []
        for route in self.shards_for_available_range(start_text, end_text):
            with self._connect(self._shard_path(route), read_only=True) as connection:
                rows = connection.execute(
                    """
                    SELECT file_record_json FROM dataset_files
                    WHERE json_extract_string(file_record_json, '$.min_available_time') <= ?
                      AND json_extract_string(file_record_json, '$.max_available_time') >= ?
                    ORDER BY relative_path
                    """,
                    [end_text, start_text],
                ).fetchall()
            records.extend(LandedFile.from_record(json.loads(value[0])) for value in rows)
        return tuple(sorted(records, key=lambda value: value.relative_path))
