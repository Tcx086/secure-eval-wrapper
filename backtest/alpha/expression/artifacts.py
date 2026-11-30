"""Manifest-last publication. Verification replays every layer and external authority."""
import json
from pathlib import Path

from backtest.alpha.evidence.storage import hashes, json_record, load_verified_files, write_json
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from .contracts import LABELS
from .runtime import AlphaExpressionRuntime, AlphaExpressionSpec, create_alpha_expression


def _documents(runtime):
    observations = [*runtime.predictions, *runtime.raw_alphas, *runtime.signal.observations]
    return {
        "inputs/alpha-expression.json": runtime.spec.to_record(),
        "inputs/model-runtime.json": runtime.spec.model_runtime.to_record(),
        "inputs/raw-alpha-specs.json": [s.to_record() for s in runtime.spec.signal_graph.raw_alpha_specs],
        "inputs/signal-graph.json": runtime.spec.signal_graph.to_record(),
        "inputs/factor-observations.json": [o.to_record() for o in runtime.factor.observations],
        "inputs/regime-observations.json": [o.to_record() for o in runtime.factor.regime_observations],
        "outputs/predictions.json": [o.to_record() for o in runtime.predictions],
        "outputs/raw-alpha.json": [o.to_record() for o in runtime.raw_alphas],
        "outputs/signals.json": [o.to_record() for o in runtime.signal.observations],
        "audit/causality.json": {"checkpoint": runtime.checkpoint(), "evaluation_times": runtime.evaluation_times,
            "pending": {"predictions": len(runtime.pending_predictions), "raw_alpha": len(runtime.pending_alpha), "signals": len(runtime.signal.pending)}},
        "audit/missingness.json": [{"observation_id": getattr(o, o._id_field), "missing_reason": o.missing_reason} for o in observations],
        "audit/quality.json": [{"observation_id": getattr(o, o._id_field), "quality": o.quality, "confidence": o.confidence} for o in observations],
        "outputs/panel.json": [{"layer": o._prefix, "channel_id": getattr(o, "signal_node_id", getattr(o, "raw_alpha_spec_id", getattr(o, "model_runtime_id", None))),
            "observation_id": getattr(o, o._id_field), "evaluation_time": o.evaluation_time, "available_time": o.available_time,
            "instrument": o.instrument.to_record(), "horizon_seconds": o.horizon_seconds, "units": o.units,
            "value": o.value, "quality": o.quality, "missing_reason": o.missing_reason} for o in
            sorted(observations, key=lambda o: (o.available_time, o._prefix, getattr(o, o._id_field)))],
    }


def write_expression_bundle(runtime, root):
    require(runtime.authorities is not None, "Shadow admission cannot republish M8 authority")
    require(runtime.source_id is not None, "only an authenticated completed M8 run may publish")
    require(create_alpha_expression(**runtime.authorities, binding=runtime.spec.model_runtime,
        signal_graph=runtime.spec.signal_graph) == runtime.spec, "expression authority changed before publication")
    replay = AlphaExpressionRuntime(runtime.spec, **runtime.authorities, registry=runtime.registry)
    replay.run(runtime._source, stop_after=runtime.current_time)
    require(canonical_json_bytes(_documents(runtime)) == canonical_json_bytes(_documents(replay)), "publication differs from authenticated replay")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    docs = _documents(runtime)
    for name, value in docs.items():
        write_json(root / name, value)
    manifest = dict(labels=list(LABELS), alpha_expression_id=runtime.spec.alpha_expression_id,
        source_id=runtime.source_id, end_time=runtime.current_time, files=hashes(root, docs))
    manifest["expression_bundle_id"] = semantic_id("expression-bundle", manifest)
    write_json(root / "manifest.json", manifest)
    return manifest


def verify_expression_bundle(root, *, source, registry, promotion_root, artifact_roots, model_fit_root, planner):
    root = Path(root)
    manifest = json_record(root, "manifest.json")
    require(set(manifest) == {"labels", "alpha_expression_id", "source_id", "end_time", "files", "expression_bundle_id"} and
        tuple(manifest["labels"]) == LABELS and manifest["expression_bundle_id"] == semantic_id("expression-bundle", {k: v for k, v in manifest.items() if k != "expression_bundle_id"}), "M8 manifest mismatch")
    members = load_verified_files(root, manifest["files"], complete=True)
    docs = {name: json.loads(data) for name, data in members.items()}
    spec = AlphaExpressionSpec.from_record(docs["inputs/alpha-expression.json"])
    require(spec.alpha_expression_id == manifest["alpha_expression_id"] and source.source_id == manifest["source_id"], "M8 expression/source substitution")
    runtime = AlphaExpressionRuntime(spec, promotion_root=promotion_root, artifact_roots=artifact_roots,
        model_fit_root=model_fit_root, planner=planner, registry=registry)
    runtime.run(source, stop_after=manifest["end_time"])
    expected = _documents(runtime)
    require(set(expected) == set(manifest["files"]), "M8 member inventory mismatch")
    for name, value in expected.items():
        require(canonical_json_bytes(value) == canonical_json_bytes(docs[name]), "M8 replay verification failed: " + name)
    return manifest
