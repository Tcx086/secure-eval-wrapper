"""Validate relative Markdown file links in the current release inventory."""
from pathlib import Path
import re
from urllib.parse import unquote
from public_boundary import ROOT, files


def broken_links(root, names):
    broken = []
    for name in names:
        path = root / name
        if path.suffix != '.md' or not path.is_file():
            continue
        text = re.sub(r'```.*?```', '', path.read_text(encoding='utf-8'), flags=re.S)
        for target in re.findall(r'\[[^\]]*\]\(([^)]+)\)', text):
            target = target.split('#',1)[0].strip('<>')
            if not target or re.match(r'\w+:',target):
                continue
            if not (path.parent/unquote(target)).exists():
                broken.append(f'{name}: {target}')
    return broken


if __name__ == '__main__':
    broken = broken_links(ROOT, files(ROOT))
    print('\n'.join(broken) if broken else 'Relative Markdown file links passed (anchors and remote URLs not checked).')
    raise SystemExit(bool(broken))
