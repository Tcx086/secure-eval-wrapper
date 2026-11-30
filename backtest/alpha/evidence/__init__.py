"""M7 evidence-bound research eligibility; no execution adapter or alpha claim."""
from .contracts import (CandidateRecordV2, EvidenceScope, PromotionDecision, PromotionPolicySpec,
    RequirementClosure, ResolvedEvidence, ResolvedEvidenceGraph, SelectionPolicySpec, SelectionRecord)
from .component_graph import ComponentGraph, derive_requirements
from .storage import EvidenceArtifactIndex
from .selection import record_selection
from .resolver import EvidenceResolver, PromotionRun
from .artifacts import write_promotion_bundle, verify_promotion_bundle

__all__ = ["CandidateRecordV2", "EvidenceScope", "PromotionDecision", "PromotionPolicySpec", "RequirementClosure",
    "ResolvedEvidence", "ResolvedEvidenceGraph", "SelectionPolicySpec", "SelectionRecord", "ComponentGraph",
    "derive_requirements", "EvidenceArtifactIndex", "record_selection", "EvidenceResolver", "PromotionRun",
    "write_promotion_bundle", "verify_promotion_bundle"]
