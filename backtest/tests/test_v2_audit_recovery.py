import json
from copy import deepcopy

import pytest

from backtest.discovery.data import segment_certification as s
from backtest.discovery.data.v2_audit_recovery import audit, ERROR
from backtest.discovery.data.v2_run import create_contract
from backtest.tests.test_segment_certification import valid


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def prepared(root, count=1, *, failed=True, continuous=False):
    contract = create_contract('fixture', '1'*40, 1, 7*24*s.HOUR_MS+1)
    if continuous:
        from backtest.discovery.data import continuous_contract as c
        write(root/'continuous-session.json', dict(schema_version='v2-continuous-session-v1',
            run_id='fixture', commit='1'*40, start_ms=1, owner_dispatch='/isolated/owner',
            campaign_sha256='b'*64, controller_invocation='c'*32))
        days = [c.create_daily(root, day*c.DAY) for day in range(2)]
        contract = {**days[0], 'expected_segments': sum((day['expected_segments'] for day in days), [])}
    else:
        write(root/'v2-run-contract.json', contract)
    previous = {}
    for number, identity in enumerate(contract['expected_segments'][:count]):
        for role in ['data', 'marker', 'coverage']:
            (root/f'{number}.{role}').write_text(str(number))
        artifacts = [s.artifact(root, f'{number}.{role}', role) for role in ['data', 'marker', 'coverage']]
        s.freeze(root, identity, artifacts, barrier_ms=identity['end_ms'], counts=dict.fromkeys(['raw','normalized','persisted'],2),
                 coverage_start_ms=max(identity['start_ms'],1), coverage_end_ms=identity['end_ms'])
        key = tuple(identity[k] for k in s.IDENTITY_FIELDS)
        prior = previous.get(key)
        certificate = s.certify(root, identity, valid, previous=prior)
        previous[key] = certificate
        if failed:
            job = {'schema_version':'v2-segment-job-v1', 'root':str(root), 'identity':identity,
                   'previous_identity':prior['identity'] if prior else None}
            state = {'schema_version':'v2-certification-state-v1','id':s.digest(identity), 'job':job,
                     'state':'FAILED', 'reason':ERROR, 'first_failure':ERROR, 'updated_at':'2026-10-17T07:05:53Z'}
            state['state_hash'] = s.digest(state)
            write(root/'certification-worker/states'/f"{state['id']}.json",state)
            write(root/'certification-worker/failures'/f"{state['id']}.json",{'result':'FAIL','reason':ERROR})
    return contract


def test_contract_inventory_crosses_450_without_disabling_audit(tmp_path):
    contract = prepared(tmp_path, 451, failed=False)
    assert len(list(s.published_inventory(tmp_path))) == 451
    assert s.audit_published(tmp_path)['files'] == s.AUDIT_FILES
    # A 7D contract is still bounded, and a foreign identity cannot hide below it.
    folder = tmp_path/'certification'/s.digest(contract['expected_segments'][450])
    cert = json.loads((folder/'certificate.json').read_text()); cert['identity']['run_id'] = 'foreign'
    write(folder/'certificate.json',cert)
    with pytest.raises(ValueError,match='outside required contract'):
        list(s.published_inventory(tmp_path))


def test_legacy_inventory_keeps_the_existing_bound_and_contract_tampering_fails(tmp_path):
    for number in range(451):
        write(tmp_path/'certification'/str(number)/'seal.json',{})
    with pytest.raises(ValueError,match='inventory bound exceeded'):
        list(s.published_inventory(tmp_path))
    contract = create_contract('fixture','1'*40,0,s.HOUR_MS)
    contract['end_ms'] += s.HOUR_MS
    write(tmp_path/'v2-run-contract.json', contract)
    with pytest.raises(ValueError,match='contract/manifest'):
        list(s.published_inventory(tmp_path))


def test_continuous_inventory_crosses_450_using_each_immutable_daily_contract(tmp_path):
    prepared(tmp_path, 451, failed=False, continuous=True)
    assert len(list(s.published_inventory(tmp_path))) == 451
    assert s.audit_published(tmp_path)['files'] == s.AUDIT_FILES
    from backtest.discovery.data import continuous_contract as c
    path = tmp_path/c.contract_path(c.DAY)
    contract = json.loads(path.read_text()); contract['commit_sha'] = '3'*40
    write(path, contract)
    with pytest.raises(ValueError, match='contract/manifest'):
        list(s.published_inventory(tmp_path))


def test_post_seal_recovery_audits_all_bytes_and_leaves_native_files_unchanged(tmp_path):
    prepared(tmp_path, 2)
    before = {str(p.relative_to(tmp_path)):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    result = audit(tmp_path,'2'*40)
    assert result['state'] == 'VERIFIED'
    assert len(result['recovered']) == 2
    assert result['audit']['artifacts'] == 6
    assert result['audit']['mode'] == 'ALL_REFERENCED_BYTES'
    assert result['receipt_hash'] == s.digest({k:v for k,v in result.items() if k!='receipt_hash'})
    assert {str(p.relative_to(tmp_path)):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before
    (tmp_path/'0.data').write_text('X')
    with pytest.raises(ValueError,match='mutated'):
        audit(tmp_path,'2'*40)


def test_non_capacity_failure_and_conflicting_failure_record_are_never_recovered(tmp_path):
    contract = prepared(tmp_path)
    path = tmp_path/'certification-worker/states'/f"{s.digest(contract['expected_segments'][0])}.json"
    state = json.loads(path.read_text());state['reason']='ValueError: actual content problem'
    state['state_hash']=s.digest({k:v for k,v in state.items() if k!='state_hash'});write(path,state)
    assert audit(tmp_path,'2'*40)['recovered'] == []
    state['reason']=ERROR;state['state_hash']=s.digest({k:v for k,v in state.items() if k!='state_hash'});write(path,state)
    write(tmp_path/'certification-worker/failures'/path.name,{'result':'FAIL','reason':'another failure'})
    with pytest.raises(ValueError,match='failure record disagrees'):
        audit(tmp_path,'2'*40)


def test_native_integrity_marker_and_tampered_state_block_recovery(tmp_path):
    contract = prepared(tmp_path)
    marker = tmp_path/'certification/content-integrity-failure.json';write(marker,{'result':'FAIL'})
    with pytest.raises(ValueError,match='integrity/terminal'):
        audit(tmp_path,'2'*40)
    marker.unlink()
    path = tmp_path/'certification-worker/states'/f"{s.digest(contract['expected_segments'][0])}.json"
    state=json.loads(path.read_text());state['reason']='changed';write(path,state)
    with pytest.raises(ValueError,match='invalid acquisition worker state'):
        audit(tmp_path,'2'*40)
