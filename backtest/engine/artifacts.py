from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import pandas as pd


BACKTEST_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ARTIFACT_ROOT = BACKTEST_ROOT / "artifacts"
RUN_DIRECTORIES = (
    "inputs",
    "correctness",
    "baseline",
    "robustness",
    "attribution",
    "reports",
    "audit",
)
TEST_STATUSES = frozenset({"PASS", "FAIL", "NOT_APPLICABLE", "NOT_RUN"})
VERDICTS = frozenset(
    {"INVALID", "REJECTED", "INSUFFICIENT_SAMPLE", "RESEARCH_ONLY", "SHADOW_ELIGIBLE"}
)
EVIDENCE_STATUSES = frozenset(
    {"DESIGN_CONTAMINATED", "PREVIOUSLY_SEEN", "EXTERNAL_VALIDATION", "FUTURE_FORWARD"}
)
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

ARTIFACT_SCHEMAS = {
    "decisions": [
        "strategy_id", "strategy_version", "decision_id", "event_time", "symbol",
        "market_type", "intent", "reference_price", "source_frame_identity",
        "input_maximum_time", "execution_assumption", "quantity_fraction",
        "notional_scale", "reason",
    ],
    "fills": [
        "fill_id", "decision_id", "event_time", "strategy_id", "strategy_version",
        "symbol", "order_side", "position_effect", "quantity", "reference_price", "price",
        "notional", "fee", "slippage", "slippage_bps",
    ],
    "trades": [
        "trade_id", "strategy_id", "strategy_version", "symbol", "side", "entry_time",
        "exit_time", "entry_price", "exit_price", "quantity", "gross_pnl", "fees",
        "net_pnl", "exit_reason", "entry_decision_id", "exit_decision_id",
    ],
    "equity": [
        "event_time", "strategy_id", "equity", "drawdown", "gross_exposure",
        "exposure_ratio",
    ],
}


class ArtifactError(RuntimeError):
    """Base class for artifact authority violations."""


class DuplicateRunError(ArtifactError):
    """Raised when a caller attempts to overwrite an existing run identity."""


def canonical_digest(payload: Any) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def safe_segment(value: str, *, field: str) -> str:
    text = str(value)
    if text in {".", ".."} or not SAFE_SEGMENT.fullmatch(text):
        raise ArtifactError(f"unsafe {field}: {value!r}")
    return text


def contained_path(root: Path, *parts: str) -> Path:
    authority = root.resolve()
    candidate = authority.joinpath(*parts).resolve()
    if candidate != authority and authority not in candidate.parents:
        raise ArtifactError(f"artifact path escapes authority: {candidate}")
    return candidate


def frame(records: list[dict[str, Any]], columns: list[str]) -> pd.DataFrame:
    if not records:
        return pd.DataFrame({column: pd.Series(dtype="object") for column in columns})
    return pd.DataFrame(records).reindex(columns=columns)


def atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


@dataclass(frozen=True)
class RunLocation:
    run_id: str
    path: Path


class ArtifactStore:
    """The only authority allowed to create current run artifacts."""

    def __init__(self, root: Path = DEFAULT_ARTIFACT_ROOT) -> None:
        self.root = root.resolve()
        self.active_root = contained_path(self.root, "active")
        self.index_path = contained_path(self.root, "index.jsonl")

    @staticmethod
    def derive_run_id(run_type: str, identity: Mapping[str, Any]) -> str:
        prefix = safe_segment(run_type, field="run_type").lower()
        return f"{prefix}-{canonical_digest(identity)}"

    def run_path(self, strategy_id: str, strategy_version: str, run_id: str) -> Path:
        return contained_path(
            self.active_root,
            safe_segment(strategy_id, field="strategy_id"),
            safe_segment(strategy_version, field="strategy_version"),
            safe_segment(run_id, field="run_id"),
        )

    def begin_run(self, manifest: Mapping[str, Any]) -> RunLocation:
        validate_manifest(manifest, final=False)
        run_id = str(manifest["run_id"])
        strategy = manifest["strategy"]
        run_dir = self.run_path(
            str(strategy["strategy_id"]), str(strategy["strategy_version"]), run_id
        )
        if run_dir.exists():
            raise DuplicateRunError(
                f"run already exists and will not be overwritten: {run_dir}; "
                "create a verification run that references the original"
            )
        run_dir.mkdir(parents=True, exist_ok=False)
        for name in RUN_DIRECTORIES:
            contained_path(run_dir, name).mkdir()
        atomic_json(run_dir / "manifest.json", dict(manifest))
        return RunLocation(run_id=run_id, path=run_dir)

    def write_backtest_tables(
        self,
        run_dir: Path,
        *,
        decisions: list[dict[str, Any]],
        fills: list[dict[str, Any]],
        trades: list[dict[str, Any]],
        equity: list[dict[str, Any]],
    ) -> None:
        self._assert_run(run_dir)
        for name, records in (
            ("decisions", decisions),
            ("fills", fills),
            ("trades", trades),
            ("equity", equity),
        ):
            frame(records, ARTIFACT_SCHEMAS[name]).to_parquet(
                contained_path(run_dir, "baseline", f"{name}.parquet"),
                index=False,
                compression="zstd",
            )

    def finalize_run(
        self,
        run_dir: Path,
        *,
        manifest: Mapping[str, Any],
        test_status: Mapping[str, Mapping[str, Any]],
        metrics: Mapping[str, Any],
        verdict: str,
        report: str,
        final_run_status: str = "COMPLETE",
    ) -> str:
        self._assert_run(run_dir)
        if verdict not in VERDICTS:
            raise ArtifactError(f"unsupported verdict: {verdict}")
        existing = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        if existing.get("final_run_status") == "COMPLETE":
            raise DuplicateRunError(f"completed run is immutable: {run_dir}")

        statuses = {name: dict(value) for name, value in sorted(test_status.items())}
        for name, value in statuses.items():
            status = value.get("status")
            if status not in TEST_STATUSES:
                raise ArtifactError(f"invalid test status for {name}: {status}")
        requested = list(statuses)
        completed = [name for name, value in statuses.items() if value["status"] in {"PASS", "FAIL"}]
        not_applicable = [
            name for name, value in statuses.items() if value["status"] == "NOT_APPLICABLE"
        ]
        not_run = [name for name, value in statuses.items() if value["status"] == "NOT_RUN"]

        final_manifest = dict(manifest)
        final_manifest["tests_requested"] = requested
        final_manifest["tests_completed"] = completed
        final_manifest["tests_not_applicable"] = not_applicable
        final_manifest["tests_not_run"] = not_run
        final_manifest["final_run_status"] = final_run_status
        final_manifest["final_verdict"] = verdict
        final_manifest["completed_at"] = utc_now()
        validate_manifest(final_manifest, final=True)

        atomic_json(run_dir / "audit" / "test-status.json", statuses)
        atomic_json(run_dir / "baseline" / "metrics.json", dict(metrics))
        atomic_json(
            run_dir / "audit" / "verdict.json",
            {"run_id": final_manifest["run_id"], "verdict": verdict},
        )
        (run_dir / "reports" / "final-report.md").write_text(
            report.rstrip() + "\n", encoding="utf-8"
        )
        atomic_json(run_dir / "manifest.json", final_manifest)
        manifest_digest = file_sha256(run_dir / "manifest.json")
        self._append_index(final_manifest, run_dir, manifest_digest)
        return manifest_digest

    def _assert_run(self, run_dir: Path) -> None:
        resolved = run_dir.resolve()
        if self.active_root not in resolved.parents:
            raise ArtifactError(f"run is outside active artifact authority: {run_dir}")
        if not resolved.is_dir():
            raise ArtifactError(f"run directory does not exist: {run_dir}")

    def _append_index(
        self, manifest: Mapping[str, Any], run_dir: Path, manifest_digest: str
    ) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] | None = None
        if self.index_path.exists():
            for line in self.index_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                record = json.loads(line)
                if record.get("run_id") == manifest["run_id"]:
                    existing = record
                    break
        artifact_path = str(run_dir.relative_to(self.root)).replace("\\", "/")
        if existing is not None:
            if (
                existing.get("artifact_path") == artifact_path
                and existing.get("manifest_digest") == manifest_digest
            ):
                return
            raise DuplicateRunError(f"index already contains conflicting run_id={manifest['run_id']}")
        date_range = manifest["date_range"]
        strategy = manifest["strategy"]
        record = {
            "run_id": manifest["run_id"],
            "strategy_id": strategy["strategy_id"],
            "strategy_version": strategy["strategy_version"],
            "run_type": manifest["run_type"],
            "start": date_range["start"],
            "end": date_range["end"],
            "artifact_path": artifact_path,
            "status": manifest["final_run_status"],
            "final_verdict": manifest["final_verdict"],
            "manifest_digest": manifest_digest,
        }
        with self.index_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")


def validate_manifest(manifest: Mapping[str, Any], *, final: bool) -> None:
    required = {
        "schema_version",
        "run_id",
        "created_at",
        "run_type",
        "strategy",
        "strategy_source_hashes",
        "parameter_hash",
        "config_hash",
        "datasets",
        "dataset_ids",
        "dataset_digests",
        "symbols",
        "date_range",
        "engine",
        "execution_assumptions",
        "fee_assumptions",
        "slippage_assumptions",
        "validation_standard_version",
        "tests_requested",
        "tests_completed",
        "tests_not_applicable",
        "tests_not_run",
        "final_run_status",
    }
    missing = sorted(required - set(manifest))
    if missing:
        raise ArtifactError(f"manifest is missing required fields: {missing}")
    strategy = manifest["strategy"]
    safe_segment(str(strategy["strategy_id"]), field="strategy_id")
    safe_segment(str(strategy["strategy_version"]), field="strategy_version")
    safe_segment(str(manifest["run_id"]), field="run_id")
    dataset_ids = list(manifest["dataset_ids"])
    dataset_digests = dict(manifest["dataset_digests"])
    if set(dataset_ids) != set(dataset_digests):
        raise ArtifactError("dataset_ids and dataset_digests do not reconcile")
    for dataset in manifest["datasets"]:
        if dataset.get("evidence_status") not in EVIDENCE_STATUSES:
            raise ArtifactError(
                f"dataset {dataset.get('dataset_id')} has no valid evidence_status"
            )
    requested = list(manifest["tests_requested"])
    partitions = (
        list(manifest["tests_completed"])
        + list(manifest["tests_not_applicable"])
        + list(manifest["tests_not_run"])
    )
    if len(partitions) != len(set(partitions)) or set(partitions) != set(requested):
        raise ArtifactError("test partitions must represent every requested test exactly once")
    if final and manifest.get("final_verdict") not in VERDICTS:
        raise ArtifactError("a final manifest requires a standard final_verdict")


def write_run(
    run_dir: Path,
    *,
    manifest: dict[str, Any],
    decisions: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    equity: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> None:
    """Compatibility helper for noncanonical legacy callers.

    New code must use :class:`ArtifactStore`; this helper still enforces that its
    target is below the single artifact root.
    """

    resolved = run_dir.resolve()
    authority = DEFAULT_ARTIFACT_ROOT.resolve()
    if authority not in resolved.parents:
        raise ArtifactError(f"legacy writer target is outside artifacts: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=True)
    atomic_json(run_dir / "manifest.json", manifest)
    atomic_json(run_dir / "metrics.json", metrics)
    for name, records in (
        ("decisions", decisions), ("fills", fills), ("trades", trades), ("equity", equity)
    ):
        frame(records, ARTIFACT_SCHEMAS[name]).to_parquet(
            run_dir / f"{name}.parquet", index=False, compression="zstd"
        )
