from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from backtest.discovery.data import (
    LandingBatch,
    LandingCatalog,
    ObservationEnvelope,
    ParquetLandingLayer,
    ShardedLandingCatalog,
    SourceProvenance,
    TradePayload,
    route_landing_batch,
)
from backtest.discovery.validation import DiscoveryValidationError, IdentityConflictError


class SimulatedCrash(BaseException):
    pass


PROVENANCE = SourceProvenance(
    timing_provenance="OBSERVED_LIVE",
    source_name="WORKSTATION_NORMALIZED_PUBLIC_FEED",
    source_version="workstation-normalized-public-trade-v1",
    acquisition_reference="spool-batch:test|sha256:test",
    producer_identity="workstation-release:test|runtime-release:test",
)


def observation(
    key: str,
    *,
    available: str,
    received: str | None = None,
    exchange: str = "2026-08-20T05:59:58Z",
    price: float = 60_000,
    ordinal: int = 1,
) -> ObservationEnvelope:
    return ObservationEnvelope(
        schema_version=1,
        observation_kind="TRADE",
        venue="OKX",
        market_type="PERPETUAL",
        symbol="BTCUSDT",
        instrument_id="BTC-USDT-SWAP",
        source_channel="trades",
        source_event_key=key,
        source_sequence=1,
        source_ordinal=ordinal,
        exchange_event_time=exchange,
        received_time=received or available,
        available_time=available,
        timing_provenance="OBSERVED_LIVE",
        latency_sensitive_eligible=True,
        availability_rule="WORKSTATION_POST_NORMALIZATION_CONTINUOUS_FEED_V1",
        payload=TradePayload(price=price, size=1, aggressor_side="BUY", trade_id=key),
    )


def batch(*values: ObservationEnvelope) -> LandingBatch:
    return LandingBatch(values, PROVENANCE, "2026-08-20T06:00:01Z")


def land(
    root: Path,
    value: LandingBatch,
    *,
    hook=None,
    identity_partitions: int = 16,
) -> tuple[ShardedLandingCatalog, object]:
    landing_root = root / "landing"
    catalog = ShardedLandingCatalog(
        root / "catalog",
        landing_root=landing_root,
        identity_partitions=identity_partitions,
    )
    result = ParquetLandingLayer(landing_root, catalog).land(
        value,
        landed_at_utc="2026-08-20T06:00:02Z",
        failure_hook=hook,
    )
    return catalog, result


def counts(catalog: ShardedLandingCatalog) -> tuple[int, int, int, int]:
    identities = 0
    receipts = 0
    for path in catalog.identity_paths:
        with duckdb.connect(str(path), read_only=True) as connection:
            identities += connection.execute("SELECT count(*) FROM event_identities").fetchone()[0]
            receipts += connection.execute("SELECT count(*) FROM event_receipts").fetchone()[0]
    with duckdb.connect(str(catalog.manifest_path), read_only=True) as connection:
        batches = connection.execute("SELECT count(*) FROM batch_journal WHERE state = 'COMMITTED'").fetchone()[0]
        shards = connection.execute("SELECT count(*) FROM shards").fetchone()[0]
    return identities, receipts, batches, shards


def identity_row(catalog: ShardedLandingCatalog, query: str) -> tuple[object, ...] | None:
    for path in catalog.identity_paths:
        with duckdb.connect(str(path), read_only=True) as connection:
            row = connection.execute(query).fetchone()
        if row is not None:
            return row
    return None


def test_batch_routes_atomically_by_max_available_time_and_records_real_bounds(tmp_path: Path) -> None:
    value = batch(
        observation("before", available="2026-08-20T05:59:59.999000Z"),
        observation(
            "after",
            available="2026-08-20T06:00:00.001000Z",
            received="2026-08-20T06:00:00Z",
            exchange="2026-08-20T06:00:00Z",
            ordinal=2,
        ),
    )
    assert route_landing_batch(value).shard_id == "20260820T06Z"
    catalog, result = land(tmp_path, value)
    assert sum(file.row_count for file in result.files) == 2
    routes = catalog.shards_for_available_range(
        "2026-08-20T05:59:59Z", "2026-08-20T06:00:01Z"
    )
    assert [route.shard_id for route in routes] == ["20260820T06Z"]
    with duckdb.connect(str(catalog.manifest_path), read_only=True) as connection:
        record = connection.execute(
            "SELECT batch_record_json FROM batch_journal"
        ).fetchone()[0]
    assert '"min_available_time":"2026-08-20T05:59:59.999000Z"' in record
    assert '"max_available_time":"2026-08-20T06:00:00.001000Z"' in record


def test_cross_shard_retransmission_keeps_one_authoritative_fact_and_audits_receipt(tmp_path: Path) -> None:
    first = observation("same", available="2026-08-20T05:59:59.900000Z")
    catalog, result = land(tmp_path, batch(first))
    replay = observation(
        "same",
        available="2026-08-20T06:00:00.100000Z",
        received="2026-08-20T06:00:00.090000Z",
        ordinal=2,
    )
    assert catalog.classify_existing_receptions([replay]) == (
        "RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE",
    )
    receipt_ids = catalog.register_retransmission_receipts(
        [(replay, "RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE")],
        landing_batch_id="receipt-only:test",
        acquisition_reference="spool-batch:replay|sha256:test",
        producer_identity=PROVENANCE.producer_identity,
    )
    assert len(receipt_ids) == 1
    assert sum(file.row_count for file in result.files) == 1
    assert counts(catalog) == (1, 2, 1, 1)
    authoritative = identity_row(
        catalog, "SELECT authoritative_available_time FROM event_identities"
    )[0]
    assert authoritative == first.available_time


def test_cross_shard_conflict_and_late_earlier_receipt_semantics(tmp_path: Path) -> None:
    later = observation(
        "same",
        available="2026-08-20T06:00:00.100000Z",
        received="2026-08-20T06:00:00.090000Z",
        ordinal=2,
    )
    catalog, _ = land(tmp_path, batch(later))
    conflict = observation(
        "same",
        available="2026-08-20T06:00:00.200000Z",
        received="2026-08-20T06:00:00.190000Z",
        price=60_001,
        ordinal=3,
    )
    with pytest.raises(IdentityConflictError, match="immutable market content"):
        catalog.classify_existing_receptions([conflict])
    earlier = observation(
        "same",
        available="2026-08-20T05:59:59.900000Z",
        received="2026-08-20T05:59:59.890000Z",
        ordinal=1,
    )
    assert catalog.classify_existing_receptions([earlier]) == (
        "RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE",
    )
    catalog.register_retransmission_receipts(
        [(earlier, "RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE")],
        landing_batch_id="receipt-only:late",
        acquisition_reference="spool-batch:late|sha256:test",
        producer_identity=PROVENANCE.producer_identity,
    )
    assert identity_row(
        catalog,
        "SELECT observation_id, authoritative_available_time FROM event_identities",
    ) == (earlier.observation_id, earlier.available_time)


def test_partitioned_identity_index_preserves_global_semantics(tmp_path: Path) -> None:
    values = tuple(
        observation(
            f"partition-{ordinal}",
            available="2026-08-20T05:59:59.900000Z",
            ordinal=ordinal,
        )
        for ordinal in range(1, 65)
    )
    catalog, result = land(tmp_path, batch(*values), identity_partitions=16)
    assert counts(catalog) == (64, 64, 1, 1)
    nonempty = 0
    for path in catalog.identity_paths:
        with duckdb.connect(str(path), read_only=True) as connection:
            nonempty += connection.execute("SELECT count(*) FROM event_identities").fetchone()[0] > 0
    assert nonempty > 1
    assert catalog.load_landing_result(result.landing_batch_id) == result


def test_identity_partition_is_stable_across_processes_and_pythonhashseed() -> None:
    script = (
        "from backtest.discovery.data import ShardedLandingCatalog; "
        "catalog = object.__new__(ShardedLandingCatalog); "
        "catalog.identity_partitions = 16; "
        "print(catalog._identity_partition('source-event:0123456789abcdef' + '0' * 48))"
    )
    partitions = []
    for seed in ("1", "2", "random"):
        environment = os.environ.copy()
        environment["PYTHONHASHSEED"] = seed
        partitions.append(
            subprocess.check_output(
                [sys.executable, "-c", script],
                cwd=Path(__file__).parents[2],
                env=environment,
                text=True,
            ).strip()
        )
    assert partitions == ["15", "15", "15"]


@pytest.mark.parametrize(
    "stage, expected_state",
    [
        ("v2_after_prepare", "PREPARED"),
        ("after_finalize_before_catalog", None),
        ("v2_after_shard_commit", "SHARD_COMMITTED"),
        ("v2_after_identity_commit", "IDENTITY_COMMITTED"),
        ("v2_after_commit", "COMMITTED"),
    ],
)
def test_crash_boundaries_recover_without_duplicate_fact(
    tmp_path: Path, stage: str, expected_state: str | None
) -> None:
    value = batch(observation(stage, available="2026-08-20T05:59:59.900000Z"))

    def crash(current: str) -> None:
        if current == stage:
            raise SimulatedCrash(current)

    with pytest.raises(SimulatedCrash):
        land(tmp_path, value, hook=crash)
    restarted = ShardedLandingCatalog(tmp_path / "catalog", landing_root=tmp_path / "landing")
    if expected_state is None:
        with pytest.raises(KeyError):
            restarted.journal_state(value.landing_batch_id)
    else:
        assert restarted.journal_state(value.landing_batch_id) == expected_state
        restarted.recover()
    replay = ParquetLandingLayer(tmp_path / "landing", restarted).land(
        value, landed_at_utc="2026-08-20T06:00:03Z"
    )
    assert sum(file.row_count for file in replay.files) == 1
    assert counts(restarted) == (1, 1, 1, 1)
    assert restarted.journal_state(value.landing_batch_id) == "COMMITTED"


def test_crash_during_rollover_recovers_in_new_shard(tmp_path: Path) -> None:
    value = batch(
        observation(
            "rollover",
            available="2026-08-20T06:00:00.001000Z",
            received="2026-08-20T06:00:00Z",
            exchange="2026-08-20T06:00:00Z",
        )
    )

    def crash(stage: str) -> None:
        if stage == "v2_after_shard_commit":
            raise SimulatedCrash(stage)

    with pytest.raises(SimulatedCrash):
        land(tmp_path, value, hook=crash)
    restarted = ShardedLandingCatalog(tmp_path / "catalog", landing_root=tmp_path / "landing")
    assert restarted.recover() == (value.landing_batch_id,)
    assert [route.shard_id for route in restarted.shards_for_available_range(
        "2026-08-20T06:00:00Z", "2026-08-20T06:00:01Z"
    )] == ["20260820T06Z"]
    assert counts(restarted) == (1, 1, 1, 1)


def test_failed_replay_never_commits_identity_or_catalog_fact(tmp_path: Path) -> None:
    value = batch(observation("corrupt", available="2026-08-20T05:59:59.900000Z"))

    def crash(stage: str) -> None:
        if stage == "after_finalize_before_catalog":
            raise SimulatedCrash(stage)

    with pytest.raises(SimulatedCrash):
        land(tmp_path, value, hook=crash)
    parquet = next((tmp_path / "landing").rglob("*.parquet"))
    parquet.write_bytes(b"corrupt")
    restarted = ShardedLandingCatalog(tmp_path / "catalog", landing_root=tmp_path / "landing")
    with pytest.raises(DiscoveryValidationError, match="different bytes"):
        ParquetLandingLayer(tmp_path / "landing", restarted).land(
            value, landed_at_utc="2026-08-20T06:00:03Z"
        )
    assert counts(restarted) == (0, 0, 0, 0)


def test_range_discovery_reads_only_intersecting_shards(tmp_path: Path) -> None:
    catalog, first = land(
        tmp_path,
        batch(observation("first", available="2026-08-20T01:00:00Z", exchange="2026-08-20T01:00:00Z")),
    )
    second = batch(
        observation("second", available="2026-08-20T13:00:00Z", exchange="2026-08-20T13:00:00Z")
    )
    ParquetLandingLayer(tmp_path / "landing", catalog).land(
        second, landed_at_utc="2026-08-20T13:00:01Z"
    )
    files = catalog.files_for_available_range(
        "2026-08-20T00:30:00Z", "2026-08-20T01:30:00Z"
    )
    assert [file.file_id for file in files] == [first.files[0].file_id]
    assert [route.shard_id for route in catalog.shards_for_available_range(
        "2026-08-20T12:30:00Z", "2026-08-20T13:30:00Z"
    )] == ["20260820T12Z"]


def test_legacy_monolithic_catalog_remains_available(tmp_path: Path) -> None:
    catalog = LandingCatalog(tmp_path / "legacy.duckdb")
    assert catalog.classify_existing_receptions(
        [observation("legacy", available="2026-08-20T01:00:00Z")]
    ) == (None,)
