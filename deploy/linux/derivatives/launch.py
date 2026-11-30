#!/usr/bin/python3
"""Continuous supplementary owner, admitted only under its live parent Campaign."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

REPO = Path(__file__).resolve().parents[3]
CONFIG = Path('/etc/microstructure/derivatives.json')
CAMPAIGN = Path('/etc/microstructure/campaign.json')
UNIT = 'microstructure-derivatives.service'
sys.path.insert(0, str(REPO / 'runtime/scripts'))
sys.path.insert(0, str(REPO))
from collector_campaign import lease, trusted, properties


def validate(config, campaign):
    identifier = campaign['campaign_id']
    expected = Path('/srv/microstructure/hot/supplementary-derivatives-v1/sessions') / identifier
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,43}', identifier)
            or config.get('version') != 1 or config.get('mode') != 'CONTINUOUS'
            or config.get('campaign_id') != identifier
            or config.get('root') != str(expected / 'published')
            or config.get('source_sha') != campaign['template']['expected_commit']
            or config.get('python') != f"/opt/microstructure-venvs/{config['source_sha']}/bin/python"
            or config.get('minimum_free_bytes') != 53687091200
            or config.get('historical_enabled') is not False or config.get('liquidation_enabled') is not False
            or campaign['profile']['mode'] != 'continuous'
            or campaign.get('supplementary_derivatives') != str(CONFIG)):
        raise ValueError('supplementary profile must bind exactly to its prepared continuous Campaign')
    for key, name in [('factual_root', 'factual'), ('staging_root', 'staging'), ('dataset_root', 'published')]:
        if config.get(key) != str(expected / name):
            raise ValueError('supplementary storage root mismatch')


def live_parent(config, campaign, window, guard, native, authorization, boot, monotonic):
    review = authorization.get('maintenance_review', {})
    if (not window or window['boot_id'] != boot or monotonic >= window['stop_monotonic']
            or window['campaign_id'] != config['campaign_id']
            or window['config_sha256'] != hashlib.sha256(CAMPAIGN.read_bytes()).hexdigest()
            or window.get('invocation_id') != guard.get('InvocationID')
            or not guard.get('InvocationID') or guard.get('ActiveState') != 'active'
            or native.get('ActiveState') != 'active' or int(native.get('MainPID', 0)) <= 0
            or review.get('boot_id') != boot or monotonic >= review.get('until_monotonic', 0)
            or authorization.get('campaign_sha256') != window['config_sha256']
            or (Path(campaign['state_root']) / 'SAFETY-STOP.json').exists()):
        raise ValueError('parent Campaign, finite maintenance protection or security review is not live')


def preflight(active=False, verify_build=False):
    from backtest.discovery.data.linux_storage import health
    config, campaign = trusted(CONFIG), trusted(CAMPAIGN)
    validate(config, campaign)
    health(config, [Path(config['root'])])
    stats = os.statvfs(config['root'])
    if stats.f_bavail * stats.f_frsize < config['minimum_free_bytes']:
        raise ValueError('supplementary 50 GiB storage floor')
    if verify_build:
        trusted_release = REPO / 'runtime/package.json'
        # Reuse the administrator trust rule without parsing package metadata as configuration.
        trusted(trusted_release)
        sha = subprocess.check_output(['git', '-c', f'safe.directory={REPO}', '-C', str(REPO), 'rev-parse', 'HEAD'], text=True).strip()
        dirty = subprocess.check_output(['git', '-c', f'safe.directory={REPO}', '-C', str(REPO), 'status', '--porcelain'], text=True).strip()
        if sha != config['source_sha'] or dirty:
            raise ValueError('exact clean supplementary release required')
        from collector_build import verify
        verify(REPO, sha)
    if active:
        from linux_collector import clock_status
        clock_status(subprocess.check_output(['chronyc', '-n', 'tracking'], text=True, timeout=5))
        live_parent(config, campaign, lease.read_window(), properties('microstructure-campaign.service'),
                    properties('microstructure-collector.service'), trusted(lease.PATH.with_name('continuous-status.json')),
                    Path('/proc/sys/kernel/random/boot_id').read_text().strip(), time.monotonic())
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['preflight', 'run', 'check'])
    operation = parser.parse_args().operation
    config = preflight(active=operation != 'preflight', verify_build=operation != 'check')
    if operation != 'run':
        print(json.dumps(dict(result='PASS', active_admission=operation == 'check', source_sha=config['source_sha'])))
        return
    own = properties(UNIT)
    if (own['MainPID'] != str(os.getpid()) or own['InvocationID'] != os.environ.get('INVOCATION_ID')
            or Path('/proc/self/cgroup').read_text().strip() != '0::/system.slice/' + UNIT):
        raise ValueError('exact systemd supplementary owner required')
    fd = os.open(str(Path(config['root']) / '.service-owner.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o640)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.set_inheritable(fd, True)
    os.execv('/opt/node/bin/node', ['/opt/node/bin/node', str(REPO / 'runtime/dist/src/supplementary-derivatives-cli.js'), str(CONFIG), '--enable'])


if __name__ == '__main__':
    main()
