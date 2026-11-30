"""Scan tracked and nonignored release candidates; never print suspected secrets.

This is a mechanical guard, not semantic approval of strategies or datasets.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
RULES = {
    'private-key': re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
    'github-token': re.compile(r'gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}'),
    'aws-key': re.compile(r'AKIA[A-Z0-9]{16}'),
    'personal-windows-path': re.compile(r'[A-Za-z]:[\\/](?:Users[\\/][^\\/\s]+|microstructure[\\/])'),
    'personal-home': re.compile(r'/ho' + r'me/(?!example(?:/|\b)|user(?:/|\b))[^/\s]+/'),
    'private-host': re.compile('alien' + 'ware', re.I),
    'private-repository': re.compile('microstructure-discovery-' + 'factory'),
}
GENERATED = {'.parquet', '.duckdb', '.sqlite', '.sqlite3', '.pkl', '.pickle', '.pt', '.pth', '.onnx'}


def files(root):
    result = subprocess.check_output(['git', '-c', f'safe.directory={root.as_posix()}', '-C', str(root),
        'ls-files', '-z', '--cached', '--others', '--exclude-standard'])
    return sorted(set(result.decode().split('\0')) - {''})


def scan(root, names):
    root = root.resolve()
    findings = []
    for name in names:
        path = root / name
        if not path.exists():
            continue  # An unstaged deletion is not a release file.
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            findings.append(dict(path=name, rule='linked-or-escaping-file'))
            continue
        if path.suffix.lower() in GENERATED:
            findings.append(dict(path=name, rule='private-or-generated-asset'))
        if path.name.startswith('.env') and path.name != '.env.example':
            findings.append(dict(path=name, rule='environment-file'))
        data = path.read_bytes()
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            findings.append(dict(path=name, rule='binary-requires-review'))
            continue
        for rule, pattern in RULES.items():
            for match in pattern.finditer(text):
                findings.append(dict(path=name, line=text.count('\n', 0, match.start())+1, rule=rule))
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    args = parser.parse_args()
    root = args.root.resolve()
    names = files(root)
    findings = scan(root, names)
    print(json.dumps(dict(files_scanned=len(names), findings=findings,
        semantic_review='REQUIRED: inspect private parameters, embedded results and provenance manually'), indent=2))
    return bool(findings)


if __name__ == '__main__':
    raise SystemExit(main())
