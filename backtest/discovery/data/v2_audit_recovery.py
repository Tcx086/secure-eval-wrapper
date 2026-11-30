"""Independent post-seal audit recovery. Never writes into the acquisition root.

A separate receipt proves only the exact failed state and sealed certificate it
names. Native failures, source identity, certificates and run verdict stay intact.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from . import segment_certification as segments
from .node_role import contained
from .v2_run import validate_contract

ERROR = 'ValueError: published segment integrity inventory bound exceeded'
VERSION = 'v2-post-seal-audit-recovery-v1'
MAX_STATES = 4096
MAX_BYTES = 32*1024**3


def read(path, limit=4*1024*1024):
    if path.is_symlink():
        raise ValueError('linked recovery input')
    with path.open('rb') as stream:
        data = stream.read(limit+1)
    if len(data) > limit:
        raise ValueError('recovery input byte bound exceeded')
    return json.loads(data)


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(value, stream, sort_keys=True, separators=(',', ':'), allow_nan=False)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno()); os.fchmod(stream.fileno(), 0o644)
    temporary.replace(path)


def states(root, contract):
    folder = contained(root, 'certification-worker/states')
    result = {}
    for index, path in enumerate(folder.iterdir()):
        if index >= MAX_STATES:
            raise ValueError('worker state inventory bound exceeded')
        if not re.fullmatch(r'[0-9a-f]{64}\.json', path.name):
            continue
        value = read(path, 65536)
        unsigned = {k:v for k,v in value.items() if k != 'state_hash'}
        identity = value.get('job', {}).get('identity')
        if (value.get('schema_version') != 'v2-certification-state-v1'
                or value.get('state_hash') != segments.digest(unsigned)
                or identity not in contract['expected_segments']
                or path.stem != segments.digest(identity) or value.get('id') != path.stem
                or Path(value['job']['root']).resolve() != root):
            raise ValueError('invalid acquisition worker state')
        if (value.get('state') == 'FAILED' and str(value.get('reason', '')).splitlines()[-1:] == [ERROR]
                and str(value.get('first_failure', '')).splitlines()[-1:] == [ERROR]):
            failure = read(contained(root, 'certification-worker/failures/'+path.name), 65536)
            if failure.get('result') != 'FAIL' or failure.get('reason') != value['reason']:
                raise ValueError('failure record disagrees with worker state')
            result[path.stem] = (value, failure)
    return result


def audit(root, verifier_commit):
    root = root.resolve()
    if not re.fullmatch('[a-f0-9]{40}', verifier_commit):
        raise ValueError('invalid verifier commit identity')
    contract = read(contained(root, 'v2-run-contract.json'))
    validate_contract(contract)
    for path in ['terminal-failure.json', 'certification/content-integrity-failure.json']:
        if contained(root, path).exists():
            raise ValueError('acquisition integrity/terminal failure retained')
    candidates = states(root, contract)
    # Retain only compact chain bindings and unique references. In particular,
    # large L2 end-state books are verified one certificate at a time.
    by_id, artifacts = {}, {}
    for cert in segments.published_inventory(root):
        if cert['verdict'] != 'PASS':
            raise ValueError('published inventory contains non-PASS certificate')
        by_id[segments.digest(cert['identity'])] = {
            'identity':cert['identity'], 'certificate_hash':cert['certificate_hash'],
            'previous':cert['previous'], 'verdict':cert['verdict'],
            'evidence':{k:cert['evidence'][k] for k in
                ['start_checkpoint','end_checkpoint','sequence_end','previous_sequence']}}
        for ref in cert['artifacts']:
            contained(root, ref['path'])
            if ref['path'] in artifacts and artifacts[ref['path']] != ref:
                raise ValueError('conflicting global artifact reference')
            artifacts[ref['path']] = ref
    if not set(candidates).issubset(by_id):
        raise ValueError('post-seal candidate has no verified seal')
    by_hash = {c['certificate_hash']:c for c in by_id.values()}
    for cert in by_id.values():
        if cert['previous'] is not None:
            prior = by_hash.get(cert['previous'])
            if prior is None:
                raise ValueError('missing sealed predecessor')
            segments.continuity(prior, cert['identity'], cert['evidence'])
    total = sum(a['bytes'] for a in artifacts.values())
    if total > MAX_BYTES or len(artifacts) > 131072:
        raise ValueError('recovery artifact audit budget exceeded')
    # Every referenced byte, not a rotating quantum or stat-only approximation.
    for ref in artifacts.values():
        segments.verify_artifacts(root, [ref])
    seen = set()
    for cert in segments.published_inventory(root):
        identity = segments.digest(cert['identity'])
        if identity in by_id:
            if cert['certificate_hash'] != by_id[identity]['certificate_hash']:
                raise ValueError('sealed certificate changed during audit')
            seen.add(identity)
    if seen != set(by_id):
        raise ValueError('sealed inventory lost during audit')
    if read(contained(root, 'v2-run-contract.json')) != contract:
        raise ValueError('run contract changed during audit')
    current = states(root, contract)
    for identity, pair in candidates.items():
        if current.get(identity) != pair:
            raise ValueError('candidate worker evidence changed during audit')
    for path in ['terminal-failure.json', 'certification/content-integrity-failure.json']:
        if contained(root, path).exists():
            raise ValueError('acquisition failed during audit')
    recovered = [{'id':identity, 'identity':pair[0]['job']['identity'],
        'worker_state_hash':pair[0]['state_hash'], 'failure_hash':segments.digest(pair[1]),
        'certificate_hash':by_id[identity]['certificate_hash'], 'state':'AUDIT_RECOVERED'}
        for identity, pair in sorted(candidates.items())]
    value = {'schema_version':VERSION, 'state':'VERIFIED', 'run_id':contract['run_id'],
        'contract_hash':contract['contract_hash'], 'acquisition_commit':contract['commit_sha'],
        'verifier_commit':verifier_commit, 'completed_at':stamp(),
        'audit':{'certificates':len(by_id), 'artifacts':len(artifacts), 'bytes':total,
                 'inventory_hash':segments.digest(sorted(c['certificate_hash'] for c in by_id.values())),
                 'mode':'ALL_REFERENCED_BYTES'}, 'recovered':recovered}
    return {**value, 'receipt_hash':segments.digest(value)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output-root', type=Path, required=True)
    parser.add_argument('--verifier-commit', required=True)
    args = parser.parse_args()
    root, output = args.root.resolve(), args.output_root.resolve()
    if root == output or output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError('recovery output must be separate from acquisition')
    try:
        value = audit(root, args.verifier_commit)
        atomic(output/'history'/f"{value['receipt_hash']}.json", value)
    except Exception as error:
        atomic(output/'status.json', {'schema_version':VERSION, 'state':'BLOCKED',
            'completed_at':stamp(), 'reason':type(error).__name__+': '+str(error)[:500], 'recovered':[]})
        raise
    atomic(output/'status.json', value)
    print(json.dumps({'state':value['state'], 'recovered':len(value['recovered']), 'audit':value['audit']}))


if __name__ == '__main__':
    main()
