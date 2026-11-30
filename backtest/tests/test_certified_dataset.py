"""Synthetic software-boundary proof, not live product/owner qualification."""
import json
import os
from pathlib import Path
import shutil
import time

import pytest

from backtest.discovery.data import certified_dataset as cd, segment_certification as s, l2_persistence as p
from backtest.discovery.data.node_role import NodeRoots, contained
from backtest.discovery.data.v2_run import create_contract, reconcile_run
from backtest.discovery.data.v2_worker import validate
from backtest.tests.test_segment_certification import valid
from backtest.tests.support.l2 import _frame, _spool


def test_publisher_storage_denial_precedes_any_write(tmp_path, monkeypatch):
    from backtest.discovery.data import linux_storage
    roots = NodeRoots(role="COLLECTOR", factual=tmp_path/"facts", staging=tmp_path/"stage", datasets=tmp_path/"published")
    def denied(paths, **kwargs):
        assert set(paths) == {roots.factual, roots.staging, roots.datasets}
        raise linux_storage.StorageBlocked("STORAGE_MOUNT_MISSING", "synthetic absent mount")
    monkeypatch.setattr(linux_storage, "admit_paths", denied)
    with pytest.raises(linux_storage.StorageBlocked, match="STORAGE_MOUNT_MISSING"):
        cd.publish(roots)
    assert list(tmp_path.iterdir()) == []


def test_publisher_rechecks_storage_before_atomic_commit(published, tmp_path, monkeypatch):
    from backtest.discovery.data import linux_storage
    roots = NodeRoots("COLLECTOR", tmp_path/"published", factual=published[1].factual, staging=tmp_path/"stage")
    fresh_checks = 0
    def changed(paths, *, fresh=False):
        nonlocal fresh_checks
        if fresh:
            fresh_checks += 1
            if fresh_checks == 2:
                raise linux_storage.StorageBlocked("STORAGE_UUID_MISMATCH", "synthetic swap before commit")
    monkeypatch.setattr(linux_storage, "admit_paths", changed)
    with pytest.raises(linux_storage.StorageBlocked, match="STORAGE_UUID_MISMATCH"):
        cd.publish(roots)
    assert fresh_checks == 2
    assert not list(roots.datasets.iterdir())


def write(root, name, value):
    target = root/name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value), encoding="utf8")


def make_collector(root):
    """Native L2 validation plus synthetic certificates for the other 15 products.

    Complete native run arithmetic is retained; owner evidence is a fixture.
    No helper bypasses publication/admission or patches their acceptance checks.
    """
    root.mkdir(parents=True)
    contract = create_contract("publication-fixture", "a"*40, 1000, 1002)
    write(root, "v2-run-contract.json", contract)
    dataset = root/"l2-data/publication-fixture/parquet"
    output = p.write_spool(_spool(root/"spool.json", [_frame("1", event="snapshot", available_time=1000),
                           _frame("2", available_time=1001, prev_seq_id="10", seq_id="11")]), dataset)
    products = {}
    chosen = None
    for identity in contract["expected_segments"]:
        token = s.digest(identity)
        native = identity["venue"] == "okx" and identity["instrument"] == "BTC-USDT-SWAP" and identity["capability"] == "MBP_L2"
        counts = dict.fromkeys(("raw", "normalized", "persisted"), 2 if native else 0)
        receipt = f"hours/0/{token}/producer.json"
        write(root, receipt, dict(schema_version="v2-producer-barrier-v1", run_id=contract["run_id"],
                                 result="PASS", durable_barrier="PASS", through_ms=1002))
        if native:
            chosen = token
            refs = [s.artifact(root, "l2-data/publication-fixture/parquet/"+f["relative_path"], "data") for f in output["files"]]
            refs.append(s.artifact(root, Path(output["commit_marker"]).relative_to(root).as_posix(), "marker"))
        else:
            refs = [s.artifact(root, receipt, "marker")]
        coverage = dict(schema_version="v2-segment-coverage-v1", identity=identity, counts=counts,
                        start_ms=1000, end_ms=1002, data_hashes=sorted(a["sha256"] for a in refs if a["role"] == "data"),
                        producer_receipt=s.artifact(root, receipt, "coverage"),
                        **dict.fromkeys(("transport", "normalization", "durable_barrier", "maintenance"), "PASS"))
        name = f"hours/0/{token}/coverage.json"
        write(root, name, coverage)
        refs.append(s.artifact(root, name, "coverage"))
        s.freeze(root, identity, refs, barrier_ms=1002, counts=counts, coverage_start_ms=1000, coverage_end_ms=1002)
        s.certify(root, identity, (lambda frozen, prior: validate(root, frozen, prior)) if native else valid)
        product = next(p for p in contract["manifest"]["products"] if all(p[k] == identity[k] for k in ("venue", "product", "instrument")))
        products[product["id"]] = dict(result="PASS", counts=counts)
    write(root, "v2-acquisition-terminal.json", dict(schema_version="v2-acquisition-terminal-v1",
        run_id=contract["run_id"], contract_hash=contract["contract_hash"], result="PASS", source_before="a"*40,
        source_after="a"*40, pending_spool=0, maintenance_quiescent=True, final_authority="PASS",
        products=products, owner_dispatch="synthetic-original-collector/dispatch.json"))
    write(root, "v2-owner-proof.json", dict(schema_version="v2-owner-proof-v1", result="PASS",
        run_id=contract["run_id"], contract_hash=contract["contract_hash"], dispatch_hash="b"*64))
    reconcile_run(root, audit_data=True)
    return chosen


@pytest.fixture(scope="module")
def published(tmp_path_factory):
    base = tmp_path_factory.mktemp("two-node")
    collector = NodeRoots("COLLECTOR", base/"collector/published", factual=base/"collector/facts", staging=base/"collector/private-stage")
    segment = make_collector(collector.factual)
    result = cd.publish(collector)
    return base, collector, segment, result


@pytest.fixture
def tmp_path(tmp_path_factory):
    # Windows fixtures need short external paths; production path semantics stay intact.
    return tmp_path_factory.mktemp("r")


def replica(published, tmp_path):
    _, _, segment, result = published
    roots = NodeRoots("RESEARCH", tmp_path/"unrelated/datasets", artifacts=tmp_path/"artifacts", cache=tmp_path/"cache")
    target = roots.datasets/result["publication_id"]
    shutil.copytree(result["path"], target)
    # Fault injection intentionally removes copied file modes. The application
    # boundary must hold even before the future read-only OS/SMB deployment.
    for directory, _, files in os.walk(target):
        Path(directory).chmod(0o755)
        for name in files:
            (Path(directory)/name).chmod(0o644)
    return roots, target, segment, result["publication_id"]


def test_two_node_relocation_read_only_and_metrics(published, tmp_path, monkeypatch):
    base, collector, segment, result = published
    before = time.perf_counter()
    cd.verify_publication(Path(result["path"]), publication_id=result["publication_id"])
    original_seconds = time.perf_counter()-before
    roots, target, _, token = replica(published, tmp_path)
    assert {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob("*") if p.is_file()} == {
        p.relative_to(result["path"]).as_posix(): p.read_bytes() for p in Path(result["path"]).rglob("*") if p.is_file()}
    # The same bytes fail the SAME-HOST verifier, proving we did not weaken it.
    cert = cd.read(target/"authority", f"certification/{segment}/certificate.json")
    with pytest.raises(ValueError, match="sealed metadata"):
        s.verify_certificate(target/"authority", cert, audit_data=True)
    monkeypatch.setenv("MICROSTRUCTURE_ROLE", "RESEARCH")
    original_open = Path.open
    def read_only_open(path, mode="r", *args, **kwargs):
        if path.resolve().is_relative_to(target.resolve()) and any(c in mode for c in "wax+"):
            pytest.fail("attempted input write during Research verification")
        return original_open(path, mode, *args, **kwargs)
    monkeypatch.setattr(Path, "open", read_only_open)
    before = time.perf_counter()
    reader = cd.admit(roots, token)
    copy_seconds = time.perf_counter()-before
    assert [row["stream_ordinal"] for row in reader.rows(segment)] == [1, 2]
    for name in ("reports/result.json", "models/model.json", "trial/evidence.json"):
        roots.output(name).write_text("derived only")
    roots.output("local.json", cache=True).write_text("cache")
    with pytest.raises(ValueError, match="outside published"):
        list(reader.rows("0"*64))
    metrics = dict(**result, original_path=result["path"], copied_path=str(target),
                   portable_verify_seconds=original_seconds, copy_verify_seconds=copy_seconds)
    print("\nPUBLICATION_METRICS="+json.dumps(metrics, sort_keys=True))
    (base/"metrics.json").write_text(json.dumps(metrics, indent=2))


@pytest.mark.parametrize("damage", ["manifest", "commit", "data", "extra", "extra_directory", "building", "schema", "corrupt", "seal"])
def test_partial_corrupt_and_unpublished_rejected(published, tmp_path, damage):
    roots, target, _, token = replica(published, tmp_path)
    data = next(target.rglob("*.parquet"))
    if damage in {"manifest", "commit", "data", "seal"}:
        {"manifest": target/cd.MANIFEST, "commit": target/"PUBLISHED.json", "data": data,
         "seal": next(target.rglob("seal.json"))}[damage].unlink()
    elif damage == "extra":
        (target/"pending.tmp").write_text("unfinished")
    elif damage == "extra_directory":
        (target/"spool").mkdir()
    elif damage == "corrupt":
        with data.open("r+b") as handle:
            handle.write(b"BAD!")
    else:
        commit = cd.read(target, "PUBLISHED.json")
        commit["state" if damage == "building" else "interface_version"] = "BUILDING" if damage == "building" else "v99"
        write(target, "PUBLISHED.json", commit)
    with pytest.raises((ValueError, OSError)):
        cd.admit(roots, token)


def test_existing_reader_rechecks_modified_publication(published, tmp_path):
    roots, target, segment, token = replica(published, tmp_path)
    reader = cd.admit(roots, token)
    next(target.rglob("*.parquet")).write_bytes(b"mutated")
    with pytest.raises(ValueError, match="content mismatch"):
        list(reader.rows(segment))


@pytest.mark.parametrize("relative", ["../outside", "/absolute", "C:" + "/drive", "C:relative", "//server/share", "a\\b", "a/../b", "a//b", "a/./b", "a."])
def test_portable_path_rejection(tmp_path, relative):
    with pytest.raises(ValueError):
        contained(tmp_path, relative)


def test_roles_and_factual_writer_denials(published, tmp_path, monkeypatch):
    from backtest.discovery.data.catalog import LandingCatalog
    from backtest.discovery.data.landing import ParquetLandingLayer
    from backtest.discovery.options.storage import OptionsParquetLandingLayer
    from backtest.discovery.data.continuous_trade_spool import capture_continuous_spool
    roots, target, _, token = replica(published, tmp_path)
    catalog = LandingCatalog(tmp_path/"collector.duckdb")
    monkeypatch.setenv("MICROSTRUCTURE_ROLE", "RESEARCH")
    operations = [lambda: LandingCatalog(tmp_path/"forbidden.duckdb"), lambda: catalog._connect(),
        lambda: ParquetLandingLayer(target, catalog).land(None, landed_at_utc=""),
        lambda: OptionsParquetLandingLayer(target, catalog).land(None, landed_at_utc=""),
        lambda: capture_continuous_spool(None, landing_root=target),
        lambda: p.write_spools([], target), lambda: p.compact_dataset(target),
        lambda: p._atomic_json(target/cd.MANIFEST, {}), lambda: p._atomic_json(target/"certification/new/seal.json", {}),
        lambda: cd.publish(published[1]), lambda: cd.publish(roots)]
    inventory = {p: p.read_bytes() for p in target.rglob("*") if p.is_file()}
    for operation in operations:
        with pytest.raises(PermissionError):
            operation()
    assert inventory == {p: p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert not (tmp_path/"forbidden.duckdb").exists()
    monkeypatch.setenv("MICROSTRUCTURE_ROLE", "COLLECTOR")
    with pytest.raises(PermissionError, match="immutable"):
        p._atomic_json(target/cd.MANIFEST, {})
    monkeypatch.setenv("MICROSTRUCTURE_ROLE", "typo")
    with pytest.raises(PermissionError):
        p._atomic_json(tmp_path/"unknown.json", {})


def test_root_overlap_and_research_factual_configuration_rejected(tmp_path):
    with pytest.raises(ValueError, match="disjoint"):
        NodeRoots("RESEARCH", tmp_path/"data", artifacts=tmp_path/"data/reports")
    with pytest.raises(ValueError, match="prohibits"):
        NodeRoots("RESEARCH", tmp_path/"data", artifacts=tmp_path/"out", factual=tmp_path/"facts")
    with pytest.raises(ValueError, match="explicit"):
        NodeRoots("guess", tmp_path)


def recommit(root, manifest):
    write(root, cd.MANIFEST, manifest)
    token = s.digest(manifest)
    descriptor = cd.member(root, cd.MANIFEST, "manifest")
    write(root, "PUBLISHED.json", dict(interface_version=cd.VERSION, state="PUBLISHED", publication_id=token,
        manifest=cd.MANIFEST, sha256=descriptor["sha256"], bytes=descriptor["bytes"]))
    return token


@pytest.mark.parametrize("attack", ["scope", "reader", "dataset", "duplicate", "traversal", "windows", "uncertified", "chain", "verdict"])
def test_self_consistent_outer_hashes_do_not_bypass_proof(published, tmp_path, attack):
    _, target, segment, _ = replica(published, tmp_path)
    manifest = cd.read(target, cd.MANIFEST)
    if attack == "scope":
        manifest["readers"][0]["end_ms"] += 1
    elif attack == "reader":
        manifest["readers"][0]["format"] = "arbitrary-parquet"
    elif attack == "dataset":
        manifest["datasets"][0]["dataset_id"] = "invented"
    elif attack == "duplicate":
        manifest["members"].append(manifest["members"][0])
    elif attack in {"traversal", "windows"}:
        manifest["members"][0]["path"] = "../escape" if attack == "traversal" else "C:" + "/collector/file"
    else:
        name = f"authority/certification/{segment}/certificate.json"
        cert = cd.read(target, name)
        if attack == "uncertified":
            cert["verdict"] = "FAIL"
        elif attack == "chain":
            cert["previous"] = "0"*64
        else:
            cert["evidence"]["checks"]["coverage"] = "INCONCLUSIVE"
        cert["certificate_hash"] = s.digest({k: v for k, v in cert.items() if k != "certificate_hash"})
        write(target, name, cert)
        seal_name = f"authority/certification/{segment}/seal.json"
        seal = cd.read(target, seal_name)
        seal["certificate_hash"] = cert["certificate_hash"]
        write(target, seal_name, seal)
        for item in manifest["members"]:
            if item["path"] in {name, seal_name}:
                item.update(cd.member(target, item["path"], item["role"]))
    token = recommit(target, manifest)
    with pytest.raises(ValueError):
        cd.verify_publication(target, publication_id=token)


def test_links_and_output_escape_rejected(published, tmp_path):
    roots, target, _, token = replica(published, tmp_path)
    with pytest.raises(ValueError):
        roots.output("../datasets/overwrite")
    link = target/"escape"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        # Windows junctions are available without the symlink privilege.
        if os.name != "nt":
            raise
        import subprocess
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(tmp_path)], check=True, capture_output=True)
    try:
        with pytest.raises(ValueError):
            cd.admit(roots, token)
        with pytest.raises(ValueError):
            contained(target, "escape/file")
    finally:
        link.rmdir() if os.name == "nt" and not link.is_symlink() else link.unlink()


def test_portable_predecessor_chain_and_metadata_independence(tmp_path):
    from backtest.tests.test_segment_certification import prepared
    a, b = tmp_path/"a", tmp_path/"b"
    a.mkdir()
    ids = [prepared(a, h) for h in (0, 1)]
    first = s.certify(a, ids[0], valid)
    second = s.certify(a, ids[1], valid, previous=first)
    shutil.copytree(a, b)
    terminal = dict.fromkeys(("source_identity", "final_authority", "maintenance_quiescence", "spool", "publication", "coverage"), "PASS")
    totals = dict(raw=4, normalized=4, persisted=4)
    assert s.reconcile(b, ids, [first, second], totals=totals, terminal=terminal, portable=True)["verdict"] == "PASS"
    (b/"1.marker").write_text("tampered")
    with pytest.raises(ValueError, match="mutated"):
        s.reconcile(b, ids, [first, second], totals=totals, terminal=terminal, portable=True)


@pytest.mark.parametrize("state", ["spool", "pending", "temporary-generation", "unsealed-landing", "terminal-debt", "runtime-state"])
def test_unfinished_collector_state_not_admissible(tmp_path, state):
    roots = NodeRoots("RESEARCH", tmp_path/"data", artifacts=tmp_path/"out")
    directory = roots.datasets/state
    directory.mkdir(parents=True)
    (directory/"something.parquet").write_text("not certified")
    with pytest.raises(ValueError):
        cd.admit(roots, state)


def test_publication_atomic_failure_and_retry(published, tmp_path, monkeypatch):
    # Source must stay in place: native host seals intentionally reject copied sources.
    _, old, _, result = published
    roots = NodeRoots("COLLECTOR", tmp_path/"published", factual=old.factual, staging=tmp_path/"private")
    original = Path.rename
    def crash(source, destination):
        if source.name == "bundle":
            assert not list(roots.datasets.iterdir())
            cd.verify_publication(source, publication_id=result["publication_id"])
            raise OSError("simulated crash before rename")
        return original(source, destination)
    monkeypatch.setattr(Path, "rename", crash)
    with pytest.raises(OSError, match="simulated crash"):
        cd.publish(roots)
    assert not list(roots.datasets.iterdir())
    monkeypatch.setattr(Path, "rename", original)
    first = cd.publish(roots)
    second = cd.publish(roots)
    assert first["publication_id"] == second["publication_id"] == result["publication_id"]
    manifest = Path(first["path"])/cd.MANIFEST
    manifest.chmod(0o644)  # Deliberate corruption by the fixture owner.
    manifest.write_text("{}")
    with pytest.raises(ValueError):
        cd.publish(roots)
    assert manifest.read_text() == "{}"


def test_publication_permission_order_and_committed_writer_boundary(published, tmp_path, monkeypatch):
    roots = NodeRoots("COLLECTOR", tmp_path/"published", factual=published[1].factual, staging=tmp_path/"private")
    rename, chmod = Path.rename, Path.chmod
    events = []

    def checked_rename(source, destination):
        if source.name == "bundle":
            assert source.stat().st_mode & 0o200
            assert source.parent.stat().st_mode & 0o200
            assert destination.parent.stat().st_mode & 0o200
            assert not destination.exists()
            cd.verify_publication(source, publication_id=published[3]["publication_id"])
            events.append("rename")
        return rename(source, destination)

    def checked_chmod(path, mode, *args, **kwargs):
        if path.name == "bundle" or path.parent == roots.datasets:
            events.append((path.name, mode))
        return chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", checked_rename)
    monkeypatch.setattr(Path, "chmod", checked_chmod)
    result = cd.publish(roots)
    target = Path(result["path"])
    assert events == ["rename", (result["publication_id"], 0o555)]
    if os.name == "posix":
        assert all(path.stat().st_mode & 0o222 == 0 for path in (target, *target.rglob("*")))
    research = NodeRoots("RESEARCH", roots.datasets, artifacts=tmp_path/"out")
    monkeypatch.setenv("MICROSTRUCTURE_ROLE", "RESEARCH")
    assert [r["stream_ordinal"] for r in cd.admit(research, result["publication_id"]).rows(published[2])] == [1, 2]
    with pytest.raises(PermissionError, match="COLLECTOR"):
        p._atomic_json(target/"forbidden.json", {})
    monkeypatch.setenv("MICROSTRUCTURE_ROLE", "COLLECTOR")
    with pytest.raises(PermissionError, match="immutable"):
        p._atomic_json(target/"forbidden.json", {})


def test_interrupted_copy_never_exposes_commit(published, tmp_path, monkeypatch):
    roots = NodeRoots("COLLECTOR", tmp_path/"published", factual=published[1].factual, staging=tmp_path/"stage")
    original = shutil.copyfile
    def interrupted(source, destination):
        original(source, destination)
        assert not list(roots.datasets.iterdir())
        raise OSError("interrupted copy")
    monkeypatch.setattr(shutil, "copyfile", interrupted)
    with pytest.raises(OSError, match="interrupted copy"):
        cd.publish(roots)
    assert not list(roots.datasets.iterdir())


def test_cli_role_launch_and_read_only_verification(published, tmp_path):
    import subprocess
    import sys
    roots, target, _, token = replica(published, tmp_path)
    config = tmp_path/"research.json"
    config.write_text(json.dumps(dict(role="RESEARCH", datasets=str(roots.datasets), artifacts=str(roots.artifacts))))
    command = [sys.executable, "-B", "-m", "backtest.discovery.data.certified_dataset", "verify",
               "--config", str(config), "--publication-id", token]
    result = subprocess.run(command, check=True, capture_output=True, text=True, env={**os.environ, "MICROSTRUCTURE_ROLE": "RESEARCH"})
    assert json.loads(result.stdout)["interface_version"] == cd.VERSION
    conflict = subprocess.run(command, capture_output=True, text=True, env={**os.environ, "MICROSTRUCTURE_ROLE": "COLLECTOR"})
    assert conflict.returncode != 0 and "PermissionError" in conflict.stderr


def test_immutable_planning_proof_retained_and_rejected_if_inconsistent(published, tmp_path):
    roots = NodeRoots("COLLECTOR", tmp_path/"published", factual=published[1].factual, staging=tmp_path/"stage")
    root = roots.factual
    contract = cd.read(root, "v2-run-contract.json")
    plan_name, frontier_name = "hours/0/plan.json", "hours/0/frontier.json"
    plan = dict(hour_start=0, contract_hash=contract["contract_hash"])
    frontier = dict(schema_version="v2-preparation-frontier-v1", contract_hash=contract["contract_hash"], plan_hash=s.digest(plan))
    write(root, plan_name, plan)
    write(root, frontier_name, {**frontier, "state_hash": s.digest(frontier)})
    try:
        result = cd.publish(roots)
        target = Path(result["path"])
        assert (target/"authority"/frontier_name).read_bytes() == (root/frontier_name).read_bytes()
        write(root, plan_name, {**plan, "changed": True})
        with pytest.raises(ValueError, match="frontier proof"):
            cd.publish(roots)
    finally:
        (root/plan_name).unlink()
        (root/frontier_name).unlink()


@pytest.mark.parametrize("failure", ["terminal-failure.json", "certification/content-integrity-failure.json", "v2-owner-proof.json", "v2-run-certificate.json"])
def test_collector_missing_or_failed_acceptance_never_publishes(published, tmp_path, failure):
    _, old, _, _ = published
    roots = NodeRoots("COLLECTOR", tmp_path/"published", factual=old.factual, staging=tmp_path/"stage")
    path = old.factual/failure
    previous = path.read_bytes() if path.exists() else None
    try:
        path.write_text('{"result":"FAIL"}')
        with pytest.raises((ValueError, KeyError)):
            cd.publish(roots)
        assert not roots.datasets.exists()
    finally:
        path.unlink() if previous is None else path.write_bytes(previous)
