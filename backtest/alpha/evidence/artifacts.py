"""Immutable manifest-last M7 publication; verification replays external resolution."""
from __future__ import annotations

import json
from pathlib import Path

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import EvidenceGraphSpec
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import thaw_json
from .component_graph import ComponentGraph
from .contracts import PromotionPolicySpec, SelectionRecord, LABELS, CEILING
from .resolver import EvidenceResolver
from .storage import EvidenceArtifactIndex, hashes, json_record, load_verified_files, write_json


def documents(run):
    return {
        "inputs/component-graph.json": run.graph.to_record(),
        "inputs/requirement-closure.json": run.closure.to_record(),
        "inputs/evidence-graph.json": run.evidence.to_record(),
        "inputs/promotion-policy.json": run.policy.to_record(),
        "inputs/selection-record.json": run.selection.to_record(),
        "inputs/search-lineage.json": thaw_json(run.resolved.payload["search_lineage"]),
        "inputs/artifact-index.json": run.index.to_record(),
        "resolved/evidence.json": run.resolved.to_record(),
        "resolved/coverage.json": thaw_json(run.resolved.payload["coverage"]),
        "resolved/conflicts.json": thaw_json(run.resolved.payload["conflicts"]),
        "decision/promotion.json": run.decision.to_record(),
        "candidate/candidate-v2.json": run.candidate.to_record(),
    }


def coverage_report(run):
    r, d = run.resolved.payload, run.decision.payload
    lines = ["# Synthetic M7 evidence coverage", "", " / ".join(LABELS), "", *CEILING, "",
        "Promotion stage: " + d["stage"], "Technical integrity: " + ("VERIFIED" if r["search_status"] == "SUPPORTED" and all(x["payload"]["authentication_status"] == "VERIFIED" for x in r["links"]) else "INCOMPLETE_OR_INVALID"),
        "Scientific support: artificial fixture / authenticated machine statuses only; no market claim.",
        "Evidence completeness: " + str(sum(x["status"] == "SUPPORTED" for x in r["coverage"])) + "/" + str(len(r["coverage"])),
        "Contamination: " + r["contamination_class"], "Search completeness: " + r["search_status"],
        "Future evidence: " + ", ".join(d["deferred"]), "",
        "| Component | Claim / required type | Found links | Scope | Status | Blocking reason |",
        "| --- | --- | --- | --- | --- | --- |"]
    for row in r["coverage"]:
        lines.append("| " + " | ".join((row["component_id"], row["evidence_type"], ", ".join(row["evidence_link_ids"]) or "none",
            row["scope_id"], row["status"], row["blocking_reason"] or "none")) + " |")
    return "\n".join(lines) + "\n"


def write_promotion_bundle(run, root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    docs = documents(run)
    for name, value in docs.items():
        write_json(root / name, value)
    (root / "report").mkdir()
    with (root / "report/coverage.md").open("x", encoding="utf-8", newline="\n") as f:
        f.write(coverage_report(run))
    manifest = dict(schema_version=1, labels=LABELS, search_artifact_id=run.search_artifact_id,
        candidate_v2_id=run.candidate.candidate_v2_id, files=hashes(root, [*docs, "report/coverage.md"]))
    manifest["promotion_bundle_id"] = semantic_id("promotion-bundle", manifest)
    write_json(root / "manifest.json", manifest)
    return manifest


@research_operation
def verify_promotion_bundle(root, *, artifact_roots):
    root = Path(root)
    manifest = json_record(root, "manifest.json")
    require(set(manifest) == {"schema_version", "labels", "search_artifact_id", "candidate_v2_id", "files", "promotion_bundle_id"} and
        manifest["schema_version"] == 1 and tuple(manifest["labels"]) == LABELS and
        manifest["promotion_bundle_id"] == semantic_id("promotion-bundle", {k: v for k, v in manifest.items() if k != "promotion_bundle_id"}), "promotion manifest identity/schema mismatch")
    members = load_verified_files(root, manifest["files"], complete=True)
    docs = {name: json.loads(data) for name, data in members.items() if name.endswith(".json")}
    def load(name):
        return docs[name]
    graph = ComponentGraph.from_record(load("inputs/component-graph.json"))
    policy = PromotionPolicySpec.from_record(load("inputs/promotion-policy.json"))
    evidence = EvidenceGraphSpec.from_record(load("inputs/evidence-graph.json"))
    selection = SelectionRecord.from_record(load("inputs/selection-record.json"))
    index = EvidenceArtifactIndex.from_record(load("inputs/artifact-index.json"))
    run = EvidenceResolver(index, artifact_roots).resolve(graph, policy, evidence, selection, search_artifact_id=manifest["search_artifact_id"])
    expected = documents(run)
    require(set(manifest["files"]) == set(expected) | {"report/coverage.md"}, "promotion member inventory mismatch")
    for name, value in expected.items():
        require(canonical_json_bytes(load(name)) == canonical_json_bytes(value), "publication does not reproduce external evidence: " + name)
    require(run.candidate.candidate_v2_id == manifest["candidate_v2_id"], "published candidate mismatch")
    require(members["report/coverage.md"].decode("utf-8") == coverage_report(run), "promotion coverage report substitution")
    return run
