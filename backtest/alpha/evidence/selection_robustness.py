"""Optional M7 multiplicity evidence; all existing mandatory roles remain required."""
from pathlib import Path

from backtest.alpha.search.contracts import require
from backtest.discovery.research.selection_robustness import verify_selection_artifacts
from backtest.replay.contracts import timestamp
from .search import relative
from .storage import json_record, write_evidence_manifest


def write_selection_evidence(root, reference, *, bundle_root, planner, graph, selection):
    evidence = verify_selection_artifacts(bundle_root, planner=planner)
    manifest = json_record(bundle_root, "manifest.json")
    return write_evidence_manifest(root, reference, family="SELECTION_ROBUSTNESS",
        component_id=graph.search_space.search_space_id, scope=graph.scope,
        claims=("MULTIPLICITY_ACCOUNTING",),
        payload=dict(bundle=relative(root, Path(bundle_root) / "manifest.json"),
                     evidence_id=evidence.evidence_id, selection_record_id=selection.selection_record_id),
        members=[relative(root, Path(bundle_root) / name) for name in ("manifest.json", *manifest["files"])])


def selection_evidence(root, manifest, graph, planner, selection):
    p = manifest["payload"]
    require(set(p) == {"bundle", "evidence_id", "selection_record_id"} and
            p["selection_record_id"] == selection.selection_record_id, "selection evidence binding mismatch")
    require(planner is not None and manifest["component_id"] == graph.search_space.search_space_id and
            manifest["claims"] == ["MULTIPLICITY_ACCOUNTING"], "selection resolver claim/authority mismatch")
    require(p["bundle"] in manifest["files"], "selection bundle is not anchored")
    bundle = json_record(root, p["bundle"], manifest["files"][p["bundle"]])
    base = Path(p["bundle"]).parent
    for name, digest in bundle["files"].items():
        require(manifest["files"].get((base / name).as_posix()) == digest, "selection member is not anchored")
    evidence = verify_selection_artifacts(Path(root) / base, planner=planner)
    require(evidence.evidence_id == p["evidence_id"], "selection evidence substitution")
    data = evidence.payload
    scope = data["selection_scope"]["payload"]
    require(scope["search_space_id"] == graph.search_space.search_space_id, "selection search scope mismatch")
    matrix = json_record(Path(root) / base, "candidate-returns.json")
    column = next(c for c in matrix["columns"] if c["candidate_id"] == data["selected_candidate"])
    require(column["variant_id"] == selection.search_variant_id == graph.variant.search_variant_id and
            graph.scope.snapshot.dataset_snapshot_id in column["comparability"]["dataset_snapshot_ids"], "selected return candidate mismatch")
    require(timestamp(matrix["as_of"]) <= timestamp(selection.selected_at), "selection predates return evidence availability")
    # SUPPORTED means complete multiplicity accounting, never a DSR/PBO threshold.
    return dict(assessment="SUPPORTED" if data["applicability"]["scope_status"] == "COMPLETE" else "UNSUPPORTED",
        sample_status=data["applicability"]["scope_status"], evidence_id=evidence.evidence_id,
        dsr=dict(data["dsr"]), pbo=dict(data["pbo"]), warnings=list(data["warnings"]),
        contamination_class="DESIGN_CONTAMINATED" if selection.rationale_class == "POST_RESULT" else graph.scope.contamination_class)
