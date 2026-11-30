from __future__ import annotations

import io
import json
from copy import deepcopy
from pathlib import Path

import duckdb
import pytest

from backtest.discovery import DiscoveryValidationError, IdentityConflictError
from backtest.discovery.data import (
    AVAILABILITY_RULE,
    PRODUCER_BUNDLE_FIELDS,
    PRODUCER_BUNDLE_KIND,
    PRODUCER_BUNDLE_SCHEMA_VERSION,
    PRODUCER_RECORD_FIELDS,
    PRODUCER_RECORD_SCHEMA_VERSION,
    TRUSTED_PRODUCER_ID,
    TRUSTED_PRODUCER_REFERENCE,
    LandingCatalog,
    ProducerIdentityMismatchError,
    WorkstationTradeBundleError,
    assess_activation_readiness,
    build_import_manifest,
    build_landing_batch,
    convert_bundle_to_d2_observations,
    freeze_dataset_snapshot,
    land_validated_bundle,
    load_and_validate_bundle,
    trusted_producer_release,
    validate_bundle_bytes,
    verify_dataset_snapshot,
)
from backtest.discovery.data.workstation_trade_export import run_cli


def synthetic_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "schema_version": PRODUCER_RECORD_SCHEMA_VERSION,
        "venue": "okx",
        "market_type": "perp",
        "symbol": "BTCUSDT",
        "instrument_id": "BTC-USDT-SWAP",
        "source": "websocket",
        "source_channel": "trades",
        "source_event_key": "SYNTHETIC-TRADE-0001",
        "exchange_event_time": "2099-01-01T00:00:00.100Z",
        "received_time": "2099-01-01T00:00:00.200Z",
        "available_time": "2099-01-01T00:00:00.300Z",
        "timing_provenance": "OBSERVED_LIVE",
        "latency_sensitive_eligible": True,
        "side": "buy",
        "price": 123.45,
        "size": 6.75,
    }
    record.update(overrides)
    return record


def synthetic_bundle(
    *, records: list[dict[str, object]] | None = None, **overrides: object
) -> dict[str, object]:
    source_records = [synthetic_record()] if records is None else records
    bundle: dict[str, object] = {
        "schema_version": PRODUCER_BUNDLE_SCHEMA_VERSION,
        "kind": PRODUCER_BUNDLE_KIND,
        "status": "READY",
        "activation_ready": True,
        "producer_id": TRUSTED_PRODUCER_ID,
        "capture_parameters": {
            "max_runtime_ms": 1_000,
            "max_messages": 5,
            "max_exported_trades": 10,
        },
        "started_at": "2099-01-01T00:00:00.000Z",
        "finished_at": "2099-01-01T00:00:00.900Z",
        "venue": "okx",
        "requested_symbol": "BTC",
        "stop_reason": "all_connections_closed",
        "record_count": len(source_records),
        "rejected_count": 0,
        "duplicate_count": 0,
        "rejection_summary": [],
        "failure_reasons": [],
        "records": source_records,
        "quality_connection_summary": {
            "connected": True,
            "websocket_connected": False,
            "connection_state": "closed",
            "connection_error_count": 0,
            "messages_received": 1,
            "trade_messages_normalized": len(source_records),
            "normalization_errors": 0,
            "raw_payload_persistence": False,
            "private_apis": False,
            "account_streams": False,
        },
    }
    bundle.update(overrides)
    return bundle


def bundle_bytes(bundle: dict[str, object], *, indent: int | None = None) -> bytes:
    return (json.dumps(bundle, indent=indent, separators=None if indent else (",", ":")) + "\n").encode()


def validated(bundle: dict[str, object] | None = None):
    return validate_bundle_bytes(bundle_bytes(synthetic_bundle() if bundle is None else bundle))


def set_producer_component(bundle: dict[str, object], path: tuple[str, ...], value: str) -> None:
    identity = json.loads(str(bundle["producer_id"]))
    target = identity
    for name in path[:-1]:
        target = target[name]
    target[path[-1]] = value
    bundle["producer_id"] = json.dumps(identity, separators=(",", ":"), sort_keys=True)


def test_frozen_cross_language_contract_constants_and_identity_structure() -> None:
    assert PRODUCER_RECORD_SCHEMA_VERSION == "workstation-normalized-trade-export-v1"
    assert PRODUCER_BUNDLE_SCHEMA_VERSION == "workstation-normalized-trade-export-bundle-v1"
    assert PRODUCER_BUNDLE_KIND == "NORMALIZED_TRADE_EXPORT"
    assert PRODUCER_BUNDLE_FIELDS == set(synthetic_bundle())
    assert PRODUCER_RECORD_FIELDS == set(synthetic_record())
    release = trusted_producer_release()
    assert set(release) == {
        "workstation_normalized_trade_export_version",
        "git_commit",
        "source_manifest_sha256",
        "parent_t0",
        "protected_overlay",
    }
    assert set(release["protected_overlay"]) == {
        "patch_sha256",
        "tracked_store_sha256",
        "test_sha256",
    }
    assert json.loads(TRUSTED_PRODUCER_ID) == release
    assert TRUSTED_PRODUCER_REFERENCE == "workstation-trade-producer:e05d1e3660573edb4e1c184a8029027cc99a7d015b6b2e6f59e60e26e39e05c1"


def test_valid_frozen_v1_bundle_parses_strict_utf8_file(tmp_path: Path) -> None:
    payload = bundle_bytes(synthetic_bundle(), indent=2)
    path = tmp_path / "synthetic-producer-bundle.json"
    path.write_bytes(payload)
    bundle = load_and_validate_bundle(path)
    assert bundle.source_bundle_size == len(payload)
    assert len(bundle.source_bundle_sha256) == 64
    assert bundle.document["record_count"] == 1
    assert assess_activation_readiness(bundle).activation_ready


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("schema_version", "future-bundle-v2", "schema_version"),
        ("kind", "ARBITRARY_JSON", "kind"),
        ("venue", "binance", "venue"),
        ("requested_symbol", "ETH", "requested_symbol"),
        ("stop_reason", "unknown_stop", "stop_reason"),
    ],
)
def test_wrong_bundle_contract_values_are_rejected(field: str, value: str, message: str) -> None:
    bundle = synthetic_bundle()
    bundle[field] = value
    with pytest.raises(WorkstationTradeBundleError, match=message):
        validated(bundle)


def test_unknown_top_level_and_record_fields_are_rejected() -> None:
    top = synthetic_bundle()
    top["unknown"] = True
    with pytest.raises(WorkstationTradeBundleError, match="unknown fields"):
        validated(top)

    record = synthetic_record(unknown=True)
    with pytest.raises(WorkstationTradeBundleError, match="unknown fields"):
        validated(synthetic_bundle(records=[record]))


def test_duplicate_json_keys_bom_non_utf8_and_nonfinite_are_rejected() -> None:
    with pytest.raises(WorkstationTradeBundleError, match="duplicate JSON key"):
        validate_bundle_bytes(b'{"schema_version":1,"schema_version":1}')
    with pytest.raises(WorkstationTradeBundleError, match="BOM"):
        validate_bundle_bytes(b"\xef\xbb\xbf{}")
    with pytest.raises(WorkstationTradeBundleError, match="strict UTF-8"):
        validate_bundle_bytes(b"\xff")
    payload = bundle_bytes(synthetic_bundle()).replace(b"123.45", b"NaN")
    with pytest.raises(WorkstationTradeBundleError, match="non-finite"):
        validate_bundle_bytes(payload)
    with pytest.raises(WorkstationTradeBundleError, match="exactly one"):
        validate_bundle_bytes(bundle_bytes(synthetic_bundle()) + b"{}")


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("workstation_normalized_trade_export_version",), "v2", "workstation_normalized_trade_export_version"),
        (("git_commit",), "0" * 40, "git_commit"),
        (("source_manifest_sha256",), "0" * 64, "source_manifest_sha256"),
        (("parent_t0",), "t0:" + "0" * 64, "parent_t0"),
        (("protected_overlay", "patch_sha256"), "0" * 64, "patch_sha256"),
        (("protected_overlay", "tracked_store_sha256"), "0" * 64, "tracked_store_sha256"),
        (("protected_overlay", "test_sha256"), "0" * 64, "test_sha256"),
    ],
)
def test_each_producer_release_component_mismatch_fails_closed(
    path: tuple[str, ...], value: str, message: str
) -> None:
    bundle = synthetic_bundle()
    set_producer_component(bundle, path, value)
    with pytest.raises(ProducerIdentityMismatchError, match=message):
        validated(bundle)


def test_unknown_or_non_string_producer_identity_fails_closed() -> None:
    bundle = synthetic_bundle()
    identity = json.loads(str(bundle["producer_id"]))
    identity["unknown"] = True
    bundle["producer_id"] = json.dumps(identity)
    with pytest.raises(ProducerIdentityMismatchError, match="fields"):
        validated(bundle)
    bundle["producer_id"] = identity
    with pytest.raises(ProducerIdentityMismatchError, match="must be a non-empty string"):
        validated(bundle)


def test_record_count_bounds_and_rejection_summary_consistency_are_strict() -> None:
    mismatch = synthetic_bundle(record_count=2)
    with pytest.raises(WorkstationTradeBundleError, match="record_count mismatch"):
        validated(mismatch)

    capture = synthetic_bundle()
    capture["capture_parameters"] = {
        "max_runtime_ms": 120_001,
        "max_messages": 5,
        "max_exported_trades": 10,
    }
    with pytest.raises(WorkstationTradeBundleError, match="120000"):
        validated(capture)

    rejected = synthetic_bundle(
        rejected_count=2,
        rejection_summary=[{"reason": "MISSING_SOURCE_EVENT_KEY", "count": 1}],
    )
    with pytest.raises(WorkstationTradeBundleError, match="rejected_count"):
        validated(rejected)


@pytest.mark.parametrize(
    ("record_override", "message"),
    [
        ({"venue": "binance"}, "records\\[0\\].venue"),
        ({"market_type": "spot"}, "market_type"),
        ({"symbol": "ETHUSDT"}, "symbol"),
        ({"instrument_id": "ETH-USDT-SWAP"}, "instrument_id"),
        ({"source_channel": "books"}, "source_channel"),
        ({"price": "123.45"}, "strings are not coerced"),
        ({"size": 0}, "finite and positive"),
    ],
)
def test_record_scope_and_types_fail_closed(
    record_override: dict[str, object], message: str
) -> None:
    with pytest.raises(WorkstationTradeBundleError, match=message):
        validated(synthetic_bundle(records=[synthetic_record(**record_override)]))


def test_timing_validation_preserves_clock_skew_but_rejects_causal_violation() -> None:
    skewed = synthetic_record(
        exchange_event_time="2099-01-01T00:00:00.800Z",
        received_time="2099-01-01T00:00:00.200Z",
    )
    observation = convert_bundle_to_d2_observations(
        validated(synthetic_bundle(records=[skewed]))
    )[0]
    assert observation.exchange_event_time == "2099-01-01T00:00:00.800000Z"
    assert observation.received_time == "2099-01-01T00:00:00.200000Z"

    bad = synthetic_record(available_time="2099-01-01T00:00:00.199Z")
    with pytest.raises(WorkstationTradeBundleError, match="must not precede received_time"):
        validated(synthetic_bundle(records=[bad]))

    excess = synthetic_record(exchange_event_time="2099-01-01T00:00:00.1234567Z")
    with pytest.raises(WorkstationTradeBundleError, match="microsecond precision"):
        validated(synthetic_bundle(records=[excess]))


def test_exact_mapping_preserves_factual_trade_and_fabricates_no_sequence() -> None:
    record = synthetic_record(
        source_event_key="SYNTHETIC-NATIVE-ID-42",
        instrument_id="BTC-USDT-SWAP",
        side="sell",
        price=987.25,
        size=3.5,
    )
    observation = convert_bundle_to_d2_observations(
        validated(synthetic_bundle(records=[record]))
    )[0]
    assert observation.observation_kind.value == "TRADE"
    assert observation.venue.value == "OKX"
    assert observation.market_type.value == "PERPETUAL"
    assert observation.symbol == "BTCUSDT"
    assert observation.instrument_id == "BTC-USDT-SWAP"
    assert observation.source_channel == "trades"
    assert observation.source_event_key == "SYNTHETIC-NATIVE-ID-42"
    assert observation.source_sequence is None
    assert observation.source_ordinal is None
    assert observation.exchange_event_time == "2099-01-01T00:00:00.100000Z"
    assert observation.received_time == "2099-01-01T00:00:00.200000Z"
    assert observation.available_time == "2099-01-01T00:00:00.300000Z"
    assert observation.availability_rule == AVAILABILITY_RULE
    assert observation.timing_provenance.value == "OBSERVED_LIVE"
    assert observation.latency_sensitive_eligible is True
    assert observation.payload.aggressor_side.value == "SELL"
    assert observation.payload.price == 987.25
    assert observation.payload.size == 3.5
    assert observation.payload.trade_id == "SYNTHETIC-NATIVE-ID-42"


def test_d2_observation_identity_is_deterministic_and_semantic() -> None:
    first = convert_bundle_to_d2_observations(validated())[0]
    same = convert_bundle_to_d2_observations(validated())[0]
    changed = convert_bundle_to_d2_observations(
        validated(synthetic_bundle(records=[synthetic_record(price=123.46)]))
    )[0]
    assert first.observation_id == same.observation_id
    assert first.observation_id != changed.observation_id
    assert first.observation_id.startswith("observation:")


def test_identical_duplicate_is_idempotent_and_conflicting_duplicate_fails() -> None:
    original = synthetic_record()
    duplicate = deepcopy(original)
    duplicate_bundle = validated(synthetic_bundle(records=[original, duplicate]))
    observations = convert_bundle_to_d2_observations(duplicate_bundle)
    manifest = build_import_manifest(duplicate_bundle).to_record()
    assert len(observations) == 1
    assert manifest["source_record_count"] == 2
    assert manifest["record_count"] == 1
    assert manifest["deduplicate_count"] == 1

    conflict = deepcopy(original)
    conflict["price"] = 999.0
    conflict_bundle = validated(synthetic_bundle(records=[original, conflict]))
    with pytest.raises(IdentityConflictError, match="conflicting"):
        convert_bundle_to_d2_observations(conflict_bundle)
    readiness = assess_activation_readiness(conflict_bundle)
    assert not readiness.activation_ready
    assert "D2_SOURCE_IDENTITY_CONFLICT" in readiness.blockers


def test_zero_records_and_rejection_evidence_are_valid_but_not_activation_ready() -> None:
    zero = synthetic_bundle(
        records=[],
        status="NO_ELIGIBLE_TRADES",
        activation_ready=False,
        failure_reasons=["NO_ELIGIBLE_NATIVE_ID_TRADES"],
    )
    zero_readiness = assess_activation_readiness(validated(zero))
    assert not zero_readiness.activation_ready
    assert "NO_ELIGIBLE_TRADES" in zero_readiness.blockers
    assert "PRODUCER_CAPTURE_NOT_SUCCESSFUL" in zero_readiness.blockers

    rejected = synthetic_bundle(
        rejected_count=1,
        rejection_summary=[{"reason": "MISSING_SOURCE_EVENT_KEY", "count": 1}],
    )
    rejected_readiness = assess_activation_readiness(validated(rejected))
    assert not rejected_readiness.activation_ready
    assert rejected_readiness.blockers == ("PRODUCER_REJECTION_EVIDENCE",)


def test_connection_and_normalization_evidence_surface_explicit_blockers() -> None:
    bundle = synthetic_bundle()
    quality = deepcopy(bundle["quality_connection_summary"])
    assert isinstance(quality, dict)
    quality["connected"] = False
    quality["connection_error_count"] = 1
    quality["normalization_errors"] = 2
    bundle["quality_connection_summary"] = quality
    readiness = assess_activation_readiness(validated(bundle))
    assert readiness.blockers == ("CONNECTION_FAILURE", "STRUCTURAL_NORMALIZATION_FAILURE")

    interrupted = synthetic_bundle(stop_reason="user_interrupt")
    interrupted_readiness = assess_activation_readiness(validated(interrupted))
    assert interrupted_readiness.blockers == ("PRODUCER_CAPTURE_INTERRUPTED",)


def test_bundle_path_is_not_source_identity_but_exact_bytes_are(tmp_path: Path) -> None:
    payload = bundle_bytes(synthetic_bundle(), indent=2)
    first_path = tmp_path / "first.json"
    second_path = tmp_path / "moved.json"
    first_path.write_bytes(payload)
    second_path.write_bytes(payload)
    first = build_import_manifest(load_and_validate_bundle(first_path)).to_record()
    second = build_import_manifest(load_and_validate_bundle(second_path)).to_record()
    assert first["import_source_id"] == second["import_source_id"]
    assert first["source_bundle_sha256"] == second["source_bundle_sha256"]

    changed = validate_bundle_bytes(bundle_bytes(synthetic_bundle(), indent=None))
    changed_manifest = build_import_manifest(changed).to_record()
    assert first["import_source_id"] != changed_manifest["import_source_id"]
    assert first["source_bundle_sha256"] != changed_manifest["source_bundle_sha256"]
    assert (
        convert_bundle_to_d2_observations(load_and_validate_bundle(first_path))[0].observation_id
        == convert_bundle_to_d2_observations(changed)[0].observation_id
    )


def test_import_manifest_is_deterministic_complete_and_contains_no_research_fields() -> None:
    first = build_import_manifest(validated()).to_record()
    second = build_import_manifest(validated()).to_record()
    assert first == second
    assert first["activation_ready"] is True
    assert first["readiness_blockers"] == []
    assert first["record_count"] == 1
    assert first["symbols"] == ["BTCUSDT"]
    assert first["venues"] == ["OKX"]
    assert len(first["d2_observation_ids"]) == 1
    assert first["event_time_bounds"]["min"].endswith(".100000Z")
    serialized = json.dumps(first).lower()
    for forbidden in ("forward_return", "event_study", "market_statistic", "signal", "pnl"):
        assert forbidden not in serialized


def test_landing_batch_has_compact_source_provenance() -> None:
    bundle = validated()
    batch, manifest = build_landing_batch(bundle, created_at_utc="2099-01-01T00:00:01Z")
    provenance = batch.source_provenance
    assert provenance.source_name == "WORKSTATION_NORMALIZED_TRADE_EXPORT"
    assert provenance.source_version == "consumer-v1"
    assert provenance.producer_identity == TRUSTED_PRODUCER_REFERENCE
    assert manifest.import_source_id in provenance.acquisition_reference
    assert bundle.source_bundle_sha256 in provenance.acquisition_reference
    assert "source_manifest" not in batch.observations[0].to_record()


def test_validate_only_cli_creates_no_landing_files(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-input.json"
    source.write_bytes(bundle_bytes(synthetic_bundle(), indent=2))
    stdout = io.StringIO()
    stderr = io.StringIO()
    assert run_cli(["--input", str(source), "--validate-only"], stdout=stdout, stderr=stderr) == 0
    report = json.loads(stdout.getvalue())
    assert report["activation_ready"] is True
    assert stderr.getvalue() == ""
    assert sorted(path.name for path in tmp_path.iterdir()) == ["synthetic-input.json"]


def test_nonready_bundle_cannot_land_and_creates_no_destinations(tmp_path: Path) -> None:
    zero = validated(
        synthetic_bundle(
            records=[],
            status="NO_ELIGIBLE_TRADES",
            activation_ready=False,
            failure_reasons=["NO_ELIGIBLE_NATIVE_ID_TRADES"],
        )
    )
    root = tmp_path / "landing"
    catalog = tmp_path / "catalog.duckdb"
    with pytest.raises(WorkstationTradeBundleError, match="not activation-ready"):
        land_validated_bundle(
            zero,
            landing_root=root,
            catalog_path=catalog,
            created_at_utc="2099-01-01T00:00:01Z",
            landed_at_utc="2099-01-01T00:00:01Z",
        )
    assert not root.exists()
    assert not catalog.exists()


def test_synthetic_temp_parquet_duckdb_snapshot_and_tamper_chain(tmp_path: Path) -> None:
    bundle = validated()
    root = tmp_path / "landing"
    catalog_path = tmp_path / "catalog.duckdb"
    landed = land_validated_bundle(
        bundle,
        landing_root=root,
        catalog_path=catalog_path,
        created_at_utc="2099-01-01T00:00:01Z",
        landed_at_utc="2099-01-01T00:00:02Z",
    )
    assert len(landed.landing.files) == 1
    landed_file = landed.landing.files[0]
    parquet_path = root / landed_file.relative_path
    assert parquet_path.is_file()
    assert catalog_path.is_file()
    with duckdb.connect(str(catalog_path), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM landing_batches").fetchone() == (1,)
        assert connection.execute("SELECT count(*) FROM dataset_files").fetchone() == (1,)
        assert connection.execute("SELECT count(*) FROM event_identities").fetchone() == (1,)

    catalog = LandingCatalog(catalog_path)
    snapshot = freeze_dataset_snapshot(
        catalog,
        landing_root=root,
        dataset_name="synthetic-workstation-trade-bridge-v1",
        file_ids=[landed_file.file_id],
        cataloged_at_utc="2099-01-01T00:00:03Z",
        created_at_utc="2099-01-01T00:00:03Z",
    )
    verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=root)
    assert snapshot.dataset_kind == "irregular-microstructure-events"
    assert snapshot.row_count == 1
    assert snapshot.symbols == ("BTCUSDT",)
    assert snapshot.venues == ("OKX",)

    with parquet_path.open("ab") as handle:
        handle.write(b"synthetic-tamper")
    with pytest.raises(DiscoveryValidationError, match="size mismatch|SHA256 mismatch"):
        verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=root)
