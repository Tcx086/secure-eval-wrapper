from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import duckdb
import pyarrow.parquet as pq
import pytest

from backtest.discovery import DatasetSnapshot, DiscoveryValidationError, IdentityConflictError
from backtest.discovery.causal_time import validate_input_availability
from backtest.discovery.identity import semantic_id
from backtest.discovery.data import (
    BookLevel,
    BookUpdate,
    FundingPayload,
    LandingBatch,
    LandingCatalog,
    LiquidationPayload,
    ObservationEnvelope,
    OpenInterestPayload,
    OrderBookDeltaPayload,
    OrderBookSnapshotPayload,
    ParquetLandingLayer,
    QualityStatus,
    ReferencePricePayload,
    SourceProvenance,
    TradePayload,
    analyze_observations,
    freeze_dataset_snapshot,
    instrument_identity,
    resolve_relative_path,
    safe_partition_value,
    table_to_observations,
    observations_to_table,
    verify_dataset_snapshot,
)


BASE_TIME = "2026-01-01T00:00:00.123456Z"
RECEIVED_TIME = "2026-01-01T00:00:00.223456Z"
AVAILABLE_TIME = "2026-01-01T00:00:00.323456Z"


def make_observation(**overrides: object) -> ObservationEnvelope:
    values: dict[str, object] = {
        "schema_version": 1,
        "observation_kind": "TRADE",
        "venue": "FIXTURE",
        "market_type": "PERPETUAL",
        "symbol": "BTC/USDT",
        "instrument_id": "BTC-USDT-SWAP",
        "source_channel": "trades",
        "source_event_key": "trade-1",
        "source_sequence": 10,
        "source_ordinal": 1,
        "exchange_event_time": BASE_TIME,
        "received_time": RECEIVED_TIME,
        "available_time": AVAILABLE_TIME,
        "timing_provenance": "OBSERVED_LIVE",
        "latency_sensitive_eligible": True,
        "availability_rule": "observed receive time plus explicit normalization delay",
        "payload": TradePayload(price=100.25, size=2.5, aggressor_side="BUY", trade_id="trade-1"),
    }
    values.update(overrides)
    return ObservationEnvelope(**values)  # type: ignore[arg-type]


def provenance(mode: str = "OBSERVED_LIVE") -> SourceProvenance:
    return SourceProvenance(
        timing_provenance=mode,
        source_name="synthetic-fixture-feed",
        source_version="1",
        acquisition_reference="fixture-batch",
        producer_identity="fixture-producer:v1",
    )


def make_batch(observations: list[ObservationEnvelope], *, mode: str = "OBSERVED_LIVE") -> LandingBatch:
    return LandingBatch(
        observations=observations,
        source_provenance=provenance(mode),
        created_at_utc="2026-01-01T00:01:00Z",
    )


def landing(tmp_path: Path, observations: list[ObservationEnvelope]) -> tuple[LandingCatalog, ParquetLandingLayer, LandingBatch]:
    catalog = LandingCatalog(tmp_path / "catalog.duckdb")
    layer = ParquetLandingLayer(tmp_path / "landing", catalog)
    return catalog, layer, make_batch(observations)


def test_observation_identity_is_deterministic_and_semantic_change_changes_it() -> None:
    first = make_observation()
    same = make_observation()
    changed = make_observation(payload=TradePayload(price=100.5, size=2.5))
    assert first.observation_id == same.observation_id
    assert first.observation_id != changed.observation_id
    assert first.observation_id.startswith("observation:")


def test_instrument_identity_distinguishes_venue_market_and_instrument() -> None:
    baseline = make_observation().instrument_identity
    assert baseline != make_observation(venue="OKX").instrument_identity
    assert baseline != make_observation(market_type="SPOT", instrument_id="BTC-USDT").instrument_identity
    assert baseline != make_observation(instrument_id="BTC-USDT-QUARTERLY").instrument_identity
    assert baseline == instrument_identity(venue="FIXTURE", market_type="PERPETUAL", symbol="BTC/USDT", instrument_id="BTC-USDT-SWAP")


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("TRADE", TradePayload(price=1, size=2, aggressor_side="SELL", trade_id="t")),
        ("ORDER_BOOK_SNAPSHOT", OrderBookSnapshotPayload(bids=[BookLevel(100, 2), BookLevel(99, 1)], asks=[BookLevel(102, 1), BookLevel(101, 2)], depth_limit=2)),
        ("ORDER_BOOK_DELTA", OrderBookDeltaPayload(updates=[BookUpdate("BID", 100, 0), BookUpdate("ASK", 101, 3)])),
        ("OPEN_INTEREST", OpenInterestPayload(open_interest=1000, unit="CONTRACTS")),
        ("FUNDING", FundingPayload(funding_rate=-0.0001, funding_interval_seconds=28800, next_funding_time="2026-01-01T08:00:00Z")),
        ("LIQUIDATION", LiquidationPayload(side="SELL", price=99, size=4, unit="BASE_ASSET")),
        ("REFERENCE_PRICE", ReferencePricePayload(reference_type="MARK", price=100)),
    ],
)
def test_all_supported_factual_payloads_round_trip_records(kind: str, payload: object) -> None:
    observation = make_observation(observation_kind=kind, payload=payload)
    assert ObservationEnvelope.from_record(observation.to_record()) == observation
    content_identity = semantic_id("observation-content", [observation.to_record()])
    table = observations_to_table(
        [observation], semantic_content_identity=content_identity
    )
    assert table_to_observations(table) == (observation,)


def test_book_snapshot_is_deterministically_ordered_and_crossing_is_not_repaired() -> None:
    payload = OrderBookSnapshotPayload(
        bids=[BookLevel(99, 1), BookLevel(102, 1)],
        asks=[BookLevel(101, 1), BookLevel(103, 1)],
    )
    assert [level.price for level in payload.bids] == [102, 99]
    assert [level.price for level in payload.asks] == [101, 103]
    analysis = analyze_observations([make_observation(observation_kind="ORDER_BOOK_SNAPSHOT", payload=payload)])
    assert analysis.summary.crossed_book_snapshots == 1
    assert analysis.summary.status is QualityStatus.DEGRADED


def test_book_delta_allows_zero_size_level_deletion() -> None:
    payload = OrderBookDeltaPayload(updates=[BookUpdate(side="BID", price=99, size=0)])
    assert payload.updates[0].size == 0


def test_payload_specific_validation_fails_closed() -> None:
    with pytest.raises(TypeError):
        OpenInterestPayload(open_interest=1)  # type: ignore[call-arg]
    with pytest.raises(DiscoveryValidationError):
        FundingPayload(funding_rate="0.1")  # type: ignore[arg-type]
    with pytest.raises(DiscoveryValidationError):
        LiquidationPayload(side="LONG", price=1, size=1, unit="USD")
    with pytest.raises(DiscoveryValidationError):
        ReferencePricePayload(reference_type="BASIS", price=1)


def test_unknown_kind_unknown_fields_and_incompatible_payload_are_rejected() -> None:
    with pytest.raises(DiscoveryValidationError, match="unknown observation kind"):
        make_observation(observation_kind="QUOTE")
    record = make_observation().to_record()
    record["mystery"] = True
    with pytest.raises(DiscoveryValidationError, match="unknown fields"):
        ObservationEnvelope.from_record(record)
    with pytest.raises(DiscoveryValidationError, match="incompatible"):
        make_observation(observation_kind="FUNDING", payload=TradePayload(1, 1))


def test_unknown_schema_venue_market_and_malformed_identity_are_rejected() -> None:
    with pytest.raises(DiscoveryValidationError, match="unsupported"):
        make_observation(schema_version=2)
    with pytest.raises(DiscoveryValidationError, match="unknown venue"):
        make_observation(venue="UNKNOWN")
    with pytest.raises(DiscoveryValidationError, match="unknown market type"):
        make_observation(market_type="SWAP")
    with pytest.raises(DiscoveryValidationError, match="malformed semantic identity"):
        make_observation(observation_id="random-id")
    with pytest.raises(DiscoveryValidationError, match="source_event_key"):
        make_observation(source_event_key=" ")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_numbers_are_rejected(value: float) -> None:
    with pytest.raises(DiscoveryValidationError, match="finite"):
        TradePayload(price=value, size=1)


def test_negative_or_zero_prices_and_numeric_strings_are_rejected() -> None:
    with pytest.raises(DiscoveryValidationError, match="positive"):
        TradePayload(price=-1, size=1)
    with pytest.raises(DiscoveryValidationError, match="positive"):
        TradePayload(price=1, size=0)
    with pytest.raises(DiscoveryValidationError, match="strings are not coerced"):
        TradePayload(price="1", size=1)  # type: ignore[arg-type]


def test_timezone_naive_and_excess_timestamp_precision_are_rejected() -> None:
    with pytest.raises(DiscoveryValidationError, match="timezone-aware"):
        make_observation(exchange_event_time="2026-01-01T00:00:00")
    with pytest.raises(DiscoveryValidationError, match="microsecond"):
        make_observation(exchange_event_time="2026-01-01T00:00:00.1234567Z")
    with pytest.raises(DiscoveryValidationError, match="microsecond"):
        make_observation(exchange_event_time="2026-01-01 00:00:00.1234567+00:00")


def test_observed_live_requires_receive_and_causal_availability_order() -> None:
    with pytest.raises(DiscoveryValidationError, match="requires received_time"):
        make_observation(received_time=None)
    with pytest.raises(DiscoveryValidationError, match="must not precede received_time"):
        make_observation(available_time="2026-01-01T00:00:00.200000Z")


def test_historical_missing_receive_is_explicitly_latency_ineligible() -> None:
    historical = make_observation(
        received_time=None,
        timing_provenance="EXCHANGE_ARCHIVE",
        latency_sensitive_eligible=False,
        availability_rule="archive publication time supplied by fixture",
    )
    analysis = analyze_observations([historical])
    assert analysis.summary.missing_receive_times == 1
    assert analysis.summary.latency_ineligible_observations == 1
    with pytest.raises(DiscoveryValidationError, match="cannot claim"):
        make_observation(received_time=None, timing_provenance="REST_HISTORICAL", latency_sensitive_eligible=True)


def test_d1_causal_time_compatibility() -> None:
    d1_observation = make_observation().as_d1_causal_observation()
    validate_input_availability(d1_observation, evaluation_time="2026-01-01T00:00:01Z")
    with pytest.raises(DiscoveryValidationError, match="not available"):
        validate_input_availability(d1_observation, evaluation_time="2026-01-01T00:00:00.300000Z")


def test_duplicate_identical_is_idempotent_and_conflict_fails_closed() -> None:
    observation = make_observation()
    batch = make_batch([observation, observation])
    assert len(batch.observations) == 1
    assert batch.quality.duplicate_identical_events == 1
    assert batch.quality.status is QualityStatus.DEGRADED
    conflicting = make_observation(payload=TradePayload(price=101, size=2.5))
    with pytest.raises(IdentityConflictError, match="conflicting"):
        make_batch([observation, conflicting])


def test_sequence_gap_regression_duplicate_and_late_arrival_diagnostics() -> None:
    observations = [
        make_observation(source_event_key="a", source_sequence=1, source_ordinal=1, exchange_event_time="2026-01-01T00:00:02Z", received_time="2026-01-01T00:00:02.1Z", available_time="2026-01-01T00:00:02.1Z"),
        make_observation(source_event_key="b", source_sequence=3, source_ordinal=2, exchange_event_time="2026-01-01T00:00:01Z", received_time="2026-01-01T00:00:02.2Z", available_time="2026-01-01T00:00:02.2Z"),
        make_observation(source_event_key="c", source_sequence=3, source_ordinal=3, exchange_event_time="2026-01-01T00:00:03Z", received_time="2026-01-01T00:00:03.1Z", available_time="2026-01-01T00:00:03.1Z"),
        make_observation(source_event_key="d", source_sequence=2, source_ordinal=4, exchange_event_time="2026-01-01T00:00:04Z", received_time="2026-01-01T00:00:04.1Z", available_time="2026-01-01T00:00:04.1Z"),
    ]
    quality = analyze_observations(observations).summary
    assert quality.sequence_gaps == 1
    assert quality.missing_sequence_values == 1
    assert quality.duplicate_sequences == 1
    assert quality.sequence_regressions == 1
    assert quality.late_arrivals == 1
    assert quality.status is QualityStatus.DEGRADED


def test_safe_partition_and_path_traversal_protection(tmp_path: Path) -> None:
    encoded = safe_partition_value("BTC/USDT:PERP")
    assert "/" not in encoded and ":" not in encoded
    root = tmp_path / "root"
    assert resolve_relative_path(root, "observations/file.parquet").is_relative_to(root.resolve())
    with pytest.raises(DiscoveryValidationError, match="absolute|contain"):
        resolve_relative_path(root, "../escape.parquet")
    with pytest.raises(DiscoveryValidationError, match="absolute|contain"):
        resolve_relative_path(root, str((tmp_path / "escape.parquet").resolve()))


def test_parquet_landing_round_trip_catalog_and_idempotency(tmp_path: Path) -> None:
    catalog, layer, batch = landing(tmp_path, [make_observation()])
    first = layer.land(batch, landed_at_utc="2026-01-01T00:02:00Z")
    second = layer.land(batch, landed_at_utc="2026-01-01T00:03:00Z")
    assert first == second
    assert len(first.files) == 1
    file = first.files[0]
    assert "BTC/USDT" not in file.relative_path
    path = tmp_path / "landing" / file.relative_path
    observations = table_to_observations(pq.ParquetFile(path).read())
    assert observations == (make_observation(),)
    with duckdb.connect(str(tmp_path / "catalog.duckdb"), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM landing_batches").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM dataset_files").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM quality_reports").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM event_identities").fetchone()[0] == 1
    assert catalog.file_by_id(file.file_id) == file


def test_identical_input_has_same_semantic_and_byte_identity_across_roots(tmp_path: Path) -> None:
    batch = make_batch([make_observation()])
    results = []
    for name in ("left", "right"):
        catalog = LandingCatalog(tmp_path / name / "catalog.duckdb")
        layer = ParquetLandingLayer(tmp_path / name / "landing", catalog)
        results.append(layer.land(batch, landed_at_utc="2026-01-01T00:02:00Z"))
    assert results[0].semantic_content_identity == results[1].semantic_content_identity
    assert results[0].files[0].semantic_content_identity == results[1].files[0].semantic_content_identity
    assert results[0].files[0].sha256 == results[1].files[0].sha256


def test_conflicting_batch_file_registration_fails(tmp_path: Path) -> None:
    catalog, layer, batch = landing(tmp_path, [make_observation()])
    result = layer.land(batch, landed_at_utc="2026-01-01T00:02:00Z")
    conflict = replace(result.files[0], sha256="f" * 64, file_id="")
    with pytest.raises(IdentityConflictError, match="file set"):
        catalog.register_landing(batch, [conflict], landed_at_utc="2026-01-01T00:03:00Z")


@pytest.mark.parametrize("failure_stage", ["after_stage_validation", "after_finalize_before_catalog", "during_catalog_transaction"])
def test_atomic_failure_leaves_no_completed_batch_or_parquet(tmp_path: Path, failure_stage: str) -> None:
    catalog, layer, batch = landing(tmp_path, [make_observation()])

    def fail(stage: str) -> None:
        if stage == failure_stage:
            raise RuntimeError("simulated landing failure")

    with pytest.raises(RuntimeError, match="simulated"):
        layer.land(batch, landed_at_utc="2026-01-01T00:02:00Z", failure_hook=fail)
    assert catalog.load_landing_result(batch.landing_batch_id) is None
    assert not list((tmp_path / "landing").rglob("*.parquet"))


def test_crash_left_staging_directory_does_not_block_retry(tmp_path: Path) -> None:
    catalog, layer, batch = landing(tmp_path, [make_observation()])
    stage = tmp_path / "landing" / ".staging" / batch.landing_batch_id.split(":", 1)[1][:12]
    stage.mkdir(parents=True)
    (stage / "stale.tmp").write_text("interrupted")
    result = layer.land(batch, landed_at_utc="2026-01-01T00:02:00Z")
    assert sum(file.row_count for file in result.files) == 1


def test_catalog_cross_batch_source_identity_conflict_rolls_back(tmp_path: Path) -> None:
    catalog = LandingCatalog(tmp_path / "catalog.duckdb")
    layer = ParquetLandingLayer(tmp_path / "landing", catalog)
    first = make_batch([make_observation()])
    layer.land(first, landed_at_utc="2026-01-01T00:02:00Z")
    conflict_observation = make_observation(payload=TradePayload(price=105, size=2.5))
    conflict_batch = make_batch([conflict_observation])
    with pytest.raises(IdentityConflictError, match="previously cataloged"):
        layer.land(conflict_batch, landed_at_utc="2026-01-01T00:03:00Z")
    assert catalog.load_landing_result(conflict_batch.landing_batch_id) is None
    with duckdb.connect(str(tmp_path / "catalog.duckdb"), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM landing_batches").fetchone()[0] == 1


def test_catalog_cross_batch_identical_source_event_reuses_immutable_file(tmp_path: Path) -> None:
    catalog = LandingCatalog(tmp_path / "catalog.duckdb")
    layer = ParquetLandingLayer(tmp_path / "landing", catalog)
    observation = make_observation()
    first = layer.land(make_batch([observation]), landed_at_utc="2026-01-01T00:02:00Z")
    second_provenance = SourceProvenance(
        timing_provenance="OBSERVED_LIVE",
        source_name="synthetic-fixture-feed",
        source_version="1",
        acquisition_reference="fixture-batch-retry",
        producer_identity="fixture-producer:v1",
    )
    retry_batch = LandingBatch(
        observations=[observation],
        source_provenance=second_provenance,
        created_at_utc="2026-01-01T00:03:00Z",
    )
    second = layer.land(retry_batch, landed_at_utc="2026-01-01T00:04:00Z")
    assert first.landing_batch_id != second.landing_batch_id
    assert first.files[0].file_id == second.files[0].file_id
    assert first.files[0].relative_path == second.files[0].relative_path
    with duckdb.connect(str(tmp_path / "catalog.duckdb"), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM landing_batches").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM dataset_files").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM batch_files").fetchone()[0] == 2


def _land_two_files(tmp_path: Path) -> tuple[LandingCatalog, Path, tuple]:
    catalog = LandingCatalog(tmp_path / "catalog.duckdb")
    root = tmp_path / "landing"
    layer = ParquetLandingLayer(root, catalog)
    first = layer.land(make_batch([make_observation(source_event_key="first", source_sequence=1)]), landed_at_utc="2026-01-01T00:02:00Z")
    second_observation = make_observation(
        source_event_key="second",
        source_sequence=2,
        source_ordinal=2,
        exchange_event_time="2026-01-02T00:00:00Z",
        received_time="2026-01-02T00:00:00.1Z",
        available_time="2026-01-02T00:00:00.2Z",
    )
    second = layer.land(make_batch([second_observation]), landed_at_utc="2026-01-02T00:02:00Z")
    return catalog, root, (first.files[0], second.files[0])


def test_snapshot_explicit_set_same_files_and_file_added_identity(tmp_path: Path) -> None:
    catalog, root, files = _land_two_files(tmp_path)
    first = freeze_dataset_snapshot(catalog, landing_root=root, dataset_name="fixture-facts", file_ids=[files[0].file_id], cataloged_at_utc="2026-01-03T00:00:00Z")
    same = freeze_dataset_snapshot(catalog, landing_root=root, dataset_name="fixture-facts", file_ids=[files[0].file_id], cataloged_at_utc="2026-01-04T00:00:00Z")
    expanded = freeze_dataset_snapshot(catalog, landing_root=root, dataset_name="fixture-facts", file_ids=[files[0].file_id, files[1].file_id], cataloged_at_utc="2026-01-04T00:00:00Z")
    assert isinstance(first, DatasetSnapshot)
    assert first.dataset_snapshot_id == same.dataset_snapshot_id
    assert first.dataset_snapshot_id != expanded.dataset_snapshot_id
    assert [source.reference for source in first.source_files] == [files[0].relative_path]
    verify_dataset_snapshot(first, catalog=catalog, landing_root=root)


def test_snapshot_digest_tamper_fails(tmp_path: Path) -> None:
    catalog, root, files = _land_two_files(tmp_path)
    snapshot = freeze_dataset_snapshot(catalog, landing_root=root, dataset_name="fixture-facts", file_ids=[files[0].file_id], cataloged_at_utc="2026-01-03T00:00:00Z")
    with (root / files[0].relative_path).open("ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(DiscoveryValidationError, match="size mismatch|SHA256 mismatch"):
        verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=root)


def test_snapshot_missing_file_fails(tmp_path: Path) -> None:
    catalog, root, files = _land_two_files(tmp_path)
    snapshot = freeze_dataset_snapshot(catalog, landing_root=root, dataset_name="fixture-facts", file_ids=[files[0].file_id], cataloged_at_utc="2026-01-03T00:00:00Z")
    (root / files[0].relative_path).unlink()
    with pytest.raises(DiscoveryValidationError, match="missing"):
        verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=root)


def test_new_unrelated_later_file_does_not_mutate_old_snapshot(tmp_path: Path) -> None:
    catalog = LandingCatalog(tmp_path / "catalog.duckdb")
    root = tmp_path / "landing"
    layer = ParquetLandingLayer(root, catalog)
    first_result = layer.land(make_batch([make_observation(source_event_key="original")]), landed_at_utc="2026-01-01T00:02:00Z")
    snapshot = freeze_dataset_snapshot(catalog, landing_root=root, dataset_name="fixture-facts", file_ids=[first_result.files[0].file_id], cataloged_at_utc="2026-01-03T00:00:00Z")
    layer.land(make_batch([make_observation(source_event_key="later", source_sequence=11)]), landed_at_utc="2026-01-01T00:04:00Z")
    verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=root)
    assert len(snapshot.source_files) == 1


def test_raw_payload_and_secret_like_fields_are_rejected() -> None:
    record = make_observation().to_record()
    record["raw_payload"] = {"frame": "not allowed"}
    with pytest.raises(DiscoveryValidationError, match="prohibited"):
        ObservationEnvelope.from_record(record)
    payload = make_observation().payload.to_record()
    payload["authorization"] = "not-a-real-credential"
    with pytest.raises(DiscoveryValidationError, match="prohibited"):
        TradePayload.from_record(payload)
