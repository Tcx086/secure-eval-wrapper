"""Replay captured authoritative smoke facts through raw recovery + rolling landing.

Raw envelopes with no factual rows were already disposed in V1; those cannot be
reconstructed. Their original commit count is retained in the BEFORE audit.
"""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import statistics
import pyarrow.parquet as pq
from backtest.discovery.data.liquidation_landing_v1 import land, committed_rows, verify_marker
from backtest.discovery.data.liquidation_facts_v1 import digest, normalize


def distribution(values):
    values = sorted(values)
    return {'mean': statistics.mean(values) if values else 0,
            'median': statistics.median(values) if values else 0,
            'p95': values[max(0,math.ceil(len(values)*.95)-1)] if values else 0,
            'min': min(values,default=0), 'max': max(values,default=0)}


def shape(root, start, end):
    root = root.resolve()
    items, facts, markers, lanes = [], [], 0, Counter()
    for source in sorted(root.iterdir()):
        if not source.is_dir(): continue
        for path in (source/'commits').glob('*.json'):
            marker = json.loads(path.read_text(encoding='utf-8'))
            verify_marker(source, marker)
            included = False
            for item in marker['files']:
                if item['dataset'] == 'rejections': continue
                rows = [r for batch in pq.ParquetFile(source/item['relative_path']).iter_batches()
                        for r in batch.to_pylist() if start <= r['received_time'] <= end]
                if rows:
                    assert len(rows) == item['row_count'], 'mixed-run file: cannot attribute whole bytes to run'
                    included = True
                    first = rows[0]
                    lane = '|'.join((source.name,first['venue'],item['dataset'],first['instrument']))
                    lanes[lane] += 1
                    items.append(item)
                    facts.extend((source.name,r) for r in rows)
            run_input = any(v['name'].split('-')[0].isdigit() and start <= int(v['name'].split('-')[0]) <= end for v in marker['inputs'])
            markers += int(included or run_input)
    seconds = (end-start)/1000
    return {'rows':len(facts),'files':len(items),'markers':markers,
            'rows_per_file':distribution([i['row_count'] for i in items]),
            'bytes_per_file':distribution([i['byte_size'] for i in items]),
            'files_per_hour_by_source_venue_domain_instrument':{k:v/seconds*3600 for k,v in sorted(lanes.items())},
            'parquet_per_day':len(items)/seconds*86400,'markers_per_day':markers/seconds*86400}, facts


def replay(original, status, output):
    output.mkdir(parents=True,exist_ok=False)
    start,end=status['started_at'],status['observed_at']
    before,facts=shape(original,start,end)
    expected={r['identity_key']:digest(r) for _,r in facts}
    assert len(expected)==len(facts)
    envelopes={}
    for source,row in facts:
        key=(source,row['capture_session'],row['message_ordinal'])
        env=envelopes.setdefault(key,{k:row[k] for k in ('venue','source_channel','source_method','source_cadence_ms',
            'raw_payload','received_time','received_monotonic_ns','capture_session','message_ordinal',
            'request_start_monotonic','response_received_monotonic')})
        if row.get('metadata_json'):
            env.setdefault('instrument_metadata',{})[row['native_instrument']]=json.loads(row['metadata_json'])
    batches=defaultdict(list)
    for (source,_,_),env in envelopes.items():
        assert all(expected[r['identity_key']]==digest(r) for r in normalize(env))
        batches[(env['received_time']//1000*1000,source)].append(env)
    high_files=high_bytes=0
    spool_sizes=defaultdict(dict)
    next_landing=start+60000
    for (at,source),envs in sorted(batches.items()):
        while at>=next_landing:
            for source_root in output.iterdir():
                if source_root.is_dir():
                    land(source_root,source_root/'spool/pending',finalize=False,now_ms=next_landing)
                    spool_sizes[source_root.name]={p.name:p.stat().st_size for p in (source_root/'spool/pending').glob('*.json')}
            next_landing+=60000
        pending=output/source/'spool/pending';pending.mkdir(parents=True,exist_ok=True)
        for offset in range(0,len(envs),256):
            name=f'{at}-{offset}.json'
            data=json.dumps({'schema_version':'liquidation-pressure-spool-v1','envelopes':envs[offset:offset+256]})
            (pending/name).write_text(data,encoding='utf-8')
            spool_sizes[source][name]=len(data.encode())
        high_files=max(high_files,len(spool_sizes[source]));high_bytes=max(high_bytes,sum(spool_sizes[source].values()))
    for source_root in output.iterdir():
        if source_root.is_dir():
            pending=source_root/'spool/pending'
            while list(pending.glob('*.json')): land(source_root,pending)
            # Reopen the durable index/reader and verify no pending input remains.
            assert land(source_root,pending)['factual_acked_rows']==0
    after,observed=shape(output,start,end)
    actual={r['identity_key']:digest(r) for _,r in observed}
    assert expected==actual and len(actual)==len(observed)
    assert high_files<=4096 and high_bytes<=134217728
    ratio=before['files']/after['files']
    assert ratio>=10, ratio
    return {'verdict':'PASS','before':before,'after':after,'file_reduction':ratio,
            'marker_reduction':before['markers']/after['markers'],'exact_row_hash_equality':True,
            'drops':0,'duplicates':0,'spool_high_water_files_per_source':high_files,
            'spool_high_water_bytes_per_source':high_bytes,
            'limitation':'Replay reconstructs all factual source messages; discarded zero-fact messages are unavailable. BEFORE includes their markers.'}


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--original',type=Path,required=True);p.add_argument('--status',type=Path,required=True)
    p.add_argument('--replay-root',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=replay(a.original,json.loads(a.status.read_text(encoding='utf-8')),a.replay_root)
    a.output.write_text(json.dumps(result,indent=2),encoding='utf-8');print(json.dumps(result))
