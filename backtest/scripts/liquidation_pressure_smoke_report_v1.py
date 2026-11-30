"""Read-only smoke audit: verified commit markers and factual rows, never status counters alone."""
from __future__ import annotations
import argparse
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

import pyarrow.parquet as pq
from backtest.discovery.data.liquidation_landing_v1 import verify_marker, verify_disposition


def report(root: Path, status: dict):
    root = root.resolve()
    start, end = status['started_at'], status['observed_at']
    freshness_at = status.get('acquisition_ended_at', end)
    counts = Counter(); instruments = Counter(); oi = defaultdict(list); partial = Counter()
    rows = files = disk = markers = retained_rows = index_bytes = 0
    receipts = receipt_bytes = 0
    identities = set()
    duplicate_rows = 0
    state_fields = {}
    file_rows, file_bytes = [], []
    for source in status['sources']:
        source_root = root/source
        index_path = source_root/'identity-index.sqlite'
        if index_path.exists():
            index_bytes += index_path.stat().st_size
        for receipt_file in (source_root/'receipts').glob('*.json'):
            receipt = json.loads(receipt_file.read_text(encoding='utf-8'))
            verify_disposition(source_root, receipt)
            if any(v['name'].split('-')[0].isdigit() and start <= int(v['name'].split('-')[0]) <= end
                   for v in receipt['inputs']):
                receipts += 1
                receipt_bytes += receipt_file.stat().st_size + sum(f['byte_size'] for f in receipt.get('rejection_files', []))
        for marker_file in (source_root/'commits').glob('*.json'):
            marker = json.loads(marker_file.read_text(encoding='utf-8'))
            verify_marker(source_root,marker)
            included = False
            for item in marker['files']:
                if item['dataset'] == 'rejections':
                    continue
                retained_rows += item['row_count']
                file_included = False
                for batch in pq.ParquetFile(source_root/item['relative_path']).iter_batches(batch_size=1024):
                    for row in batch.to_pylist():
                        if not start <= row['received_time'] <= end:
                            continue
                        rows += 1
                        if rows > 500000:
                            raise ValueError('smoke audit budget exceeded')
                        included = file_included = True
                        if row['identity_key'] in identities:
                            duplicate_rows += 1
                        identities.add(row['identity_key'])
                        counts[(row['venue'],row['schema_version'])] += 1
                        instruments[(row['venue'],row['instrument'],row['schema_version'])] += 1
                        if row['normalization_status'] != 'NORMALIZED':
                            partial[(row['venue'],row['normalization_reason'])] += 1
                        if row['schema_version'] == 'DerivativeStateFactV1':
                            for field in ('mark_price','index_price','funding_rate','premium_or_basis'):
                                if row.get(field) is not None:
                                    key = '|'.join((row['venue'],row['instrument'],field))
                                    value = state_fields.setdefault(key, {'observations':0,'last_received_time':0})
                                    value['observations'] += 1
                                    value['last_received_time'] = max(value['last_received_time'],row['received_time'])
                        if row.get('open_interest_native') is not None:
                            oi[(row['venue'],row['instrument'])].append((row['received_time'],row['open_interest_event_time'],row['source_cadence_ms'],row['open_interest_native']))
                if file_included:
                    files += 1; disk += item['byte_size']
                    file_rows.append(item['row_count']); file_bytes.append(item['byte_size'])
            # Empty in-scope batches still create durable commit markers. Attribute them
            # by the collector's received-time filename, not only by output fact rows.
            run_input = any(v['name'].split('-')[0].isdigit() and
                            start <= int(v['name'].split('-')[0]) <= end for v in marker['inputs'])
            if included or run_input:
                markers += 1; disk += marker_file.stat().st_size
    oi_report = {}
    for lane, values in sorted(oi.items()):
        values.sort()
        intervals = [b[0]-a[0] for a,b in zip(values,values[1:])]
        native_times = sorted({v[1] for v in values})
        native_intervals = [b-a for a,b in zip(native_times,native_times[1:])]
        oi_report['|'.join(lane)] = {'observations':len(values),'distinct_exchange_times':len(native_times),
            'distinct_values':len({v[3] for v in values}),'declared_source_cadence_ms':sorted({v[2] for v in values}),
            'observed_receive_interval_median_ms':statistics.median(intervals) if intervals else None,
            'observed_receive_interval_max_ms':max(intervals,default=None),
            'native_update_interval_median_ms':statistics.median(native_intervals) if native_intervals else None,
            'last_received_age_ms':freshness_at-values[-1][0],'last_exchange_age_ms':freshness_at-values[-1][1]}
    failures = []
    if freshness_at-start < 1800000: failures.append('DURATION_LESS_THAN_30M')
    if (root/'owner.json').exists(): failures.append('PROCESS_STILL_OWNS_ROOT')
    for name,s in status['sources'].items():
        if s['state'] not in ('LIVE','POLLING') or not s['subscription_confirmed']: failures.append(name+':NOT_LIVE')
        for key in ('normalization_rejections','backpressure_rejections','queue_rows','spool_pending_rows','spool_pending_bytes'):
            if s[key]: failures.append(name+':'+key)
        if s['terminal_reason']: failures.append(name+':TERMINAL')
    for venue in ('binance','okx','bybit'):
        for instrument in ('BTCUSDT','ETHUSDT'):
            lane = oi_report.get(venue+'|'+instrument)
            if not lane or lane['distinct_exchange_times'] < 2 or lane['last_received_age_ms'] > 30000:
                failures.append(venue+'|'+instrument+':OI_NOT_LIVE')
    for venue in ('binance','bybit'):
        for instrument in ('BTCUSDT','ETHUSDT'):
            for field in ('mark_price','index_price'):
                if '|'.join((venue,instrument,field)) not in state_fields:
                    failures.append('|'.join((venue,instrument,field))+':STATE_NOT_OBSERVED')
    if duplicate_rows: failures.append('DUPLICATE_OBSERVATIONS')
    seconds = (end-start)/1000
    from backtest.scripts.liquidation_file_shape_v1 import distribution
    return {'rows_per_file':distribution(file_rows), 'bytes_per_file':distribution(file_bytes),
            'schema_version':'liquidation-pressure-smoke-report-v1','verdict':'FAIL' if failures else 'PASS',
            'failures':failures,'started_at':start,'ended_at':end,'elapsed_seconds':seconds,
            'freshness_reference_time':freshness_at,'finalization_duration_ms':end-freshness_at,
            'acquisition_seconds':(freshness_at-start)/1000,
            'liquidation_events_by_venue':{v:counts[(v,'LiquidationFactV1')] for v in ('binance','okx','bybit')},
            'counts_by_lane':{'|'.join(k):v for k,v in sorted(instruments.items())}, 'oi':oi_report,
            'derivative_state_fields':state_fields,
            'partial_facts':{'|'.join(k):v for k,v in partial.items()},'duplicate_rows':duplicate_rows,
            'verified_rows':rows,'verified_parquet_files':files,'verified_commit_markers':markers,
            'transport_receipts':receipts,'transport_receipt_and_rejection_bytes':receipt_bytes,
            'parquet_and_marker_bytes':disk,'rebuildable_index_bytes_at_audit':index_bytes,
            'retained_rows_at_audit':retained_rows,'max_heartbeat_delay_ms':status['max_heartbeat_delay_ms'],
            'max_drain_turn_ms':max(s['max_drain_turn_ms'] for s in status['sources'].values()),
            'node_end_rss_bytes':status['rss_bytes'],
            'resource_projection':{'rows_per_day_at_observed_rate':round(rows/seconds*86400),
                'parquet_files_per_day_at_observed_rate':round(files/seconds*86400),
                'markers_per_day_at_observed_rate':round(markers/seconds*86400),
                'transport_receipts_per_day_at_observed_rate':round(receipts/seconds*86400),
                'parquet_marker_bytes_per_day_at_observed_rate':round(disk/seconds*86400),
                'estimated_index_bytes_per_day_at_observed_rate':round(index_bytes/max(1,retained_rows)*rows/seconds*86400),
                'workers':'1 Node collector; at most 1 concurrent owned Python landing child',
                'binance_oi_requests_per_second':0.4,'metadata_requests':'one OKX instrument request per start'},
            'sources':status['sources']}


if __name__ == '__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--status',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args(); result=report(a.root,json.loads(a.status.read_text(encoding='utf-8-sig')))
    a.output.parent.mkdir(parents=True,exist_ok=True)
    a.output.write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({k:result[k] for k in ('verdict','failures','elapsed_seconds','verified_rows','liquidation_events_by_venue','resource_projection')}))
