import tempfile
import unittest
from pathlib import Path
from demo import run


class DemoTest(unittest.TestCase):
    def test_reproducible_landing_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            first = run(Path(directory) / "one")
            second = run(Path(directory) / "two")
            self.assertEqual(first, second)
            with self.assertRaises(FileExistsError):
                run(Path(directory) / "one")
