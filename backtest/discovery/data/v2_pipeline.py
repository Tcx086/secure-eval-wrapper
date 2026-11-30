"""Production receipt convergence and bounded preparation for the existing certifier.

Receipts are derived evidence; landing/compaction markers remain factual authority.
"""
import argparse
import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pyarrow.parquet as pq

from . import l2_persistence as storage
from . import segment_certification as s
from .active_part_index import ActivePartIndex
from .v2_run import create_contract, validate_contract, reconcile_run


def read(root, relative):
    return json.loads(storage._within(root, relative).read_text(encoding="utf8"))


def plan_identities(contract, plan):
    expected = [i for i in contract["expected_segments"] if i["start_ms"] == plan["hour_start"]]
    selected = [entry["identity"] for entry in plan["products"]]
    keys = sorted(map(s.digest, selected))
    if (not selected or len(keys) != len(set(keys)) or any(i not in expected for i in selected)
            or plan["contract_hash"] != contract["contract_hash"]):
        raise ValueError("closed product set mismatch")
    if "plan_scope" in plan:
        if plan["plan_scope"] != s.digest(keys):
            raise ValueError("closed plan scope mismatch")
    elif keys != sorted(map(s.digest, expected)):
        raise ValueError("required hourly receipts have not converged")
    return [i for i in expected if i in selected]


def plan_folder(plan):
    folder = f"hours/{plan['hour_start']}"
    if "plan_scope" in plan:
        import re
        if not isinstance(plan["plan_scope"], str) or not re.fullmatch(r"[0-9a-f]{64}", plan["plan_scope"]):
            raise ValueError("invalid closed plan scope")
        folder += f"/scopes/{plan['plan_scope']}"
    return folder


def recovery_plans(root, contract, hour):
    folder = root / f"hours/{hour}"
    scoped = sorted((folder / "scopes").glob("*/plan.json"))
    if len(scoped) > 32:
        raise ValueError("closed scope capacity exceeded")
    files = ([folder / "plan.json"] if (folder / "plan.json").exists() else []) + scoped
    if not files and (folder / "convergence.json").exists():
        convergence = read(root, f"hours/{hour}/convergence.json")
        plan = dict(contract_hash=contract["contract_hash"], hour_start=hour, products=convergence["products"],
                    l2_dataset=f"l2-data/{contract['run_id']}/parquet")
        plan_identities(contract, plan)
        publish(root, f"hours/{hour}/plan.json", plan)
        files.append(folder / "plan.json")
    seen, plans = set(), []
    for file in files:
        plan = json.loads(file.read_text(encoding="utf8"))
        selected = plan_identities(contract, plan)
        if file.relative_to(root).as_posix() != f"{plan_folder(plan)}/plan.json":
            raise ValueError("recovery plan path disagreement")
        for identity in selected:
            key = s.digest(identity)
            if key in seen:
                raise ValueError("conflicting recovery scope")
            seen.add(key)
        plans.append(plan)
    missing = [i for i in contract["expected_segments"] if i["start_ms"] == hour and s.digest(i) not in seen]
    if missing:
        products = [dict(identity=i, result="FAIL", reason="CRASH_BEFORE_DURABLE_PRODUCT_COVERAGE", counts=None) for i in missing]
        plan = dict(contract_hash=contract["contract_hash"], hour_start=hour, products=products,
                    l2_dataset=f"l2-data/{contract['run_id']}/parquet")
        if files:
            plan["plan_scope"] = s.digest(sorted(map(s.digest, missing)))
        publish(root, f"{plan_folder(plan)}/plan.json", plan)
        plans.append(plan)
    return plans


def publish(root, relative, value):
    with storage._compaction_lock(root, filename="certification.lock", blocking=True):
        s._publish(storage._within(root, relative), value)


def overlaps(file, start, end):
    metadata = pq.ParquetFile(file).metadata
    names = pq.ParquetFile(file).schema_arrow.names
    name = "available_time" if "available_time" in names else "observed_time"
    for i in range(metadata.num_row_groups):
        group = metadata.row_group(i)
        column = next((group.column(j) for j in range(group.num_columns) if group.column(j).path_in_schema == name), None)
        if column is None or not column.statistics or not column.statistics.has_min_max:
            raise ValueError("missing canonical time statistics")
        stats = column.statistics
        if int(stats.max.timestamp()*1000) >= start and int(stats.min.timestamp()*1000) < end:
            return True
    return False


def l2_artifacts(root, dataset, identity, start, end):
    dataset_root = storage._within(root, dataset)
    date = datetime.fromtimestamp(start/1000, timezone.utc).strftime("%Y-%m-%d")
    symbol = identity["instrument"].replace("-USDT-SWAP", "USDT")
    # Each lookup is bounded and uses the reviewed derived active-part index.
    with storage._compaction_lock(dataset_root, blocking=True), closing(ActivePartIndex(dataset_root, planning=True)) as index:
        entries = index.db.execute("SELECT relative_path,introduced_by FROM parts WHERE descriptor IS NOT NULL AND "
                                  "(relative_path GLOB ? OR relative_path GLOB ?) ORDER BY relative_path LIMIT 8193",
                                  [f"{kind}/schema_v1/venue={identity['venue']}/symbol={symbol}/date={date}/*"
                                   for kind in ("l2", "controls")]).fetchall()
        if len(entries) > 8192:
            raise ValueError("hour exceeds bounded active-file inventory")
        refs = {}
        for relative, marker in entries:
            if overlaps(storage._within(dataset_root, relative), start, end):
                for name, role in ((relative, "data"), (marker, "marker")):
                    full = f"{dataset}/{name}"
                    refs[full] = s.artifact(root, full, role)
        return list(refs.values())


def drain_hour(root, dataset, end, *, incremental=False):
    hour = datetime.fromtimestamp((end-1)/1000, timezone.utc).strftime("%Y-%m-%dT%H")
    # Reuse Blocker A's bounded selection/retirement. Future hours are ineligible.
    for _ in range(1 if incremental else 128):
        result = storage.compact_dataset(storage._within(root, dataset), force=True, through_hour=hour,
                                         max_groups=1 if incremental else storage.COMPACTION_MAX_GROUPS)
        if result["maintenance_quiescent"]:
            return result
        if not (result["compactions"] or result.get("retired_source_parts") or result.get("planning_progress")):
            raise ValueError("closed-hour compaction made no progress")
    if incremental:
        return result
    raise ValueError("closed-hour compaction budget exhausted")


def prepare_hour(root, plan, *, incremental=False, identity_only=None, maintenance_result=None, artifact_resolver=None):
    from .continuous_contract import read_contract, previous_identity
    hour = plan["hour_start"]
    contract = read_contract(root,hour)
    validate_contract(contract)
    expected = plan_identities(contract, plan)
    if not expected or plan["contract_hash"] != contract["contract_hash"]:
        raise ValueError("hour/run mismatch")
    entries = {s.digest(item["identity"]): item for item in plan["products"]}
    if len(entries) != len(plan["products"]) or set(entries) != {s.digest(i) for i in expected}:
        raise ValueError("required hourly receipts have not converged")
    start, end = max(hour, contract["start_ms"]), min(hour+s.HOUR_MS, contract["end_ms"])
    for identity in expected:
        entry = entries[s.digest(identity)]
        if entry["result"] not in {"PASS", "FAIL"}:
            raise ValueError("product needs explicit coverage or missing evidence")
        if entry["result"] == "PASS":
            receipt = read(root, entry["producer_receipt"])
            from .v2_hourly import verify_barrier
            verify_barrier(contract, identity, receipt, start, end)
    convergence = {"schema_version": "v2-hour-convergence-v1", "run_id": contract["run_id"],
                   "contract_hash": contract["contract_hash"], "hour_start": hour, "products": plan["products"]}
    if "plan_scope" in plan:
        convergence["plan_scope"] = plan["plan_scope"]
    convergence_path = f"{plan_folder(plan)}/convergence.json"
    publish(root, convergence_path, convergence)
    maintenance = maintenance_result if maintenance_result is not None else drain_hour(root, plan["l2_dataset"], end, incremental=incremental)
    jobs, failures = [], []
    if not maintenance["maintenance_quiescent"]:
        return dict(jobs=jobs, failures=failures, maintenance=maintenance)
    for identity in expected:
        if identity_only is not None and s.digest(identity) != identity_only:
            continue
        entry = entries[s.digest(identity)]
        folder = f"hours/{hour}/{s.digest(identity)}"
        try:
            if entry["result"] != "PASS":
                from .v2_hourly import product_barrier, verify_partial_start
                receipt = read(root, entry["producer_receipt"]) if contract.get("continuous_session") and entry.get("producer_receipt") else {}
                if product_barrier(contract, identity, receipt).get("coverage_state") == "PARTIAL_START":
                    selected = verify_partial_start(contract, identity, receipt)
                    if entry.get("reason") != f"{selected['producer']}:PRODUCER_FAILED":
                        raise ValueError(entry.get("reason", "unproven startup plan"))
                    boundary = dict(identity=identity, result="PARTIAL_START", reason="PARTIAL_START")
                    publish(root, f"{folder}/boundary.json", boundary)
                    # Legacy preparation protocol calls non-job outcomes "failures".
                    # The explicit result is required by the runtime and checkpoint reader.
                    failures.append(boundary)
                    continue
                raise ValueError(entry.get("reason", "required product missing"))
            previous = previous_identity(root,contract,identity)
            refs = artifact_resolver(identity) if artifact_resolver is not None else l2_artifacts(root, plan["l2_dataset"], identity, start, end) if identity["capability"] == "MBP_L2" else [
                s.artifact(root, ref["path"], ref["role"]) for ref in entry["artifacts"]]
            if (contract.get("producer_barrier_schema") == "v2-producer-barrier-v2" and identity["capability"] == "MBP_L2"
                    and (previous is None or not (root/f"certification/{s.digest(previous)}/certificate.json").exists()
                         or read(root, f"certification/{s.digest(previous)}/certificate.json").get("verdict") != "PASS")):
                receipt = read(root, entry["producer_receipt"])
                connected = receipt["recovery"]["lanes"][identity["instrument"]]["connected_ms"]
                seed_refs = []
                cursor = connected
                while cursor < start:
                    boundary = min(start, (cursor//86_400_000+1)*86_400_000)
                    seed_refs.extend(l2_artifacts(root, plan["l2_dataset"], identity, cursor, boundary))
                    cursor = boundary
                refs = list({ref["path"]: ref for ref in [*refs, *seed_refs]}.values())
            if not refs and entry["counts"] == dict(raw=0, normalized=0, persisted=0):
                refs.append(s.artifact(root, entry["producer_receipt"], "marker"))
            coverage = {"schema_version": "v2-segment-coverage-v1", "identity": identity,
                        "counts": entry["counts"], "start_ms": start, "end_ms": end,
                        **dict.fromkeys(("transport", "normalization", "durable_barrier", "maintenance"), "PASS"),
                        "data_hashes": sorted(r["sha256"] for r in refs if r["role"] == "data"),
                        "producer_receipt": s.artifact(root, entry["producer_receipt"], "coverage"),
                        "convergence": s.artifact(root, convergence_path, "coverage"),
                        "completed_snapshots": entry.get("completed_snapshots", []), "universes": entry.get("universes", {})}
            coverage["future_witnesses"] = entry.get("future_witnesses", [])
            coverage["source_frontier"] = entry.get("frontier")
            publish(root, f"{folder}/coverage.json", coverage)
            refs.append(s.artifact(root, f"{folder}/coverage.json", "coverage"))
            s.freeze(root, identity, refs, barrier_ms=end, counts=entry["counts"], coverage_start_ms=start, coverage_end_ms=end)
            job = dict(schema_version="v2-segment-job-v1", root=str(root), identity=identity, previous_identity=previous)
            if contract.get("producer_barrier_schema") == "v2-producer-barrier-v2":
                job["allow_new_epoch"] = True
            jobs.append(job)
        except (ValueError, OSError, KeyError) as error:
            failure = dict(identity=identity, result="FAIL", reason=str(error))
            publish(root, f"{folder}/failure.json", failure)
            failures.append(failure)
    return dict(jobs=jobs, failures=failures, maintenance=maintenance)


def terminal(root):
    contract = read(root, "v2-run-contract.json")
    try:
        import runpy
        import sys
        acquisition = read(root, "v2-acquisition-terminal.json")
        dispatch_path = acquisition.get("owner_dispatch")
        if not dispatch_path:
            raise ValueError("OWNED_LIFETIME dispatch missing")
        scripts = Path(__file__).resolve().parents[3]/"runtime/scripts"
        sys.path.insert(0, str(scripts))
        lifetime = runpy.run_path(str(scripts/"owned_lifetime_state.py"))
        dispatch = lifetime["read"](Path(dispatch_path))
        if (dispatch.get("run_id") != contract["run_id"] or Path(dispatch["run_root"]).resolve() != root
                or Path(dispatch["expected_terminal_artifact"]).resolve() != root/"v2-run-certificate.json"):
            raise ValueError("OWNED_LIFETIME run binding mismatch")
        state = Path(dispatch["state_root"])
        owner = lifetime["read"](state/"owner.json")
        with lifetime["locked"](state) as acquired:
            if acquired or not lifetime["alive"](owner):
                raise ValueError("OWNED_LIFETIME owner lost")
        task = lifetime["scheduler"](dispatch)
        if task["state"] != 4 or not lifetime["live_processes"](dispatch, owner) or (state/"external-terminal.json").exists():
            raise ValueError("owner/task reconciliation failed")
        proof = dict(schema_version="v2-owner-proof-v1", run_id=contract["run_id"], contract_hash=contract["contract_hash"],
                     dispatch_hash=storage._sha256_file(Path(dispatch_path)), owner=owner, task=task, result="PASS")
        publish(root, "v2-owner-proof.json", proof)
        return reconcile_run(root)
    except (ValueError, OSError, KeyError, RuntimeError, ImportError) as error:
        value = dict(schema_version="v2-native-terminal-v1", run_id=contract["run_id"],
                     contract_hash=contract["contract_hash"], result="FAIL", readiness_result="FAIL", reason=str(error),
                     deferred_products=[p for p in contract["manifest"]["products"]
                                        if p.get("live_access_status") == "DEFERRED_EXTERNAL_ACCESS"])
        publish(root, "v2-run-certificate.json", value)
        return value


def recover(root):
    """Recover derived work only. Missing producer evidence never becomes a PASS."""
    contract = read(root, "v2-run-contract.json")
    validate_contract(contract)
    jobs, failures = [], []
    for hour in sorted({i["start_ms"] for i in contract["expected_segments"]}):
        for plan in recovery_plans(root, contract, hour):
            # A completed seal is idempotent derived authority. Do not compact or
            # replace its frozen inputs merely to regenerate a queue acknowledgement.
            unsealed = []
            for entry in plan["products"]:
                directory = root/"certification"/s.digest(entry["identity"])
                if (directory/"seal.json").exists():
                    s.verify_certificate(root, json.loads((directory/"certificate.json").read_text()))
                else:
                    unsealed.append(entry)
            if not unsealed:
                continue
            # Existing freezes are sufficient after a worker crash, including a
            # certificate committed before its seal/derived queue acknowledgement.
            if all((root/"certification"/s.digest(e["identity"])/"freeze.json").exists() or e["result"] == "FAIL" for e in unsealed):
                for entry in unsealed:
                    if entry["result"] == "FAIL":
                        failures.append(dict(identity=entry["identity"], result="FAIL", reason=entry.get("reason")))
                        continue
                    identity = entry["identity"]
                    previous = next((i for i in contract["expected_segments"] if i["end_ms"] == hour and all(i[k] == identity[k] for k in s.IDENTITY_FIELDS)), None)
                    job = dict(schema_version="v2-segment-job-v1", root=str(root), identity=identity, previous_identity=previous)
                    if contract.get("producer_barrier_schema") == "v2-producer-barrier-v2":
                        job["allow_new_epoch"] = True
                    jobs.append(job)
            else:
                result = prepare_hour(root, plan)
                jobs.extend(result["jobs"])
                failures.extend(result["failures"])
    return dict(jobs=jobs, failures=failures)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init", "hour", "terminal", "recover", "continuous-contract", "continuous-boundary"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--input", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.command == "continuous-boundary":
        from .continuous_contract import boundary_proof
        value=boundary_proof(root,json.loads(args.input.read_text())["day_ms"])
    elif args.command == "continuous-contract":
        from .continuous_contract import create_daily
        value=create_daily(root,json.loads(args.input.read_text())["day_ms"])
    elif args.command == "init":
        value = create_contract(**json.loads(args.input.read_text(encoding="utf8")))
        publish(root, "v2-run-contract.json", value)
        from .v2_preparation import reserve_run
        reserve_run(root, value)
    elif args.command == "hour":
        value = prepare_hour(root, json.loads(args.input.read_text(encoding="utf8")), incremental=True)
    elif args.command == "recover":
        value = recover(root)
    else:
        value = terminal(root)
    print(json.dumps(value))


if __name__ == "__main__":
    main()
