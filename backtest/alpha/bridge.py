"""Verified, SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY candle execution."""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

from backtest.alpha.contracts import CandidateRecord
from backtest.discovery import DatasetSnapshot, DatasetSourceFile, EvaluationUniverse
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.research.artifacts import (
    ArtifactBundle, StudyResultIdentity, verify_artifact_bundle,
)
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.research.execution_plan import StudyExecutionPlan
from backtest.discovery.validation import DiscoveryValidationError, validate_sha256
from backtest.engine.artifacts import ArtifactStore, file_sha256, safe_segment
from backtest.engine.datasets import DatasetCatalog, import_duckdb
from backtest.engine.registry import LoadedStrategy
from backtest.engine.runner import BacktestEngine
from backtest.validation.runner import initialize_ledger
from backtest.validation.standard import ValidationStandard


LABELS = ("SYNTHETIC_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY")
PROFILE = "SYNTHETIC_CANDLE_L0_V1"
EVIDENCE_LIMIT = "MULTI_FEATURE_EVIDENCE_GRAPH_DEFERRED"
EVIDENCE_MEMBERS = frozenset({
    "execution-plan.json", "assumptions.json", "input-snapshot.json", "summary.json",
    "stability.json", "falsification.json", "verdict.json", "feature-results.parquet",
    "outcome-results.parquet", "report.md",
})


def _contained_file(root: Path, reference: str) -> Path:
    """Canonical POSIX relative references only, including on Windows."""
    relative = PurePosixPath(reference)
    if (not reference or "\\" in reference or ":" in reference or "\0" in reference
            or relative.is_absolute() or ".." in relative.parts
            or relative.as_posix() != reference):
        raise DiscoveryValidationError(f"unsafe relative reference: {reference!r}")
    authority = Path(root).resolve()
    path = (authority / reference).resolve()
    if authority not in path.parents or not path.is_file():
        raise DiscoveryValidationError(f"missing or escaping input: {reference}")
    return path


def _verified_bytes(path: Path, expected: str) -> bytes:
    validate_sha256(expected, field="expected_sha256")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != expected:
        raise DiscoveryValidationError(f"input SHA256 mismatch: {path.name}")
    return payload


def _candle_input(catalog: DatasetCatalog, dataset_id: str, cataloged_at_utc: str):
    # ponytail: one complete synthetic catalog entry in V1; multi-source selection needs explicit rules.
    connection = import_duckdb().connect(str(catalog.catalog_path), read_only=True)
    try:
        count = connection.execute(
            "SELECT count(*) FROM datasets WHERE dataset_id = ?", [dataset_id]
        ).fetchone()[0]
    finally:
        connection.close()
    if count != 1:
        raise DiscoveryValidationError("candle dataset must have exactly one catalog entry")
    identity = catalog.identities([dataset_id])[0]
    if identity["market_type"] != "synthetic" or identity["source"] != "SYNTHETIC_ONLY":
        raise DiscoveryValidationError("candidate bridge accepts SYNTHETIC_ONLY candle data")
    path = _contained_file(catalog.data_root, identity["path"])
    source = DatasetSourceFile.from_path(path, reference=identity["path"])
    if source.sha256 != identity["digest"]:
        raise DiscoveryValidationError("candle catalog digest mismatch")
    frames, identities = catalog.load_frames([dataset_id])
    if identities != [identity] or DatasetSourceFile.from_path(path, reference=identity["path"]) != source:
        raise DiscoveryValidationError("candle input changed while loading")
    if not frames or frames[0].open_time != identity["start"] or frames[-1].event_time != identity["end"]:
        raise DiscoveryValidationError("candle catalog bounds disagree with replay")
    snapshot = DatasetSnapshot(
        schema_version=1, dataset_name=" ".join(LABELS), dataset_kind="CANDLE_CATALOG_V1",
        symbols=[identity["symbol"]], venues=[identity["venue"]], market_type="synthetic",
        start_time=identity["start"], end_time=identity["end"], source_files=[source],
        schema_identity=semantic_id("candle-catalog", identity), row_count=len(frames),
        created_at_utc=None, cataloged_at_utc=cataloged_at_utc,
    )
    return snapshot, frames, identities


def snapshot_candle_dataset(
    catalog: DatasetCatalog, dataset_id: str, *, cataloged_at_utc: str,
) -> DatasetSnapshot:
    """Explicit CANDLE_CATALOG_V1 projection; verifies catalog and replay bytes first."""
    return _candle_input(catalog, dataset_id, cataloged_at_utc)[0]


def _verify_evidence(candidate: CandidateRecord, evidence_dir: Path) -> None:
    manifest_path = _contained_file(evidence_dir, "result-manifest.json")
    manifest = json.loads(_verified_bytes(manifest_path, candidate.evidence_manifest_sha256))
    if manifest.get("schema_version") != 1 or set(manifest.get("artifact_hashes", {})) != EVIDENCE_MEMBERS:
        raise DiscoveryValidationError("unsupported or incomplete study artifact manifest")
    hashes = manifest["artifact_hashes"]
    for name, digest in hashes.items():
        _contained_file(evidence_dir, name)
        validate_sha256(digest, field=f"artifact_hashes.{name}")
    verify_artifact_bundle(ArtifactBundle(
        evidence_dir, candidate.evidence_result_id,
        {**hashes, "result-manifest.json": candidate.evidence_manifest_sha256},
    ))
    result = StudyResultIdentity(**manifest["result_identity"], result_id=manifest["result_id"])
    if (result.result_id != candidate.evidence_result_id
            or manifest["trial_id"] != candidate.evidence_trial.trial_id):
        raise DiscoveryValidationError("evidence result/trial identity mismatch")

    def record(name):
        return json.loads(_verified_bytes(_contained_file(evidence_dir, name), hashes[name]))

    plan = StudyExecutionPlan.from_record(record("execution-plan.json"))
    snapshot = DatasetSnapshot.from_record(record("input-snapshot.json"))
    assumptions = AssumptionManifest.from_record(record("assumptions.json"))
    if (plan.execution_plan_id != candidate.evidence_plan.execution_plan_id
            or plan.study_id != candidate.evidence_study.study_id
            or snapshot.dataset_snapshot_id != candidate.evidence_study.dataset_snapshot_id
            or assumptions.assumption_manifest_id != plan.assumption_manifest_id):
        raise DiscoveryValidationError("evidence study/plan/snapshot/assumptions mismatch")


@dataclass(frozen=True)
class CandidateExecutionContext:
    """Inference inputs only: immutable declarations and exact bytes, no fitter or paths."""
    candidate: CandidateRecord
    model_bytes: bytes

    @property
    def strategy_id(self) -> str:
        return self.candidate.strategy.strategy_spec_id.replace(":", "-", 1)


def _engine_config(candidate: CandidateRecord, dataset_id: str) -> dict[str, Any]:
    assumptions = candidate.to_record()["execution_assumptions"]
    if set(assumptions) != {"profile", "execution", "portfolio", "run"} or assumptions["profile"] != PROFILE:
        raise DiscoveryValidationError(f"execution assumptions must use {PROFILE}")
    for name, keys in (("execution", {"fee_bps", "slippage_bps", "intrabar_semantics"}),
                       ("portfolio", {"initial_equity"}), ("run", {"final_liquidation"})):
        if not isinstance(assumptions[name], dict) or set(assumptions[name]) != keys:
            raise DiscoveryValidationError(f"unsupported frozen engine {name} settings")
    if assumptions["execution"]["intrabar_semantics"] != "completed_candle_close_only":
        raise DiscoveryValidationError("only completed_candle_close_only is supported")
    if type(assumptions["run"]["final_liquidation"]) is not bool:
        raise DiscoveryValidationError("final_liquidation must be boolean")
    rules = candidate.strategy.policy.rules
    if set(rules) != {"entry_threshold", "notional_per_trade"}:
        raise DiscoveryValidationError("unsupported frozen policy parameters")
    values = {**assumptions["execution"], **assumptions["portfolio"], **rules}
    for name in ("fee_bps", "slippage_bps", "initial_equity", "notional_per_trade", "entry_threshold"):
        value = values[name]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise DiscoveryValidationError(f"invalid frozen {name}")
    if values["initial_equity"] <= 0 or values["notional_per_trade"] <= 0 or values["entry_threshold"] > 1:
        raise DiscoveryValidationError("invalid frozen sizing or threshold")
    return {
        "execution": assumptions["execution"],
        "portfolio": {**assumptions["portfolio"], "notional_per_trade": rules["notional_per_trade"]},
        "run": assumptions["run"], "dataset_evidence": {dataset_id: "PREVIOUSLY_SEEN"},
    }


def run_frozen_candidate(
    candidate: CandidateRecord | Mapping[str, Any], *, model_bytes: bytes,
    implementation_root: Path, evidence_dir: Path, catalog: DatasetCatalog,
    dataset_id: str, artifact_root: Path, parameters: Mapping[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Verify all inputs, then execute the pinned module's create_candidate_strategy(context).

    The module is trusted reviewed Python, not a sandbox. No training API, model
    deserializer, parameter search, registry fallback or live execution is supplied.
    """
    supplied = candidate.to_record() if isinstance(candidate, CandidateRecord) else candidate
    frozen = CandidateRecord.from_record(json.loads(canonical_json_bytes(supplied)))
    if frozen.execution_fidelity != "L0":
        raise DiscoveryValidationError(f"unsupported execution fidelity: {frozen.execution_fidelity}; V1 supports L0 only")
    strategy = frozen.strategy
    strategy.model_artifact.verify_bytes(model_bytes)
    if parameters is not None and canonical_json_bytes(parameters) != canonical_json_bytes(strategy.policy.rules):
        raise DiscoveryValidationError("external parameters disagree with frozen policy")
    config = _engine_config(frozen, dataset_id)
    safe_segment(strategy.version, field="strategy_version")
    standard = ValidationStandard()
    if frozen.validation_standard_version != standard.version:
        raise DiscoveryValidationError("candidate validation standard version mismatch")
    output = Path(artifact_root).resolve()
    for root in (implementation_root, evidence_dir, catalog.data_root, catalog.catalog_path.parent):
        root = Path(root).resolve()
        if output == root or root in output.parents or output in root.parents:
            raise DiscoveryValidationError("artifact root must be disjoint from input roots")
    strategy_path = _contained_file(implementation_root, strategy.implementation_reference)
    strategy_bytes = _verified_bytes(strategy_path, strategy.implementation_sha256)
    policy_path = _contained_file(implementation_root, strategy.policy.implementation_reference)
    _verified_bytes(policy_path, strategy.policy.implementation_sha256)
    _verify_evidence(frozen, Path(evidence_dir).resolve())
    snapshot, frames, identities = _candle_input(catalog, dataset_id, frozen.evaluation_dataset.cataloged_at_utc)
    if snapshot.dataset_snapshot_id != frozen.evaluation_dataset.dataset_snapshot_id:
        raise DiscoveryValidationError("evaluation dataset does not match verified candle snapshot")
    universe = EvaluationUniverse(snapshot.symbols, snapshot.venues, snapshot.start_time, snapshot.end_time)
    if frozen.universe != universe:
        raise DiscoveryValidationError("V1 requires the complete frozen candle universe")

    record = frozen.to_record()
    provenance = {
        "bridge_version": PROFILE, "labels": list(LABELS), "candidate_id": frozen.candidate_id,
        "feature_set_id": strategy.feature_set.feature_set_id,
        "model_spec_id": strategy.model_artifact.model_spec.model_spec_id,
        "model_artifact_id": strategy.model_artifact.model_artifact_id,
        "model_sha256": strategy.model_artifact.artifact_sha256,
        "signal_id": strategy.signal.signal_id, "policy_id": strategy.policy.policy_id,
        "strategy_spec_id": strategy.strategy_spec_id, "hypothesis_id": frozen.hypothesis.hypothesis_id,
        "campaign_id": frozen.campaign.campaign_id, "study_id": frozen.evidence_study.study_id,
        "execution_plan_id": frozen.evidence_plan.execution_plan_id, "trial_id": frozen.evidence_trial.trial_id,
        "evidence_result_id": frozen.evidence_result_id, "evidence_manifest_sha256": frozen.evidence_manifest_sha256,
        "evaluation_dataset_id": snapshot.dataset_snapshot_id,
        "strategy_implementation": {"reference": strategy.implementation_reference, "sha256": strategy.implementation_sha256},
        "policy_implementation": {"reference": strategy.policy.implementation_reference,
                                  "sha256": strategy.policy.implementation_sha256, "mode": "independently_verified_internalized"},
        "execution_fidelity": "L0", "execution_assumptions": record["execution_assumptions"],
        "factory_code_identity": strategy.factory_code_identity.to_record(),
        "research_code_identity": strategy.research_code_identity.to_record(),
        "validation_standard_version": standard.version, "validation_standard_sha256": file_sha256(standard.path),
        "random_seed": frozen.random_seed, "evidence_limitations": [EVIDENCE_LIMIT],
        "bridge_source_sha256": file_sha256(Path(__file__)),
        "alpha_contracts_sha256": file_sha256(Path(__file__).with_name("contracts.py")),
    }
    context = CandidateExecutionContext(frozen, model_bytes)
    # Compile the verified buffer: never re-read the path, consult sys.path or load a cached .pyc.
    module = ModuleType("frozen_" + frozen.candidate_id.split(":")[1])
    module.__file__ = str(strategy_path)
    exec(compile(strategy_bytes, str(strategy_path), "exec"), module.__dict__)
    instance = module.create_candidate_strategy(context)
    if any(not callable(getattr(instance, name, None)) for name in ("describe", "reset", "on_frame")):
        raise DiscoveryValidationError("candidate factory must return the existing Strategy protocol")
    description = dict(instance.describe())
    if (description.get("strategy_id") != context.strategy_id
            or description.get("strategy_version") != strategy.version):
        raise DiscoveryValidationError("candidate strategy runtime identity mismatch")
    loaded = LoadedStrategy(
        context.strategy_id, strategy.version, instance,
        {"symbols": list(snapshot.symbols), "primary_interval": identities[0]["interval"]},
        record["strategy"]["policy"]["rules"], strategy_path, strategy_path, policy_path,
        {strategy.implementation_reference: strategy.implementation_sha256,
         strategy.policy.implementation_reference: strategy.policy.implementation_sha256},
    )
    ledger = initialize_ledger(standard=standard, frames=frames, config=config, mode="backtest")
    return BacktestEngine(config).run(
        strategies=[loaded], frames=frames, dataset_identities=identities,
        artifact_store=ArtifactStore(output), validation_standard_version=standard.version,
        test_status=ledger.as_dict(), verdict=ledger.verdict(),
        candidate_binding={"record": record, "provenance": provenance},
    )
