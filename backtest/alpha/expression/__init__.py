"""Frozen, bounded synthetic model-to-signal research API; no trading authority."""
from .contracts import (ModelInputPolicy, ModelRuntimeBinding, PredictionObservation,
    RawAlphaSpec, RawAlphaObservation, SignalObservation)
from .model_runtime import FrozenModelRuntime, bind_model
from .raw_alpha import interpret_prediction
from .signal_graph import ConflictPolicySpec, SignalNodeSpec, SignalGraphSpec, SignalRuntime
from .training import ModelFitPlan, fit_model, verify_model_fit, model_training_snapshot
from .runtime import AlphaExpressionSpec, AlphaExpressionRuntime, create_alpha_expression
from .artifacts import write_expression_bundle, verify_expression_bundle

__all__ = ["ModelInputPolicy", "ModelRuntimeBinding", "FrozenModelRuntime", "bind_model",
    "PredictionObservation", "RawAlphaSpec", "RawAlphaObservation", "interpret_prediction",
    "SignalNodeSpec", "SignalGraphSpec", "SignalObservation", "SignalRuntime", "ConflictPolicySpec",
    "AlphaExpressionSpec", "AlphaExpressionRuntime", "create_alpha_expression", "ModelFitPlan",
    "fit_model", "verify_model_fit", "model_training_snapshot", "write_expression_bundle", "verify_expression_bundle"]
