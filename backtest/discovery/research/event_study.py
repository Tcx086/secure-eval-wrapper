from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import Any, Sequence

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, require_text, utc_datetime, validate_semantic_id

from .features import FeaturePoint


class EventCondition(str, Enum):
    GREATER_THAN = "greater_than"
    LESS_THAN = "less_than"
    BETWEEN = "between"
    CROSS_UP = "cross_up"
    CROSS_DOWN = "cross_down"


@dataclass(frozen=True)
class EventSpec:
    feature_id: str
    condition: EventCondition | str
    thresholds: tuple[float, ...] | list[float]
    evaluation_policy: str
    cooldown_seconds: float
    version: str
    event_spec_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "feature_id", validate_semantic_id(self.feature_id, prefix="feature", field="feature_id"))
        try: object.__setattr__(self, "condition", EventCondition(self.condition))
        except (TypeError, ValueError) as exc: raise DiscoveryValidationError("unknown event condition") from exc
        thresholds = tuple(float(value) for value in self.thresholds)
        required = 2 if self.condition is EventCondition.BETWEEN else 1
        if len(thresholds) != required or (required == 2 and thresholds[0] >= thresholds[1]):
            raise DiscoveryValidationError("event condition has invalid explicit thresholds")
        object.__setattr__(self, "thresholds", thresholds)
        if self.cooldown_seconds < 0:
            raise DiscoveryValidationError("cooldown_seconds must be non-negative")
        object.__setattr__(self, "evaluation_policy", require_text(self.evaluation_policy, field="evaluation_policy"))
        object.__setattr__(self, "version", require_text(self.version, field="version"))
        expected = semantic_id("event-spec", self.semantic_payload())
        if self.event_spec_id and validate_semantic_id(self.event_spec_id, prefix="event-spec", field="event_spec_id") != expected:
            raise DiscoveryValidationError("event_spec_id mismatch")
        object.__setattr__(self, "event_spec_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {"feature_id": self.feature_id, "condition": self.condition.value,
                "thresholds": list(self.thresholds), "evaluation_policy": self.evaluation_policy,
                "cooldown_seconds": self.cooldown_seconds, "version": self.version}


def detect_events(points: Sequence[FeaturePoint], spec: EventSpec) -> tuple[FeaturePoint, ...]:
    ordered = sorted(points, key=lambda value: utc_datetime(value.evaluation_time, field="evaluation_time"))
    result: list[FeaturePoint] = []
    previous: float | None = None
    last_event = None
    threshold = spec.thresholds[0]
    for point in ordered:
        if isinstance(point.value, tuple):
            raise DiscoveryValidationError("v1 EventSpec requires scalar features")
        value = float(point.value)
        matches = (
            value > threshold if spec.condition is EventCondition.GREATER_THAN else
            value < threshold if spec.condition is EventCondition.LESS_THAN else
            spec.thresholds[0] <= value <= spec.thresholds[1] if spec.condition is EventCondition.BETWEEN else
            previous is not None and previous <= threshold < value if spec.condition is EventCondition.CROSS_UP else
            previous is not None and previous >= threshold > value
        )
        current = utc_datetime(point.evaluation_time, field="evaluation_time")
        if matches and (last_event is None or current - last_event >= timedelta(seconds=spec.cooldown_seconds)):
            result.append(point); last_event = current
        previous = value
    return tuple(result)
