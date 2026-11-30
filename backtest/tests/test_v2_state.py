import pytest

from backtest.discovery.data.v2_manifest import load_manifest, product_for
from backtest.discovery.data.v2_state import validate_state


def option(family="option_state"):
    return dict(schema_version="workstation-source-fact-v2", venue="deribit", source_family=family, symbol="BTC",
                source="rest", source_channel="public/get_book_summary_by_currency", source_event_key="s:BTC-30OCT26-60000-C",
                instrument_id="BTC-30OCT26-60000-C", received_time="2026-10-01T00:00:00Z", available_time="2026-10-01T00:00:00Z",
                snapshot_id="s", underlying="BTC", expiry_time="2026-10-30T08:00:00Z", strike=60000, option_type="call",
                open_interest=3, mark_iv=40, instrument_state="open", mark_price=0.1, underlying_price=65000, underlying_index="btc_usd")


def test_deribit_universe_state_and_partial_poll():
    p = product_for(load_manifest(), venue="deribit", product="option_state", instrument="BTC")
    row = option()
    from backtest.discovery.data.v2_state import millis
    start = millis(row["available_time"])
    args = dict(start_ms=start, end_ms=start+300000, completed_snapshots={"s"}, universes={"s": {row["instrument_id"]}})
    checkpoint = validate_state(p, [row], **args)
    assert checkpoint["latest_snapshot"] == "s"
    assert validate_state(p, [{**row, "mark_price": 0}], **args)["latest_snapshot"] == "s"
    for field in ("mark_iv", "open_interest", "mark_price"):
        bad = {**row, field: -1}
        with pytest.raises(ValueError, match="negative"):
            validate_state(p, [bad], **args)
    with pytest.raises(ValueError, match="unacknowledged"):
        validate_state(p, [row], **{**args, "completed_snapshots": set()})
    with pytest.raises(ValueError, match="universe mismatch"):
        validate_state(p, [row], **{**args, "universes": {"s": set()}})
    with pytest.raises(ValueError, match="duplicate"):
        validate_state(p, [row, row], **args)
    with pytest.raises(ValueError, match="source/channel"):
        validate_state(p, [{**row, "source": "websocket"}], **args)


def test_hyperliquid_cadence_identity_nullable_premium_and_restart():
    p = product_for(load_manifest(), venue="hyperliquid", product="market_state", instrument="BTC")
    from backtest.discovery.data.v2_state import millis
    row = dict(schema_version="workstation-source-fact-v2", source_family="market_state", venue="hyperliquid", symbol="BTC",
               instrument_id="BTC", source="rest", source_channel="info/metaAndAssetCtxs", source_event_key="s:BTC",
               received_time="2026-10-01T00:00:00Z", available_time="2026-10-01T00:00:00Z", snapshot_id="s",
               funding=-0.01, open_interest=20, premium=None, mark_price=101, oracle_price=100, mark_oracle_spread=1)
    start = millis(row["available_time"])
    args = dict(start_ms=start, end_ms=start+60000, completed_snapshots={"s"})
    checkpoint = validate_state(p, [row], **args)
    after = {**row, "snapshot_id": "s2", "source_event_key": "s2:BTC",
             "received_time": "2026-10-01T00:01:00Z", "available_time": "2026-10-01T00:01:00Z"}
    resumed = validate_state(p, [after], start_ms=start+60000, end_ms=start+120000, previous=checkpoint, completed_snapshots={"s2"})
    assert resumed["latest_snapshot"] == "s2"
    with pytest.raises(ValueError, match="cadence"):
        validate_state(p, [row], **{**args, "end_ms": start+180000})
    with pytest.raises(ValueError, match="identity mismatch"):
        validate_state(p, [{**row, "symbol": "ETH"}], **args)
    with pytest.raises(ValueError, match="non-finite"):
        validate_state(p, [{**row, "funding": float("inf")}], **args)
    with pytest.raises(ValueError, match="dislocation"):
        validate_state(p, [{**row, "mark_oracle_spread": 5}], **args)
    from datetime import datetime, timezone
    for instrument in ("BTC", "ETH"):
        product = product_for(load_manifest(), venue="hyperliquid", product="market_state", instrument=instrument)
        previous = None
        for hour in (0,1):
            samples = []
            for minute in range(60):
                at = start+hour*3600000+minute*60000
                stamp = datetime.fromtimestamp(at/1000,timezone.utc).isoformat()
                snapshot = f"poll-{hour}-{minute}"
                samples.append({**row,"symbol":instrument,"instrument_id":instrument,"snapshot_id":snapshot,
                                "source_event_key":f"{snapshot}:{instrument}","available_time":stamp,"received_time":stamp})
            params = dict(start_ms=start+hour*3600000,end_ms=start+(hour+1)*3600000,previous=previous,
                          completed_snapshots={r["snapshot_id"] for r in samples})
            with pytest.raises(ValueError,match="cadence"):
                validate_state(product,samples[:10]+samples[13:],**params)
            with pytest.raises(ValueError,match="missing periodic"):
                validate_state(product,[],**params)
            previous = validate_state(product,samples,**params)
        assert len(previous["observed_snapshots"]) == 120


def test_option_trade_sequence_survives_hourly_checkpoint():
    p = product_for(load_manifest(), venue="deribit", product="option_trade", instrument="BTC")
    from backtest.discovery.data.v2_state import millis
    row = option("option_trade")
    for key in ("snapshot_id", "open_interest", "mark_iv", "mark_price", "underlying_price", "underlying_index", "instrument_state"):
        row.pop(key)
    row.update(source="websocket", source_channel="trades.option.BTC.100ms", source_event_key="trade-1", trade_id="trade-1",
               trade_sequence=1, price=.1, amount=1, direction="buy", native_event_time=row["available_time"])
    start = millis(row["available_time"])
    checkpoint = validate_state(p, [row], start_ms=start, end_ms=start+1)
    later = {**row, "source_event_key": "trade-2", "trade_id": "trade-2", "trade_sequence": 2,
             "received_time": "2026-10-01T00:00:01Z", "available_time": "2026-10-01T00:00:01Z"}
    assert validate_state(p, [later], start_ms=start+1, end_ms=start+2000, previous=checkpoint)["state"][row["instrument_id"]]["trade_sequence"] == 2
    with pytest.raises(ValueError, match="sequence discontinuity"):
        validate_state(p, [{**later, "trade_sequence": 1}], start_ms=start+1, end_ms=start+2000, previous=checkpoint)


def test_continuous_snapshot_frontier_is_bounded_after_3000_polls_and_rejects_replay():
    from datetime import datetime, timezone
    from backtest.discovery.data.v2_state import millis
    p = product_for(load_manifest(), venue="hyperliquid", product="market_state", instrument="BTC")
    start = millis("2026-10-01T00:00:00Z")
    base = dict(schema_version="workstation-source-fact-v2", source_family="market_state", venue="hyperliquid", symbol="BTC",
        instrument_id="BTC", source="rest", source_channel="info/metaAndAssetCtxs", funding=-.01,
        open_interest=20, premium=None, mark_price=101, oracle_price=100, mark_oracle_spread=1)
    previous = None
    for hour in range(72):
        rows = []
        for minute in range(60):
            at = datetime.fromtimestamp((start+(hour*60+minute)*60000)/1000, timezone.utc).isoformat()
            snapshot = 'hyperliquid-state:'+at
            rows.append(dict(base, received_time=at, available_time=at, snapshot_id=snapshot, source_event_key=snapshot+':BTC'))
        previous = validate_state(p, rows, start_ms=start+hour*3600000, end_ms=start+(hour+1)*3600000,
            previous=previous, completed_snapshots={row['snapshot_id'] for row in rows}, continuous=True)
        assert previous['observed_snapshots'] == []
        assert previous['schema_version'] == 'specialized-state-checkpoint-v2'
    at = start+72*3600000
    stamp = datetime.fromtimestamp(at/1000, timezone.utc).isoformat()
    old = rows[0]['snapshot_id']
    replay = dict(rows[0], received_time=stamp, available_time=stamp)
    with pytest.raises(ValueError, match='reused/regressed'):
        validate_state(p, [replay], start_ms=at, end_ms=at+60000, previous=previous, completed_snapshots={old}, continuous=True)
    with pytest.raises(ValueError, match='checkpoint identity'):
        validate_state(p, [], start_ms=at, end_ms=at+60000, previous=previous)


def test_seven_days_keep_all_snapshot_identities_and_still_reject_replay():
    from datetime import datetime, timezone
    from backtest.discovery.data.v2_state import millis
    p = product_for(load_manifest(), venue="hyperliquid", product="market_state", instrument="BTC")
    start = millis("2026-10-01T00:00:00Z")
    previous = None
    for hour in range(168):
        rows = []
        for minute in range(60):
            at = start + hour * 3600000 + minute * 60000
            stamp = datetime.fromtimestamp(at/1000, timezone.utc).isoformat()
            snapshot = f"poll-{hour}-{minute}"
            rows.append(dict(schema_version="workstation-source-fact-v2", source_family="market_state", venue="hyperliquid",
                             symbol="BTC", instrument_id="BTC", source="rest", source_channel="info/metaAndAssetCtxs",
                             source_event_key=f"{snapshot}:BTC", received_time=stamp, available_time=stamp,
                             snapshot_id=snapshot, funding=0, open_interest=1, premium=None,
                             mark_price=101, oracle_price=100, mark_oracle_spread=1))
        previous = validate_state(p, rows, start_ms=start+hour*3600000, end_ms=start+(hour+1)*3600000,
                                  previous=previous, completed_snapshots={row["snapshot_id"] for row in rows})
    assert len(previous["observed_snapshots"]) == 10080
    assert "poll-0-0" in previous["observed_snapshots"]
    # A reappearance after seven days remains a replay, even with fresh times.
    at = datetime.fromtimestamp((start+604800000)/1000, timezone.utc).isoformat()
    replay = {**rows[-1], "snapshot_id": "poll-0-0", "source_event_key": "poll-0-0:BTC",
              "available_time": at, "received_time": at}
    with pytest.raises(ValueError, match="reused snapshot"):
        validate_state(p, [replay], start_ms=start+604800000, end_ms=start+604860000,
                       previous=previous, completed_snapshots={"poll-0-0"})
