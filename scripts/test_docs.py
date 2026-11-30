import tempfile
import unittest
from pathlib import Path
from check_docs import broken_links


class DocsTests(unittest.TestCase):
    def test_relative_links_and_code_examples(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'ok.md').write_text('hello')
            (root/'readme.md').write_text('[ok](ok.md#anchor) [bad](gone.md) [web](https://example.com)\n```\n[x](ignored.md)\n```')
            self.assertEqual(broken_links(root,['readme.md']),['readme.md: gone.md'])
