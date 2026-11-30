"""Additive public research/backtest facade. Exports preserve original class identity."""
from backtest.alpha import (
    CampaignSpec, CandidateRecord, DecisionPolicySpec, FeatureSetSpec,
    ModelArtifact, ModelSpec, SignalSpec, StrategySpec,
    EvidenceGraphSpec, EvidenceLink, EvidenceRequirement, FactorAvailability,
    FactorGraphSpec, InteractionSpec, SearchSpaceSpec,
)
from backtest.alpha.bridge import CandidateExecutionContext, run_frozen_candidate, snapshot_candle_dataset
from backtest.alpha.expression import (
    ModelInputPolicy, ModelRuntimeBinding, FrozenModelRuntime, bind_model, PredictionObservation,
    RawAlphaSpec, RawAlphaObservation, interpret_prediction, SignalNodeSpec, SignalGraphSpec,
    SignalObservation, SignalRuntime, ConflictPolicySpec, AlphaExpressionSpec, AlphaExpressionRuntime,
    create_alpha_expression, ModelFitPlan, fit_model, verify_model_fit, model_training_snapshot,
    write_expression_bundle, verify_expression_bundle,
)
from backtest.alpha.evidence import (
    CandidateRecordV2, EvidenceScope, PromotionDecision, PromotionPolicySpec, RequirementClosure,
    ResolvedEvidence, ResolvedEvidenceGraph, SelectionPolicySpec, SelectionRecord, ComponentGraph,
    derive_requirements, EvidenceArtifactIndex, record_selection, EvidenceResolver, PromotionRun,
    write_promotion_bundle, verify_promotion_bundle,
)
from backtest.alpha.search import (
    DataEligibilityPolicy, RegimeCondition, RegimeObservation, RegimeRuntimeSpec,
    ResearchSamplePolicy, SearchVariant, TransformArtifact, TransformSpec,
    SearchExecutor, SearchPlanner, search_audit, write_search_artifacts,
    CompiledVariant, ResearchRuntime, fit_transform, transform_binding,
    verify_search_artifacts,
)
from backtest.discovery import (
    CodeIdentity, ContaminationLedger, DatasetSnapshot, DatasetSourceFile,
    EnvironmentIdentity, EvaluationUniverse, FeatureInput, FeatureSpec,
    HypothesisRecord, StudyManifest, TrialLedger, TrialRecord,
)
from backtest.discovery.research.execution_plan import StudyExecutionPlan
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.outcomes import OutcomeSpec
from backtest.engine.contracts import Decision, MarketFrame, PortfolioView, Strategy
from backtest.engine.runner import BacktestEngine
from backtest.factors import (
    FactSourceSpec, FactorBinding, FactorCache, FactorCacheKey, FactorCheckpoint, FactorDagEngine,
    FactorExecutionContext, FactorMissingReason, FactorObservation, FactorObserver,
    FactorRegistry, FactorStatusEvent, FactorValue,
)
from backtest.replay import (
    ReplaySource, BarReplaySource, EventReplaySource, SimulationEvent, ExactL2Fact,
    Instrument, CausalCohort, EventDecision, EventStrategy, EventBacktestEngine,
    ReplayConfig, ReplayCheckpoint, EventRunResult, TimerSpec, ScheduledAction,
    MarketStateView, InstrumentView, ValueView, BookView,
)
from backtest.validation.runner import apply_evidence_file, initialize_ledger
from backtest.validation.standard import ValidationStandard
from backtest.alpha.diagnostics import (DiagnosticPanelSpec, PanelAlignmentPolicy, AlignedPanel, BaselineSetSpec,
    DependenceDiagnosticSpec, IncrementalInformationSpec, DistinctnessPolicySpec, DistinctnessDecision, M9ResearchPlan,
    panel_data, panel_snapshot, adapt_observations, align_panel, register_m9_campaign, run_m9, verify_m9_bundle, write_m9_evidence)
from backtest.alpha.combination import (AlphaChannelSpec, CombinationEligibilityPolicy, CombinationInputPolicy, AlphaCombinationSpec,
    CombinationFitPlan, CombinationArtifact, CombinedAlphaObservation, CombinationResearchPlan, CombinationSearchVariant, CombinationRuntime,
    CombinationSignalGraphSpec, CombinationSignalRuntime, CombinedSignalObservation, combination_snapshot, fit_combination,
    verify_combination_fit, register_combination_search, search_audit as combination_search_audit, run_combination, verify_combination_bundle, write_combination_evidence)

from backtest.alpha.economics import (AlphaEconomicsSpec, ExecutionCostSpec, LatencyStressSpec, CapacitySpec, LiquidityMetricSpec,
    LiquidityMetricObservation, ExecutionFeasibilitySpec, AlphaRiskPolicySpec, EconomicsResearchPlan, CostObservation,
    CapacityEvidence, AlphaEconomicsObservation, LatencyStressEvidence, ExecutionFeasibilityDecision, AlphaRiskAssessment,
    register_economics_search, economics_search_audit, run_m11, verify_m11_bundle, write_m11_evidence)

__all__ = [
    "AlphaEconomicsSpec", "ExecutionCostSpec", "LatencyStressSpec", "CapacitySpec", "LiquidityMetricSpec",
    "LiquidityMetricObservation", "ExecutionFeasibilitySpec", "AlphaRiskPolicySpec", "EconomicsResearchPlan", "CostObservation",
    "CapacityEvidence", "AlphaEconomicsObservation", "LatencyStressEvidence", "ExecutionFeasibilityDecision", "AlphaRiskAssessment",
    "register_economics_search", "economics_search_audit", "run_m11", "verify_m11_bundle", "write_m11_evidence",
    "AlphaChannelSpec", "CombinationEligibilityPolicy", "CombinationInputPolicy", "AlphaCombinationSpec", "CombinationFitPlan",
    "CombinationArtifact", "CombinedAlphaObservation", "CombinationResearchPlan", "CombinationSearchVariant", "CombinationRuntime",
    "CombinationSignalGraphSpec", "CombinationSignalRuntime", "CombinedSignalObservation", "combination_snapshot", "fit_combination",
    "verify_combination_fit", "register_combination_search", "combination_search_audit", "run_combination", "verify_combination_bundle", "write_combination_evidence",
    "DiagnosticPanelSpec", "PanelAlignmentPolicy", "AlignedPanel", "BaselineSetSpec", "DependenceDiagnosticSpec",
    "IncrementalInformationSpec", "DistinctnessPolicySpec", "DistinctnessDecision", "M9ResearchPlan", "panel_data",
    "panel_snapshot", "adapt_observations", "align_panel", "register_m9_campaign", "run_m9", "verify_m9_bundle", "write_m9_evidence",
    "ModelInputPolicy", "ModelRuntimeBinding", "FrozenModelRuntime", "bind_model", "PredictionObservation",
    "RawAlphaSpec", "RawAlphaObservation", "interpret_prediction", "SignalNodeSpec", "SignalGraphSpec",
    "SignalObservation", "SignalRuntime", "ConflictPolicySpec", "AlphaExpressionSpec", "AlphaExpressionRuntime",
    "create_alpha_expression", "ModelFitPlan", "fit_model", "verify_model_fit", "model_training_snapshot",
    "write_expression_bundle", "verify_expression_bundle",
    "CandidateRecordV2", "EvidenceScope", "PromotionDecision", "PromotionPolicySpec", "RequirementClosure",
    "ResolvedEvidence", "ResolvedEvidenceGraph", "SelectionPolicySpec", "SelectionRecord", "ComponentGraph",
    "derive_requirements", "EvidenceArtifactIndex", "record_selection", "EvidenceResolver", "PromotionRun",
    "write_promotion_bundle", "verify_promotion_bundle",
    "DataEligibilityPolicy", "RegimeCondition", "RegimeObservation", "RegimeRuntimeSpec",
    "ResearchSamplePolicy", "SearchVariant", "TransformArtifact", "TransformSpec",
    "SearchExecutor", "SearchPlanner", "search_audit", "write_search_artifacts",
    "CompiledVariant", "ResearchRuntime", "fit_transform", "transform_binding",
    "verify_search_artifacts",
    "BacktestEngine", "CampaignSpec", "CandidateRecord", "CandidateExecutionContext", "CodeIdentity",
    "ContaminationLedger", "DatasetSnapshot", "DatasetSourceFile", "Decision",
    "DecisionPolicySpec", "EnvironmentIdentity", "EvaluationUniverse",
    "FeatureImplementation", "FeatureInput", "FeatureSetSpec", "FeatureSpec",
    "GovernedStudySession", "HypothesisRecord", "MarketFrame", "ModelArtifact",
    "ModelSpec", "OutcomeSpec", "PortfolioView", "SignalSpec", "Strategy",
    "StrategySpec", "StudyExecutionPlan", "StudyManifest", "TrialLedger",
    "TrialRecord", "ValidationStandard", "apply_evidence_file", "initialize_ledger",
    "run_frozen_candidate", "snapshot_candle_dataset",
    "ReplaySource", "BarReplaySource", "EventReplaySource", "SimulationEvent", "ExactL2Fact",
    "Instrument", "CausalCohort", "EventDecision", "EventStrategy", "EventBacktestEngine",
    "ReplayConfig", "ReplayCheckpoint", "EventRunResult", "TimerSpec", "ScheduledAction",
    "MarketStateView", "InstrumentView", "ValueView", "BookView",
    "EvidenceGraphSpec", "EvidenceLink", "EvidenceRequirement", "FactorAvailability",
    "FactorGraphSpec", "InteractionSpec", "SearchSpaceSpec",
    "FactSourceSpec", "FactorBinding", "FactorCache", "FactorCacheKey", "FactorCheckpoint", "FactorDagEngine",
    "FactorExecutionContext", "FactorMissingReason", "FactorObservation", "FactorObserver",
    "FactorRegistry", "FactorStatusEvent", "FactorValue",
]

# M12 governed synthetic research exposures and portfolio evidence.
from backtest.discovery.code_provenance import acquire_code_version, research_operation
from backtest.alpha.expression.runtime import AdmittedAlphaExpression, admit_alpha_expression

__all__ += ["acquire_code_version", "research_operation", "AdmittedAlphaExpression", "admit_alpha_expression"]

from backtest.alpha.portfolio_research import (PortfolioAlphaChannel, PortfolioEligibilityPolicy, ExposureMappingSpec,
    PortfolioUniverseSpec, PortfolioConstraintSpec, PortfolioRiskBudgetSpec, RebalancePolicySpec, PortfolioConstructionSpec,
    PortfolioResearchPlan, DesiredExposureObservation, PortfolioIntent, PortfolioStateObservation, PortfolioRiskAssessment,
    run_m12, verify_m12_bundle, register_portfolio_search, portfolio_search_audit)

__all__ += ["PortfolioAlphaChannel", "PortfolioEligibilityPolicy", "ExposureMappingSpec", "PortfolioUniverseSpec",
    "PortfolioConstraintSpec", "PortfolioRiskBudgetSpec", "RebalancePolicySpec", "PortfolioConstructionSpec", "PortfolioResearchPlan",
    "DesiredExposureObservation", "PortfolioIntent", "PortfolioStateObservation", "PortfolioRiskAssessment",
    "run_m12", "verify_m12_bundle", "register_portfolio_search", "portfolio_search_audit"]

from backtest.alpha.shadow import (ShadowFreezeSpec, ShadowSourceSpec, ShadowSessionSpec, ShadowEvaluationPolicySpec,
    ShadowDriftPolicySpec, ShadowBatch, ShadowCheckpoint, ShadowDriftAssessment, ShadowVerdict, register_shadow,
    append_shadow_batch, resume_shadow, finalize_shadow, verify_shadow_bundle, record_shadow_inspection, abort_shadow)

__all__ += ["ShadowFreezeSpec", "ShadowSourceSpec", "ShadowSessionSpec", "ShadowEvaluationPolicySpec", "ShadowDriftPolicySpec",
    "ShadowBatch", "ShadowCheckpoint", "ShadowDriftAssessment", "ShadowVerdict", "register_shadow", "append_shadow_batch",
    "resume_shadow", "finalize_shadow", "verify_shadow_bundle", "record_shadow_inspection", "abort_shadow"]
