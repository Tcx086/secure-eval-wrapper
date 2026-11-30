"""Run reconciliation binds hourly evidence to the complete canonical V2 contract."""
import argparse
import json
import re
from pathlib import Path

from . import l2_persistence as storage
from . import segment_certification as s
from .v2_manifest import load_manifest, expected_segments


def create_contract(run_id, commit, start_ms, end_ms, producer_barrier_schema=None, continuous_session=None):
    if producer_barrier_schema not in {None, "v2-producer-barrier-v1", "v2-producer-barrier-v2"}:
        raise ValueError("invalid producer barrier schema")
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
        raise ValueError("invalid V2 run identity")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("invalid source commit")
    manifest = load_manifest()
    expected = expected_segments(manifest, run_id, start_ms, end_ms)
    value = dict(schema_version="microstructure-v2-run-contract-v1", run_id=run_id, commit_sha=commit,
                 start_ms=start_ms, end_ms=end_ms, manifest=manifest, manifest_hash=s.digest(manifest),
                 expected_segments=expected, lifetime_model="OWNED_LIFETIME", certification_model="HOURLY",
                 maximum_validation_workers=1, maximum_pending_segments=32,
                 full_raw_replay_on_success=False)
    if producer_barrier_schema is not None:
        value["producer_barrier_schema"] = producer_barrier_schema
    if continuous_session is not None:
        if (not isinstance(continuous_session,dict) or set(continuous_session)!={'session_hash','start_ms','previous_contract','logical_run_id'}
                or not re.fullmatch(r'[0-9a-f]{64}',continuous_session['session_hash'])
                or type(continuous_session['start_ms']) is not int or not 0 <= continuous_session['start_ms'] <= start_ms
                or end_ms-start_ms > 86400000 or end_ms%86400000 or producer_barrier_schema!='v2-producer-barrier-v2'):
            raise ValueError('Invalid continuous daily contract')
        value['continuous_session']=continuous_session
    return {**value, "contract_hash": s.digest(value)}


def validate_contract(contract):
    expected = create_contract(contract["run_id"], contract["commit_sha"], contract["start_ms"], contract["end_ms"], contract.get("producer_barrier_schema"), contract.get("continuous_session"))
    if contract != expected:
        raise ValueError("V2 run contract/manifest identity mismatch")


def verify_run(root, *, audit_data=False, portable=False, require_owner=False):
    """Recompute native acceptance without publishing or rerunning market replay."""
    root = Path(root).resolve()
    contract = json.loads((root/"v2-run-contract.json").read_text(encoding="utf8"))
    validate_contract(contract)
    terminal_path = root/"v2-acquisition-terminal.json"
    terminal = json.loads(terminal_path.read_text(encoding="utf8"))
    if terminal.get("schema_version") != "v2-acquisition-terminal-v1" or terminal.get("run_id") != contract["run_id"] or terminal.get("contract_hash") != contract["contract_hash"]:
        raise ValueError("terminal run identity mismatch")
    if terminal.get("result") != "PASS" or terminal.get("source_before") != contract["commit_sha"] or terminal.get("source_after") != contract["commit_sha"]:
        raise ValueError("acquisition/source identity failed")
    if type(terminal.get("pending_spool")) is not int or terminal["pending_spool"] != 0 or terminal.get("maintenance_quiescent") is not True:
        raise ValueError("maintenance/spool not quiescent")
    if terminal.get("final_authority") != "PASS":
        raise ValueError("final canonical authority unproven")
    if require_owner and not terminal.get("owner_dispatch"):
        raise ValueError("OWNED_LIFETIME dispatch missing")
    if "owner_dispatch" in terminal:
        owner = json.loads((root/"v2-owner-proof.json").read_text(encoding="utf8"))
        if (owner.get("result") != "PASS" or owner.get("run_id") != contract["run_id"]
                or owner.get("contract_hash") != contract["contract_hash"]):
            raise ValueError("owner/task reconciliation unproven")
        if require_owner and (owner.get("schema_version") != "v2-owner-proof-v1"
                              or not re.fullmatch(r"[0-9a-f]{64}", owner.get("dispatch_hash", ""))):
            raise ValueError("invalid retained owner proof")
    if (root/"terminal-failure.json").exists():
        raise ValueError("run-linked terminal failure exists")
    certs = []
    product_totals = {}
    for identity in contract["expected_segments"]:
        folder = root/"certification"/s.digest(identity)
        frozen = json.loads((folder/"freeze.json").read_text(encoding="utf8"))
        if frozen["coverage_start_ms"] != max(identity["start_ms"], contract["start_ms"]) or frozen["coverage_end_ms"] != min(identity["end_ms"], contract["end_ms"]):
            raise ValueError("partial segment does not cover formal run window")
        cert = json.loads((folder/"certificate.json").read_text(encoding="utf8"))
        if identity["end_ms"] >= contract["end_ms"]:
            state = cert.get("evidence", {}).get("end_state", {})
            if state.get("deferred_rows") or state.get("future_witnesses"):
                raise ValueError("unresolved causal dependencies at terminal boundary")
        certs.append(cert)
        product = next(p for p in contract["manifest"]["products"] if all(p[k] == identity[k] for k in ("source", "capability", "venue", "product", "instrument")))
        totals = product_totals.setdefault(product["id"], dict(raw=0, normalized=0, persisted=0))
        for key in totals:
            totals[key] += cert["counts"][key]
    required = {p["id"] for p in contract["manifest"]["products"] if p["required"]}
    for product_id in required:
        status = terminal.get("products", {}).get(product_id, {})
        if status.get("result") != "PASS" or status.get("counts") != product_totals[product_id]:
            raise ValueError(f"missing/incomplete required product: {product_id}")
    totals = {key: sum(value[key] for value in product_totals.values()) for key in ("raw", "normalized", "persisted")}
    certificate = s.reconcile(root, contract["expected_segments"], certs, totals=totals, audit_data=audit_data, portable=portable,
                              terminal=dict.fromkeys(("source_identity", "final_authority", "maintenance_quiescence", "spool", "publication", "coverage"), "PASS"))
    result = {**certificate, "run_id": contract["run_id"], "result": "PASS", "readiness_result": "PASS",
              "deferred_products": [p for p in contract["manifest"]["products"]
                                    if p.get("live_access_status") == "DEFERRED_EXTERNAL_ACCESS"],
              "contract_hash": contract["contract_hash"], "acquisition_terminal_hash": storage._sha256_file(terminal_path)}
    result.pop("certificate_hash")
    result["certificate_hash"] = s.digest(result)
    return result


def reconcile_run(root, *, audit_data=False):
    root = Path(root).resolve()
    result = verify_run(root, audit_data=audit_data)
    # Native run-linked terminal path can be used directly by the reviewed owner /
    # external reconciler. Publication failure cannot leave a successful terminal.
    with storage._compaction_lock(root, filename="certification.lock"):
        s._publish(root/"v2-run-certificate.json", result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--audit-data", action="store_true")
    args = parser.parse_args()
    print(json.dumps(reconcile_run(args.root, audit_data=args.audit_data)))
