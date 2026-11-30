import json

import pytest

from backtest.discovery.data import segment_certification as s, l2_persistence as p
from backtest.discovery.data.v2_manifest import load_manifest, product_for
from backtest.discovery.data.v2_worker import validate
from backtest.discovery.data.v2_validation import validate_l2_rows
from backtest.tests.test_l2_persistence import _frame, _spool


def test_canonical_hourly_l2_worker_and_recovery(tmp_path):
    product = product_for(load_manifest(), venue="okx", product="perpetual_l2", instrument="BTC-USDT-SWAP")
    records = [_frame("1", event="snapshot", available_time=s.HOUR_MS-1),
               _frame("2", available_time=s.HOUR_MS, prev_seq_id="10", seq_id="11", bid_sizes=["3"]),
               _frame("3", available_time=s.HOUR_MS, prev_seq_id="11", seq_id="12", bid_sizes=["4"])]
    output = p.write_spool(_spool(tmp_path/"input.json", records), tmp_path)
    data = [s.artifact(tmp_path, f["relative_path"], "data") for f in output["files"]]
    marker = s.artifact(tmp_path, str(__import__('pathlib').Path(output["commit_marker"]).relative_to(tmp_path)).replace("\\", "/"), "marker")
    previous = None
    for hour in range(2):
        identity = s.segment_identity({**product, "run_id": "fixture"}, hour*s.HOUR_MS)
        counts = dict.fromkeys(("raw", "normalized", "persisted"), 1 if hour == 0 else 2)
        coverage = dict(schema_version="v2-segment-coverage-v1", identity=identity, transport="PASS", normalization="PASS",
                        durable_barrier="PASS", maintenance="PASS", counts=counts, start_ms=hour*s.HOUR_MS,
                        end_ms=(hour+1)*s.HOUR_MS, data_hashes=sorted(a["sha256"] for a in data))
        (tmp_path/f"coverage-{hour}.json").write_text(json.dumps(coverage))
        refs = data+[marker, s.artifact(tmp_path, f"coverage-{hour}.json", "coverage")]
        s.freeze(tmp_path, identity, refs, barrier_ms=(hour+1)*s.HOUR_MS, counts=counts,
                 coverage_start_ms=hour*s.HOUR_MS, coverage_end_ms=(hour+1)*s.HOUR_MS)
        cert = s.certify(tmp_path, identity, lambda frozen, prev: validate(tmp_path, frozen, prev), previous=previous)
        assert cert["verdict"] == "PASS"
        previous = cert
    segmented = cert["evidence"]["end_state"]
    monolithic = validate_l2_rows(product, records, start_ms=0, end_ms=2*s.HOUR_MS)
    assert monolithic["checkpoint"] == segmented
    assert cert["evidence"]["strict_st_minus"] == "PASS"


def test_l2_boundary_refuses_gap_disconnect_and_future_checkpoint():
    product = product_for(load_manifest(), venue="okx", product="perpetual_l2", instrument="BTC-USDT-SWAP")
    first = _frame("1", event="snapshot", available_time=s.HOUR_MS-1)
    result = validate_l2_rows(product, [first], start_ms=0, end_ms=s.HOUR_MS)
    with pytest.raises(ValueError, match="frontier"):
        validate_l2_rows(product, [_frame("3", available_time=s.HOUR_MS)], start_ms=s.HOUR_MS, end_ms=2*s.HOUR_MS, previous=result["checkpoint"])
    with pytest.raises(ValueError, match="strict"):
        validate_l2_rows(product, [], start_ms=s.HOUR_MS-1, end_ms=2*s.HOUR_MS, previous=result["checkpoint"])


def test_cross_hour_availability_inversion_defers_only_witnessed_dependencies():
    from backtest.discovery.data.v2_validation import l2_witness
    product = product_for(load_manifest(), venue="okx", product="perpetual_l2", instrument="BTC-USDT-SWAP")
    initial = _frame("1", event="snapshot", available_time=s.HOUR_MS-3)
    future = _frame("2", available_time=s.HOUR_MS+1, prev_seq_id="10", seq_id="11", bid_sizes=["3"])
    delayed = _frame("3", available_time=s.HOUR_MS-1, prev_seq_id="11", seq_id="12", bid_sizes=["4"])
    with pytest.raises(ValueError, match="frontier"):
        validate_l2_rows(product, [initial, delayed], start_ms=0, end_ms=s.HOUR_MS)
    first = validate_l2_rows(product, [initial, delayed], start_ms=0, end_ms=s.HOUR_MS, future_witnesses=[l2_witness(future)])
    assert first["rows"] == 2 and first["checkpoint"]["frontier"] == "1"
    assert first["checkpoint"]["sides"]["bids"] == [["100.00", "1.0"]]
    second = validate_l2_rows(product, [future], start_ms=s.HOUR_MS, end_ms=2*s.HOUR_MS, previous=first["checkpoint"])
    whole = validate_l2_rows(product, [initial, future, delayed], start_ms=0, end_ms=2*s.HOUR_MS)
    assert second["rows"] == 1 and second["checkpoint"] == whole["checkpoint"]
    with pytest.raises(ValueError, match="frontier|dependency"):
        validate_l2_rows(product, [], start_ms=s.HOUR_MS, end_ms=2*s.HOUR_MS, previous=first["checkpoint"])
    changed = _frame("2", available_time=s.HOUR_MS+1, prev_seq_id="10", seq_id="11", bid_sizes=["9"])
    with pytest.raises(ValueError, match="dependency"):
        validate_l2_rows(product, [changed], start_ms=s.HOUR_MS, end_ms=2*s.HOUR_MS, previous=first["checkpoint"])


def test_native_trade_identity_without_inventing_source_sequence():
    from backtest.tests.test_trade_audit_closure import valid_row
    from backtest.discovery.data.v2_worker import validate_trades
    product = product_for(load_manifest(), venue="binance", product="perpetual_trades", instrument="BTCUSDT")
    first = {**valid_row(), "instrument_id": "BTCUSDT", "observation_id": "", "source_event_key": "900719925474099312345", "source_sequence": None}
    second = {**first, "source_event_key": "900719925474099312346"}
    checkpoint = validate_trades(product, [first], None)["checkpoint"]
    assert validate_trades(product, [second], checkpoint)["checkpoint"] == validate_trades(product, [first, second], None)["checkpoint"]
    with pytest.raises(ValueError, match="regression/duplicate"):
        validate_trades(product, [first], checkpoint)
    with pytest.raises(ValueError, match="duplicate native"):
        validate_trades(product, [first, first], None)


def test_canonical_mbo_snapshot_two_hours_and_missing_seed(tmp_path):
    from backtest.discovery.data.coinbase_mbo import publish_batch, publish_snapshot, raw_event
    product = product_for(load_manifest(), venue="coinbase", product="full", instrument="BTC-USD")
    seed = publish_snapshot(tmp_path, "BTC-USD", json.dumps(dict(sequence=10, bids=[["100", "2", "seed"]], asks=[["102", "1", "ask"]])), 0)
    messages = [dict(type="open", order_id="new", price="100", remaining_size="3"),
                dict(type="match", maker_order_id="new", taker_order_id="t", trade_id="1", price="100", size="1")]
    previous = None
    for hour, message in enumerate(messages):
        event = raw_event(json.dumps(dict(product_id="BTC-USD", sequence=11+hour, side="buy", time="2026-10-01T00:00:00Z", **message)),
                          s.HOUR_MS-1+hour, occurrence=hour+1)
        published = publish_batch(tmp_path, [event])
        refs = [s.artifact(tmp_path, published["path"], "data"),
                s.artifact(tmp_path, f"mbo/commits/{published['batch_id']}.json", "marker")]
        if hour == 0:
            from pathlib import Path
            refs += [s.artifact(tmp_path, seed["path"], "checkpoint"),
                     s.artifact(tmp_path, f"mbo/commits/snapshot-{Path(seed['path']).stem}.json", "marker")]
        identity = s.segment_identity({**product, "run_id": "mbo-fixture"}, hour*s.HOUR_MS)
        counts = dict(raw=1, normalized=1, persisted=1)
        coverage = dict(schema_version="v2-segment-coverage-v1", identity=identity, transport="PASS", normalization="PASS",
                        durable_barrier="PASS", maintenance="PASS", counts=counts, start_ms=hour*s.HOUR_MS,
                        end_ms=(hour+1)*s.HOUR_MS, data_hashes=sorted(a["sha256"] for a in refs if a["role"] == "data"))
        (tmp_path/f"coverage-{hour}.json").write_text(json.dumps(coverage))
        refs.append(s.artifact(tmp_path, f"coverage-{hour}.json", "coverage"))
        frozen = s.freeze(tmp_path, identity, refs, barrier_ms=(hour+1)*s.HOUR_MS, counts=counts,
                          coverage_start_ms=hour*s.HOUR_MS, coverage_end_ms=(hour+1)*s.HOUR_MS)
        if hour == 0:
            with pytest.raises(ValueError, match="canonical MBO seed"):
                validate(tmp_path, {**frozen, "artifacts": [a for a in refs if a["role"] != "checkpoint"]}, None)
        previous = s.certify(tmp_path, identity, lambda frozen, prior: validate(tmp_path, frozen, prior), previous=previous)
        assert previous["verdict"] == "PASS"
    assert previous["evidence"]["synthetic_l2"]["bids"] == [["100", "4"]]

@pytest.mark.parametrize("gap", [False, True])
@pytest.mark.parametrize("predecessor", ["missing", "failed"])
def test_v2_recovered_hour_uses_canonical_resync_epoch_without_hiding_gap(tmp_path, gap, predecessor):
    from backtest.discovery.data.v2_pipeline import publish, prepare_hour
    from backtest.discovery.data.v2_run import create_contract
    from backtest.discovery.data.v2_worker import eligibility
    from backtest.tests.test_l2_persistence import _control
    hour = s.HOUR_MS
    contract = create_contract("epoch", "1"*40, 0, 2*hour, "v2-producer-barrier-v2")
    publish(tmp_path, "v2-run-contract.json", contract)
    dataset = "l2-data/epoch/parquet"
    records = [_control("40", "CONNECT", hour-3),
               _frame("41", event="snapshot", available_time=hour-2),
               _frame("43" if gap else "42", available_time=hour+1, prev_seq_id="10", seq_id="11")]
    p.write_spool(_spool(tmp_path/"input.json", records), tmp_path/dataset)
    receipt = dict(schema_version="v2-producer-barrier-v2", producer="okx:MBP_L2", run_id="epoch",
                   hour_start_ms=hour, through_ms=2*hour, published_ms=2*hour,
                   result="PASS", durable_barrier="PASS", continuous_live=True, live_since_ms=hour-2,
                   recovery=dict(lanes={instrument: dict(cycle_id="c1", connected_ms=hour-3, ready_ms=hour-2, snapshot_ms=hour-2)
                                        for instrument in ("BTC-USDT-SWAP", "ETH-USDT-SWAP")}))
    publish(tmp_path, "producer.json", receipt)
    plans = []
    for h in (0, hour):
        products = []
        for identity in contract["expected_segments"]:
            if identity["start_ms"] != h:
                continue
            good = h == hour and identity["venue"] == "okx" and identity["instrument"] == "BTC-USDT-SWAP" and identity["capability"] == "MBP_L2"
            products.append(dict(identity=identity, result="PASS" if good else "FAIL", reason="DISCONNECT",
                                 counts=dict.fromkeys(("raw", "normalized", "persisted"), 1 if good else 0),
                                 producer_receipt="producer.json", artifacts=[]))
        plans.append(dict(contract_hash=contract["contract_hash"], hour_start=h, products=products, l2_dataset=dataset))
    assert not prepare_hour(tmp_path, plans[0])["jobs"]
    failures = {str(file): file.read_bytes() for file in (tmp_path/"hours"/"0").rglob("failure.json")}
    if predecessor == "failed":
        from backtest.tests.test_segment_certification import valid
        prior = next(i for i in contract["expected_segments"] if i["start_ms"] == 0 and i["venue"] == "okx"
                     and i["instrument"] == "BTC-USDT-SWAP" and i["capability"] == "MBP_L2")
        publish(tmp_path, "failed-coverage.json", {"result": "FAIL"})
        s.freeze(tmp_path, prior, [s.artifact(tmp_path, "producer.json", "marker"), s.artifact(tmp_path, "failed-coverage.json", "coverage")],
                 barrier_ms=hour, counts=dict(raw=0, normalized=0, persisted=0), coverage_start_ms=0, coverage_end_ms=hour)
        failed = s.certify(tmp_path, prior, lambda frozen, old: {**valid(frozen, old), "gaps": 1})
        assert failed["verdict"] == "FAIL"
        file = tmp_path/"certification"/s.digest(prior)/"certificate.json"
        failures[str(file)] = file.read_bytes()
    result = prepare_hour(tmp_path, plans[1])
    assert len(result["jobs"]) == 1
    job = result["jobs"][0]
    status, previous = eligibility(tmp_path, job)
    assert status["state"] == "READY" and previous is None
    if gap:
        with pytest.raises(ValueError, match="frontier gap"):
            s.certify(tmp_path, job["identity"], lambda frozen, prior: validate(tmp_path, frozen, prior))
        assert not list((tmp_path/"certification").glob("*/seal.json"))
    else:
        cert = s.certify(tmp_path, job["identity"], lambda frozen, prior: validate(tmp_path, frozen, prior))
        assert cert["verdict"] == "PASS"
        epoch = cert["evidence"]["predecessor_epoch"]
        assert epoch["start_ms"] == hour and epoch["previous_identity"] == job["previous_identity"]
        assert epoch["l2_seed"]["snapshot_id"] == records[1]["source_frame_id"]
        s.verify_certificate(tmp_path, cert)
        if predecessor == "missing":
            old = tmp_path/"certification"/s.digest(job["previous_identity"])
            old.mkdir(exist_ok=True)
            (old/"seal.json").write_text("{}")
            assert eligibility(tmp_path, job)[0]["state"] == "BLOCKED_PREDECESSOR"
    assert all(__import__('pathlib').Path(file).read_bytes() == data for file, data in failures.items())


def test_v2_epoch_requires_fresh_canonical_snapshot_and_explicit_contract():
    from backtest.discovery.data.v2_hourly import l2_epoch_seed, verify_barrier
    from backtest.discovery.data.v2_run import create_contract, validate_contract
    from backtest.tests.test_l2_persistence import _control
    old = create_contract("legacy", "1"*40, 0, 2*s.HOUR_MS)
    assert "producer_barrier_schema" not in old
    validate_contract(old)
    new = create_contract("legacy", "1"*40, 0, 2*s.HOUR_MS, "v2-producer-barrier-v2")
    validate_contract(new)
    assert old["contract_hash"] != new["contract_hash"]
    product = product_for(load_manifest(), venue="okx", product="perpetual_l2", instrument="BTC-USDT-SWAP")
    lane = dict(cycle_id="c1", connected_ms=10, ready_ms=20, snapshot_ms=20)
    with pytest.raises(ValueError, match="fresh snapshot"):
        l2_epoch_seed(product, lambda: iter([_control("1", "CONNECT", 10), _frame("2", available_time=20)]), lane, s.HOUR_MS)
    identity = next(i for i in new["expected_segments"] if i["venue"] == "okx" and i["capability"] == "MBP_L2" and i["start_ms"] == s.HOUR_MS)
    receipt = dict(schema_version="v2-producer-barrier-v1", producer="okx:MBP_L2", run_id="legacy", result="PASS",
                   durable_barrier="PASS", through_ms=2*s.HOUR_MS, published_ms=2*s.HOUR_MS)
    with pytest.raises(ValueError, match="barrier"):
        verify_barrier(new, identity, receipt, s.HOUR_MS, 2*s.HOUR_MS)
    verify_barrier(old, identity, receipt, s.HOUR_MS, 2*s.HOUR_MS)


def test_binance_epoch_replays_buffered_bootstrap_and_refuses_missing_delta(cases):
    from backtest.discovery.data.v2_hourly import l2_epoch_seed
    from backtest.tests.test_l2_persistence import _control
    product = product_for(load_manifest(), venue="binance", product="perpetual_l2", instrument="BTCUSDT")
    case = next(c for c in cases if c["name"] == "D1")
    connection = {**_control("0", "CONNECT", 1000), "venue": "binance", "venue_symbol": "BTCUSDT"}
    records = [connection, *case["records"]]
    lane = dict(cycle_id="c1", connected_ms=1000, snapshot_ms=1003, ready_ms=1253)
    checkpoint, proof = l2_epoch_seed(product, lambda: iter(records), lane, s.HOUR_MS)
    assert checkpoint["trust"] == "LIVE" and checkpoint["frontier"] == "4"
    assert proof["seed_start_ordinal"] == "1"
    with pytest.raises(ValueError, match="frontier gap"):
        l2_epoch_seed(product, lambda: iter(r for r in records if r["stream_ordinal"] != "2"), lane, s.HOUR_MS)


from backtest.tests.test_wave_a_replay import cases
