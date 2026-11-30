"""Immutable research-program compositions; no fitting, trading, or promotion."""
from .contracts import (
    CampaignSpec, CandidateRecord, DecisionPolicySpec, FeatureSetSpec,
    ModelArtifact, ModelSpec, SignalSpec, StrategySpec,
)
from .architecture import (
    EvidenceGraphSpec, EvidenceLink, EvidenceRequirement, FactorAvailability,
    FactorGraphSpec, InteractionSpec, SearchSpaceSpec,
)

__all__ = [
    "CampaignSpec", "CandidateRecord", "DecisionPolicySpec", "FeatureSetSpec",
    "ModelArtifact", "ModelSpec", "SignalSpec", "StrategySpec",
    "EvidenceGraphSpec", "EvidenceLink", "EvidenceRequirement", "FactorAvailability",
    "FactorGraphSpec", "InteractionSpec", "SearchSpaceSpec",
]
