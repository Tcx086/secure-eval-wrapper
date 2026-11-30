from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Sequence

import numpy as np

from backtest.discovery.validation import DiscoveryValidationError, utc_datetime

from .features import FeaturePoint
from .outcomes import OutcomePoint


class FalsificationControl(str, Enum):
    FUTURE_LEAKAGE_ASSERTION = "FUTURE_LEAKAGE_ASSERTION"
    FEATURE_TIME_SHIFT = "FEATURE_TIME_SHIFT"
    OUTCOME_PERMUTATION = "OUTCOME_PERMUTATION"
    SIGN_RANDOM_LABEL = "SIGN_RANDOM_LABEL"
    SPLIT_EFFECT_PERSISTENCE = "SPLIT_EFFECT_PERSISTENCE"


@dataclass(frozen=True)
class FalsificationResult:
    control: FalsificationControl
    passed: bool
    statistic: float | None
    detail: str
    random_seed: int | None = None

    def to_record(self) -> dict[str, Any]:
        return {"control": self.control.value, "passed": self.passed, "statistic": self.statistic,
                "detail": self.detail, "random_seed": self.random_seed}


def future_leakage_assertion(features: Sequence[FeaturePoint]) -> FalsificationResult:
    leaked = [point for point in features if utc_datetime(point.available_time, field="available_time") > utc_datetime(point.evaluation_time, field="evaluation_time")]
    return FalsificationResult(FalsificationControl.FUTURE_LEAKAGE_ASSERTION, not leaked,
                              float(len(leaked)), "all features causal" if not leaked else "feature availability exceeds cutoff")


def feature_time_shift_control(features: Sequence[float], outcomes: Sequence[float], *, shift: int) -> FalsificationResult:
    if shift <= 0 or shift >= min(len(features), len(outcomes)):
        raise DiscoveryValidationError("feature shift must be within sample range")
    statistic = float(np.corrcoef(np.asarray(features[:-shift]), np.asarray(outcomes[shift:]))[0, 1])
    if not np.isfinite(statistic):
        raise DiscoveryValidationError("time-shift control produced a non-finite statistic")
    return FalsificationResult(FalsificationControl.FEATURE_TIME_SHIFT, abs(statistic) < 0.2, statistic,
                              "shifted relationship should be weak")


def outcome_permutation_control(features: Sequence[float], outcomes: Sequence[float], *, random_seed: int) -> FalsificationResult:
    if len(features) != len(outcomes) or len(features) < 3:
        raise DiscoveryValidationError("permutation control requires equal samples")
    rng = np.random.default_rng(random_seed)
    statistic = float(np.corrcoef(np.asarray(features), rng.permutation(np.asarray(outcomes)))[0, 1])
    if not np.isfinite(statistic):
        raise DiscoveryValidationError("permutation control produced a non-finite statistic")
    return FalsificationResult(FalsificationControl.OUTCOME_PERMUTATION, abs(statistic) < 0.2, statistic,
                              "permuted outcome relationship should be weak", random_seed)


def random_sign_control(outcomes: Sequence[float], *, random_seed: int) -> FalsificationResult:
    rng = np.random.default_rng(random_seed)
    labels = rng.choice((-1.0, 1.0), size=len(outcomes))
    statistic = float(np.mean(np.asarray(outcomes) * labels))
    scale = float(np.std(outcomes)) or 1.0
    return FalsificationResult(FalsificationControl.SIGN_RANDOM_LABEL, abs(statistic) < 0.2 * scale,
                              statistic, "random labels should not create a material signed effect", random_seed)


def split_effect_persistence(train_effect: float, validation_effect: float, *, minimum_effect: float, expected_sign: int) -> FalsificationResult:
    passed = expected_sign * train_effect >= minimum_effect and expected_sign * validation_effect >= minimum_effect
    return FalsificationResult(FalsificationControl.SPLIT_EFFECT_PERSISTENCE, passed, validation_effect,
                              "pre-registered effect must persist across split")
