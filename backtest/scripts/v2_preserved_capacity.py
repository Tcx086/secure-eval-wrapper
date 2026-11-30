"""Offline preserved workload runner. Copies are independent; source trees read-only."""
import argparse, hashlib, json, shutil, sqlite3, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOURS=(1791165600000,1791169200000,1791172800000)

def read(file):return json.loads(file.read_text(encoding='utf-8-sig'))
def save(file,value):file.write_text(json.dumps(value,indent=2),encoding='utf8')

def stage(a):
    from backtest.discovery.data.compaction_work import directory_identity
    for hour in HOURS:
        source=a.prototype/f'template-{hour}';root=a.output/f'hour-{hour}'
        if (root/'staged.json').exists():continue
        root.mkdir(exist_ok=False)
        plan=read(source/f'hours/{hour}/plan.json')
        started=time.perf_counter()
        def copy(file):
            target=root/file.relative_to(source);target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(file,target)
        for folder in ('l2-receipts','raw-receipts','producer-receipts','raw-data',plan['l2_dataset']):
            if (source/folder).exists():
                with ThreadPoolExecutor(max_workers=8) as pool:list(pool.map(copy,(f for f in (source/folder).rglob('*') if f.is_file())))
        for name in ('v2-run-contract.json','chronology.json','native-history.json',f'hours/{hour}/plan.json'):copy(source/name)
        data=root/plan['l2_dataset']
        (data/'compaction/publications').mkdir(parents=True,exist_ok=True)
        (data/'compaction/temp').mkdir(parents=True,exist_ok=True)
        with sqlite3.connect(data/'compaction/index/active-parts-v1.sqlite3') as db:
            db.execute("UPDATE metadata SET value=? WHERE key='publication_directory_identity'",(json.dumps(directory_identity(data)),))
            markers=db.execute('SELECT path,digest FROM markers').fetchall()
            for relative,sha in markers:
                file=data/relative
                assert hashlib.sha256(file.read_bytes()).hexdigest()==sha
                stat=file.stat();db.execute('UPDATE markers SET size=?,mtime=?,ctime=? WHERE path=?',(stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns,relative))
            db.execute("UPDATE metadata SET value='true' WHERE key='cache_sealed'")
        save(root/'staged.json',dict(hour=hour,wall_s=time.perf_counter()-started,markers=len(markers)))
        print(json.dumps(dict(staged=hour,seconds=time.perf_counter()-started)),flush=True)

def run(a):
    for hour in HOURS:
        root=a.output/f'hour-{hour}'
        if (root/'e2e.json').exists():raise ValueError('preserve existing measurement')
        with (root/'production.log').open('w') as log:
            result=subprocess.run(['node',str(a.repo/'runtime/scripts/v2-preserved-capacity.mjs'),str(a.repo),sys.executable,str(root),str(hour)],stdout=log,stderr=subprocess.STDOUT)
        if result.returncode:raise RuntimeError(f'production path failed: {root}')
        value=read(root/f'hours/{hour}/frontier.json'); oracle=read(a.authority/f'hours/{hour}/frontier.json')
        differences=[k for k in oracle if k not in {'state_hash','index_generation'} and oracle[k]!=value.get(k)]
        result=read(root/'e2e.json');result['frontier_differences']=differences;result['frontier_equivalence']=not differences
        journal=[]
        for name in ('bridge.jsonl.previous','bridge.jsonl'):
            file=root/'diagnostics'/name
            if file.exists():journal.extend(json.loads(line) for line in file.read_text().splitlines())
        launches=[event for event in journal if event['stage']=='PROCESS_CREATED']
        result['actual_launch_count']=len(launches)
        result['minimum_launch_remaining_s']=min(event['remaining_parent_ms']/1000 for event in launches)
        result['all_turns_admitted']=len(launches)==len(result['turns']) and all(event['remaining_parent_ms']>=121000 and event['configured_timeout_ms']==120000 for event in launches)
        # Authoritative freezes and physical compaction output identities stay equal.
        reference=a.prototype/f'run-{hour}-w1'
        comparisons={}
        for folder in ('certification',read(root/f'hours/{hour}/plan.json')['l2_dataset']+'/compaction/commits'):
            files=[f for f in (root/folder).rglob('*.json') if folder!='certification' or f.name in ('input.json','freeze.json','seal.json')]
            comparisons[folder]=[str(f.relative_to(root)) for f in files if not (reference/f.relative_to(root)).exists() or read(f)!=read(reference/f.relative_to(root))]
        result['native_output_differences']=comparisons
        result['equal_freezes']=len(list((root/'certification').glob('*/freeze.json'))) if not comparisons['certification'] else 0
        members=set(value['sources'])
        scoped=[read(file) for file in (root/value['dataset']/'compaction/commits').glob('*.json') if set(read(file)['sources']) & members]
        result['scoped_compactions']=len(scoped)
        result['compaction_membership_equal']=all(set(marker['sources'])<=members for marker in scoped)
        result['normal_capacity_pass']=result['wall_s']<=450
        result['review_capacity_pass']=result['wall_s']<=480
        save(root/'e2e.json',result)
        print(json.dumps(result),flush=True)
        assert not differences and not any(comparisons.values()) and result['completed'] and result['jobs']==16 and not result['failures']
        assert result['equal_freezes']==16 and result['scoped_compactions']==12 and result['compaction_membership_equal']
        assert result['normal_capacity_pass'] and result['review_capacity_pass']
        assert result['all_turns_admitted'] and all(t['remaining_parent_s']>=121 for t in result['turns'])

if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('command',choices=['stage','run'])
    for key in ('repo','prototype','authority','output'):ap.add_argument('--'+key,type=Path,required=True)
    a=ap.parse_args()
    for source in (a.authority,a.prototype):
        if a.output.resolve().is_relative_to(source.resolve()) or source.resolve().is_relative_to(a.output.resolve()):
            raise ValueError('output must be isolated from preserved inputs')
    sys.path.insert(0,str(a.repo));globals()[a.command](a)
