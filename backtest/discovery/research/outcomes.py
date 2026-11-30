from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Mapping, Sequence

from backtest.discovery.data.models import ObservationEnvelope, ObservationKind, TradePayload
from backtest.discovery.validation import DiscoveryValidationError, utc_datetime, utc_text

from .assumptions import ResearchClock, enum_value
from .clocks import clock_time
from .features import FeaturePoint


class OutcomeType(str, Enum):
    FORWARD_SIMPLE_RETURN = "FORWARD_SIMPLE_RETURN"
    FORWARD_LOG_RETURN = "FORWARD_LOG_RETURN"
    # Historical v1 name. It remains an alias for absolute *simple* return only;
    # frozen Campaign 001 evidence is never reinterpreted.
    FORWARD_ABSOLUTE_RETURN = "FORWARD_ABSOLUTE_RETURN"
    FORWARD_ABSOLUTE_SIMPLE_RETURN = "FORWARD_ABSOLUTE_SIMPLE_RETURN"
    FORWARD_ABSOLUTE_LOG_RETURN = "FORWARD_ABSOLUTE_LOG_RETURN"
    FORWARD_SQUARED_LOG_RETURN = "FORWARD_SQUARED_LOG_RETURN"
    FORWARD_REALIZED_VARIANCE = "FORWARD_REALIZED_VARIANCE"


class AlignmentRule(str, Enum):
    FIRST_AT_OR_AFTER = "FIRST_AT_OR_AFTER"
    LAST_AT_OR_BEFORE = "LAST_AT_OR_BEFORE"


class MissingOutcomePolicy(str, Enum):
    DROP = "DROP"
    ERROR = "ERROR"
    RECORD_MISSING = "RECORD_MISSING"


@dataclass(frozen=True)
class OutcomeSpec:
    outcome_type: OutcomeType | str
    price_source: str
    clock: ResearchClock | str
    horizon_seconds: float
    alignment_rule: AlignmentRule | str
    maximum_alignment_gap_seconds: float
    minimum_observations: int = 1
    missing_policy: MissingOutcomePolicy | str = MissingOutcomePolicy.RECORD_MISSING
    sampling_interval_seconds: float | None = None
    contract_version: str = "OUTCOME_CONTRACT_V2"

    def __post_init__(self) -> None:
        object.__setattr__(self, "outcome_type", enum_value(self.outcome_type, OutcomeType, "outcome_type"))
        object.__setattr__(self, "clock", enum_value(self.clock, ResearchClock, "outcome clock"))
        object.__setattr__(self, "alignment_rule", enum_value(self.alignment_rule, AlignmentRule, "alignment_rule"))
        object.__setattr__(self, "missing_policy", enum_value(self.missing_policy, MissingOutcomePolicy, "missing_policy"))
        if self.price_source != "TRADE_PRICE":
            raise DiscoveryValidationError("D3 v1 supports explicit TRADE_PRICE outcomes")
        for name in ("horizon_seconds", "maximum_alignment_gap_seconds"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(float(value)) or value <= 0:
                raise DiscoveryValidationError(f"{name} must be positive and finite")
        if type(self.minimum_observations) is not int or self.minimum_observations <= 0:
            raise DiscoveryValidationError("minimum_observations must be positive")
        if self.sampling_interval_seconds is not None and (not math.isfinite(self.sampling_interval_seconds) or self.sampling_interval_seconds <= 0):
            raise DiscoveryValidationError("sampling_interval_seconds must be positive and finite")
        if self.contract_version not in {"OUTCOME_CONTRACT_V1", "OUTCOME_CONTRACT_V2"}:
            raise DiscoveryValidationError("unsupported outcome contract_version")
        if (
            self.outcome_type is OutcomeType.FORWARD_ABSOLUTE_RETURN
            and self.contract_version != "OUTCOME_CONTRACT_V1"
        ):
            raise DiscoveryValidationError(
                "ambiguous FORWARD_ABSOLUTE_RETURN is historical v1 only; choose explicit simple/log semantics"
            )

    def to_record(self) -> dict[str, Any]:
        return {"outcome_type": self.outcome_type.value, "price_source": self.price_source,
                "clock": self.clock.value, "horizon_seconds": self.horizon_seconds,
                "alignment_rule": self.alignment_rule.value,
                "maximum_alignment_gap_seconds": self.maximum_alignment_gap_seconds,
                "minimum_observations": self.minimum_observations,
                "missing_policy": self.missing_policy.value,
                "sampling_interval_seconds": self.sampling_interval_seconds,
                "contract_version": self.contract_version}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "OutcomeSpec":
        try:
            values = dict(record)
            if (
                values.get("outcome_type") == OutcomeType.FORWARD_ABSOLUTE_RETURN.value
                and "contract_version" not in values
            ):
                values["contract_version"] = "OUTCOME_CONTRACT_V1"
            return cls(**values)
        except TypeError as exc:
            raise DiscoveryValidationError("malformed OutcomeSpec") from exc


@dataclass(frozen=True)
class OutcomePoint:
    feature_id: str
    evaluation_time: str
    feature_cutoff_time: str
    outcome_type: OutcomeType
    outcome_window_start: str
    outcome_window_end: str
    target_observation_time: str | None
    value: float | None
    source_observation_ids: tuple[str, ...]
    missing_reason: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {"feature_id": self.feature_id, "evaluation_time": self.evaluation_time,
                "feature_cutoff_time": self.feature_cutoff_time, "outcome_type": self.outcome_type.value,
                "outcome_window_start": self.outcome_window_start, "outcome_window_end": self.outcome_window_end,
                "target_observation_time": self.target_observation_time, "value": self.value,
                "source_observation_ids": list(self.source_observation_ids), "missing_reason": self.missing_reason}


def _trades(observations: Sequence[ObservationEnvelope], feature: FeaturePoint) -> list[ObservationEnvelope]:
    return [value for value in observations if value.observation_kind is ObservationKind.TRADE and value.symbol == feature.symbol and value.venue.value == feature.venue and value.instrument_id == feature.instrument_id]


def _price(value: ObservationEnvelope) -> float:
    if not isinstance(value.payload, TradePayload) or value.payload.price <= 0:
        raise DiscoveryValidationError("outcome price must be a positive factual trade price")
    return value.payload.price


def _aligned(values: list[ObservationEnvelope], target: datetime, spec: OutcomeSpec) -> ObservationEnvelope | None:
    ordered = sorted(values, key=lambda value: (clock_time(value, spec.clock), value.observation_id))
    if spec.alignment_rule is AlignmentRule.FIRST_AT_OR_AFTER:
        candidates = [value for value in ordered if clock_time(value, spec.clock) >= target]
        chosen = candidates[0] if candidates else None
    else:
        candidates = [value for value in ordered if clock_time(value, spec.clock) <= target]
        chosen = candidates[-1] if candidates else None
    if chosen is None or abs((clock_time(chosen, spec.clock) - target).total_seconds()) > spec.maximum_alignment_gap_seconds:
        return None
    return chosen


def evaluate_outcome(feature: FeaturePoint, observations: Sequence[ObservationEnvelope], spec: OutcomeSpec) -> OutcomePoint | None:
    evaluation = utc_datetime(feature.evaluation_time, field="evaluation_time")
    end = evaluation + timedelta(seconds=spec.horizon_seconds)
    trades = _trades(observations, feature)
    base = _aligned(trades, evaluation, OutcomeSpec(spec.outcome_type, spec.price_source, spec.clock, spec.horizon_seconds, AlignmentRule.LAST_AT_OR_BEFORE, spec.maximum_alignment_gap_seconds, spec.minimum_observations, spec.missing_policy, spec.sampling_interval_seconds, spec.contract_version))
    target = _aligned(trades, end, spec)
    missing = None
    sources: tuple[str, ...] = ()
    target_time = None
    result: float | None = None
    if base is None or target is None:
        missing = "ALIGNMENT_GAP_EXCEEDED_OR_PRICE_MISSING"
    elif clock_time(target, spec.clock) <= evaluation:
        missing = "TARGET_NOT_AFTER_FEATURE_CUTOFF"
    else:
        base_price, target_price = _price(base), _price(target)
        target_time = utc_text(clock_time(target, spec.clock), field="target_time")
        if spec.outcome_type is OutcomeType.FORWARD_SIMPLE_RETURN:
            result = target_price / base_price - 1.0
            sources = (base.observation_id, target.observation_id)
        elif spec.outcome_type is OutcomeType.FORWARD_LOG_RETURN:
            result = math.log(target_price / base_price)
            sources = (base.observation_id, target.observation_id)
        elif spec.outcome_type in (
            OutcomeType.FORWARD_ABSOLUTE_RETURN,
            OutcomeType.FORWARD_ABSOLUTE_SIMPLE_RETURN,
        ):
            result = abs(target_price / base_price - 1.0)
            sources = (base.observation_id, target.observation_id)
        elif spec.outcome_type is OutcomeType.FORWARD_ABSOLUTE_LOG_RETURN:
            result = abs(math.log(target_price / base_price))
            sources = (base.observation_id, target.observation_id)
        elif spec.outcome_type is OutcomeType.FORWARD_SQUARED_LOG_RETURN:
            result = math.log(target_price / base_price) ** 2
            sources = (base.observation_id, target.observation_id)
        else:
            path = [value for value in trades if evaluation < clock_time(value, spec.clock) <= end]
            path = sorted(path, key=lambda value: (clock_time(value, spec.clock), value.observation_id))
            if spec.sampling_interval_seconds is not None:
                sampled: list[ObservationEnvelope] = []
                grid = evaluation + timedelta(seconds=spec.sampling_interval_seconds)
                while grid <= end:
                    candidates = [value for value in path if clock_time(value, spec.clock) <= grid]
                    chosen = candidates[-1] if candidates else None
                    if chosen is None or (grid - clock_time(chosen, spec.clock)).total_seconds() > spec.maximum_alignment_gap_seconds:
                        sampled = []
                        break
                    if not sampled or chosen.observation_id != sampled[-1].observation_id:
                        sampled.append(chosen)
                    grid += timedelta(seconds=spec.sampling_interval_seconds)
                path = sampled
            if len(path) < spec.minimum_observations:
                missing = "MINIMUM_PATH_OBSERVATIONS_NOT_MET"
            else:
                prices = [base_price] + [_price(value) for value in path]
                result = sum(math.log(current / prior) ** 2 for prior, current in zip(prices, prices[1:]))
                sources = (base.observation_id,) + tuple(value.observation_id for value in path)
        if result is not None and not math.isfinite(result):
            raise DiscoveryValidationError("outcome calculation produced non-finite output")
    if missing and spec.missing_policy is MissingOutcomePolicy.ERROR:
        raise DiscoveryValidationError(missing)
    if missing and spec.missing_policy is MissingOutcomePolicy.DROP:
        return None
    return OutcomePoint(feature.feature_id, feature.evaluation_time, feature.evaluation_time,
                        spec.outcome_type, feature.evaluation_time, utc_text(end, field="outcome_window_end"),
                        target_time, result, sources, missing)


def evaluate_outcomes(features: Sequence[FeaturePoint], observations: Sequence[ObservationEnvelope], spec: OutcomeSpec) -> tuple[OutcomePoint, ...]:
    return tuple(value for feature in features if (value := evaluate_outcome(feature, observations, spec)) is not None)
