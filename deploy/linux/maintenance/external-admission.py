#!/usr/bin/python3 -I
"""Host glue for existing launchers; calls only the pinned, reviewed admission API."""
import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import re
import stat
import time
import sys

sys.dont_write_bytecode = True
SHA = '278971699e2c36d70d82c4bde2f995467c9e000c'
RELEASE = Path('/opt/acquisition-maintenance/releases') / SHA
PIN = Path('/etc/acquisition-maintenance/source.json')
if PIN.exists():
    for item in (PIN, *PIN.parents):
        meta=item.lstat()
        if item.is_symlink() or meta.st_uid != 0 or meta.st_mode & 0o022:
            raise ValueError('Untrusted maintenance source pin')
    pin=json.loads(PIN.read_text())
    if not re.fullmatch(r'[0-9a-f]{40}',pin['source_sha']):
        raise ValueError('Invalid maintenance source identity')
    SHA=pin['source_sha']; RELEASE=Path('/opt/acquisition-maintenance/releases')/SHA
sys.path.insert(0, str(RELEASE / 'runtime/scripts'))
spec = importlib.util.spec_from_file_location('pinned_linux_collector', RELEASE / 'runtime/scripts/linux_collector.py')
owner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(owner)


def read_trusted(path):
    # Reuse the same reviewed trust check rather than accepting writable launch input.
    source = importlib.machinery.SourceFileLoader('pinned_policy', str(RELEASE / 'deploy/linux/maintenance/acquisition-maintenance-policy'))
    module_spec = importlib.util.spec_from_loader(source.name, source)
    policy = importlib.util.module_from_spec(module_spec)
    source.exec_module(policy)
    policy.trusted(path)
    return json.loads(path.read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kind', choices=['factory-owner', 'factory-campaign', 'mce-worker', 'mce-guard'])
    parser.add_argument('--unit', required=True)
    parser.add_argument('--config')
    parser.add_argument('--run-id')
    parser.add_argument('--readiness', action='store_true', help='read-only check without requiring activation')
    args = parser.parse_args()
    if args.kind == 'factory-owner':
        if args.unit != 'microstructure-collector.service' and not args.readiness:
            raise ValueError('Unexpected Factory owner service')
        if args.config != '/etc/microstructure/collector.json':
            raise ValueError('Use the installed Factory owner configuration')
        current = read_trusted(Path(args.config))
        config = {'duration_ms': current['duration_ms'], 'shutdown_seconds': current['shutdown_seconds'],
                  'service_unit': args.unit}
    elif args.kind == 'factory-campaign':
        if args.unit != 'microstructure-campaign.service' and not args.readiness:
            raise ValueError('Unexpected Factory campaign service')
        if args.config != '/etc/microstructure/campaign.json':
            raise ValueError('Use the installed Factory campaign configuration')
        current = read_trusted(Path(args.config))
        profile = current['profile']
        if profile['mode'] not in ('bounded','continuous'):
            raise ValueError('Unknown campaign mode')
        config = ({'duration_ms': 60000, 'shutdown_seconds': 120, 'service_unit': args.unit}
                  if profile['mode']=='continuous' else
                  {'duration_ms': profile['duration_seconds'] * 1000,
                   'shutdown_seconds': profile['finalization_seconds'] + profile['shutdown_seconds'] + 150,
                   'service_unit': args.unit})
    else:
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', args.run_id or ''):
            raise ValueError('Require an exact MCE run identifier')
        current = read_trusted(Path('/var/lib/mce-alienware/duration-v1/specs') / (args.run_id + '.json'))
        prefix = 'mce-duration@' if args.kind == 'mce-worker' else 'mce-duration-guard@'
        if not args.unit.startswith(prefix) or (not args.readiness and args.unit != prefix + args.run_id + '.service'):
            raise ValueError('Unexpected MCE service family')
        # These are the existing bounded worker/guard shutdown allowances, not
        # an extension to the application's immutable acquisition deadline.
        config = {'duration_ms': current['duration_seconds'] * 1000,
                  'shutdown_seconds': 20 if args.kind == 'mce-worker' else 30,
                  'service_unit': args.unit}
    report = owner.maintenance_admission(config, active=not args.readiness)
    print(json.dumps({'source_sha': SHA, 'entrypoint': args.kind,
                      'scope': 'MAINTENANCE_ONLY_NOT_ACQUISITION_AUTHORIZATION',
                      'readiness_only': args.readiness, 'admission': report}), flush=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print('Pinned external maintenance admission rejected: ' + str(error), file=sys.stderr)
        raise SystemExit(2)
