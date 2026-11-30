import json
from copy import deepcopy

import pytest

from backtest.discovery.data import segment_certification as s


SOURCE = dict(run_id="fixture", source="public", capability="MBP_L2", venue="binance", product="book",
              instrument="BTCUSDT", schema_version="exact-l2-frame-v1", source_contract_version="1")


def prepared(tmp_path, hour=0, rows=2):
    identity = s.segment_identity(SOURCE, hour * s.HOUR_MS)
    for suffix in ("data", "marker", "coverage"):
        (tmp_path / f"{hour}.{suffix}").write_text(str(hour))
    artifacts = [s.artifact(tmp_path, f"{hour}.{role}", role) for role in ("data", "marker", "coverage")]
    s.freeze(tmp_path, identity, artifacts, barrier_ms=(hour+1)*s.HOUR_MS,
             counts=dict(raw=rows, normalized=rows, persisted=rows), coverage_start_ms=hour*s.HOUR_MS,
             coverage_end_ms=(hour+1)*s.HOUR_MS)
    return identity


def valid(frozen, previous):
    return dict(checks=dict.fromkeys(s.CHECKS, "PASS"), duplicates=0, conflicts=0, gaps=0,
                persisted=frozen["counts"]["persisted"], strict_st_minus="PASS",
                start_checkpoint=previous["evidence"]["end_checkpoint"] if previous else "seed",
                end_checkpoint=str(frozen["identity"]["end_ms"]),
                previous_sequence=previous["evidence"]["sequence_end"] if previous else None,
                sequence_start=str(frozen["identity"]["start_ms"]), sequence_end=str(frozen["identity"]["end_ms"]))


def test_hour_assignment_freeze_and_chain(tmp_path):
    assert s.segment_identity(SOURCE, s.HOUR_MS-1)["start_ms"] == 0
    assert s.segment_identity(SOURCE, s.HOUR_MS)["start_ms"] == s.HOUR_MS
    ids = [prepared(tmp_path, hour) for hour in range(2)]
    first = s.certify(tmp_path, ids[0], valid)
    second = s.certify(tmp_path, ids[1], valid, previous=first)
    assert s.certify(tmp_path, ids[1], valid, previous=first) == second
    result = s.reconcile(tmp_path, ids, [second, first], totals=dict(raw=4, normalized=4, persisted=4),
                         terminal=dict.fromkeys(("source_identity", "final_authority", "maintenance_quiescence", "spool", "publication", "coverage"), "PASS"))
    assert result["verdict"] == "PASS"
    for bad in ([first], [first, first], [second]):
        with pytest.raises(ValueError):
            s.reconcile(tmp_path, ids, bad, totals={}, terminal={})
    # Provenance mutation invalidates descendants before reading raw history.
    (tmp_path / "0.marker").write_text("tampered")
    with pytest.raises(ValueError, match="mutated"):
        s.reconcile(tmp_path, ids, [first, second], totals={}, terminal={})


def test_no_false_pass_and_recovery(tmp_path):
    identity = prepared(tmp_path)
    directory = tmp_path / "certification" / s.digest(identity)
    (directory / ".certificate.json.dead.tmp").write_text("partial")
    cert = s.certify(tmp_path, identity, valid)
    (directory / "seal.json").unlink()  # death after certificate before seal
    with pytest.raises(FileNotFoundError):
        s.verify_certificate(tmp_path, cert)
    assert s.certify(tmp_path, identity, valid) == cert
    (directory / "certificate.json").unlink()  # lost derived state can be rebuilt
    assert s.certify(tmp_path, identity, valid) == cert
    (tmp_path / "0.data").write_text("mutation")
    with pytest.raises(ValueError, match="mutated"):
        s.verify_certificate(tmp_path, cert)
    with pytest.raises(ValueError, match="mutated"):
        s.verify_certificate(tmp_path, cert, audit_data=True)
    with pytest.raises(ValueError, match="mutated"):
        s.certify(tmp_path, identity, valid)


@pytest.mark.parametrize("failure", ["gaps", "duplicates", "conflicts", "checkpoint", "strict_st_minus", "coverage"])
def test_failed_validation_never_seals(tmp_path, failure):
    identity = prepared(tmp_path)
    def invalid(frozen, previous):
        result = valid(frozen, previous)
        if failure in result["checks"]:
            result["checks"][failure] = "FAIL"
        else:
            result[failure] = "FAIL" if failure == "strict_st_minus" else 1
        return result
    assert s.certify(tmp_path, identity, invalid)["verdict"] == "FAIL"
    assert not (tmp_path / "certification" / s.digest(identity) / "seal.json").exists()


def test_incomplete_boundary_and_backlog(tmp_path):
    identity = prepared(tmp_path)
    frozen = json.loads((tmp_path / "certification" / s.digest(identity) / "freeze.json").read_text())
    with pytest.raises(ValueError, match="not closed"):
        s.freeze(tmp_path, identity, frozen["artifacts"], barrier_ms=1, counts=frozen["counts"], coverage_start_ms=0, coverage_end_ms=s.HOUR_MS)
    first = s.certify(tmp_path, identity, valid)
    second_id = prepared(tmp_path, 1, rows=0)
    def invalid(frozen, previous):
        result = valid(frozen, previous)
        result["start_checkpoint"] = "invented"
        return result
    with pytest.raises(ValueError, match="checkpoint continuity"):
        s.certify(tmp_path, second_id, invalid, previous=first)
    assert s.certify(tmp_path, second_id, valid, previous=first)["verdict"] == "PASS"
    assert s.backlog([0], now_ms=s.HOUR_MS+1)["state"] == "DEGRADED / BACKLOG"


@pytest.mark.parametrize("mutation", ["size", "same_size", "preserved_mtime", "replacement", "unchanged_certificate"])
def test_normal_integrity_detects_all_artifact_mutations(tmp_path, monkeypatch, mutation):
    import os
    identity = prepared(tmp_path)
    cert = s.certify(tmp_path, identity, valid)
    file = tmp_path/"0.data"
    before = file.stat()
    stats = s.data_stats(tmp_path, cert["artifacts"], all_roles=True)
    if mutation == "replacement":
        replacement = tmp_path/"replacement"
        replacement.write_text("X")
        os.replace(replacement, file)
    else:
        file.write_text("XX" if mutation == "size" else "X")
    if mutation in {"preserved_mtime", "replacement", "unchanged_certificate"}:
        os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
        # Even on hosts where ctime/inode cannot be restored, prove the normal
        # byte check independently of EVERY metadata shortcut, using real bytes.
        monkeypatch.setattr(s, "data_stats", lambda *a, **kw: stats)
    certificate_path = tmp_path/"certification"/s.digest(identity)/"certificate.json"
    assert json.loads(certificate_path.read_text()) == cert
    with pytest.raises(ValueError, match="mutated"):
        s.verify_certificate(tmp_path, cert)


def test_normal_certificate_and_chain_tamper_detection(tmp_path):
    identities = [prepared(tmp_path, h) for h in (0,1)]
    first = s.certify(tmp_path, identities[0], valid)
    second = s.certify(tmp_path, identities[1], valid, previous=first)
    changed = deepcopy(second)
    changed["previous"] = "0"*64
    with pytest.raises(ValueError, match="certificate hash"):
        s.verify_certificate(tmp_path, changed)
    # Even consistently rewritten local derived files cannot invent a predecessor.
    changed["certificate_hash"] = s.digest({k: v for k, v in changed.items() if k != "certificate_hash"})
    directory = tmp_path/"certification"/s.digest(identities[1])
    (directory/"certificate.json").write_text(json.dumps(changed))
    seal = json.loads((directory/"seal.json").read_text())
    seal["certificate_hash"] = changed["certificate_hash"]
    (directory/"seal.json").write_text(json.dumps(seal))
    with pytest.raises(ValueError, match="broken certificate chain"):
        s.reconcile(tmp_path, identities, [first,changed], totals={}, terminal={})


def test_rotating_normal_byte_audit_is_bounded_persistent_and_sticky(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "AUDIT_FILES", 1)
    monkeypatch.setattr(s, "AUDIT_BYTES", 4)
    monkeypatch.setattr(s, "MAX_ARTIFACT_BYTES", 8)
    artifacts = []
    for n in range(4):
        name = f"{n}.data"
        (tmp_path/name).write_text("bytes")
        artifacts.append(s.artifact(tmp_path,name,"data"))
    first = s.audit_contents(tmp_path, artifacts)
    assert first == dict(last_path="0.data", files=1, bytes=5, maximum_detection_calls=4)
    with pytest.raises(ValueError, match="bounded hash capacity"):
        s.storage._sha256_file(tmp_path/"0.data", maximum_bytes=4)
    # A genuinely fresh process advances the same atomic cursor.
    import subprocess
    import sys
    (tmp_path/"inventory.json").write_text(json.dumps(artifacts))
    script = """
import json,sys
from pathlib import Path
from backtest.discovery.data import segment_certification as s
s.AUDIT_FILES=1; s.AUDIT_BYTES=4; s.MAX_ARTIFACT_BYTES=8
root=Path(sys.argv[1])
print(json.dumps(s.audit_contents(root,json.loads((root/'inventory.json').read_text()))))
"""
    restarted = subprocess.run([sys.executable,"-B","-c",script,str(tmp_path)], capture_output=True, check=True, timeout=30)
    assert json.loads(restarted.stdout)["last_path"] == "1.data"
    (tmp_path/"3.data").write_text("other")
    assert s.audit_contents(tmp_path, artifacts)["last_path"] == "2.data"
    with pytest.raises(ValueError, match="mutated"):
        s.audit_contents(tmp_path, artifacts)
    (tmp_path/"3.data").write_text("bytes")
    with pytest.raises(ValueError, match="prior integrity failure"):
        s.audit_contents(tmp_path, artifacts)
    assert json.loads((tmp_path/"terminal-failure.json").read_text())["result"] == "FAIL"


def test_run_reconciliation_uses_one_global_quantum_and_deep_audit_checks_all(tmp_path, monkeypatch):
    identities = [prepared(tmp_path, h) for h in (0,1)]
    first = s.certify(tmp_path, identities[0], valid)
    second = s.certify(tmp_path, identities[1], valid, previous=first)
    monkeypatch.setattr(s, "AUDIT_FILES", 1)
    original = s.artifact
    reads = []
    def counted(root, name, role):
        reads.append(name)
        return original(root,name,role)
    monkeypatch.setattr(s,"artifact",counted)
    totals = dict(raw=4,normalized=4,persisted=4)
    terminal = dict.fromkeys(("source_identity","final_authority","maintenance_quiescence","spool","publication","coverage"),"PASS")
    s.reconcile(tmp_path,identities,[first,second],totals=totals,terminal=terminal)
    assert len(reads) == 1
    reads.clear()
    s.reconcile(tmp_path,identities,[first,second],totals=totals,terminal=terminal,audit_data=True)
    assert len(reads) == 6
