"""Sensor read failures cannot erase the remaining advisory heartbeat."""
import errno
import json
import types
from unittest.mock import Mock
import importlib.machinery
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader('mce_heartbeat', str(Path(__file__).with_name('mce-heartbeat.py')))
spec = importlib.util.spec_from_loader(loader.name, loader)
heartbeat = importlib.util.module_from_spec(spec)
loader.exec_module(heartbeat)


class HeartbeatSensors(unittest.TestCase):
    def test_unavailable_gpu_and_disappeared_sensor_retain_cpu_and_error_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            paths = [root / ('hwmon' + str(i)) / 'temp1_input' for i in range(3)]
            for path in paths:
                path.parent.mkdir();path.write_text('54000\n')
            original = Path.read_text
            def read(path, *args, **kwargs):
                if path == paths[1]: raise OSError(errno.EINVAL, 'GPU unavailable')
                if path == paths[2]: raise FileNotFoundError(errno.ENOENT, 'Removed sensor')
                return original(path, *args, **kwargs)
            with patch.object(Path, 'read_text', read):
                values, errors, status = heartbeat.read_thermal(root)
            self.assertEqual(values, {str(paths[0]): '54000'})
            self.assertEqual(status, 'PARTIAL')
            self.assertEqual(errors[str(paths[1])]['errno'], errno.EINVAL)
            self.assertEqual(errors[str(paths[2])]['errno'], errno.ENOENT)

    def test_complete_heartbeat_records_partial_sensors_and_write_failure_propagates(self):
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);(base/'guard').mkdir()
            native=types.SimpleNamespace(BASE=base, OWNER='owner', GUARD='guard',
                require=lambda ok,message: self.assertTrue(ok,message), manifest=Mock(),
                Control=lambda _:types.SimpleNamespace(boot='fixture-boot',spec=lambda:{'session_id':'fixture'}),
                stamp=lambda:'2026-10-22T18:00:00Z', properties=lambda unit:{'Id':unit,'ActiveState':'active'},
                save=lambda path,value:path.write_text(json.dumps(value)))
            sensors=({'cpu':'54000'},{'gpu':{'error_type':'OSError','errno':errno.EINVAL}},'PARTIAL')
            with patch.object(heartbeat.os,'geteuid',return_value=0), patch.object(heartbeat,'read_thermal',return_value=sensors), patch('builtins.print'):
                value=heartbeat.emit(native)
                self.assertEqual(json.loads((base/'guard/heartbeat.json').read_text()),value)
                self.assertEqual(json.loads((base/'guard/heartbeat-2026-10-22.jsonl').read_text()),value)
                self.assertEqual(value['thermal_status'],'PARTIAL')
                self.assertEqual(value['thermal_errors']['gpu']['errno'],errno.EINVAL)
                native.save=Mock(side_effect=OSError(errno.ENOSPC,'No space'))
                with self.assertRaises(OSError):heartbeat.emit(native)

    def test_no_sensors_is_unavailable_and_programming_errors_are_not_swallowed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(heartbeat.read_thermal(root), ({}, {}, 'UNAVAILABLE'))
            path = root / 'hwmon0/temp1_input';path.parent.mkdir();path.write_text('50000')
            self.assertEqual(heartbeat.read_thermal(root), ({str(path): '50000'}, {}, 'COMPLETE'))
            with patch.object(Path, 'read_text', side_effect=RuntimeError('fixture bug')), self.assertRaises(RuntimeError):
                heartbeat.read_thermal(root)


if __name__ == '__main__':
    unittest.main()
