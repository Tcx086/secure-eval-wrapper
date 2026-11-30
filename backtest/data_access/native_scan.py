"""Read-only adapter to the original native verifier, run in an isolated process."""
import json
from pathlib import Path
import sys
import runpy

from backtest.discovery.data import segment_certification as native
from backtest.discovery.data.v2_hourly import verify_barrier
from backtest.discovery.data.v2_run import validate_contract
from backtest.discovery.data.v2_worker import marker_sources, rows


def contracts_for(root, start, end):
    legacy = root/'v2-run-contract.json'
    if legacy.exists():
        value = json.loads(legacy.read_bytes())
        validate_contract(value)
        return [value]
    from backtest.discovery.data.continuous_contract import read_contract
    values = {}
    for path in sorted((root/'run-contracts').glob('*.json')):
        if not path.stem.isdecimal():
            continue
        day = int(path.stem)
        if day+86_400_000 <= start or day >= end:
            continue
        value = json.loads(path.read_bytes())
        if value['start_ms'] < end and value['end_ms'] > start:
            verified = read_contract(root, value['start_ms'])
            values[verified['contract_hash']] = verified
    if not values:
        raise ValueError('No native run contracts overlap the requested range')
    return list(values.values())


def scan(request):
    root = Path(request['root'])
    contracts = contracts_for(root, request['start_ms'], request['end_ms'])
    certificates = {}
    for path in (root/'certification').glob('*/certificate.json'):
        try:
            value = json.loads(path.read_bytes())
            certificates[value['certificate_hash']] = path
        except (ValueError, OSError, KeyError, TypeError):
            continue  # An unrelated lane's broken record is not a study gate.
    units, excluded, gap_frontiers = [], [], {}
    for contract, identity in [(c, i) for c in contracts for i in c['expected_segments']]:
        lane = '/'.join(identity[k] for k in ('venue', 'instrument', 'product'))
        if lane not in request['lanes'] or identity['end_ms'] <= request['start_ms'] or identity['start_ms'] >= request['end_ms']:
            continue
        path = root/'certification'/native.digest(identity)/'certificate.json'
        try:
            if not path.exists():
                raise ValueError('UNCERTIFIED: no native certificate')
            certificate = json.loads(path.read_bytes())
            if certificate['identity'] != identity or certificate['verdict'] != 'PASS':
                raise ValueError('NON_PASS_CERTIFICATE')
            native.verify_portable_certificate(root, certificate)
            frozen = json.loads(path.with_name('freeze.json').read_bytes())
            coverage = json.loads((root/next(a['path'] for a in frozen['artifacts'] if a['role'] == 'coverage')).read_bytes())
            native.verify_artifacts(root, [coverage[k] for k in ('convergence', 'producer_receipt')])
            receipt = json.loads((root/coverage['producer_receipt']['path']).read_bytes())
            verify_barrier(contract, identity, receipt, frozen['coverage_start_ms'], frozen['coverage_end_ms'])
            if certificate['previous']:
                previous = json.loads(certificates[certificate['previous']].read_bytes())
                if native.digest({k: v for k, v in previous.items() if k != 'certificate_hash'}) != previous['certificate_hash']:
                    raise ValueError('PREDECESSOR_HASH_MISMATCH')
                native.continuity(previous, identity, certificate['evidence'])
            product = next(p for p in contract['manifest']['products'] if all(p[k] == identity[k] for k in ('venue', 'instrument', 'product')))
            if identity['capability'] == 'TRADE_TAPE':
                marker_sources(root, frozen)
            # The native reader checks every trade file's schema/producer metadata.
            if not request.get('metadata_only', False):
                reader = rows(root, frozen, product)
                try:
                    next(reader, None)
                finally:
                    reader.close()
            units.append(dict(lane=lane, start_ms=max(request['start_ms'], frozen['coverage_start_ms']),
                              end_ms=min(request['end_ms'], frozen['coverage_end_ms']),
                              certificate_hash=certificate['certificate_hash'], previous=certificate['previous'],
                              identity=identity, frozen=frozen, product=product, certificate_path=str(path.relative_to(root))))
        except (ValueError, OSError, KeyError, StopIteration, TypeError) as error:
            if request.get('mode') == 'ALLOW_GAPS':
                try:
                    gap = runpy.run_path(str(Path(__file__).with_name('gaps.py')))
                    unit = gap['load_hour'](root, contract, identity, request['start_ms'], request['end_ms'], gap_frontiers.get(lane))
                    gap_frontiers[lane] = unit.pop('_continuation')
                    units.append(unit)
                    continue
                except (ValueError, OSError, KeyError, StopIteration, TypeError) as gap_error:
                    error = ValueError(f'{error}; {gap_error}')
            excluded.append(dict(lane=lane, start_ms=max(request['start_ms'], identity['start_ms']),
                                 end_ms=min(request['end_ms'], identity['end_ms']), reason=str(error)))
    peak = runpy.run_path(str(Path(__file__).with_name('resources.py')))['peak_memory_mb']()
    return dict(units=units, excluded=excluded, run_id=contracts[0]['run_id'], source_commit=contracts[0]['commit_sha'],
                verifier_peak_memory_mb=peak,
                contract_hash=contracts[0]['contract_hash'] if len(contracts) == 1 else None,
                contract_hashes=[c['contract_hash'] for c in contracts], cdi_required=False)


if __name__ == '__main__':
    print(json.dumps(scan(json.load(sys.stdin))))
