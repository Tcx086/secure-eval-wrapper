"""Daily immutable V2 contracts over one continuously owned producer session.
Existing hourly identity, freeze, coverage, continuity and content checks remain
in force. A logical run rolls at UTC midnight without replacing its stream ID.
"""
import json
from pathlib import Path
from . import l2_persistence as storage, segment_certification as s
DAY = 86400000

def contract_path(hour):
    if type(hour) is not int or hour < 0: raise ValueError('Invalid contract hour')
    return f"run-contracts/{hour//DAY*DAY}.json"

def read_contract(root, hour):
    root=Path(root)
    legacy=root/'v2-run-contract.json'
    if legacy.exists(): return json.loads(legacy.read_text())
    session=json.loads(storage._within(root,'continuous-session.json').read_text())
    value=json.loads(storage._within(root,contract_path(hour)).read_text())
    from .v2_run import validate_contract
    validate_contract(value)
    scope=value.get('continuous_session') or {}
    if (scope.get('session_hash') != s.digest(session) or value['run_id'] != session['run_id']
            or value['commit_sha'] != session['commit'] or scope.get('start_ms') != session['start_ms']
            or not value['start_ms'] <= hour+s.HOUR_MS-1 or not hour < value['end_ms']):
        raise ValueError('Continuous contract/session binding mismatch')
    previous=scope.get('previous_contract')
    if value['start_ms'] != session['start_ms']:
        if not previous or previous['path'] != contract_path(value['start_ms']-1):
            raise ValueError('Continuous contract predecessor missing')
        prior=json.loads(storage._within(root,previous['path']).read_text())
        validate_contract(prior)
        if (s.digest(prior)!=previous['sha256'] or prior['end_ms'] != value['start_ms']
                or prior['run_id'] != value['run_id'] or prior['commit_sha'] != value['commit_sha']
                or prior.get('continuous_session',{}).get('session_hash') != scope['session_hash']):
            raise ValueError('Continuous contract chain broken')
    elif previous is not None: raise ValueError('First continuous contract has predecessor')
    return value

def previous_identity(root,contract,identity):
    values=contract['expected_segments']
    previous=contract.get('continuous_session',{}).get('previous_contract')
    if previous and identity['start_ms']==contract['start_ms']:
        values=read_contract(root,identity['start_ms']-s.HOUR_MS)['expected_segments']+values
    return next((i for i in values if i['end_ms']==identity['start_ms']
                 and all(i[k]==identity[k] for k in s.IDENTITY_FIELDS)),None)

def create_daily(root,day):
    from .v2_run import create_contract
    from .v2_pipeline import publish
    from .v2_preparation import reserve_run
    root=Path(root)
    session=json.loads((root/'continuous-session.json').read_text())
    if type(day) is not int or day%DAY or day < session['start_ms']//DAY*DAY:
        raise ValueError('Invalid daily run boundary')
    start=max(session['start_ms'],day)
    previous=None
    if start != session['start_ms']:
        prior=read_contract(root,start-s.HOUR_MS)
        previous={'path':contract_path(start-1),'sha256':s.digest(prior)}
    scope=dict(session_hash=s.digest(session),start_ms=session['start_ms'],previous_contract=previous,
               logical_run_id=session['run_id']+'-day-'+str(day//DAY))
    value=create_contract(session['run_id'],session['commit'],start,day+DAY,'v2-producer-barrier-v2',scope)
    target=storage._within(root,contract_path(day))
    if target.exists():
        if json.loads(target.read_text())!=value: raise ValueError('Conflicting immutable daily contract')
        return value
    # Durable reservation precedes publication: a committed future contract
    # can never exist without its protected preparation inputs.
    reserve_run(root,value)
    publish(root,contract_path(day),value)
    return value


def boundary_proof(root,day):
    """Derived cross-run proof; never rewrites any certificate or failure.
    Both adjacent full hours and the native exact predecessor are required.
    A recovered fresh epoch may be healthy, but cannot prove this boundary.
    """
    root=Path(root)
    if type(day) is not int or day%DAY: raise ValueError('Invalid boundary')
    before=read_contract(root,day-s.HOUR_MS);after=read_contract(root,day)
    identities=[i for i in after['expected_segments'] if i['start_ms']==day]
    results=[]
    for identity in identities:
        prior=previous_identity(root,after,identity)
        if prior not in before['expected_segments']:
            raise ValueError('Boundary lacks exact predecessor')
        pair=[]
        try:
            for item in (prior,identity):
                cert=json.loads(storage._within(root,f"certification/{s.digest(item)}/certificate.json").read_text())
                if cert['identity']!=item or cert['verdict']!='PASS': raise ValueError('Boundary certificate failed')
                s.verify_certificate(root,cert)
                pair.append(cert)
            if pair[1]['previous']!=pair[0]['certificate_hash']:
                raise ValueError('Fresh epoch does not prove cross-run continuity')
            s.continuity(pair[0],identity,pair[1]['evidence'])
            results.append(dict(identity=identity,result='PROVEN',certificates=[i['certificate_hash'] for i in pair]))
        except FileNotFoundError:
            results.append(dict(identity=identity,result='PENDING'))
        except (ValueError,KeyError,OSError) as error:
            results.append(dict(identity=identity,result='GAP_OR_INVALID',reason=str(error)))
    result='PROVEN' if results and all(i['result']=='PROVEN' for i in results) else 'GAP_OR_INVALID' if any(i['result']=='GAP_OR_INVALID' for i in results) else 'PENDING'
    return dict(schema_version='v2-run-boundary-proof-v1',at_ms=day,session_id=after['run_id'],
                previous_contract_hash=before['contract_hash'],next_contract_hash=after['contract_hash'],
                result=result,products=results,authority='DERIVED_FROM_IMMUTABLE_NATIVE_HOURLY_CERTIFICATES')
