from __future__ import annotations

import json
from pathlib import Path

import pytest

from backtest.engine.artifacts import (
    ArtifactError,
    ArtifactStore,
    DuplicateRunError,
    RUN_DIRECTORIES,
    file_sha256,
)


def manifest(store: ArtifactStore, *, run_id: str | None = None) -> dict:
    identity = {
        "strategy": "fixture",
        "version": "v1",
        "parameters": "a" * 64,
        "datasets": {"ds-fixture": "b" * 64},
    }
    resolved_run_id = run_id or store.derive_run_id("validate", identity)
    return {
        "schema_version": 1,
        "run_id": resolved_run_id,
        "created_at": "2026-08-12T00:00:00Z",
        "run_type": "validate",
        "strategy": {"strategy_id": "fixture", "strategy_version": "v1"},
        "strategy_source_hashes": {"strategies/fixture/strategy.py": "c" * 64},
        "parameter_hash": "a" * 64,
        "config_hash": "d" * 64,
        "datasets": [
            {
                "dataset_id": "ds-fixture",
                "digest": "b" * 64,
                "symbol": "BTC-USDT-SWAP",
                "evidence_status": "PREVIOUSLY_SEEN",
            }
        ],
        "dataset_ids": ["ds-fixture"],
        "dataset_digests": {"ds-fixture": "b" * 64},
        "symbols": ["BTC-USDT-SWAP"],
        "date_range": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"},
        "engine": {"version": "test", "hash": "e" * 64},
        "execution_assumptions": {"timing": "causal"},
        "fee_assumptions": {"fee_bps": 5.0},
        "slippage_assumptions": {"slippage_bps": 5.0},
        "validation_standard_version": "1.0",
        "tests_requested": ["dataset_integrity", "reference_live_parity"],
        "tests_completed": [],
        "tests_not_applicable": [],
        "tests_not_run": ["dataset_integrity", "reference_live_parity"],
        "final_run_status": "IN_PROGRESS",
    }


def test_run_identity_and_path_are_deterministic_and_safe(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    left = store.derive_run_id("validate", {"b": 2, "a": 1})
    right = store.derive_run_id("validate", {"a": 1, "b": 2})
    assert left == right
    assert store.run_path("fixture", "v1", left) == store.run_path("fixture", "v1", right)
    with pytest.raises(ArtifactError):
        store.run_path("../escape", "v1", left)
    with pytest.raises(ArtifactError):
        store.run_path("fixture", "..", left)


def test_every_run_gets_manifest_and_standard_directories(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    location = store.begin_run(manifest(store))
    assert (location.path / "manifest.json").is_file()
    assert set(RUN_DIRECTORIES) == {
        path.name for path in location.path.iterdir() if path.is_dir()
    }


def test_duplicate_run_handling_never_overwrites(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    payload = manifest(store)
    location = store.begin_run(payload)
    before = file_sha256(location.path / "manifest.json")
    with pytest.raises(DuplicateRunError):
        store.begin_run(payload)
    assert file_sha256(location.path / "manifest.json") == before


def test_finalize_writes_machine_contract_report_and_index(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    payload = manifest(store)
    location = store.begin_run(payload)
    statuses = {
        "dataset_integrity": {
            "status": "PASS", "level": "correctness", "requirement": "REQUIRED"
        },
        "reference_live_parity": {
            "status": "NOT_APPLICABLE", "level": "correctness", "requirement": "CONDITIONAL"
        },
    }
    digest = store.finalize_run(
        location.path,
        manifest=payload,
        test_status=statuses,
        metrics={"combined": {"trades": 0}},
        verdict="RESEARCH_ONLY",
        report="# Fixture final report",
    )
    final_manifest = json.loads((location.path / "manifest.json").read_text(encoding="utf-8"))
    assert final_manifest["tests_completed"] == ["dataset_integrity"]
    assert final_manifest["tests_not_applicable"] == ["reference_live_parity"]
    assert final_manifest["tests_not_run"] == []
    assert final_manifest["final_run_status"] == "COMPLETE"
    assert (location.path / "audit" / "test-status.json").is_file()
    assert (location.path / "audit" / "verdict.json").is_file()
    assert (location.path / "baseline" / "metrics.json").is_file()
    assert (location.path / "reports" / "final-report.md").is_file()
    index = [json.loads(line) for line in store.index_path.read_text(encoding="utf-8").splitlines()]
    assert len(index) == 1
    assert index[0]["manifest_digest"] == digest == file_sha256(location.path / "manifest.json")
    assert (store.root / index[0]["artifact_path"]).resolve() == location.path.resolve()


def test_completed_run_is_immutable(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    payload = manifest(store)
    location = store.begin_run(payload)
    statuses = {
        "dataset_integrity": {"status": "PASS"},
        "reference_live_parity": {"status": "NOT_APPLICABLE"},
    }
    store.finalize_run(
        location.path,
        manifest=payload,
        test_status=statuses,
        metrics={},
        verdict="RESEARCH_ONLY",
        report="# Final",
    )
    with pytest.raises(DuplicateRunError):
        store.finalize_run(
            location.path,
            manifest=payload,
            test_status=statuses,
            metrics={},
            verdict="RESEARCH_ONLY",
            report="# Changed",
        )


def test_strategy_source_is_referenced_not_copied(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    location = store.begin_run(manifest(store))
    assert not list(location.path.rglob("*.py"))
    payload = json.loads((location.path / "manifest.json").read_text(encoding="utf-8"))
    assert payload["strategy_source_hashes"] == {"strategies/fixture/strategy.py": "c" * 64}
