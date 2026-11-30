from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import pyarrow as pa
import pyarrow.parquet as pq

from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import DiscoveryValidationError, thaw_json, validate_semantic_id


def _io_path(path: Path) -> Path:
    text = str(path.resolve())
    if os.name == "nt" and len(text) >= 240 and not text.startswith("\\\\?\\"):
        return Path("\\\\?\\" + text)
    return path


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with _io_path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def _json(path: Path, value: Any) -> None:
    path.write_bytes(canonical_json_bytes(value) + b"\n")


@dataclass(frozen=True)
class StudyResultIdentity:
    execution_plan_id: str
    trial_id: str
    dataset_snapshot_id: str
    feature_implementation_id: str
    assumption_manifest_id: str
    code_identity: Mapping[str, Any]
    random_seed: int | None
    result_id: str = ""

    def __post_init__(self) -> None:
        for name, prefix in (("execution_plan_id", "execution-plan"), ("trial_id", "trial"),
                             ("dataset_snapshot_id", "dataset-snapshot"),
                             ("feature_implementation_id", "feature-implementation"),
                             ("assumption_manifest_id", "assumption-manifest")):
            validate_semantic_id(getattr(self, name), prefix=prefix, field=name)
        expected = semantic_id("study-result", self.semantic_payload())
        if self.result_id and validate_semantic_id(self.result_id, prefix="study-result", field="result_id") != expected:
            raise DiscoveryValidationError("StudyResult identity mismatch")
        object.__setattr__(self, "result_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {"execution_plan_id": self.execution_plan_id, "trial_id": self.trial_id,
                "dataset_snapshot_id": self.dataset_snapshot_id,
                "feature_implementation_id": self.feature_implementation_id,
                "assumption_manifest_id": self.assumption_manifest_id,
                "code_identity": thaw_json(self.code_identity), "random_seed": self.random_seed}


@dataclass(frozen=True)
class ArtifactBundle:
    path: Path
    result_id: str
    hashes: Mapping[str, str]


def write_study_artifacts(
    *, root: Path, study_id: str, trial_id: str, result_identity: StudyResultIdentity,
    execution_plan: Mapping[str, Any], assumptions: Mapping[str, Any],
    input_snapshot: Mapping[str, Any], feature_rows: Sequence[Mapping[str, Any]],
    outcome_rows: Sequence[Mapping[str, Any]], summary: Mapping[str, Any],
    stability: Mapping[str, Any], falsification: Mapping[str, Any], verdict: Mapping[str, Any],
    report_markdown: str,
) -> ArtifactBundle:
    validate_semantic_id(study_id, prefix="study", field="study_id")
    validate_semantic_id(trial_id, prefix="trial", field="trial_id")
    # Semantic IDs contain ':'; use a reversible Windows-safe path spelling.
    study_component = study_id.replace(":", "--", 1)
    trial_component = trial_id.replace(":", "--", 1)
    target = Path(root).resolve() / study_component / trial_component
    if target.exists():
        raise FileExistsError(f"authoritative result path already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".stage-{os.getpid()}"
    if staging.exists():
        raise FileExistsError(f"artifact staging path already exists: {staging}")
    staging.mkdir()
    try:
        records = {
            "execution-plan.json": execution_plan, "assumptions.json": assumptions,
            "input-snapshot.json": input_snapshot, "summary.json": summary,
            "stability.json": stability, "falsification.json": falsification,
            "verdict.json": verdict,
        }
        for name, value in records.items(): _json(staging / name, value)
        pq.write_table(pa.Table.from_pylist(list(feature_rows)), staging / "feature-results.parquet")
        pq.write_table(pa.Table.from_pylist(list(outcome_rows)), staging / "outcome-results.parquet")
        (staging / "report.md").write_text(report_markdown.rstrip() + "\n", encoding="utf-8", newline="\n")
        hashes = {path.name: _digest(path) for path in sorted(staging.iterdir()) if path.is_file()}
        manifest = {
            "schema_version": 1, "result_id": result_identity.result_id,
            "result_identity": result_identity.semantic_payload(), "trial_id": trial_id,
            "artifact_hashes": hashes,
            "environment_identity": {"python": sys.version.split()[0], "platform": platform.platform(),
                                     "pyarrow": pa.__version__},
        }
        _json(staging / "result-manifest.json", manifest)
        hashes["result-manifest.json"] = _digest(staging / "result-manifest.json")
        staging.rename(target)
        return ArtifactBundle(target, result_identity.result_id, dict(sorted(hashes.items())))
    except Exception:
        if staging.exists(): shutil.rmtree(staging)
        raise


def verify_artifact_bundle(bundle: ArtifactBundle) -> None:
    if not bundle.path.is_dir(): raise DiscoveryValidationError("study artifact directory is missing")
    for name, expected in bundle.hashes.items():
        path = bundle.path / name
        readable_path = _io_path(path)
        actual = None
        # Windows can briefly expose a renamed directory before all children become
        # visible. Require a stable mismatch instead of treating that visibility lag
        # as evidence corruption.
        for attempt in range(10):
            if readable_path.is_file():
                actual = _digest(path)
                if actual == expected:
                    break
            if attempt < 9:
                time.sleep(0.01)
        if not readable_path.is_file() or actual != expected:
            raise DiscoveryValidationError(
                f"study artifact hash mismatch: {name}; expected={expected}; actual={actual}"
            )
