"""Only the existing Linux owner/supervisor with synthetic children; no feeds or certification execution."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'runtime/scripts'))
if sys.platform == 'linux':
    import linux_collector as collector
    import owned_lifetime_state as lifetime


@unittest.skipUnless(sys.platform == 'linux', 'Linux lifecycle adapter requires Linux')
class ReporterIsolation(unittest.TestCase):
    def check_failure(self, mode):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as patches:
            root = Path(temporary)
            runtime, factual = root / 'runtime', root / 'factual'
            runtime.mkdir(); factual.mkdir()
            run = factual / 'synthetic-run'; run.mkdir()
            certificate = run / 'v2-run-certificate.json'
            # An opaque existing verdict sentinel, never a fabricated accepted native certificate.
            certificate.write_text('{"synthetic_sentinel":"DO_NOT_CHANGE","verdict":"FAIL"}')
            facts = run / 'facts.sentinel'; facts.write_bytes(b'unchanged synthetic factual bytes')
            before = {p.name: p.read_bytes() for p in run.iterdir()}
            config = {'runtime_root': str(runtime), 'factual_root': str(factual), 'run_id': 'synthetic-run',
                      'operation': 'capture', 'shutdown_seconds': 1, 'service_unit': 'synthetic.service',
                      'node': sys.executable, 'python': sys.executable, 'temporary_root': str(root)}
            info = {'MainPID': str(os.getpid()), 'InvocationID': 'test', 'ControlGroup': '/synthetic.service', 'KillMode': 'mixed'}
            identity = dict(mount_id='7', device='8:1', uuid='synthetic', fstype='ext4')
            patches.enter_context(patch.object(collector, 'preflight', return_value={'result': 'PASS', 'storage': identity}))
            original_popen = subprocess.Popen
            def launch(args, **kwargs):
                if '--probe' in args:
                    args = [sys.executable, '-c', 'print(' + repr(json.dumps({'result': 'PASS', **identity})) + ')']
                return original_popen(args, **kwargs)
            patches.enter_context(patch.object(collector.subprocess, 'Popen', side_effect=launch))
            patches.enter_context(patch.object(collector, 'systemd_properties', return_value=info))
            patches.enter_context(patch.object(collector, 'control_group', return_value='/synthetic.service'))
            patches.enter_context(patch.dict(os.environ, {'INVOCATION_ID': 'test'}))
            # Native validation is stubbed identically in baseline/failure runs. Real supervisor runs.
            patches.enter_context(patch.object(collector, 'native_terminal', return_value={'verdict': 'PASS'}))
            driver = "import pathlib,time; time.sleep(.2); pathlib.Path('progress').write_text('capture and persistence continued')"
            patches.enter_context(patch.object(collector, 'command', return_value=[sys.executable, '-c', driver]))
            # No reporter: establish the same owner/lifecycle result before comparing failure.
            patches.enter_context(patch.object(collector, 'REPO', root))
            self.assertEqual(collector.run(config), 0)
            baseline = lifetime.read(runtime / lifetime.read(runtime / 'active.json')['attempt'] / 'lifecycle.json')
            runtime = root / 'runtime-with-reporter'; runtime.mkdir()
            config['runtime_root'] = str(runtime)
            (root / 'progress').unlink()
            reporter = subprocess.Popen([shutil.which('node'), str(ROOT / 'monitoring/test/reporter-child.mjs'), mode],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                # communicate through a bounded helper; avoid an unbounded readline if the child breaks.
                import selectors
                with selectors.DefaultSelector() as selector:
                    selector.register(reporter.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=8), 'reporter readiness timeout')
                ready = json.loads(reporter.stdout.readline())
                self.assertEqual(ready['failures'], 1); self.assertEqual(ready['state'], 'DEGRADED')
                self.assertEqual(collector.run(config), 0)
                self.assertIsNone(reporter.poll())
                state = runtime / lifetime.read(runtime / 'active.json')['attempt']
                receipt = lifetime.read(state / 'lifecycle.json')
                for key in ('status', 'exit_code', 'driver_exit_code', 'signal', 'forced', 'native_terminal'):
                    self.assertEqual(receipt[key], baseline[key])
                self.assertEqual(receipt['status'], 'COMPLETED'); self.assertIsNone(receipt['signal'])
                self.assertFalse((state / 'external-terminal.json').exists())
                self.assertEqual({p.name: p.read_bytes() for p in run.iterdir()}, before)
                self.assertEqual((root / 'progress').read_text(), 'capture and persistence continued')
            finally:
                reporter.terminate()
                try: reporter.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    reporter.kill(); reporter.communicate(timeout=5)

    def test_endpoint_down(self): self.check_failure('down')
    def test_dns_failure(self): self.check_failure('dns')
    def test_timeout(self): self.check_failure('timeout')
    def test_invalid_auth(self): self.check_failure('auth')


if __name__ == '__main__':
    unittest.main()
