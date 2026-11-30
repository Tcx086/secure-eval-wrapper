#!/usr/bin/python3
"""Install supplementary components for a prepared, STOPPED campaign; never authorize/start."""
import grp
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / 'runtime/scripts'))
from collector_campaign import trusted, properties
from owned_lifetime_state import atomic_save


def main():
    if os.geteuid() != 0:
        raise ValueError('administrator required')
    for name in ['collector', 'campaign', 'funding', 'derivatives']:
        state = properties(f'microstructure-{name}.service')
        if int(state.get('MainPID', 0)) or state.get('ActiveState') not in ('inactive', 'failed'):
            raise ValueError('all Factory and supplementary writers must be stopped')
    campaign_path = Path('/etc/microstructure/campaign.json')
    campaign = trusted(campaign_path)
    if Path(campaign['authorization']).exists() or (Path(campaign['state_root']) / 'state.json').exists():
        raise ValueError('prepare a fresh unauthorised native campaign first')
    sha = subprocess.check_output(['git', '-c', f'safe.directory={REPO}', '-C', str(REPO), 'rev-parse', 'HEAD'], text=True).strip()
    if sha != campaign['template']['expected_commit']:
        raise ValueError('prepared native release mismatch')
    from collector_build import verify
    verify(REPO, sha)
    base = Path('/srv/microstructure/hot/supplementary-derivatives-v1/sessions')
    for parent in (base.parent, base):
        parent.mkdir(exist_ok=True, mode=0o755)
        if parent.is_symlink() or parent.stat().st_uid != 0 or parent.stat().st_mode & 0o022:
            raise ValueError('untrusted supplementary directory')
    root = base / campaign['campaign_id']
    root.mkdir(mode=0o755)
    user = pwd.getpwnam('microstructure')
    readers = grp.getgrnam('microstructure-readers').gr_gid
    for name in ['factual', 'staging', 'published']:
        child = root / name
        child.mkdir(mode=0o750 if name == 'published' else 0o700)
        os.chown(child, user.pw_uid, readers if name == 'published' else user.pw_gid)
        child.chmod(0o750 if name == 'published' else 0o700)
    config = {key: campaign['template'][key] for key in ['hot_root', 'hot_uuid', 'hot_fstype', 'service_user', 'service_group', 'research_group']}
    config.update(version=1, mode='CONTINUOUS', campaign_id=campaign['campaign_id'], source_sha=sha,
                  root=str(root / 'published'), python=f'/opt/microstructure-venvs/{sha}/bin/python',
                  factual_root=str(root / 'factual'), staging_root=str(root / 'staging'), dataset_root=str(root / 'published'),
                  historical_enabled=False, liquidation_enabled=False, minimum_free_bytes=53687091200)
    path = Path('/etc/microstructure/derivatives.json')
    atomic_save(path, config); path.chmod(0o644)
    campaign['supplementary_derivatives'] = str(path)
    atomic_save(campaign_path, campaign); campaign_path.chmod(0o644)
    text = (REPO / 'deploy/linux/derivatives/microstructure-derivatives.service').read_text()
    unit = Path('/etc/systemd/system/microstructure-derivatives.service')
    unit.write_text(text.replace('@SHA@', sha).replace('@RELEASE@', str(REPO))); unit.chmod(0o644)
    # No [Install] section, enable, start or authorization marker is created.
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    print(json.dumps(dict(result='PREPARED_STOPPED', source_sha=sha, campaign_id=campaign['campaign_id'], root=config['root'])))


if __name__ == '__main__':
    main()
