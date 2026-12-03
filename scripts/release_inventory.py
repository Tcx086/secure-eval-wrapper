"""Write or verify SHA-256 hashes for current public release candidates."""
import argparse
import hashlib
import json
from public_boundary import ROOT, files


def inventory(root, names):
    return {'schema_version': 1, 'algorithm': 'sha256',
            'excludes': ['RELEASE_FILES.json'],
            'files': [{'path': name, 'sha256': hashlib.sha256((root / name).read_bytes()).hexdigest()}
                      for name in sorted(set(names))
                      if name != 'RELEASE_FILES.json' and (root / name).is_file()]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    expected = inventory(ROOT, files(ROOT))
    target = ROOT / 'RELEASE_FILES.json'
    if args.check:
        if not target.exists() or json.loads(target.read_text()) != expected:
            parser.exit(1, 'Release inventory differs; run python scripts/release_inventory.py\n')
        print(f"Release inventory verified: {len(expected['files'])} files")
    else:
        target.write_bytes((json.dumps(expected, indent=2) + '\n').encode())
        print(f"Release inventory written: {len(expected['files'])} files")


if __name__ == '__main__':
    main()
