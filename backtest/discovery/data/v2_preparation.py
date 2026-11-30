"""Resumable operational preparation; existing markers/freezes remain authority."""
from .continuous_contract import read_contract, previous_identity

import argparse
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import threading
import time

ENTRY = time.perf_counter()
MAX_PARTS = 32768
MAX_TURNS = 128


def utc():
    return datetime.now(timezone.utc).isoformat()


def emit(stage, **fields):
    if os.environ.get("V2_DIAGNOSTICS") == "1":
        print("V2_STAGE " + json.dumps(dict(operation_id=os.environ.get("V2_OPERATION_ID"), pid=os.getpid(),
              stage=stage, utc=utc(), monotonic=time.perf_counter(), cpu=time.process_time(), **fields)), file=sys.stderr, flush=True)


@contextmanager
def stage(name, **counts):
    started, cpu = time.perf_counter(), time.process_time()
    emit(name + "_START", **counts)
    try:
        yield
    except BaseException as error:
        emit(name + "_END", result="FAIL", exception_class=type(error).__name__, wall_ms=(time.perf_counter()-started)*1000)
        raise
    else:
        emit(name + "_END", result="COMPLETE", wall_ms=(time.perf_counter()-started)*1000, cpu_ms=(time.process_time()-cpu)*1000)


def checked(root, relative):
    from . import segment_certification as s
    from .v2_pipeline import read
    value = read(root, relative)
    digest = value.pop("state_hash", None)
    if digest != s.digest(value):
        raise ValueError("preparation checkpoint hash mismatch")
    return value


def checkpoint(root, relative, value):
    from . import segment_certification as s, l2_persistence as p
    with stage("CHECKPOINT_WRITE"):
        p._atomic_json(p._within(root, relative), {**value, "state_hash": s.digest(value)})
    return s.digest(value)


def protect(dataset_root, hour, pending):
    from . import compaction_work as work
    from .segment_certification import _publish
    prior = work.preparation_cutoff(dataset_root)
    hours = set(prior["pending"])
    hours.add(hour) if pending else hours.discard(hour)
    checkpoint(dataset_root, "compaction/closed-preparation.json", dict(schema_version="v2-closed-preparation-v1",
        through_hour=max(prior["through_hour"], hour), pending=sorted(hours)))
    _publish(dataset_root/"compaction/preparation-enabled.json", dict(schema_version="v2-preparation-protection-v1"))


def reserve_run(root, contract):
    """Reserve V2 hours before landing; only their sealed preparations may compact.

    The normal maintenance planner can still make bounded metadata progress.
    Publication of a closed plan can no longer race an unscoped compactor.
    """
    from . import l2_persistence as p, segment_certification as s
    from .v2_run import validate_contract
    validate_contract(contract)
    dataset = p._within(root,f"l2-data/{contract['run_id']}/parquet")
    hours = sorted({datetime.fromtimestamp((min(i['end_ms'],contract['end_ms'])-1)/1000,timezone.utc).strftime('%Y-%m-%dT%H')
                    for i in contract['expected_segments']})
    with p._compaction_lock(dataset,blocking=True):
        from .compaction_work import preparation_cutoff
        prior = preparation_cutoff(dataset)
        # Called once at fresh run initialization, never to clear completed debt.
        if prior['through_hour'] or prior['pending']:
            if not contract.get('continuous_session'): raise ValueError('V2 preparation reservation already exists')
            hours=sorted(set(hours)|set(prior['pending']))
        checkpoint(dataset,'compaction/closed-preparation.json',dict(schema_version='v2-closed-preparation-v1',through_hour=hours[-1],pending=hours))
        s._publish(dataset/'compaction/preparation-enabled.json',dict(schema_version='v2-preparation-protection-v1'))


def create_frontier(root, plan, entries):
    from . import segment_certification as s, l2_persistence as p
    from .continuous_contract import read_contract
    from .v2_pipeline import read, publish
    from .v2_run import validate_contract
    from .active_part_index import ActivePartIndex
    contract = read_contract(root,plan["hour_start"])
    validate_contract(contract)
    identities = [i for i in contract["expected_segments"] if i["start_ms"] == plan["hour_start"]]
    if plan.get("frontier_schema") != "v2-closed-input-plan-v1" or plan["contract_hash"] != contract["contract_hash"]:
        raise ValueError("preparation requires a closed input plan")
    if sorted(s.digest(e["identity"]) for e in plan["products"]) != sorted(s.digest(i) for i in identities):
        raise ValueError("closed frontier product mismatch")
    sources, products, receipts = {}, {}, {}
    dataset_root = p._within(root, plan["l2_dataset"])
    for entry in entries:
        identity = entry["identity"]
        if len(entry["artifacts"]) > MAX_PARTS:
            raise ValueError("closed frontier receipt capacity exceeded")
        key = s.digest(identity)
        selected = []
        if entry.get("producer_receipt"):
            receipts[entry["producer_receipt"]] = s.artifact(root, entry["producer_receipt"], "coverage")
        if identity["capability"] == "MBP_L2":
            count = 0
            for ref in entry["artifacts"]:
                receipt = read(root, ref["path"])
                if receipt.get("schema_version") != "v2-l2-landing-receipt-v1" or receipt["run_id"] != contract["run_id"] or receipt["dataset"] != plan["l2_dataset"]:
                    raise ValueError("invalid closed L2 receipt")
                receipts[ref["path"]] = s.artifact(root, ref["path"], "coverage")
                count += receipt["counts"].get(key, 0)
                marker_name = receipt["marker_relative"]
                marker = read(dataset_root, marker_name)
                files = marker.get("files") if marker.get("schema_version") == "l2-parquet-group-commit-marker-v1" else [marker["output"]] if marker.get("schema_version") == p.COMPACTION_VERSION else None
                if files is None or files != receipt["landing"]["files"]:
                    raise ValueError("L2 receipt/marker disagreement")
                for file in files:
                    symbol = identity["instrument"].replace("-USDT-SWAP", "USDT")
                    if file["dataset"] not in {"frames", "controls", "checkpoints"} or f"/venue={identity['venue']}/symbol={symbol}/" not in file["relative_path"]:
                        continue
                    name = file["relative_path"]
                    item = dict(descriptor=file, marker=s.artifact(dataset_root, marker_name, "marker"))
                    if name in sources and sources[name] != item:
                        raise ValueError("conflicting closed source")
                    sources[name] = item
                    if len(sources) > MAX_PARTS:
                        raise ValueError("closed frontier part capacity exceeded")
                    if file["dataset"] in {"frames", "controls"}:
                        selected.append(name)
            if count != entry["counts"]["persisted"]:
                raise ValueError("closed L2 receipt count disagreement")
        else:
            for ref in entry["artifacts"]:
                receipts[ref["path"]] = s.artifact(root, ref["path"], ref["role"])
        products[key] = sorted(set(selected))
    if len(sources) > MAX_PARTS:
        raise ValueError("closed frontier part capacity exceeded")
    with p._compaction_lock(dataset_root), closing(ActivePartIndex(dataset_root, planning=True)) as index:
        index.apply(sorted({item["marker"]["path"] for item in sources.values()}))
        # A publication can include an older checkpoint or cross-day partition.
        # Resolve its canonical output only to inspect time metadata; do not let
        # a pre-existing older-hour compaction enlarge this hour's workset.
        first_hour = datetime.fromtimestamp(plan["hour_start"]/1000, timezone.utc).strftime("%Y-%m-%dT%H")
        last_hour = datetime.fromtimestamp((min(plan["hour_start"]+s.HOUR_MS, contract["end_ms"])-1)/1000, timezone.utc).strftime("%Y-%m-%dT%H")
        hours, markers = {}, {}
        for name in list(sources):
            key = p.path_identity(name, windows=p.WINDOWS_LINEAGE)
            row = index.db.execute("SELECT relative_path,descriptor,consumed_by FROM parts WHERE path=?", [key]).fetchone()
            if not row:
                raise ValueError("closed source missing from marker index")
            if row[1] is None:
                if row[2] not in markers:
                    marker, digest, *_ = index._marker(row[2])
                    if index.db.execute("SELECT digest FROM markers WHERE path=?", [row[2]]).fetchone() != (digest,):
                        raise ValueError("closed frontier marker hash mismatch")
                    markers[row[2]] = marker
                marker = markers[row[2]]
                if key not in {p.path_identity(value, windows=p.WINDOWS_LINEAGE) for value in marker["sources"]}:
                    raise ValueError("closed frontier source lineage mismatch")
                relative, descriptor = marker["output"]["relative_path"], marker["output"]
            else:
                relative, descriptor = row[0], json.loads(row[1])
            if relative not in hours:
                hours[relative] = p._source_metadata(p._within(dataset_root, relative), descriptor["dataset"])[0]
            if hours[relative] is not None and not first_hour <= hours[relative] <= last_hour:
                del sources[name]
        products = {key: [name for name in names if name in sources] for key, names in products.items()}
        generation = dict(feed_offset=index._meta("feed_offset"), counts=index.counts())
        # Verify marker lineage before protecting this hour against unrelated
        # compaction. Landing uses its independent short publication lock.
        resolve_sources(index, sources)
        hour = datetime.fromtimestamp((min(plan["hour_start"]+s.HOUR_MS, contract["end_ms"])-1)/1000, timezone.utc).strftime("%Y-%m-%dT%H")
        protect(dataset_root, hour, True)
    value = dict(schema_version="v2-preparation-frontier-v1", contract_hash=contract["contract_hash"],
        plan_hash=s.digest(plan), segment=dict(start_ms=max(plan["hour_start"], contract["start_ms"]), end_ms=min(plan["hour_start"]+s.HOUR_MS, contract["end_ms"])),
        required_products=identities, predecessors=[previous_identity(root,contract,i) for i in identities],
        source_identity=contract["commit_sha"], sources=sources, products=products, inputs=list(receipts.values()),
        index_generation=generation, through_hour=hour, dataset=plan["l2_dataset"])
    return value


def frontier_turn(root, plan, fault_hook=None):
    from .closed_frontier_index import prepare
    return prepare(root, plan, fault_hook)


def resolve_sources(index, sources, *, verify=True):
    """Resolve physical replacements while preserving exact sealed logical leaves."""
    from . import l2_persistence as p
    from .compaction_work import verify_provenance
    initial = {p.path_identity(name, windows=p.WINDOWS_LINEAGE): source for name, source in sources.items()}
    rows, markers, members, leaves_cache = {}, {}, {}, {}

    def row(key):
        if key not in rows:
            rows[key] = index.db.execute("SELECT relative_path,descriptor,introduced_by,consumed_by,fingerprint FROM parts WHERE path=?", [key]).fetchone()
            if rows[key] and rows[key][1] is not None:
                import hashlib
                if hashlib.sha256(rows[key][1].encode()).hexdigest()!=rows[key][4]:
                    raise ValueError("closed frontier descriptor hash mismatch")
        if not rows[key]:
            raise ValueError("closed source missing from marker index")
        return rows[key]

    def marker(name):
        if name not in markers:
            value, fingerprint, *_ = index._marker(name)
            if index.db.execute("SELECT digest FROM markers WHERE path=?", [name]).fetchone() != (fingerprint,):
                raise ValueError("closed frontier marker hash mismatch")
            markers[name] = value
            members[name] = {p.path_identity(n,windows=p.WINDOWS_LINEAGE) for n in value.get('sources',[])}
        return markers[name]

    def leaves(key, stack=frozenset()):
        if key in leaves_cache:
            return leaves_cache[key]
        if key in stack or len(stack)>=MAX_TURNS:
            raise ValueError("closed frontier lineage cycle")
        current = row(key)
        if key in initial:
            from .active_part_index import _json
            import hashlib
            if hashlib.sha256(_json(initial[key]['descriptor']).encode()).hexdigest()!=current[4]:
                raise ValueError("closed frontier descriptor mismatch")
            result = {key}
        else:
            value = marker(current[2])
            if value.get('schema_version')!=p.COMPACTION_VERSION:
                raise ValueError("compaction expanded closed frontier")
            if p.path_identity(value['output']['relative_path'],windows=p.WINDOWS_LINEAGE)!=key:
                raise ValueError("closed frontier compaction output mismatch")
            from .active_part_index import _json
            import hashlib
            if hashlib.sha256(_json(value['output']).encode()).hexdigest()!=current[4]:
                raise ValueError("closed frontier compaction descriptor mismatch")
            result = set()
            for name in value['sources']:
                result.update(leaves(p.path_identity(name,windows=p.WINDOWS_LINEAGE),stack|{key}))
            if not result or not result<=initial.keys():
                raise ValueError("compaction expanded closed frontier")
        leaves_cache[key] = result
        return result

    resolved = {}
    for name, source in sources.items():
        key = p.path_identity(name, windows=p.WINDOWS_LINEAGE)
        leaves(key)
        seen = set()
        while row(key)[1] is None:
            if key in seen or len(seen)>=MAX_TURNS:
                raise ValueError("closed frontier lineage cycle")
            seen.add(key)
            marker_path = row(key)[3]
            value = marker(marker_path)
            if key not in members[marker_path]:
                raise ValueError("closed frontier source lineage mismatch")
            key = p.path_identity(value['output']['relative_path'],windows=p.WINDOWS_LINEAGE)
            target = row(key)
            from .active_part_index import _json
            import hashlib
            if hashlib.sha256(_json(value['output']).encode()).hexdigest()!=target[4]:
                raise ValueError("closed frontier compaction output mismatch")
            leaves(key)
        current = row(key)
        resolved[name] = dict(path=current[0],descriptor=json.loads(current[1]),marker=current[2])
    if verify:
        verify_provenance(index, sorted({p.path_identity(v['path'],windows=p.WINDOWS_LINEAGE) for v in resolved.values()}))
    return resolved


def turn(root, plan, *, fault_hook=None):
    from . import segment_certification as s, l2_persistence as p
    from .v2_pipeline import prepare_hour, read, plan_folder
    from .active_part_index import ActivePartIndex
    folder = plan_folder(plan)
    frontier_file = f"{folder}/frontier.json"
    new_frontier = not (root/frontier_file).exists()
    with stage("FRONTIER_READ"):
        if new_frontier:
            frontier, progress = frontier_turn(root, plan, fault_hook)
            if progress is not None:
                return progress
        else:
            frontier = checked(root, frontier_file)
    if frontier["plan_hash"] != s.digest(plan) or frontier["contract_hash"] != read_contract(root,plan["hour_start"])["contract_hash"]:
        raise ValueError("closed frontier input disagreement")
    state_file = f"{folder}/preparation-checkpoint.json"
    with stage("CHECKPOINT_READ"):
        state = checked(root, state_file) if (root/state_file).exists() else dict(schema_version="v2-preparation-checkpoint-v1",
            frontier_hash=s.digest(frontier), phase="COMPACTION", turn=0, completed=[], failures=[], jobs=[])
    if state["frontier_hash"] != s.digest(frontier) or state["turn"] > MAX_TURNS or state["phase"] not in {"COMPACTION", "FREEZE", "COMPLETED"}:
        raise ValueError("preparation checkpoint scope disagreement")
    position = len(state["jobs"])+len(state["failures"])
    expected = frontier["required_products"][:position]
    actual = [item["identity"] for item in state["jobs"]+state["failures"]]
    if (len(actual) != len({s.digest(i) for i in actual}) or sorted(map(s.digest, expected)) != sorted(map(s.digest, actual))
            or len(state["completed"]) != len(state["jobs"]) or position > len(frontier["required_products"])
            or (state["phase"] == "COMPLETED") != (position == len(frontier["required_products"]))
            or (state["phase"] == "COMPACTION" and position)):
        raise ValueError("preparation identity checkpoint disagreement")
    for job, reference in zip(state["jobs"], state["completed"]):
        identity = job["identity"]
        idx = frontier["required_products"].index(identity)
        if (job["root"] != str(root) or job["previous_identity"] != frontier["predecessors"][idx]
                or reference["path"] != f"certification/{s.digest(identity)}/freeze.json"):
            raise ValueError("preparation job checkpoint disagreement")
    for outcome in state["failures"]:
        if outcome.get("result") == "PARTIAL_START":
            from .v2_hourly import verify_partial_start
            identity = outcome["identity"]
            entry = next(e for e in plan["products"] if e["identity"] == identity)
            verify_partial_start(read_contract(root, plan["hour_start"]), identity, read(root, entry["producer_receipt"]))
            if read(root, f"hours/{plan['hour_start']}/{s.digest(identity)}/boundary.json") != outcome:
                raise ValueError("startup boundary checkpoint disagreement")
    if new_frontier:
        digest = checkpoint(root, state_file, state)
        return dict(state="COMPACTION", jobs=[], failures=[], maintenance=dict(maintenance_quiescent=False),
                    checkpoint_hash=digest, turn=0, frontier_hash=s.digest(frontier))
    # Reverify each durable freeze before trusting the operational acknowledgement.
    for item in state["completed"]:
        if s.artifact(root, item["path"], "coverage") != item:
            raise ValueError("preparation completed freeze changed")
    if state["phase"] == "COMPLETED":
        return dict(state="COMPLETED", **state, maintenance=dict(maintenance_quiescent=True), checkpoint_hash=s.digest(state))
    if state["turn"] >= MAX_TURNS:
        raise ValueError("preparation turn capacity exhausted")
    dataset_root = p._within(root, frontier["dataset"])
    maintenance = dict(maintenance_quiescent=state["phase"] == "FREEZE")
    if state["phase"] == "COMPACTION":
        with stage("COMPACTION", frontier_parts=len(frontier["sources"])):
            with p._compaction_lock(dataset_root), closing(ActivePartIndex(dataset_root, planning=True)) as index:
                # The existing compactor verifies bytes/provenance for every
                # selected source before mutation. Unselected inputs remain
                # bound to their immutable frontier and are checked when used.
                resolved = resolve_sources(index, frontier["sources"], verify=False)
                keys = sorted({p.path_identity(item["path"], windows=p.WINDOWS_LINEAGE) for item in resolved.values()})
                maintenance = p._compact_dataset(dataset_root, force=True, max_groups=1, through_hour=frontier["through_hour"], index=index, scope_paths=keys, fault_hook=fault_hook)
        if maintenance["maintenance_quiescent"]:
            state["phase"] = "FREEZE"
    else:
        identities = frontier["required_products"]
        position = len(state["jobs"])+len(state["failures"])
        if position >= len(identities):
            raise ValueError("preparation identity cursor disagreement")
        identity = identities[position]
        with stage("FREEZE_IDENTITY", identity=s.digest(identity)):
            def refs(selected):
                entry = next(e for e in plan["products"] if e["identity"] == selected)
                expected = {item["path"]: item for item in frontier["inputs"]}
                if s.artifact(root, entry["producer_receipt"], "coverage") != expected.get(entry["producer_receipt"]):
                    raise ValueError("closed producer receipt changed")
                if selected["capability"] != "MBP_L2":
                    values = [s.artifact(root, ref["path"], ref["role"]) for ref in entry["artifacts"]]
                    if any(expected.get(item["path"]) != item for item in values):
                        raise ValueError("closed input content changed")
                    return values
                with p._compaction_lock(dataset_root), closing(ActivePartIndex(dataset_root, planning=True)) as index:
                    from .compaction_work import verify_provenance
                    resolved = resolve_sources(index, frontier["sources"], verify=False)
                    verify_provenance(index, sorted({p.path_identity(resolved[name]["path"], windows=p.WINDOWS_LINEAGE)
                        for name in frontier["products"][s.digest(selected)]}))
                    result = {}
                    for name in frontier["products"][s.digest(selected)]:
                        item = resolved[name]
                        for relative, role in ((item["path"], "data"), (item["marker"], "marker")):
                            full = f"{frontier['dataset']}/{relative}"
                            if full not in result:
                                result[full] = s.artifact(root, full, role)
                    return list(result.values())
            result = prepare_hour(root, plan, identity_only=s.digest(identity), maintenance_result=maintenance, artifact_resolver=refs)
            if len(result["jobs"])+len(result["failures"]) != 1:
                raise ValueError("identity turn did not converge")
            state["jobs"].extend(result["jobs"])
            state["failures"].extend(result["failures"])
            if result["jobs"]:
                state["completed"].append(s.artifact(root, f"certification/{s.digest(identity)}/freeze.json", "coverage"))
            if len(state["jobs"])+len(state["failures"]) == len(identities):
                state["phase"] = "COMPLETED"
                with p._compaction_lock(dataset_root):
                    # A REST-only scope must not release unprepared L2 inputs.
                    contract = read_contract(root,plan["hour_start"])
                    pending = any(not ((root/f"certification/{s.digest(i)}/freeze.json").is_file()
                        or (root/f"hours/{plan['hour_start']}/{s.digest(i)}/failure.json").is_file()
                        or (root/f"hours/{plan['hour_start']}/{s.digest(i)}/boundary.json").is_file())
                        for i in contract["expected_segments"] if i["start_ms"] == plan["hour_start"] and i["capability"] == "MBP_L2")
                    protect(dataset_root, frontier["through_hour"], pending)
    if fault_hook:
        fault_hook("preparation_before_checkpoint")
    state["turn"] += 1
    digest = checkpoint(root, state_file, state)
    return dict(state=state["phase"], jobs=state["jobs"], failures=state["failures"], maintenance=maintenance,
                checkpoint_hash=digest, turn=state["turn"], frontier_hash=s.digest(frontier))


def owner(root, token):
    from . import l2_persistence as p
    from .v2_pipeline import read
    with p._compaction_lock(root, filename="preparation-owner.lock"):
        with p._compaction_lock(root, filename="preparation-turn.lock"):
            previous = read(root, "preparation-owner.json") if (root/"preparation-owner.json").exists() else None
            state = dict(schema_version="v2-preparation-owner-v1", owner_id=token, pid=os.getpid(), utc=utc(), state="ACTIVE",
                         previous_state="STALE" if previous and previous["state"] == "ACTIVE" else previous["state"] if previous else None)
            p._atomic_json(root/"preparation-owner.json", state)
        print(json.dumps(dict(state="ACTIVE", owner_id=token, previous_state=state["previous_state"], pid=os.getpid())), flush=True)
        result = sys.stdin.readline().strip()
        # EOF after a dead parent is stale. OS locks, never persisted PIDs,
        # determine whether a new owner may recover the run.
        state.update(state="COMPLETED" if result == "COMPLETED" else "FAILED" if result else "STALE", finished_at=utc())
        p._atomic_json(root/"preparation-owner.json", state)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["owner", "turn"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--input", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    emit("PYTHON_ENTRY", entry_monotonic=ENTRY)
    if args.command == "owner":
        owner(root, args.owner)
        return
    # The venv launcher may outlive Node's child handle. Bound the actual Python
    # process as well, without ever killing a reused/stale PID.
    def deadline():
        emit("CHILD_TIMEOUT", termination_action="EXIT_SELF", elapsed_ms=(time.perf_counter()-ENTRY)*1000)
        os._exit(124)
    watchdog = threading.Timer(max(0, 120 - (time.perf_counter()-ENTRY)), deadline)
    watchdog.daemon = True
    watchdog.start()
    try:
        from . import l2_persistence as p
        from .v2_pipeline import read
        emit("IMPORT_COMPLETE")
        with p._compaction_lock(root, filename="preparation-turn.lock"):
            current = read(root, "preparation-owner.json")
            if current["state"] != "ACTIVE" or current["owner_id"] != args.owner:
                raise ValueError("preparation owner identity lost")
            result = turn(root, json.loads(args.input.read_text(encoding="utf8")))
        emit("RESULT_SERIALIZATION")
        print(json.dumps(result), flush=True)
        emit("RESULT_FLUSH")
        emit("PROCESS_METRICS", metrics=p._process_metrics())
    finally:
        watchdog.cancel()


if __name__ == "__main__":
    main()
