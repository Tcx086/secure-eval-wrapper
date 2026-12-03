import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('boundary', Path(__file__).with_name('public_boundary.py'))
boundary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boundary)


class BoundaryTests(unittest.TestCase):
    def test_nested_notebook_and_generated_output_are_scanned_without_echoing_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            secret='ghp_'+'x'*36
            (root/'notebook.ipynb').write_text('{"outputs":["'+secret+'"]}')
            (root/'weights.pt').write_bytes(b'\xff')
            findings=boundary.scan(root,['notebook.ipynb','weights.pt'])
            self.assertEqual({f['rule'] for f in findings}, {'github-token','private-or-generated-asset','binary-requires-review'})
            self.assertNotIn(secret,str(findings))

    def test_generic_source_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'example.py').write_text('price = 100\n')
            self.assertEqual(boundary.scan(root,['example.py']),[])

    def test_research_path_alone_is_not_a_private_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'research').mkdir()
            (root/'research'/'validator.py').write_text('def valid(value): return value > 0\n')
            self.assertEqual(boundary.scan(root,['research/validator.py']),[])

    def test_root_is_canonicalized_before_containment_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'nested').mkdir()
            (root/'example.py').write_text('price = 100\n')
            self.assertEqual(boundary.scan(root/'nested'/'..',['example.py']),[])

    def test_traversal_remains_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'nested').mkdir()
            (root/'outside.py').write_text('price = 100\n')
            self.assertEqual(boundary.scan(root/'nested',['../outside.py']),
                [dict(path='../outside.py',rule='linked-or-escaping-file')])
