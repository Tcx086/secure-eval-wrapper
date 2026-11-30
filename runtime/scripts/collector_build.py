"""Prepare compiled Collector code once; verify its identity without compiling at start."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

REPO = Path(__file__).resolve().parents[2]
OUTPUTS = ("runtime/dist", "workstation/dist")
LOCKS = ("runtime/package-lock.json", "workstation/package-lock.json")
ENTRYPOINTS = ("runtime/dist/src/cli.js", *(f"workstation/dist/{name}.mjs" for name in
    ("normalized-public-feed-cli", "specialized-public-feed-cli", "l2-production-worker-cli")))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(root, *args):
    return subprocess.check_output(["git", "-c", f"safe.directory={root.as_posix()}", *args], cwd=root, text=True).strip()


def identity(root):
    files = sorted(path for folder in OUTPUTS for path in (root / folder).rglob("*")
                   if path.is_file() and path.suffix in (".js", ".mjs"))
    for relative in ENTRYPOINTS:
        if not (root / relative).is_file():
            raise ValueError(f"missing compiled entrypoint: {relative}")
    if any(path.is_symlink() or not path.resolve().is_relative_to(root.resolve()) for path in files):
        raise ValueError("linked build output")
    artifacts = {path.relative_to(root).as_posix(): digest(path) for path in files}
    return {"schema_version": "collector-build-v1", "source_sha": git(root, "rev-parse", "HEAD"),
            "source_diff_sha256": hashlib.sha256(git(root, "diff", "HEAD", "--", "runtime", "workstation").encode()).hexdigest(),
            "lockfiles": {name: digest(root / name) for name in LOCKS}, "artifacts": artifacts,
            "artifact_sha256": hashlib.sha256(json.dumps(artifacts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


def verify(root=REPO, expected_commit=None):
    receipt = json.loads((root / "runtime/dist/collector-build.json").read_text(encoding="utf-8"))
    if receipt != identity(root) or expected_commit is not None and receipt["source_sha"] != expected_commit:
        raise ValueError("Collector build/source/lockfile identity mismatch; rebuild the exact release")
    return receipt


def build(root=REPO):
    for folder in OUTPUTS:
        target = root / folder
        if target.is_symlink() or not target.resolve().is_relative_to(root.resolve()):
            raise ValueError("unsafe build output directory")
        if target.exists():
            shutil.rmtree(target)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    for component, script in (("runtime", "build"), ("workstation", "build:production")):
        subprocess.run([npm, "run", script], cwd=root / component, check=True)
    receipt = identity(root)
    (root / "runtime/dist/collector-build.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("build", "verify"))
    args = parser.parse_args()
    result = build() if args.operation == "build" else verify()
    print(json.dumps({key: result[key] for key in ("source_sha", "artifact_sha256")}))
