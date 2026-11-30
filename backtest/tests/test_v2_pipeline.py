import json

import pytest

from backtest.discovery.data import segment_certification as s, l2_persistence as storage
from backtest.discovery.data.v2_pipeline import publish, prepare_hour, terminal
from backtest.discovery.data.v2_run import create_contract
from backtest.discovery.data.v2_worker import validate
from backtest.tests.test_l2_persistence import _frame, _spool, _checkpoint


def test_product_epoch_records_its_verified_transport_recovery_and_rejects_other_product_evidence(tmp_path):
    hour = s.HOUR_MS
    contract = create_contract("product-epoch", "a"*40, 0, 2*hour, "v2-producer-barrier-v2")
    publish(tmp_path, "v2-run-contract.json", contract)
    identity = next(i for i in contract["expected_segments"] if i["start_ms"] == hour and i["venue"] == "deribit"
                    and i["product"] == "option_trade" and i["instrument"] == "BTC")
    child = dict(schema_version="v2-producer-barrier-v2", producer="deribit", hour_start_ms=hour, through_ms=2*hour,
                 published_ms=2*hour, result="PASS", continuous_live=True, live_since_ms=10,
                 recovery=dict(lanes={"source": dict(cycle_id="socket", connected_ms=0, ready_ms=10)}))
    poll = {**child, "live_since_ms": 20, "result": "FAIL",
            "recovery": dict(lanes={"source": dict(cycle_id="poll", connected_ms=0, ready_ms=20)})}
    receipt = {**poll, "run_id": "product-epoch", "durable_barrier": "PASS",
               "product_barriers": {"option_trade": child, "option_instrument": poll, "option_state": poll}}
    publish(tmp_path, "producer.json", receipt)
    products = [dict(identity=i, result="PASS" if i == identity else "FAIL", reason="fixture missing product",
                     counts=dict(raw=0, normalized=0, persisted=0), artifacts=[], producer_receipt="producer.json")
                for i in contract["expected_segments"] if i["start_ms"] == hour]
    result = prepare_hour(tmp_path, dict(contract_hash=contract["contract_hash"], hour_start=hour, products=products,
                                        l2_dataset="l2-data/product-epoch/parquet"))
    assert len(result["jobs"]) == 1
    cert = s.certify(tmp_path, identity, lambda frozen, prior: validate(tmp_path, frozen, prior))
    assert cert["verdict"] == "PASS"
    assert cert["evidence"]["predecessor_epoch"]["recovery"] == child["recovery"]
    s.verify_certificate(tmp_path, cert)
    from backtest.discovery.data.v2_hourly import verify_epoch
    frozen = json.loads((tmp_path / f"certification/{s.digest(identity)}/freeze.json").read_text())
    cert["evidence"]["predecessor_epoch"]["recovery"] = poll["recovery"]
    with pytest.raises(ValueError, match="epoch recovery"):
        verify_epoch(tmp_path, cert, frozen)


@pytest.mark.parametrize("fault", [None, "missing", "stale", "wrong-hour", "failed"])
def test_deribit_product_barrier_preserves_independent_proof_and_rejects_stale_recovery(fault):
    from backtest.discovery.data.v2_hourly import verify_barrier
    hour = s.HOUR_MS
    contract = create_contract("isolated", "a"*40, 0, 3*hour, "v2-producer-barrier-v2")
    identity = next(i for i in contract["expected_segments"] if i["start_ms"] == hour and i["venue"] == "deribit" and i["product"] == "option_state")
    child = dict(schema_version="v2-producer-barrier-v2", producer="deribit", hour_start_ms=hour,
                 through_ms=2*hour, published_ms=2*hour, result="PASS", continuous_live=True, live_since_ms=10,
                 recovery=dict(lanes={"source": dict(cycle_id="poll", connected_ms=0, ready_ms=10)}))
    receipt = {**child, "run_id": "isolated", "durable_barrier": "PASS", "result": "FAIL", "product_barriers": {
        "option_state": child, "option_trade": {**child, "result": "FAIL"}, "option_instrument": {**child, "result": "FAIL"}}}
    if fault == "missing": del receipt["product_barriers"]["option_state"]
    if fault == "stale": child["recovery"]["lanes"]["source"]["ready_ms"] = hour
    if fault == "wrong-hour": child["hour_start_ms"] = 0
    if fault == "failed": child["result"] = "FAIL"
    if fault:
        with pytest.raises(ValueError): verify_barrier(contract, identity, receipt, hour, 2*hour)
    else:
        assert verify_barrier(contract, identity, receipt, hour, 2*hour)["cycle_id"] == "poll"
        trade = next(i for i in contract["expected_segments"] if i["start_ms"] == hour and i["venue"] == "deribit" and i["product"] == "option_trade")
        with pytest.raises(ValueError): verify_barrier(contract, trade, receipt, hour, 2*hour)


def test_production_convergence_compaction_freeze_and_native_failure(tmp_path):
    contract = create_contract("production", "1"*40, 0, s.HOUR_MS)
    publish(tmp_path, "v2-run-contract.json", contract)
    dataset = "l2-data/production/parquet"
    for ordinal in (1, 2):
        records = [_frame(str(ordinal), event="snapshot" if ordinal == 1 else "delta", available_time=ordinal,
                          prev_seq_id="10", seq_id="10" if ordinal == 1 else "11")]
        storage.write_spool(_spool(tmp_path/f"input-{ordinal}.json", records, [_checkpoint()]), tmp_path/dataset)
    receipt = dict(schema_version="v2-producer-barrier-v1", producer="okx:MBP_L2", run_id="production",
                   through_ms=s.HOUR_MS, published_ms=s.HOUR_MS, result="PASS", durable_barrier="PASS")
    publish(tmp_path, "producer.json", receipt)
    products = []
    for identity in contract["expected_segments"]:
        good = identity["venue"] == "okx" and identity["instrument"] == "BTC-USDT-SWAP" and identity["capability"] == "MBP_L2"
        products.append(dict(identity=identity, result="PASS" if good else "FAIL", reason="missing fixture product",
                             counts=dict.fromkeys(("raw", "normalized", "persisted"), 2 if good else 0),
                             producer_receipt="producer.json", artifacts=[]))
    plan = dict(contract_hash=contract["contract_hash"], hour_start=0, products=products, l2_dataset=dataset)
    with pytest.raises(ValueError, match="not converged"):
        prepare_hour(tmp_path, {**plan, "products": products[:-1]})
    assert not list(tmp_path.glob("certification/*/seal.json"))
    first_turn = prepare_hour(tmp_path, plan, incremental=True)
    assert not first_turn["maintenance"]["maintenance_quiescent"]
    assert first_turn["maintenance"]["compactions"] == 1
    assert first_turn["jobs"] == [] and not list(tmp_path.glob("hours/*/*/coverage.json"))
    # Acquisition can publish the next hour before preparation takes its next turn.
    future = storage.write_spool(_spool(tmp_path/"future.json", [_frame("3", available_time=s.HOUR_MS+1,
        prev_seq_id="11", seq_id="12")]), tmp_path/dataset)
    hashes = {f["relative_path"]: storage._sha256_file(tmp_path/dataset/f["relative_path"]) for f in future["files"]}
    result = prepare_hour(tmp_path, plan)
    assert all(storage._sha256_file(tmp_path/dataset/name) == value for name, value in hashes.items())
    assert len(result["jobs"]) == 1 and len(result["failures"]) == 15
    assert result["maintenance"]["compactions"] >= 1
    identity = result["jobs"][0]["identity"]
    cert = s.certify(tmp_path, identity, lambda frozen, prior: validate(tmp_path, frozen, prior))
    assert cert["verdict"] == "PASS"
    # Missing required sources remain explicit; an individual PASS is never run PASS.
    failed = terminal(tmp_path)
    assert failed["result"] == "FAIL"
    assert len(failed["deferred_products"]) == 2
    assert json.loads((tmp_path/"v2-run-certificate.json").read_text())["run_id"] == "production"


def test_wall_clock_cannot_substitute_for_producer_receipt(tmp_path):
    contract = create_contract("blocked", "2"*40, 0, s.HOUR_MS)
    publish(tmp_path, "v2-run-contract.json", contract)
    products = [dict(identity=i, result="PASS", producer_receipt="missing.json") for i in contract["expected_segments"]]
    with pytest.raises(FileNotFoundError):
        prepare_hour(tmp_path, dict(contract_hash=contract["contract_hash"], hour_start=0, products=products))
    assert not list(tmp_path.glob("certification/*/seal.json"))
