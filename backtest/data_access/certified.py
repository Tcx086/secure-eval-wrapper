"""Gap-aware native PASS loading, without a CDI or governance prerequisite."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def timestamp_ms(value):
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        raise ValueError('An explicit timezone is required')
    return stamp.value // 1_000_000


def utc(ms):
    return pd.Timestamp(ms, unit='ms', tz='UTC').isoformat()


def segments_for(units, lanes):
    """Intersection for exactly the requested lanes; recovery epochs are boundaries."""
    units = [dict(u, start_ms=max(u['start_ms'], s['start_ms']), end_ms=min(u['end_ms'], s['end_ms']),
                  previous=u['previous'] if s['start_ms'] == u['start_ms'] else None) if 'valid_intervals' in u else u
             for u in units for s in u.get('valid_intervals', [u])
             if max(u['start_ms'], s['start_ms']) < min(u['end_ms'], s['end_ms'])]
    edges = sorted({v[k] for v in units for k in ('start_ms', 'end_ms')})
    result = []
    for start, end in zip(edges, edges[1:]):
        active = [u for u in units if u['start_ms'] <= start and u['end_ms'] >= end]
        if not set(lanes) <= {u['lane'] for u in active}:
            continue
        recovery = any(u['start_ms'] == start and u['previous'] is None for u in active)
        if result and result[-1]['end_ms'] == start and not recovery:
            result[-1]['end_ms'] = end
        else:
            result.append(dict(start_ms=start, end_ms=end))
    return result


@dataclass
class CertifiedData:
    root: Path
    lanes: list[str]
    units: list[dict]
    segments: list[dict]
    coverage: dict

    def book(self, unit, cutoffs):
        from .book import replay_hour
        from .inputs import asof
        return asof(replay_hour(self, unit), cutoffs, freshness=1)

    def rows(self, unit, *, read_end_ms=None, joint=True):
        """One verified hour; joint=False reads its own PASS lane for a batch scan.

        The scanner then intersects each feature's actual dependencies, rather
        than losing all trade rows when an unrelated optional lane is missing.
        """
        tables = []
        if unit.get('data_mode') == 'ALLOW_GAPS':
            from backtest.discovery.data.segment_certification import verify_artifacts
            verify_artifacts(self.root, unit['frozen']['artifacts'])
        for ref in unit['frozen']['artifacts']:
            if ref['role'] != 'data':
                continue
            path = (self.root/ref['path']).resolve()
            if not path.is_relative_to(self.root):
                raise ValueError('Source escapes replica')
            # Recheck immediately before use, including replicas changed after scan.
            if path.stat().st_size != ref['bytes'] or sha256(path) != ref['sha256']:
                raise ValueError(f'Source mutated: {path}')
            # Predicate pushdown prevents a file spanning the split boundary
            # from exposing holdout rows to the research process.
            import pyarrow.dataset as ds
            schema = pq.read_schema(path)
            time_name = 'available_time' if 'available_time' in schema.names else 'observed_time'
            field = ds.field(time_name)
            if time_name == 'available_time' and 'observed_time' in schema.names:
                field = pc.coalesce(field, ds.field('observed_time'))
            end_ms = min(unit['end_ms'], read_end_ms or unit['end_ms'])
            table = ds.dataset(path, format='parquet').to_table(filter=(
                (field >= pd.Timestamp(unit['start_ms'], unit='ms', tz='UTC')) &
                (field < pd.Timestamp(end_ms, unit='ms', tz='UTC'))))
            column = 'available_time' if 'available_time' in table.column_names else 'observed_time'
            times = table[column]
            if column == 'available_time' and 'observed_time' in table.column_names:
                times = pc.coalesce(times, table['observed_time'])
            mask = pa.array([False]*table.num_rows)
            for segment in self.segments if joint else unit.get('valid_intervals', [unit]):
                left, right = max(unit['start_ms'], segment['start_ms']), min(unit['end_ms'], segment['end_ms'])
                if left >= right:
                    continue
                start = pa.scalar(pd.Timestamp(left, unit='ms', tz='UTC'), type=times.type)
                end = pa.scalar(pd.Timestamp(right, unit='ms', tz='UTC'), type=times.type)
                mask = pc.or_(mask, pc.and_(pc.greater_equal(times, start), pc.less(times, end)))
            tables.append(table.filter(mask))
        return pa.concat_tables(tables, promote_options='default') if tables else pa.table({})


def load_certified(lanes, start, end, *, root=None, verifier_source=None, verifier_manifest=None, metadata_only=False,
                   mode='STRICT_NATIVE_PASS'):
    """Return lazy hour rows, contiguous joint segments and exact coverage/exclusions.

    For independent per-instrument studies call once per lane. For a joint trade/L2
    study pass both lanes: only their shared certified coverage is eligible.
    """
    if mode not in ('STRICT_NATIVE_PASS', 'ALLOW_GAPS'):
        raise ValueError('Unknown research data mode: '+str(mode))
    root = Path(root or os.environ['RESEARCH_DATA_ROOT']).resolve()
    start_ms, end_ms = timestamp_ms(start), timestamp_ms(end)
    if start_ms >= end_ms or not lanes or len(set(lanes)) != len(lanes):
        raise ValueError('Invalid lane/range selection')
    source = Path(verifier_source or Path(__file__).resolve().parents[2]).resolve()
    verifier_identity = 'current checkout'
    if verifier_source:
        # Historical contracts are interpreted by their original verifier, never
        # by monkeypatching current certification rules (e.g. 7-day vs 24h runs).
        manifest = json.loads(Path(verifier_manifest).read_bytes())
        for name, ref in manifest['members'].items():
            path = (source/name).resolve()
            if not path.is_relative_to(source) or sha256(path) != ref['sha256']:
                raise ValueError('Historical verifier source hash mismatch: '+name)
        verifier_identity = dict(commit=manifest['commit'], manifest_sha256=sha256(verifier_manifest))
    request = dict(root=str(root), lanes=lanes, start_ms=start_ms, end_ms=end_ms, metadata_only=metadata_only, mode=mode)
    bridge = Path(__file__).with_name('native_scan.py')
    command = 'import sys,runpy;sys.path.insert(0,sys.argv[1]);runpy.run_path(sys.argv[2],run_name="__main__")'
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    process = subprocess.run([sys.executable, '-B', '-c', command, str(source), str(bridge)],
                             input=json.dumps(request), capture_output=True, text=True, env=env)
    if process.returncode:
        raise ValueError('Native read-only verification failed: '+process.stderr[-4000:])
    inventory = json.loads(process.stdout)
    units = sorted(inventory['units'], key=lambda u: (u['start_ms'], u['lane']))
    segments = segments_for(units, lanes)
    per_lane = {}
    exclusions = list(inventory['excluded'])
    for unit in units:
        if 'valid_intervals' not in unit:
            continue
        cursor = unit['start_ms']
        for part in unit['valid_intervals']+[dict(start_ms=unit['end_ms'], end_ms=unit['end_ms'])]:
            if cursor < part['start_ms']:
                exclusions.append(dict(lane=unit['lane'], start_ms=cursor, end_ms=part['start_ms'],
                                       reason='UNOBSERVED_OR_RECOVERY', sources=[r['path'] for r in unit['frozen']['artifacts'] if r['role']=='data']))
            cursor = max(cursor, part['end_ms'])
    for lane in lanes:
        selected = [u for u in units if u['lane'] == lane]
        own_segments = segments_for(selected, [lane])
        # Report also time outside the native manifest, rather than silently omit it.
        known = sorted([(u['start_ms'], u['end_ms']) for u in selected] +
                       [(u['start_ms'], u['end_ms']) for u in exclusions if u['lane'] == lane])
        cursor = start_ms
        for left, right in known + [(end_ms, end_ms)]:
            if cursor < left:
                exclusions.append(dict(lane=lane, start_ms=cursor, end_ms=left, reason='OUTSIDE_NATIVE_MANIFEST'))
            cursor = max(cursor, right)
        observed = sum(s['end_ms']-s['start_ms'] for s in own_segments)
        per_lane[lane] = dict(certified_hours=sum(u['end_ms']-u['start_ms'] for u in selected if u.get('data_mode') != 'ALLOW_GAPS')/3_600_000,
                              observed_hours=observed/3_600_000, missing_data_percentage=100*(1-observed/(end_ms-start_ms)),
                              segments=own_segments, gaps=max(0, len(own_segments)-1),
                              longest_contiguous_hours=max((s['end_ms']-s['start_ms'] for s in own_segments), default=0)/3_600_000)
    observed = sum(s['end_ms']-s['start_ms'] for s in segments)
    strict_segments = segments_for([u for u in units if u.get('data_mode') != 'ALLOW_GAPS'], lanes)
    coverage = dict(classification='EXPLORATORY' if mode == 'ALLOW_GAPS' else 'CERTIFIED', start=utc(start_ms), end=utc(end_ms), mode=mode, per_lane=per_lane, excluded_hours=exclusions,
                    total_observed_duration_seconds=observed/1000, joint_observed_hours=observed/3_600_000,
                    missing_data_percentage=100*(1-observed/(end_ms-start_ms)),
                    usable_observations=sum(u.get('usable_observations', u['frozen'].get('counts', {}).get('persisted', 0)) for u in units),
                    exclusion_details=[dict(lane=u['lane'], **e) for u in units for e in u.get('exclusion_details', [])],
                    verifier_peak_memory_mb=inventory.get('verifier_peak_memory_mb'),
                    joint_certified_hours=sum(s['end_ms']-s['start_ms'] for s in strict_segments)/3_600_000,
                    longest_contiguous_hours=max((s['end_ms']-s['start_ms'] for s in segments), default=0)/3_600_000,
                    gaps=max(0, len(segments)-1), verifier=verifier_identity,
                    **{k: inventory[k] for k in ('run_id', 'source_commit', 'contract_hash', 'contract_hashes', 'cdi_required')})
    return CertifiedData(root, lanes, units, segments, coverage)
