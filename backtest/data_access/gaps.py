"""Read-only recovery of research intervals from existing durable landing evidence."""
import json
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from backtest.discovery.data import l2_persistence as storage
from backtest.discovery.data import segment_certification as native
from backtest.discovery.data.l2_reconstruction import ReplayBook
from backtest.discovery.data.v2_worker import rows
from backtest.discovery.data.v2_validation import l2_checkpoint, restore_l2


def ms(value):
    if isinstance(value, str) and not value.isdecimal():
        stamp = pd.Timestamp(value)
        if stamp.tzinfo is None:
            raise ValueError('Explicit source timezone required')
        return stamp.value//1_000_000
    return storage._millis(value)


def intersect(left, right):
    return [dict(start_ms=max(a['start_ms'], b['start_ms']), end_ms=min(a['end_ms'], b['end_ms']))
            for a in left for b in right if max(a['start_ms'], b['start_ms']) < min(a['end_ms'], b['end_ms'])]


def receipt_intervals(root, contract, product):
    result, refs = [], []
    for path in sorted((root/'producer-receipts').glob('*.json')):
        value = json.loads(path.read_bytes())
        if (value.get('run_id') != contract['run_id'] or
                value.get('producer') != product['venue']+':'+product['capability'] or
                value.get('schema_version') != 'v2-producer-barrier-v2' or
                value.get('durable_barrier') != 'PASS' or not value.get('continuous_live')):
            continue
        recovery = value.get('recovery', {}).get('lanes', {}).get(product['instrument'], {})
        start = max(value.get('live_since_ms', value['through_ms']), recovery.get('ready_ms', value['through_ms']))
        if (not recovery.get('cycle_id') or recovery.get('connected_ms', start+1) > start or
                start >= value['through_ms'] or value['published_ms'] < value['through_ms']):
            continue
        result.append(dict(start_ms=max(contract['start_ms'], start), end_ms=min(contract['end_ms'], value['through_ms']),
                           epoch=recovery['cycle_id']))
        refs.append(native.artifact(root, path.relative_to(root).as_posix(), 'marker'))
    # Later receipts prove the same live epoch, not additional independent time.
    merged = []
    for item in sorted(result, key=lambda x: x['start_ms']):
        if merged and item['start_ms'] < merged[-1]['end_ms'] and item['epoch'] != merged[-1]['epoch']:
            raise ValueError('Conflicting native transport recovery epochs')
        if merged and item['start_ms'] <= merged[-1]['end_ms'] and item['epoch'] == merged[-1]['epoch']:
            merged[-1]['end_ms'] = max(merged[-1]['end_ms'], item['end_ms'])
        else:
            merged.append(item.copy())
    return merged, refs


def sources(root, identity):
    """Select only marker-listed files. Missing replica files stay missing."""
    found, markers = {}, {}
    symbol = identity['instrument'].replace('-USDT-SWAP', 'USDT')
    if identity['capability'] == 'TRADE_TAPE':
        for path in sorted((root/'raw-receipts').glob('*.json')):
            marker = json.loads(path.read_bytes())
            landing = marker.get('landing', {})
            if (marker.get('schema_version') != 'v2-raw-landing-receipt-v1' or
                    landing.get('schema_version') != 'raw-capture-landing-output-v1' or not landing.get('spool_sha256')):
                continue
            for file in landing['files']:
                if (file['observation_kind'] != 'TRADE' or file['venue'] != identity['venue'] or file['symbol'] != symbol or
                        ms(file['max_available_time']) < identity['start_ms'] or ms(file['min_available_time']) >= identity['end_ms']):
                    continue
                relative = marker['dataset_root']+'/'+file['relative_path']
                if relative in found and found[relative] != file:
                    raise ValueError('Conflicting landing descriptors')
                found[relative] = file
                markers[path] = native.artifact(root, path.relative_to(root).as_posix(), 'marker')
    else:
        dataset = root/'l2-data'/identity['run_id']/'parquet'
        active, descriptors = storage._resolve_compaction_lineage(dataset)
        for path in sorted(active):
            file = descriptors[path]
            if file['dataset'] not in ('frames', 'controls') or f'venue={identity["venue"]}/symbol={symbol}/' not in path.as_posix():
                continue
            if not path.exists():
                continue
            from backtest.discovery.data.v2_pipeline import overlaps
            if overlaps(path, identity['start_ms'], identity['end_ms']):
                found[path.relative_to(root).as_posix()] = file
        # Pin the lineage used for this selection, without creating its disk index.
        for path in [*(dataset/'commits').glob('*.json'), *(dataset/'compaction/commits').glob('*.json')]:
            markers[path] = native.artifact(root, path.relative_to(root).as_posix(), 'marker')
    refs, excluded = [], []
    for relative, file in found.items():
        try:
            path = storage._within(root, relative)
            if not path.is_file():
                raise ValueError('MISSING_COMMITTED_REPLICA_FILE')
            storage._verify_file(path, file)
            if identity['capability'] == 'MBP_L2':
                storage._verify_schema(pq.ParquetFile(path), storage.FRAME_SCHEMA if file['dataset'] == 'frames' else storage.CONTROL_SCHEMA)
            refs.append(dict(path=relative, sha256=file['sha256'], bytes=file['byte_size'], role='data'))
        except (ValueError, OSError) as error:
            excluded.append(dict(source=relative, reason=str(error),
                                 start_ms=ms(file['min_available_time']) if 'min_available_time' in file else identity['start_ms'],
                                 end_ms=ms(file['max_available_time'])+1 if 'max_available_time' in file else identity['end_ms']))
    return refs+list(markers.values()), excluded


def trade_intervals(root, unit):
    from backtest.discovery.data.schema import table_to_observations, observation_arrow_schema
    times, rejected, previous = [], [], unit.get('trade_frontier')
    for row in rows(root, unit['frozen'], unit['product']):
        stamp = ms(row['available_time'])
        try:
            observation, = table_to_observations(pa.Table.from_pylist([row], schema=observation_arrow_schema()))
            key = row['source_event_key']
            if (row['venue'].lower() != unit['identity']['venue'] or row['instrument_id'] != unit['identity']['instrument'] or
                    row['observation_kind'] != 'TRADE' or row['market_type'] != 'PERPETUAL' or
                    row['timing_provenance'] != 'OBSERVED_LIVE' or not row['latency_sensitive_eligible'] or
                    not key or not key.isdecimal() or (previous is not None and int(key) <= previous) or
                    observation.payload.aggressor_side not in ('BUY', 'SELL') or row['received_time'] > row['available_time']):
                raise ValueError('INVALID_TRADE_IDENTITY_OR_OBSERVATION')
            previous = int(key)
            times.append(stamp)
        except (ValueError, TypeError, KeyError) as error:
            rejected.append(dict(start_ms=stamp, end_ms=stamp+1, reason=str(error)))
    # A verified landing file plus live transport receipt covers quiet periods;
    # absent files do not. Do not infer exchange completeness from numeric IDs.
    good = []
    for ref in unit['frozen']['artifacts']:
        if ref['role'] != 'data':
            continue
        parquet = pq.ParquetFile(root/ref['path'])
        bounds = [g.column(j).statistics for i in range(parquet.metadata.num_row_groups)
                  for g in [parquet.metadata.row_group(i)] for j in range(g.num_columns)
                  if g.column(j).path_in_schema == 'available_time']
        if not bounds or any(s is None or not s.has_min_max for s in bounds):
            raise ValueError('Missing committed time statistics')
        good.append(dict(start_ms=max(unit['start_ms'], min(ms(s.min) for s in bounds)),
                         end_ms=min(unit['end_ms'], max(ms(s.max) for s in bounds)+1)))
    merged = []
    for part in sorted(good, key=lambda x: x['start_ms']):
        if merged and part['start_ms'] <= merged[-1]['end_ms']:
            merged[-1]['end_ms'] = max(merged[-1]['end_ms'], part['end_ms'])
        else:
            merged.append(part)
    good = merged
    # Remove the entire timestamp on any invalid row; no rolling window can bridge it.
    for bad in rejected:
        good = [piece for part in good for piece in (
            dict(start_ms=part['start_ms'], end_ms=min(part['end_ms'], bad['start_ms'])),
            dict(start_ms=max(part['start_ms'], bad['end_ms']), end_ms=part['end_ms'])) if piece['start_ms'] < piece['end_ms']]
    return good, rejected, times, previous


def replay(root, unit, *, read_end_ms=None, project=None):
    """Use the native book kernel; an ordinal/cycle break requires a fresh snapshot."""
    seed = unit.get('start_state')
    book = restore_l2(seed, unit['product']['venue']) if seed else ReplayBook(unit['product']['venue'])
    previous = int(seed['frontier']) if seed else None
    cycle = book.latest['cycle_id'] if book.latest else None
    maximum = seed['maximum_available'] if seed else -1
    good, rejected, records, count = [], [], [], 0
    live = book.trust == 'LIVE' and unit['start_ms']-maximum <= 1000
    if live:
        good.append(dict(start_ms=unit['start_ms'], end_ms=unit['start_ms']))
        if project:
            records.append(dict(project(book, maximum), stream_ordinal=str(previous)))
    frozen = dict(unit['frozen'], coverage_end_ms=min(unit['end_ms'], read_end_ms or unit['end_ms']))
    for raw in rows(root, frozen, unit['product']):
        schema = storage.FRAME_SCHEMA if raw['schema_version'] == 'exact-l2-frame-v1' else storage.CONTROL_SCHEMA
        row = {f.name: ms(raw[f.name]) if pa.types.is_timestamp(f.type) and raw[f.name] is not None
               else str(raw[f.name]) if pa.types.is_integer(f.type) and raw[f.name] is not None else raw[f.name] for f in schema}
        stamp = row.get('available_time', row.get('observed_time'))
        prior_maximum = maximum
        maximum = max(maximum, stamp)
        current = int(row['stream_ordinal'])
        regression = previous is not None and current <= previous
        boundary = previous is not None and (current != previous+1 or row['cycle_id'] != cycle or stamp-prior_maximum > 1000
                                             or (row['event_type'] == 'snapshot' and book.trust == 'LIVE'))
        if boundary:
            book = ReplayBook(unit['product']['venue'])
            live = False
            if maximum <= unit['start_ms']:
                unit['previous'] = None
        previous, cycle = current, row['cycle_id']
        try:
            if regression:
                raise ValueError('L2_DUPLICATE_OR_REGRESSING_ORDINAL')
            storage._validate_records([row], [])
            if row['venue'] != unit['identity']['venue'] or row['venue_symbol'] != unit['identity']['instrument']:
                raise ValueError('L2_SOURCE_IDENTITY_MISMATCH')
            decision = book.step(row)
            if not decision['accepted'] or book.trust != 'LIVE':
                raise ValueError(decision['reason'] or 'L2_SNAPSHOT_RECOVERY_REQUIRED')
            if not live or not good or maximum-good[-1]['end_ms'] >= 1000:
                good.append(dict(start_ms=maximum, end_ms=maximum+1))
            else:
                good[-1]['end_ms'] = maximum+1
            count += 1
            live = True
        except (ValueError, KeyError, TypeError) as error:
            if book.trust == 'LIVE':
                book.disconnect()
            rejected.append(dict(start_ms=maximum, end_ms=maximum+1, reason=str(error)))
            # The next LIVE decision starts a distinct interval, even at equal time.
            if good and good[-1]['end_ms'] > maximum:
                good[-1]['end_ms'] = maximum
            live = False
        if project:
            records.append(dict(project(book, maximum), stream_ordinal=str(current)))
    if live and frozen['coverage_end_ms']-maximum <= 1000:
        good[-1]['end_ms'] = frozen['coverage_end_ms']
    checkpoint = l2_checkpoint(book, previous or 0, maximum)
    return [s for s in good if s['start_ms'] < s['end_ms']], rejected, count, records, checkpoint


def load_hour(root, contract, identity, start, end, prior=None):
    product = next(p for p in contract['manifest']['products'] if all(p[k] == identity[k] for k in ('venue', 'instrument', 'product')))
    if identity['capability'] not in ('TRADE_TAPE', 'MBP_L2'):
        raise ValueError('ALLOW_GAPS supports Trade/L2; other sources retain strict admission')
    refs, errors = sources(root, identity)
    transport, receipt_refs = receipt_intervals(root, contract, product)
    refs += receipt_refs
    if not any(r['role'] == 'data' for r in refs):
        raise ValueError('NO_VERIFIED_COMMITTED_FILES')
    frozen = dict(identity=identity, artifacts=refs, coverage_start_ms=max(start, identity['start_ms']),
                  coverage_end_ms=min(end, identity['end_ms']))
    unit = dict(lane='/'.join(identity[k] for k in ('venue', 'instrument', 'product')), identity=identity,
                start_ms=frozen['coverage_start_ms'], end_ms=frozen['coverage_end_ms'], product=product,
                frozen=frozen, previous=None, certificate_hash=None, data_mode='ALLOW_GAPS')
    adjacent = prior and prior['end_ms'] == unit['start_ms'] and prior['valid_end_ms'] == unit['start_ms']
    if identity['capability'] == 'TRADE_TAPE':
        if prior:
            unit['trade_frontier'] = prior.get('trade_frontier')
        good, rejected, times, frontier = trade_intervals(root, unit)
        good = intersect(good, transport)
        for bad in errors:
            good = [piece for part in good for piece in (
                dict(start_ms=part['start_ms'], end_ms=min(part['end_ms'], bad['start_ms'])),
                dict(start_ms=max(part['start_ms'], bad['end_ms']), end_ms=part['end_ms'])) if piece['start_ms'] < piece['end_ms']]
        count = sum(any(s['start_ms'] <= t < s['end_ms'] for s in good) for t in times)
        first_epoch = next((s['epoch'] for s in transport if s['start_ms'] <= unit['start_ms'] < s['end_ms']), None)
        last_epoch = next((s['epoch'] for s in transport if s['start_ms'] < unit['end_ms'] <= s['end_ms']), None)
        data_hashes = [r['sha256'] for r in refs if r['role'] == 'data']
        # A shared verified file straddles the boundary; separate files alone
        # cannot prove that no replica batch is missing between them.
        if adjacent and first_epoch == prior.get('epoch') and set(data_hashes).intersection(prior.get('data_hashes', [])):
            unit['previous'] = prior['input_id']
        continuation = dict(epoch=last_epoch, data_hashes=data_hashes, trade_frontier=frontier)
    else:
        if adjacent and prior.get('end_state'):
            unit['start_state'] = prior['end_state']
            unit['seed_artifacts'] = prior['artifacts']
            unit['previous'] = prior['input_id']
        good, rejected, count, _, checkpoint = replay(root, unit)
        continuation = dict(end_state=checkpoint, artifacts=list({r['path']: r for r in refs+unit.get('seed_artifacts', [])}.values()))
    if not good:
        raise ValueError('NO_VALID_OBSERVED_INTERVALS: '+str(errors[:3])+str(rejected[:3]))
    unit.update(valid_intervals=good, usable_observations=count, exclusion_details=errors+rejected)
    unit['input_id'] = native.digest(dict(identity=identity, artifacts=refs, valid_intervals=good, mode='ALLOW_GAPS',
                                         start_state_hash=unit.get('start_state', {}).get('artifact_hash'), previous=unit['previous']))
    unit['_continuation'] = dict(continuation, end_ms=unit['end_ms'], valid_end_ms=good[-1]['end_ms'], input_id=unit['input_id'])
    return unit
