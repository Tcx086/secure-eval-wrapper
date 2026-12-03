"""Read-only projection of the native certified L2 replay, not a second book."""
import json

import pandas as pd

from backtest.discovery.data import segment_certification as native
from backtest.discovery.data.v2_hourly import l2_epoch_seed
from backtest.discovery.data.v2_validation import restore_l2, validate_l2_rows
from backtest.discovery.data.v2_worker import rows


def project(book, available_ms):
    view = book.view(available_ms)
    result = dict(available_time=pd.Timestamp(available_ms, unit='ms', tz='UTC'),
                  trusted=view is not None)
    if view is None:
        return result
    # Native view initializes its ordered price cache. Reading it avoids sorting
    # the full book again at every event; all updates remain native operations.
    for side in ('bids', 'asks'):
        for level in range(1, 11):
            result[f'{side}_p{level}'] = result[f'{side}_q{level}'] = float('nan')
        keys = book._hash_keys[side][:10]
        levels = [book.sides[side][-p if side == 'bids' else p] for p in keys]
        for level, (price, size) in enumerate(levels, 1):
            result[f'{side}_p{level}'], result[f'{side}_q{level}'] = float(price), float(size)
        for depth in (1, 5, 10):
            result[f'{side}_{depth}'] = sum(float(v[1]) for v in levels[:depth]) if len(levels) >= depth else float('nan')
    bid, ask = float(view['best_bid']), float(view['best_ask'])
    bq, aq = result['bids_1'], result['asks_1']
    result.update(bid=bid, ask=ask, mid=(bid+ask)/2, spread=ask-bid,
                  microprice=(ask*bq+bid*aq)/(bq+aq))
    return result


def replay_hour(data, unit, *, read_end_ms=None):
    """Replay one PASS hour; optionally stop before an untouched holdout.

    Seeds are either the verified predecessor's native end state or the exact
    original recovery seed. No index, lock, cursor or certificate is written.
    """
    root, frozen, product = data.root, unit['frozen'], unit['product']
    if unit.get('data_mode') == 'ALLOW_GAPS':
        from .gaps import replay
        native.verify_artifacts(root, frozen['artifacts'])
        native.verify_artifacts(root, unit.get('seed_artifacts', []))
        _, _, _, records, _ = replay(root, unit, read_end_ms=read_end_ms, project=project)
        return pd.DataFrame(records)
    certificate = json.loads((root/unit['certificate_path']).read_bytes())
    native.verify_portable_certificate(root, certificate)
    start = frozen['coverage_start_ms']
    end = min(frozen['coverage_end_ms'], read_end_ms or frozen['coverage_end_ms'])
    if end <= start:
        raise ValueError('Attempt to read a holdout-only hour')
    checkpoint = None
    if certificate['previous']:
        identity = dict(unit['identity'], start_ms=start-3_600_000, end_ms=start)
        path = root/'certification'/native.digest(identity)/'certificate.json'
        previous = json.loads(path.read_bytes())
        native.verify_portable_certificate(root, previous)
        if previous['certificate_hash'] != certificate['previous']:
            raise ValueError('L2 predecessor identity mismatch')
        checkpoint = previous['evidence']['end_state']
    else:
        epoch = certificate['evidence'].get('predecessor_epoch', {})
        recovery = epoch.get('recovery', {}).get('lanes', {}).get(product['instrument'])
        if recovery is None:
            raise ValueError('Certified native L2 recovery seed unavailable')
        seed_window = dict(frozen, coverage_start_ms=recovery['connected_ms'], coverage_end_ms=start)
        checkpoint, proof = l2_epoch_seed(product, lambda: rows(root, seed_window, product), recovery, start)
        if proof != epoch.get('l2_seed'):
            raise ValueError('L2 recovery seed differs from certified evidence')
    coverage_ref = next(a for a in frozen['artifacts'] if a['role'] == 'coverage')
    coverage = json.loads((root/coverage_ref['path']).read_bytes())
    maximum = checkpoint['maximum_available']
    records = [dict(project(restore_l2(checkpoint, product['venue']), maximum), stream_ordinal=checkpoint['frontier'])]
    def observe(row, decision, book):
        nonlocal maximum
        maximum = max(maximum, row.get('available_time') or row['observed_time'])
        records.append(dict(project(book, maximum), stream_ordinal=str(row['stream_ordinal'])))
    result = validate_l2_rows(product, rows(root, dict(frozen, coverage_end_ms=end), product),
                              start_ms=start, end_ms=end, previous=checkpoint,
                              future_witnesses=coverage.get('future_witnesses', ()), observer=observe)
    if end == frozen['coverage_end_ms'] and result['checkpoint'] != certificate['evidence']['end_state']:
        raise ValueError('Native replay end state differs from PASS certificate')
    if end == frozen['coverage_end_ms'] and result['trace_hash'] != certificate['evidence']['replay_identity']:
        raise ValueError('Native replay trace differs from PASS certificate')
    frame = pd.DataFrame(records)
    if (frame['available_time'] >= pd.Timestamp(end, unit='ms', tz='UTC')).any():
        raise ValueError('Native projection crossed the read boundary')
    return frame
