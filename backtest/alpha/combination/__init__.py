"""Narrow M10 forecast-combination API; all V1 examples are synthetic."""
from .contracts import (AlphaChannelSpec,CombinationEligibilityPolicy,CombinationInputPolicy,AlphaCombinationSpec,
    CombinationFitPlan,CombinationArtifact,CombinedAlphaObservation,CombinationResearchPlan,CombinationSearchVariant)
from .runtime import CombinationRuntime
from .signals import CombinationSignalGraphSpec,CombinationSignalRuntime,CombinedSignalObservation
from .training import combination_snapshot,fit_combination,verify_combination_fit
from .governance import register_combination_search,search_audit
from .artifacts import run_combination,verify_combination_bundle
from .evidence import write_combination_evidence

__all__=["AlphaChannelSpec","CombinationEligibilityPolicy","CombinationInputPolicy","AlphaCombinationSpec","CombinationFitPlan",
    "CombinationArtifact","CombinedAlphaObservation","CombinationResearchPlan","CombinationSearchVariant","CombinationRuntime",
    "CombinationSignalGraphSpec","CombinationSignalRuntime","CombinedSignalObservation","combination_snapshot","fit_combination",
    "verify_combination_fit","register_combination_search","search_audit","run_combination","verify_combination_bundle","write_combination_evidence"]
