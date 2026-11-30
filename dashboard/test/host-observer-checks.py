import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('dashboard_host_observer', Path(__file__).parents[1] / 'host-observer.py')
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)


class ObserverChecks(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'Linux du allocation CLI; exercised by Ubuntu CI')
    def test_allocation_cli_emits_own_receipt_without_host_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); hot = root / 'hot'; factual = hot / 'factual'
            factual.mkdir(parents=True); (factual / 'example').write_bytes(b'x' * 4096)
            config = root / 'config.json'
            config.write_text(json.dumps({'hot_root': str(hot), 'footprint_roots': {'factual': str(factual)}}))
            result = observer.subprocess.run([sys.executable, '-B', str(Path(observer.__file__)),
                '--footprints-only', '--config', str(config), '--output-root', str(root / 'out')],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads((root / 'out' / 'footprints.json').read_text())
            self.assertEqual(receipt['authority'], 'READ_ONLY_DIRECTORY_ALLOCATION')
            self.assertGreaterEqual(receipt['footprints']['factual']['allocated_bytes'], 4096)
            self.assertFalse((root / 'out' / 'host.json').exists())

    def test_clock_fallback_preserves_source_and_unknown_offset(self):
        def run(args):
            if args[0] == 'chronyc':
                raise observer.subprocess.CalledProcessError(1, args)
            return 'yes\n'
        clock = observer.clock_sample(run)
        self.assertEqual(clock['state'], 'SYNCED')
        self.assertEqual(clock['source'], 'kernel NTP synchronization')
        self.assertIsNone(clock['offset_seconds'])
        def unavailable(args):
            raise OSError('unavailable')
        self.assertEqual(observer.clock_sample(unavailable)['state'], 'UNKNOWN')

    def test_bounded_tail_and_stale_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'guard.jsonl'
            row = {'event': 'THERMAL_SAMPLE', 'at': '2026-10-16T12:00:00+00:00', 'sample': {'cpu_c': {'package': 65}}}
            path.write_bytes(b'x' * 1000000 + b'\n' + json.dumps(row).encode() + b'\n{"partial":')
            now = observer.datetime.datetime.fromisoformat(row['at']).timestamp()
            self.assertEqual(observer.guard_sample(path, now + 1)['sample']['cpu_c']['package'], 65)
            with self.assertRaisesRegex(ValueError, 'STALE'):
                observer.guard_sample(path, now + 11)

    def test_baseline_survives_process_restart_and_resets_on_mount_change(self):
        state = {}
        first = {'identity': 'mount-a', 'used_bytes': 10}
        observer.update_storage_history(state, first, 100000)
        self.assertIsNone(first['growth_24h_bytes'])
        restored = json.loads(json.dumps(state))
        later = {'identity': 'mount-a', 'used_bytes': 7}
        observer.update_storage_history(restored, later, 100000 + 86400)
        self.assertEqual(later['growth_24h_bytes'], -3)
        replacement = {'identity': 'mount-b', 'used_bytes': 500}
        restored['footprints_at'] = 1
        observer.update_storage_history(restored, replacement, 100000 + 86430)
        self.assertIsNone(replacement['growth_24h_bytes'])
        self.assertNotIn('footprints_at', restored)

    def test_allocations_are_cached_bounded_and_never_scan_outside_hot_mount(self):
        with tempfile.TemporaryDirectory() as directory:
            hot = Path(directory); factual = hot / 'facts'; factual.mkdir()
            calls = []
            def run(args, timeout):
                calls.append((args, timeout))
                return '4096\t' + str(factual) + '\n'
            config = {'hot_root': str(hot), 'footprint_roots': {'factual': str(factual), 'staging': '/'}}
            state = {}
            result = observer.footprint_sample(config, state, 100000, run)
            self.assertEqual(result['factual']['allocated_bytes'], 4096)
            self.assertEqual(result['staging']['state'], 'UNAVAILABLE')
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], 15)
            self.assertIn('-sx', calls[0][0])
            observer.footprint_sample(config, state, 100030, run)
            self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
