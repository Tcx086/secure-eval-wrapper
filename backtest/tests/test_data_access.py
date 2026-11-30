"""Focused workstation contracts. Synthetic inputs here are test fixtures only."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from backtest.discovery.data import segment_certification as s
from backtest.discovery.data.models import ObservationEnvelope, TradePayload
from backtest.discovery.data.schema import observations_to_table, observation_arrow_schema
from backtest.discovery.data.v2_run import create_contract
from backtest.discovery.identity import semantic_id
from backtest.discovery.research.features import evaluate_trade_feature
from backtest.discovery.research.outcomes import OutcomeSpec, evaluate_outcome
from backtest.data_access.certified import CertifiedData, load_certified, segments_for, sha256

LANE = 'binance/BTCUSDT/perpetual_trades'
OTHER = 'binance/ETHUSDT/perpetual_trades'
HOUR = 3_600_000
START = pd.Timestamp('2026-01-01T00:00:00Z')
MS = START.value//1_000_000


def gap_trade_fixture(root):
    contract = create_contract('test', 'a'*40, MS, MS+HOUR, 'v2-producer-barrier-v2')
    (root/'v2-run-contract.json').write_text(json.dumps(contract))
    values = []
    for i in range(1200):
        at = (START+pd.Timedelta(seconds=i)).to_pydatetime()
        values.append(ObservationEnvelope(schema_version=1, observation_kind='TRADE', venue='BINANCE',
            market_type='PERPETUAL', symbol='BTCUSDT', instrument_id='BTCUSDT', source_channel='aggTrade',
            source_event_key=str(i), exchange_event_time=at, received_time=at, available_time=at,
            timing_provenance='OBSERVED_LIVE', latency_sensitive_eligible=True, availability_rule='fixture',
            payload=TradePayload(100+i/100, 1, 'BUY', str(i))))
    table = observations_to_table(values)
    table = table.replace_schema_metadata({**(table.schema.metadata or {}), b'd2.source': b'websocket', b'd2.producer_release_identity': b'fixture'})
    file = root/'trade.parquet'; pq.write_table(table, file)
    (root/'raw-receipts').mkdir(); (root/'producer-receipts').mkdir()
    descriptor = dict(relative_path='trade.parquet', byte_size=file.stat().st_size, sha256=sha256(file), row_count=len(values),
                      venue='binance', symbol='BTCUSDT', observation_kind='TRADE',
                      min_available_time=START.isoformat(), max_available_time=(START+pd.Timedelta(seconds=1199)).isoformat())
    (root/'raw-receipts/one.json').write_text(json.dumps(dict(schema_version='v2-raw-landing-receipt-v1', dataset_root='.',
        landing=dict(schema_version='raw-capture-landing-output-v1', spool_sha256='a'*64, files=[descriptor]))))
    for i, (start, end) in enumerate(((0, 500), (600, 1200))):
        (root/f'producer-receipts/{i}.json').write_text(json.dumps(dict(schema_version='v2-producer-barrier-v2', run_id='test',
            producer='binance:TRADE_TAPE', durable_barrier='PASS', continuous_live=True, live_since_ms=MS+start*1000,
            through_ms=MS+end*1000, published_ms=MS+end*1000,
            recovery=dict(lanes=dict(BTCUSDT=dict(cycle_id=str(i), connected_ms=MS+start*1000, ready_ms=MS+start*1000))))))
    return contract

def test_allow_gaps_committed_trade_recovery_boundaries_diagnostics_and_read_only(tmp_path):
    gap_trade_fixture(tmp_path)
    before = {str(p): sha256(p) for p in tmp_path.rglob('*') if p.is_file()}
    strict = load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path)
    allowed = load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path, mode='ALLOW_GAPS')
    assert not strict.units and len(allowed.units) == 1
    assert allowed.units[0]['certificate_hash'] is None
    assert allowed.coverage['joint_certified_hours'] == 0
    assert len(allowed.segments) == 2
    assert allowed.coverage['usable_observations'] == 1100
    assert allowed.coverage['total_observed_duration_seconds'] == pytest.approx(1099.001)
    assert allowed.coverage['missing_data_percentage'] == pytest.approx(100*(1-1099.001/3600))
    frame = allowed.rows(allowed.units[0], joint=False).to_pandas()
    assert len(frame) == 1100
    assert not frame['available_time'].between(START+pd.Timedelta(seconds=500), START+pd.Timedelta(seconds=599)).any()
    other = dict(allowed.units[0], lane=OTHER, valid_intervals=[dict(start_ms=MS+700_000, end_ms=MS+900_000)])
    assert segments_for([*allowed.units, other], [LANE, OTHER]) == [dict(start_ms=MS+700_000, end_ms=MS+900_000)]
    assert before == {str(p): sha256(p) for p in tmp_path.rglob('*') if p.is_file()}
    (tmp_path/'trade.parquet').write_bytes(b'corrupted')
    with pytest.raises(ValueError, match='artifact'):
        allowed.rows(allowed.units[0])
    assert not load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path, mode='ALLOW_GAPS').units

def test_allow_gaps_never_reads_uncommitted_or_unproven_transport(tmp_path):
    gap_trade_fixture(tmp_path)
    (tmp_path/'raw-receipts/one.json').unlink()
    assert not load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path, mode='ALLOW_GAPS').units
    with pytest.raises(ValueError, match='Unknown research data mode'):
        load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path, mode='unknown')

def test_allow_gaps_invalid_observation_splits_windows_and_missing_transport_fails_closed(tmp_path):
    gap_trade_fixture(tmp_path)
    file = tmp_path/'trade.parquet'
    table = pq.read_table(file)
    records = table.to_pylist()
    records[200]['received_time'] = records[201]['available_time']
    pq.write_table(pa.Table.from_pylist(records, schema=table.schema), file)
    marker = tmp_path/'raw-receipts/one.json'
    value = json.loads(marker.read_bytes())
    value['landing']['files'][0].update(sha256=sha256(file), byte_size=file.stat().st_size)
    marker.write_text(json.dumps(value))
    data = load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path, mode='ALLOW_GAPS')
    assert len(data.segments) == 3
    assert len(data.rows(data.units[0]).to_pandas()) == 1099
    assert data.coverage['exclusion_details']
    for path in (tmp_path/'producer-receipts').glob('*.json'):
        path.unlink()
    assert not load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path, mode='ALLOW_GAPS').units

def test_touching_recovery_epochs_remain_window_boundaries(tmp_path):
    contract = gap_trade_fixture(tmp_path)
    path = tmp_path/'producer-receipts/1.json'
    value = json.loads(path.read_bytes())
    value['live_since_ms'] = MS+500_000
    value['recovery']['lanes']['BTCUSDT'].update(connected_ms=MS+500_000, ready_ms=MS+500_000)
    path.write_text(json.dumps(value))
    data = load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path, mode='ALLOW_GAPS')
    assert len(data.segments) == 2
    assert data.segments[0]['end_ms'] == data.segments[1]['start_ms'] == MS+500_000

def test_allow_gaps_l2_restarts_only_after_native_snapshot_and_reconstruction(tmp_path):
    from backtest.discovery.data import l2_persistence as p
    from backtest.tests.support.l2 import _frame, _spool
    from backtest.data_access.gaps import load_hour
    from backtest.data_access.book import replay_hour
    contract = create_contract('test', 'a'*40, MS, MS+HOUR, 'v2-producer-barrier-v2')
    identity = next(i for i in contract['expected_segments'] if i['venue']=='okx' and i['instrument']=='BTC-USDT-SWAP' and i['product']=='perpetual_l2')
    records = [_frame('1', event='snapshot', available_time=MS+1000),
               _frame('2', available_time=MS+1100, prev_seq_id='10', seq_id='11'),
               _frame('4', available_time=MS+1200, prev_seq_id='11', seq_id='12'),
               _frame('5', available_time=MS+1300, prev_seq_id='12', seq_id='13'),
               _frame('6', event='snapshot', available_time=MS+1400),
               _frame('7', available_time=MS+1500, prev_seq_id='10', seq_id='11')]
    dataset = tmp_path/'l2-data/test/parquet'
    p.write_spool(_spool(tmp_path/'input.json', records), dataset)
    before = {str(f): sha256(f) for f in tmp_path.rglob('*') if f.is_file()}
    unit = load_hour(tmp_path, contract, identity, MS, MS+HOUR)
    assert unit['valid_intervals'] == [dict(start_ms=MS+1000,end_ms=MS+1101), dict(start_ms=MS+1400,end_ms=MS+1501)]
    data = CertifiedData(tmp_path, [unit['lane']], [unit], segments_for([unit], [unit['lane']]), {})
    projected = replay_hour(data, unit)
    assert projected['trusted'].tolist() == [True, True, False, False, True, True]
    assert before == {str(f): sha256(f) for f in tmp_path.rglob('*') if f.is_file()}

def test_allow_gaps_carries_verified_l2_across_hours_but_not_recovery_boundaries(tmp_path):
    from backtest.discovery.data import l2_persistence as p
    from backtest.tests.support.l2 import _frame, _spool
    from backtest.data_access.gaps import load_hour
    from backtest.data_access.book import replay_hour
    contract = create_contract('test', 'a'*40, MS, MS+2*HOUR, 'v2-producer-barrier-v2')
    identities = [i for i in contract['expected_segments'] if i['venue']=='okx' and i['instrument']=='BTC-USDT-SWAP' and i['product']=='perpetual_l2']
    records = [_frame('1', event='snapshot', available_time=MS+HOUR-200),
               _frame('2', available_time=MS+HOUR-100, prev_seq_id='10', seq_id='11'),
               _frame('3', available_time=MS+HOUR+100, prev_seq_id='11', seq_id='12'),
               _frame('4', available_time=MS+HOUR+200, prev_seq_id='12', seq_id='13')]
    dataset = tmp_path/'l2-data/test/parquet'
    p.write_spool(_spool(tmp_path/'input.json', records), dataset)
    first = load_hour(tmp_path, contract, identities[0], MS, MS+2*HOUR)
    second = load_hour(tmp_path, contract, identities[1], MS, MS+2*HOUR, first['_continuation'])
    assert second['previous'] == first['input_id']
    assert segments_for([first, second], [first['lane']]) == [dict(start_ms=MS+HOUR-200, end_ms=MS+HOUR+201)]
    data = CertifiedData(tmp_path, [first['lane']], [first, second], [], {})
    assert replay_hour(data, second)['trusted'].all()
    broken = dict(first['_continuation'], valid_end_ms=MS+HOUR-1)
    with pytest.raises(ValueError, match='NO_VALID_OBSERVED_INTERVALS'):
        load_hour(tmp_path, contract, identities[1], MS, MS+2*HOUR, broken)
    (tmp_path/first['frozen']['artifacts'][0]['path']).write_bytes(b'mutated seed')
    with pytest.raises(ValueError, match='artifact'):
        replay_hour(data, second)

def test_allow_gaps_binance_bootstrap_keeps_buffered_deltas(tmp_path):
    from backtest.discovery.data import l2_persistence as p
    from backtest.tests.support.l2 import _frame, _spool
    from backtest.data_access.gaps import load_hour
    from backtest.data_access.book import replay_hour
    contract = create_contract('test', 'a'*40, MS, MS+HOUR, 'v2-producer-barrier-v2')
    identity = next(i for i in contract['expected_segments'] if i['venue']=='binance' and i['instrument']=='BTCUSDT' and i['product']=='perpetual_l2')
    records = []
    for ordinal, event, when in [('1','delta',100), ('2','snapshot',200), ('3','delta',300)]:
        row = _frame(ordinal, event=event, available_time=MS+when)
        row.update(venue='binance', venue_symbol='BTCUSDT', source='rest' if event=='snapshot' else 'websocket',
                   seq_id=None, prev_seq_id=None, deprecated_checksum=None,
                   first_update_id='10' if ordinal=='1' else '12' if ordinal=='3' else None,
                   final_update_id='11' if ordinal=='1' else '12' if ordinal=='3' else None,
                   previous_final_update_id='11' if ordinal=='3' else None,
                   last_update_id='10' if event=='snapshot' else None)
        content = ['venue','market_type','symbol','venue_symbol','source','event_type','exchange_event_time_native','exchange_event_time_unit',
                   'first_update_id','final_update_id','previous_final_update_id','last_update_id','seq_id','prev_seq_id','deprecated_checksum',
                   'update_id','cross_sequence','bid_prices','bid_sizes','ask_prices','ask_sizes']
        row['fact_content_hash'] = p._hash_fields('microstructure.exact-l2-fact.v1', [(k,row[k]) for k in content])
        occurrence = ['venue','market_type','venue_symbol','source','event_type','cycle_id','stream_ordinal','local_frame_ordinal','received_time','available_time','fact_content_hash']
        row['source_frame_id'] = p._hash_fields('microstructure.exact-l2-captured-occurrence.v1', [(k,row[k]) for k in occurrence])
        records.append(row)
    p.write_spool(_spool(tmp_path/'input.json', records), tmp_path/'l2-data/test/parquet')
    unit = load_hour(tmp_path, contract, identity, MS, MS+HOUR)
    assert unit['valid_intervals'] == [dict(start_ms=MS+200,end_ms=MS+301)]
    data = CertifiedData(tmp_path, [unit['lane']], [unit], [], {})
    assert replay_hour(data, unit)['trusted'].tolist() == [False, True, True]

def native_empty_hour(root, contract, hour, instrument='BTCUSDT', previous=None):
    identity = next(i for i in contract['expected_segments'] if i['venue'] == 'binance' and
                    i['product'] == 'perpetual_trades' and i['instrument'] == instrument and i['start_ms'] == MS+hour*HOUR)
    prefix = f'{instrument}-{hour}'
    receipt = dict(schema_version='v2-producer-barrier-v1', producer='binance:TRADE_TAPE', run_id='test',
                   result='PASS', durable_barrier='PASS', through_ms=identity['end_ms'], published_ms=identity['end_ms'])
    if contract.get('producer_barrier_schema') == 'v2-producer-barrier-v2':
        session_start = contract.get('continuous_session', {}).get('start_ms', contract['start_ms'])
        receipt.update(schema_version='v2-producer-barrier-v2', hour_start_ms=identity['start_ms'], continuous_live=True,
                       live_since_ms=session_start+10, recovery=dict(lanes={name: dict(cycle_id='test', connected_ms=session_start,
                           ready_ms=session_start+10) for name in ('BTCUSDT', 'ETHUSDT')}))
    (root/f'{prefix}-receipt.json').write_text(json.dumps(receipt))
    ref = s.artifact(root, f'{prefix}-receipt.json', 'marker')
    (root/f'{prefix}-convergence.json').write_text('{}')
    convergence = s.artifact(root, f'{prefix}-convergence.json', 'marker')
    coverage = dict(producer_receipt=ref, convergence=convergence)
    (root/f'{prefix}-coverage.json').write_text(json.dumps(coverage))
    refs = [ref, s.artifact(root, f'{prefix}-coverage.json', 'coverage')]
    s.freeze(root, identity, refs, barrier_ms=identity['end_ms'], counts=dict(raw=0, normalized=0, persisted=0),
             coverage_start_ms=identity['start_ms'], coverage_end_ms=identity['end_ms'])
    def evidence(frozen, prior):
        return dict(checks=dict.fromkeys(s.CHECKS, 'PASS'), duplicates=0, conflicts=0, gaps=0, persisted=0,
                    strict_st_minus='PASS', start_checkpoint=prior['evidence']['end_checkpoint'] if prior else 'seed',
                    end_checkpoint=str(hour), previous_sequence=prior['evidence']['sequence_end'] if prior else None,
                    sequence_start=str(hour), sequence_end=str(hour))
    return s.certify(root, identity, evidence, previous=previous)

def test_native_loader_excludes_uncertified_and_intersects_only_requested_lanes(tmp_path):
    contract = create_contract('test', 'a'*40, MS, MS+4*HOUR, 'v2-producer-barrier-v1')
    (tmp_path/'v2-run-contract.json').write_text(json.dumps(contract))
    first = native_empty_hour(tmp_path, contract, 0)
    native_empty_hour(tmp_path, contract, 1, previous=first)
    native_empty_hour(tmp_path, contract, 3)
    native_empty_hour(tmp_path, contract, 0, 'ETHUSDT')
    unrelated = tmp_path/'certification/unrelated/certificate.json'
    unrelated.parent.mkdir()
    unrelated.write_text('broken record on an unrelated lane')
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    single = load_certified([LANE], START, START+pd.Timedelta(hours=4), root=tmp_path)
    assert single.coverage['joint_certified_hours'] == 3
    assert single.coverage['longest_contiguous_hours'] == 2
    assert single.coverage['gaps'] == 1
    assert len(single.units) == 3
    assert any('UNCERTIFIED' in u['reason'] for u in single.coverage['excluded_hours'])
    joint = load_certified([LANE, OTHER], START, START+pd.Timedelta(hours=4), root=tmp_path)
    assert joint.coverage['joint_certified_hours'] == 1
    assert joint.rows(joint.units[0]).num_rows == 0
    after = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    assert before == after  # no native cursor, index, lock or proof rewrite
    path = tmp_path/f'BTCUSDT-0-receipt.json'
    path.write_text('mutated')
    failed = load_certified([LANE], START, START+pd.Timedelta(hours=1), root=tmp_path)
    assert failed.units == []
    assert 'mutated' in failed.coverage['excluded_hours'][0]['reason']

def test_joint_rows_are_clipped_to_joint_coverage_and_recheck_bytes(tmp_path):
    path = tmp_path/'fixture.parquet'
    table = pa.table({'available_time': [START.to_pydatetime(), (START+pd.Timedelta(hours=1)).to_pydatetime()]})
    pq.write_table(table, path)
    ref = dict(path=path.name, bytes=path.stat().st_size, sha256=sha256(path), role='data')
    unit = dict(start_ms=MS, end_ms=MS+2*HOUR, frozen=dict(artifacts=[ref]))
    data = CertifiedData(tmp_path, [LANE, OTHER], [unit], [dict(start_ms=MS, end_ms=MS+HOUR)], {})
    assert data.rows(unit).num_rows == 1
    path.write_bytes(b'changed')
    with pytest.raises(ValueError, match='mutated'):
        data.rows(unit)

def test_daily_native_contracts_continue_across_midnight_without_a_new_verifier(tmp_path):
    from backtest.discovery.data.continuous_contract import contract_path
    day = 24*HOUR
    session = dict(schema_version='v2-continuous-session-v1', run_id='test', commit='a'*40, start_ms=MS,
                   owner_dispatch='/fixture', campaign_sha256='b'*64, controller_invocation='c'*32)
    (tmp_path/'continuous-session.json').write_text(json.dumps(session))
    scope = dict(session_hash=s.digest(session), start_ms=MS, previous_contract=None, logical_run_id='test-day-1')
    first = create_contract('test', 'a'*40, MS, MS+day, 'v2-producer-barrier-v2', scope)
    second = create_contract('test', 'a'*40, MS+day, MS+2*day, 'v2-producer-barrier-v2',
                             {**scope, 'previous_contract': dict(path=contract_path(MS), sha256=s.digest(first)),
                              'logical_run_id': 'test-day-2'})
    for value in (first, second):
        path = tmp_path/contract_path(value['start_ms'])
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(value))
    prior = native_empty_hour(tmp_path, first, 23)
    native_empty_hour(tmp_path, second, 24, previous=prior)
    (tmp_path/contract_path(MS+2*day)).write_text('unrelated future contract is not a study dependency')
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    data = load_certified([LANE], START+pd.Timedelta(hours=23), START+pd.Timedelta(hours=25), root=tmp_path)
    assert data.coverage['joint_certified_hours'] == 2
    assert data.coverage['longest_contiguous_hours'] == 2 and len(data.segments) == 1
    assert len(data.coverage['contract_hashes']) == 2
    assert before == {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
