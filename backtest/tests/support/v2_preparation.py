"""Bounded synthetic closed-hour inputs for Python and runtime tests only."""

from backtest.discovery.data import l2_persistence as p, segment_certification as s
from backtest.discovery.data.v2_pipeline import publish
from backtest.discovery.data.v2_run import create_contract
from backtest.tests.support.l2 import _frame, _spool, _checkpoint


def fixture(root, parts=2, start=0, old_checkpoint=False):
    contract = create_contract("bounded", "a"*40, start, start+s.HOUR_MS)
    publish(root, "v2-run-contract.json", contract)
    identity = next(i for i in contract["expected_segments"] if i["venue"] == "okx" and i["instrument"] == "BTC-USDT-SWAP" and i["capability"] == "MBP_L2")
    dataset = "l2-data/bounded/parquet"
    refs = []
    if old_checkpoint:
        p.write_spool(_spool(root/"prior-checkpoint.json", [_frame("1", event="snapshot", available_time=1000)], [_checkpoint()]), root/dataset)
    for n in range(parts):
        output = p.write_spool(_spool(root/f"input-{n}.json", [_frame(str(n+1), event="snapshot" if n == 0 else "delta",
            available_time=start+n+1, prev_seq_id=str(9+n), seq_id=str(10+n))], [_checkpoint()] if old_checkpoint and n == 0 else []), root/dataset)
        name = f"l2-receipts/{n}.json"
        publish(root, name, dict(schema_version="v2-l2-landing-receipt-v1", run_id="bounded", dataset=dataset,
            marker_relative="commits/"+__import__('pathlib').Path(output["commit_marker"]).name, landing=output, counts={s.digest(identity): 1}))
        refs.append(dict(path=name, role="marker"))
    publish(root, "producer.json", dict(schema_version="v2-producer-barrier-v1", producer="okx:MBP_L2", run_id="bounded",
        through_ms=start+s.HOUR_MS, published_ms=start+s.HOUR_MS, result="PASS", durable_barrier="PASS"))
    products = [dict(identity=i, result="PASS" if i == identity else "FAIL", reason="fixture source missing", producer_receipt="producer.json",
        artifacts=refs if i == identity else [], counts=dict.fromkeys(("raw", "normalized", "persisted"), parts if i == identity else 0)) for i in contract["expected_segments"]]
    plan = dict(frontier_schema="v2-closed-input-plan-v1", contract_hash=contract["contract_hash"], hour_start=start, l2_dataset=dataset, products=products)
    publish(root, f"hours/{start}/plan.json", plan)
    return plan
