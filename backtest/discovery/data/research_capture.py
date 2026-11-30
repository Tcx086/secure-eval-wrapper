from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pyarrow.compute as pc
import pyarrow.parquet as pq

from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import DiscoveryValidationError


FAMILIES = ("TRADE", "OPTION_TRADE", "OPTION_INSTRUMENT", "OPTION_STATE", "MARKET_STATE")
WINDOW_FILTER = "formal_start <= available_time < formal_end"


def freeze_research_capture(*, contract_path: Path, landing_root: Path, state_root: Path) -> dict[str, Any]:
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    _validate_contract(contract, contract_path, landing_root, state_root)
    start = _utc(contract["formal_start"])
    end = _utc(contract["formal_end"])
    family_files: dict[str, list[dict[str, Any]]] = {family: [] for family in FAMILIES}
    counts = {name: Counter() for name in ("family", "venue", "source", "symbol", "underlying")}
    total_rows = included_rows = before_rows = after_rows = 0
    causal_violations = 0

    for source in sorted(landing_root.rglob("*.parquet")):
        relative = source.relative_to(landing_root).as_posix()
        parquet = pq.ParquetFile(source)
        columns = [name for name in ("available_time", "received_time", "observation_kind", "source_family", "venue", "source", "symbol", "underlying") if name in parquet.schema_arrow.names]
        table = parquet.read(columns=columns)
        if "available_time" not in table.column_names or "received_time" not in table.column_names:
            raise DiscoveryValidationError(f"research file lacks causal timestamps: {relative}")
        family = _family(table, parquet.schema_arrow.metadata or {}, relative)
        available = table.column("available_time")
        inside = pc.and_(pc.greater_equal(available, start), pc.less(available, end))
        before = pc.less(available, start)
        included = table.filter(inside)
        included_count = included.num_rows
        file_total = table.num_rows
        file_before = int(pc.sum(pc.cast(before, "int64")).as_py() or 0)
        file_after = file_total - file_before - included_count
        total_rows += file_total
        included_rows += included_count
        before_rows += file_before
        after_rows += file_after
        if included_count:
            causal_violations += int(pc.sum(pc.cast(pc.less(included.column("available_time"), included.column("received_time")), "int64")).as_py() or 0)
            _count(included, family, counts)
            family_files[family].append({
                "relative_path": relative,
                "sha256": _sha256(source),
                "byte_size": source.stat().st_size,
                "total_rows": file_total,
                "included_rows": included_count,
                "excluded_before_start": file_before,
                "excluded_at_or_after_end": file_after,
            })

    if causal_violations:
        raise DiscoveryValidationError("frozen research window violates causal timestamps")
    family_snapshots = []
    freeze_root = state_root / "freeze"
    for family in FAMILIES:
        semantic = {
            "schema_version": "research-family-snapshot-v1",
            "run_id": contract["run_id"],
            "family": family,
            "formal_start": contract["formal_start"],
            "formal_end": contract["formal_end"],
            "window_filter": WINDOW_FILTER,
            "row_count": counts["family"][family],
            "source_files": family_files[family],
        }
        snapshot = {**semantic, "research_family_snapshot_id": semantic_id("research-family-snapshot", semantic)}
        _write_immutable(freeze_root / "families" / f"{family.lower()}.json", snapshot)
        family_snapshots.append(snapshot)

    evidence = _runtime_evidence(state_root)
    semantic_manifest = {
        "schema_version": "research-capture-manifest-v1",
        "run_id": contract["run_id"],
        "canonical_commit": contract["canonical_commit"],
        "config": {"path": contract["config"], "identity": contract["config_identity"], "sha256": _sha256(Path(contract["config"]))},
        "formal_start": contract["formal_start"],
        "formal_end": contract["formal_end"],
        "timestamp_contract": "WORKSTATION_RECEIVED_THEN_AVAILABLE_V2",
        "window_filter": WINDOW_FILTER,
        "factual_families": list(FAMILIES),
        "family_snapshots": [{"family": value["family"], "research_family_snapshot_id": value["research_family_snapshot_id"], "row_count": value["row_count"]} for value in family_snapshots],
        "row_counts": {
            "total_physical": total_rows,
            "included": included_rows,
            "excluded_before_start": before_rows,
            "excluded_at_or_after_end": after_rows,
            **{name: dict(sorted(counter.items())) for name, counter in counts.items()},
        },
        "runtime_recovery_evidence": evidence,
    }
    manifest = {**semantic_manifest, "manifest_id": semantic_id("research-capture-manifest", semantic_manifest)}
    _write_immutable(freeze_root / "manifest.json", manifest)
    report = {
        "schema_version": "research-capture-report-v1",
        "run_id": contract["run_id"],
        "result": "CAPTURE_COMPLETED",
        "durability": {"state": "VERIFIED", "referenced_files": sum(len(value) for value in family_files.values())},
        "causal_timestamp_contract": {"state": "PASS", "violations": causal_violations},
        "runtime_recovery": evidence,
        "source_availability": {"freshness": evidence.get("latest_specialized_freshness"), "workers": evidence.get("latest_workers")},
        "quality_anomalies": evidence["quality_anomalies"],
        "formal_research_window": {"start": contract["formal_start"], "end": contract["formal_end"], "semantics": "[formal_start, formal_end)"},
        "final_frozen_dataset": {"manifest_id": manifest["manifest_id"], "path": str(freeze_root / "manifest.json")},
    }
    _write_immutable(state_root / "reports" / "research-capture-report.json", report)
    return {"manifest_id": manifest["manifest_id"], "manifest_path": str(freeze_root / "manifest.json"), "report_path": str(state_root / "reports" / "research-capture-report.json"), "included_rows": included_rows}


def _family(table: Any, metadata: dict[bytes, bytes], relative: str) -> str:
    encoded = metadata.get(b"d2.source_family")
    if encoded is not None:
        family = encoded.decode("ascii").upper()
    elif "observation_kind" in table.column_names and set(table.column("observation_kind").to_pylist()) == {"TRADE"}:
        family = "TRADE"
    else:
        raise DiscoveryValidationError(f"cannot identify factual family: {relative}")
    if family not in FAMILIES:
        raise DiscoveryValidationError(f"unsupported factual family: {family}")
    return family


def _count(table: Any, family: str, counters: dict[str, Counter[str]]) -> None:
    counters["family"][family] += table.num_rows
    rows = table.select([name for name in ("venue", "source", "symbol", "underlying") if name in table.column_names]).to_pylist()
    for row in rows:
        counters["venue"][str(row.get("venue", "UNKNOWN"))] += 1
        counters["source"][str(row.get("source", "websocket"))] += 1
        counters["symbol"][str(row.get("symbol", "UNKNOWN"))] += 1
        if row.get("underlying") is not None:
            counters["underlying"][str(row["underlying"])] += 1


def _runtime_evidence(state_root: Path) -> dict[str, Any]:
    attempts = []
    anomalies: set[str] = set()
    latest_freshness = None
    latest_specialized_workers = None
    latest_workers = None
    for source in sorted((state_root / "reports").glob("attempt-*.json")):
        document = json.loads(source.read_text(encoding="utf-8"))
        attempts.append({"path": source.relative_to(state_root).as_posix(), "sha256": _sha256(source), "result": document.get("result")})
        anomalies.update(str(value) for value in document.get("quality_anomalies", []))
        latest_freshness = document.get("specialized_freshness", latest_freshness)
        latest_specialized_workers = [worker for worker in document.get("workers", []) if worker.get("market_type") in {"option", "state"}]
        latest_workers = document.get("workers", latest_workers)
    launches_path = state_root / "recovery" / "process-launches.json"
    launches = json.loads(launches_path.read_text(encoding="utf-8"))["count"] if launches_path.exists() else 0
    errors_path = state_root / "recovery" / "latest-error.json"
    return {
        "process_launches": launches,
        "restart_count": max(0, launches - 1),
        "latest_process_error": json.loads(errors_path.read_text(encoding="utf-8")) if errors_path.exists() else None,
        "attempt_reports": attempts,
        "quality_anomalies": sorted(anomalies),
        "latest_specialized_freshness": latest_freshness,
        "latest_specialized_workers": latest_specialized_workers,
        "latest_workers": latest_workers,
    }


def _validate_contract(contract: dict[str, Any], contract_path: Path, landing_root: Path, state_root: Path) -> None:
    required = {"schema_version", "run_id", "config", "config_identity", "canonical_commit", "formal_start", "formal_end", "state_root", "landing_root"}
    if set(contract) != required or contract["schema_version"] != "research-run-contract-v1":
        raise DiscoveryValidationError("invalid research run contract")
    if contract_path.resolve() != (state_root / "contract.json").resolve() or Path(contract["state_root"]).resolve() != state_root.resolve() or Path(contract["landing_root"]).resolve() != landing_root.resolve():
        raise DiscoveryValidationError("research run roots conflict with persisted contract")
    if _utc(contract["formal_start"]) >= _utc(contract["formal_end"]):
        raise DiscoveryValidationError("research formal window is invalid")
    if not Path(contract["config"]).is_file():
        raise DiscoveryValidationError("research config does not exist")


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise DiscoveryValidationError("research timestamps must be UTC")
    return parsed


def _sha256(source: Path) -> str:
    digest = hashlib.sha256()
    with source.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_immutable(target: Path, value: Any) -> None:
    data = canonical_json_bytes(value) + b"\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.read_bytes() != data:
            raise DiscoveryValidationError(f"immutable research artifact conflicts: {target}")
        return
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    with temporary.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freeze one isolated research capture")
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--landing-root", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, required=True)
    args = parser.parse_args(argv)
    print(json.dumps(freeze_research_capture(contract_path=args.contract.resolve(), landing_root=args.landing_root.resolve(), state_root=args.state_root.resolve()), sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
