from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
ALLOWED_ARTIFACT = "artifacts/_PURPOSE.md"
FORBIDDEN_SUFFIXES = {
    ".db",
    ".duckdb",
    ".feather",
    ".parquet",
    ".pickle",
    ".pkl",
    ".sqlite",
    ".sqlite3",
    ".zip",
}
SENSITIVE_MARKERS = (
    "alpha" + "01",
    "alpha" + "02",
    "alpha" + "03",
    "alpha" + "01_" + "live" + "_like",
    "live" + "_like",
    chr(72) + chr(53),
)
LOCAL_PATH_MARKERS = (
    "E:" + chr(92) + "microstructure",
    "E:" + "/" + "microstructure",
)
WINDOWS_ABSOLUTE_PATH = re.compile(r"(?i)(?:^|[\s'\"`(])\w:[\\/][^\s'\"`)]*")
USER_POSIX_PATH = re.compile(r"/(?:home|Users)/[^/\s]+/", re.IGNORECASE)
SECRET_PATTERNS = (
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)
MAX_TRACKED_BYTES = 1_000_000
NORMALIZED_TRADE_EXPORT_SCHEMA_MARKER = b"workstation-normalized-trade-export-bundle-v1"
NORMALIZED_TRADE_EXPORT_KIND_MARKER = b'"kind"'
FORBIDDEN_D4_OUTPUT_MARKERS = tuple(
    value.casefold() for value in (
        "LONG" + "_VOL", "SHORT" + "_VOL", "BUY" + "_STRADDLE",
        "SELL" + "_STRADDLE", "TRADE" + "_PROPOSAL", "HEDGE" + "_TARGET",
        "POSITION" + "_SIZE", "EXPECTED" + "_PNL", "SHARPE",
    )
)


def publication_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=REPOSITORY_ROOT,
        check=True,
        capture_output=True,
    )
    return [REPOSITORY_ROOT / value for value in result.stdout.decode().split("\0") if value]


def main() -> int:
    errors: list[str] = []
    files = publication_files()
    if not files:
        errors.append("repository has no publication-candidate files")
    for path in files:
        relative = path.relative_to(REPOSITORY_ROOT).as_posix()
        lowered = relative.lower()
        if lowered.startswith("artifacts/") and relative != ALLOWED_ARTIFACT:
            errors.append(f"generated artifact is tracked: {relative}")
        if lowered.startswith(".vendor/"):
            errors.append(f"vendored runtime is tracked: {relative}")
        if path.suffix.lower() in FORBIDDEN_SUFFIXES:
            errors.append(f"private data/archive extension is tracked: {relative}")
        size = path.stat().st_size
        if size > MAX_TRACKED_BYTES:
            errors.append(f"unexpected large tracked file ({size} bytes): {relative}")
        payload = path.read_bytes()
        if (
            path.suffix.lower() == ".json"
            and NORMALIZED_TRADE_EXPORT_SCHEMA_MARKER in payload
            and NORMALIZED_TRADE_EXPORT_KIND_MARKER in payload
        ):
            errors.append(f"normalized trade export artifact is tracked: {relative}")
        if b"\0" in payload:
            errors.append(f"unexpected binary tracked file: {relative}")
            continue
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            errors.append(f"tracked text file is not UTF-8: {relative}")
            continue
        folded = text.casefold()
        if lowered.startswith("discovery/options/"):
            for marker in FORBIDDEN_D4_OUTPUT_MARKERS:
                if marker in folded:
                    errors.append(f"forbidden D4 trading output marker {marker!r} in {relative}")
        for marker in (*SENSITIVE_MARKERS, *LOCAL_PATH_MARKERS):
            if marker.casefold() in folded:
                errors.append(f"sensitive marker {marker!r} in {relative}")
        if WINDOWS_ABSOLUTE_PATH.search(text):
            errors.append(f"absolute Windows path in {relative}")
        if USER_POSIX_PATH.search(text):
            errors.append(f"user-specific POSIX path in {relative}")
        for pattern in SECRET_PATTERNS:
            if pattern.search(text):
                errors.append(f"credential-like content in {relative}")

    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(f"publication containment PASS ({len(files)} candidate files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
