"""Bounded synthetic governed factor research; no promotion or optimizer."""
from .contracts import (DataEligibilityPolicy, RegimeCondition, RegimeObservation,
    RegimeRuntimeSpec, ResearchSamplePolicy, SearchVariant, TransformArtifact, TransformSpec)
from .governance import SearchExecutor, SearchPlanner, search_audit, write_search_artifacts, verify_search_artifacts
from .runtime import CompiledVariant, ResearchRuntime
from .transforms import fit_transform, transform_binding

__all__ = ["DataEligibilityPolicy", "RegimeCondition", "RegimeObservation", "RegimeRuntimeSpec",
    "ResearchSamplePolicy", "SearchVariant", "TransformArtifact", "TransformSpec", "SearchExecutor",
    "SearchPlanner", "search_audit", "write_search_artifacts", "CompiledVariant", "ResearchRuntime",
    "fit_transform", "transform_binding", "verify_search_artifacts"]
