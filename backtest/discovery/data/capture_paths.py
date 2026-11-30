"""Shared physical names and side-effect-free capture admission. No factual identity changes."""
from pathlib import Path, PurePosixPath, PureWindowsPath
import json
import ntpath
import os
import re
import sys

U64_MAX = (1 << 64) - 1
WINDOWS_PID_MAX = (1 << 32) - 1
WINDOWS_FILE_LIMIT = 259  # UTF-16 units, excluding NUL; ordinary APIs only.
WINDOWS_DIRECTORY_LIMIT = 247  # Reserve the legacy CreateDirectory 8.3 allowance.
INDEX_PATH = Path("compaction/index/active-parts-v1.sqlite3")
FEED_PATH = Path("compaction/marker-hints-v1.jsonl")
INTENTS = Path("compaction/publications")


def l2_part_relative(dataset, venue, symbol, date, minimum, maximum, digest):
    prefix = "l2/schema_v1" if dataset == "frames" else f"{dataset}/schema_v1"
    return f"{prefix}/venue={venue}/symbol={symbol}/date={date}/part-{minimum}-{maximum}-{digest[:16]}.parquet"


def python_temporary(target, pid=None):
    return target.with_name(f".{target.name}.{os.getpid() if pid is None else pid}.tmp")


def l2_group_marker(root, digest):
    return root / "commits" / f"group-{digest}.json"


def compaction_job(root, pid, nonce):
    return root / "compaction" / "temp" / f"job-{pid}-{nonce}"


def compact_relative(source_relative, hour, digest):
    return PurePosixPath(source_relative).parent / f"hour={hour[-2:]}" / f"compact-{digest[:24]}.parquet"


def raw_relative(family, venue, market, symbol, date, digest, index):
    folder = (PurePosixPath("observations/schema_v1/TRADE") / venue / market if family == "TRADE"
              else PurePosixPath("facts/schema_v2") / family / venue)
    return (folder / symbol / date / f"{digest}-{index:04d}.parquet").as_posix()


def units(value):
    return len(str(value).encode("utf-16-le")) // 2


def candidates(config, *, windows):
    """Enumerate bounded maxima using the same builders as Parquet publication.

    roots are independently configurable bases; run_id occurs once beneath each
    L2 base. Node supplies its candidates using its atomic temporary-name builder.
    """
    cls = PureWindowsPath if windows else PurePosixPath
    roots = {k: cls(v) for k, v in config["roots"].items()}
    rid = config["run_id"]
    digest = "f" * 64
    rows = []

    def add(key, relative, kind, identity="", atomic=False):
        target = roots[key] / relative
        rows.append(dict(root_key=key, path=str(target), kind=kind, identity=identity))
        if atomic:
            rows.append(dict(root_key=key, path=str(python_temporary(target, WINDOWS_PID_MAX)),
                             kind=kind + "_TEMP", identity=identity))

    dataset = cls(config.get("dataset_suffix", rid + "/parquet"))
    for venue in config["venues"]:
        for symbol in config["symbols"]:
            for kind in ("frames", "controls", "checkpoints"):
                relative = l2_part_relative(kind, venue, symbol, "9999-12-31", U64_MAX, U64_MAX, digest)
                identity = f"{venue}:{symbol}:{kind}"
                add("dataset", dataset / relative, "L2_PARQUET", identity, True)
                add("dataset", dataset / compact_relative(relative, "9999-12-31-23", digest), "L2_COMPACT", identity)
    marker = l2_group_marker(dataset, digest)
    add("dataset", marker, "L2_COMMIT", atomic=True)
    for relative in (f"compaction/commits/{digest}.json", f"{INTENTS.as_posix()}/{digest}.json",
                     "compaction/closed-preparation.json", "compaction/preparation-enabled.json",
                     *(INDEX_PATH.as_posix() + suffix for suffix in ("", "-journal", "-wal", "-shm")),
                     FEED_PATH.as_posix(), "compaction/compaction.lock", "compaction/certification.lock"):
        add("dataset", dataset / relative, "L2_MAINTENANCE", atomic=relative.endswith(".json"))
    job = compaction_job(dataset, WINDOWS_PID_MAX, U64_MAX)
    add("dataset", job / "output.parquet", "L2_COMPACTION_TEMP")
    # DuckDB 1.x temporary_file_manager: DEFAULT is the longest buffer-size name;
    # file/block indices are uint64. Include both grouped and oversized spill files.
    for filename in (f"duckdb_temp_storage_DEFAULT-{U64_MAX}.tmp", f"duckdb_temp_block-{U64_MAX}.block"):
        add("dataset", job / "spill" / filename, "DUCKDB_SPILL")
    if "run" in roots:
        for relative in (f"certification/{digest}/certificate.json", f"certification/{digest}/checkpoint.json",
                         f"certification/{digest}/freeze.json", f"certification/{digest}/seal.json",
                         f"certification/content-audit-{digest}.json",
                         f"hours/{U64_MAX}/frontier-parts/{U64_MAX}.json",
                         *(f"hours/{U64_MAX}/{name}.json" for name in ("plan", "frontier", "frontier-progress", "preparation-checkpoint", "convergence", "preparation", "pipeline-failure")),
                         f"hours/{U64_MAX}/{digest}/coverage.json", f"hours/{U64_MAX}/{digest}/failure.json",
                         f"mbo/BTC-USD/{U64_MAX}/{digest}.json", f"mbo/snapshots/{digest}.json",
                         "v2-acquisition-terminal.json"):
            add("run", relative, "V2_AUTHORITY", atomic=True)
        for family, venue, market, symbol in config.get("raw_products", []):
            relative = raw_relative(family, venue, market, symbol, "9999-12-31", digest[:32], U64_MAX)
            add("run", cls(config.get("raw_suffix", "raw-data")) / relative, "RAW_PARQUET", f"{venue}:{family}:{symbol}")
        add("run", cls(config.get("raw_suffix", "raw-data")) / ".staging" / digest[:32] / f"{U64_MAX}.tmp", "RAW_STAGING")
    rows.extend(config.get("node_candidates", []))
    return rows


def admit(config, *, platform=None):
    # Also used by standalone Runtime writers, before any spool/run directories.
    if __package__:
        from .linux_storage import admit_paths
    else:
        from linux_storage import admit_paths
    admit_paths(config["roots"].values(), fresh=True)
    platform = sys.platform if platform is None else platform
    windows = platform == "win32"
    rid = config["run_id"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", rid):
        raise ValueError("invalid capture run id")
    rows = candidates(config, windows=windows)
    longest = max(rows, key=lambda r: units(r["path"]))
    result = dict(schema_version="capture-path-admission-v1", platform=platform, run_id=rid,
                  configured_roots=config["roots"], result="PASS", acquisition_started=False,
                  host_supported_maximum=WINDOWS_FILE_LIMIT if windows else None,
                  capability="WINDOWS_ORDINARY_ONLY" if windows else "NATIVE_NON_WINDOWS",
                  long_paths="NOT_QUALIFIED; registry opt-in alone is insufficient" if windows else "NOT_APPLICABLE",
                  longest_expanded_candidate=longest["path"], candidate_length=units(longest["path"]),
                  path_kind=longest["kind"], logical_identity=longest["identity"], candidate_count=len(rows))
    if not windows:
        return result
    budgets = {}
    failures = []
    for key, root in config["roots"].items():
        p = PureWindowsPath(root)
        if not ntpath.isabs(root) or str(p).startswith(("\\\\?\\", "\\\\.\\")):
            raise ValueError("Windows admission requires ordinary absolute paths; extended/device paths are not qualified")
        budgets[key] = dict(root_length=units(p), maximum_safe_root_length=WINDOWS_FILE_LIMIT)
    for row in rows:
        p = PureWindowsPath(row["path"])
        key = row["root_key"]
        root = PureWindowsPath(config["roots"][key])
        p.relative_to(root)  # Every candidate must be scoped to its declared base.
        for candidate, limit, kind in ((p, WINDOWS_FILE_LIMIT, row["kind"]),
                                       (p.parent, WINDOWS_DIRECTORY_LIMIT, row["kind"] + "_DIRECTORY")):
            length = units(candidate)
            budget = limit - (length - units(root))
            budgets[key]["maximum_safe_root_length"] = min(budgets[key]["maximum_safe_root_length"], budget)
            if length > limit:
                failures.append({**row, "path": str(candidate), "candidate_length": length, "limit": limit,
                                 "path_kind": kind, "excess": length-limit})
        for component in p.parts[1:]:
            if units(component) > 255 or re.search(r'[<>:"|?*\x00-\x1f]', component) or component.endswith((" ", ".")) or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", component):
                failures.append(dict(**row, candidate_length=units(p), limit=255,
                                     path_kind="WINDOWS_COMPONENT", excess=max(1, units(component)-255)))
    for key, budget in budgets.items():
        relevant = [r for r in rows if r["root_key"] == key and rid in PureWindowsPath(r["path"]).parts]
        # Includes operator repetition of the run ID in a configured root. The
        # root budget holds run_id fixed; this budget varies all exact ID components.
        contributions = []
        for row in relevant:
            p = PureWindowsPath(row["path"])
            for target, limit in ((p, WINDOWS_FILE_LIMIT), (p.parent, WINDOWS_DIRECTORY_LIMIT)):
                copies = target.parts.count(rid)
                if copies:
                    contributions.append((limit - (units(target)-copies*len(rid))) // copies)
        budget["maximum_safe_run_id_length"] = max(0, min([128, *contributions]))
        budget["run_id_occurrences"] = max([0, *(PureWindowsPath(r["path"]).parts.count(rid) for r in relevant)])
    result["root_budgets"] = budgets
    if failures:
        failed = max(failures, key=lambda r: r["excess"])
        result.update(result="FAIL", classification="V2_PATH_BUDGET_EXCEEDED", failing_candidate=failed["path"],
                      failing_candidate_length=failed["candidate_length"], limit=failed["limit"],
                      path_kind=failed["path_kind"], logical_identity=failed["identity"],
                      message="Configured output/root naming is too long or incompatible with this Windows host; acquisition was not started. Use the reported safe root/run-ID budgets.")
    return result


if __name__ == "__main__":
    # Pure stdlib and bounded stdin/stdout; no directories, probes or child workers.
    request = sys.stdin.read(131073)
    if len(request) > 131072:
        raise ValueError("path admission request exceeds 128 KiB")
    print(json.dumps(admit(json.loads(request)), ensure_ascii=True))
