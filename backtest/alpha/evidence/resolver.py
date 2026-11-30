"""Exact authenticated coverage and deterministic research-only promotion."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from backtest.alpha.architecture import EvidenceGraphSpec
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, thaw_json
from backtest.discovery.code_provenance import runtime_code
from .adapters import study_evidence
from .component_graph import ComponentGraph, derive_requirements
from .contracts import (CandidateRecordV2, CEILING, EVIDENCE_TYPES, EvidenceScope, LABELS,
    PromotionDecision, PromotionPolicySpec, ResolvedEvidence, ResolvedEvidenceGraph, SelectionRecord)
from .search import verify_search, verify_fit
from .storage import EvidenceArtifactIndex, verify_files


@dataclass(frozen=True)
class PromotionRun:
    graph: ComponentGraph
    policy: PromotionPolicySpec
    evidence: EvidenceGraphSpec
    selection: SelectionRecord
    index: EvidenceArtifactIndex
    search_artifact_id: str
    closure: object
    resolved: ResolvedEvidenceGraph
    decision: PromotionDecision
    candidate: CandidateRecordV2


class EvidenceResolver:
    def __init__(self, index, roots):
        self.index = EvidenceArtifactIndex.from_record(index.to_record())
        require(0 < len(roots) <= 8, "explicit evidence roots required")
        self.roots = {k: Path(v).resolve() for k, v in roots.items()}

    def resolve(self, graph, policy, evidence, selection, *, search_artifact_id):
        graph = ComponentGraph.from_record(graph.to_record())
        policy = PromotionPolicySpec.from_record(policy.to_record())
        require(len(evidence.links) <= 4096 and len(evidence.requirements) <= 2048, "evidence graph capacity")
        evidence = EvidenceGraphSpec.from_record(evidence.to_record())
        selection = SelectionRecord.from_record(selection.to_record())
        # Check evidence ancestry depth even though ancestry never transfers support.
        depths = {}
        from backtest.alpha.architecture import _order
        parents = {l.evidence_link_id: l.parent_link_ids for l in evidence.links}
        for lid in _order(parents):
            depths[lid] = 1 + max((depths[p] for p in parents[lid]), default=0)
        require(max(depths.values(), default=0) <= 64, "evidence graph depth")
        closure = derive_requirements(graph, policy)
        opened, cache = {}, {}

        def open_artifact(aid):
            if aid not in opened:
                opened[aid] = self.index.open(aid, self.roots)
            return opened[aid]

        planner, lineage = None, None
        try:
            root, manifest = open_artifact(search_artifact_id)
            require(manifest["family"] == "M6_SEARCH", "search provenance resolver unsupported")
            require(EvidenceScope.from_record(manifest["scope"]).scope_id == graph.scope.scope_id, "search scope mismatch")
            lineage, planner = verify_search(root, manifest, graph, selection)
            search_status, search_reason = "SUPPORTED", None
        except (DiscoveryValidationError, OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
            search_status, search_reason = "INVALID", str(exc)
        resolved_links = []
        for link in evidence.links:
            req = link.requirement
            row = dict(link_id=link.evidence_link_id, requirement_id=req.requirement_id, artifact_id=link.artifact_id,
                manifest_sha256=link.manifest_sha256, artifact_type=None, verified_manifest=None, component_id=req.component_id,
                scope_id=req.scope_id, declared_assessment=link.assessment, authentication_status="UNRESOLVED",
                resolved_assessment="UNRESOLVED", machine=None, trial_status=None, sample_status=None,
                contamination_class=lineage["contamination_class"] if lineage else None, reason=None)
            try:
                if link.artifact_id not in self.index.entries:
                    row["reason"] = "ARTIFACT_NOT_INDEXED"
                    resolved_links.append(ResolvedEvidence(payload=row).to_record())
                    continue
                entry = self.index.entries[link.artifact_id]
                require(entry["sha256"] == link.manifest_sha256, "link/index manifest digest mismatch")
                root, manifest = open_artifact(link.artifact_id)
                row.update(artifact_type=manifest["family"], verified_manifest=manifest)
                require(manifest["component_id"] == req.component_id and EvidenceScope.from_record(manifest["scope"]).scope_id == req.scope_id == graph.scope.scope_id,
                    "component/scope mismatch")
                require(req.claim == req.evidence_type and req.evidence_type in manifest["claims"], "evidence claim mismatch")
                if req.evidence_type not in EVIDENCE_TYPES or req.evidence_type in {"EXECUTION", "RISK", "STRATEGY_VALIDATION", "SHADOW"}:
                    row["reason"] = "UNSUPPORTED_RESOLVER"
                elif manifest["family"] in {"D3_STUDY", "SYNTHETIC_COMPONENT"}:
                    if link.artifact_id not in cache:
                        cache[link.artifact_id] = study_evidence(root, manifest, graph, planner)
                    row.update(authentication_status="VERIFIED", machine=cache[link.artifact_id])
                elif manifest["family"] == "M9_DIAGNOSTICS":
                    from backtest.alpha.diagnostics.evidence import m9_evidence
                    key = (link.artifact_id, req.evidence_type)
                    if key not in cache:
                        cache[key] = m9_evidence(root, manifest, graph, req.evidence_type)
                    row.update(authentication_status="VERIFIED", machine=cache[key])
                elif manifest["family"] == "M10_COMBINATION":
                    from backtest.alpha.combination.evidence import combination_evidence
                    if link.artifact_id not in cache:
                        cache[link.artifact_id] = combination_evidence(root, manifest, graph)
                    require(req.evidence_type in cache[link.artifact_id], "unsupported combination claim")
                    row.update(authentication_status="VERIFIED", machine=cache[link.artifact_id][req.evidence_type])
                elif manifest["family"] == "M12_PORTFOLIO":
                    from backtest.alpha.portfolio_research.evidence import m12_evidence
                    if link.artifact_id not in cache:
                        cache[link.artifact_id] = m12_evidence(root, manifest, graph)
                    require(req.evidence_type in cache[link.artifact_id], "unsupported portfolio claim")
                    row.update(authentication_status="VERIFIED", machine=cache[link.artifact_id][req.evidence_type])
                elif manifest["family"] == "M13_SHADOW":
                    from backtest.alpha.shadow.evidence import shadow_evidence
                    if link.artifact_id not in cache:
                        cache[link.artifact_id] = shadow_evidence(root, manifest, graph)
                    require(req.evidence_type in cache[link.artifact_id], "unsupported shadow claim")
                    row.update(authentication_status="VERIFIED", machine=cache[link.artifact_id][req.evidence_type])
                elif manifest["family"] == "M11_ECONOMICS":
                    from backtest.alpha.economics.evidence import m11_evidence
                    if link.artifact_id not in cache:
                        cache[link.artifact_id] = m11_evidence(root, manifest, graph)
                    require(req.evidence_type in cache[link.artifact_id], "unsupported economics claim")
                    row.update(authentication_status="VERIFIED", machine=cache[link.artifact_id][req.evidence_type])
                elif manifest["family"] == "SELECTION_ROBUSTNESS":
                    from .selection_robustness import selection_evidence
                    require(req.evidence_type == "MULTIPLICITY_ACCOUNTING", "unsupported selection claim")
                    if link.artifact_id not in cache:
                        cache[link.artifact_id] = selection_evidence(root, manifest, graph, planner, selection)
                    row.update(authentication_status="VERIFIED", machine=cache[link.artifact_id])
                elif manifest["family"] == "M6_SEARCH":
                    require(link.artifact_id == search_artifact_id and lineage is not None, "search evidence invalid: " + str(search_reason))
                    require(req.component_id == graph.search_space.search_space_id and req.evidence_type in policy.role_requirements["SEARCH"], "unsupported search claim")
                    row.update(authentication_status="VERIFIED", machine=dict(assessment="SUPPORTED", search_lineage_id=lineage["search_lineage_id"],
                        sample_status="NOT_APPLICABLE_GOVERNANCE", multiplicity_status=lineage["audit"]["multiplicity"]["status"]))
                elif manifest["family"] == "M6_FIT":
                    require(planner is not None and set(manifest["payload"]) == {"search_artifact_id", "transform_artifact_id"} and
                        manifest["payload"]["search_artifact_id"] == search_artifact_id and manifest["payload"]["transform_artifact_id"] == req.component_id and
                        req.evidence_type in policy.role_requirements["FITTED_TRANSFORM"], "FIT resolver/search binding mismatch")
                    artifacts = [a for a in graph.variant.artifacts if a.transform_artifact_id == req.component_id]
                    require(len(artifacts) == 1, "FIT artifact missing")
                    row.update(authentication_status="VERIFIED", machine=verify_fit(planner, artifacts[0], graph))
                else:
                    row["reason"] = "UNSUPPORTED_RESOLVER"
                if row["machine"]:
                    machine = row["machine"]
                    row.update(resolved_assessment=machine["assessment"], trial_status=machine.get("trial_status"), sample_status=machine.get("sample_status"))
                    row["contamination_class"] = "DESIGN_CONTAMINATED" if lineage and lineage["contamination_class"] == "DESIGN_CONTAMINATED" else machine.get("contamination_class", row["contamination_class"])
                    # Declarations may conservatively downgrade, never upgrade machine evidence.
                    row["resolved_assessment"] = min((row["resolved_assessment"], link.assessment), key=policy.conflict_order.index)
            except (DiscoveryValidationError, OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
                row.update(authentication_status="INVALID", resolved_assessment="INVALID", reason=str(exc))
            resolved_links.append(ResolvedEvidence(payload=row).to_record())
        coverage, conflicts = [], []
        supplied = {r.requirement_id for r in evidence.requirements}
        for req in closure.requirements:
            matches = [r for r in resolved_links if r["payload"]["requirement_id"] == req.requirement_id]
            statuses = {r["payload"]["resolved_assessment"] for r in matches}
            state = next((v for v in policy.conflict_order if v in statuses), "UNRESOLVED")
            reason = None if state in policy.acceptable_assessments else ("REQUIREMENT_OMITTED" if req.requirement_id not in supplied else "MISSING_EVIDENCE" if not matches else "EVIDENCE_" + state)
            coverage.append(dict(**req.to_record(), declared=req.requirement_id in supplied, status=state, blocking_reason=reason,
                evidence_link_ids=[r["payload"]["link_id"] for r in matches]))
            if len(statuses) > 1:
                conflicts.append(dict(requirement_id=req.requirement_id, assessments=sorted(statuses), evidence_link_ids=coverage[-1]["evidence_link_ids"], resolution=state))
        contamination = lineage["contamination_class"] if lineage else graph.scope.contamination_class
        if contamination != "DESIGN_CONTAMINATED" and any(r["payload"]["contamination_class"] == "PREVIOUSLY_SEEN" for r in resolved_links):
            contamination = "PREVIOUSLY_SEEN"
        blockers = [r["requirement_id"] for r in coverage if r["blocking_reason"]]
        if search_status != "SUPPORTED":
            blockers.append("SEARCH_PROVENANCE_INVALID")
        if contamination not in policy.allowed_contamination or contamination != graph.scope.contamination_class:
            blockers.append("CONTAMINATION_POLICY")
        if lineage and policy.unexecuted_variants == "BLOCK" and lineage["audit"]["counts"]["unexecuted"]:
            blockers.append("UNEXECUTED_VARIANTS")
        for root, manifest in opened.values():
            verify_files(root, manifest["files"])  # detect changed authorities during resolution
        resolved = ResolvedEvidenceGraph(payload=dict(evidence_graph_id=evidence.evidence_graph_id,
            resolver_runtime_code=runtime_code(),
            requirement_closure_id=closure.requirement_closure_id, promotion_policy_id=policy.promotion_policy_id,
            component_graph_id=graph.component_graph_id, links=resolved_links, coverage=coverage, conflicts=conflicts,
            search_lineage=lineage, search_status=search_status, search_reason=search_reason,
            contamination_class=contamination, unresolved=[r["requirement_id"] for r in coverage if r["status"] == "UNRESOLVED"]))
        decision = PromotionDecision(payload=dict(promotion_policy_id=policy.promotion_policy_id, component_graph_id=graph.component_graph_id,
            requirement_closure_id=closure.requirement_closure_id, resolved_graph_id=resolved.resolved_graph_id,
            selection_record_id=selection.selection_record_id, search_lineage_id=lineage["search_lineage_id"] if lineage else None,
            stage="EVIDENCE_INCOMPLETE" if blockers else policy.target_stage, blocking_requirements=sorted(blockers),
            conditional_requirements=[r["requirement_id"] for r in coverage if r["status"] == "CONDITIONAL"],
            labels=LABELS, ceiling=CEILING, deferred=["RawAlpha", "SignalGraph", "strategy validation", "redundancy promotion", "combination", "risk", "economics/capacity", "portfolio", "shadow"]))
        refs = dict(hypothesis=graph.hypothesis.hypothesis_id, factor_graph=graph.variant.graph.factor_graph_id,
            feature_set=graph.feature_set.feature_set_id, model_artifact=graph.model_artifact.model_artifact_id,
            strategy=graph.strategy.strategy_spec_id if graph.strategy else None, campaign=graph.search_space.campaign.campaign_id,
            search_space=graph.search_space.search_space_id, search_variant=graph.variant.search_variant_id,
            selection_record=selection.selection_record_id, component_graph=graph.component_graph_id,
            requirement_closure=closure.requirement_closure_id, evidence_graph=evidence.evidence_graph_id,
            resolved_evidence_graph=resolved.resolved_graph_id, promotion_policy=policy.promotion_policy_id,
            promotion_decision=decision.promotion_decision_id, evaluation_dataset=graph.scope.snapshot.dataset_snapshot_id,
            scope=graph.scope.scope_id, universe=semantic_id("evaluation-universe", graph.scope.universe.to_record()))
        candidate = CandidateRecordV2(payload=dict(references=refs, code_identities=dict(model=graph.model_artifact.code_identity.to_record(),
            factor_runtime_code=sorted({b.runtime_code for b in graph.variant.bindings}), resolver_runtime_code=resolved.payload["resolver_runtime_code"]), contamination_class=contamination, labels=LABELS, ceiling=CEILING))
        return PromotionRun(graph, policy, evidence, selection, self.index, search_artifact_id, closure, resolved, decision, candidate)
