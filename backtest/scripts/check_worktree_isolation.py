"""Snapshot canonical main, including ignored files and reachable junction targets.

Use snapshot before feature tests, then compare afterwards. Git's shared administrative
directory is excluded; worktree content, file times, and directory times are checked.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path


def snapshot(root):
    result, visited = {}, set()

    def visit(path):
        resolved = Path(path).resolve()
        if resolved in visited:
            return
        visited.add(resolved)
        stat = os.stat(path)
        result[str(path)] = ['directory', stat.st_mtime_ns, stat.st_ctime_ns]
        with os.scandir(path) as entries:
            for child in sorted(entries, key=lambda entry: entry.name):
                if child.name == '.git':
                    continue
                if child.is_dir():
                    visit(child.path)
                else:
                    stat = child.stat()
                    with open(child.path, 'rb') as stream:
                        hashed = hashlib.file_digest(stream, 'sha256').hexdigest()
                    result[child.path] = ['file', stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, hashed]
                if len(result) % 10000 == 0:
                    print(f'snapshot {len(result)} entries: {child.path}', flush=True)
    visit(root.resolve())
    return result


def differences(before, after):
    return {'created': sorted(after.keys() - before.keys()),
            'deleted': sorted(before.keys() - after.keys()),
            'modified': sorted(k for k in before.keys() & after.keys() if before[k] != after[k])}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['snapshot', 'compare'])
    parser.add_argument('--main', type=Path, required=True)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    current = snapshot(args.main)
    if args.mode == 'snapshot':
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        args.baseline.write_text(json.dumps(current, indent=2), encoding='utf-8')
        print(json.dumps({'snapshot_entries': len(current)}))
    else:
        changes = differences(json.loads(args.baseline.read_text(encoding='utf-8')), current)
        result = {'verdict': 'FAIL' if any(changes.values()) else 'PASS',
                  'checked_entries': len(current), **changes}
        if args.output:
            args.output.write_text(json.dumps(result, indent=2), encoding='utf-8')
        print(json.dumps(result))
        raise SystemExit(result['verdict'] != 'PASS')
