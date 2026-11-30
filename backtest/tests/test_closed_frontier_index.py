import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from backtest.discovery.data import closed_frontier_index as f, l2_persistence as p
from backtest.discovery.data import segment_certification as s, v2_preparation as prep
from backtest.discovery.data.active_part_index import ActivePartIndex
from backtest.discovery.data.v2_pipeline import publish
from backtest.tests.test_v2_preparation import fixture, complete
from backtest.tests.test_l2_persistence import _frame, _spool


def continuous_session(root, start=0):
    from backtest.discovery.data import continuous_contract as c
    session = dict(schema_version='v2-continuous-session-v1', run_id='bounded',
                   commit='a'*40, start_ms=start, owner_dispatch='/isolated/owner',
                   campaign_sha256='b'*64, controller_invocation='c'*32)
    publish(root, 'continuous-session.json', session)
    return c.create_daily(root, start//c.DAY*c.DAY)


def test_continuous_preparation_uses_daily_contract_without_legacy_file(tmp_path):
    plan = fixture(tmp_path)
    (tmp_path/'v2-run-contract.json').unlink()
    contract = continuous_session(tmp_path)
    plan['contract_hash'] = contract['contract_hash']
    oracle = prep.create_frontier(tmp_path, plan, plan['products'])
    result, _ = f.prepare(tmp_path, plan)
    assert {k:v for k,v in result.items() if k!='index_generation'} == {k:v for k,v in oracle.items() if k!='index_generation'}
    assert f.initial_contract(tmp_path) == contract
    with closing(f.FrontierIndex(tmp_path/f.INDEX, f.index_binding(contract))) as index:
        assert index.contract_hash == contract['continuous_session']['session_hash']
    assert not (tmp_path/'v2-run-contract.json').exists()


def test_continuous_midnight_keeps_index_and_exact_predecessors(tmp_path):
    from backtest.discovery.data import continuous_contract as c
    first = continuous_session(tmp_path, c.DAY-s.HOUR_MS)
    second = c.create_daily(tmp_path, c.DAY)
    def closed_plan(contract, hour):
        return dict(frontier_schema='v2-closed-input-plan-v1', contract_hash=contract['contract_hash'],
                    hour_start=hour, l2_dataset='l2-data/bounded/parquet', products=[
                        dict(identity=i, result='FAIL', reason='fixture source missing', artifacts=[],
                             counts=dict(raw=0, normalized=0, persisted=0))
                        for i in contract['expected_segments'] if i['start_ms']==hour])
    before, _ = f.prepare(tmp_path, closed_plan(first, c.DAY-s.HOUR_MS))
    plan = closed_plan(second, c.DAY)
    after, _ = f.prepare(tmp_path, plan)
    assert before['contract_hash'] != after['contract_hash']
    assert f.index_binding(first) == f.index_binding(second)
    assert after['predecessors'] == [c.previous_identity(tmp_path, second, i) for i in after['required_products']]
    assert all(i in first['expected_segments'] for i in after['predecessors'])
    assert f.prepare(tmp_path, plan)[0] == after
    with closing(f.FrontierIndex(tmp_path/f.INDEX, f.index_binding(first))) as index:
        assert index.db.execute('SELECT count(*) FROM generations').fetchone() == (2,)
    # Missing source coverage still cannot become a certified product.
    completed = complete(tmp_path, plan)
    assert completed['jobs'] == [] and len(completed['failures']) == 16


def test_continuous_worker_protocol_starts_and_indexes_without_legacy_contract(tmp_path):
    contract = continuous_session(tmp_path)
    publish(tmp_path, 'raw-receipts/test.json', dict(fixture=True))
    result = subprocess.run([sys.executable, '-B', '-m',
                             'backtest.discovery.data.closed_frontier_index', 'worker', '--root', str(tmp_path)],
                            input=json.dumps(dict(id=1, path='raw-receipts/test.json', role='coverage'))+'\n',
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    assert responses[0]['state'] == 'READY' and responses[1]['state'] == 'UPDATED'
    with closing(f.FrontierIndex(tmp_path/f.INDEX, f.index_binding(contract))) as index:
        assert index.get('raw-receipts/test.json')['reference']['role'] == 'coverage'


def test_continuous_frontier_rejects_changed_session_and_foreign_daily_plan(tmp_path):
    from backtest.discovery.data import continuous_contract as c
    plan = fixture(tmp_path)
    (tmp_path/'v2-run-contract.json').unlink()
    contract = continuous_session(tmp_path)
    plan['contract_hash'] = contract['contract_hash']
    f.prepare(tmp_path, plan)
    foreign = {**plan, 'contract_hash':'f'*64}
    with pytest.raises(ValueError, match='product set mismatch'):
        f.prepare(tmp_path, foreign)
    path = tmp_path/'continuous-session.json'
    session = json.loads(path.read_text()); session['owner_dispatch'] = '/foreign/owner'
    path.write_text(json.dumps(session))
    with pytest.raises(ValueError, match='binding mismatch'):
        f.prepare(tmp_path, plan)


def opened(root, plan):
    return closing(f.FrontierIndex(root/f.INDEX, plan['contract_hash']))


def populated(root, plan):
    with opened(root, plan) as index:
        for name, role in f.plan_events(plan):
            f.update(index, root, name, role)
        return f.seal(index, root, plan)[0]


def test_incremental_partial_empty_rebuild_and_authority_equality(tmp_path):
    plan = fixture(tmp_path)
    oracle = prep.create_frontier(tmp_path, plan, plan['products'])
    with opened(tmp_path, plan) as index:
        name, role = next(f.plan_events(plan))
        f.update(index, tmp_path, name, role)
    first, _ = f.prepare(tmp_path, plan)
    assert {k:v for k,v in first.items() if k!='index_generation'} == {k:v for k,v in oracle.items() if k!='index_generation'}
    (tmp_path/f.INDEX).unlink()
    rebuilt, _ = f.prepare(tmp_path, plan)
    assert rebuilt == first
    with opened(tmp_path,plan) as index:
        for payload, in index.db.execute('SELECT payload FROM events'):
            assert set(json.loads(payload)) == {'reference','receipt','marker','files'}


@pytest.mark.parametrize('damage', ['record', 'version', 'contract', 'generation', 'missing_status', 'sealed_products', 'generation_delete', 'schema'])
def test_corrupt_or_stale_derived_state_never_completes(tmp_path, damage):
    plan = fixture(tmp_path)
    populated(tmp_path, plan)
    with sqlite3.connect(tmp_path/f.INDEX) as db:
        if damage=='record': db.execute("UPDATE events SET payload='{}'")
        if damage=='version': db.execute('PRAGMA user_version=77')
        if damage=='contract': db.execute("UPDATE status SET value='stale' WHERE key='contract'")
        if damage=='generation': db.execute("UPDATE generations SET payload='{}'")
        if damage=='missing_status': db.execute("DELETE FROM status WHERE key='fail'")
        if damage=='sealed_products': db.execute('DELETE FROM sealed_products')
        if damage=='generation_delete': db.execute('DELETE FROM generations')
        if damage=='schema': db.execute('DROP TRIGGER seal_removed')
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        f.prepare(tmp_path, plan)
    assert not (tmp_path/'hours/0/frontier.json').exists()


@pytest.mark.parametrize('point', ['frontier_before_update', 'frontier_during_update',
    'frontier_after_update_before_checkpoint', 'frontier_during_seal',
    'frontier_after_seal_before_publication', 'frontier_after_seal_before_preparation'])
def test_real_process_death_wal_and_seal_recovery(tmp_path, point):
    plan = fixture(tmp_path)
    code = '''import json,os,sys
from pathlib import Path
from backtest.discovery.data.closed_frontier_index import prepare
root=Path(sys.argv[1]);point=sys.argv[2]
def die(stage):
    if stage==point:os._exit(97)
prepare(root,json.loads((root/'hours/0/plan.json').read_text()),die)
raise AssertionError('fault not reached')
'''
    result = subprocess.run([sys.executable,'-B','-c',code,str(tmp_path),point],timeout=30)
    assert result.returncode==97
    assert not (tmp_path/'hours/0/preparation-checkpoint.json').exists()
    with opened(tmp_path, plan) as index:
        assert index.db.execute('PRAGMA integrity_check').fetchone()==('ok',)
        count=index.db.execute('SELECT count(*) FROM events').fetchone()[0]
        if point in {'frontier_before_update','frontier_during_update'}: assert count==0
        if point=='frontier_during_seal':
            assert index.db.execute('SELECT count(*) FROM generations').fetchone()==(0,)
            assert index.db.execute('SELECT count(*) FROM sealed_products').fetchone()==(0,)
    assert len(complete(tmp_path, plan)['jobs'])==1


def compact(root, sources):
    with p._compaction_lock(root), closing(ActivePartIndex(root,planning=True)) as index:
        output = p._compact_parts(root,'frames',sources,None)
        index.apply([f"compaction/commits/{output['logical_hash']}.json"])
        p._retire_compaction_group(root, output, sources, None)
    return root/output['output']['relative_path']


def test_multiple_physical_generations_retired_originals_and_restart(tmp_path):
    plan = fixture(tmp_path,parts=4)
    before = populated(tmp_path, plan)
    dataset=tmp_path/plan['l2_dataset']
    originals=[dataset/name for name in before['sources']]
    a=compact(dataset,originals[:2]); b=compact(dataset,originals[2:])
    final=compact(dataset,[a,b])
    assert final.exists() and not any(x.exists() for x in originals+[a,b])
    with p._compaction_lock(dataset), closing(ActivePartIndex(dataset,planning=True)) as index:
        assert {x['path'] for x in prep.resolve_sources(index,before['sources']).values()}=={final.relative_to(dataset).as_posix()}
    (tmp_path/f.INDEX).unlink()
    after=populated(tmp_path, plan)
    assert after==before
    assert len(complete(tmp_path,plan)['jobs'])==1
    final.write_bytes(final.read_bytes()+b'corruption')
    (tmp_path/f.INDEX).unlink()
    with pytest.raises(ValueError): populated(tmp_path,plan)


def test_actual_expansion_still_rejected_after_post_seal_replacement(tmp_path):
    plan=fixture(tmp_path)
    frontier=populated(tmp_path,plan)
    dataset=tmp_path/plan['l2_dataset']
    outside=p.write_spool(_spool(tmp_path/'late.json',[_frame('99',available_time=30)]),dataset)
    compact(dataset,[*(dataset/name for name in frontier['sources']),dataset/outside['files'][0]['relative_path']])
    with p._compaction_lock(dataset), closing(ActivePartIndex(dataset,planning=True)) as index:
        with pytest.raises(ValueError,match='expanded closed frontier'):
            prep.resolve_sources(index,frontier['sources'])


def test_run_reservation_blocks_unscoped_finalizer_until_scoped_preparation(tmp_path):
    plan=fixture(tmp_path)
    prep.reserve_run(tmp_path,json.loads((tmp_path/'v2-run-contract.json').read_text()))
    dataset=tmp_path/plan['l2_dataset']
    for _ in range(2):
        result=p.compact_dataset(dataset,force=True)
        assert not result['maintenance_quiescent']
        assert not list((dataset/'compaction/commits').glob('*.json'))
    complete(tmp_path,plan)
    assert p.compact_dataset(dataset,force=True)['maintenance_quiescent']


def test_derived_history_is_not_revisited_at_seal(tmp_path,monkeypatch):
    plan=fixture(tmp_path)
    with opened(tmp_path,plan) as index:
        for name,role in f.plan_events(plan): f.update(index,tmp_path,name,role)
        first,metrics=f.seal(index,tmp_path,plan)
        for n in range(1000): index.put(f'unrelated/{n}',{'reference':{'path':f'unrelated/{n}'}})
        monkeypatch.setattr(p,'_source_metadata',lambda *a:pytest.fail('healthy seal rebuilt metadata'))
        second,grown=f.seal(index,tmp_path,plan)
        assert first==second and metrics==grown


def test_availability_boundary_and_late_receipt_cannot_expand_generation(tmp_path):
    plan=fixture(tmp_path,parts=0)
    entry=next(e for e in plan['products'] if e['identity']['venue']=='okx' and e['identity']['instrument']=='BTC-USDT-SWAP' and e['identity']['capability']=='MBP_L2')
    entry['result']='PASS'
    included=[]
    with opened(tmp_path,plan) as index:
        for n,at in enumerate((s.HOUR_MS-1,s.HOUR_MS,s.HOUR_MS+1,s.HOUR_MS+1000)):
            row=_frame(str(99+n),available_time=at)
            assert int(row['exchange_event_time_native'])<s.HOUR_MS
            output=p.write_spool(_spool(tmp_path/f'boundary-{n}.json',[row],created_at=at),tmp_path/plan['l2_dataset'])
            identity=s.segment_identity(entry['identity'],at)
            receipt=dict(schema_version='v2-l2-landing-receipt-v1',run_id='bounded',dataset=plan['l2_dataset'],
                marker_relative='commits/'+__import__('pathlib').Path(output['commit_marker']).name,landing=output,counts={s.digest(identity):1})
            name=f'l2-receipts/boundary-{n}.json'; publish(tmp_path,name,receipt)
            f.update(index,tmp_path,name,'coverage')
            if identity==entry['identity']:
                entry['artifacts'].append(dict(path=name,role='marker'))
                entry['counts']=dict(raw=1,normalized=1,persisted=1)
                included.extend(file['relative_path'] for file in output['files'])
        first,_=f.seal(index,tmp_path,plan)
        assert set(first['sources'])==set(included) and len(included)==1
        oracle=prep.create_frontier(tmp_path,plan,plan['products'])
        assert {k:v for k,v in first.items() if k!='index_generation'}=={k:v for k,v in oracle.items() if k!='index_generation'}
        output=p.write_spool(_spool(tmp_path/'late.json',[_frame('110',available_time=s.HOUR_MS-2)],created_at=s.HOUR_MS+2000),tmp_path/plan['l2_dataset'])
        name='l2-receipts/after-seal.json'
        publish(tmp_path,name,dict(schema_version='v2-l2-landing-receipt-v1',run_id='bounded',dataset=plan['l2_dataset'],
            marker_relative='commits/'+__import__('pathlib').Path(output['commit_marker']).name,landing=output,counts={s.digest(entry['identity']):1}))
        with pytest.raises(ValueError,match='LATE_FACT_AFTER_BARRIER'): f.update(index,tmp_path,name,'coverage')
        assert json.loads(index.db.execute('SELECT payload FROM generations').fetchone()[0])==first
    with pytest.raises(ValueError,match='DERIVED_STATE_INVALID'):
        with opened(tmp_path,plan):pass
