"""Compact immutable synthetic publications, committed by a final manifest."""
import hashlib
import json
from pathlib import Path

from backtest.alpha.architecture import FactorGraphSpec
from backtest.alpha.bridge import _contained_file, _verified_bytes
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import DiscoveryValidationError
from .contracts import FactorBinding, FactorObservation, FactSourceSpec

LABELS = ("SYNTHETIC_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY")


def write_factor_artifacts(engine, root):
    """No overwrite; source facts stay in their governed replay datasets."""
    if engine.current_time is None:
        raise DiscoveryValidationError("cannot publish an unevaluated factor run")
    outputs = [o.to_record() for o in engine.observations]
    documents = {
        "inputs/factor-graph.json": engine.graph.to_record(),
        "inputs/factor-registry.json": {
            "bindings": [engine.nodes[fid][0].to_record() for fid in sorted(engine.nodes)],
            "fact_sources": [engine.sources[sid].to_record() for sid in sorted(engine.sources)]},
        "factor-observations.json": outputs,
        "audit/factor-lineage.json": [{k: o[k] for k in ("factor_observation_id", "source_factual_ids",
            "source_event_ids", "upstream_observation_ids", "input_available_times")} for o in outputs],
        "audit/factor-quality.json": [{k: o[k] for k in ("factor_observation_id", "quality",
            "quality_reasons", "missing_reason")} for o in outputs],
    }
    payloads = {name: canonical_json_bytes(value) + b"\n" for name, value in documents.items()}
    manifest = dict(schema_version=1, kind="SYNTHETIC_FACTOR_PUBLICATIONS_V1", labels=LABELS,
        factor_graph_id=engine.graph.factor_graph_id, factor_execution_id=engine.execution_id,
        execution_contract=dict(engine.execution_contract),
        replay_input_id=engine.replay_input_id, start_time=engine.anchor, end_time=engine.current_time,
        observation_schema="FACTOR_OBSERVATION_V1_FLOAT64", output_count=len(outputs),
        output_ids=[o["factor_observation_id"] for o in outputs],
        implementations={fid: engine.nodes[fid][0].implementation.to_record() for fid in sorted(engine.nodes)},
        pending_publications=engine.state_sizes["pending"],
        files={name: hashlib.sha256(value).hexdigest() for name, value in payloads.items()})
    manifest["factor_output_manifest_id"] = semantic_id("factor-output-manifest", manifest)
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=False)
    for name, value in payloads.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as handle:
            handle.write(value)
    with (root / "factor-output-manifest.json").open("xb") as handle:
        handle.write(canonical_json_bytes(manifest) + b"\n")
    return verify_factor_artifacts(root)


def verify_factor_artifacts(root):
    root = Path(root)
    manifest = json.loads(_contained_file(root, "factor-output-manifest.json").read_bytes())
    identity = manifest.pop("factor_output_manifest_id")
    if identity != semantic_id("factor-output-manifest", manifest):
        raise DiscoveryValidationError("factor artifact manifest identity mismatch")
    expected_files = {"inputs/factor-graph.json", "inputs/factor-registry.json", "factor-observations.json",
                      "audit/factor-lineage.json", "audit/factor-quality.json"}
    if set(manifest["files"]) != expected_files or manifest["kind"] != "SYNTHETIC_FACTOR_PUBLICATIONS_V1":
        raise DiscoveryValidationError("unexpected factor artifact schema")
    documents = {name: json.loads(_verified_bytes(_contained_file(root, name), digest))
                 for name, digest in manifest["files"].items()}
    graph = FactorGraphSpec.from_record(documents["inputs/factor-graph.json"])
    catalog = documents["inputs/factor-registry.json"]
    bindings = [FactorBinding.from_record(v) for v in catalog["bindings"]]
    sources = [FactSourceSpec.from_record(v) for v in catalog["fact_sources"]]
    if graph.factor_graph_id != manifest["factor_graph_id"] or set(graph.factual_source_ids) != {s.fact_source_id for s in sources}:
        raise DiscoveryValidationError("factor artifact graph mismatch")
    by_feature = {b.feature.feature_id: b for b in bindings}
    if len(by_feature) != len(bindings) or set(by_feature) != {f.feature_id for f in graph.feature_set.features}:
        raise DiscoveryValidationError("factor artifact binding membership mismatch")
    for feature, impl in zip(graph.feature_set.features, graph.feature_set.implementations):
        binding = by_feature[feature.feature_id]
        if binding.feature != feature or binding.implementation != impl or binding.implementation_sha256 != graph.implementation_sha256[feature.feature_id]:
            raise DiscoveryValidationError("factor artifact implementation mismatch")
    contract = manifest["execution_contract"]
    if (semantic_id("factor-execution", contract) != manifest["factor_execution_id"] or
        contract["graph"] != graph.factor_graph_id or contract["anchor"] != manifest["start_time"] or
        contract["bindings"] != sorted(b.binding_id for b in bindings) or
        manifest["implementations"] != {fid: b.implementation.to_record() for fid, b in by_feature.items()}):
        raise DiscoveryValidationError("factor artifact execution mismatch")
    outputs = [FactorObservation.from_record(v) for v in documents["factor-observations.json"]]
    if [v.factor_observation_id for v in outputs] != manifest["output_ids"] or len(outputs) != manifest["output_count"]:
        raise DiscoveryValidationError("factor artifact output mismatch")
    seen = {}
    for output in outputs:
        if output.feature_id not in by_feature or output.binding_id != by_feature[output.feature_id].binding_id or output.factor_graph_id != graph.factor_graph_id:
            raise DiscoveryValidationError("factor artifact output provenance mismatch")
        binding = by_feature[output.feature_id]
        if output.implementation_id != binding.implementation.implementation_id or output.instrument != binding.output_instrument:
            raise DiscoveryValidationError("factor artifact output binding mismatch")
        targets = set(graph.input_bindings[output.feature_id].values())
        for upstream_id in output.upstream_observation_ids:
            upstream = seen.get(upstream_id)
            if upstream is None or upstream.feature_id not in targets or upstream.available_time > output.evaluation_time:
                raise DiscoveryValidationError("factor artifact unavailable upstream")
        if not manifest["start_time"] <= output.evaluation_time <= output.available_time <= manifest["end_time"]:
            raise DiscoveryValidationError("factor artifact output range mismatch")
        if output.factor_observation_id in seen:
            raise DiscoveryValidationError("duplicate factor artifact output")
        seen[output.factor_observation_id] = output
    for name, fields in (("audit/factor-lineage.json", ("factor_observation_id", "source_factual_ids",
        "source_event_ids", "upstream_observation_ids", "input_available_times")),
        ("audit/factor-quality.json", ("factor_observation_id", "quality", "quality_reasons", "missing_reason"))):
        if documents[name] != [{k: o.to_record()[k] for k in fields} for o in outputs]:
            raise DiscoveryValidationError("factor artifact audit mismatch")
    manifest["factor_output_manifest_id"] = identity
    return manifest
