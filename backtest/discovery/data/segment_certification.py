"""Derived hourly certificates. Immutable source data and commit markers remain authority.

Ingestion supplies a durable barrier, never a wall-clock guess at completeness.
Capability validators read the frozen canonical artifacts and return replay evidence.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import l2_persistence as storage

HOUR_MS = 3_600_000
VERSION = "hourly-segment-certificate-v1"
MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
AUDIT_BYTES = 128 * 1024 * 1024
AUDIT_FILES = 16
IDENTITY_FIELDS = ("run_id", "source", "capability", "venue", "product", "instrument",
                   "schema_version", "source_contract_version")
CHECKS = ("accounting", "integrity", "source_identity", "markers", "authority",
          "compaction", "replay", "checkpoint", "coverage")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def integer(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid {name}")
    return value


def segment_identity(source, available_ms):
    """Half-open UTC hours in the existing canonical availability-time domain."""
    integer(available_ms, "availability time")
    if any(not isinstance(source.get(k), str) or not source[k] for k in IDENTITY_FIELDS):
        raise ValueError("incomplete segment source identity")
    start = available_ms // HOUR_MS * HOUR_MS
    return {**{k: source[k] for k in IDENTITY_FIELDS}, "start_ms": start, "end_ms": start + HOUR_MS}


def validate_identity(identity):
    if identity != segment_identity(identity, identity["start_ms"]):
        raise ValueError("invalid hourly identity")


def artifact(root, relative_path, role):
    file = storage._within(Path(root).resolve(), relative_path)
    if file.name.endswith(".tmp") or role not in {"data", "marker", "checkpoint", "coverage"}:
        raise ValueError("invalid canonical artifact")
    if file.stat().st_size > MAX_ARTIFACT_BYTES:
        raise ValueError("canonical artifact exceeds bounded integrity audit capacity")
    return {"path": relative_path, "role": role, "sha256": storage._sha256_file(file, maximum_bytes=MAX_ARTIFACT_BYTES),
            "bytes": file.stat().st_size}


def verify_artifacts(root, artifacts):
    if len({a["path"] for a in artifacts}) != len(artifacts):
        raise ValueError("duplicate canonical artifact")
    for item in artifacts:
        if artifact(root, item["path"], item["role"]) != item:
            raise ValueError(f"canonical artifact mutated: {item['path']}")


def _publish(target, value):
    from .node_role import require_factual_write
    require_factual_write(target)
    # Called under the OS-owned certificate lock: duplicate attempts compare exactly.
    if target.exists():
        if json.loads(target.read_text(encoding="utf8")) != value:
            raise ValueError(f"conflicting derived publication: {target.name}")
    else:
        # A process killed before atomic replacement can leave its private temp.
        # Reuse the established fsync/replace implementation with a unique temp PID tag.
        temporary = storage.python_temporary(target)
        if temporary.exists():
            temporary.unlink()
        storage._atomic_json(target, value)


def freeze(root, identity, artifacts, *, barrier_ms, counts, coverage_start_ms, coverage_end_ms):
    """Persist an input manifest after the producer flush/ack barrier has closed the hour.

    Artifacts can span hours; validators must select [start,end) and count only that
    segment's rows. Sharing a physical file is not duplicate logical authority.
    """
    validate_identity(identity)
    for key in ("raw", "normalized", "persisted"):
        integer(counts.get(key), key)
    integer(barrier_ms, "durable producer barrier")
    if barrier_ms < coverage_end_ms or not (identity["start_ms"] <= coverage_start_ms < coverage_end_ms <= identity["end_ms"]):
        raise ValueError("segment not closed by durable barrier")
    if not {"marker", "coverage"}.issubset({a["role"] for a in artifacts}):
        raise ValueError("missing source commit/coverage evidence")
    verify_artifacts(root, artifacts)
    value = {"schema_version": "hourly-segment-freeze-v1", "identity": identity,
             "artifacts": sorted(artifacts, key=lambda a: a["path"]), "counts": counts,
             "barrier_ms": barrier_ms, "coverage_start_ms": coverage_start_ms, "coverage_end_ms": coverage_end_ms}
    target = Path(root) / "certification" / digest(identity) / "freeze.json"
    with storage._compaction_lock(root, filename="certification.lock", blocking=True):
        _publish(target, value)
    return value


def validate_evidence(frozen, evidence):
    checks = evidence.get("checks", {})
    if any(checks.get(key) not in {"PASS", "FAIL", "INCONCLUSIVE"} for key in CHECKS):
        raise ValueError("incomplete capability validation evidence")
    for name in ("duplicates", "conflicts", "gaps", "persisted"):
        integer(evidence.get(name), name)
    for key in ("start_checkpoint", "end_checkpoint", "sequence_start", "sequence_end", "strict_st_minus"):
        if key not in evidence:
            raise ValueError(f"missing evidence: {key}")
    counts = frozen["counts"]
    if len(set(counts[k] for k in ("raw", "normalized", "persisted"))) != 1 or evidence["persisted"] != counts["persisted"]:
        raise ValueError("segment accounting mismatch")
    if evidence["conflicts"] or evidence["gaps"] or evidence["duplicates"]:
        return "FAIL"
    if frozen["identity"]["capability"] == "MBP_L2" and evidence["strict_st_minus"] != "PASS":
        return "FAIL"
    if "FAIL" in checks.values():
        return "FAIL"
    return "PASS" if all(checks[k] == "PASS" for k in CHECKS) else "INCONCLUSIVE"


def continuity(previous, identity, evidence):
    if previous is None:
        return
    old = previous["identity"]
    if any(old[k] != identity[k] for k in IDENTITY_FIELDS) or old["end_ms"] != identity["start_ms"]:
        raise ValueError("certificate identity/boundary discontinuity")
    if previous["verdict"] != "PASS" or previous["evidence"]["end_checkpoint"] != evidence["start_checkpoint"]:
        raise ValueError("checkpoint continuity not proven")
    # Native sequence semantics are checked by the capability validator. Comparing
    # adjacent sequence integers here would be wrong for Binance/OKX/state polls.
    if previous["evidence"]["sequence_end"] != evidence.get("previous_sequence"):
        raise ValueError("sequence frontier continuity not proven")


def certify(root, identity, validator, *, previous=None):
    """One serialized, crash-retryable publication; validation runs outside the lock."""
    directory = Path(root) / "certification" / digest(identity)
    frozen = json.loads((directory / "freeze.json").read_text(encoding="utf8"))
    if frozen["identity"] != identity:
        raise ValueError("freeze identity mismatch")
    validate_identity(identity)
    verify_artifacts(root, frozen["artifacts"])
    if previous is not None:
        verify_certificate(root, previous, content_audit=False)
    evidence = validator(frozen, previous)
    verdict = validate_evidence(frozen, evidence)
    continuity(previous, identity, evidence)
    value = {"schema_version": VERSION, "identity": identity, "freeze_hash": digest(frozen),
             "artifacts": frozen["artifacts"], "counts": frozen["counts"], "evidence": evidence,
             "previous": previous["certificate_hash"] if previous else None, "verdict": verdict}
    value["certificate_hash"] = digest(value)
    # Detect mutation during validation before sealing the derived evidence.
    verify_artifacts(root, frozen["artifacts"])
    with storage._compaction_lock(root, filename="certification.lock", blocking=True):
        if digest(json.loads((directory / "freeze.json").read_text(encoding="utf8"))) != value["freeze_hash"]:
            raise ValueError("freeze changed during certification")
        _publish(directory / "certificate.json", value)
        if verdict == "PASS":
            seal = directory / "seal.json"
            if seal.exists():
                verify_certificate(root, value, content_audit=False)
            else:
                _publish(seal, {"certificate_hash": value["certificate_hash"],
                                "artifact_stats": data_stats(root, frozen["artifacts"], all_roles=True)})
    return value


def data_stats(root, artifacts, *, all_roles=False):
    result = {}
    for item in artifacts:
        if not all_roles and item["role"] != "data":
            continue
        info = storage._within(Path(root), item["path"]).stat()
        result[item["path"]] = [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino]
    return result


def _verify_certificate_record(root, certificate):
    if (Path(root)/"certification/content-integrity-failure.json").exists():
        raise ValueError("canonical artifact mutated: prior integrity failure")
    value = {k: v for k, v in certificate.items() if k != "certificate_hash"}
    if certificate.get("schema_version") != VERSION or digest(value) != certificate.get("certificate_hash"):
        raise ValueError("certificate hash mismatch")
    validate_identity(certificate["identity"])
    directory = Path(root) / "certification" / digest(certificate["identity"])
    frozen = json.loads((directory / "freeze.json").read_text(encoding="utf8"))
    if digest(frozen) != certificate["freeze_hash"] or frozen["artifacts"] != certificate["artifacts"] or frozen["counts"] != certificate["counts"]:
        raise ValueError("frozen evidence changed")
    if json.loads((directory / "certificate.json").read_text(encoding="utf8")) != certificate:
        raise ValueError("published certificate changed")
    if validate_evidence(frozen, certificate["evidence"]) != certificate["verdict"]:
        raise ValueError("certificate verdict inconsistent")
    if "predecessor_epoch" in certificate["evidence"]:
        from .v2_hourly import verify_epoch
        verify_epoch(root, certificate, frozen)
    return frozen


def verify_portable_certificate(root, certificate):
    """Read-only replica proof; original native seals remain byte-for-byte intact."""
    from .node_role import contained
    for item in certificate["artifacts"]:
        contained(root, item["path"])
    frozen = _verify_certificate_record(root, certificate)
    identity = certificate["identity"]
    if (frozen.get("schema_version") != "hourly-segment-freeze-v1" or frozen["identity"] != identity
            or not identity["start_ms"] <= frozen["coverage_start_ms"] < frozen["coverage_end_ms"] <= identity["end_ms"]
            or frozen["barrier_ms"] < frozen["coverage_end_ms"] or certificate["verdict"] != "PASS"):
        raise ValueError("invalid portable certified scope")
    seal = json.loads((Path(root)/"certification"/digest(identity)/"seal.json").read_text(encoding="utf8"))
    recorded = seal.get("artifact_stats", seal.get("data_stats", {}))
    selected = certificate["artifacts"] if "artifact_stats" in seal else [a for a in certificate["artifacts"] if a["role"] == "data"]
    if (seal.get("certificate_hash") != certificate["certificate_hash"]
            or set(recorded) != {a["path"] for a in selected}
            or any(recorded[a["path"]][0] != a["bytes"] for a in selected)):
        raise ValueError("portable seal binding mismatch")
    verify_artifacts(root, certificate["artifacts"])


def verify_certificate(root, certificate, *, audit_data=False, content_audit=True):
    _verify_certificate_record(root, certificate)
    directory = Path(root) / "certification" / digest(certificate["identity"])
    if certificate["verdict"] == "PASS":
        seal = json.loads((directory / "seal.json").read_text(encoding="utf8"))
        if seal.get("certificate_hash") != certificate["certificate_hash"]:
            raise ValueError("missing/conflicting segment seal")
        all_roles = "artifact_stats" in seal
        recorded = seal.get("artifact_stats" if all_roles else "data_stats", {})
        current_stats = data_stats(root, certificate["artifacts"], all_roles=all_roles)
        if set(recorded) != set(current_stats):
            raise ValueError("seal artifact inventory changed")
        if any(recorded[name] != info for name, info in current_stats.items()):
            raise ValueError("canonical artifact mutated: sealed metadata changed")
        # Old seals remain readable; their non-data identities were not stat-bound.
        if not all_roles:
            verify_artifacts(root, [a for a in certificate["artifacts"] if a["role"] != "data"])
    if audit_data:
        verify_artifacts(root, certificate["artifacts"])
    elif content_audit:
        audit_contents(root, certificate["artifacts"], scope=certificate["certificate_hash"])


def audit_contents(root, artifacts, *, scope="run"):
    """Persistent round-robin byte verification, independent of stat metadata.

    At least one whole artifact is checked per successful call. A stable inventory
    of F files is fully covered within F calls, including process restarts. The
    preferred quantum is 128 MiB / 16 files; one larger file (at most 512 MiB) is
    allowed so it cannot starve. No new fact or authority is created by the cursor.
    """
    from bisect import bisect_right
    root = Path(root)
    unique = {}
    for item in artifacts:
        if item["path"] in unique and unique[item["path"]] != item:
            raise ValueError("conflicting artifact content identity")
        if not 0 <= item["bytes"] <= MAX_ARTIFACT_BYTES:
            raise ValueError("canonical artifact exceeds bounded integrity audit capacity")
        unique[item["path"]] = item
    keys = sorted(unique)
    if not keys:
        return dict(files=0, bytes=0, maximum_detection_calls=0)
    cursor = root/"certification"/f"content-audit-{digest(scope)}.json"
    with storage._compaction_lock(root, filename="content-audit.lock", blocking=True):
        if (root/"certification/content-integrity-failure.json").exists():
            raise ValueError("canonical artifact mutated: prior integrity failure")
        state = json.loads(cursor.read_text()) if cursor.exists() else {"last_path": ""}
        if not isinstance(state.get("last_path"), str):
            raise ValueError("invalid content audit cursor")
        offset = bisect_right(keys, state["last_path"]) % len(keys)
        checked, bytes_read = 0, 0
        for step in range(min(len(keys), AUDIT_FILES)):
            name = keys[(offset+step) % len(keys)]
            item = unique[name]
            if checked and bytes_read+item["bytes"] > AUDIT_BYTES:
                break
            try:
                verify_artifacts(root, [item])
            except (ValueError, OSError) as error:
                failure = dict(schema_version="v2-content-integrity-failure-v1", result="FAIL", path=name,
                               expected_sha256=item["sha256"], reason="CANONICAL_CONTENT_MUTATED")
                contract = root/"v2-run-contract.json"
                if contract.exists():
                    failure["run_id"] = json.loads(contract.read_text(encoding="utf8"))["run_id"]
                _publish(root/"certification/content-integrity-failure.json", failure)
                if not (root/"terminal-failure.json").exists():
                    _publish(root/"terminal-failure.json", failure)
                raise ValueError(f"canonical artifact mutated: {name}") from error
            bytes_read += item["bytes"]
            checked += 1
            state["last_path"] = name
        state.update(files=checked, bytes=bytes_read, maximum_detection_calls=len(keys))
        storage._atomic_json(cursor, state)
        return state


def published_inventory(root):
    """Validate each seal against its immutable contract, streaming certificates."""
    from itertools import islice
    root = Path(root)
    contract_path = root/"v2-run-contract.json"
    if contract_path.is_symlink() or (root/"certification").is_symlink():
        raise ValueError("linked segment inventory")
    continuous = (root/"continuous-session.json").exists() and not contract_path.exists()
    expected, maximum = None, 450
    if contract_path.exists():
        if contract_path.stat().st_size > 4*1024*1024:
            raise ValueError("run contract inventory bound exceeded")
        from .v2_run import validate_contract
        contract = json.loads(contract_path.read_text(encoding="utf8"))
        validate_contract(contract)
        expected = {digest(identity): identity for identity in contract["expected_segments"]}
        maximum = len(expected)
        if not 0 < maximum <= 4096:
            raise ValueError("run contract segment bound exceeded")
    seals = (root/"certification").glob("*/seal.json")
    if not continuous:
        seals = list(islice(seals, maximum+1))
    if not continuous and len(seals) > maximum:
        raise ValueError("published segment integrity inventory bound exceeded")
    day, daily = None, None
    for seal in seals:
        if seal.is_symlink() or seal.parent.is_symlink():
            raise ValueError("linked segment inventory")
        certificate_path = seal.with_name("certificate.json")
        if certificate_path.is_symlink():
            raise ValueError("linked segment inventory")
        if certificate_path.stat().st_size > 32*1024*1024:
            raise ValueError("published certificate byte bound exceeded")
        cert = json.loads(certificate_path.read_text(encoding="utf8"))
        if continuous:
            from .continuous_contract import read_contract, DAY
            current_day = cert["identity"]["start_ms"]//DAY
            if current_day != day:
                daily = read_contract(root, cert["identity"]["start_ms"])
                day = current_day
                expected = {digest(identity): identity for identity in daily["expected_segments"]}
        if (seal.parent.name != digest(cert["identity"])
                or expected is not None and expected.get(seal.parent.name) != cert["identity"]):
            raise ValueError("published segment outside required contract")
        verify_certificate(root, cert, content_audit=False)
        yield cert


def audit_published(root):
    """The production worker advances one global audit quantum after each seal."""
    # shortcut: global inventory cost grows with retained evidence; shard the
    # derived audit inventory when scans approach the certification child budget.
    return audit_contents(root, (a for cert in published_inventory(root) for a in cert["artifacts"]))


def reconcile(root, expected, certificates, *, totals, terminal, audit_data=False, portable=False):
    """No data replay: exact manifest coverage, hash chains, boundaries, global totals."""
    expected_ids = [digest(i) for i in expected]
    actual_ids = [digest(c["identity"]) for c in certificates]
    if not expected_ids or len(set(expected_ids)) != len(expected_ids) or len(set(actual_ids)) != len(actual_ids) or set(expected_ids) != set(actual_ids):
        raise ValueError("missing/duplicate/unexpected required segment")
    by_source = {}
    for cert in sorted(certificates, key=lambda c: c["identity"]["start_ms"]):
        if portable:
            verify_portable_certificate(root, cert)
        else:
            verify_certificate(root, cert, audit_data=audit_data, content_audit=False)
        if cert["verdict"] != "PASS":
            raise ValueError("required segment is not PASS")
        key = tuple(cert["identity"][k] for k in IDENTITY_FIELDS)
        prior = by_source.get(key)
        if cert["previous"] != (prior["certificate_hash"] if prior else None):
            raise ValueError("broken certificate chain")
        continuity(prior, cert["identity"], cert["evidence"])
        by_source[key] = cert
    if not audit_data and not portable:
        audit_contents(root, [a for c in certificates for a in c["artifacts"]])
    computed = {k: sum(c["counts"][k] for c in certificates) for k in ("raw", "normalized", "persisted")}
    if totals != computed:
        raise ValueError("global accounting mismatch")
    if any(terminal.get(k) != "PASS" for k in ("source_identity", "final_authority", "maintenance_quiescence", "spool", "publication", "coverage")):
        raise ValueError("run terminal evidence not PASS")
    value = {"schema_version": "hourly-run-certificate-v1", "segments": sorted(c["certificate_hash"] for c in certificates),
             "totals": computed, "terminal": terminal, "verdict": "PASS"}
    return {**value, "certificate_hash": digest(value)}


def backlog(pending_end_ms, *, now_ms, maximum_pending=32, maximum_lag_ms=HOUR_MS):
    integer(now_ms, "now")
    if maximum_pending < 1 or maximum_lag_ms < 1:
        raise ValueError("invalid backlog bounds")
    lag = max((max(0, now_ms - end) for end in pending_end_ms), default=0)
    return {"pending_segments": len(pending_end_ms), "validation_lag_ms": lag,
            "state": "DEGRADED / BACKLOG" if len(pending_end_ms) >= maximum_pending or lag > maximum_lag_ms else "HEALTHY"}
