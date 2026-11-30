"""Supplementary funding facts; native Collector certificates have no authority here."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .l2_persistence import _atomic_json, _compaction_lock, _fsync_directory, _sha256_file, _verify_file, _within
from .liquidation_landing_v1 import publish
from .node_role import require_factual_write

VERSION = 'supplementary-funding-v1'
LIVE = 'LIVE_FUNDING_OBSERVATION'
REALIZED = 'REALIZED_FUNDING_SETTLEMENT'
INSTRUMENTS = {'binance': ('BTCUSDT', 'ETHUSDT'), 'okx': ('BTC-USDT-SWAP', 'ETH-USDT-SWAP'),
               'hyperliquid': ('BTC', 'ETH')}
HISTORY = {'binance': 'https://fapi.binance.com/fapi/v1/fundingRate',
           'okx': 'https://www.okx.com/api/v5/public/funding-rate-history',
           'hyperliquid': 'https://api.hyperliquid.xyz/info#fundingHistory'}
CHANNELS = {'binance': 'markPrice', 'okx': 'funding-rate', 'hyperliquid': 'info/metaAndAssetCtxs'}


def hashed(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def epoch(value, *, optional=False):
    if optional and value in (None, ''):
        return None
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 < value < 253402300800000:
        raise ValueError('invalid epoch milliseconds')
    return value


def decimal(value):
    import re
    if not isinstance(value, str) or not re.fullmatch(r'-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?', value) or len(value) > 128:
        raise ValueError('funding rate must be an original decimal string')
    return value


def normalize(env):
    venue, channel = env['venue'], env['source_channel']
    if venue not in INSTRUMENTS or env['source_method'] not in ('WS', 'REST_POLL', 'REST_BACKFILL'):
        raise ValueError('unsupported funding source')
    received = epoch(env['received_time'])
    raw = env['raw_payload']
    if not isinstance(raw, str) or len(raw.encode()) > 1024 * 1024:
        raise ValueError('raw evidence exceeds bound')
    payload = json.loads(raw)
    history = env['source_method'] == 'REST_BACKFILL'
    if not history and env['source_method'] != ('REST_POLL' if venue == 'hyperliquid' else 'WS'):
        raise ValueError('funding transport identity mismatch')
    if channel != (HISTORY[venue] if history else CHANNELS[venue]):
        raise ValueError('source identity mismatch')
    if history:
        request = env['request']
        start, end = epoch(request['start_ms']), epoch(request['end_ms'])
        if start > end or epoch(request['started_ms']) > received:
            raise ValueError('invalid retrieval provenance')
    if venue == 'binance':
        items = payload if history else [payload.get('data', payload)]
    elif venue == 'okx':
        if history and payload.get('code') != '0':
            raise ValueError('OKX funding API failure')
        if not history and payload.get('arg', {}).get('channel') != 'funding-rate':
            raise ValueError('wrong OKX channel')
        items = payload['data']
    elif history:
        items = payload
    else:
        if not isinstance(payload, list) or len(payload) != 2 or len(payload[0]['universe']) != len(payload[1]):
            raise ValueError('invalid Hyperliquid asset contexts')
        items = [dict(context, coin=asset['name']) for asset, context in zip(payload[0]['universe'], payload[1])
                 if asset['name'] in INSTRUMENTS[venue]]
        if sorted(item['coin'] for item in items) != ['BTC', 'ETH']:
            raise ValueError('missing or duplicated Hyperliquid markets')
    if not isinstance(items, list) or len(items) > 1000:
        raise ValueError('funding response exceeds row bound')
    rows = []
    for item in items:
        instrument = item.get({'binance': 'symbol' if history else 's', 'okx': 'instId', 'hyperliquid': 'coin'}[venue])
        if instrument not in INSTRUMENTS[venue] or history and instrument != env['request']['instrument']:
            raise ValueError('unexpected native funding instrument')
        if venue == 'binance' and not history and (item.get('e') != 'markPriceUpdate' or item.get('st', 1) != 1):
            raise ValueError('not a USD-M mark-price update')
        if venue == 'okx' and (item.get('instType', 'SWAP') != 'SWAP' or
                              not history and payload['arg'].get('instId') != instrument):
            raise ValueError('OKX funding instrument mismatch')
        rate_field = ('realizedRate' if history else 'fundingRate') if venue == 'okx' else (
            'fundingRate' if history else 'r' if venue == 'binance' else 'funding')
        rate = decimal(item[rate_field])
        settlement = epoch(item.get('fundingTime' if venue != 'hyperliquid' else 'time') if history else
                           item.get('T' if venue == 'binance' else 'fundingTime'), optional=not history)
        event = epoch(item.get('E' if venue == 'binance' else 'ts'), optional=True) if not history else None
        next_time = epoch(item.get('nextFundingTime'), optional=True) if venue == 'okx' and not history else None
        interval = next_time - settlement if next_time is not None and settlement is not None else None
        if interval is not None and interval <= 0:
            raise ValueError('invalid funding interval')
        # Hyperliquid documents hourly payments; no Binance/OKX historical schedule is invented.
        if venue == 'hyperliquid':
            interval = 3_600_000
        kind = REALIZED if history else LIVE
        if history and (settlement > received or not start <= settlement <= end):
            raise ValueError('settlement outside retrieved completed window')
        native = [venue, channel, instrument, kind, settlement if history else event or
                  f"{env['capture_session']}:{env['message_ordinal']}", item.get('rateType')]
        native_key = hashed(native)
        row = dict(dataset_version=VERSION, venue=venue, instrument=instrument, observation_type=kind,
                   rate=rate, settlement_time_ms=settlement, next_settlement_time_ms=next_time,
                   funding_interval_ms=interval, interval_basis='VENUE_DOCUMENTATION' if venue == 'hyperliquid' else
                   'SOURCE_NEXT_TIME_DIFFERENCE' if interval else 'UNKNOWN', exchange_event_time_ms=event,
                   received_time_ms=received, available_time_ms=max(received, event or 0),
                   availability_basis='RETRIEVAL_RECEIVE' if history else 'COLLECTOR_RECEIVE',
                   publication_time_ms=None, source_channel=channel, source_method=env['source_method'],
                   native_key=native_key, observation_id=hashed([native_key, item]),
                   raw_sha256=hashlib.sha256(raw.encode()).hexdigest(), native_json=json.dumps(item, sort_keys=True),
                   metadata_json=json.dumps({k: v for k, v in item.items() if k not in ('r', 'funding', 'fundingRate')}, sort_keys=True))
        rows.append(row)
    return rows


def fact_schema():
    numeric = {'settlement_time_ms', 'next_settlement_time_ms', 'funding_interval_ms', 'exchange_event_time_ms',
               'received_time_ms', 'available_time_ms', 'publication_time_ms'}
    fields = ('dataset_version venue instrument observation_type rate settlement_time_ms next_settlement_time_ms '
              'funding_interval_ms interval_basis exchange_event_time_ms received_time_ms available_time_ms '
              'availability_basis publication_time_ms source_channel source_method native_key observation_id '
              'raw_sha256 native_json metadata_json').split()
    return pa.schema([(field, pa.int64() if field in numeric else pa.string()) for field in fields])


def verify_marker(root, marker):
    if marker.get('dataset_version') != VERSION or marker.get('schema_version') != 'funding-commit-v1':
        raise ValueError('invalid supplementary funding marker')
    content = {k: v for k, v in marker.items() if k != 'marker_hash'}
    if marker.get('marker_hash') != hashed(content):
        raise ValueError('funding marker hash mismatch')
    for item in marker['files']:
        _verify_file(_within(root, item['relative_path']), item)
    for item in marker['evidence']:
        file = _within(root, item['relative_path'])
        if not 0 < item['byte_size'] <= 4 * 1024 * 1024:
            raise ValueError('oversized funding evidence')
        if file.stat().st_size != item['byte_size'] or _sha256_file(file) != item['sha256']:
            raise ValueError('funding evidence integrity failure')


def _markers(root, indexed=None):
    directory = root / 'commits'
    if directory.is_dir():
        for entry in os.scandir(directory):
            if entry.name.endswith('.json'):
                if indexed is not None and indexed.execute('SELECT 1 FROM indexed WHERE name=?', (entry.name,)).fetchone():
                    continue
                if entry.stat().st_size > 1024 * 1024:
                    raise ValueError('oversized funding marker')
                marker = json.loads(Path(entry.path).read_text())
                verify_marker(root, marker)
                yield entry.name, marker


def committed_rows(root: Path, *, as_of_ms=None):
    """Streaming read-only ingress. Duplicate retrievals live in marker evidence, never future as-of rows."""
    root = Path(root)
    if not (root / 'commits').is_dir():
        for venue in INSTRUMENTS:
            if (root / venue / 'commits').is_dir():
                yield from committed_rows(root / venue, as_of_ms=as_of_ms)
        return
    for _, marker in _markers(root):
        for item in marker['files']:
            if item['dataset'] == 'funding':
                for batch in pq.ParquetFile(_within(root, item['relative_path'])).iter_batches(batch_size=512):
                    for row in batch.to_pylist():
                        if as_of_ms is None or row['available_time_ms'] <= as_of_ms:
                            yield row


def land(root: Path, pending: Path, *, fault=None, **_):
    root, pending = root.resolve(), pending.resolve()
    require_factual_write(root)
    if not pending.is_relative_to(root):
        raise ValueError('funding spool must be within isolated root')
    root.mkdir(parents=True, exist_ok=True)
    with _compaction_lock(root, filename='funding-writer.lock'):
        return _land(root, pending, fault)


def _land(root, pending, fault):
    paths = []
    if pending.is_dir():
        for entry in os.scandir(pending):
            if entry.name.endswith('.json'):
                paths.append(Path(entry.path))
                if len(paths) > 4096:
                    raise ValueError('FUNDING_SPOOL_CAPACITY')
    if not paths:
        return dict(rows_written=0, rejections=0, duplicates=0, factual_acked_rows=0, transport_inputs_disposed=0)
    paths = sorted(paths)[:128]
    if any(p.stat().st_size > 4 * 1024 * 1024 for p in paths):
        raise ValueError('oversized funding spool')
    selected, byte_count = [], 0
    for p in paths:
        if selected and byte_count + p.stat().st_size > 16 * 1024 * 1024:
            break
        selected.append(p)
        byte_count += p.stat().st_size
    paths = selected
    inputs = [dict(name=p.name, sha256=_sha256_file(p)) for p in paths]
    batch_id = hashed(inputs)
    target = root / 'commits' / (batch_id + '.json')
    if target.exists():
        marker = json.loads(target.read_text())
    else:
        with closing(sqlite3.connect(root / 'funding-index.sqlite')) as db:
            db.execute('CREATE TABLE IF NOT EXISTS facts (id TEXT PRIMARY KEY, native TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS native_keys ON facts(native)')
            db.execute('CREATE TABLE IF NOT EXISTS indexed (name TEXT PRIMARY KEY)')
            for name, old in _markers(root, db):
                for item in old['files']:
                    if item['dataset'] == 'funding':
                        for batch in pq.ParquetFile(_within(root, item['relative_path'])).iter_batches(batch_size=512):
                            db.executemany('INSERT INTO facts VALUES (?,?)', [(r['observation_id'], r['native_key']) for r in batch.to_pylist()])
                db.execute('INSERT INTO indexed VALUES (?)', (name,))
            db.commit()
            rows, rejected, evidence = [], [], []
            duplicates = conflicts = total_bytes = 0
            for p in paths:
                doc = json.loads(p.read_text(encoding='utf-8-sig'))
                if doc.get('schema_version') not in ('funding-spool-v1', 'liquidation-pressure-spool-v1') or not 0 < len(doc['envelopes']) <= 256:
                    raise ValueError('invalid funding spool')
                relative = f'evidence/{p.name}'
                raw_target = _within(root, relative)
                if raw_target.exists():
                    if json.loads(raw_target.read_text(encoding='utf-8')) != doc:
                        raise ValueError('immutable evidence collision')
                else:
                    # Reuse durable JSON publication; the original raw response string remains exact.
                    _atomic_json(raw_target, doc)
                evidence.append(dict(relative_path=relative, sha256=_sha256_file(raw_target), byte_size=raw_target.stat().st_size))
                for env in doc['envelopes']:
                    try:
                        normalized = normalize(env)
                    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
                        rejected.append(dict(envelope=json.dumps(env, sort_keys=True), reason=str(error)[:300]))
                        continue
                    for row in normalized:
                        if db.execute('SELECT 1 FROM facts WHERE id=?', (row['observation_id'],)).fetchone():
                            duplicates += 1
                            continue
                        conflicts += bool(db.execute('SELECT 1 FROM facts WHERE native=?', (row['native_key'],)).fetchone())
                        db.execute('INSERT INTO facts VALUES (?,?)', (row['observation_id'], row['native_key']))
                        rows.append(row)
                        total_bytes += len(json.dumps(row).encode())
                        if len(rows) > 8192 or total_bytes > 32 * 1024 * 1024:
                            raise ValueError('FUNDING_NORMALIZED_CAPACITY: spool retained')
            files = []
            if rows:
                files.append(publish(root, f'facts/part-{batch_id}.parquet', rows, fact_schema(), 'funding', fault))
            if rejected:
                files.append(publish(root, f'rejections/part-{batch_id}.parquet', rejected,
                                     pa.schema([('envelope', pa.string()), ('reason', pa.string())]), 'rejections', fault))
            landed_instruments = {}
            for row in rows:
                lane = landed_instruments.setdefault(row['instrument'], dict(rows=0, last_received_time=0))
                lane['rows'] += 1
                lane['last_received_time'] = max(lane['last_received_time'], row['received_time_ms'])
            marker = dict(schema_version='funding-commit-v1', dataset_version=VERSION, batch_id=batch_id,
                          inputs=inputs, evidence=evidence, files=files, rows_written=len(rows),
                          duplicates=duplicates, conflicts=conflicts, rejections=len(rejected), landed_instruments=landed_instruments)
            marker['marker_hash'] = hashed(marker)
            if fault:
                fault('before_commit_marker')
            _atomic_json(target, marker)
            # The disk index is a cache. Only immutable markers commit identities.
            db.rollback()
    verify_marker(root, marker)
    if fault:
        fault('before_ack')
    for p, item in zip(paths, inputs):
        if _sha256_file(p) != item['sha256']:
            raise ValueError('funding spool changed before ACK')
        p.unlink()
    _fsync_directory(pending)
    return {k: marker[k] for k in ('rows_written', 'duplicates', 'rejections', 'conflicts')} | dict(
        factual_acked_rows=marker['rows_written'] + marker['duplicates'], transport_inputs_disposed=len(paths),
        marker_path=f'commits/{batch_id}.json', marker_hash=marker['marker_hash'],
        landed_instruments=marker.get('landed_instruments', {}))


def quality(root: Path, start_ms: int, end_ms: int, *, now_ms: int, grace_ms=300_000):
    """Bounded, independently verifiable settlement coverage; unknown schedules stay unknown."""
    if not 0 < end_ms - start_ms <= 93 * 86_400_000 or now_ms < end_ms:
        raise ValueError('quality window must be completed and at most 93 days')
    # Explicit row/window bounds keep quality work independent of the full capture size.
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('CREATE TABLE observations (venue, instrument, kind, settlement INTEGER, next INTEGER, interval INTEGER, available INTEGER, id, native, rate)')
        count = 0
        live_received = {}
        clock_anomalies = 0
        for row in committed_rows(root):
            if row['observation_type'] == LIVE:
                key = (row['venue'], row['instrument'])
                live_received[key] = max(live_received.get(key, 0), row['received_time_ms'])
            clock_anomalies += bool(row['exchange_event_time_ms'] and row['exchange_event_time_ms'] > row['received_time_ms'])
            settlement = row['settlement_time_ms']
            if settlement is not None and start_ms <= settlement <= end_ms:
                count += 1
                if count > 200_000:
                    raise ValueError('FUNDING_QUALITY_CAPACITY: narrow the window')
                db.execute('INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?)',
                           (row['venue'], row['instrument'], row['observation_type'], settlement,
                            row['next_settlement_time_ms'], row['funding_interval_ms'], row['available_time_ms'],
                            row['observation_id'], row['native_key'], row['rate']))
        sources = []
        for venue, instruments in INSTRUMENTS.items():
            for instrument in instruments:
                actual = {r[0] for r in db.execute('SELECT DISTINCT settlement FROM observations WHERE venue=? AND instrument=? AND kind=?', (venue, instrument, REALIZED))}
                expected = {r[0] for r in db.execute('SELECT DISTINCT settlement FROM observations WHERE venue=? AND instrument=? AND kind=?', (venue, instrument, LIVE))}
                if venue == 'hyperliquid':
                    # Native timestamps may include milliseconds after the UTC hour. Preserve them in facts.
                    actual = {t // 3_600_000 * 3_600_000 for t in actual}
                    expected |= set(range((start_ms + 3_599_999) // 3_600_000 * 3_600_000, end_ms + 1, 3_600_000))
                missing = sorted(t for t in expected - actual if t + grace_ms <= now_ms)
                delayed = db.execute('SELECT count(*) FROM observations WHERE venue=? AND instrument=? AND kind=? AND available-settlement>?', (venue, instrument, REALIZED, grace_ms)).fetchone()[0]
                revisions = db.execute('SELECT count(*) FROM (SELECT native FROM observations WHERE venue=? AND instrument=? GROUP BY native HAVING count(DISTINCT id)>1)', (venue, instrument)).fetchone()[0]
                times = sorted(actual)
                sources.append(dict(venue=venue, instrument=instrument, settlements=len(actual), obtained_window_ms=[times[0], times[-1]] if times else None,
                                    missing_settlement_times_ms=missing, schedule_basis='DOCUMENTED_HOURLY' if venue == 'hyperliquid' else 'OBSERVED_LIVE_TARGETS_ONLY',
                                    coverage='GAPS' if missing else 'UNKNOWN' if not expected else 'OBSERVED_TARGETS_PRESENT',
                                    delayed_or_retrospective=delayed, revisions=revisions,
                                    observed_settlement_spacings_ms=sorted({b - a for a, b in zip(times, times[1:])}),
                                    latest_live_received_ms=live_received.get((venue, instrument)),
                                    unverified_window_ms=[start_ms, end_ms] if venue != 'hyperliquid' else None))
    totals = dict(duplicates=0, conflicts=0, rejections=0)
    roots = [root] if (root / 'commits').is_dir() else [root / venue for venue in INSTRUMENTS]
    for dataset_root in roots:
        for _, marker in _markers(dataset_root):
            for key in totals:
                totals[key] += marker[key]
    return dict(schema_version='funding-quality-v1', dataset_version=VERSION, requested_window_ms=[start_ms, end_ms],
                observed_at_ms=now_ms, production_coverage_certified=False, sources=sources,
                exchange_clock_ahead_observations=clock_anomalies, **totals)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--pending', type=Path, required=True)
    parser.add_argument('--rolling', action='store_true')
    args = parser.parse_args()
    print(json.dumps(land(args.root, args.pending)))
