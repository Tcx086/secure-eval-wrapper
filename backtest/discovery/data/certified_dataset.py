"""Terminal-gated, portable filesystem publications. No capture or replay at admission."""
import argparse
from contextlib import ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

from . import l2_persistence as storage, segment_certification as s
from .node_role import NodeRoots, contained, linked, relative_parts, require_factual_write
from .v2_run import verify_run

VERSION = "certified-dataset-interface-v1"
MANIFEST = "manifests/dataset.json"
READER = "v2-segment-rows-v1"
RUN_FILES = ("v2-run-contract.json", "v2-run-certificate.json", "v2-acquisition-terminal.json", "v2-owner-proof.json")


def read(root, relative):
    return json.loads(contained(root, relative).read_text(encoding="utf8"))


def member(root, relative, role):
    path = contained(root, relative)
    if not path.is_file():
        raise ValueError(f"missing publication member: {relative}")
    return dict(path=relative, role=role, bytes=path.stat().st_size, sha256=storage._sha256_file(path))


def safe_payload(relative):
    relative_parts(relative)
    parts = relative.lower().split("/")
    if (any(p.startswith(".") or p in {"spool", "pending", "runtime", "runtime-state", "frontier-index", "states", "failures", "logs"} for p in parts)
            or parts[-1].endswith((".tmp", ".lock", ".sqlite", ".sqlite3", ".wal"))
            or parts[-1].startswith("content-audit-")):
        raise ValueError("mutable/private member forbidden")


def proof_inventory(root):
    """Native proof closure, preserving every original relative name and byte."""
    contract = read(root, RUN_FILES[0])
    refs = {name: "acceptance" for name in RUN_FILES}
    segments = []
    l2_roots = set()
    pending = []
    for hour in sorted({i["start_ms"] for i in contract["expected_segments"]}):
        plan_name, frontier_name = f"hours/{hour}/plan.json", f"hours/{hour}/frontier.json"
        if contained(root, plan_name).exists():
            plan = read(root, plan_name)
            if plan["contract_hash"] != contract["contract_hash"] or plan["hour_start"] != hour:
                raise ValueError("closed plan/run mismatch")
            refs[plan_name] = "planning"
        if contained(root, frontier_name).exists():
            plan = read(root, plan_name)
            frontier = read(root, frontier_name)
            if (frontier.get("schema_version") != "v2-preparation-frontier-v1"
                    or frontier.get("contract_hash") != contract["contract_hash"]
                    or frontier.get("plan_hash") != s.digest(plan)
                    or frontier.get("state_hash") != s.digest({k: v for k, v in frontier.items() if k != "state_hash"})):
                raise ValueError("immutable frontier proof mismatch")
            refs[frontier_name] = "planning"
    for identity in contract["expected_segments"]:
        token = s.digest(identity)
        folder = f"certification/{token}"
        for name in ("freeze.json", "certificate.json", "seal.json"):
            refs[f"{folder}/{name}"] = "certification"
        frozen = read(root, f"{folder}/freeze.json")
        cert = read(root, f"{folder}/certificate.json")
        if frozen["identity"] != identity or cert["identity"] != identity:
            raise ValueError("segment identity mismatch")
        for ref in frozen["artifacts"]:
            contained(root, ref["path"])
        from .v2_worker import marker_sources
        marker_sources(root, frozen)
        segments.append(dict(segment_id=token, identity=identity, certificate_hash=cert["certificate_hash"],
                             previous=cert["previous"], start_ms=frozen["coverage_start_ms"], end_ms=frozen["coverage_end_ms"]))
        pending.extend(frozen["artifacts"])
    seen = {}
    while pending:
        ref = pending.pop()
        name = ref["path"]
        safe_payload(name)
        actual = s.artifact(root, name, ref["role"])
        if actual != ref or name in seen and any(seen[name][k] != ref[k] for k in ("bytes", "sha256")):
            raise ValueError("conflicting proof dependency")
        if name in seen:
            if ref["role"] == "marker":
                refs[name] = "marker"
            continue
        seen[name] = ref
        refs[name] = ref["role"]
        if ref["role"] not in {"coverage", "marker"}:
            continue
        value = read(root, name)
        version = value.get("schema_version")
        if version in {"l2-parquet-group-commit-marker-v1", "l2-compaction-commit-v1"}:
            split = "/compaction/commits/" if version == "l2-compaction-commit-v1" else "/commits/"
            prefix = ("/" + name).split(split)[0].lstrip("/")
            if prefix not in l2_roots:
                l2_roots.add(prefix)
                # Retain complete marker ancestry, including retired source descriptors.
                dataset = contained(root, prefix) if prefix else Path(root)
                for directory in (dataset/"commits", dataset/"compaction/commits"):
                    for path in sorted(directory.glob("*.json")):
                        pending.append(s.artifact(root, path.relative_to(root).as_posix(), "marker"))
        def dependencies(node):
            if isinstance(node, dict):
                if set(node) == {"path", "role", "bytes", "sha256"}:
                    pending.append(node)
                else:
                    for child in node.values():
                        dependencies(child)
            elif isinstance(node, list):
                for child in node:
                    dependencies(child)
        dependencies(value)
    # Validate selected L2 membership against canonical markers using LOCAL scratch.
    from .active_part_rebuild import authoritative_descriptors
    for prefix in sorted(l2_roots):
        dataset = contained(root, prefix) if prefix else Path(root)
        active, descriptors = authoritative_descriptors(dataset)
        selected = {name: ref for name, ref in seen.items() if ref["role"] == "data" and (not prefix or name.startswith(prefix+"/"))}
        for name, ref in selected.items():
            path = contained(root, name)
            if path not in active or descriptors[path]["sha256"] != ref["sha256"]:
                raise ValueError("selected data not active canonical authority")
    return contract, refs, sorted(segments, key=lambda item: item["segment_id"]), l2_roots


def delivery_contract(root):
    contract, refs, segments, l2_roots = proof_inventory(root)
    run = read(root, "v2-run-certificate.json")
    value = dict(interface_version=VERSION,
                 datasets=[dict(dataset_id=contract["contract_hash"], identity_contract_version=contract["schema_version"],
                                generation=run["certificate_hash"], record="authority/v2-run-contract.json")],
                 source=dict(run_id=contract["run_id"], commit_sha=contract["commit_sha"], manifest_hash=contract["manifest_hash"]),
                 segments=segments,
                 readers=[dict(format=READER, root="authority", segment_id=item["segment_id"],
                               start_ms=item["start_ms"], end_ms=item["end_ms"]) for item in segments],
                 certification=dict(run="authority/v2-run-certificate.json", owner="authority/v2-owner-proof.json",
                                    terminal="authority/v2-acquisition-terminal.json", exclusions=run["deferred_products"]),
                 members=[{**member(root, name, role), "path": "authority/"+name} for name, role in sorted(refs.items())])
    return value, l2_roots


def verify_publication(root, *, publication_id):
    """Verify a trusted/pinned delivery ID without touching the dataset tree."""
    root = Path(root)
    if linked(root):
        raise ValueError("publication root link forbidden")
    if not re.fullmatch(r"[0-9a-f]{64}", publication_id):
        raise ValueError("invalid publication identity")
    commit = read(root, "PUBLISHED.json")
    manifest = read(root, MANIFEST)
    actual = member(root, MANIFEST, "manifest")
    expected = dict(interface_version=VERSION, state="PUBLISHED", publication_id=publication_id,
                    manifest=MANIFEST, sha256=actual["sha256"], bytes=actual["bytes"])
    if commit != expected or manifest.get("interface_version") != VERSION or s.digest(manifest) != publication_id:
        raise ValueError("publication commit/schema/identity mismatch")
    names = [item["path"] for item in manifest["members"]]
    if len({name.casefold() for name in names}) != len(names) or names != sorted(names):
        raise ValueError("duplicate/case-colliding or unsorted inventory")
    for item in manifest["members"]:
        safe_payload(item["path"])
        if member(root, item["path"], item["role"]) != item:
            raise ValueError("publication content mismatch")
    observed = set()
    directories = set()
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        contained(root, relative)
        if path.is_dir():
            directories.add(relative)
        elif path.is_file():
            observed.add(relative)
        else:
            raise ValueError("unsupported publication member")
    expected_names = set(names) | {MANIFEST, "PUBLISHED.json"}
    expected_dirs = {p.as_posix() for name in expected_names for p in Path(name).parents if p.as_posix() != "."}
    all_names = expected_names | expected_dirs
    if len({name.casefold() for name in all_names}) != len(all_names):
        raise ValueError("case-colliding publication paths")
    if observed != expected_names or directories != expected_dirs:
        raise ValueError("publication inventory is not closed")
    authority = contained(root, "authority")
    computed = verify_run(authority, portable=True, require_owner=True)
    if computed != read(authority, "v2-run-certificate.json"):
        raise ValueError("run acceptance changed")
    rebuilt, _ = delivery_contract(authority)
    if manifest != rebuilt:
        raise ValueError("manifest reader/scope/proof mismatch")
    return manifest


def settled(root):
    """Collector-private sticky evidence must be evaluated, never copied as input."""
    for relative in ("terminal-failure.json", "certification/content-integrity-failure.json"):
        if (root/relative).exists():
            raise ValueError("sticky Collector failure")
    worker = root/"certification-worker"
    if worker.exists():
        status = read(worker, "status.json")
        if (status.get("failure") is not None or status.get("state") != "HEALTHY"
                or status.get("total_unresolved_debt") != 0 or status.get("active_workers") != 0):
            raise ValueError("unsettled certification worker")
        if any((worker/"failures").glob("*")):
            raise ValueError("certification debt remains")
        if {p.name for p in (worker/"pending").glob("*.json")} != {p.name for p in (worker/"states").glob("*.json")}:
            raise ValueError("certification job/state mismatch")
        for path in (worker/"states").glob("*.json"):
            state = read(worker, path.relative_to(worker).as_posix())
            if (state.get("state") != "COMPLETED" or state.get("first_failure")
                    or s.digest({k: v for k, v in state.items() if k != "state_hash"}) != state.get("state_hash")
                    or state.get("job") != read(worker, "pending/"+path.name)):
                raise ValueError("certification debt remains")


def publish(roots: NodeRoots):
    roots.require("COLLECTOR")
    from .linux_storage import admit_paths
    admit_paths([roots.factual, roots.staging, roots.datasets], fresh=True)
    require_factual_write(roots.factual)
    start = time.perf_counter()
    root = roots.factual
    settled(root)
    if verify_run(root, audit_data=True, require_owner=True) != read(root, "v2-run-certificate.json"):
        raise ValueError("native terminal certificate mismatch")
    roots.staging.mkdir(parents=True, exist_ok=True)
    roots.datasets.mkdir(parents=True, exist_ok=True)
    if roots.staging.stat().st_dev != roots.datasets.stat().st_dev:
        raise ValueError("staging and publication must share a filesystem")
    manifest_start = time.perf_counter()
    manifest, l2_roots = delivery_contract(root)
    manifest_seconds = time.perf_counter()-manifest_start
    with ExitStack() as locks:
        # Existing maintenance/publication locks pin compaction and retirement.
        for prefix in sorted(l2_roots):
            dataset = contained(root, prefix) if prefix else root
            locks.enter_context(storage._compaction_lock(dataset, blocking=True))
            locks.enter_context(storage._compaction_lock(dataset, filename="publication.lock", blocking=True))
        locks.enter_context(storage._compaction_lock(root, filename="certification.lock", blocking=True))
        with tempfile.TemporaryDirectory(prefix="building-", dir=roots.staging) as temporary:
            stage = Path(temporary)/"bundle"
            stage.mkdir()
            for item in manifest["members"]:
                admit_paths([roots.factual, roots.staging, roots.datasets])
                target = contained(stage, item["path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(contained(root, item["path"].removeprefix("authority/")), target)
                with target.open("r+b") as handle:
                    os.fsync(handle.fileno())
            storage._atomic_json(stage/MANIFEST, manifest)
            publication_id = s.digest(manifest)
            descriptor = member(stage, MANIFEST, "manifest")
            storage._atomic_json(stage/"PUBLISHED.json", dict(interface_version=VERSION, state="PUBLISHED",
                publication_id=publication_id, manifest=MANIFEST, sha256=descriptor["sha256"], bytes=descriptor["bytes"]))
            verify_publication(stage, publication_id=publication_id)
            settled(root)
            if verify_run(root, audit_data=True, require_owner=True) != read(root, "v2-run-certificate.json"):
                raise ValueError("source acceptance changed during publication")
            # Byte checks on both sides detect source mutation during the copy.
            if delivery_contract(root)[0] != manifest:
                raise ValueError("source closure changed during publication")
            for path in stage.rglob("*"):
                if path.is_file():
                    path.chmod(0o444)
            for directory in sorted((p for p in stage.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
                directory.chmod(0o555)
                storage._fsync_directory(directory)
            # POSIX cross-parent rename may need write access to the moved
            # directory (updating '..'). Keep its root writable until commit.
            storage._fsync_directory(stage)
            final = roots.datasets/publication_id
            # Serialize publishers across processes; never replace a published unit.
            with storage._compaction_lock(roots.staging, filename="publisher.lock", blocking=True):
                admit_paths([roots.factual, roots.staging, roots.datasets], fresh=True)
                if final.exists():
                    verify_publication(final, publication_id=publication_id)
                else:
                    stage.rename(final)
                # Also finish permission hardening after an interrupted commit.
                final.chmod(0o555)
                storage._fsync_directory(final)
                storage._fsync_directory(roots.datasets)
                storage._fsync_directory(stage.parent)
    payload_bytes = sum(item["bytes"] for item in manifest["members"])
    return dict(publication_id=publication_id, path=str(final), files=len(manifest["members"])+2,
                bytes=payload_bytes+(final/MANIFEST).stat().st_size+(final/"PUBLISHED.json").stat().st_size,
                payload_files=len(manifest["members"]), payload_bytes=payload_bytes,
                manifest_build_seconds=manifest_seconds, build_seconds=time.perf_counter()-start)


@dataclass(frozen=True)
class PublishedDataset:
    """Only scoped factual reads; no writable catalog, certifier or raw-root fallback."""
    roots: NodeRoots
    publication_id: str

    def verify(self):
        self.roots.require("RESEARCH")
        return verify_publication(contained(self.roots.datasets, self.publication_id), publication_id=self.publication_id)

    def rows(self, segment_id):
        manifest = self.verify()  # Revalidate even when a handle predates corruption.
        selected = next((item for item in manifest["segments"] if item["segment_id"] == segment_id), None)
        if selected is None:
            raise ValueError("segment outside published scope")
        from .v2_manifest import product_for
        from .v2_worker import rows
        root = contained(self.roots.datasets, self.publication_id+"/authority")
        contract = read(root, "v2-run-contract.json")
        identity = selected["identity"]
        product = product_for(contract["manifest"], venue=identity["venue"], product=identity["product"], instrument=identity["instrument"])
        frozen = read(root, f"certification/{segment_id}/freeze.json")
        yield from rows(root, frozen, product)


def admit(roots: NodeRoots, publication_id):
    dataset = PublishedDataset(roots, publication_id)
    dataset.verify()
    return dataset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("publish", "verify"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publication-id")
    args = parser.parse_args()
    roots = NodeRoots.from_file(args.config)
    roots.require(roots.role)
    os.environ["MICROSTRUCTURE_ROLE"] = roots.role
    print(json.dumps(publish(roots) if args.command == "publish" else admit(roots, args.publication_id).verify(), indent=2))


if __name__ == "__main__":
    main()
