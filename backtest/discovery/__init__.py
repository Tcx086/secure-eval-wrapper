"""Deterministic provenance and causal-governance contracts for research discovery."""

from backtest.discovery.causal_time import (
    CausalObservation,
    FeatureAvailability,
    derive_window_available_time,
    validate_feature_evaluation,
    validate_input_availability,
)
from backtest.discovery.identity import canonical_json_bytes, canonical_sha256, semantic_id
from backtest.discovery.models import (
    CodeIdentity,
    DatasetSnapshot,
    DatasetSourceFile,
    EnvironmentIdentity,
    EvaluationUniverse,
    FeatureInput,
    FeatureSpec,
    HypothesisRecord,
    HypothesisStatus,
    InspectionRecord,
    InspectionType,
    StudyManifest,
    T0Reference,
    TrialRecord,
    TrialStatus,
)
from backtest.discovery.registry import (
    DatasetSnapshotRegistry,
    FeatureRegistry,
    HypothesisRegistry,
    StudyManifestRegistry,
    T0ReferenceRegistry,
)
from backtest.discovery.t0 import FROZEN_DISCOVERY_T0
from backtest.discovery.trial_ledger import ContaminationLedger, TrialLedger
from backtest.discovery.validation import (
    DiscoveryValidationError,
    IdentityConflictError,
    JournalIntegrityError,
)


__all__ = [
    "CausalObservation",
    "CodeIdentity",
    "ContaminationLedger",
    "DatasetSnapshot",
    "DatasetSnapshotRegistry",
    "DatasetSourceFile",
    "DiscoveryValidationError",
    "EnvironmentIdentity",
    "EvaluationUniverse",
    "FROZEN_DISCOVERY_T0",
    "FeatureAvailability",
    "FeatureInput",
    "FeatureRegistry",
    "FeatureSpec",
    "HypothesisRecord",
    "HypothesisRegistry",
    "HypothesisStatus",
    "IdentityConflictError",
    "InspectionRecord",
    "InspectionType",
    "JournalIntegrityError",
    "StudyManifest",
    "StudyManifestRegistry",
    "T0Reference",
    "T0ReferenceRegistry",
    "TrialLedger",
    "TrialRecord",
    "TrialStatus",
    "canonical_json_bytes",
    "canonical_sha256",
    "derive_window_available_time",
    "semantic_id",
    "validate_feature_evaluation",
    "validate_input_availability",
]
