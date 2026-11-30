#!/usr/bin/python3
"""Prepare a fresh continuous campaign. Does not authorize or start acquisition.
Run only from a committed root-owned release after recording host configuration backups.
"""
import argparse
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys

REPO=Path(__file__).resolve().parents[3]
HOST=Path('/')
sys.path.insert(0,str(REPO/'runtime/scripts'))
from owned_lifetime_state import atomic_save
from collector_campaign import profile


def prepare(identifier, baseline):
    if os.geteuid()!=0 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,43}',identifier):
        raise ValueError('Root and a fresh campaign identifier up to 44 characters required')
    status=json.loads(subprocess.check_output(['/usr/local/libexec/acquisition-maintenance-policy','status'],text=True))
    if status.get('windows') or status.get('expired_active_units'):
        raise ValueError('All acquisition/guard/review windows must be idle')
    commit=subprocess.check_output(['git','-c',f'safe.directory={REPO}','rev-parse','HEAD'],cwd=REPO,text=True).strip()
    if subprocess.check_output(['git','-c',f'safe.directory={REPO}','status','--porcelain'],cwd=REPO,text=True).strip():
        raise ValueError('Exact committed release required')
    state=(HOST/'var/lib/microstructure/campaigns')/identifier
    hot=Path(baseline['template']['hot_root'])/'campaigns'/identifier
    if state.exists() or hot.exists(): raise ValueError('Campaign roots are single-use')
    uid=pwd.getpwnam('microstructure').pw_uid;gid=grp.getgrnam('microstructure').gr_gid
    readers=grp.getgrnam('microstructure-readers').gr_gid
    state.mkdir(mode=0o755);state.chmod(0o755)
    evidence=state/'evidence';evidence.mkdir(mode=0o700)
    hot.mkdir(mode=0o755);hot.chmod(0o755)
    for name in ('factual','staging','published'):
        path=hot/name;path.mkdir(mode=0o750 if name=='published' else 0o700)
        os.chown(path,uid,readers if name=='published' else gid)
        path.chmod(0o750 if name=='published' else 0o700)
    template={**baseline['template'],'duration_ms':86400000,'expected_commit':commit,'continuous_acquisition':True,'producer_barrier_schema':'v2-producer-barrier-v2',
              'python':f'/opt/microstructure-venvs/{commit}/bin/python',
              'factual_root':str(hot/'factual'),'staging_root':str(hot/'staging'),'dataset_root':str(hot/'published')}
    template.pop('capture_deadline_ms',None)
    settings=profile(dict(version=1,mode='continuous',duration_seconds=None,segment_seconds=86400,
                         finalization_seconds=3600,shutdown_seconds=120,recovery_backoff_seconds=30,
                         maximum_owner_recoveries=0,observation_seconds=10,minimum_evidence_free_bytes=53687091200,
                         temperature_policy='MONITOR_ONLY_NO_SOFTWARE_TEMPERATURE_CUTOFF',streaming_runs=True,
                         maintenance_renewal=dict(enabled=True,hours=168,before_seconds=172800,retry_seconds=300,review_max_days=28)))
    config=dict(campaign_id=identifier,config_path=str(HOST/'etc/microstructure/campaign.json'),profile=settings,
                state_root=str(state),evidence=str(evidence),authorization=str(state/'authorization.json'),
                collector_config=str(HOST/'etc/microstructure/collector.json'),template=template,power_baseline=baseline['power_baseline'])
    atomic_save(Path(config['config_path']),config);os.chmod(config['config_path'],0o644)
    # An idle selected owner configuration is ready for read-only preflight only;
    # the controller creates the actual fresh segment after explicit authorization.
    run_id=identifier+'-0001';segment=state/'segments'/run_id
    segment.mkdir(parents=True,mode=0o755)
    for parent in (state/'segments',segment):parent.chmod(0o755)
    selected={**template,'run_id':run_id,'operation':'capture','runtime_root':str(segment/'runtime'),'temporary_root':str(segment/'tmp')}
    for key in ('runtime_root','temporary_root'):
        path=Path(selected[key]);path.mkdir(mode=0o700);os.chown(path,uid,gid);path.chmod(0o700)
    # First admission creates its own segment directory. Keep readiness roots
    # outside the segment namespace so prepare never consumes a real run ID.
    ready=state/'readiness';ready.mkdir(mode=0o755)
    for key,name in [('runtime_root','runtime'),('temporary_root','tmp')]:
        path=ready/name;path.mkdir(mode=0o700);os.chown(path,uid,gid);selected[key]=str(path)
    import shutil
    shutil.rmtree(segment)
    atomic_save(Path(config['collector_config']),selected);os.chmod(config['collector_config'],0o640);os.chown(config['collector_config'],0,gid)
    python=template['python']
    owner=(HOST/'etc/systemd/system/microstructure-collector.service.d/99-sustained-campaign.conf')
    owner.write_text(f'''[Unit]
BindsTo=
BindsTo=srv-microstructure-hot.mount microstructure-campaign.service
After=
After=network-online.target chrony.service srv-microstructure-hot.mount microstructure-campaign.service
ConditionPathExists=
ConditionPathExists={config['authorization']}
[Service]
WorkingDirectory={REPO}
ExecStartPre=
ExecStartPre=+{python} -B {REPO}/runtime/scripts/collector_campaign.py admit --config {config['config_path']}
ExecStart=
ExecStart={python} -B {REPO}/runtime/scripts/linux_collector.py run --config {config['collector_config']}
ExecStopPost=
ExecStopPost={python} -B {REPO}/runtime/scripts/linux_collector.py finalize --config {config['collector_config']}
RuntimeMaxSec=infinity
RuntimeRandomizedExtraSec=0
TimeoutStopSec=150s
Restart=no
KillMode=mixed
UnsetEnvironment=MICROSTRUCTURE_CANARY_WINDOW MICROSTRUCTURE_CANARY_DEADLINE_MS MICROSTRUCTURE_CANARY_DEADLINE_MONOTONIC MICROSTRUCTURE_CAPTURE_DEADLINE_MS
''');owner.chmod(0o644)
    guard=(HOST/'etc/systemd/system/microstructure-campaign.service.d/zzz-continuous-campaign.conf')
    guard.write_text(f'''[Unit]
ConditionPathExists=
ConditionPathExists={config['authorization']}
[Service]
RuntimeMaxSec=infinity
WorkingDirectory={REPO}
ExecStart=
ExecStart={python} -B {REPO}/runtime/scripts/collector_campaign.py guard --config {config['config_path']}
''');guard.chmod(0o644)
    prepared={'campaign_id':identifier,'source_sha':commit,'authorized':False,'unit_sha256':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in [owner,guard,(HOST/'etc/systemd/system/microstructure-collector.service'),(HOST/'etc/systemd/system/microstructure-campaign.service'),(HOST/'etc/systemd/system/microstructure-campaign.service.d/zz-release-maintenance-admission.conf'),(HOST/'etc/systemd/system/microstructure-collector.service.d/zz-release-maintenance-admission.conf')]}}
    atomic_save(evidence/'prepared.json',prepared)
    subprocess.run(['systemctl','daemon-reload'],check=True)
    print(json.dumps(prepared,indent=2))

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--campaign-id',required=True);parser.add_argument('--baseline',type=Path,required=True)
    args=parser.parse_args();prepare(args.campaign_id,json.loads(args.baseline.read_text()))
