import json

import pytest

from backtest.discovery.data.coinbase_mbo import OrderBook, publish_batch, raw_event, land


def event(seq, kind, **fields):
    return raw_event(json.dumps(dict(type=kind, product_id="BTC-USD", sequence=seq,
                                    time="2026-10-01T00:00:00.123456Z", side="buy", **fields)), seq, occurrence=seq)


def book():
    return OrderBook("BTC-USD", dict(sequence=10, bids=[["100", "2", "seed"]], asks=[["102", "1", "ask"]]))


def test_lifecycle_restart_projection_and_exact_ids(tmp_path):
    state = book()
    events = [event(11, "received", order_id="new", order_type="limit", size="3", price="100"),
              event(12, "open", order_id="new", remaining_size="3", price="100"),
              event(13, "match", maker_order_id="new", taker_order_id="taker", trade_id=900719925474099312345,
                    price="100", size="1.000000000000000000000000000001"),
              event(14, "change", order_id="seed", reason="modify_order", old_size="2", new_size="4", old_price="100", new_price="99"),
              event(15, "done", order_id="seed", reason="canceled", price="99", remaining_size="4")]
    for ev in events[:3]:
        state.step(ev)
    assert state.orders["new"]["remaining"] == "1.999999999999999999999999999999"
    checkpoint = state.checkpoint()
    assert checkpoint == json.loads(json.dumps(checkpoint))
    restored = OrderBook.restore(checkpoint)
    for ev in events[3:]:
        assert state.step(ev) == restored.step(ev)
    assert state.synthetic_l2() == restored.synthetic_l2()
    assert state.synthetic_l2()["bids"] == [["100", "1.999999999999999999999999999999"]]
    assert publish_batch(tmp_path, events) == publish_batch(tmp_path, events)
    assert state.step(events[-1])["status"] == "DUPLICATE"
    assert state.label_state()["queue_priority"] == "UNPROVEN"
    checkpoint["frontier"] = "999"
    with pytest.raises(ValueError, match="checkpoint"):
        OrderBook.restore(checkpoint)


def test_non_resting_transitions_do_not_invent_orders():
    state = book()
    state.step(event(11, "done", order_id="pre_snapshot_received", reason="filled"))
    state.step(event(12, "change", order_id="not_resting", old_funds="2", new_funds="1"))
    assert set(state.orders) == {"seed", "ask"}
    with pytest.raises(ValueError, match="unknown maker"):
        state.step(event(13, "match", maker_order_id="unknown", taker_order_id="t", trade_id=1, price="100", size="1"))
    state.step(event(13, "change", order_id="seed", reason="STP", price="100", old_size="2", new_size="0"))
    assert state.orders["seed"]["status"] == "ZERO_PENDING_DONE"
    assert OrderBook.restore(state.checkpoint()).checkpoint() == state.checkpoint()


@pytest.mark.parametrize("bad", [event(12, "open", order_id="new", price="100", remaining_size="1"),
                                  event(11, "match", maker_order_id="seed", taker_order_id="t", trade_id=1, price="100", size="3"),
                                  event(11, "done", order_id="seed", price="100", remaining_size="2", reason="filled")])
def test_invalid_mutation_fails(bad):
    state = book()
    before = state.checkpoint()
    with pytest.raises(ValueError):
        state.step(bad)
    assert state.checkpoint() == before


def test_large_sequence_and_private_rejection():
    seq = 900719925474099312345
    ev = event(seq, "open", order_id="not-a-number", price="1", remaining_size="1")
    assert ev["sequence"] == str(seq)
    with pytest.raises(ValueError, match="private telemetry"):
        event(1, "open", order_id="a", price="1", remaining_size="1", user_id="private")


def test_labels_lifetime_censoring_membership_turnover_and_restart():
    state = book()
    def timed(seq, kind, second, **fields):
        value = json.loads(event(seq, kind, **fields)["raw"])
        value["time"] = f"2026-10-01T00:00:{second:02d}.123456789Z"
        return raw_event(json.dumps(value), second*1000, occurrence=seq)
    state.step(timed(11, "received", 1, order_id="new", order_type="limit", price="100", size="3"))
    opened = state.step(timed(12, "open", 2, order_id="new", price="100", remaining_size="3"))["labels"]
    assert {v["kind"] for v in opened} == {"new_order_volume", "queue_turnover", "replenishment"}
    fill = state.step(timed(13, "match", 3, maker_order_id="new", taker_order_id="taker", trade_id=1, price="100", size="1"))["labels"]
    assert next(v for v in fill if v["kind"] == "fill_event")["partial"] is True
    labels = state.label_state()
    assert labels["queues"]["buy:100"] == ["new", "seed"]
    assert labels["orders"]["new"]["age"]["age_ns"] == "2000000000"
    assert labels["orders"]["seed"]["age"]["age_ns"] is None
    assert labels["orders"]["seed"]["age"]["observation"] == "LEFT_CENSORED"
    assert labels["orders"]["new"]["liquidity_persistence"]["observed_resting_ns"] == "1000000000"
    restored = OrderBook.restore(state.checkpoint())
    assert restored.label_state() == labels
    closing = timed(14, "done", 4, order_id="new", price="100", reason="canceled", remaining_size="2")
    result = state.step(closing)
    assert restored.step(closing) == result
    lifetime = next(v for v in result["labels"] if v["kind"] == "order_lifetime")
    assert lifetime["age_ns"] == "3000000000" and lifetime["reason"] == "canceled"
    assert next(v for v in result["labels"] if v["kind"] == "queue_turnover")["removed"] == "2"


@pytest.mark.parametrize("instrument", ["BTC-USD", "ETH-USD"])
def test_production_spool_publisher_hourly_certification(instrument, tmp_path):
    from backtest.discovery.data import segment_certification as s
    from backtest.discovery.data.v2_worker import validate
    from backtest.discovery.data.v2_manifest import load_manifest, product_for
    seed = land(tmp_path, dict(kind="snapshot", instrument=instrument, received_ms=1,
                             raw=json.dumps(dict(sequence=10, bids=[], asks=[]))))
    previous = None
    for hour, kind in [(0, "open"), (1, "done")]:
        msg = dict(type=kind, product_id=instrument, sequence=11+hour, time=f"2026-10-01T0{hour}:00:01Z",
                   side="buy", order_id="new", price="100", remaining_size="2")
        if hour:
            msg["reason"] = "canceled"
        document = dict(kind="events", events=[dict(raw=json.dumps(msg), received_ms=hour*s.HOUR_MS+2, occurrence=hour+1)])
        landed = land(tmp_path, document)
        assert landed == land(tmp_path, document)
        product = product_for(load_manifest(), venue="coinbase", product="full", instrument=instrument)
        identity = s.segment_identity({**product, "run_id": "production-mbo"}, hour*s.HOUR_MS)
        refs = [s.artifact(tmp_path, r["path"], r["role"]) for r in landed["artifacts"] + (seed["artifacts"] if not hour else [])]
        counts = dict(raw=1, normalized=1, persisted=1)
        coverage = dict(schema_version="v2-segment-coverage-v1", identity=identity, counts=counts,
                        start_ms=hour*s.HOUR_MS, end_ms=(hour+1)*s.HOUR_MS,
                        data_hashes=sorted(r["sha256"] for r in refs if r["role"] == "data"),
                        transport="PASS", normalization="PASS", durable_barrier="PASS", maintenance="PASS")
        name = f"coverage-{hour}.json"
        (tmp_path/name).write_text(json.dumps(coverage))
        refs.append(s.artifact(tmp_path, name, "coverage"))
        s.freeze(tmp_path, identity, refs, barrier_ms=(hour+1)*s.HOUR_MS, counts=counts,
                 coverage_start_ms=hour*s.HOUR_MS, coverage_end_ms=(hour+1)*s.HOUR_MS)
        previous = s.certify(tmp_path, identity, lambda frozen, prior: validate(tmp_path, frozen, prior), previous=previous)
        assert previous["verdict"] == "PASS"
        assert previous["evidence"]["sequence_end"] == str(11+hour)
    assert previous["evidence"]["synthetic_l2"]["bids"] == []
