import json
import pytest
from backtest.discovery.data import continuous_contract as c, segment_certification as s
from backtest.discovery.data.v2_run import validate_contract
from backtest.discovery.data.v2_hourly import verify_barrier

def fixture(root):
    session=dict(schema_version='v2-continuous-session-v1',run_id='session',commit='a'*40,start_ms=1,
                 owner_dispatch='/isolated/owner',campaign_sha256='b'*64,controller_invocation='c'*32)
    (root/'continuous-session.json').write_text(json.dumps(session))
    first=c.create_daily(root,0);second=c.create_daily(root,c.DAY)
    return first,second

def test_daily_contracts_are_immutable_bounded_and_link_exact_predecessors(tmp_path):
    first,second=fixture(tmp_path)
    for value in (first,second):
        validate_contract(value)
        assert 0 < value['end_ms']-value['start_ms']<=c.DAY
    assert c.read_contract(tmp_path,c.DAY)['contract_hash']==second['contract_hash']
    for identity in [i for i in second['expected_segments'] if i['start_ms']==c.DAY]:
        previous=c.previous_identity(tmp_path,second,identity)
        assert previous in first['expected_segments'] and previous['end_ms']==identity['start_ms']
        assert previous['run_id']==identity['run_id'] # source stream stays stable across logical runs
    reservation=tmp_path/'l2-data/session/parquet/compaction/closed-preparation.json'
    before=reservation.read_bytes()
    assert c.create_daily(tmp_path,0)==first
    assert reservation.read_bytes()==before
    assert c.read_contract(tmp_path,0)==first

def test_mutated_previous_contract_and_changed_session_fail_closed(tmp_path):
    first,second=fixture(tmp_path)
    name=tmp_path/c.contract_path(0)
    prior=name.read_bytes();value=json.loads(prior);value['end_ms']-=1;name.write_text(json.dumps(value))
    with pytest.raises(ValueError): c.read_contract(tmp_path,c.DAY)
    name.write_bytes(prior)
    name=tmp_path/'continuous-session.json';value=json.loads(name.read_text());value['start_ms']=2;name.write_text(json.dumps(value))
    with pytest.raises(ValueError,match='binding'): c.read_contract(tmp_path,c.DAY)

def test_same_live_connection_can_cross_midnight_without_forging_reconnect(tmp_path):
    first,second=fixture(tmp_path)
    identity=next(i for i in second['expected_segments'] if i['start_ms']==c.DAY and i['capability']=='TRADE_TAPE')
    instruments={i['instrument'] for i in second['expected_segments'] if i['venue']==identity['venue'] and i['capability']==identity['capability']}
    receipt=dict(schema_version='v2-producer-barrier-v2',run_id='session',producer=f"{identity['venue']}:TRADE_TAPE",
                 result='PASS',durable_barrier='PASS',hour_start_ms=c.DAY,through_ms=c.DAY+s.HOUR_MS,published_ms=c.DAY+s.HOUR_MS,
                 continuous_live=True,live_since_ms=10,recovery=dict(lanes={name:dict(cycle_id='same-connection',connected_ms=2,ready_ms=10) for name in instruments}))
    verify_barrier(second,identity,receipt,c.DAY,c.DAY+s.HOUR_MS)
    receipt['continuous_live']=False
    with pytest.raises(ValueError):verify_barrier(second,identity,receipt,c.DAY,c.DAY+s.HOUR_MS)

def test_native_l2_frontier_across_daily_contract_matches_monolithic(tmp_path):
    from backtest.tests.test_l2_persistence import _frame
    from backtest.discovery.data.v2_manifest import product_for,load_manifest
    from backtest.discovery.data.v2_validation import validate_l2_rows
    product=product_for(load_manifest(),venue='okx',product='perpetual_l2',instrument='BTC-USDT-SWAP')
    before=_frame('1',event='snapshot',available_time=c.DAY-1)
    after=_frame('2',available_time=c.DAY,prev_seq_id='10',seq_id='11',bid_sizes=['3'])
    one=validate_l2_rows(product,[before],start_ms=c.DAY-s.HOUR_MS,end_ms=c.DAY)
    two=validate_l2_rows(product,[after],start_ms=c.DAY,end_ms=c.DAY+s.HOUR_MS,previous=one['checkpoint'])
    whole=validate_l2_rows(product,[before,after],start_ms=c.DAY-s.HOUR_MS,end_ms=c.DAY+s.HOUR_MS)
    assert two['checkpoint']==whole['checkpoint']
    with pytest.raises(ValueError):validate_l2_rows(product,[{**after,'stream_ordinal':'3'}],start_ms=c.DAY,end_ms=c.DAY+s.HOUR_MS,previous=one['checkpoint'])

def test_boundary_proof_requires_every_product_and_reverifies_native_certificates(tmp_path):
    from backtest.tests.test_l2_persistence import _frame,_spool
    from backtest.discovery.data import l2_persistence as p
    from backtest.discovery.data.v2_worker import validate
    from backtest.discovery.data.v2_manifest import product_for,load_manifest
    first,second=fixture(tmp_path)
    product=product_for(load_manifest(),venue='okx',product='perpetual_l2',instrument='BTC-USDT-SWAP')
    records=[_frame('1',event='snapshot',available_time=c.DAY-1),_frame('2',available_time=c.DAY,prev_seq_id='10',seq_id='11',bid_sizes=['3'])]
    output=p.write_spool(_spool(tmp_path/'input.json',records),tmp_path)
    refs=[s.artifact(tmp_path,f['relative_path'],'data') for f in output['files']]
    refs.append(s.artifact(tmp_path,__import__('pathlib').Path(output['commit_marker']).relative_to(tmp_path).as_posix(),'marker'))
    previous=None
    for hour in (c.DAY-s.HOUR_MS,c.DAY):
        identity=s.segment_identity({**product,'run_id':'session'},hour)
        counts=dict(raw=1,normalized=1,persisted=1)
        coverage=dict(schema_version='v2-segment-coverage-v1',identity=identity,transport='PASS',normalization='PASS',durable_barrier='PASS',maintenance='PASS',counts=counts,start_ms=hour,end_ms=hour+s.HOUR_MS,data_hashes=sorted(a['sha256'] for a in refs if a['role']=='data'))
        file=f'coverage-{hour}.json';(tmp_path/file).write_text(json.dumps(coverage))
        s.freeze(tmp_path,identity,refs+[s.artifact(tmp_path,file,'coverage')],barrier_ms=hour+s.HOUR_MS,counts=counts,coverage_start_ms=hour,coverage_end_ms=hour+s.HOUR_MS)
        previous=s.certify(tmp_path,identity,lambda frozen,prev:validate(tmp_path,frozen,prev),previous=previous)
        assert previous['verdict']=='PASS'
    proof=c.boundary_proof(tmp_path,c.DAY)
    assert proof['result']=='PENDING' # Other required products are deliberately absent.
    selected=next(i for i in proof['products'] if i['identity']==identity)
    assert selected['result']=='PROVEN'
    file=tmp_path/f'certification/{s.digest(identity)}/certificate.json'
    original=file.read_bytes();changed=json.loads(original);changed['previous']=None;file.write_text(json.dumps(changed))
    assert c.boundary_proof(tmp_path,c.DAY)['result']=='GAP_OR_INVALID'
    file.write_bytes(original)

def test_trade_and_deribit_state_frontiers_cross_a_daily_boundary_without_duplicates():
    from backtest.tests.test_trade_audit_closure import valid_row
    from backtest.discovery.data.v2_worker import validate_trades
    from backtest.discovery.data.v2_manifest import product_for,load_manifest
    from backtest.discovery.data.v2_state import validate_state,millis
    from backtest.tests.test_v2_state import option
    product=product_for(load_manifest(),venue='binance',product='perpetual_trades',instrument='BTCUSDT')
    before={**valid_row(),'instrument_id':'BTCUSDT','observation_id':'','source_event_key':'900719925474099312345','source_sequence':None}
    after={**before,'source_event_key':'900719925474099312346'}
    checkpoint=validate_trades(product,[before],None)['checkpoint']
    assert validate_trades(product,[after],checkpoint)['checkpoint']==validate_trades(product,[before,after],None)['checkpoint']
    with pytest.raises(ValueError):validate_trades(product,[before],checkpoint)
    product=product_for(load_manifest(),venue='deribit',product='option_state',instrument='BTC')
    before={**option(),'received_time':'2026-10-01T23:55:00Z','available_time':'2026-10-01T23:55:00Z'}
    after={**before,'snapshot_id':'s2','source_event_key':'s2:BTC-30OCT26-60000-C','received_time':'2026-10-02T00:00:00Z','available_time':'2026-10-02T00:00:00Z'}
    start=millis(before['available_time'])
    checkpoint=validate_state(product,[before],start_ms=start,end_ms=start+300000,completed_snapshots={'s'},universes={'s':{before['instrument_id']}})
    after_checkpoint=validate_state(product,[after],start_ms=start+300000,end_ms=start+600000,previous=checkpoint,completed_snapshots={'s2'},universes={'s2':{after['instrument_id']}})
    assert after_checkpoint['latest_snapshot']=='s2'
    with pytest.raises(ValueError):validate_state(product,[after],start_ms=start+300000,end_ms=start+600000,previous=checkpoint,completed_snapshots=set(),universes={'s2':{after['instrument_id']}})


def test_reservation_failure_cannot_publish_an_unprotected_future_run(tmp_path,monkeypatch):
    from backtest.discovery.data import v2_preparation
    fixture(tmp_path)
    def failed(*_):raise OSError('simulated reservation persistence failure')
    monkeypatch.setattr(v2_preparation,'reserve_run',failed)
    with pytest.raises(OSError):c.create_daily(tmp_path,2*c.DAY)
    assert not (tmp_path/c.contract_path(2*c.DAY)).exists()
