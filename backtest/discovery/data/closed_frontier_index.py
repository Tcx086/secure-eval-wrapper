"""Disposable post-commit receipt projection; immutable files/markers remain authority."""
import argparse
from contextlib import contextmanager, closing
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

VERSION = 'v2-incremental-frontier-v1'
INDEX = 'frontier-index/state.sqlite'

def index_binding(contract):
    """One derived index follows the stable session across daily contracts."""
    scope = contract.get('continuous_session')
    return scope['session_hash'] if scope else contract['contract_hash']


def initial_contract(root):
    from .continuous_contract import read_contract
    from .v2_pipeline import read
    from .v2_run import validate_contract
    if (root/'v2-run-contract.json').exists():
        contract = read(root, 'v2-run-contract.json')
        validate_contract(contract)
        return contract
    session = read(root, 'continuous-session.json')
    return read_contract(root, session['start_ms']//3_600_000*3_600_000)

def encoded(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)

def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()

class FrontierIndex:
    def __init__(self, path, contract_hash=''):
        from .node_role import require_factual_write
        require_factual_write(path)
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path,timeout=0)
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version not in (0, 1) or (version == 0 and self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()):
            self.close()
            raise ValueError('DERIVED_STATE_VERSION_MISMATCH: explicit rebuild required')
        if version == 0:
            self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
              PRAGMA user_version=1;
              CREATE TABLE IF NOT EXISTS events(path TEXT PRIMARY KEY, payload TEXT NOT NULL, hash TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS generations(hour INTEGER PRIMARY KEY, plan_hash TEXT NOT NULL, payload TEXT NOT NULL, hash TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS sealed_products(product TEXT PRIMARY KEY,hour INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS status(key TEXT PRIMARY KEY,value TEXT NOT NULL);
              INSERT OR IGNORE INTO status VALUES ('valid','1');
              INSERT OR IGNORE INTO status VALUES ('fail','0');
              CREATE TRIGGER IF NOT EXISTS edited AFTER UPDATE ON events BEGIN UPDATE status SET value='0' WHERE key='valid'; END;
              CREATE TRIGGER IF NOT EXISTS removed AFTER DELETE ON events BEGIN UPDATE status SET value='0' WHERE key='valid'; END;
              CREATE TRIGGER IF NOT EXISTS generation_edited AFTER UPDATE ON generations BEGIN UPDATE status SET value='0' WHERE key='valid'; END;
              CREATE TRIGGER IF NOT EXISTS generation_removed AFTER DELETE ON generations BEGIN UPDATE status SET value='0' WHERE key='valid'; END;
              CREATE TRIGGER IF NOT EXISTS seal_edited AFTER UPDATE ON sealed_products BEGIN UPDATE status SET value='0' WHERE key='valid'; END;
              CREATE TRIGGER IF NOT EXISTS seal_removed AFTER DELETE ON sealed_products BEGIN UPDATE status SET value='0' WHERE key='valid'; END;''')
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO status VALUES ('contract',?)", (contract_hash,))
        self.contract_hash = contract_hash
        try:
            if {name for name, in self.db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")} != {'edited','removed','generation_edited','generation_removed','seal_edited','seal_removed'}:
                raise ValueError('DERIVED_STATE_INVALID: incomplete schema; explicit rebuild required')
            self.healthy()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    def fail(self):
        with self.db:
            self.db.execute("UPDATE status SET value='1' WHERE key='fail'")

    def healthy(self):
        if self.db.execute('PRAGMA user_version').fetchone()!=(1,) or dict(self.db.execute('SELECT * FROM status')) != {'valid':'1','fail':'0','contract':self.contract_hash}:
            raise ValueError('DERIVED_STATE_INVALID: rebuild from authority; never certify')

    def put(self, path, value, fault_hook=None):
        payload, fingerprint = encoded(value),digest(value)
        start = time.perf_counter()
        try:
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                self.healthy()
                old = self.db.execute('SELECT payload,hash FROM events WHERE path=?',(path,)).fetchone()
                if old and old != (payload,fingerprint):
                    raise ValueError('conflicting derived event')
                if not old:
                    for product in value.get('receipt',{}).get('counts',{}):
                        if self.db.execute('SELECT 1 FROM sealed_products WHERE product=?',(product,)).fetchone():
                            raise ValueError('LATE_FACT_AFTER_BARRIER')
                self.db.execute('INSERT OR IGNORE INTO events VALUES (?,?,?)',(path,payload,fingerprint))
                if fault_hook:
                    fault_hook('frontier_during_update')
        except ValueError:
            self.fail()
            raise
        return time.perf_counter()-start

    def get(self,path):
        row = self.db.execute('SELECT payload,hash FROM events WHERE path=?',(path,)).fetchone()
        if row is None or hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
            raise ValueError('missing or corrupt derived record')
        return json.loads(row[0])

    def generation(self,hour,plan_hash,value,fault_hook=None):
        self.healthy()
        try:
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                old = self.db.execute('SELECT plan_hash,payload,hash FROM generations WHERE hour=?',(hour,)).fetchone()
                new = (plan_hash,encoded(value),digest(value))
                if old and old != new:
                    raise ValueError('sealed generation cannot expand or change')
                self.db.execute('INSERT OR IGNORE INTO generations VALUES (?,?,?,?)',(hour,*new))
                self.db.executemany('INSERT OR IGNORE INTO sealed_products VALUES (?,?)',((key,hour) for key in value['products']))
                if fault_hook:
                    fault_hook('frontier_during_seal')
        except ValueError:
            self.fail()
            raise

def derive(root,relative,role,part_metrics=None, recovery=None):
    from backtest.discovery.data import segment_certification as s,l2_persistence as p
    import pyarrow.parquet as pq
    reference = s.artifact(root,relative,role)
    value = dict(reference=reference)
    if not relative.startswith('l2-receipts/'):
        return value
    receipt = json.loads((root/relative).read_text())
    if receipt['schema_version'] != 'v2-l2-landing-receipt-v1':
        raise ValueError('wrong landing receipt')
    dataset = p._within(root,receipt['dataset'])
    marker_ref = s.artifact(dataset,receipt['marker_relative'],'marker')
    marker = json.loads((dataset/receipt['marker_relative']).read_text())
    if marker['files'] != receipt['landing']['files'] or marker_ref['sha256'] != receipt['landing']['commit_marker_sha256']:
        raise ValueError('receipt/marker disagreement')
    files = []
    for descriptor in marker['files']:
        tick,cpu = time.perf_counter(),time.process_time()
        with (recovery or RetiredOriginals(dataset)).file(descriptor) as file:
            p._verify_file(file,descriptor)  # Additional live check; downstream checks remain.
            meta = p._source_metadata(file,descriptor['dataset'])
            bounds = {}
            with pq.ParquetFile(file) as parquet:
                for field in ('available_time','observed_time','checkpoint_time','exchange_event_time','stream_ordinal','source_stream_ordinal'):
                    if field not in parquet.schema.names:
                        continue
                    column = parquet.schema.names.index(field)
                    stats = [parquet.metadata.row_group(i).column(column).statistics for i in range(parquet.metadata.num_row_groups)]
                    if stats and all(x is not None and x.has_min_max for x in stats):
                        def scalar(x):
                            return x.isoformat() if isinstance(x,datetime) else x
                        bounds[field] = [scalar(min(x.min for x in stats)),scalar(max(x.max for x in stats))]
        files.append(dict(descriptor=descriptor,marker=marker_ref,hour=meta[0],bounds=bounds))
        if part_metrics is not None:
            part_metrics.append(dict(path=descriptor['relative_path'],wall_s=time.perf_counter()-tick,cpu_s=time.process_time()-cpu,verified_bytes=descriptor['byte_size']))
    return dict(reference=reference,receipt=receipt,marker=marker_ref,files=files)

def seal(index,root,plan,*,fault_hook=None):
    from backtest.discovery.data import segment_certification as s,l2_persistence as p,v2_preparation as prep
    from backtest.discovery.data.v2_run import validate_contract
    from backtest.discovery.data.active_part_index import ActivePartIndex
    from contextlib import closing
    index.healthy()
    from .continuous_contract import read_contract, previous_identity
    contract = read_contract(root, plan['hour_start'])
    validate_contract(contract)
    if index.contract_hash != index_binding(contract):
        raise ValueError('frontier contract/session binding mismatch')
    from .v2_pipeline import plan_identities
    identities = plan_identities(contract, plan)
    if (plan.get('frontier_schema')!='v2-closed-input-plan-v1' or not identities or plan['contract_hash'] != contract['contract_hash']
            or sorted(map(s.digest,identities)) != sorted(s.digest(e['identity']) for e in plan['products'])):
        raise ValueError('closed product set mismatch')
    first = datetime.fromtimestamp(plan['hour_start']/1000,timezone.utc).strftime('%Y-%m-%dT%H')
    last = datetime.fromtimestamp((min(plan['hour_start']+s.HOUR_MS,contract['end_ms'])-1)/1000,timezone.utc).strftime('%Y-%m-%dT%H')
    sources,products,inputs,visited = {},{},{},{}
    counts = dict(files_revisited=0,bytes_read=0)
    def verify(base,ref):
        key = (str(base),ref['path'])
        if key not in visited:
            visited[key] = (base,ref)
            counts['files_revisited'] += 1
            counts['bytes_read'] += ref['bytes']
    # Preserve canonical grouping and input insertion order exactly.
    entries = [e for e in plan['products'] if e['identity']['capability']!='MBP_L2' or not e['artifacts']]
    entries += [e for e in plan['products'] if e['identity']['capability']=='MBP_L2' and e['artifacts']]
    dataset = p._within(root,plan['l2_dataset'])
    for entry in entries:
        if len(entry['artifacts'])>prep.MAX_PARTS:
            raise ValueError('closed frontier receipt capacity exceeded')
        identity = entry['identity']; key = s.digest(identity); selected = []; persisted = 0
        if entry.get('producer_receipt'):
            ref = s.artifact(root,entry['producer_receipt'],'coverage')
            counts['files_revisited'] += 1; counts['bytes_read'] += ref['bytes']
            inputs[ref['path']] = ref
        for ref in entry['artifacts']:
            value = index.get(ref['path'])
            expected_role = 'coverage' if identity['capability']=='MBP_L2' else ref['role']
            if value['reference']['role'] != expected_role:
                raise ValueError('derived role mismatch')
            verify(root,value['reference']); inputs[ref['path']] = value['reference']
            if identity['capability'] != 'MBP_L2':
                continue
            receipt = value['receipt']
            if receipt['run_id'] != contract['run_id'] or receipt['dataset'] != plan['l2_dataset']:
                raise ValueError('source identity mismatch')
            persisted += receipt['counts'].get(key,0)
            verify(dataset,value['marker'])
            symbol = identity['instrument'].replace('-USDT-SWAP','USDT')
            for file in value['files']:
                name = file['descriptor']['relative_path']
                if f"/venue={identity['venue']}/symbol={symbol}/" not in name:
                    continue
                if file['hour'] is not None and not first <= file['hour'] <= last:
                    continue
                item = dict(descriptor=file['descriptor'],marker=file['marker'])
                if name in sources and sources[name]!=item:
                    raise ValueError('conflicting closed source')
                sources[name]=item
                if file['descriptor']['dataset'] in {'frames','controls'}:
                    selected.append(name)
        if identity['capability']=='MBP_L2' and persisted!=entry['counts']['persisted']:
            raise ValueError('closed receipt count disagreement')
        products[key] = sorted(set(selected))
    if len(sources)>prep.MAX_PARTS:
        raise ValueError('closed frontier capacity exceeded')
    def crosscheck(item):
        base,ref=item
        if s.artifact(base,ref['path'],ref['role']) != ref:
            raise ValueError('authority changed after incremental update')
    for item in visited.values():
        crosscheck(item)
    generation = dict(derived=VERSION,events=len(inputs))
    with p._compaction_lock(dataset),closing(ActivePartIndex(dataset,planning=True)) as active:
        prep.resolve_sources(active,sources)
        prep.protect(dataset,last,True)
    result = dict(schema_version='v2-preparation-frontier-v1',contract_hash=contract['contract_hash'],plan_hash=s.digest(plan),
        segment=dict(start_ms=max(plan['hour_start'],contract['start_ms']),end_ms=min(plan['hour_start']+s.HOUR_MS,contract['end_ms'])),
        required_products=identities,predecessors=[previous_identity(root,contract,i) for i in identities],
        source_identity=contract['commit_sha'],sources=sources,products=products,inputs=list(inputs.values()),index_generation=generation,through_hour=last,dataset=plan['l2_dataset'])
    # Scoped generations share the existing fail-closed collision check. Legacy
    # UTC millisecond keys are positive; scoped keys occupy the negative range.
    generation = -int(s.digest([plan['hour_start'], plan['plan_scope']])[:15], 16)-1 if 'plan_scope' in plan else plan['hour_start']
    index.generation(generation,s.digest(plan),result,fault_hook)
    return result,counts


class RetiredOriginals:
    """Cold recovery only: reconstruct transient bytes and require the original SHA.

    No raw rows enter SQLite. One descendant is held in memory; originals are
    never republished as facts. Unreconstructible/deduplicated inputs fail closed.
    """
    def __init__(self, dataset):
        self.dataset = dataset
        self.consumers = None
        self.cached = None
        self.rows = None

    @contextmanager
    def file(self, descriptor):
        from . import l2_persistence as p
        original = p._within(self.dataset, descriptor['relative_path'])
        if original.is_file():
            yield original
            return
        # Explicit missing-input recovery may scan history; a healthy seal never does.
        with p._compaction_lock(self.dataset, blocking=True):
            if self.consumers is None:
                active, nodes = p._resolve_compaction_lineage(self.dataset)
                self.nodes, self.active, self.consumers = nodes, active, {}
                for file in sorted((self.dataset/'compaction/commits').glob('*.json')):
                    marker = json.loads(file.read_text(encoding='utf8'))
                    for name in marker['sources']:
                        self.consumers[p._within(self.dataset,name)] = p._within(self.dataset,marker['output']['relative_path'])
            if self.nodes.get(original) != descriptor:
                raise ValueError('retired original descriptor disagreement')
            descendant, seen = original, set()
            while descendant not in self.active:
                if descendant in seen or len(seen)>=128 or descendant not in self.consumers:
                    raise ValueError('retired original has no verified descendant')
                seen.add(descendant); descendant = self.consumers[descendant]
            item = self.nodes[descendant]
            p._verify_file(descendant,item)
            kind = descriptor['dataset']
            schema = {'frames':p.FRAME_SCHEMA,'controls':p.CONTROL_SCHEMA,'checkpoints':p.CHECKPOINT_SCHEMA}[kind]
            ordinal = 'source_stream_ordinal' if kind=='checkpoints' else 'stream_ordinal'
            if self.cached != descendant:
                with p.pq.ParquetFile(descendant) as parquet:
                    p._verify_schema(parquet,schema)
                    self.rows = {}
                    for batch in parquet.iter_batches(batch_size=p.COMPACTION_BATCH_ROWS):
                        for row in batch.to_pylist():
                            self.rows.setdefault(int(row[ordinal]),[]).append(row)
                self.cached = descendant
            match = re.search(r'/part-(\d+)-(\d+)-',descriptor['relative_path'])
            if not match:
                raise ValueError('retired source cannot be exactly reconstructed')
            low, high = map(int,match.groups())
            selected = [dict(row) for n,values in self.rows.items() if low<=n<=high for row in values]
            field = {'frames':'available_time','controls':'observed_time','checkpoints':'checkpoint_time'}[kind]
            selected.sort(key=lambda row:(row[field],row['cycle_id'],int(row[ordinal])))
            for row in selected:
                for column in schema:
                    if p.pa.types.is_timestamp(column.type) and row[column.name] is not None:
                        row[column.name] = p._millis(row[column.name])
            with tempfile.TemporaryDirectory(prefix='v2-frontier-') as temporary:
                file = Path(temporary)/'original.parquet'
                p.pq.write_table(p.pa.Table.from_pylist(selected,schema=schema),file,compression='zstd',
                    use_dictionary=['venue','market_type','symbol','venue_symbol','source','event_type'],
                    write_statistics=True,row_group_size=100_000,version='2.6')
                p._verify_file(file,descriptor)
                yield file


def plan_events(plan):
    seen = set()
    for entry in plan['products']:
        for ref in entry['artifacts']:
            if ref['path'] not in seen:
                seen.add(ref['path'])
                yield ref['path'], 'coverage' if entry['identity']['capability']=='MBP_L2' else ref['role']


def update(index, root, relative, role, recovery=None, fault_hook=None):
    from . import l2_persistence as p
    p._within(root,relative)
    old = index.db.execute('SELECT 1 FROM events WHERE path=?',(relative,)).fetchone()
    if old:
        index.healthy()
        index.get(relative)
        return  # The seal rechecks immutable references; duplicate hints are idempotent.
    if fault_hook:
        fault_hook('frontier_before_update')
    value = derive(root,relative,role,recovery=recovery)
    index.put(relative,value,fault_hook)
    if fault_hook:
        fault_hook('frontier_after_update_before_checkpoint')


def prepare(root, plan, fault_hook=None):
    from . import l2_persistence as p, segment_certification as s
    from .v2_pipeline import publish, plan_folder
    from .continuous_contract import read_contract
    contract = read_contract(root, plan['hour_start'])
    with p._compaction_lock(root,filename='frontier-index.lock',blocking=True), closing(FrontierIndex(root/INDEX,index_binding(contract))) as index:
        recovery = RetiredOriginals(p._within(root,plan['l2_dataset']))
        # Only the exact closed plan is repaired here. The child's existing hard
        # deadline applies to catch-up/recovery as well as sealing.
        for relative,role in plan_events(plan):
            update(index,root,relative,role,recovery,fault_hook)
        value, metrics = seal(index,root,plan,fault_hook=fault_hook)
        if fault_hook:
            fault_hook('frontier_after_seal_before_publication')
        publish(root,f"{plan_folder(plan)}/frontier.json",{**value,'state_hash':s.digest(value)})
        p._atomic_json(root/'frontier-index/seal-status.json',dict(schema_version=VERSION,
            last_verified_generation=s.digest(value),hour=plan['hour_start'],state='SEALED',**metrics))
        if fault_hook:
            fault_hook('frontier_after_seal_before_preparation')
        return value,None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command',choices=['worker','rebuild'])
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--input',type=Path)
    args = parser.parse_args(); root = args.root.resolve()
    # Bound the actual interpreter during imports too, including Windows launchers.
    startup = threading.Timer(120,lambda:os._exit(124)) if args.command=='worker' else None
    if startup:
        startup.daemon=True; startup.start()
    from . import l2_persistence as p
    contract = initial_contract(root)
    if args.command=='rebuild':
        # Explicit operator recovery; never clear certificates or factual failure.
        with p._compaction_lock(root,filename='frontier-index.lock',blocking=True):
            for suffix in ('','-wal','-shm'):
                (root/(INDEX+suffix)).unlink(missing_ok=True)
        prepare(root,json.loads(args.input.read_text(encoding='utf8')))
        return
    print(json.dumps(dict(state='READY',schema_version=VERSION)),flush=True)
    startup.cancel()
    recovery = RetiredOriginals(root/f"l2-data/{contract['run_id']}/parquet")
    for line in sys.stdin:
        request = json.loads(line)
        if set(request)!={'id','path','role'} or len(line)>8192:
            raise ValueError('invalid frontier worker request')
        tick=time.perf_counter()
        watchdog = threading.Timer(120,lambda:os._exit(124)); watchdog.daemon=True; watchdog.start()
        try:
            with p._compaction_lock(root,filename='frontier-index.lock',blocking=True), closing(FrontierIndex(root/INDEX,index_binding(contract))) as index:
                update(index,root,request['path'],request['role'],recovery)
            print(json.dumps(dict(id=request['id'],state='UPDATED',latency_ms=(time.perf_counter()-tick)*1000)),flush=True)
        except Exception:
            print(json.dumps(dict(id=request['id'],state='FAILED',reason='FRONTIER_UPDATE_FAILED')),flush=True)
            raise
        finally:
            watchdog.cancel()


if __name__=='__main__':
    main()
