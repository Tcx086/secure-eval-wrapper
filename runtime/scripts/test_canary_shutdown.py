"""Verify tracked harness provenance and exercise it with synthetic processes only."""
import hashlib
import ast
import errno
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch
import uuid

REPO = Path(__file__).resolve().parents[2]
SNAPSHOT = REPO / 'runtime/scripts/fixtures/canary-shutdown.json'


def module(file):
    spec = importlib.util.spec_from_file_location(file.stem.replace('-', '_'), file)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def wait_for(predicate, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.02)
    raise AssertionError('synthetic lifecycle did not finish')


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sources = json.loads(SNAPSHOT.read_text())['files']
        for file in self.sources:
            body = file['source_full_utf8'].encode()
            self.assertEqual(hashlib.sha256(body).hexdigest(), file['sha256'])
            (self.root / file['name']).write_bytes(body)
        env = {**os.environ, 'GIT_CEILING_DIRECTORIES': str(self.root.parent)}
        subprocess.run(['git', 'apply', '--check', str(REPO / 'deploy/linux/canary-shutdown.patch')], cwd=self.root, env=env, check=True)
        subprocess.run(['git', 'apply', str(REPO / 'deploy/linux/canary-shutdown.patch')], cwd=self.root, env=env, check=True)
        tracked = REPO / 'deploy/linux/harness'
        self.assertEqual({p.name for p in tracked.glob('*.py')}, {f['name'] for f in self.sources})
        manifest = dict(line.split('  ', 1)[::-1] for line in (tracked / 'SHA256SUMS.txt').read_text().splitlines())
        self.assertEqual(set(manifest), {f['name'] for f in self.sources})
        for file in self.root.glob('*.py'):
            body = (tracked / file.name).read_bytes()
            self.assertEqual(body, file.read_bytes(), file.name + ' differs from reviewed patch replay')
            self.assertEqual(hashlib.sha256(body).hexdigest(), manifest[file.name])
            file.write_bytes(body)
            compile(body, str(file), 'exec')
        self.guard = module(self.root / 'guard.py')

    def test_generated_units_preserve_drain_and_watchdog_and_direct_finalizer(self):
        hot = self.root / 'hot'
        (hot / 'canaries' / 'synthetic').mkdir(parents=True)
        (hot / 'historical').mkdir()
        config = dict(hot_root=str(hot), run_id='synthetic', python='/synthetic/python',
                      **{key: str(self.root / key) for key in ('runtime_root', 'temporary_root', 'factual_root', 'staging_root', 'dataset_root')})
        (self.root / 'collector.json').write_text(json.dumps(config))
        (self.root / 'power-baseline.json').write_text('{}')
        units = self.root / 'units'; units.mkdir()
        with patch.dict(os.environ, CANARY_RELEASE_SHA='0' * 40), patch.dict(sys.modules, grp=types.ModuleType('grp'), pwd=types.ModuleType('pwd')):
            prepare = module(self.root / 'prepare.py')
        with patch.object(prepare, 'Path', side_effect=lambda p: units if str(p) == '/run/systemd/system' else Path(p)):
            result = prepare.units(self.root, 'synthetic', self.root, dict(collector_config=str(self.root / 'collector.json')))
        target = (units / result['target']).read_text()
        guard = (units / result['guard']).read_text()
        self.assertNotIn('ExecStop=', target)
        self.assertIn('RuntimeMaxSec=275s', target)
        self.assertIn('TimeoutStopSec=150s', target)
        self.assertIn('KillMode=mixed', target)
        posts = [line for line in target.splitlines() if line.startswith('ExecStopPost=')]
        self.assertEqual(len(posts), 2)
        self.assertTrue(posts[0].startswith('ExecStopPost=/synthetic/python '))
        self.assertIn('linux_collector.py finalize --config', posts[0])
        self.assertIn('guard.py record', posts[1])
        self.assertIn('RuntimeMaxSec=330s', guard)
        self.assertIn('WatchdogSec=2s', guard)
        self.assertIn('guard.py stop', guard)
        cfg = json.loads(Path(result['guard_config']).read_text())
        self.assertEqual((cfg['duration_seconds'], cfg['shutdown_seconds']), (120, 120))
        self.assertIn('MONITOR_ONLY_NO_SOFTWARE_TEMPERATURE_CUTOFF', cfg['temperature_policy'])

    def replay_guard(self, end=2, safety_error=None, owner_gone=False, kill_failed=False, window=None, cooldown=0):
        clock = types.SimpleNamespace(now=0.)
        events, signals, notifications = [], [], []
        running = [True]
        class Group:
            def __truediv__(_, _part): return group
            def read_text(_): return '0::/synthetic.service'
            def exists(_): return running[0]
            def rglob(_, _pattern): return [types.SimpleNamespace(read_text=lambda: '123')]
        group = Group()
        class Telemetry:
            topology = {}
            def __init__(_, config): pass
            def temperatures(_):
                if safety_error is not None and clock.now >= safety_error:
                    raise RuntimeError('INJECTED_TELEMETRY_ERROR')
                return dict(cpu_c={'package': 98})
            def sample(_, thermal): return {**thermal, 'power_w': 1}
        def sleep(seconds):
            clock.now += seconds
            if clock.now >= end: running[0] = False
        def kill(_config):
            signals.append(('KILL', clock.now)); running[0] = False
        def command(args, **kwargs):
            signals.append((args, clock.now))
            return subprocess.CompletedProcess(args, 1 if (owner_gone or kill_failed) and args[:2] == ['systemctl', 'kill'] else 0)
        def properties(args, **kwargs):
            return ('0' if owner_gone else '123') if '--value' in args else 'MainPID=0\nControlPID=0\nActiveState=failed\n'
        cfg = dict(target='synthetic.service', evidence=str(self.root), duration_seconds=1, shutdown_seconds=120, cooldown_seconds=cooldown)
        if window is not None:
            file=self.root/'window.json'; file.write_text(json.dumps(dict(deadline_monotonic=window,start_monotonic=window-1,duration_ms=1000,target=cfg['target'])))
            cfg['capture_window']=str(file)
        with patch.object(self.guard, 'Path', side_effect=lambda p: group if str(p).startswith(('/sys/fs/cgroup/', '/proc/')) else Path(p)), patch.object(self.guard, 'Telemetry', Telemetry), \
                patch.object(self.guard, 'event', side_effect=lambda _c, kind, **kw: events.append((kind, clock.now, kw))), \
                patch.object(self.guard, 'notify', side_effect=lambda msg: notifications.append((clock.now, msg))), \
                patch.object(self.guard, 'time', types.SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)), \
                patch.object(self.guard, 'kill_group', side_effect=kill), patch.object(self.guard.subprocess, 'run', side_effect=command), \
                patch.object(self.guard.subprocess, 'check_output', side_effect=properties):
            if safety_error is None and not kill_failed:
                self.guard.main(cfg)
            else:
                # Execute the retained CLI exception handler as well as the loop.
                cfg_file = self.root / 'cfg.json'; cfg_file.write_text(json.dumps(cfg))
                source = (self.root / 'guard.py').read_text()
                with patch.object(sys, 'argv', ['guard.py', 'watch', str(cfg_file)]):
                    # The loop's Path substitute applies only to the cgroup.
                    self.guard.Path.side_effect = lambda p: group if str(p).startswith(('/sys/fs/cgroup/', '/proc/')) else Path(p)
                    namespace = {**vars(self.guard), '__name__': '__main__'}
                    expected = subprocess.CalledProcessError if kill_failed else RuntimeError
                    with self.assertRaises(expected):
                        exec(source[source.index("if __name__ == '__main__':"):], namespace)
        return signals, events, notifications

    def test_capture_deadline_terms_only_owner_and_monitors_drain_and_finalization(self):
        signals, events, notifications = self.replay_guard(end=4)
        terms = [args for args, _ in signals if args != 'KILL' and args[:2] == ['systemctl', 'kill']]
        self.assertEqual(terms, [['systemctl', 'kill', '--kill-whom=main', '--signal=SIGTERM', 'synthetic.service']])
        self.assertFalse(any(args == 'KILL' for args, _ in signals))
        self.assertTrue(any(at > 3 and 'WATCHDOG=1' in msg for at, msg in notifications))
        self.assertTrue(any(kind == 'TARGET_CLEAN' for kind, _, _ in events))

    def test_cgroup_removal_race_preserves_other_live_descendants(self):
        live = types.SimpleNamespace(read_text=lambda: '123\n456\n')
        for number in (errno.ENOENT, errno.ENODEV):
            with self.subTest(errno=number):
                def vanished(): raise OSError(number, 'removed cgroup')
                gone = types.SimpleNamespace(read_text=vanished, exists=lambda: False)
                group = types.SimpleNamespace(rglob=lambda _: [gone, live])
                self.assertEqual(self.guard.cgroup_pids(group), {123, 456})

    def test_cgroup_read_errors_on_existing_paths_and_permissions_still_abort(self):
        for number, exists in ((errno.ENODEV, True), (errno.ENOENT, True),
                               (errno.EACCES, False), (errno.EIO, False)):
            with self.subTest(errno=number, exists=exists):
                def broken(): raise OSError(number, 'unreadable cgroup')
                path = types.SimpleNamespace(read_text=broken, exists=lambda: exists)
                group = types.SimpleNamespace(rglob=lambda _: [path])
                with self.assertRaises(OSError) as raised:
                    self.guard.cgroup_pids(group)
                self.assertEqual(raised.exception.errno, number)

    def test_shared_window_not_observation_clock_controls_planned_cutoff(self):
        for window in (.8, 1.4):
            signals,events,_ = self.replay_guard(end=3,window=window)
            sent=[(args,at) for args,at in signals if args!='KILL' and args[:2]==['systemctl','kill']]
            self.assertEqual(len(sent),1)
            self.assertIn('--signal=SIGUSR2',sent[0][0])
            self.assertGreaterEqual(sent[0][1],window)
            self.assertLess(sent[0][1],window+.21)
            self.assertTrue(any(fields.get('action')=='PLANNED_CAPTURE_DEADLINE' for _,_,fields in events))

    def test_bounded_cooldown_keeps_watchdog_and_fails_on_telemetry_loss(self):
        _,events,notifications=self.replay_guard(end=2,cooldown=3)
        clean=next(at for kind,at,_ in events if kind=='TARGET_CLEAN')
        complete=next(at for kind,at,_ in events if kind=='COOLDOWN_COMPLETE')
        self.assertGreaterEqual(complete-clean,3)
        self.assertTrue(any(at>clean+2 and 'WATCHDOG=1' in msg for at,msg in notifications))
        signals,events,_=self.replay_guard(end=2,cooldown=3,safety_error=3)
        self.assertTrue(any(args=='KILL' for args,_ in signals))
        self.assertTrue(any(kind=='GUARD_ABORT' for kind,_,_ in events))

    def test_cooling_reports_latest_peak_sustained_recovery_and_censoring(self):
        def row(t,c):return dict(event='SAMPLE',at=str(t),monotonic=t,cpu_c=dict(package=c))
        rows=[row(t,c) for t,c in enumerate([80,95,90,95,92,90,89,89,89,89,89,89,85])]
        value=self.guard.cooldown_summary(rows,0,7,12)
        self.assertEqual(value['peak_at'],'3')
        self.assertEqual(value['drops']['5']['first_crossing_seconds'],2)
        self.assertEqual(value['drops']['5']['sustained_5s_start_seconds'],2)
        self.assertEqual(value['drops']['10']['status'],'NOT_REACHED_WITHIN_OBSERVATION')
        self.assertIsNone(value['drops']['10']['sustained_5s_start_seconds'])
        self.assertEqual(self.guard.cooldown_summary([],0,None,12)['status'],'UNAVAILABLE')

    def test_hard_deadline_keeps_full_120_second_allowance(self):
        signals, events, _ = self.replay_guard(end=200)
        killed_at = next(at for args, at in signals if args == 'KILL')
        self.assertGreaterEqual(killed_at, 151)
        self.assertTrue(any(kind == 'GUARD_HARD_DEADLINE' for kind, _, _ in events))

    def test_exited_owner_does_not_interrupt_finalization_at_capture_deadline(self):
        signals, events, notifications = self.replay_guard(end=4, owner_gone=True)
        self.assertFalse(any(args == 'KILL' for args, _ in signals))
        self.assertTrue(any(fields.get('action') == 'OWNER_ALREADY_EXITED' for _, _, fields in events))
        self.assertTrue(any(at > 3 and 'WATCHDOG=1' in msg for at, msg in notifications))

    def test_failure_to_signal_a_live_owner_remains_a_safety_abort(self):
        signals, events, _ = self.replay_guard(end=4, kill_failed=True)
        self.assertTrue(any(args == 'KILL' for args, _ in signals))
        self.assertTrue(any(kind == 'GUARD_ABORT' for kind, _, _ in events))

    def test_telemetry_failure_kills_during_capture_drain_and_finalization(self):
        for at in (0, 2, 3):
            with self.subTest(at=at):
                signals, events, _ = self.replay_guard(end=5, safety_error=at)
                self.assertTrue(any(args == 'KILL' for args, _ in signals))
                self.assertTrue(any(kind == 'GUARD_ABORT' for kind, _, _ in events))

    def test_monitor_cleanup_failure_is_a_failure_receipt(self):
        source = (self.root / 'launch-monitor.py').read_text()
        block = source[source.index('finally:\n') + len('finally:\n'):]
        def write(file, value): file.write_text(json.dumps(value))
        namespace = dict(subprocess=types.SimpleNamespace(run=lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired('stop', 160))),
                         info=dict(target='synthetic.service'), ev=self.root, write=write)
        with self.assertRaises(subprocess.TimeoutExpired):
            exec(compile('if True:\n' + block, 'cleanup', 'exec'), namespace)
        receipt = json.loads((self.root / 'cleanup.json').read_text())
        self.assertEqual((receipt['result'], receipt['classification']), ('FAIL', 'CLEANUP_FAILED'))

    def test_reconciliation_checks_actual_bytes_receipts_counts_and_backlog(self):
        root = self.root / 'run'; (root / 'raw-data').mkdir(parents=True)
        (root / 'raw-receipts').mkdir()
        (root / 'trade-state/raw-spool-v1/pending').mkdir(parents=True)
        (root / 'l2-state/run').mkdir(parents=True)
        data = b'synthetic landed bytes'
        file = root / 'raw-data/part.parquet'; file.write_bytes(data)
        landing = dict(spool_batch_id='synthetic', rows_written=3,
                       files=[dict(relative_path='part.parquet', row_count=3, byte_size=len(data), sha256=hashlib.sha256(data).hexdigest())])
        receipt = dict(schema_version='v2-raw-landing-receipt-v1', dataset_root='raw-data', landing=landing)
        (root / 'raw-receipts/receipt.json').write_text(json.dumps(receipt))
        raw = dict(state='STOPPED', lanes=[dict(received=3, persisted=3)], queue_rows=0, spool_rows=0, write_failure=None, telemetry_error=None)
        (root / 'l2-state/run/status.json').write_text(json.dumps(dict(spool_rows=0)))
        (self.root / 'cleanup.json').write_text(json.dumps(dict(result='PASS')))
        source = (self.root / 'report-live.py').read_text()
        block = source[source.index("reconciliation=dict(result='FAIL')"):source.index('abort=')]
        for issue in ('none', 'bytes', 'queue', 'ack', 'spool', 'verify', 'missing', 'malformed'):
            with self.subTest(issue=issue):
                file.write_bytes(data + (b'corrupt' if issue == 'bytes' else b''))
                raw['queue_rows'] = 1 if issue == 'queue' else 0
                raw['lanes'][0]['persisted'] = 2 if issue == 'ack' else 3
                (root / 'trade-state/source-telemetry.json').write_text(json.dumps(raw))
                if issue == 'missing': (root / 'trade-state/source-telemetry.json').unlink()
                if issue == 'malformed': (root / 'trade-state/source-telemetry.json').write_text('invalid json')
                spool = root / 'trade-state/raw-spool-v1/pending/pending.json'
                spool.unlink(missing_ok=True)
                if issue == 'spool': spool.write_text('{}')
                def verify(*args, **kwargs):
                    if issue == 'verify': raise subprocess.CalledProcessError(23, 'verify')
                    return subprocess.CompletedProcess(args, 0, json.dumps(dict(verified_files=1, verified_rows=3)))
                def write(path, value): path.write_text(json.dumps(value))
                namespace = dict(root=root, info=dict(run_id='run'), ev=self.root, config=dict(python=sys.executable, expected_commit='0' * 40),
                                 json=json, hashlib=hashlib, subprocess=subprocess, write=write)
                with patch.object(subprocess, 'run', side_effect=verify): exec(block, namespace)
                result = namespace['reconciliation']
                self.assertEqual(result['result'], 'PASS' if issue == 'none' else 'FAIL')
                if issue == 'none':
                    self.assertEqual((result['received'], result['durable_acknowledgments'], result['landed_bytes']), (3, 3, len(data)))
                if issue in ('missing', 'malformed'):
                    self.assertEqual(namespace['final_raw'], {})

    def test_final_per_source_counts_include_records_landed_after_last_sample(self):
        source = (self.root / 'report-live.py').read_text()
        block = source[source.index('last_raw=final_raw;'):source.index('result=dict(cooldown=')]
        lanes = [dict(family='RAW', venue='binance', symbol='BTC', stream='TRADE', received=10, durably_persisted=2)]
        namespace = dict(lanes=lanes, final_raw=dict(lanes=[dict(venue='binance', symbol='BTC', stream='TRADE', received=12, persisted=12)]), final_l2={})
        exec(block, namespace)
        self.assertEqual((lanes[0]['received'], lanes[0]['durably_persisted'], lanes[0]['count_basis']), (12, 12, 'POST_STOP_TELEMETRY'))
        namespace['final_raw'] = {}; exec(block, namespace)
        self.assertIsNone(lanes[0]['durably_persisted'])

    def test_missing_early_evidence_still_writes_operational_failure_receipt(self):
        source = (self.root / 'report-live.py').read_text()
        tree = ast.parse(source)
        helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'report_failure')
        original_errors = []
        def write(file, value):
            with file.open('x') as out: json.dump(value, out)
        namespace = dict(HERE=self.root, write=write, sys=types.SimpleNamespace(__excepthook__=lambda *args: original_errors.append(args)))
        exec(compile(ast.Module(body=[helper], type_ignores=[]), 'report', 'exec'), namespace)
        error = FileNotFoundError('missing telemetry')
        namespace['report_failure'](FileNotFoundError, error, None)
        receipt = json.loads((self.root / 'report-failure.json').read_text())
        self.assertEqual((receipt['assessment'], receipt['classification']), ('FAIL', 'REPORT_EVIDENCE_FAILED'))
        self.assertEqual(original_errors, [(FileNotFoundError, error, None)])

    @unittest.skipUnless(sys.platform == 'linux' and os.environ.get('CANARY_SYSTEMD_TEST') == '1', 'opt-in isolated systemd claim')
    def test_real_systemd_claim_is_readable_under_restrictive_umask(self):
        self.root.chmod(0o755)
        root=self.root/'claim';root.mkdir(mode=0o755)
        target='canary-claim-'+uuid.uuid4().hex+'.service'
        cfg=dict(target=target,evidence=str(root),capture_window=str(root/'window.json'),collector_config=str(root/'collector.json'))
        (root/'cfg.json').write_text(json.dumps(cfg))
        (root/'collector.json').write_text(json.dumps(dict(run_id='synthetic',duration_ms=120000)))
        (root/'EXPLICIT-LIVE-APPROVAL').write_text(target+'\n')
        reader=root/'reader.py';reader.write_text("import json,pathlib,sys;v=json.loads(pathlib.Path(sys.argv[1]).read_text());assert v['run_id']=='synthetic'\n")
        # Nobody has no market configuration, imports or connections. This exercises
        # the privileged claim and then drops to a real unprivileged Linux identity.
        try:
            subprocess.run(['systemd-run','--quiet','--wait','--unit='+target,'-p','Type=exec',
                '-p','User=nobody','-p','Group=nogroup','-p','UMask=0077','-p','ProtectSystem=strict',
                '-p','ReadWritePaths='+str(root),'-p','NoNewPrivileges=yes',
                '-p','ExecStartPre=+'+' '.join([sys.executable,'-B',str(self.root/'guard.py'),'claim',str(root/'cfg.json')]),
                sys.executable,'-B',str(reader),str(root/'window.json')],check=True,timeout=10)
            info=(root/'window.json').stat()
            self.assertEqual((info.st_uid,info.st_mode & 0o777),(0,0o444))
            self.assertTrue((root/'STARTED-ONCE').exists())
            state=subprocess.check_output(['systemctl','show',target,'-p','MainPID,ControlPID,ControlGroup'],text=True)
            self.assertEqual(set(state.splitlines()),{'MainPID=0','ControlPID=0','ControlGroup='})
        finally:
            subprocess.run(['systemctl','stop',target],check=False,timeout=5)
            subprocess.run(['systemctl','reset-failed',target],check=False,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    @unittest.skipUnless(sys.platform == 'linux' and os.environ.get('CANARY_SYSTEMD_TEST') == '1', 'opt-in local synthetic systemd processes')
    def test_real_systemd_descendants_drain_and_direct_finalization(self):
        for mode in ('graceful', 'planned', 'stubborn', 'finalizer-failure'):
            with self.subTest(mode=mode):
                root = self.root / mode; root.mkdir()
                owner = root / 'owner.py'
                owner.write_text('''import json,os,pathlib,signal,subprocess,sys,time
r=pathlib.Path(sys.argv[1]);mode=sys.argv[2]
acq=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])
writer=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],start_new_session=True)
(r/'pids.json').write_text(json.dumps([os.getpid(),acq.pid,writer.pid]))
def stop(*_):
 (r/'term').write_text('TERM')
 if mode=='stubborn':return
 acq.terminate();acq.wait()
 assert writer.poll() is None
 time.sleep(.15)
 (r/'durable').write_text('3 synthetic records')
 writer.terminate();writer.wait()
 sys.exit(143)
signal.signal(signal.SIGTERM,stop)
if mode=='planned':signal.signal(signal.SIGUSR2,stop)
while True:time.sleep(.01)
''')
                finalizer = root / 'finalize.py'
                finalizer.write_text('''import json,os,pathlib,sys,time
r=pathlib.Path(sys.argv[1]);mode=sys.argv[2]
group=next(x[3:] for x in pathlib.Path('/proc/self/cgroup').read_text().splitlines() if x.startswith('0::'))
pids=(pathlib.Path('/sys/fs/cgroup')/group.lstrip('/')/'cgroup.procs').read_text().split()
assert pids==[str(os.getpid())],pids
(r/'finalizing').write_text('direct')
time.sleep(.15)
if mode=='finalizer-failure':sys.exit(23)
(r/'finalized').write_text('complete')
''')
                target = 'canary-synthetic-' + uuid.uuid4().hex + '.service'
                cfg = dict(target=target, evidence=str(root), duration_seconds=8, shutdown_seconds=2 if mode == 'stubborn' else 120)
                if mode=='planned':
                    window=root/'window.json'; now=time.monotonic()*40
                    window.write_text(json.dumps(dict(start_monotonic=now,deadline_monotonic=now+8,duration_ms=8000,target=target)))
                    cfg['capture_window']=str(window)
                cfg_file = root / 'guard.json'; cfg_file.write_text(json.dumps(cfg))
                shim = root / 'guard-fixture.py'
                shim.write_text('''import json,pathlib,subprocess,sys,time,types
source=pathlib.Path(sys.argv[1]).read_text();pos=source.index("if __name__ == '__main__':")
ns={'__name__':'fixture','__file__':sys.argv[1]};exec(source[:pos],ns)
class Telemetry:
 topology={}
 def __init__(self,c):pass
 def temperatures(self):return {'cpu_c':{'package':78}}
 def sample(self,t):return dict(t,power_w=1)
ns['Telemetry']=Telemetry
ns['subprocess']=types.SimpleNamespace(run=lambda args,**kw: subprocess.CompletedProcess(args,0) if args[:2]==['systemctl','is-active'] else subprocess.run(args,**kw),check_output=subprocess.check_output)
ns['time']=types.SimpleNamespace(monotonic=lambda:time.monotonic()*40,sleep=lambda _:time.sleep(.01))
ns['notify']=lambda _:None
ns['__name__']='__main__';sys.argv=['guard.py','watch',sys.argv[2]]
exec(source[pos:],ns)
''')
                guard = subprocess.Popen([sys.executable, '-B', str(shim), str(self.root / 'guard.py'), str(cfg_file)])
                try:
                    subprocess.run(['systemd-run', '--quiet', '--unit=' + target, '-p', 'Type=exec', '-p', 'KillMode=mixed',
                                    '-p', 'TimeoutStopSec=2s', '-p', 'RuntimeMaxSec=10s',
                                    '-p', 'StandardError=append:' + str(root / 'stderr.log'),
                                    '-p', 'ExecStopPost=' + ' '.join([sys.executable, '-B', str(finalizer), str(root), mode]),
                                    sys.executable, '-B', str(owner), str(root), mode], check=True)
                    wait_for(lambda: (root / 'pids.json').exists())
                    self.assertEqual(guard.wait(timeout=10), 0)
                    if mode != 'stubborn': self.assertTrue((root / 'finalizing').exists(), (root / 'stderr.log').read_text())
                    events = [json.loads(x) for x in (root / 'guard.jsonl').read_text().splitlines()]
                    self.assertTrue(any(x['event'] == 'TARGET_CLEAN' for x in events))
                    if mode == 'stubborn':
                        self.assertFalse((root / 'durable').exists())
                        self.assertTrue(any(x['event'] == 'GUARD_HARD_DEADLINE' for x in events))
                    else:
                        self.assertTrue((root / 'durable').exists())
                        self.assertFalse(any(x['event'] == 'GUARD_HARD_DEADLINE' for x in events))
                    self.assertEqual((root / 'finalized').exists(), mode in ('graceful','planned'))
                    pids = json.loads((root / 'pids.json').read_text())
                    wait_for(lambda: all(not Path('/proc', str(pid)).exists() for pid in pids))
                    state = subprocess.check_output(['systemctl', 'show', target, '-p', 'MainPID,ControlPID,ControlGroup'], text=True)
                    self.assertEqual(set(state.splitlines()), {'MainPID=0', 'ControlPID=0', 'ControlGroup='})
                finally:
                    subprocess.run(['systemctl', 'stop', target], check=False, timeout=5)
                    if guard.poll() is None: guard.kill()
                    guard.wait()
                    subprocess.run(['systemctl', 'reset-failed', target], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    unittest.main()
