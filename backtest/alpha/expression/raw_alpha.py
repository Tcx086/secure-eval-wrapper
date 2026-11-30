"""Explicit gross economic interpretation, with no trading or cost policy."""
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import shifted
from .contracts import PredictionObservation, RawAlphaObservation, RawAlphaSpec, finite


def interpret_prediction(spec, prediction):
    spec = RawAlphaSpec.from_record(spec.to_record())
    prediction = PredictionObservation.from_record(prediction.to_record())
    require(prediction.model_spec_id == spec.model_spec_id and prediction.model_runtime_id == spec.model_runtime_id and
        prediction.prediction_semantics == spec.source_semantics and prediction.units == "DECIMAL_RETURN" and
        prediction.horizon_seconds == spec.horizon_seconds and prediction.instrument == spec.instrument, "raw alpha source semantics mismatch")
    missing, value = prediction.missing_reason, prediction.value
    if missing == "AVAILABLE" and spec.required_confidence is not None:
        if prediction.confidence is None:
            missing = "CONFIDENCE_UNAVAILABLE"
        elif prediction.confidence < spec.required_confidence:
            missing = "GATED"
    if missing == "AVAILABLE" and spec.conversion == "DECIMAL_TO_BPS":
        value *= 10000
        if not finite(value):
            missing = "UNDEFINED"
    return RawAlphaObservation(raw_alpha_spec_id=spec.raw_alpha_spec_id,
        source_prediction_id=prediction.prediction_observation_id, evaluation_time=prediction.available_time,
        available_time=shifted(prediction.available_time, spec.delay_us), instrument=spec.instrument,
        value=value if missing == "AVAILABLE" else None, units=spec.units, horizon_seconds=spec.horizon_seconds,
        direction_convention=spec.direction_convention, confidence=prediction.confidence,
        quality=prediction.quality, missing_reason=missing)
