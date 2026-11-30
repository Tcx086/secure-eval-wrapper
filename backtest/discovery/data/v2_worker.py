"""Bounded child entrypoint for certifying an already-frozen factual segment."""
from .continuous_contract import read_contract, previous_identity

import argparse
import hashlib
import json
import tempfile
import time
from pathlib import Path

import duckdb
import pyarrow.parquet as pq

from . import l2_persistence as storage
from . import segment_certification as segments
from .v2_manifest import load_manifest, product_for
from .v2_validation import validate_capability, json_value


def read(root, relative):
    return json.loads(storage._within(Path(root), relative).read_text(encoding="utf8"))


def marker_sources(root, frozen):
    """Match every selected data hash to a canonical publication descriptor."""
    files = {}
    l2_roots = set()
    for ref in frozen["artifacts"]:
        if ref["role"] != "marker":
            continue
        marker = read(root, ref["path"])
        version = marker.get("schema_version")
        if version in {"v2-producer-barrier-v1", "v2-producer-barrier-v2"}:
            if "product_barriers" in marker:
                from .v2_run import validate_contract
                from .v2_hourly import verify_barrier, product_barrier
                contract = read_contract(root,frozen["identity"]["start_ms"])
                validate_contract(contract)
                verify_barrier(contract, frozen["identity"], marker, frozen["coverage_start_ms"], frozen["coverage_end_ms"])
                marker = product_barrier(contract, frozen["identity"], marker)
            if (marker.get("run_id") != frozen["identity"]["run_id"] or marker.get("result") != "PASS"
                    or marker.get("durable_barrier") != "PASS" or marker.get("through_ms", 0) < frozen["coverage_end_ms"]
                    or frozen["counts"] != dict(raw=0, normalized=0, persisted=0)
                    or any(a["role"] in {"data", "checkpoint"} for a in frozen["artifacts"])):
                raise ValueError("invalid empty-product producer receipt")
        elif version in {"coinbase-mbo-commit-v1", "coinbase-mbo-snapshot-commit-v1"}:
            if marker["path"] in files and files[marker["path"]] != marker["sha256"]:
                raise ValueError("conflicting MBO authority")
            files[marker["path"]] = marker["sha256"]
        elif version in {"l2-parquet-group-commit-marker-v1", "l2-compaction-commit-v1"}:
            split = "/compaction/commits/" if version == "l2-compaction-commit-v1" else "/commits/"
            prefix = ("/"+ref["path"]).split(split)[0].lstrip("/")
            l2_roots.add(prefix)
            values = [marker["output"]] if version == "l2-compaction-commit-v1" else marker["files"]
            for file in values:
                relative = f"{prefix}/{file['relative_path']}".lstrip("/")
                if relative in files and files[relative] != file["sha256"]:
                    raise ValueError("conflicting L2 authority")
                files[relative] = file["sha256"]
        elif version == "v2-raw-landing-receipt-v1":
            landing = marker["landing"]
            if landing["schema_version"] != "raw-capture-landing-output-v1" or not landing["spool_sha256"]:
                raise ValueError("unattested raw landing")
            for file in landing["files"]:
                relative = f"{marker['dataset_root']}/{file['relative_path']}".lstrip("/")
                if relative in files and files[relative] != file["sha256"]:
                    raise ValueError("conflicting raw authority")
                files[relative] = file["sha256"]
        else:
            raise ValueError("unsupported canonical marker")
    selected = {a["path"]: a["sha256"] for a in frozen["artifacts"] if a["role"] in {"data", "checkpoint"}}
    if any(files.get(name) != sha for name, sha in selected.items()):
        raise ValueError("data has no matching canonical marker")
    if len(selected) > 8192:
        raise ValueError("segment source-file bound exceeded; drain existing compactor")
    return selected, l2_roots


def authority(root, frozen):
    selected, l2_roots = marker_sources(root, frozen)
    # Reuse the reviewed marker-derived cache and selected-source provenance check.
    # It is an index, never a second replay or compaction authority.
    from contextlib import closing
    from .active_part_index import ActivePartIndex
    from .compaction_work import verify_provenance
    for prefix in l2_roots:
        dataset_root = Path(root)/prefix
        keys = []
        for name, sha in selected.items():
            if prefix and not name.startswith(prefix+"/"):
                continue
            relative = name[len(prefix)+1:] if prefix else name
            keys.append((storage.path_identity(relative, windows=storage.WINDOWS_LINEAGE), sha))
        with storage._compaction_lock(dataset_root, blocking=True), closing(ActivePartIndex(dataset_root, planning=True)) as index:
            for key, sha in keys:
                row = index.db.execute("SELECT descriptor FROM parts WHERE path=?", [key]).fetchone()
                if row is None or row[0] is None or json.loads(row[0])["sha256"] != sha:
                    raise ValueError("selected source is not active canonical authority")
            verify_provenance(index, [key for key, _ in keys])
    return selected


def rows(root, frozen, product):
    refs = [a for a in frozen["artifacts"] if a["role"] == "data"]
    if product["capability"] == "MBO_L3":
        # Publisher batches contain one product/hour and retain source reception order.
        batches = []
        for ref in refs:
            batch = read(root, ref["path"])
            if not batch or len(batch) > 10_000:
                raise ValueError("invalid bounded MBO batch")
            batches.append((int(batch[0]["occurrence"]), ref))
        for _, ref in sorted(batches, key=lambda value: value[0]):
            yield from read(root, ref["path"])
        return
    files = [str(storage._within(Path(root), ref["path"])) for ref in refs]
    if not files:
        return
    capability = product["capability"]
    time_column = "coalesce(available_time, observed_time)" if capability == "MBP_L2" else "available_time"
    order = "stream_ordinal" if capability == "MBP_L2" else "available_time, received_time, source_event_key"
    if product["product"] == "option_trade":
        order = "available_time, received_time, instrument_id, trade_sequence, source_event_key"
    if capability == "TRADE_TAPE":
        # Native Binance aggregate-trade / OKX trade identifiers are strings in
        # the protected capture schema; source_sequence is deliberately absent.
        order = "available_time, received_time, length(source_event_key), source_event_key"
        from .schema import observation_arrow_schema, OBSERVATION_SCHEMA_IDENTITY
        for file in files:
            schema = pq.read_schema(file)
            metadata = schema.metadata or {}
            if not schema.equals(observation_arrow_schema(), check_metadata=False) or metadata.get(b"d2.schema_identity") != OBSERVATION_SCHEMA_IDENTITY.encode() or metadata.get(b"d2.source") != b"websocket" or not metadata.get(b"d2.producer_release_identity"):
                raise ValueError("trade producer/schema provenance mismatch")
    with tempfile.TemporaryDirectory(prefix="v2-segment-") as temp, duckdb.connect() as db:
        db.execute("SET threads=1")
        db.execute("SET memory_limit='512MB'")
        db.execute("SET max_temp_directory_size='2GB'")
        db.execute("SET temp_directory=?", [temp])
        # union_by_name combines frame/control schemas only; facts stay capability typed.
        source = "read_parquet(?, hive_partitioning=false, union_by_name=true)"
        if capability == "MBP_L2":
            names = set().union(*(set(pq.ParquetFile(file).schema_arrow.names) for file in files))
            if "observed_time" not in names:
                time_column = "available_time"
            elif "available_time" not in names:
                time_column = "observed_time"
        query = f"SELECT * FROM {source} WHERE epoch_ms({time_column})>=? AND epoch_ms({time_column})<? ORDER BY {order}"
        cursor = db.execute(query, [files, frozen["coverage_start_ms"], frozen["coverage_end_ms"]])
        names = [item[0] for item in cursor.description]
        while values := cursor.fetchmany(256):
            for value in values:
                yield dict(zip(names, value))


def validate(root, frozen, previous):
    identity = frozen["identity"]
    product = product_for(load_manifest(), venue=identity["venue"], product=identity["product"], instrument=identity["instrument"])
    for key in ("source", "capability", "schema_version", "source_contract_version"):
        if identity[key] != product[key]:
            raise ValueError("manifest source contract mismatch")
    authority(root, frozen)
    coverage_refs = [a for a in frozen["artifacts"] if a["role"] == "coverage"]
    if len(coverage_refs) != 1:
        raise ValueError("exactly one source coverage attestation required")
    coverage = read(root, coverage_refs[0]["path"])
    lane = None
    epoch = None
    if "convergence" in coverage:
        segments.verify_artifacts(root, [coverage["convergence"], coverage["producer_receipt"]])
        convergence = read(root, coverage["convergence"]["path"])
        from .v2_run import validate_contract
        contract = read_contract(root,identity["start_ms"])
        validate_contract(contract)
        from .v2_pipeline import plan_identities
        required = plan_identities(contract, convergence)
        products = convergence.get("products", [])
        if (identity not in required or convergence.get("hour_start") != identity["start_ms"]
                or convergence.get("contract_hash") != contract["contract_hash"] or len(products) != len(required)
                or {segments.digest(p["identity"]) for p in products} != {segments.digest(i) for i in required}
                or any(p.get("result") not in {"PASS", "FAIL"} for p in products)):
            raise ValueError("required hourly products have not converged")
    if coverage.get("schema_version") != "v2-segment-coverage-v1" or coverage.get("identity") != identity:
        raise ValueError("coverage source identity mismatch")
    for key in ("transport", "normalization", "durable_barrier", "maintenance"):
        if coverage.get(key) != "PASS":
            raise ValueError(f"unproven segment coverage: {key}")
    if coverage.get("counts") != frozen["counts"] or coverage.get("start_ms") != frozen["coverage_start_ms"] or coverage.get("end_ms") != frozen["coverage_end_ms"]:
        raise ValueError("coverage accounting/window mismatch")
    selected = sorted(a["sha256"] for a in frozen["artifacts"] if a["role"] == "data")
    if coverage.get("data_hashes") != selected:
        raise ValueError("coverage artifact inventory mismatch")
    if "convergence" in coverage:
        from .v2_hourly import verify_barrier, product_barrier
        receipt = read(root, coverage["producer_receipt"]["path"])
        lane = verify_barrier(contract, identity, receipt, frozen["coverage_start_ms"], frozen["coverage_end_ms"])
    checkpoint = previous["evidence"]["end_state"] if previous else None
    if lane and previous is None:
        expected = previous_identity(root,contract,identity)
        epoch = dict(schema_version="v2-predecessor-epoch-v1", start_ms=identity["start_ms"],
                     previous_identity=expected, producer_receipt=coverage["producer_receipt"],
                     recovery=product_barrier(contract, identity, receipt)["recovery"])
        if product["capability"] == "MBP_L2":
            from .v2_hourly import l2_epoch_seed
            seed_window = {**frozen, "coverage_start_ms": lane["connected_ms"], "coverage_end_ms": identity["start_ms"]}
            checkpoint, epoch["l2_seed"] = l2_epoch_seed(product, lambda: rows(root, seed_window, product), lane, identity["start_ms"])

    # Seeds come from canonical snapshots/replay, never an arbitrary book state.
    snapshot = None
    if previous is None and product["capability"] == "MBO_L3":
        snapshot_refs = [a for a in frozen["artifacts"] if a["role"] == "checkpoint"]
        if len(snapshot_refs) != 1:
            raise ValueError("one canonical MBO seed is required")
        seed = read(root, snapshot_refs[0]["path"])
        if seed.get("schema_version") != "coinbase-mbo-snapshot-v1" or seed["instrument"] != product["instrument"] or seed["source"] != product["source"]:
            raise ValueError("MBO seed source mismatch")
        if seed["snapshot"] != json.loads(seed["raw"]) or seed["received_time"] >= frozen["coverage_end_ms"]:
            raise ValueError("MBO seed provenance mismatch")
        snapshot = seed["snapshot"]
    count = 0
    def counted():
        nonlocal count
        for row in rows(root, frozen, product):
            count += 1
            if count > 10_000_000:
                raise ValueError("hourly row capacity exceeded")
            yield row
    if product["capability"] == "TRADE_TAPE":
        result = validate_trades(product, counted(), checkpoint)
    elif lane and product["capability"] == "MBP_L2":
        from .v2_validation import validate_l2_rows
        if not checkpoint or checkpoint["trust"] != "LIVE" or checkpoint.get("latest", {}).get("cycle_id") != lane["cycle_id"]:
            raise ValueError("v2 hour must start with trusted L2 state")
        def continuous(row, decision, book):
            if (row["cycle_id"] != lane["cycle_id"] or decision["trustAfter"] != "LIVE"
                    or row["event_type"] in {"DISCONNECT", "CONNECT", "BOOTSTRAP_START", "RESYNC_START", "snapshot"}):
                raise ValueError("v2 L2 hour was not continuously live")
        result = validate_l2_rows(product, counted(), start_ms=frozen["coverage_start_ms"], end_ms=frozen["coverage_end_ms"],
                                  previous=checkpoint, future_witnesses=coverage.get("future_witnesses", []), observer=continuous)
    else:
        result = validate_capability(product, counted(), start_ms=frozen["coverage_start_ms"], end_ms=frozen["coverage_end_ms"],
                                     previous=checkpoint, snapshot=snapshot,
                                     completed_snapshots=coverage.get("completed_snapshots"), universes=coverage.get("universes"),
                                     future_witnesses=coverage.get("future_witnesses", []),
                                     continuous=bool(read_contract(root, identity["start_ms"]).get("continuous_session"))
                                     if (Path(root)/"continuous-session.json").exists() else False)
    state = result["checkpoint"]
    evidence = dict(checks=dict.fromkeys(segments.CHECKS, "PASS"), persisted=count, duplicates=0, conflicts=0, gaps=0,
                start_checkpoint=previous["evidence"]["end_checkpoint"] if previous else None,
                end_checkpoint=state["artifact_hash"], end_state=state,
                sequence_start=checkpoint.get("frontier") if checkpoint else None, sequence_end=state.get("frontier"),
                previous_sequence=previous["evidence"]["sequence_end"] if previous else None,
                strict_st_minus=result.get("strict_st_minus", "NOT_APPLICABLE"),
                replay_identity=result.get("trace_hash", state["artifact_hash"]), synthetic_l2=result.get("synthetic_l2"))
    if epoch:
        evidence["predecessor_epoch"] = epoch
    return evidence


def validate_trades(product, rows, previous):
    from contextlib import closing
    import re
    import sqlite3
    import pyarrow as pa
    from .schema import table_to_observations, observation_arrow_schema
    frontier = previous.get("frontier") if previous else None
    if previous is not None:
        value = {k: v for k, v in previous.items() if k != "artifact_hash"}
        if value.get("schema_version") != "v2-trade-frontier-v1" or value.get("product_id") != product["id"] or segments.digest(value) != previous.get("artifact_hash"):
            raise ValueError("trade checkpoint identity/hash mismatch")
    content = hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix="v2-trade-ids-") as temp, closing(sqlite3.connect(str(Path(temp)/"ids.sqlite"))) as db:
        db.execute("PRAGMA cache_size=-8192")
        db.execute("CREATE TABLE ids (id TEXT PRIMARY KEY) WITHOUT ROWID")
        for row in rows:
            # Preserve the established schema validator, including factual identity.
            table_to_observations(pa.Table.from_pylist([row], schema=observation_arrow_schema()))
            native = row["instrument_id"]
            if row["venue"].lower() != product["venue"] or native != product["instrument"] or row["market_type"] != "PERPETUAL" or row["observation_kind"] != "TRADE":
                raise ValueError("trade product mismatch")
            key = row["source_event_key"]
            if not key:
                raise ValueError("missing native trade identity")
            try:
                db.execute("INSERT INTO ids VALUES (?)", [key])
            except sqlite3.IntegrityError as error:
                raise ValueError("duplicate native trade identity") from error
            if product["venue"] not in {"binance", "okx"} or not re.fullmatch(r"0|[1-9]\d{0,99}", key):
                raise ValueError("unsupported native trade identity frontier")
            if frontier is not None and int(key) <= int(frontier):
                raise ValueError("trade identity regression/duplicate across boundary")
            # An identity high-water mark is not proof of a gap-free exchange
            # sequence. Transport coverage remains a separate required receipt.
            frontier = key
            content.update(segments.digest(json_value(row)).encode())
    state = dict(schema_version="v2-trade-frontier-v1", product_id=product["id"], frontier=frontier)
    return {"checkpoint": {**state, "artifact_hash": segments.digest(state)}, "trace_hash": content.hexdigest()}


def eligibility(root, job):
    """Operational admission only; canonical predecessor verification is unchanged."""
    from .v2_run import validate_contract
    from .continuous_contract import read_contract, previous_identity
    identity = job["identity"]
    contract = read_contract(root,identity["start_ms"])
    validate_contract(contract)
    if identity not in contract["expected_segments"]:
        raise ValueError("job outside required contract")
    expected = previous_identity(root,contract,identity)
    if job["previous_identity"] != expected:
        raise ValueError("job predecessor differs from required contract")
    if expected is None:
        return dict(state="READY"), None
    predecessor_path = f"certification/{segments.digest(expected)}/certificate.json"
    def new_epoch():
        frozen = read(root, f"certification/{segments.digest(identity)}/freeze.json")
        segments.verify_artifacts(root, [a for a in frozen["artifacts"] if a["role"] == "coverage"])
        coverage = read(root, next(a["path"] for a in frozen["artifacts"] if a["role"] == "coverage"))
        segments.verify_artifacts(root, [coverage["producer_receipt"]])
        from .v2_hourly import verify_barrier
        verify_barrier(contract, identity, read(root, coverage["producer_receipt"]["path"]), frozen["coverage_start_ms"], frozen["coverage_end_ms"])
        return dict(state="READY", predecessor_epoch=identity["start_ms"]), None
    if (contract.get("producer_barrier_schema") == "v2-producer-barrier-v2" and not (Path(root)/predecessor_path).exists()
            and not (Path(root)/predecessor_path).with_name("seal.json").exists()
            and not (Path(root)/"certification/content-integrity-failure.json").exists()):
        return new_epoch()
    try:
        previous = read(root, predecessor_path)
        if previous["identity"] != expected:
            raise ValueError("predecessor identity/verdict mismatch")
        segments.verify_certificate(root, previous)
        if previous["verdict"] != "PASS":
            if contract.get("producer_barrier_schema") == "v2-producer-barrier-v2":
                return new_epoch()
            raise ValueError("predecessor identity/verdict mismatch")
        return dict(state="READY", predecessor_hash=previous["certificate_hash"]), previous
    except (OSError, ValueError, KeyError) as error:
        return dict(state="BLOCKED_PREDECESSOR", reason=dict(identity=identity, predecessor=expected,
            predecessor_state="UNAVAILABLE" if isinstance(error, FileNotFoundError) else "INVALID_OR_FAILED",
            source=identity["source"], product=identity["product"], start_ms=identity["start_ms"], end_ms=identity["end_ms"],
            reason=str(error))), None


def inspect_job(root, job):
    status, _ = eligibility(root, job)
    directory = Path(root)/"certification"/segments.digest(job["identity"])
    if (directory/"seal.json").exists():
        certificate = read(root, f"certification/{segments.digest(job['identity'])}/certificate.json")
        segments.verify_certificate(root, certificate)
        if status["state"] != "READY" or certificate["identity"] != job["identity"] or certificate["verdict"] != "PASS":
            raise ValueError("completed certificate dependency invalid")
        return dict(state="COMPLETED", certificate_hash=certificate["certificate_hash"])
    return status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["certify", "eligibility", "inspect"])
    parser.add_argument("--job", type=Path, required=True)
    args = parser.parse_args()
    job = json.loads(args.job.read_text(encoding="utf8"))
    if job.get("schema_version") != "v2-segment-job-v1":
        raise ValueError("invalid worker job")
    root = Path(job["root"]).resolve()
    if args.command == "inspect":
        print(json.dumps(inspect_job(root, job)))
        return
    status, previous = eligibility(root, job)
    if args.command == "eligibility" or status["state"] != "READY":
        print(json.dumps(status))
        return
    start = time.perf_counter()
    certificate = segments.certify(root, job["identity"], lambda frozen, prior: validate(root, frozen, prior), previous=previous)
    integrity = segments.audit_published(root)
    print(json.dumps(dict(verdict=certificate["verdict"], certificate_hash=certificate["certificate_hash"],
                          runtime_ms=(time.perf_counter()-start)*1000, metrics=storage._process_metrics(), content_audit=integrity)))


if __name__ == "__main__":
    main()
