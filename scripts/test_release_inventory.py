from pathlib import Path
import tempfile
import unittest
from release_inventory import inventory


class InventoryTests(unittest.TestCase):
    def test_self_exclusion_and_mutation_detection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'code.py').write_bytes(b'original\n')
            (root / 'RELEASE_FILES.json').write_bytes(b'old inventory')
            names = ['RELEASE_FILES.json', 'code.py', 'deleted.py', 'code.py']
            before = inventory(root, names)
            self.assertEqual([f['path'] for f in before['files']], ['code.py'])
            (root / 'code.py').write_bytes(b'modified\n')
            self.assertNotEqual(inventory(root, names), before)
