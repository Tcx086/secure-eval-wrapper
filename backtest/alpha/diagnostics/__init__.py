"""Governed research diagnostics, separate from alpha combination and trading."""
from .contracts import (DiagnosticPanelSpec,PanelAlignmentPolicy,AlignedPanel,BaselineSetSpec,
    DependenceDiagnosticSpec,IncrementalInformationSpec,DistinctnessPolicySpec,DistinctnessDecision,M9ResearchPlan)
from .panels import panel_data,panel_snapshot,adapt_observations,align_panel
from .artifacts import register_m9_campaign,run_m9,verify_m9_bundle
from .evidence import write_m9_evidence

__all__=["DiagnosticPanelSpec","PanelAlignmentPolicy","AlignedPanel","BaselineSetSpec","DependenceDiagnosticSpec",
    "IncrementalInformationSpec","DistinctnessPolicySpec","DistinctnessDecision","M9ResearchPlan","panel_data",
    "panel_snapshot","adapt_observations","align_panel","register_m9_campaign","run_m9","verify_m9_bundle","write_m9_evidence"]
