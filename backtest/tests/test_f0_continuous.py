from __future__ import annotations

import hashlib
from io import StringIO
import json
from pathlib import Path

import duckdb
import pyarrow.parquet as pq
import pytest

from backtest.discovery.data.catalog import LandingCatalog
from backtest.discovery.data.continuous_trade_spool import (
    EVENT_SCHEMA_VERSION,
    SPOOL_SCHEMA_VERSION,
    capture_continuous_spool,
    land_continuous_spool,
    read_continuous_spool,
    main as spool_main,
)
from backtest.discovery.data.snapshot import verify_landed_file
from backtest.discovery.data.sharded_catalog import ShardedLandingCatalog
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import DiscoveryValidationError, IdentityConflictError


VENUES = ("binance", "hyperliquid", "okx", "bybit", "bitget", "deribit")


def test_six_venue_spool_lands_immutable_d2_facts(tmp_path: Path) -> None:
    records = [_event(venue, index) for index, venue in enumerate(VENUES)]
    source = _write_spool(tmp_path / "batch.json", records)
    spool = read_continuous_spool(source)
    landing_root = tmp_path / "landing"
    catalog_path = tmp_path / "catalog.duckdb"
    result = land_continuous_spool(
        spool,
        landing_root=landing_root,
        catalog_path=catalog_path,
        landed_at_utc="2026-08-14T12:00:01Z",
    )
    assert {item.venues[0] for item in result.files} == {value.upper() for value in VENUES}
    catalog = LandingCatalog(catalog_path)
    for item in result.files:
        assert len(verify_landed_file(item, landing_root=landing_root)) == 1
    rerun = land_continuous_spool(
        spool,
        landing_root=landing_root,
        catalog_path=catalog_path,
        landed_at_utc="2026-08-14T12:00:02Z",
    )
    assert rerun.landing_batch_id == result.landing_batch_id
    assert len(catalog.files_by_id([item.file_id for item in result.files])) == 6


def test_tmp_and_unknown_fields_fail_closed(tmp_path: Path) -> None:
    source = _write_spool(tmp_path / "batch.tmp", [_event("okx", 0)])
    with pytest.raises(DiscoveryValidationError, match="temporary spool"):
        read_continuous_spool(source)
    source = _write_spool(tmp_path / "batch.json", [_event("okx", 0, extra={"unknown": True})])
    with pytest.raises(DiscoveryValidationError, match="unknown or missing"):
        read_continuous_spool(source)


def test_spot_and_perpetual_identity_and_landing_metadata_remain_distinct(tmp_path: Path) -> None:
    perpetual = _event("binance", 0)
    spot = {**perpetual, "market_type": "spot"}
    spool = read_continuous_spool(_write_spool(tmp_path / "markets.json", [perpetual, spot]))
    assert {value.market_type.value for value in spool.observations} == {"PERPETUAL", "SPOT"}
    assert len({value.source_identity for value in spool.observations}) == 2

    result = land_continuous_spool(
        spool,
        landing_root=tmp_path / "landing",
        catalog_path=tmp_path / "catalog.duckdb",
        landed_at_utc="2026-08-14T12:00:01Z",
    )
    assert {item.market_types for item in result.files} == {("PERPETUAL",), ("SPOT",)}
    assert result.authoritative_rows_by_lane == {
        "binance|perp|BTCUSDT|TRADE": 1,
        "binance|spot|BTCUSDT|TRADE": 1,
    }

    invalid = _write_spool(tmp_path / "unknown-market.json", [{**perpetual, "market_type": "future"}])
    with pytest.raises(DiscoveryValidationError, match="supported public market fact"):
        read_continuous_spool(invalid)


def test_raw_capture_preserves_websocket_and_rest_provenance(tmp_path: Path) -> None:
    websocket = _event("deribit", 0, extra={"source_channel": "trades.BTC-PERPETUAL.100ms"})
    records = [
        websocket,
        {
            **websocket,
            "source": "rest",
            "source_channel": "public/get_last_trades_by_instrument",
            "received_time": "2026-08-14T12:00:00.021Z",
            "available_time": "2026-08-14T12:00:00.022Z",
        },
    ]
    spool = read_continuous_spool(_write_spool(tmp_path / "mixed.json", records))
    result = capture_continuous_spool(spool, landing_root=tmp_path / "landing")
    table = pq.read_table(tmp_path / "landing" / result["files"][0]["relative_path"])

    assert spool.sources == ("websocket", "rest")
    assert len({value.source_identity for value in spool.observations}) == 1
    assert len({value.immutable_market_semantic_fingerprint for value in spool.observations}) == 1
    assert len({value.observation_id for value in spool.observations}) == 2
    assert table.column("source").to_pylist() == ["websocket", "rest"]
    assert table.column("source_channel").to_pylist() == [
        "trades.BTC-PERPETUAL.100ms", "public/get_last_trades_by_instrument",
    ]
    landed = land_continuous_spool(
        spool,
        landing_root=tmp_path / "offline",
        catalog_path=tmp_path / "catalog.duckdb",
        landed_at_utc="2026-08-14T12:00:01Z",
    )
    assert sum(file.row_count for file in landed.files) == 1
    assert landed.quality.retransmission_events == 1
    assert all(verify_landed_file(file, landing_root=tmp_path / "offline") for file in landed.files)


def test_conflicting_native_identity_is_deferred_to_offline_landing(tmp_path: Path) -> None:
    first = _event("okx", 0)
    second = {**first, "price": 60_001}
    source = _write_spool(tmp_path / "batch.json", [first, second])
    spool = read_continuous_spool(source)
    assert len(spool.observations) == 2
    with pytest.raises(IdentityConflictError):
        land_continuous_spool(
            spool,
            landing_root=tmp_path / "landing",
            catalog_path=tmp_path / "catalog.duckdb",
            landed_at_utc="2026-08-14T12:00:01Z",
        )


def test_identical_native_identity_is_deduplicated_before_landing(tmp_path: Path) -> None:
    record = _event("okx", 0)
    result = land_continuous_spool(
        read_continuous_spool(_write_spool(tmp_path / "batch.json", [record, record])),
        landing_root=tmp_path / "landing",
        catalog_path=tmp_path / "catalog.duckdb",
        landed_at_utc="2026-08-14T12:00:01Z",
    )
    assert sum(file.row_count for file in result.files) == 1


def test_cross_batch_reconnect_retransmission_is_audited_without_duplicate_fact(tmp_path: Path) -> None:
    first_record = _event("hyperliquid", 7)
    first_spool = read_continuous_spool(
        _write_spool(tmp_path / "first.json", [first_record])
    )
    landing_root = tmp_path / "landing"
    catalog_path = tmp_path / "catalog.duckdb"
    first = land_continuous_spool(
        first_spool, landing_root=landing_root, catalog_path=catalog_path,
        landed_at_utc="2026-08-14T12:00:01Z",
    )
    replay_record = {
        **first_record,
        "received_time": "2026-08-14T12:00:20.000Z",
        "available_time": "2026-08-14T12:00:20.001Z",
    }
    replay_spool = read_continuous_spool(
        _write_spool(tmp_path / "replay.json", [replay_record])
    )
    replay = land_continuous_spool(
        replay_spool, landing_root=landing_root, catalog_path=catalog_path,
        landed_at_utc="2026-08-14T12:00:21Z",
    )
    assert len(first.files) == 1
    assert replay.files == ()
    assert replay.quality.retransmission_events == 1
    assert len(replay.receipt_audit_ids) == 1
    with LandingCatalog(catalog_path)._connect() as connection:
        assert connection.execute("SELECT count(*) FROM event_identities").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM event_receipts").fetchone()[0] == 2

    conflict_record = {**replay_record, "price": replay_record["price"] + 1}
    conflict_spool = read_continuous_spool(
        _write_spool(tmp_path / "conflict.json", [conflict_record])
    )
    with pytest.raises(IdentityConflictError, match="immutable market content"):
        land_continuous_spool(
            conflict_spool, landing_root=landing_root, catalog_path=catalog_path,
            landed_at_utc="2026-08-14T12:00:22Z",
        )


def test_catalog_classifies_a_batch_with_one_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = LandingCatalog(tmp_path / "catalog.duckdb")
    observations = read_continuous_spool(
        _write_spool(tmp_path / "batch.json", [_event("okx", index) for index in range(3)])
    ).observations
    original = catalog._connect
    connections = 0

    def counted_connect():
        nonlocal connections
        connections += 1
        return original()

    monkeypatch.setattr(catalog, "_connect", counted_connect)
    assert catalog.classify_existing_receptions(observations) == (None, None, None)
    assert connections == 1


def test_multiple_receipts_do_not_multiply_batch_classification(tmp_path: Path) -> None:
    landing_root = tmp_path / "landing"
    catalog_path = tmp_path / "catalog.duckdb"
    first = read_continuous_spool(_write_spool(tmp_path / "first.json", [_event("okx", 0)]))
    second = read_continuous_spool(_write_spool(tmp_path / "second.json", [_event("okx", 0), _event("okx", 1)]))
    third = read_continuous_spool(_write_spool(tmp_path / "third.json", [_event("okx", 0), _event("okx", 2)]))

    land_continuous_spool(first, landing_root=landing_root, catalog_path=catalog_path, landed_at_utc="2026-08-14T12:00:01Z")
    land_continuous_spool(second, landing_root=landing_root, catalog_path=catalog_path, landed_at_utc="2026-08-14T12:00:02Z")
    catalog = LandingCatalog(catalog_path)
    assert catalog.classify_existing_receptions(third.observations) == ("DUPLICATE_IDENTICAL_RECEPTION", None)

    result = land_continuous_spool(third, landing_root=landing_root, catalog_path=catalog_path, landed_at_utc="2026-08-14T12:00:03Z")
    assert sum(file.row_count for file in result.files) == 1
    with catalog._connect() as connection:
        source_identity = first.observations[0].source_identity
        assert connection.execute("SELECT count(*) FROM event_identities WHERE source_identity = ?", [source_identity]).fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM event_receipts WHERE source_identity = ?", [source_identity]).fetchone()[0] == 3


def test_cross_batch_reverse_arrival_selects_earliest_lawful_receipt(tmp_path: Path) -> None:
    earliest = _event("hyperliquid", 9)
    later = {
        **earliest,
        "received_time": "2026-08-14T12:00:20.000Z",
        "available_time": "2026-08-14T12:00:20.001Z",
    }
    landing_root = tmp_path / "landing"
    catalog_path = tmp_path / "catalog.duckdb"
    land_continuous_spool(
        read_continuous_spool(_write_spool(tmp_path / "later.json", [later])),
        landing_root=landing_root, catalog_path=catalog_path,
        landed_at_utc="2026-08-14T12:00:21Z",
    )
    result = land_continuous_spool(
        read_continuous_spool(_write_spool(tmp_path / "earliest.json", [earliest])),
        landing_root=landing_root, catalog_path=catalog_path,
        landed_at_utc="2026-08-14T12:00:22Z",
    )
    assert result.files == ()
    assert result.retransmission_counts_by_lane == {
        "hyperliquid|perp|BTCUSDT|TRADE": 1
    }
    with LandingCatalog(catalog_path)._connect() as connection:
        row = connection.execute(
            "SELECT authoritative_received_time, authoritative_available_time, observation_id "
            "FROM event_identities"
        ).fetchone()
    assert row == (
        "2026-08-14T12:00:00.019000Z", "2026-08-14T12:00:00.020000Z",
        read_continuous_spool(tmp_path / "earliest.json").observations[0].observation_id,
    )


def test_cli_emits_v2_authoritative_contract_and_deterministic_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "backtest.discovery.data.snapshot.verify_landed_file",
        lambda *_args, **_kwargs: pytest.fail("land command performed a second Parquet read"),
    )
    source = _write_spool(tmp_path / "batch.json", [_event("okx", 0)])
    arguments = [
        "land", "--input", str(source), "--landing-root", str(tmp_path / "landing"),
        "--catalog", str(tmp_path / "catalog.duckdb"),
        "--landed-at-utc", "2026-08-14T12:00:01Z",
    ]
    first_output = StringIO()
    second_output = StringIO()
    assert spool_main(arguments, stdout=first_output) == 0
    first = json.loads(first_output.getvalue())
    assert spool_main(arguments, stdout=second_output) == 0
    second = json.loads(second_output.getvalue())
    assert first == second
    assert first["schema_version"] == "d2-continuous-landing-output-v2"
    assert first["authoritative_rows_by_lane"] == {"okx|perp|BTCUSDT|TRADE": 1}
    assert first["authoritative_observation_ids"]
    assert first["authoritative_watermarks_by_lane"]["okx|perp|BTCUSDT|TRADE"] == {
        "max_available_time": "2026-08-14T12:00:00.011000Z",
        "max_exchange_event_time": "2026-08-14T12:00:00.000000Z",
        "min_available_time": "2026-08-14T12:00:00.011000Z",
    }
    assert first["authoritative_acceptance_identity"].startswith("authoritative-acceptance:")
    assert first["landing_output_identity"].startswith("d2-continuous-landing-output:")
    assert all("quality_evidence_ids" not in file and "quality_summaries" not in file for file in first["files"])


def test_cli_batch_stdout_stays_machine_json_with_zero_progress_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    connect = duckdb.connect
    connections = []

    class InstrumentedConnection:
        expected_first_sql = (
            "set enable_progress_bar = false",
            "set enable_progress_bar_print = false",
        )

        def __init__(self, connection):
            self.connection = connection
            self.statements = []
            self.zero_threshold_injected = False

        def execute(self, statement, *args, **kwargs):
            normalized = " ".join(statement.lower().split())
            if len(self.statements) < len(self.expected_first_sql):
                assert normalized == self.expected_first_sql[len(self.statements)]
            else:
                assert self.zero_threshold_injected
            self.connection.execute(statement, *args, **kwargs)
            self.statements.append(normalized)
            if len(self.statements) == len(self.expected_first_sql):
                self.connection.execute("SET progress_bar_time = 0")
                self.zero_threshold_injected = True
            return self

        def __enter__(self):
            self.connection.__enter__()
            return self

        def __exit__(self, *args):
            return self.connection.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def instrumented_connect(*args, **kwargs):
        connection = InstrumentedConnection(connect(*args, **kwargs))
        connections.append(connection)
        return connection

    monkeypatch.setattr(duckdb, "connect", instrumented_connect)
    source = _write_spool(tmp_path / "batch.json", [_event("okx", index) for index in range(50)])
    output = StringIO()
    assert spool_main([
        "land", "--input", str(source), "--landing-root", str(tmp_path / "landing"),
        "--catalog", str(tmp_path / "catalog.duckdb"),
        "--landed-at-utc", "2026-08-14T12:00:01Z",
    ], stdout=output) == 0
    stdout = capfd.readouterr().out + output.getvalue()
    assert json.loads(stdout)["authoritative_rows_by_lane"] == {
        "okx|perp|BTCUSDT|TRADE": 50,
    }
    assert connections and all(connection.zero_threshold_injected for connection in connections)


def test_storage_v2_cli_attests_commit_and_verifies_files(tmp_path: Path) -> None:
    source = _write_spool(tmp_path / "batch.json", [_event("okx", 0)])
    catalog_root = tmp_path / "catalog"
    landing_root = tmp_path / "landing"
    output = StringIO()
    assert spool_main([
        "land", "--input", str(source), "--landing-root", str(landing_root),
        "--catalog", str(catalog_root), "--catalog-layout", "sharded_v2",
        "--landed-at-utc", "2026-08-14T12:00:01Z",
    ], stdout=output) == 0
    result = json.loads(output.getvalue())
    assert result["commit_state"] == "COMMITTED"
    catalog = ShardedLandingCatalog(catalog_root, landing_root=landing_root)
    assert catalog.journal_state(result["landing_batch_id"]) == "COMMITTED"

    verification = StringIO()
    assert spool_main([
        "verify-files", "--file-id", result["files"][0]["file_id"],
        "--landing-root", str(landing_root), "--catalog", str(catalog_root),
        "--catalog-layout", "sharded_v2",
    ], stdout=verification) == 0
    assert json.loads(verification.getvalue()) == {"verified_files": 1, "verified_rows": 1}


def test_same_batch_reconnect_retransmission_persists_receipt_audit(tmp_path: Path) -> None:
    first = _event("hyperliquid", 8)
    replay = {
        **first,
        "received_time": "2026-08-14T12:00:20.000Z",
        "available_time": "2026-08-14T12:00:20.001Z",
    }
    spool = read_continuous_spool(
        _write_spool(tmp_path / "reconnect.json", [first, replay])
    )
    catalog_path = tmp_path / "catalog.duckdb"
    result = land_continuous_spool(
        spool,
        landing_root=tmp_path / "landing",
        catalog_path=catalog_path,
        landed_at_utc="2026-08-14T12:00:21Z",
    )
    assert sum(value.row_count for value in result.files) == 1
    assert result.quality.retransmission_events == 1
    assert len(result.receipt_audit_ids) == 1
    with LandingCatalog(catalog_path)._connect() as connection:
        rows = connection.execute(
            "SELECT classification FROM event_receipts ORDER BY classification"
        ).fetchall()
    assert rows == [
        ("AUTHORITATIVE_FIRST_RECEPTION",),
        ("RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE",),
    ]


def test_javascript_exponent_number_preserves_cross_language_batch_identity(tmp_path: Path) -> None:
    record = {**_event("binance", 0), "size": 4.07e-7}
    records_json = canonical_json_bytes([record]).replace(b"4.07e-07", b"4.07e-7")
    payload = {
        "schema_version": SPOOL_SCHEMA_VERSION,
        "producer_release_identity": "workstation-release:test",
        "runtime_release_identity": "runtime-release:test",
        "row_count": 1,
        "records_sha256": hashlib.sha256(records_json).hexdigest(),
    }
    document = {
        "schema_version": SPOOL_SCHEMA_VERSION,
        "batch_id": semantic_id("spool-batch", payload),
        "created_at_utc": "2026-08-14T12:00:01Z",
        "runtime_instance_id": "runtime-instance:test",
        "producer_release_identity": payload["producer_release_identity"],
        "runtime_release_identity": payload["runtime_release_identity"],
        "row_count": 1,
        "source_coverage": ["binance|perp|BTCUSDT|TRADE"],
        "records": [record],
    }
    raw = canonical_json_bytes(document).replace(b"4.07e-07", b"4.07e-7") + b"\n"
    source = tmp_path / "javascript-number.json"
    source.write_bytes(raw)
    assert read_continuous_spool(source).batch_id == document["batch_id"]


def _event(venue: str, index: int, *, extra: dict | None = None) -> dict:
    record = {
        "schema_version": EVENT_SCHEMA_VERSION,
        "venue": venue,
        "market_type": "perp",
        "symbol": "BTCUSDT",
        "instrument_id": "BTC-PERPETUAL" if venue == "deribit" else "BTCUSDT",
        "source": "websocket",
        "source_channel": "trades",
        "source_event_key": f"native-{index}",
        "source_sequence": index + 1,
        "exchange_event_time": f"2026-08-14T12:00:00.{index:03d}Z",
        "received_time": f"2026-08-14T12:00:00.{index + 10:03d}Z",
        "available_time": f"2026-08-14T12:00:00.{index + 11:03d}Z",
        "timing_provenance": "OBSERVED_LIVE",
        "side": "buy",
        "price": 60_000 + index,
        "size": 1,
    }
    return {**record, **(extra or {})}


def _write_spool(path: Path, records: list[dict]) -> Path:
    payload = {
        "schema_version": SPOOL_SCHEMA_VERSION,
        "producer_release_identity": "workstation-release:test",
        "runtime_release_identity": "runtime-release:test",
        "row_count": len(records),
        "records_sha256": hashlib.sha256(canonical_json_bytes(records)).hexdigest(),
    }
    document = {
        "schema_version": SPOOL_SCHEMA_VERSION,
        "batch_id": semantic_id("spool-batch", payload),
        "created_at_utc": "2026-08-14T12:00:01Z",
        "runtime_instance_id": "runtime-instance:test",
        "producer_release_identity": payload["producer_release_identity"],
        "runtime_release_identity": payload["runtime_release_identity"],
        "row_count": len(records),
        "source_coverage": sorted(
            {f"{record['venue']}|{record['market_type']}|{record['symbol']}|TRADE" for record in records}
        ),
        "records": records,
    }
    path.write_bytes(canonical_json_bytes(document) + b"\n")
    return path
