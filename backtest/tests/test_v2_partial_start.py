from copy import deepcopy
import pytest
from backtest.discovery.data.v2_hourly import verify_partial_start, verify_barrier
from backtest.discovery.data import segment_certification as s


def fixture():
    identity = dict(run_id='run',venue='binance',capability='MBP_L2',instrument='BTC',start_ms=0,end_ms=s.HOUR_MS)
    contract = dict(run_id='run',producer_barrier_schema='v2-producer-barrier-v2',continuous_session=dict(start_ms=100),expected_segments=[identity])
    receipt = dict(schema_version='v2-producer-barrier-v2',run_id='run',producer='binance:MBP_L2',coverage_state='PARTIAL_START',
                   result='FAIL',continuous_live=False,durable_barrier='PASS',hour_start_ms=0,through_ms=s.HOUR_MS,published_ms=s.HOUR_MS,
                   started_ms=101,startup_live_since_ms=200,startup_recovery=dict(lanes=dict(BTC=dict(cycle_id='cycle',connected_ms=102,snapshot_ms=150,ready_ms=200))))
    return contract,identity,receipt


def test_explicit_partial_never_certifies_full_hour():
    c,i,r=fixture()
    assert verify_partial_start(c,i,r)==r
    with pytest.raises(ValueError):verify_barrier(c,i,r,0,s.HOUR_MS)


@pytest.mark.parametrize('field,value',[('coverage_state',None),('run_id','foreign'),('producer','okx:MBP_L2'),('result','PASS'),
    ('durable_barrier','FAIL'),('continuous_live',True),('hour_start_ms',1),('through_ms',s.HOUR_MS-1),('published_ms',0),('started_ms',99)])
def test_partial_requires_exact_producer_session_landing_binding(field,value):
    c,i,r=fixture();r[field]=value
    with pytest.raises(ValueError):verify_partial_start(c,i,r)


@pytest.mark.parametrize('fault',['full-hour','missing-lane','foreign-lane','snapshot','ready','frontier','no-session'])
def test_partial_rejects_invalid_recovery_or_scope(fault):
    c,i,r=fixture()
    if fault=='full-hour':c['continuous_session']['start_ms']=0
    if fault=='no-session':del c['continuous_session']
    if fault=='missing-lane':r['startup_recovery']['lanes']={}
    if fault=='foreign-lane':r['startup_recovery']['lanes']['OTHER']=deepcopy(r['startup_recovery']['lanes']['BTC'])
    if fault=='snapshot':r['startup_recovery']['lanes']['BTC']['snapshot_ms']=99
    if fault=='ready':r['startup_recovery']['lanes']['BTC']['ready_ms']=s.HOUR_MS
    if fault=='frontier':r['startup_live_since_ms']=201
    with pytest.raises(ValueError):verify_partial_start(c,i,r)


def test_native_pipeline_retains_boundary_without_failure_or_certificate(tmp_path):
    from backtest.discovery.data.continuous_contract import create_daily
    from backtest.discovery.data.v2_pipeline import publish, prepare_hour
    publish(tmp_path,'continuous-session.json',dict(schema_version='v2-continuous-session-v1',run_id='startup',commit='a'*40,start_ms=100))
    contract=create_daily(tmp_path,0)
    identities=[i for i in contract['expected_segments'] if i['start_ms']==0]
    products=[]
    for identity in identities:
        _,_,receipt=fixture()
        producer=f"{identity['venue']}:{identity['capability']}" if identity['capability'] in {'MBP_L2','TRADE_TAPE'} else identity['venue']
        names={i['instrument'] for i in identities if i['venue']==identity['venue'] and i['capability']==identity['capability']} if identity['capability'] in {'MBP_L2','TRADE_TAPE'} else {'source'}
        receipt.update(run_id='startup',producer=producer,startup_recovery=dict(lanes={n:dict(cycle_id='c',connected_ms=102,snapshot_ms=150,ready_ms=200) for n in names}))
        filename=f"receipts/{s.digest(identity)}.json";publish(tmp_path,filename,receipt)
        products.append(dict(identity=identity,result='FAIL',reason=f'{producer}:PRODUCER_FAILED',producer_receipt=filename,artifacts=[],counts=dict(raw=0,normalized=0,persisted=0)))
    plan=dict(contract_hash=contract['contract_hash'],hour_start=0,products=products,l2_dataset='l2-data/startup/parquet')
    result=prepare_hour(tmp_path,plan,maintenance_result=dict(maintenance_quiescent=True))
    assert result['jobs']==[] and len(result['failures'])==16
    assert all(outcome['result']=='PARTIAL_START' for outcome in result['failures'])
    assert len(list(tmp_path.glob('hours/0/*/boundary.json')))==16
    assert not list(tmp_path.glob('hours/0/*/failure.json')) and not list(tmp_path.glob('certification/*/certificate.json'))
    assert prepare_hour(tmp_path,plan,maintenance_result=dict(maintenance_quiescent=True))==result
