import json
from pathlib import Path
import pytest

from backtest.discovery.data.supplementary_oi_v1 import normalize, land
from backtest.discovery.data.liquidation_landing_v1 import committed_rows


def envelope(venue='binance'):
    data = ({'symbol':'BTCUSDT','openInterest':'123.4500','time':1792645000000} if venue == 'binance' else
            {'arg':{'channel':'open-interest','instId':'ETH-USDT-SWAP'},'data':[
                {'instType':'SWAP','instId':'ETH-USDT-SWAP','oi':'123','oiCcy':'12.3','oiUsd':'40000','ts':'1792645000000'}]})
    return dict(venue=venue, source_channel='openInterest' if venue=='binance' else 'open-interest',
                source_method='REST_POLL' if venue=='binance' else 'WS',source_cadence_ms=10000,
                raw_payload=json.dumps(data),received_time=1792645000010,received_monotonic_ns='100',
                request_start_monotonic='90',response_received_monotonic='100',capture_session='first',message_ordinal='1')


@pytest.mark.parametrize('venue',['binance','okx'])
def test_units_timestamps_and_restart_duplicates(tmp_path, venue):
    e=envelope(venue);row=normalize(e)[0]
    assert row['received_time']==e['received_time']
    assert row['exchange_event_time']==1792645000000
    assert row['received_monotonic_ns']=='100'
    assert row['open_interest_unit']==('UNKNOWN' if venue=='binance' else 'CONTRACT')
    if venue=='okx':
        assert row['open_interest_base']=='12.3' and row['open_interest_quote_value']=='40000'
    pending=tmp_path/'spool/pending';pending.mkdir(parents=True)
    def save(name,value):
        (pending/name).write_text(json.dumps(dict(schema_version='liquidation-pressure-spool-v1',envelopes=[value])))
    save('first.json',e)
    result=land(tmp_path,pending)
    assert result['rows_written']==1 and result['landed_instruments'][row['instrument']]['rows']==1
    # New capture session and receive clock do not create another source fact.
    save('second.json',{**e,'capture_session':'restart','message_ordinal':'2','received_time':1792645000099})
    result=land(tmp_path,pending)
    assert result['rows_written']==0 and result['duplicates']==1
    rows=list(committed_rows(tmp_path));assert len(rows)==1
    assert rows[0]['received_time']==e['received_time']
    assert not list(pending.iterdir())


def test_other_sources_and_backfill_are_rejected():
    for changes in [dict(venue='bybit'),dict(source_channel='forceOrder'),dict(source_method='REST_BACKFILL')]:
        with pytest.raises(ValueError):normalize({**envelope(),**changes})


def test_restart_after_marker_before_ack_is_idempotent(tmp_path):
    pending=tmp_path/'spool/pending';pending.mkdir(parents=True)
    (pending/'input.json').write_text(json.dumps(dict(schema_version='liquidation-pressure-spool-v1',envelopes=[envelope()])))
    def fault(point):
        if point=='before_ack':raise RuntimeError('crash fixture')
    with pytest.raises(RuntimeError):land(tmp_path,pending,fault=fault)
    assert list(pending.iterdir())
    land(tmp_path,pending)
    assert len(list(committed_rows(tmp_path)))==1
    assert not list(pending.iterdir())
