from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pyarrow.parquet as pq
import pytest
import errno

from backtest.tests.support.l2 import _frame, _checkpoint, _spool
import backtest.discovery.data.l2_persistence as persistence


def test_within_canonicalizes_root_but_preserves_escape_rejection(tmp_path):
    (tmp_path / 'nested').mkdir()
    root = tmp_path / 'nested' / '..'
    assert persistence._within(root, 'part.json') == tmp_path.resolve() / 'part.json'
    with pytest.raises(ValueError, match='escapes'):
        persistence._within(root, '../outside.json')


@pytest.mark.parametrize("operation", ["write", "fsync"])
def test_atomic_storage_io_failure_never_replaces_authority(tmp_path, monkeypatch, operation):
    target = tmp_path / "authority.json"
    target.write_text('{"old":true}')
    if operation == "fsync":
        def broken(_):
            raise OSError(errno.EIO, "synthetic fsync error")
        monkeypatch.setattr(persistence.os, "fsync", broken)
    else:
        original = Path.open
        class BrokenWrite:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def write(self, *_): raise OSError(errno.EIO, "synthetic write error")
        monkeypatch.setattr(Path, "open", lambda path, mode="r", *args, **kwargs:
                            BrokenWrite() if mode == "xb" else original(path, mode, *args, **kwargs))
    with pytest.raises(OSError, match="synthetic"):
        persistence._atomic_json(target, {"new": True})
    assert target.read_text() == '{"old":true}'

from backtest.discovery.data.l2_persistence import (
    FRAME_SCHEMA,
    _hash_fields,
    compact_dataset,
    main,
    replay_interval,
    serve,
    write_spool,
)


def test_exact_frame_parquet_schema_round_trip_and_duplicate_identity(tmp_path: Path) -> None:
    first = _frame("1", event="snapshot")
    spool = _spool(tmp_path / "batch.json", [first])
    output = write_spool(spool, tmp_path / "dataset")
    duplicate_spool = _spool(tmp_path / "duplicate.json", [first], created_at=1_200)
    duplicate_output = write_spool(duplicate_spool, tmp_path / "dataset")
    frame_file = next(item for item in output["files"] if item["dataset"] == "frames")
    table = pq.ParquetFile(tmp_path / "dataset" / frame_file["relative_path"]).read()

    assert table.schema.names == FRAME_SCHEMA.names
    assert table.schema.metadata == FRAME_SCHEMA.metadata
    assert table.column("bid_prices").to_pylist() == [["100.00"]]
    all_ids = [value for item in output["files"] + duplicate_output["files"] for value in pq.ParquetFile(tmp_path / "dataset" / item["relative_path"]).read().column("source_frame_id").to_pylist()]
    assert all_ids == [first["source_frame_id"]] * 2
    assert pq.ParquetFile(tmp_path / "dataset" / frame_file["relative_path"]).metadata.row_group(0).column(0).compression == "ZSTD"
    assert Path(output["commit_marker"]).is_file()


def test_int64_overflow_fails_with_machine_readable_schema_error(tmp_path: Path) -> None:
    source = _spool(tmp_path / "overflow.json", [_frame("1", seq_id=str(1 << 80))], validate=False)
    stdout, stderr = StringIO(), StringIO()
    assert main(["write", "--input", str(source), "--root", str(tmp_path / "dataset")], stdout=stdout, stderr=stderr) == 1
    assert stdout.getvalue() == ""
    assert json.loads(stderr.getvalue())["error"].startswith("L2_SCHEMA_INT64_RANGE:seq_id")
    assert not list((tmp_path / "dataset").rglob("*.parquet"))


@pytest.mark.parametrize("stage", ["after_temp_file", "after_parquet_publish"])
def test_fault_recovery_never_exposes_partial_or_loses_durable_facts(tmp_path: Path, stage: str) -> None:
    source = _spool(tmp_path / "batch.json", [_frame("1", event="snapshot"), _frame("2")])

    def fail(observed: str) -> None:
        if observed == stage:
            raise RuntimeError(stage)

    with pytest.raises(RuntimeError, match=stage):
        write_spool(source, tmp_path / "dataset", fault_hook=fail)
    authoritative = [path for path in (tmp_path / "dataset").rglob("*.parquet") if not path.name.endswith(".tmp")]
    if stage == "after_temp_file":
        assert authoritative == []
    else:
        assert sum(pq.ParquetFile(path).metadata.num_rows for path in authoritative) == 2
        assert replay_interval(tmp_path / "dataset", venue="okx", venue_symbol="BTC-USDT-SWAP", start_ms=0, end_ms=2_000) == []

    output = write_spool(source, tmp_path / "dataset")
    assert output["rows_written"] == 2
    assert sum(pq.ParquetFile(tmp_path / "dataset" / item["relative_path"]).metadata.num_rows for item in output["files"]) == 2


def test_commit_before_spool_delete_is_idempotent_and_invalid_reconstruction_fact_persists(tmp_path: Path) -> None:
    invalid_for_book = _frame("1", event="snapshot", bid_prices=["102"], ask_prices=["101"])
    source = _spool(tmp_path / "batch.json", [invalid_for_book])
    first = write_spool(source, tmp_path / "dataset")
    second = write_spool(source, tmp_path / "dataset")
    assert first == second
    assert len(list((tmp_path / "dataset").rglob("*.parquet"))) == 1
    assert source.is_file()


def test_control_checkpoint_and_bounded_readback_respect_untrusted_gap(tmp_path: Path) -> None:
    rows = [
        _frame("1", event="snapshot", available_time=1_000),
        _control("2", "BOOTSTRAP_COMPLETE", 1_001),
        _frame("3", available_time=1_002, prev_seq_id="10", bid_prices=["100.00"], bid_sizes=["2.0"]),
        _control("4", "DISCONNECT", 1_003),
        _frame("5", available_time=1_004, bid_prices=["100.00"], bid_sizes=["3.0"]),
        _control("6", "RESYNC_START", 1_005),
        _frame("7", event="snapshot", available_time=1_006, bid_prices=["99.0"], ask_prices=["100.0"]),
        _control("8", "RESYNC_COMPLETE", 1_007),
        _frame("9", available_time=1_008, prev_seq_id="10", bid_prices=["99.0"], bid_sizes=["4.0"]),
    ]
    source = _spool(tmp_path / "batch.json", rows, [_checkpoint()])
    output = write_spool(source, tmp_path / "dataset")
    assert {item["dataset"] for item in output["files"]} == {"frames", "controls", "checkpoints"}

    views = replay_interval(tmp_path / "dataset", venue="okx", venue_symbol="BTC-USDT-SWAP", start_ms=1_000, end_ms=1_008)
    assert any(view and view["best_bid"] == "100.00" for view in views)
    assert None in views
    assert views[-1] == {"available_time": 1_008, "best_bid": "99.0", "best_ask": "100.0"}


def test_replay_row_locators_preserve_stream_order_across_files_and_row_groups(tmp_path: Path, monkeypatch) -> None:
    # Physical Parquet order follows availability, which can differ from stream order.
    write_table = pq.write_table
    monkeypatch.setattr(pq, "write_table", lambda *a, **kw: write_table(*a, **{**kw, "row_group_size": 1}))
    dataset = tmp_path / "dataset"
    times = [1000, 1300, 1100, 1200]
    frames = [_frame(str(i+1), event="snapshot" if i == 0 else "delta", available_time=at,
                     seq_id=str(10+i), prev_seq_id="-1" if i == 0 else str(9+i),
                     bid_prices=["100.00", "99.00"], bid_sizes=[str(i+1), "1.0"])
              for i, at in enumerate(times)]
    for part, records in enumerate([frames[::2], frames[1::2]]):
        write_spool(_spool(tmp_path / f"{part}.json", records, created_at=1400+part), dataset)
    write_spool(_spool(tmp_path / "control.json", [_control("5", "DISCONNECT", 1400)]), dataset)
    from backtest.discovery.data.l2_replay_reader import replay
    trace = []
    views = replay(dataset, venue="okx", venue_symbol="BTC-USDT-SWAP", start_ms=0,
                   end_ms=1400, trace=trace, authoritative=True)
    assert [v["available_time"] for v in views[:-1]] == times
    assert views[-1] is None and all(decision["accepted"] for decision in trace)
    assert trace[-1]["trustBefore"] == "LIVE" and trace[-1]["trustAfter"] == "UNTRUSTED"


def test_replay_bounds_footer_metadata_across_many_parts(tmp_path: Path) -> None:
    import inspect
    from backtest.discovery.data.l2_replay_reader import replay

    dataset = tmp_path / "dataset"
    for i in range(12):
        frame = _frame(str(i + 1), event="snapshot" if i == 0 else "delta",
                       available_time=1_000 + i, seq_id=str(10 + i),
                       prev_seq_id="-1" if i == 0 else str(9 + i))
        write_spool(_spool(tmp_path / f"{i}.json", [frame], created_at=2_000 + i), dataset)

    class Trace:
        def __init__(self):
            self.peak = 0
            self.decisions = []

        def append(self, decision):
            frame = inspect.currentframe().f_back
            try:
                self.peak = max(self.peak, len(frame.f_locals["metadata"]))
            finally:
                del frame
            self.decisions.append(decision)

    trace = Trace()
    output = replay(dataset, venue="okx", venue_symbol="BTC-USDT-SWAP",
                    start_ms=0, end_ms=1_011, trace=trace, authoritative=True)
    assert [view["available_time"] for view in output] == list(range(1_000, 1_012))
    assert len(trace.decisions) == 12 and all(item["accepted"] for item in trace.decisions)
    assert trace.peak <= 8


def test_cli_stdout_is_exactly_one_json_document(tmp_path: Path) -> None:
    source = _spool(tmp_path / "batch.json", [_frame("1", event="snapshot")])
    stdout, stderr = StringIO(), StringIO()
    assert main(["write", "--input", str(source), "--root", str(tmp_path / "dataset")], stdout=stdout, stderr=stderr) == 0
    assert stderr.getvalue() == ""
    assert stdout.getvalue().count("\n") == 1
    assert json.loads(stdout.getvalue())["schema_version"] == "l2-parquet-landing-output-v1"


def test_persistent_protocol_serves_multiple_requests_without_stdout_corruption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spool_root = tmp_path / "spool"
    spool_root.mkdir()
    first = _spool(spool_root / "first.json", [_frame("1", event="snapshot")])
    second = _spool(spool_root / "second.json", [_frame("2")], created_at=1_200)
    outside = _spool(tmp_path / "outside.json", [_frame("3")], created_at=1_300)
    original = persistence.write_spools

    def noisy_write(sources: list[Path], root: Path, **kwargs: object) -> list[dict[str, object]]:
        print("simulated PyArrow progress")
        return original(sources, root, **kwargs)

    monkeypatch.setattr(persistence, "write_spools", noisy_write)
    requests = [
        "not-json",
        json.dumps({"protocol_version": "l2-parquet-writer-v1", "request_id": "ping-1", "op": "ping"}),
        json.dumps({"protocol_version": "l2-parquet-writer-v1", "request_id": "empty-1", "op": "write_segments", "segment_paths": []}),
        json.dumps({"protocol_version": "l2-parquet-writer-v1", "request_id": "outside-1", "op": "write_segments", "segment_paths": [str(outside)]}),
        json.dumps({"protocol_version": "l2-parquet-writer-v1", "request_id": "write-1", "op": "write_segments", "segment_paths": [str(first), str(second)]}),
        json.dumps({"protocol_version": "l2-parquet-writer-v1", "request_id": "write-2", "op": "write_segments", "segment_paths": [str(second)]}),
        json.dumps({"protocol_version": "l2-parquet-writer-v1", "request_id": "stop-1", "op": "shutdown"}),
    ]
    stdout, stderr = StringIO(), StringIO()
    assert serve(spool_root, tmp_path / "dataset", stdin=StringIO("\n".join(requests)), stdout=stdout, stderr=stderr) == 0
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert responses[0] == {"protocol_version": "l2-parquet-writer-v1", "state": "READY"}
    assert [response.get("request_id") for response in responses[1:]] == [None, "ping-1", "empty-1", "outside-1", "write-1", "write-2", "stop-1"]
    assert [response["ok"] for response in responses[1:]] == [False, True, False, False, True, True, True]
    assert "simulated PyArrow progress" not in stdout.getvalue()
    assert stderr.getvalue().count("simulated PyArrow progress") == 2
    assert [item["rows_written"] for item in responses[5]["result"]["outputs"]] == [1, 1]
    assert len({item["commit_marker"] for item in responses[5]["result"]["outputs"]}) == 1
    assert responses[6]["result"]["outputs"][0]["rows_written"] == 1


def test_compaction_preserves_identities_reconciles_replay_and_is_idempotent(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    duplicate = _frame("1", event="snapshot")
    write_spool(_spool(tmp_path / "first.json", [duplicate]), dataset)
    write_spool(_spool(tmp_path / "second.json", [duplicate], created_at=1_200), dataset)

    first = compact_dataset(dataset, force=True)
    active = persistence._active_files(dataset)
    assert len(first["logical_hashes"]) == 1
    assert first["input_rows"] == 2
    assert first["output_rows"] == 1
    assert first["duplicate_identities"] == 1
    assert first["duplicates_reconciled"] == 1
    assert len([path for path in active if "l2" in path.parts]) == 1
    assert sum(pq.ParquetFile(path).metadata.num_rows for path in active) == 1
    assert compact_dataset(dataset, force=True)["compactions"] == 0
    assert len(list(dataset.rglob("*.parquet"))) == 1


def test_duckdb_compaction_matches_v1_hash_rows_order_and_exact_strings(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    rows = [
        _frame("1", event="snapshot", available_time=1_000, bid_prices=["80000.00"], ask_prices=["80001.0"]),
        _frame("2", available_time=2_000, bid_prices=["80000.0"], ask_prices=["80001.00"]),
    ]
    write_spool(_spool(tmp_path / "a.json", rows), dataset)
    write_spool(_spool(tmp_path / "b.json", [rows[0]], created_at=2_100), dataset)
    earlier = _frame("3", available_time=500, bid_prices=["7.0"], ask_prices=["8.00"])
    write_spool(_spool(tmp_path / "c.json", [earlier], created_at=2_200), dataset)
    source_rows = [row for path in persistence._active_files(dataset) for row in pq.ParquetFile(path).read().to_pylist()]
    unique = {row["source_frame_id"]: row for row in source_rows}
    ordered = sorted(unique.values(), key=lambda row: (persistence._millis(row["available_time"]), row["cycle_id"], row["stream_ordinal"], row["source_frame_id"]))
    expected_hash = _hash_fields("microstructure.l2-compaction-logical.v1", [("dataset", "frames"), ("rows", persistence._json_rows(ordered))])

    result = compact_dataset(dataset, force=True)
    output = next(path for path in persistence._active_files(dataset) if path.name.startswith("compact-"))
    observed = pq.ParquetFile(output).read()
    assert result["logical_hashes"] == [expected_hash]
    assert persistence._json_rows(observed.to_pylist()) == persistence._json_rows(ordered)
    assert observed.schema == FRAME_SCHEMA
    assert observed.column("bid_prices").to_pylist() == [["7.0"], ["80000.00"], ["80000.0"]]


def test_identity_first_fast_path_and_many_large_identical_duplicates(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    directory = root / "l2/schema_v1"
    directory.mkdir(parents=True)
    unique_sources = [directory / "unique-a.parquet", directory / "unique-b.parquet"]
    pq.write_table(persistence._table([_frame("1")], FRAME_SCHEMA), unique_sources[0])
    pq.write_table(persistence._table([_frame("2")], FRAME_SCHEMA), unique_sources[1])
    unique = persistence._compact_parts(root, "frames", unique_sources, None, bucket=("1970-01-01T00", "CLOSED_HOUR"))
    assert unique["duplicate_identities"] == unique["duplicates_reconciled"] == 0
    assert unique["output_rows"] == 2

    root = tmp_path / "duplicates"
    directory = root / "l2/schema_v1"
    directory.mkdir(parents=True)
    prices = [f"{80_000 + value}.00" for value in range(2_000)]
    sizes = [f"{value}.000" for value in range(2_000)]
    repeated = _frame("1", bid_prices=prices, bid_sizes=sizes, ask_prices=prices[::-1], ask_sizes=sizes[::-1])
    sources = [directory / "many-a.parquet", directory / "many-b.parquet"]
    pq.write_table(persistence._table([repeated] * 10 + [_frame("2")], FRAME_SCHEMA), sources[0])
    pq.write_table(persistence._table([repeated] * 11, FRAME_SCHEMA), sources[1])
    result = persistence._compact_parts(root, "frames", sources, None, bucket=("1970-01-01T00", "CLOSED_HOUR"))
    output = pq.ParquetFile(root / result["output"]["relative_path"]).read()
    assert result["duplicate_identities"] == 1
    assert result["input_rows"] == 22 and result["output_rows"] == 2 and result["duplicates_reconciled"] == 20
    assert output.column("bid_prices").to_pylist()[0] == prices


def test_duplicate_decimal_lexeme_difference_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    directory = root / "l2/schema_v1"
    directory.mkdir(parents=True)
    first = _frame("1", bid_prices=["80000.0"])
    conflict = dict(first)
    conflict["bid_prices"] = ["80000.00"]
    sources = [directory / "one.parquet", directory / "two.parquet"]
    pq.write_table(persistence._table([first], FRAME_SCHEMA), sources[0])
    pq.write_table(persistence._table([conflict], FRAME_SCHEMA), sources[1])
    with pytest.raises(ValueError, match="compaction identity conflict"):
        persistence._compact_parts(root, "frames", sources, None, bucket=("1970-01-01T00", "CLOSED_HOUR"))
    assert not list((root / "compaction/commits").glob("*.json"))
    assert sources[0].is_file() and sources[1].is_file()
    assert not list((root / "compaction/temp").glob("job-*"))


def test_force_splits_hour_into_hard_bounded_outputs(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    for value in range(1, 7):
        write_spool(_spool(tmp_path / f"{value}.json", [_frame(str(value))], created_at=1_100 + value), dataset)
    result = compact_dataset(dataset, force=True, target_bytes=10**12, target_rows=10**9,
                             hard_rows=10, hard_uncompressed_bytes=10**9, hard_source_parts=2)
    assert result["compactions"] == result["output_parts"] == 3
    assert result["source_parts"] == 6 and result["max_chunk_rows"] == 2
    assert result["hard_bounds"]["source_parts"] == 2
    assert all("hour=00" in path.as_posix() for path in persistence._active_files(dataset))


def test_bounded_compaction_resumes_large_backlog_and_retires_each_batch(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    for value in range(1, 83):
        write_spool(_spool(tmp_path / f"{value}.json", [_frame(str(value))], created_at=1_100 + value), dataset)
    invocations = []
    while not invocations or not invocations[-1]["maintenance_quiescent"]:
        invocations.append(compact_dataset(dataset, force=True, target_bytes=10**12, target_rows=10**9,
                                           hard_source_parts=2, max_groups=4))
    assert [item["compactions"] for item in invocations] == [4] * 10 + [1]
    assert all(item["selected_group_count"] <= 4 for item in invocations)
    assert sum(len(item["timing"]["group_execution_ms"]) for item in invocations) == 41
    active = persistence._active_files(dataset)
    assert len(active) == 41
    assert sum(pq.ParquetFile(path).metadata.num_rows for path in active) == 82
    assert len(list(dataset.rglob("part-*.parquet"))) == 0
    assert not list((dataset / "compaction/temp").glob("job-*"))


def test_interrupted_bounded_invocation_preserves_prior_group_and_resumes(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    sources = [dataset / write_spool(_spool(tmp_path / f"{value}.json", [_frame(str(value))], created_at=1_100 + value), dataset)["files"][0]["relative_path"] for value in range(1, 7)]
    groups_started = 0

    def interrupt_second_group(stage: str) -> None:
        nonlocal groups_started
        if stage == "compaction_before_duckdb":
            groups_started += 1
            if groups_started == 2:
                raise RuntimeError("injected timeout")

    with pytest.raises(RuntimeError, match="injected timeout"):
        compact_dataset(dataset, force=True, target_bytes=10**12, target_rows=10**9,
                        hard_source_parts=2, max_groups=3, fault_hook=interrupt_second_group)
    assert not sources[0].exists() and not sources[1].exists()
    assert all(source.exists() for source in sources[2:])
    resumed = compact_dataset(dataset, force=True, target_bytes=10**12, target_rows=10**9,
                              hard_source_parts=2, max_groups=3)
    assert resumed["compactions"] == 2 and resumed["maintenance_quiescent"] is True
    active = persistence._active_files(dataset)
    assert sum(pq.ParquetFile(path).metadata.num_rows for path in active) == 6


def test_recovery_removes_stale_temp_and_published_uncommitted_output(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    stale = dataset / "compaction/temp/job-dead/output.parquet"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"not authoritative")
    orphan = dataset / "l2/schema_v1/venue=okx/symbol=BTCUSDT/hour=00/compact-uncommitted.parquet"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"not authoritative")
    result = compact_dataset(dataset, force=True)
    assert result["maintenance_quiescent"] is True and result["compactions"] == 0
    assert result["cleanup"] == {
        "stale_temp_removed": ["compaction/temp/job-dead"],
        "published_uncommitted_removed": [orphan.relative_to(dataset).as_posix()],
    }
    assert not stale.exists() and not orphan.exists()


def test_quiescence_waits_for_bounded_obsolete_source_retirement(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    sources = [dataset / write_spool(_spool(tmp_path / f"{value}.json", [_frame(str(value))], created_at=1_100 + value), dataset)["files"][0]["relative_path"] for value in range(1, 7)]
    for index in range(0, 6, 2):
        persistence._compact_parts(dataset, "frames", sources[index:index + 2], None)
    results = [compact_dataset(dataset, force=True, max_groups=1, hard_source_parts=2)]
    while not results[-1]["maintenance_quiescent"]:
        results.append(compact_dataset(dataset, force=True, max_groups=1, hard_source_parts=2))
    assert [item["retired_source_parts"] for item in results] == [2, 2, 2]
    assert [item["compactions"] for item in results] == [0, 0, 0]
    assert not any(source.exists() for source in sources)


@pytest.mark.parametrize("dataset_name", ["frames", "controls", "checkpoints"])
@pytest.mark.parametrize("conflict", [False, True])
def test_duckdb_duplicate_and_conflict_semantics_for_every_l2_dataset(tmp_path: Path, dataset_name: str, conflict: bool) -> None:
    if dataset_name == "frames":
        schema, row, changed = FRAME_SCHEMA, _frame("1"), "bid_sizes"
    elif dataset_name == "controls":
        schema, row, changed = persistence.CONTROL_SCHEMA, _control("1", "CONNECT", 1_000), "reason_code"
    else:
        schema, row, changed = persistence.CHECKPOINT_SCHEMA, _checkpoint(), "native_sequence_watermark"
    other = dict(row)
    if conflict:
        other[changed] = ["9.0"] if changed == "bid_sizes" else "different"
    root = tmp_path / "dataset"
    directory = root / ("l2/schema_v1" if dataset_name == "frames" else f"{dataset_name}/schema_v1")
    directory.mkdir(parents=True)
    sources = [directory / "one.parquet", directory / "two.parquet"]
    pq.write_table(persistence._table([row], schema), sources[0])
    pq.write_table(persistence._table([other], schema), sources[1])
    if conflict:
        with pytest.raises(ValueError, match="compaction identity conflict"):
            persistence._compact_parts(root, dataset_name, sources, None, bucket=("1970-01-01T00", "CLOSED_HOUR"))
    else:
        result = persistence._compact_parts(root, dataset_name, sources, None, bucket=("1970-01-01T00", "CLOSED_HOUR"))
        assert result["input_rows"] == 2 and result["output_rows"] == 1 and result["duplicates_reconciled"] == 1


def test_compaction_snapshot_preserves_concurrent_new_landing(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    initial = [write_spool(_spool(tmp_path / f"{i}.json", [_frame(str(i))]), dataset) for i in range(1, 4)]
    old_markers = {Path(item["commit_marker"]): Path(item["commit_marker"]).read_bytes() for item in initial}
    new = []

    def land_during_compaction(stage: str) -> None:
        if stage == "compaction_after_selection":
            for i in range(4, 7):
                new.append(write_spool(_spool(tmp_path / f"{i}.json", [_frame(str(i))]), dataset))

    result = compact_dataset(dataset, target_rows=2, target_bytes=10**12, fault_hook=land_during_compaction)
    assert result["source_parts"] == 2
    assert result["input_manifest"]["landing_marker_count"] == 3
    active = persistence._active_files(dataset)
    assert len(active) == 5  # X, C, D, E, F; the snapshot never selects D/E/F.
    identities = [row["source_frame_id"] for f in active for row in pq.ParquetFile(f).read().to_pylist()]
    assert len(identities) == len(set(identities)) == 6
    assert set(identities) == {_frame(str(i))["source_frame_id"] for i in range(1, 7)}
    assert all((dataset / item["files"][0]["relative_path"]).resolve() in active for item in new)
    assert all(file.read_bytes() == before for file, before in old_markers.items())


def test_landing_retry_after_compaction_retired_unacknowledged_sources(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    batches = [_spool(tmp_path / f"{i}.json", [_frame(str(i))]) for i in range(1, 4)]
    outputs = [write_spool(batch, dataset) for batch in batches]
    compact_dataset(dataset, force=True)
    index = persistence._build_commit_index(dataset)
    assert persistence.write_spools(batches, dataset, commit_index=index) == outputs
    assert len(persistence._active_files(dataset)) == 1


def test_persistent_recovery_index_contains_only_pending_batches_and_evicts_after_resolution(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    spool_root = tmp_path / "spool"
    pending_root = spool_root / "okx-BTCUSDT" / "pending"
    pending_root.mkdir(parents=True)
    pending = _spool(pending_root / "pending.json", [_frame("1", event="snapshot")])
    historical = _spool(tmp_path / "historical.json", [_frame("2")], created_at=1_200)
    pending_output = write_spool(pending, dataset)
    write_spool(historical, dataset)

    pending_ids = persistence._pending_batch_ids(spool_root)
    index = persistence._build_commit_index(dataset, pending_ids)
    assert set(index) == {pending_output["batch_id"]}

    request = json.dumps({"protocol_version": persistence.PROTOCOL_VERSION, "request_id": "recover", "op": "write_segments", "segment_paths": [str(pending)]})
    shutdown = json.dumps({"protocol_version": persistence.PROTOCOL_VERSION, "request_id": "stop", "op": "shutdown"})
    stdout = StringIO()
    assert serve(spool_root, dataset, stdin=StringIO(f"{request}\n{shutdown}\n"), stdout=stdout) == 0
    response = json.loads(stdout.getvalue().splitlines()[1])
    assert response["result"]["outputs"] == [pending_output]
    assert response["result"]["metrics"]["commit_index_size"] == 0
    assert response["result"]["metrics"]["arrow_bytes_allocated"] >= 0


def test_landing_protocol_cannot_execute_maintenance(tmp_path: Path) -> None:
    stdout = StringIO()
    request = {"protocol_version": persistence.PROTOCOL_VERSION, "request_id": "maintenance", "op": "compact",
               "target_bytes": 1, "target_rows": 1, "force": True}
    serve(tmp_path / "spool", tmp_path / "dataset", stdin=StringIO(json.dumps(request)), stdout=stdout)
    response = json.loads(stdout.getvalue().splitlines()[1])
    assert response["ok"] is False and response["error"] == "unknown operation"


@pytest.mark.parametrize("stage", ["compaction_after_temp", "compaction_after_publish", "compaction_after_commit_before_retirement"])
def test_compaction_crash_always_leaves_one_readable_truth(tmp_path: Path, stage: str) -> None:
    dataset = tmp_path / "dataset"
    write_spool(_spool(tmp_path / "first.json", [_frame("1", event="snapshot")]), dataset)
    write_spool(_spool(tmp_path / "second.json", [_frame("2")], created_at=1_200), dataset)

    def fail(observed: str) -> None:
        if observed == stage:
            raise RuntimeError(stage)

    with pytest.raises(RuntimeError, match=stage):
        compact_dataset(dataset, force=True, fault_hook=fail)
    active = persistence._active_files(dataset)
    assert sum(pq.ParquetFile(path).metadata.num_rows for path in active) == 2
    assert len(active) in {1, 2}


def test_compaction_multigeneration_retired_intermediate(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    parts = [
        dataset / write_spool(_spool(tmp_path / f"{i}.json", [_frame(str(i))]), dataset)["files"][0]["relative_path"]
        for i in range(1, 4)
    ]
    first = persistence._compact_parts(dataset, "frames", parts[:2], None)
    persistence._retire_committed_sources(dataset)
    intermediate = dataset / first["output"]["relative_path"]
    second = persistence._compact_parts(dataset, "frames", [intermediate, parts[2]], None)
    # Reproduce the legitimate post-retirement disk state independently of the bug.
    intermediate.unlink()
    parts[2].unlink()
    terminal = dataset / second["output"]["relative_path"]
    assert set(dataset.rglob("*.parquet")) == {terminal}
    assert len(list((dataset / "compaction/commits").glob("*.json"))) == 2
    assert persistence._active_files(dataset) == {terminal}
    persistence._retire_committed_sources(dataset)


def test_hourly_compaction_never_recompacts_immutable_outputs(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    expected = [_frame(str(i)) for i in range(1, 5)]
    for i, frame in enumerate(expected[:2], 1):
        write_spool(_spool(tmp_path / f"{i}.json", [frame]), dataset)
    compact_dataset(dataset, force=True)
    first_marker = next((dataset / "compaction/commits").glob("*.json"))
    first_contents = first_marker.read_bytes()
    first_output = persistence._active_files(dataset).pop()
    for i, frame in enumerate(expected[2:], 3):
        write_spool(_spool(tmp_path / f"{i}.json", [frame]), dataset)
    result = compact_dataset(dataset, force=True)
    active = persistence._active_files(dataset)
    assert result["compactions"] == 1 and len(active) == 2 and first_output in active
    assert first_marker.read_bytes() == first_contents
    newest = max((dataset / "compaction/commits").glob("*.json"), key=lambda path: path.stat().st_mtime_ns)
    assert first_output.relative_to(dataset).as_posix() not in json.loads(newest.read_text())["sources"]
    rows = persistence._read_matching(dataset / "l2", "okx", "BTC-USDT-SWAP")
    assert persistence._json_rows(sorted(rows, key=lambda row: row["stream_ordinal"])) == [
        persistence._json_rows(persistence._table([frame], FRAME_SCHEMA).to_pylist())[0] for frame in expected
    ]
    assert compact_dataset(dataset, force=True)["compactions"] == 0


@pytest.mark.parametrize("corruption", ["missing", "hash", "size", "rows", "retired_missing", "retired_corrupt"])
def test_compaction_terminal_corruption_fails_before_any_retirement(tmp_path: Path, corruption: str) -> None:
    dataset = tmp_path / "dataset"
    parts = [dataset / write_spool(_spool(tmp_path / f"{i}.json", [_frame(str(i))]), dataset)["files"][0]["relative_path"] for i in range(1, 4)]
    first = persistence._compact_parts(dataset, "frames", parts[:2], None)
    intermediate = dataset / first["output"]["relative_path"]
    second = persistence._compact_parts(dataset, "frames", [intermediate, parts[2]], None)
    terminal = dataset / second["output"]["relative_path"]
    unknown = terminal.with_name("unknown.parquet")
    unknown.write_bytes(b"uncommitted")
    temporary = terminal.with_name("output.tmp")
    temporary.write_bytes(b"temporary")
    if corruption == "missing":
        terminal.unlink()
    elif corruption == "hash":
        data = bytearray(terminal.read_bytes())
        data[10] ^= 1
        terminal.write_bytes(data)
    elif corruption == "size":
        terminal.write_bytes(terminal.read_bytes()[:-1])
    elif corruption == "rows":
        second["output"]["row_count"] += 1
        persistence._atomic_json(dataset / "compaction/commits" / f"{second['logical_hash']}.json", {k: v for k, v in second.items() if k != "source_part_count"})
    elif corruption == "retired_missing":
        intermediate.unlink()
        parts[0].unlink()
    else:
        intermediate.write_bytes(b"corrupt retired ancestor")
    if corruption.startswith("retired"):
        assert persistence._active_files(dataset) == {terminal}
        persistence._retire_committed_sources(dataset)
        assert all(not part.exists() for part in parts + [intermediate])
    else:
        for operation in (persistence._active_files, persistence._retire_committed_sources):
            with pytest.raises(ValueError, match="committed L2 Parquet"):
                operation(dataset)
            assert all(part.is_file() for part in parts + [intermediate])
    assert unknown.read_bytes() == b"uncommitted"
    assert temporary.read_bytes() == b"temporary"


@pytest.mark.parametrize("conflict", ["competing", "self", "cycle", "unknown", "version", "duplicate_output"])
def test_compaction_lineage_conflicts_fail_closed(tmp_path: Path, conflict: str) -> None:
    dataset = tmp_path / "dataset"
    parts = [dataset / write_spool(_spool(tmp_path / f"{i}.json", [_frame(str(i))]), dataset)["files"][0]["relative_path"] for i in range(1, 4)]
    first = persistence._compact_parts(dataset, "frames", parts[:2], None)
    marker_path = dataset / "compaction/commits" / f"{first['logical_hash']}.json"
    marker = json.loads(marker_path.read_text())
    extra = json.loads(marker_path.read_text())
    if conflict == "competing":
        extra["output"]["relative_path"] = extra["output"]["relative_path"].replace("compact-", "competing-")
    elif conflict == "self":
        marker["sources"][0] = marker["output"]["relative_path"]
    elif conflict == "cycle":
        extra["output"]["relative_path"] = extra["output"]["relative_path"].replace("compact-", "cycle-")
        extra["sources"] = [marker["output"]["relative_path"]]
        marker["sources"] = [extra["output"]["relative_path"]]
    elif conflict == "unknown":
        marker["sources"][0] = marker["sources"][0].replace("part-", "unknown-")
    elif conflict == "version":
        marker["schema_version"] = "unsupported"
    else:
        extra["output"]["sha256"] = "0" * 64
    persistence._atomic_json(marker_path, marker)
    if conflict in {"competing", "cycle", "duplicate_output"}:
        persistence._atomic_json(marker_path.with_name("extra.json"), extra)
    for operation in (persistence._active_files, persistence._retire_committed_sources):
        with pytest.raises(ValueError, match="COMPACTION_LINEAGE_CONFLICT"):
            operation(dataset)
    assert all(part.is_file() for part in parts)


def test_compaction_hashes_only_terminal_leaves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    test_hourly_compaction_never_recompacts_immutable_outputs(tmp_path)
    dataset = tmp_path / "dataset"
    original = persistence._sha256_file
    hashed = []

    def record(path: Path) -> str:
        hashed.append(path)
        return original(path)

    monkeypatch.setattr(persistence, "_sha256_file", record)
    active, _ = persistence._resolve_compaction_lineage(dataset)
    assert hashed == []
    assert persistence._active_files(dataset) == active
    assert set(hashed) == active and len(hashed) == 2


def _control(ordinal: str, event: str, observed_time: int) -> dict[str, object]:
    row: dict[str, object] = {
        "schema_version": "l2-control-event-v1", "control_event_id": "", "venue": "okx", "market_type": "perpetual",
        "symbol": "BTCUSDT", "venue_symbol": "BTC-USDT-SWAP", "cycle_id": "c1", "stream_ordinal": ordinal,
        "event_type": event, "observed_time": observed_time, "reason_code": None, "related_source_frame_id": None,
        "applied_through_source_frame_id": None,
    }
    fields = ["venue", "market_type", "symbol", "venue_symbol", "cycle_id", "stream_ordinal", "event_type", "observed_time", "reason_code", "related_source_frame_id", "applied_through_source_frame_id"]
    row["control_event_id"] = _hash_fields("microstructure.l2-control-event.v1", [(name, row[name]) for name in fields])
    return row
