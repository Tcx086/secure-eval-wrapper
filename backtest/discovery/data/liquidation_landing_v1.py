"""Bounded spool -> verified Parquet -> immutable marker -> ACK, isolated from core landing."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from backtest.discovery.data.l2_persistence import _atomic_json, _fsync_directory, _sha256_file, _verify_file, _verify_table, _within
from backtest.discovery.data.liquidation_facts_v1 import SCHEMAS, digest, normalize


def verify_marker(root, marker):
    if marker.get('schema_version') != 'liquidation-pressure-commit-v1':
        raise ValueError('invalid commit marker')
    for item in marker['files']:
        _verify_file(_within(root, item['relative_path']), item)


def rebuild_index(root, db, identity_digest=digest):
    # Rebuildable disk index; stream marker names and index only newly committed parts.
    db.execute('CREATE TABLE IF NOT EXISTS identities (id TEXT PRIMARY KEY, hash TEXT NOT NULL, marker TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS indexed_commits (name TEXT PRIMARY KEY)')
    (root / 'commits').mkdir(parents=True, exist_ok=True)
    for entry in os.scandir(root / 'commits'):
        if not entry.name.endswith('.json'):
            continue
        path = Path(entry.path)
        if db.execute('SELECT 1 FROM indexed_commits WHERE name=?', (path.name,)).fetchone():
            continue
        marker = json.loads(path.read_text(encoding='utf-8'))
        verify_marker(root, marker)
        for item in marker['files']:
            if item['dataset'] == 'rejections':
                continue
            for batch in pq.ParquetFile(_within(root, item['relative_path'])).iter_batches(batch_size=1024):
                for row in batch.to_pylist():
                    previous = db.execute('SELECT hash FROM identities WHERE id=?', (row['identity_key'],)).fetchone()
                    if previous:
                        raise ValueError('duplicate authoritative observation identity')
                    db.execute('INSERT INTO identities VALUES (?,?,?)', (row['identity_key'], identity_digest(row), path.name))
        db.execute('INSERT INTO indexed_commits VALUES (?)', (path.name,))
        db.commit()


# ponytail: re-normalize the bounded window each check; use a persistent worker only if measured CPU warrants it.
ROLL_ROWS = 8192
ROLL_BYTES = 16 * 1024 * 1024
ROLL_AGE_MS = 30 * 60 * 1000
MAX_INPUT_FILES = 4096
MAX_INPUT_BYTES = 32 * 1024 * 1024
MAX_NORMALIZED_ROWS = 16384
MAX_NORMALIZED_BYTES = 64 * 1024 * 1024


def verify_disposition(root, record):
    if record.get('schema_version') == 'liquidation-pressure-commit-v1':
        verify_marker(root, record)
    elif record.get('schema_version') != 'liquidation-pressure-transport-receipt-v1':
        raise ValueError('invalid transport disposition')
    for item in record.get('rejection_files', []):
        _verify_file(_within(root, item['relative_path']), item)
    for reference in record.get('referenced_commits', []):
        verify_marker(root, json.loads(_within(root, 'commits/' + reference).read_text(encoding='utf-8')))


def land(root: Path, pending: Path, *, fault=None, finalize=True, now_ms=None,
         max_rows=ROLL_ROWS, max_bytes=ROLL_BYTES, max_age_ms=ROLL_AGE_MS, normalize_fact=normalize, identity_digest=digest):
    """Normalize a bounded rolling window; retain raw recovery inputs until publication.

    A deferred window is reconstructed from the NON_AUTHORITATIVE raw inbox next turn.
    Only commit-marked normalized rows receive factual ACK. Rejections/filtered inputs
    receive a distinct transport disposition, never a factual ACK.
    """
    if not (0 < max_rows <= 8192 and 0 < max_bytes <= ROLL_BYTES and 0 < max_age_ms <= ROLL_AGE_MS):
        raise ValueError('invalid rolling bounds')
    root, pending = root.resolve(), pending.resolve()
    if not pending.is_relative_to(root):
        raise ValueError('spool must be within isolated root')
    root.mkdir(parents=True, exist_ok=True)
    empty = {'rows_written': 0, 'rejections': 0, 'duplicates': 0,
             'factual_acked_rows': 0, 'transport_inputs_disposed': 0}
    names = sorted(pending.glob('*.json'))
    if not names:
        return empty
    if len(names) > MAX_INPUT_FILES:
        raise ValueError('SPOOL_CAPACITY_ON_RECOVERY')
    db = sqlite3.connect(root / 'identity-index.sqlite')
    try:
        rebuild_index(root, db, identity_digest)
        groups, rejections, seen, references, inputs = defaultdict(list), [], {}, set(), []
        normalized_bytes = duplicates = input_bytes = 0
        oldest = None
        trigger = None
        for p in names:
            size = p.stat().st_size
            if size > 4 * 1024 * 1024:
                raise ValueError('oversized spool')
            if inputs and input_bytes + size > MAX_INPUT_BYTES:
                trigger = 'INPUT_BYTE_BOUND'
                break
            doc = json.loads(p.read_text(encoding='utf-8-sig'))
            if (doc.get('schema_version') != 'liquidation-pressure-spool-v1'
                    or not isinstance(doc.get('envelopes'), list) or not 0 < len(doc['envelopes']) <= 256):
                raise ValueError('invalid spool envelope')
            item = {'name': p.name, 'sha256': _sha256_file(p), 'normalized_rows': 0,
                    'rejected_envelopes': 0, 'filtered_envelopes': 0}
            inputs.append(item)
            input_bytes += size
            for env in doc['envelopes']:
                received = env.get('received_time')
                if isinstance(received, int):
                    oldest = received if oldest is None else min(oldest, received)
                try:
                    rows = normalize_fact(env)
                except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as error:
                    rejections.append({'envelope': json.dumps(env, sort_keys=True), 'reason': str(error)[:300]})
                    item['rejected_envelopes'] += 1
                    continue
                item['normalized_rows'] += len(rows)
                item['filtered_envelopes'] += int(not rows)
                for row in rows:
                    key, hashed = row['identity_key'], identity_digest(row)
                    prior = db.execute('SELECT hash,marker FROM identities WHERE id=?', (key,)).fetchone()
                    if key in seen or prior:
                        if (seen.get(key) or prior[0]) != hashed:
                            raise ValueError('observation identity collision')
                        if prior:
                            references.add(prior[1])
                        duplicates += 1
                        continue
                    normalized_bytes += len(json.dumps(row, ensure_ascii=False).encode())
                    if len(seen) >= MAX_NORMALIZED_ROWS or normalized_bytes > MAX_NORMALIZED_BYTES:
                        raise ValueError('NORMALIZED_BATCH_CAPACITY: raw spool retained')
                    seen[key] = hashed
                    hour = datetime.fromtimestamp(row['received_time'] / 1000, timezone.utc).strftime('%Y-%m-%d/%H')
                    groups[(row['schema_version'], row['venue'], row['instrument'], hour)].append(row)
            # Complete a transport batch atomically; hard bounds cover threshold overshoot.
            if rejections or len(seen) >= max_rows or normalized_bytes >= max_bytes:
                trigger = 'REJECTION' if rejections else 'ROWS' if len(seen) >= max_rows else 'BYTES'
                break
        current = int(time.time() * 1000) if now_ms is None else now_ms
        if trigger is None:
            trigger = ('FINALIZE' if finalize else 'MAX_AGE' if oldest is not None and current-oldest >= max_age_ms
                       else 'INPUT_FILE_BOUND' if len(inputs) == MAX_INPUT_FILES else None)
        if trigger is None:
            return empty | {'deferred': True, 'pending_normalized_rows': len(seen),
                            'pending_normalized_bytes': normalized_bytes, 'input_bytes': input_bytes}
        if fault:
            fault('after_normalization')
        batch_id = digest(inputs)
        # Empty, rejected-only and duplicate-only batches are transport receipts, not fact commits.
        factual = bool(seen)
        directory = 'commits' if factual else 'receipts'
        marker_path = root / directory / (batch_id + '.json')
        if marker_path.exists():
            marker = json.loads(marker_path.read_text(encoding='utf-8'))
        else:
            files = []
            landed_instruments = {}
            for (version, venue, instrument, hour), rows in sorted(groups.items()):
                dataset = 'liquidations' if version == 'LiquidationFactV1' else 'derivative_state'
                date, hour_number = hour.split('/')
                relative = f'{dataset}/schema_v1/venue={venue}/instrument={instrument}/date={date}/hour={hour_number}/part-{batch_id[:16]}.parquet'
                files.append(publish(root, relative, rows, SCHEMAS[version], dataset, fault))
                lane = landed_instruments.setdefault(instrument, dict(rows=0, last_received_time=0))
                lane['rows'] += len(rows)
                lane['last_received_time'] = max(lane['last_received_time'], max(r['received_time'] for r in rows))
            rejected_files = []
            if rejections:
                rejected_files.append(publish(root, f'rejections/part-{batch_id[:16]}.parquet', rejections,
                    pa.schema([('envelope', pa.string()), ('reason', pa.string())]), 'rejections', fault))
            marker = {'schema_version': 'liquidation-pressure-commit-v1' if factual else 'liquidation-pressure-transport-receipt-v1',
                      'authority': 'NORMALIZED_FACTS' if factual else 'NON_AUTHORITATIVE_TRANSPORT',
                      'batch_id': batch_id, 'inputs': inputs, 'files': files, 'rejection_files': rejected_files,
                      'rows_written': len(seen), 'rejections': len(rejections), 'duplicates': duplicates,
                      'landed_instruments': landed_instruments,
                      'referenced_commits': sorted(references), 'flush_trigger': trigger,
                      'normalized_bytes': normalized_bytes, 'input_bytes': input_bytes}
            _atomic_json(marker_path, marker)
            if fault:
                fault('after_commit_marker')
        verify_disposition(root, marker)
        if fault:
            fault('before_ack')
        # Transport disposal is separate from factual ACK; rejection evidence is verified first.
        for item in marker['inputs']:
            p = _within(pending, item['name'])
            if p.exists():
                if _sha256_file(p) != item['sha256']:
                    raise ValueError('spool changed before ACK')
                p.unlink()
        _fsync_directory(pending)
        return {k: marker[k] for k in ('rows_written', 'rejections', 'duplicates')} | {
            'transport_inputs_disposed': len(inputs), 'landed_instruments': marker.get('landed_instruments', {}),
            'factual_acked_rows': marker['rows_written'] + marker['duplicates'], 'flush_trigger': trigger}
    finally:
        db.close()


def publish(root, relative, rows, schema, dataset, fault):
    target = _within(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(rows, schema=schema)
    temp = target.with_suffix('.tmp')
    if target.exists():
        _verify_table(target, schema, table)
    else:
        pq.write_table(table, temp, compression='zstd', row_group_size=1024)
        with temp.open('r+b') as f:
            os.fsync(f.fileno())
        _verify_table(temp, schema, table)
        if fault:
            fault('after_temp_file')
        os.replace(temp, target)
        _fsync_directory(target.parent)
    if fault:
        fault('after_parquet_publish')
    return {'relative_path': relative, 'sha256': _sha256_file(target), 'byte_size': target.stat().st_size,
            'row_count': len(rows), 'dataset': dataset}


def committed_rows(root: Path):
    if not (root / 'commits').is_dir():
        return
    for entry in os.scandir(root / 'commits'):
        if not entry.name.endswith('.json'):
            continue
        path = Path(entry.path)
        marker = json.loads(path.read_text(encoding='utf-8'))
        verify_marker(root, marker)
        for item in marker['files']:
            if item['dataset'] != 'rejections':
                for batch in pq.ParquetFile(_within(root, item['relative_path'])).iter_batches(batch_size=1024):
                    yield from batch.to_pylist()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--pending', type=Path, required=True)
    parser.add_argument('--rolling', action='store_true')
    args = parser.parse_args()
    print(json.dumps(land(args.root, args.pending, finalize=not args.rolling)))
